#!/usr/bin/env python3
"""
Sleeper dynasty league weekly newsletter generator.

Fetches rosters, users, matchups, and transactions from the public Sleeper API
for a given league/week and renders a recap newsletter as Markdown and HTML.

Usage:
    python newsletter.py --week 5
    python newsletter.py --league-id 1316152885909676032 --week 5 --output-dir output
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import random
import re
import smtplib
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import requests

API_BASE = "https://api.sleeper.app/v1"
# Sleeper's own app pulls weekly per-player point projections from this endpoint, but
# it's undocumented (not part of the public v1 API above) and could change or
# disappear without notice -- every caller here must degrade gracefully, never error,
# if it stops behaving as expected.
PROJECTIONS_API_BASE = "https://api.sleeper.app"
DEFAULT_LEAGUE_ID = "1316152885909676032"
DEFAULT_CACHE_DIR = Path(__file__).parent / ".cache"
PLAYERS_CACHE_PATH = DEFAULT_CACHE_DIR / "players.json"
PLAYERS_CACHE_MAX_AGE_SECONDS = 24 * 60 * 60  # players change rarely; refresh daily

TRANSACTION_TYPE_LABELS = {
    "trade": "Trade",
    "waiver": "Waiver Claim",
    "free_agent": "Free Agent Move",
}

# Sleeper's public API doesn't expose real ADP or season projections. As a stand-in,
# we use its own `search_rank` field (lower = more valuable/relevant) as a rough
# value proxy, and a simple round/year-based table for future draft picks. These are
# heuristic estimates for ranking trades by "value," not sourced from any official
# ADP or projections feed — tune the constants below if they feel off.
PLAYER_VALUE_MAX = 6000
PLAYER_VALUE_SLOPE = 6  # value drops by this much per rank position

# Trades use a much steeper curve than the linear one above. On the linear curve a
# rank-120 bench RB scored ~88% of the #1 player, so any many-for-one deal read as
# a blowout win for whoever got more bodies. Here value falls off exponentially by
# rank, and within one side of a trade each additional asset (best first) counts
# for TRADE_PACKAGE_DEPTH_WEIGHT times the one before it, since lineup and roster
# spots are limited -- the fourth piece of a package isn't worth its standalone value.
TRADE_VALUE_MAX = 10000
TRADE_VALUE_DECAY_RANKS = 95  # value falls to ~37% of rank 1 by this many ranks later
TRADE_PACKAGE_DEPTH_WEIGHT = 0.7
PICK_ROUND_BASE_VALUE = {1: 5500, 2: 2200, 3: 900, 4: 400}
PICK_YEAR_DISCOUNT = 0.85  # multiplier applied per year further out than next draft
FAAB_VALUE_PER_DOLLAR = 10

# The newsletter is meant to go out every Tuesday. Rather than a flat "last 7 days"
# lookback (which would misbehave on any day except exactly a week later), trades
# and waivers are scoped to "since the most recent Tuesday" — so a Tuesday run
# covers a full week since the last send, and a mid-week run (e.g. for testing)
# only covers since that same Tuesday.
NEWSLETTER_ANCHOR_WEEKDAY = 1  # Monday=0 ... Tuesday=1
NEWSLETTER_ANCHOR_HOUR_UTC = 12  # matches the "0 12 * * 2" cron

# Trades are shown from the trailing three weeks, not the flat weekly Tuesday-anchor
# used for waivers -- trade activity is bursty, and a trade made right before the
# window rolled over was disappearing from the newsletter after showing up only
# once. A trade now stays visible across multiple consecutive sends. Override
# per-run with --lookback-days.
TRADE_LOOKBACK_DAYS = 21

# The Trades section shows the top N by a blended rank of value disparity (how
# lopsided) and total value moved (how big) -- not just the most lopsided, so a
# kicker-for-a-third swap that happens to be a bit uneven doesn't outrank an
# actual blockbuster. See the rank-blend in summarize_transactions.
TRADE_DISPLAY_LIMIT = 5

# The Best GM leaderboard sums each manager's net trade value across every trade
# since the start of the current dynasty offseason, not the short trailing
# TRADE_LOOKBACK_DAYS window above -- the day after that season's Super Bowl
# (see gm_leaderboard_start).
GM_LEADERBOARD_LIMIT = 5

# Championship Odds: Monte Carlo over the remaining schedule and playoff bracket.
# Each team's weekly mean weights recent weeks more (RECENCY_DECAY per week back),
# blends in SHRINK_WEEKS phantom weeks of league-average scoring so one huge week
# early in the season doesn't dominate, then mixes in Sleeper's projection for its
# current starters at PROJECTION_WEIGHT.
CHAMPIONSHIP_SIMULATIONS = 10000
CHAMPIONSHIP_RECENCY_DECAY = 0.85
CHAMPIONSHIP_SHRINK_WEEKS = 2
CHAMPIONSHIP_PROJECTION_WEIGHT = 0.4
CHAMPIONSHIP_DEFAULT_SD = 25.0
CHAMPIONSHIP_HISTORY_FILE = "championship_odds.json"

# Dynasty Outlook: each roster aged forward 1-3 seasons. AGE_CURVES give the share
# of a player's current value kept at each age (anything not listed below the first
# key is 1.0; anything past the last key falls to AGE_CURVE_FLOOR). Players younger
# than YOUTH_PEAK_AGE gain YOUTH_GROWTH per season until they reach it, so rookies
# aren't frozen at today's value. Future picks count at OUTLOOK_PICK_WEIGHT of their
# trade value, and the projected seasons blend at OUTLOOK_YEAR_WEIGHTS.
AGE_CURVES = {
    "RB": {27: 0.85, 28: 0.70, 29: 0.55, 30: 0.42, 31: 0.32, 32: 0.25},
    "WR": {30: 0.90, 31: 0.80, 32: 0.70, 33: 0.60, 34: 0.52},
    "TE": {31: 0.92, 32: 0.84, 33: 0.74, 34: 0.64},
    "QB": {35: 0.90, 36: 0.80},
}
AGE_CURVE_FLOOR = {"RB": 0.20, "WR": 0.45, "TE": 0.55, "QB": 0.65}
YOUTH_PEAK_AGE = 24
YOUTH_GROWTH = 0.06
OUTLOOK_YEAR_WEIGHTS = (0.5, 0.3, 0.2)
OUTLOOK_PICK_WEIGHT = 0.25
OUTLOOK_TOP_TIER = 4

# The commissioner manually schedules a rivalry week where every team plays its
# rival; rivals also meet once more wherever the normal round-robin schedule
# happens to pair them up.
DEFAULT_RIVALRY_WEEK = 12

# "Big Game of the Week": up to this many upcoming matchups get called out where both
# teams are in the top BIG_GAME_TOP_N by standings. Candidates are ranked by closest
# projected margin first (so the picks are always genuinely close), with highest
# combined projected points as the tiebreaker. Needs real per-player projections
# (see PROJECTIONS_API_BASE above), so this is mostly dormant in the preseason.
BIG_GAME_TOP_N = 7
BIG_GAME_COUNT = 2

# Commissioner's Notes: a Google Form (feeding a Google Sheet, published to the web
# as CSV) the commissioner fills out each week. A separate scheduled workflow emails
# him a reminder with the form link Monday night; this script reads back whatever he
# submitted most recently. Google Sheets timestamps are recorded in the sheet owner's
# account timezone -- assumed to be US Eastern here, matching the rest of the league.
COMMISSIONER_FORM_URL = "https://docs.google.com/forms/d/e/1FAIpQLSeKsb3NOAeQ09DqwEIAPMRb0ngUdPt6o0aKrCP053TxFTthQQ/viewform"
COMMISSIONER_NOTES_CSV_URL = (
    "https://docs.google.com/spreadsheets/d/e/2PACX-1vQDj03tYxSmCGULO15FcdGKc1kqL-riIBPKAlPMsfFc0CLx8Jy8u9Xo9aiawLyFCXoyiOCS1AiEBKAi/pub"
    "?gid=1000028566&single=true&output=csv"
)
COMMISSIONER_NOTES_COLUMN = "Commissioner's Notes"
COMMISSIONER_NOTES_TIMEZONE = ZoneInfo("America/New_York")

# Weekly Awards: an optional, comedic "Week N Awards" section generated by the
# Claude API from that week's real results (scores, margins, luck index, etc.)
# -- never invented stats, just roasted ones. Off by
# default (--weekly-awards + ANTHROPIC_API_KEY); if either is missing this whole
# section is skipped, same as SMS/email when their secrets aren't configured.
ANTHROPIC_API_BASE = "https://api.anthropic.com/v1/messages"
ANTHROPIC_API_VERSION = "2023-06-01"
DEFAULT_AWARDS_MODEL = "claude-sonnet-5"
# Sonnet 5 runs adaptive (extended) thinking by default even with no "thinking"
# param set, and thinking tokens count against max_tokens same as output --
# with a low ceiling, an unlucky verbose week can burn the whole budget on
# invisible reasoning and return zero visible text. This is a pure creative
# writing task with no need for multi-step reasoning, so thinking is disabled
# outright below rather than just raising the ceiling.
AWARDS_MAX_TOKENS = 4000
AWARDS_FALLBACK_MAX_TOKENS = 16000
# A competing team's win over an excluded (tanking) team only makes the awards
# material if it was close -- a blowout of a tanking roster isn't an achievement.
# A loss to one is always kept.
AWARDS_TANKER_CLOSE_MARGIN = 10.0
AWARDS_STYLE_SAMPLE = """\
🥇 THE "DID YOU EVEN FUCKING TRY?" AWARD
Winner: In Fins I Trust
Projected: 2-12
Congratulations. Out of 14 teams, you convinced the projections that two wins
is your ceiling. That's not a fantasy team, that's a 12-week cry for help.

🍆 THE "BIGGEST DRAFT BONER" AWARD
Winner: Bubi's Giants
Projected: 12-2, #1 overall
Bubi didn't just draft a good team, he drafted a team and immediately started
mentally spending the league money. Please let this man go 1-5.

🗑️ THE "BIGGEST TRASH BAG" AWARD
Winner: Julienne Peppers
Projected: 14th
Looked at the draft board and thought "fuck rankings, fuck projections." And
honestly? Respect. Finishing dead last before Week 1 even starts takes commitment.
"""


class SleeperAPIError(RuntimeError):
    pass


def fetch_json(url: str, *, timeout: int = 20) -> Any:
    try:
        resp = requests.get(url, timeout=timeout)
        resp.raise_for_status()
    except requests.RequestException as exc:
        raise SleeperAPIError(f"Request to {url} failed: {exc}") from exc
    if not resp.content:
        return None
    return resp.json()


def get_league(league_id: str) -> dict:
    return fetch_json(f"{API_BASE}/league/{league_id}")


def get_rosters(league_id: str) -> list[dict]:
    return fetch_json(f"{API_BASE}/league/{league_id}/rosters") or []


def get_users(league_id: str) -> list[dict]:
    return fetch_json(f"{API_BASE}/league/{league_id}/users") or []


def get_matchups(league_id: str, week: int) -> list[dict]:
    return fetch_json(f"{API_BASE}/league/{league_id}/matchups/{week}") or []


def get_transactions(league_id: str, week: int) -> list[dict]:
    return fetch_json(f"{API_BASE}/league/{league_id}/transactions/{week}") or []


def get_recent_transactions(league_id: str, week: int, *, weeks_back: int = 2) -> list[dict]:
    """Sleeper's transactions/{week} endpoint only returns transactions bucketed
    under that specific week (week 1 is the one exception -- it additionally
    accumulates everything from before the season starts). A trade or waiver move
    made near a week boundary can end up bucketed under either side, so this fetches
    a small trailing range of weeks and merges/dedupes by transaction_id, rather than
    trusting a single week's bucket to have everything relevant to the trade/waiver
    lookback windows below."""
    seen_ids: set = set()
    merged: list[dict] = []
    for w in range(max(1, week - weeks_back), week + 1):
        for tx in get_transactions(league_id, w):
            tx_id = tx.get("transaction_id")
            if tx_id is not None:
                if tx_id in seen_ids:
                    continue
                seen_ids.add(tx_id)
            merged.append(tx)
    return merged


def get_season_transactions(league_id: str, through_week: int) -> list[dict]:
    """All transactions from week 1 through through_week, merged and deduped by
    transaction_id. Unlike get_recent_transactions' small trailing window, this
    covers the whole season so far -- used for season-long aggregates like the
    top waiver pickups tracker, which should keep surfacing a Week 2 pickup even
    once the newsletter is many weeks past it."""
    seen_ids: set = set()
    merged: list[dict] = []
    for w in range(1, through_week + 1):
        for tx in get_transactions(league_id, w):
            tx_id = tx.get("transaction_id")
            if tx_id is not None:
                if tx_id in seen_ids:
                    continue
                seen_ids.add(tx_id)
            merged.append(tx)
    return merged


def get_nfl_state() -> dict:
    return fetch_json(f"{API_BASE}/state/nfl") or {}


def get_week_projections(season: str, week: int, season_type: str = "regular") -> dict[str, dict]:
    """Fetches Sleeper's own per-player weekly projections (undocumented endpoint --
    see PROJECTIONS_API_BASE). Always returns a dict keyed by player_id, normalizing
    away whether the raw response is itself a dict or a list; returns {} (never
    raises) if the request fails or comes back in an unrecognized shape, so callers
    can treat "no projections" as a normal, expected state."""
    try:
        data = fetch_json(
            f"{PROJECTIONS_API_BASE}/projections/nfl/{season}/{week}?season_type={season_type}"
        )
    except SleeperAPIError as exc:
        print(f"Skipping Big Game projections: fetch failed ({exc})", file=sys.stderr)
        return {}

    if isinstance(data, dict):
        result = data
    elif isinstance(data, list):
        result = {str(p.get("player_id")): p for p in data if p.get("player_id") is not None}
    else:
        print(f"Skipping Big Game projections: unexpected response shape ({type(data).__name__})", file=sys.stderr)
        return {}

    print(f"Projections: fetched {len(result)} player projections for {season} week {week}", file=sys.stderr)
    return result


def scoring_key_for_league(league: dict) -> str:
    """Sleeper's projection payloads carry all three scoring variants per player
    (pts_ppr/pts_half_ppr/pts_std); pick whichever matches this league's own scoring."""
    rec = (league.get("scoring_settings") or {}).get("rec", 0)
    if rec >= 1:
        return "pts_ppr"
    if rec >= 0.5:
        return "pts_half_ppr"
    return "pts_std"


def projected_points_for_player(player_id: Optional[str], projections: dict, scoring_key: str) -> float:
    if player_id in (None, "0"):
        return 0.0
    entry = projections.get(str(player_id))
    if not entry:
        return 0.0
    stats = entry.get("stats") or {}
    pts = stats.get(scoring_key)
    return float(pts) if isinstance(pts, (int, float)) else 0.0


def get_traded_picks(league_id: str) -> list[dict]:
    return fetch_json(f"{API_BASE}/league/{league_id}/traded_picks") or []


def get_draft_picks(draft_id: str) -> list[dict]:
    return fetch_json(f"{API_BASE}/draft/{draft_id}/picks") or []


def get_players(*, cache_path: Path = PLAYERS_CACHE_PATH, force_refresh: bool = False) -> dict:
    """Fetch the full NFL player directory, cached locally since it's large (~5MB)
    and changes infrequently."""
    if not force_refresh and cache_path.exists():
        age = time.time() - cache_path.stat().st_mtime
        if age < PLAYERS_CACHE_MAX_AGE_SECONDS:
            with cache_path.open("r", encoding="utf-8") as f:
                return json.load(f)

    players = fetch_json(f"{API_BASE}/players/nfl") or {}
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with cache_path.open("w", encoding="utf-8") as f:
        json.dump(players, f)
    return players


def player_display_name(player_id: str, players: dict) -> str:
    if player_id is None:
        return "Empty Slot"
    p = players.get(player_id)
    if not p:
        return f"Unknown Player ({player_id})"
    name = p.get("full_name") or f"{p.get('first_name', '')} {p.get('last_name', '')}".strip()
    pos = p.get("position") or "?"
    team = p.get("team") or "FA"
    return f"{name} ({pos} - {team})"


def player_value(player_id: Optional[str], players: dict) -> float:
    """Rough dynasty value from Sleeper's own search_rank (lower rank = more valuable)."""
    if player_id is None:
        return 0.0
    rank = (players.get(player_id) or {}).get("search_rank")
    if not isinstance(rank, (int, float)) or rank <= 0:
        return 0.0
    return max(0.0, PLAYER_VALUE_MAX - rank * PLAYER_VALUE_SLOPE)


def trade_player_value(player_id: Optional[str], players: dict) -> float:
    rank = (players.get(player_id) or {}).get("search_rank") if player_id else None
    if not isinstance(rank, (int, float)) or rank <= 0:
        return 0.0
    return TRADE_VALUE_MAX * math.exp(-(rank - 1) / TRADE_VALUE_DECAY_RANKS)


def package_value(asset_values: list[float]) -> float:
    return sum(
        v * TRADE_PACKAGE_DEPTH_WEIGHT**i for i, v in enumerate(sorted(asset_values, reverse=True))
    )


def pick_value(pick_season: Any, pick_round: Any, current_season: int) -> float:
    """Rough value for a future draft pick: higher round, sooner years are worth more."""
    try:
        round_num = int(pick_round)
        years_out = max(0, int(pick_season) - current_season)
    except (TypeError, ValueError):
        return 0.0
    base = PICK_ROUND_BASE_VALUE.get(round_num, 100)
    return base * (PICK_YEAR_DISCOUNT**years_out)


def build_draft_value_rankings(league: dict, teams: dict, players: dict, *, limit: int = 10) -> dict:
    """Ranks this season's rookie draft picks two ways: raw current value, and
    "best value" (current value vs. what a player picked at that slot would be
    expected to be worth, using the same rank-based value curve). Recomputed
    fresh every run from Sleeper's own player rankings, so it updates automatically
    week to week as those rankings shift."""
    draft_id = league.get("draft_id")
    if not draft_id:
        return {"top_value": [], "best_picks": [], "available": False}

    picks = get_draft_picks(draft_id)
    entries = []
    for pick in picks:
        player_id = pick.get("player_id")
        if player_id is None:
            continue
        roster_id = pick.get("roster_id")
        team = teams.get(roster_id)
        team_name = team.team_name if team else f"Team {roster_id}"
        pick_no = pick.get("pick_no")
        current_value = player_value(player_id, players)
        expected_value = 0.0
        if isinstance(pick_no, (int, float)) and pick_no > 0:
            expected_value = max(0.0, PLAYER_VALUE_MAX - pick_no * PLAYER_VALUE_SLOPE)
        entries.append(
            {
                "player": player_display_name(player_id, players),
                "player_id": player_id,
                "team": team_name,
                "round": pick.get("round"),
                "pick_no": pick_no,
                "current_value": round(current_value),
                "value_gap": round(current_value - expected_value),
            }
        )

    if not entries:
        return {"top_value": [], "best_picks": [], "available": False}

    top_value = sorted(entries, key=lambda e: e["current_value"], reverse=True)[:limit]
    best_picks = sorted(entries, key=lambda e: e["value_gap"], reverse=True)[:limit]
    return {"top_value": top_value, "best_picks": best_picks, "available": True}


def most_recent_newsletter_anchor(now: datetime) -> datetime:
    """Start of "this newsletter week": the most recent past Tuesday 12:00 UTC (the
    cron time). A Tuesday run covers a full 7 days since the previous send; a
    mid-week run only covers since that same Tuesday."""
    days_back = (now.weekday() - NEWSLETTER_ANCHOR_WEEKDAY) % 7
    if days_back == 0:
        days_back = 7
    anchor_date = (now - timedelta(days=days_back)).date()
    return datetime(
        anchor_date.year, anchor_date.month, anchor_date.day, NEWSLETTER_ANCHOR_HOUR_UTC, tzinfo=timezone.utc
    )


def _filter_transactions(raw_transactions: list[dict], cutoff: datetime, window_desc: str, label: str) -> list[dict]:
    cutoff_ms = cutoff.timestamp() * 1000
    included, excluded = [], 0
    newest_ts, oldest_ts = None, None
    for tx in raw_transactions:
        ts = tx.get("status_updated") or tx.get("created")
        if ts is None or ts >= cutoff_ms:
            included.append(tx)
            if ts is not None:
                newest_ts = ts if newest_ts is None else max(newest_ts, ts)
                oldest_ts = ts if oldest_ts is None else min(oldest_ts, ts)
        else:
            excluded += 1

    def fmt(ts_ms):
        return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    if oldest_ts is not None:
        print(
            f"{label}: {len(included)} {window_desc} "
            f"({fmt(oldest_ts)} to {fmt(newest_ts)}), {excluded} older ones excluded.",
            file=sys.stderr,
        )
    else:
        print(f"{label}: {len(included)} {window_desc}.", file=sys.stderr)
    return included


def filter_transactions_to_window(
    raw_transactions: list[dict], *, days: Optional[int] = None, label: str = "Transactions"
) -> list[dict]:
    """Sleeper's transactions/{week} endpoint can lump an entire offseason's activity
    into "week 1" before the season starts. Filter to only transactions actually
    completed since the newsletter's weekly anchor (or an explicit --lookback-days
    override) so "this week's" waivers are accurate. Trades use filter_trades_to_window
    instead, which scopes to a flat trailing window rather than this weekly anchor."""
    now = datetime.now(timezone.utc)
    if days is not None:
        cutoff = now - timedelta(days=days)
        window_desc = f"the last {days} days"
    else:
        cutoff = most_recent_newsletter_anchor(now)
        window_desc = f"since {cutoff.strftime('%A, %B %d %Y %H:%M UTC')}"
    return _filter_transactions(raw_transactions, cutoff, window_desc, label)


def filter_trades_to_window(raw_transactions: list[dict], *, days: Optional[int] = None) -> list[dict]:
    """Trades are scoped to a trailing window (default TRADE_LOOKBACK_DAYS = 14),
    unlike the flat weekly Tuesday-anchor used for waivers, so a trade doesn't
    vanish the moment the week rolls over -- it stays visible across two sends.
    Only actual trades are counted/logged here -- waiver and free-agent moves in
    the same date range are excluded before counting, so the printed total matches
    what's actually shown in the Trades section."""
    trade_txs = [tx for tx in raw_transactions if tx.get("type") == "trade"]
    lookback_days = days if days is not None else TRADE_LOOKBACK_DAYS
    cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    window_desc = f"the last {lookback_days} days"
    return _filter_transactions(trade_txs, cutoff, window_desc, "Trades")


def _parse_form_timestamp(raw: str) -> Optional[datetime]:
    """Google Forms writes Timestamp as e.g. "7/23/2026 14:32:01" (24-hour) in the
    sheet owner's local timezone."""
    for fmt in ("%m/%d/%Y %H:%M:%S", "%m/%d/%Y %I:%M:%S %p"):
        try:
            naive = datetime.strptime(raw.strip(), fmt)
        except ValueError:
            continue
        return naive.replace(tzinfo=COMMISSIONER_NOTES_TIMEZONE).astimezone(timezone.utc)
    return None


def get_commissioner_notes(csv_url: str, anchor: datetime) -> Optional[dict]:
    """Fetch the commissioner's latest note from the published Google Sheet CSV.
    Always returns the most recent submission if there is one, flagged as "is_new"
    when it was submitted since this newsletter week's anchor. If he skipped this
    week, the same note carries over with is_new=False so the newsletter can say so
    explicitly, rather than either silently repeating it or silently dropping it."""
    try:
        resp = requests.get(csv_url, timeout=20)
        resp.raise_for_status()
        resp.encoding = "utf-8"  # Google's published CSV omits a charset header, so requests
        # otherwise guesses latin-1 and mangles curly quotes/apostrophes
    except requests.RequestException as exc:
        print(f"Skipping commissioner notes: fetch failed ({exc})", file=sys.stderr)
        return None

    rows = list(csv.DictReader(io.StringIO(resp.text)))
    if not rows:
        return None

    fieldnames = rows[0].keys()
    timestamp_col = next((c for c in fieldnames if c.strip().lower() == "timestamp"), None)
    notes_col = next((c for c in fieldnames if c.strip() == COMMISSIONER_NOTES_COLUMN), None)
    if timestamp_col is None or notes_col is None:
        print("Skipping commissioner notes: expected columns not found in CSV", file=sys.stderr)
        return None

    latest_row, latest_dt = None, None
    for row in rows:
        dt = _parse_form_timestamp(row.get(timestamp_col) or "")
        if dt is None:
            continue
        if latest_dt is None or dt > latest_dt:
            latest_dt, latest_row = dt, row

    if latest_row is None:
        return None

    note = (latest_row.get(notes_col) or "").strip()
    if not note:
        return None

    is_new = latest_dt >= anchor
    if is_new:
        print(f"Commissioner notes: using submission from {latest_dt} (this week's anchor: {anchor})", file=sys.stderr)
    else:
        print(
            f"Commissioner notes: no new submission since anchor ({anchor}); "
            f"carrying over note from {latest_dt}",
            file=sys.stderr,
        )
    return {"note": note, "when": latest_dt, "is_new": is_new}


@dataclass
class Team:
    roster_id: int
    owner_id: Optional[str]
    team_name: str
    wins: int = 0
    losses: int = 0
    ties: int = 0
    fpts: float = 0.0
    fpts_against: float = 0.0
    division: Optional[int] = None
    avatar_url: Optional[str] = None
    is_commissioner: bool = False

    @property
    def record(self) -> str:
        if self.ties:
            return f"{self.wins}-{self.losses}-{self.ties}"
        return f"{self.wins}-{self.losses}"


def build_teams(rosters: list[dict], users: list[dict]) -> dict[int, Team]:
    users_by_id = {u["user_id"]: u for u in users}
    teams: dict[int, Team] = {}
    for roster in rosters:
        owner_id = roster.get("owner_id")
        user = users_by_id.get(owner_id, {})
        team_name = (
            (user.get("metadata") or {}).get("team_name")
            or user.get("display_name")
            or f"Team {roster['roster_id']}"
        )
        settings = roster.get("settings") or {}
        fpts = float(settings.get("fpts", 0)) + float(settings.get("fpts_decimal", 0)) / 100
        fpts_against = float(settings.get("fpts_against", 0)) + float(
            settings.get("fpts_against_decimal", 0)
        ) / 100
        division = settings.get("division")
        # Custom-uploaded team logos live at user.metadata.avatar (already a full URL);
        # a user who hasn't uploaded one just has user.avatar, a bare Sleeper CDN hash
        # that needs the thumbs/ prefix added.
        user_metadata = user.get("metadata") or {}
        avatar_url = user_metadata.get("avatar") or (
            f"https://sleepercdn.com/avatars/thumbs/{user['avatar']}" if user.get("avatar") else None
        )
        teams[roster["roster_id"]] = Team(
            roster_id=roster["roster_id"],
            owner_id=owner_id,
            team_name=team_name,
            wins=int(settings.get("wins", 0)),
            losses=int(settings.get("losses", 0)),
            ties=int(settings.get("ties", 0)),
            fpts=fpts,
            fpts_against=fpts_against,
            division=int(division) if division else None,
            avatar_url=avatar_url,
            is_commissioner=bool(user.get("is_owner")),
        )
    return teams


@dataclass
class MatchupResult:
    matchup_id: Optional[int]
    teams: list[dict] = field(default_factory=list)  # [{roster_id, points, team}]

    @property
    def is_bye(self) -> bool:
        return len(self.teams) < 2

    @property
    def has_scores(self) -> bool:
        """False before games are actually played (e.g. preseason/offseason), when
        Sleeper reports every roster at 0 points — not a real result to report on."""
        return not self.is_bye and sum(t["points"] for t in self.teams) > 0

    @property
    def team_names(self) -> list[str]:
        seen = []
        for t in self.teams:
            if t["team"] not in seen:
                seen.append(t["team"])
        return seen

    @property
    def margin(self) -> float:
        if self.is_bye:
            return float("inf")
        pts = sorted((t["points"] for t in self.teams), reverse=True)
        return round(pts[0] - pts[1], 2)

    @property
    def winner(self) -> Optional[dict]:
        if self.is_bye:
            return None
        return max(self.teams, key=lambda t: t["points"])

    @property
    def loser(self) -> Optional[dict]:
        if self.is_bye:
            return None
        return min(self.teams, key=lambda t: t["points"])


def build_matchup_results(raw_matchups: list[dict], teams: dict[int, Team]) -> list[MatchupResult]:
    grouped: dict[Any, MatchupResult] = {}
    for m in raw_matchups:
        matchup_id = m.get("matchup_id")
        key = matchup_id if matchup_id is not None else f"bye-{m['roster_id']}"
        result = grouped.setdefault(key, MatchupResult(matchup_id=matchup_id))
        team = teams.get(m["roster_id"])
        team_name = team.team_name if team else f"Team {m['roster_id']}"
        result.teams.append(
            {
                "roster_id": m["roster_id"],
                "points": round(float(m.get("points") or 0), 2),
                "team": team_name,
                "players_points": m.get("players_points") or {},
                "starters": m.get("starters") or [],
            }
        )
    return list(grouped.values())


def build_rival_pairs(league_id: str, rivalry_week: int) -> list[tuple[int, int]]:
    """Rivals are whichever two rosters the commissioner paired up in the manually
    scheduled rivalry week — derived straight from that week's matchups, not
    hardcoded, so it stays correct if the pairings ever change."""
    raw = get_matchups(league_id, rivalry_week)
    grouped: dict[Any, list[int]] = {}
    for m in raw:
        matchup_id = m.get("matchup_id")
        if matchup_id is None:
            continue
        grouped.setdefault(matchup_id, []).append(m["roster_id"])
    return [tuple(sorted(roster_ids)) for roster_ids in grouped.values() if len(roster_ids) == 2]


def next_preview_week(week: int, matchups: list[MatchupResult]) -> int:
    """The next real "upcoming" week to preview. Normally that's week + 1, but if
    `week` itself hasn't been played yet (still preseason/offseason, before any real
    scores exist), the true upcoming games are that same week, not the one after."""
    if matchups and not any(m.has_scores for m in matchups):
        return week
    return week + 1


def build_rivals_section(
    league_id: str,
    week: int,
    teams: dict[int, Team],
    rival_pairs: list[tuple[int, int]],
    *,
    current_week_matchups: Optional[list[dict]] = None,
    preview_week: Optional[int] = None,
) -> dict:
    """Rival results already played this season, plus a preview of any rival
    matchup scheduled for the next upcoming week (see next_preview_week). Rivals meet
    twice a season (their normal round-robin meeting, plus the manually scheduled
    rivalry week), and either could land on any week, so completed weeks are scanned
    for both."""
    results = []
    for w in range(1, week + 1):
        raw = current_week_matchups if (w == week and current_week_matchups is not None) else get_matchups(
            league_id, w
        )
        by_roster = {m["roster_id"]: m for m in raw}
        for a, b in rival_pairs:
            if a not in by_roster or b not in by_roster:
                continue
            ma, mb = by_roster[a], by_roster[b]
            if ma.get("matchup_id") is None or ma.get("matchup_id") != mb.get("matchup_id"):
                continue
            pts_a = round(float(ma.get("points") or 0), 2)
            pts_b = round(float(mb.get("points") or 0), 2)
            if pts_a <= 0 and pts_b <= 0:
                continue
            team_a = teams.get(a)
            team_b = teams.get(b)
            if not team_a or not team_b:
                continue
            results.append(
                {
                    "week": w,
                    "team_a": team_a.team_name,
                    "score_a": pts_a,
                    "team_b": team_b.team_name,
                    "score_b": pts_b,
                }
            )

    upcoming = []
    next_week = preview_week if preview_week is not None else week + 1
    raw_next = (
        current_week_matchups if (next_week == week and current_week_matchups is not None) else get_matchups(
            league_id, next_week
        )
    )
    by_roster_next = {m["roster_id"]: m for m in raw_next}
    for a, b in rival_pairs:
        if a not in by_roster_next or b not in by_roster_next:
            continue
        ma, mb = by_roster_next[a], by_roster_next[b]
        if ma.get("matchup_id") is None or ma.get("matchup_id") != mb.get("matchup_id"):
            continue
        team_a = teams.get(a)
        team_b = teams.get(b)
        if not team_a or not team_b:
            continue
        upcoming.append({"week": next_week, "team_a": team_a.team_name, "team_b": team_b.team_name})

    return {"results": results, "upcoming": upcoming}


def build_big_games(
    league_id: str,
    week: int,
    teams: dict[int, Team],
    standings: list[Team],
    league: dict,
    *,
    top_n: int = BIG_GAME_TOP_N,
    limit: int = BIG_GAME_COUNT,
    preview_week: Optional[int] = None,
    current_week_matchups: Optional[list[dict]] = None,
) -> dict:
    """Picks up to `limit` marquee matchups for the next upcoming week (see
    next_preview_week): both teams must be in the top `top_n` by standings, ranked by
    closest projected margin first (so picks are always genuinely close), with highest
    combined projected points as the tiebreaker. Requires Sleeper's undocumented
    projections endpoint -- returns "not available" rather than guessing if that data
    isn't there (e.g. during the preseason)."""
    next_week = preview_week if preview_week is not None else week + 1
    raw_next = (
        current_week_matchups if (next_week == week and current_week_matchups is not None) else get_matchups(
            league_id, next_week
        )
    )
    if not raw_next:
        return {"available": False, "games": []}

    season = str(league.get("season", ""))
    season_type = league.get("season_type") or "regular"
    projections = get_week_projections(season, next_week, season_type)
    if not projections:
        return {"available": False, "games": []}

    scoring_key = scoring_key_for_league(league)
    top_roster_ids = {t.roster_id for t in standings[:top_n]}

    by_matchup: dict[Any, list[dict]] = {}
    for m in raw_next:
        matchup_id = m.get("matchup_id")
        if matchup_id is None:
            continue
        by_matchup.setdefault(matchup_id, []).append(m)

    candidates = []
    for entries in by_matchup.values():
        if len(entries) != 2:
            continue
        a, b = entries
        if a["roster_id"] not in top_roster_ids or b["roster_id"] not in top_roster_ids:
            continue
        team_a = teams.get(a["roster_id"])
        team_b = teams.get(b["roster_id"])
        if not team_a or not team_b:
            continue
        proj_a = sum(
            projected_points_for_player(pid, projections, scoring_key) for pid in (a.get("starters") or [])
        )
        proj_b = sum(
            projected_points_for_player(pid, projections, scoring_key) for pid in (b.get("starters") or [])
        )
        if proj_a <= 0 and proj_b <= 0:
            continue
        candidates.append(
            {
                "team_a": team_a.team_name,
                "proj_a": round(proj_a, 1),
                "team_b": team_b.team_name,
                "proj_b": round(proj_b, 1),
                "margin": round(abs(proj_a - proj_b), 1),
                "combined": round(proj_a + proj_b, 1),
            }
        )

    if not candidates:
        return {"available": False, "games": []}

    candidates.sort(key=lambda c: (c["margin"], -c["combined"]))
    return {"available": True, "games": candidates[:limit]}


def compute_top_scorers(
    matchups: list[MatchupResult], players: dict, teams: dict[int, Team], limit: int = 5
) -> list[dict]:
    scorers = []
    for m in matchups:
        for t in m.teams:
            for player_id in t["starters"]:
                if player_id in (None, "0"):
                    continue
                pts = t["players_points"].get(player_id, 0) or 0
                if pts <= 0:
                    continue
                scorers.append(
                    {
                        "player": player_display_name(player_id, players),
                        "player_id": player_id,
                        "points": round(float(pts), 2),
                        "team": t["team"],
                    }
                )
    scorers.sort(key=lambda s: s["points"], reverse=True)
    return scorers[:limit]


def build_weekly_stats_packet(
    week: int,
    matchups: list[MatchupResult],
    standings: list[Team],
    closest_games: list[MatchupResult],
    top_scorers: list[dict],
    luck_index: list[dict],
    waivers: list[dict],
    *,
    hidden_teams: Optional[set[str]] = None,
    players: Optional[dict] = None,
) -> str:
    """Formats this week's real results into a plain-text block fed to the weekly
    awards prompt -- every number here comes straight from Sleeper, so the model
    has real material to roast instead of inventing stats. Teams in hidden_teams
    (lowercased names) never appear by name; a game against one is shown from
    the other team's side only, with the opponent unnamed, and a win over one
    only when it was within AWARDS_TANKER_CLOSE_MARGIN. Player labels drop the
    NFL team, since a fantasy team can share its abbreviation (e.g. "KC")."""
    hidden = hidden_teams or set()

    def _hidden(team_name: str) -> bool:
        return team_name.strip().lower() in hidden

    def _player(label: str) -> str:
        return re.sub(r" \((\w+) - \w+\)$", r" (\1)", label)

    def _game_line(m: MatchupResult) -> Optional[str]:
        winner, loser = m.winner, m.loser
        score = f"{winner['points']:.2f}-{loser['points']:.2f}"
        if _hidden(winner["team"]) and _hidden(loser["team"]):
            return None
        if _hidden(loser["team"]):
            if m.margin > AWARDS_TANKER_CLOSE_MARGIN:
                return None
            return f"- {winner['team']} beat their opponent by {m.margin:.2f} ({score})"
        if _hidden(winner["team"]):
            return f"- {loser['team']} lost to their opponent by {m.margin:.2f} ({score})"
        return (
            f"- {winner['team']} {winner['points']:.2f} def. {loser['team']} {loser['points']:.2f} "
            f"(margin {m.margin:.2f})"
        )

    lines = [f"Week {week} results:"]

    lines.append("\nMatchup results (winner, loser, scores, margin):")
    for m in matchups:
        if m.is_bye:
            t = m.teams[0]
            if not _hidden(t["team"]):
                lines.append(f"- {t['team']} had a bye ({t['points']:.2f} pts)")
            continue
        if not m.has_scores:
            continue
        line = _game_line(m)
        if line:
            lines.append(line)

    if closest_games:
        lines.append("\nClosest games this week:")
        for m in closest_games:
            line = _game_line(m)
            if line:
                lines.append(line)

    if top_scorers:
        lines.append("\nTop individual scorers this week (player: points, fantasy team that started them):")
        for s in top_scorers:
            lines.append(f"- {_player(s['player'])}: {s['points']:.2f} pts, started by {s['team']}")

    if players:
        lines.append("\nEach fantasy team's top 3 starters this week (only these teams started these players):")
        for m in matchups:
            if not m.has_scores and not m.is_bye:
                continue
            for t in m.teams:
                if _hidden(t["team"]):
                    continue
                best = sorted(
                    (pid for pid in t["starters"] if pid not in (None, "0")),
                    key=lambda pid: t["players_points"].get(pid) or 0,
                    reverse=True,
                )[:3]
                starters = ", ".join(
                    f"{_player(player_display_name(pid, players))} {float(t['players_points'].get(pid) or 0):.2f}"
                    for pid in best
                )
                lines.append(f"- {t['team']} ({t['points']:.2f} total): {starters}")

    lines.append("\nCurrent standings (record, points for, points against):")
    for t in standings:
        lines.append(f"- {t.team_name}: {t.record}, {t.fpts:.2f} PF, {t.fpts_against:.2f} PA")

    if luck_index:
        lines.append(
            "\nLuck index (all-play record vs. actual record; positive = lucky, negative = unlucky):"
        )
        for entry in luck_index:
            lines.append(
                f"- {entry['team']}: {entry['record']} actual, {entry['all_play_record']} all-play, "
                f"luck {entry['luck_delta']:+.1f}"
            )

    if waivers:
        lines.append("\nWaiver/free-agent moves this week:")
        for w in waivers:
            added = ", ".join(_player(a) for a in w["added"]) or "—"
            dropped = ", ".join(_player(d) for d in w["dropped"]) or "—"
            lines.append(f"- {w['team']} added {added}, dropped {dropped}")

    return "\n".join(lines)


def newest_model(headers: dict, *, family: str, exclude: str) -> Optional[str]:
    """Newest model id containing `family` that the API key can use, other than
    `exclude` -- the Models API lists the most recently released first."""
    try:
        resp = requests.get("https://api.anthropic.com/v1/models", headers=headers, params={"limit": 100}, timeout=30)
        resp.raise_for_status()
        models = resp.json().get("data") or []
    except (requests.RequestException, ValueError) as exc:
        print(f"Weekly awards: couldn't list models ({exc})", file=sys.stderr)
        return None
    return next((m["id"] for m in models if family in m.get("id", "") and m.get("id") != exclude), None)


def generate_weekly_awards(
    stats_packet: str, league_name: str, week: int, *, api_key: str, model: str = DEFAULT_AWARDS_MODEL
) -> Optional[str]:
    """Calls the Claude API to write a set of comedic, R-rated 'weekly awards' for
    the league from this week's real results. Never raises -- returns None on any
    failure (network, auth, rate limit, unexpected response shape), so a broken or
    missing API key just skips this section rather than breaking the whole send."""
    system_prompt = (
        "You write savage, foul-mouthed, R-rated fantasy football \"weekly awards\" "
        "for a private home league newsletter. Every reader is a consenting adult "
        "friend in the league who expects to get roasted by name. Match this voice "
        "exactly -- profanity, sexual innuendo, direct \"you\" address, short punchy "
        "sentences, dry sarcasm -- here is a sample of the house style from a "
        "similar league's draft-day awards:\n\n" + AWARDS_STYLE_SAMPLE
    )
    user_prompt = (
        f'Write this week\'s awards for "{league_name}", Week {week}. Use ONLY the '
        "real stats below -- every joke must be grounded in an actual number or "
        "result, never invented. These stats already exclude any team that isn't "
        "competing this season -- treat the teams listed below as the entire "
        "league; don't mention or reference any team that doesn't appear in the "
        "stats. Some results say a team beat or lost to \"their opponent\" "
        "without naming them -- roast the named team's own score and margin, "
        "but never speculate about who the opponent was, call them tanking or "
        "inactive, or remark that the opponent is unnamed. If a team's game isn't in "
        "the matchup results, don't talk about whether it won or lost or by how "
        "much -- roast its score or other stats instead. Never say a team's "
        "data, matchup, or stats are missing, limited, or unavailable -- if "
        "something isn't in the stats, just don't bring it up. Never mention bench "
        "points or points left on the bench -- a bench player only replaces a "
        "starter who also scores, so a bench total isn't points lost. Every name "
        "in the stats is a fantasy team in this league, even one that looks like "
        "an NFL team abbreviation (e.g. \"KC\"). A player belongs ONLY to the "
        "fantasy team the stats list them under -- never credit a player to any "
        "other team. Use numbers exactly as given; never derive new ones (like an "
        "opponent's score) and pass them off as something else. Never write "
        "corrections, retractions or \"actually\" asides -- if you're not sure a "
        "fact is in the stats, leave it out. Cover every "
        "named team (each should get at least one "
        "mention across all the awards). Pick 8-12 award categories that fit what "
        "actually happened this week (blowout, nail-biter, luckiest win, unluckiest loss, best waiver pickup, etc. -- "
        "invent category names in the same spirit as the sample). Each award: an "
        "emoji+title heading, the winning team name, and 2-4 sentences of comedic "
        "roast copy. Plain text only, blank line between awards, no markdown "
        "formatting. You can riff on a team's own name for a joke when it's "
        "genuinely funny, but don't force a name-based pun into every single "
        "award -- that gimmick gets old fast. Most of the humor should come from "
        "the actual stat, not wordplay on the team name.\n\n"
        f"--- THIS WEEK'S REAL STATS ---\n{stats_packet}"
    )
    headers = {
        "x-api-key": api_key,
        "anthropic-version": ANTHROPIC_API_VERSION,
        "content-type": "application/json",
    }
    try:
        resp = requests.post(
            ANTHROPIC_API_BASE,
            headers=headers,
            json={
                "model": model,
                "max_tokens": AWARDS_MAX_TOKENS,
                "system": system_prompt,
                "messages": [{"role": "user", "content": user_prompt}],
                # No reasoning needed for a comedy-writing prompt, and Sonnet 5
                # thinks by default even with no "thinking" param at all --
                # explicitly off so max_tokens can't be silently eaten by
                # invisible thinking output instead of the actual awards text.
                "thinking": {"type": "disabled"},
            },
            timeout=60,
        )
        if resp.status_code == 404:
            # The configured model was retired. Retry once on the newest Sonnet
            # the key can use, so the awards keep working without a code change.
            # Newer models reject disabled thinking, so keep it on at low effort
            # with room in max_tokens for it.
            fallback = newest_model(headers, family="sonnet", exclude=model)
            if fallback:
                print(f"Weekly awards: {model} not found, retrying with {fallback}", file=sys.stderr)
                model = fallback
                resp = requests.post(
                    ANTHROPIC_API_BASE,
                    headers=headers,
                    json={
                        "model": model,
                        "max_tokens": AWARDS_FALLBACK_MAX_TOKENS,
                        "system": system_prompt,
                        "messages": [{"role": "user", "content": user_prompt}],
                        "output_config": {"effort": "low"},
                    },
                    timeout=180,
                )
        resp.raise_for_status()
        response_data = resp.json()
    except requests.RequestException as exc:
        print(f"Skipping weekly awards: Claude API request failed ({exc})", file=sys.stderr)
        return None

    try:
        parts = response_data.get("content") or []
        text = "".join(p.get("text", "") for p in parts if p.get("type") == "text").strip()
    except AttributeError:
        print("Skipping weekly awards: unexpected response shape from Claude API", file=sys.stderr)
        return None

    if not text:
        stop_reason = response_data.get("stop_reason")
        block_types = [p.get("type") for p in (response_data.get("content") or [])]
        print(
            f"Skipping weekly awards: empty response from Claude API "
            f"(stop_reason={stop_reason!r}, content block types={block_types!r})",
            file=sys.stderr,
        )
        return None

    print(f"Weekly awards: generated {len(text)} characters via {model}", file=sys.stderr)
    return text


def transaction_datetime(tx: dict) -> Optional[datetime]:
    ts = tx.get("status_updated") or tx.get("created")
    if ts is None:
        return None
    return datetime.fromtimestamp(ts / 1000, tz=timezone.utc)


def build_trade_entries(
    raw_transactions: list[dict], teams: dict[int, Team], players: dict, *, current_season: int
) -> list[dict]:
    """Builds one entry per completed trade (each team's received items/value, the
    winner, and the value_diff) -- unranked and untruncated. summarize_transactions
    ranks and caps this to TRADE_DISPLAY_LIMIT for the weekly Trades section; the
    Best GM leaderboard instead sums every entry's net swing across a much longer
    window, so it needs the full list."""

    def team_name_for(rid: int) -> str:
        team = teams.get(rid)
        return team.team_name if team else f"Team {rid}"

    entries = []
    for tx in raw_transactions:
        if tx.get("status") != "complete" or tx.get("type") != "trade":
            continue
        roster_ids = tx.get("roster_ids") or []
        adds = tx.get("adds") or {}
        drops = tx.get("drops") or {}
        draft_picks = tx.get("draft_picks") or []
        waiver_budget = tx.get("waiver_budget") or []
        when = transaction_datetime(tx)

        per_team: dict[int, dict] = {rid: {"received": [], "sent": []} for rid in roster_ids}
        asset_values: dict[int, list[float]] = {rid: [] for rid in roster_ids}
        for player_id, rid in adds.items():
            per_team.setdefault(rid, {"received": [], "sent": []})
            per_team[rid]["received"].append(
                {"label": player_display_name(player_id, players), "player_id": player_id}
            )
            asset_values.setdefault(rid, []).append(trade_player_value(player_id, players))
        for player_id, rid in drops.items():
            per_team.setdefault(rid, {"received": [], "sent": []})
            per_team[rid]["sent"].append(player_display_name(player_id, players))
        for pick in draft_picks:
            owner_rid = pick.get("owner_id")
            prev_owner_rid = pick.get("previous_owner_id")
            pick_desc = f"{pick.get('season')} Round {pick.get('round')} pick"
            value = pick_value(pick.get("season"), pick.get("round"), current_season)
            if owner_rid in per_team:
                per_team[owner_rid]["received"].append({"label": pick_desc, "player_id": None})
                asset_values.setdefault(owner_rid, []).append(value)
            if prev_owner_rid in per_team:
                per_team[prev_owner_rid]["sent"].append(pick_desc)
        for wb in waiver_budget:
            sender = wb.get("sender")
            receiver = wb.get("receiver")
            amount = wb.get("amount") or 0
            desc = f"${amount} FAAB"
            if receiver in per_team:
                per_team[receiver]["received"].append({"label": desc, "player_id": None})
                asset_values.setdefault(receiver, []).append(amount * FAAB_VALUE_PER_DOLLAR)
            if sender in per_team:
                per_team[sender]["sent"].append(desc)

        for rid, info in per_team.items():
            info["received_value"] = package_value(asset_values.get(rid, []))
        team_info = {team_name_for(rid): info for rid, info in per_team.items()}
        ranked = sorted(team_info.items(), key=lambda kv: kv[1]["received_value"], reverse=True)
        if len(ranked) >= 2:
            winner_name, winner_info = ranked[0]
            value_diff = winner_info["received_value"] - ranked[1][1]["received_value"]
        else:
            winner_name, value_diff = None, 0.0
        total_value = sum(info["received_value"] for info in team_info.values())

        entries.append(
            {
                "teams": team_info,
                "when": when,
                "winner": winner_name if value_diff > 50 else None,
                "value_diff": round(value_diff),
                "total_value": round(total_value),
            }
        )
    return entries


def summarize_transactions(
    raw_transactions: list[dict], teams: dict[int, Team], players: dict, *, current_season: int
) -> dict:
    trades = build_trade_entries(raw_transactions, teams, players, current_season=current_season)
    waivers = []

    for tx in raw_transactions:
        if tx.get("status") != "complete":
            continue
        tx_type = tx.get("type")
        if tx_type not in ("waiver", "free_agent"):
            continue
        roster_ids = tx.get("roster_ids") or []
        adds = tx.get("adds") or {}
        drops = tx.get("drops") or {}
        when = transaction_datetime(tx)

        def team_name_for(rid: int) -> str:
            team = teams.get(rid)
            return team.team_name if team else f"Team {rid}"

        rid = roster_ids[0] if roster_ids else None
        added = [player_display_name(pid, players) for pid in adds]
        dropped = [player_display_name(pid, players) for pid in drops]
        faab = tx.get("settings", {}).get("waiver_bid") if tx.get("settings") else None
        waivers.append(
            {
                "team": team_name_for(rid) if rid is not None else "Unknown",
                "type": TRANSACTION_TYPE_LABELS.get(tx_type, tx_type),
                "added": added,
                "dropped": dropped,
                "faab": faab,
                "when": when,
            }
        )

    if trades:
        n = len(trades)

        def rank_by(key) -> list[int]:
            # Highest value gets n points, lowest gets 1 -- same rank-blend approach
            # as build_power_rankings, so disparity and size contribute comparably
            # despite being on very different scales.
            order = sorted(range(n), key=lambda i: key(trades[i]), reverse=True)
            scores = [0] * n
            for rank, i in enumerate(order):
                scores[i] = n - rank
            return scores

        disparity_rank = rank_by(lambda t: t["value_diff"])
        size_rank = rank_by(lambda t: t["total_value"])
        for i, t in enumerate(trades):
            t["combined_score"] = disparity_rank[i] + size_rank[i]
        trades.sort(key=lambda t: t["combined_score"], reverse=True)
        trades = trades[:TRADE_DISPLAY_LIMIT]

    waivers.sort(key=lambda w: w["when"] or datetime.min.replace(tzinfo=timezone.utc))
    return {"trades": trades, "waivers": waivers}


def build_top_waiver_pickups(
    raw_season_transactions: list[dict], teams: dict[int, Team], players: dict, *, limit: int = 5
) -> list[dict]:
    """Top waiver/free-agent pickups by current player value (Sleeper's own
    rankings), tracked across the whole season so far -- not just this week's
    moves. FAAB spent is ignored entirely, per the ask: this is about who found
    the best player, not who paid the least for them. A player added more than
    once (e.g. dropped and re-added, or claimed off another roster) is only
    kept once, crediting whichever pickup was most recent."""
    best_by_player: dict[str, dict] = {}
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    for tx in raw_season_transactions:
        if tx.get("status") != "complete" or tx.get("type") not in ("waiver", "free_agent"):
            continue
        roster_ids = tx.get("roster_ids") or []
        rid = roster_ids[0] if roster_ids else None
        team = teams.get(rid)
        when = transaction_datetime(tx)
        for player_id in tx.get("adds") or {}:
            value = player_value(player_id, players)
            if value <= 0:
                continue
            existing = best_by_player.get(player_id)
            if existing is not None and (existing["when"] or epoch) >= (when or epoch):
                continue
            best_by_player[player_id] = {
                "player": player_display_name(player_id, players),
                "player_id": player_id,
                "team": team.team_name if team else "Unknown",
                "value": round(value),
                "when": when,
            }
    ranked = sorted(best_by_player.values(), key=lambda p: p["value"], reverse=True)
    return ranked[:limit]


def format_day(dt: Optional[datetime]) -> str:
    if dt is None:
        return "Unknown date"
    return f"{dt.strftime('%A, %B')} {dt.day}"


def group_waivers_by_day(waivers: list[dict]) -> list[tuple[str, list[dict]]]:
    """Group chronologically-sorted waiver moves under their calendar day."""
    days: list[tuple[str, list[dict]]] = []
    for w in waivers:
        day_label = format_day(w["when"])
        if days and days[-1][0] == day_label:
            days[-1][1].append(w)
        else:
            days.append((day_label, [w]))
    return days


def build_standings(teams: dict[int, Team]) -> list[Team]:
    return sorted(teams.values(), key=lambda t: (-t.wins, t.losses, -t.fpts))


def build_divisional_standings(teams: dict[int, Team], league: dict) -> Optional[list[dict]]:
    """Groups standings by Sleeper division, named from the league's own division_N
    metadata. Returns None if the league doesn't have real divisions configured (fewer
    than 2), so callers can fall back to one combined standings table."""
    num_divisions = int((league.get("settings") or {}).get("divisions") or 0)
    if num_divisions < 2:
        return None

    groups: dict[int, list[Team]] = {}
    for team in teams.values():
        if team.division is None:
            continue
        groups.setdefault(team.division, []).append(team)
    if len(groups) < 2:
        return None

    metadata = league.get("metadata") or {}
    divisions = []
    for div_num in sorted(groups):
        name = metadata.get(f"division_{div_num}") or f"Division {div_num}"
        ranked = sorted(groups[div_num], key=lambda t: (-t.wins, t.losses, -t.fpts))
        divisions.append({"name": name, "standings": ranked})
    return divisions


def build_weekly_scores(league_id: str, through_week: int, teams: dict[int, Team]) -> list[dict[int, float]]:
    """Per-team point totals for every completed week from 1 through through_week,
    skipping any week with no real scores yet. Standings alone (wins/losses/fpts,
    from Sleeper's roster settings) aren't enough for Luck Index or Power Rankings --
    both need each team's week-by-week scoring, not just the current week's matchups
    or the season-to-date totals."""
    weekly = []
    for w in range(1, through_week + 1):
        results = build_matchup_results(get_matchups(league_id, w), teams)
        if not any(m.has_scores for m in results):
            continue
        week_scores = {t["roster_id"]: t["points"] for m in results for t in m.teams}
        weekly.append(week_scores)
    return weekly


def build_luck_index(teams: dict[int, Team], weekly_scores: list[dict[int, float]]) -> list[dict]:
    """All-play record: for every week, compares each team's score against every
    other team's score that same week (not just their actual opponent), then
    compares the resulting all-play win total to their actual record. A team doing
    much better in real standings than their all-play record suggests has been
    winning close games / catching favorable matchups; much worse suggests the
    opposite."""
    if not weekly_scores:
        return []
    all_play_wins = {rid: 0 for rid in teams}
    all_play_losses = {rid: 0 for rid in teams}
    for week_scores in weekly_scores:
        roster_ids = list(week_scores.keys())
        for rid in roster_ids:
            score = week_scores[rid]
            for other_id in roster_ids:
                if other_id == rid:
                    continue
                if score > week_scores[other_id]:
                    all_play_wins[rid] += 1
                elif score < week_scores[other_id]:
                    all_play_losses[rid] += 1

    entries = []
    for rid, team in teams.items():
        aw, al = all_play_wins.get(rid, 0), all_play_losses.get(rid, 0)
        all_play_pct = aw / (aw + al) if (aw + al) else 0.0
        actual_games = team.wins + team.losses
        actual_pct = team.wins / actual_games if actual_games else 0.0
        entries.append(
            {
                "team": team.team_name,
                "avatar_url": team.avatar_url,
                "record": team.record,
                "all_play_record": f"{aw}-{al}",
                "luck_delta": round((actual_pct - all_play_pct) * 100, 1),
            }
        )
    entries.sort(key=lambda e: e["luck_delta"], reverse=True)
    return entries


def build_power_rankings(
    teams: dict[int, Team], weekly_scores: list[dict[int, float]], *, recent_weeks: int = 3
) -> list[dict]:
    """Blends three signals into one score per team: win percentage, total points
    scored, and average score over the most recent weeks -- so it surfaces who's
    actually playing well right now, not just who has the best record so far.
    Each signal is converted to a rank (best team in the league gets N points,
    worst gets 1) before blending, so the three signals -- record, season points,
    recent points -- carry roughly equal weight despite being on different scales."""
    roster_ids = list(teams.keys())
    n = len(roster_ids)
    if n == 0:
        return []

    def rank_score(values: dict[int, float]) -> dict[int, float]:
        ordered = sorted(roster_ids, key=lambda rid: values.get(rid, 0.0), reverse=True)
        return {rid: n - i for i, rid in enumerate(ordered)}

    win_pct = {
        rid: (teams[rid].wins / (teams[rid].wins + teams[rid].losses) if (teams[rid].wins + teams[rid].losses) else 0.0)
        for rid in roster_ids
    }
    total_fpts = {rid: teams[rid].fpts for rid in roster_ids}
    recent = weekly_scores[-recent_weeks:] if weekly_scores else []
    recent_avg = {}
    for rid in roster_ids:
        scores = [wk[rid] for wk in recent if rid in wk]
        recent_avg[rid] = sum(scores) / len(scores) if scores else 0.0

    record_score, points_score, form_score = rank_score(win_pct), rank_score(total_fpts), rank_score(recent_avg)

    entries = []
    for rid in roster_ids:
        entries.append(
            {
                "team": teams[rid].team_name,
                "avatar_url": teams[rid].avatar_url,
                "record": teams[rid].record,
                "recent_avg": round(recent_avg[rid], 1),
                "score": record_score[rid] + points_score[rid] + form_score[rid],
            }
        )
    entries.sort(key=lambda e: (-e["score"], -e["recent_avg"]))
    return entries


def _bracket_order(size: int) -> list[int]:
    """Standard seed order for a bracket of `size` slots (a power of two), e.g.
    8 -> [1, 8, 4, 5, 2, 7, 3, 6], so 1 and 2 can only meet in the final."""
    order = [1]
    while len(order) < size:
        n = len(order) * 2
        order = [s for seed in order for s in (seed, n + 1 - seed)]
    return order


def playoff_weeks(league: dict) -> dict[int, int]:
    """Each playoff week mapped to its round (1 = first round). Rounds come from
    the bracket size; Sleeper's playoff_round_type 1 makes only the final two
    weeks long and 2 makes every round two weeks long."""
    settings = league.get("settings") or {}
    start = int(settings.get("playoff_week_start") or 0)
    teams = int(settings.get("playoff_teams") or 0)
    if start <= 0 or teams < 2:
        return {}
    rounds = (teams - 1).bit_length()
    round_type = int(settings.get("playoff_round_type") or 0)
    weeks, week = {}, start
    for r in range(1, rounds + 1):
        for _ in range(2 if round_type == 2 or (round_type == 1 and r == rounds) else 1):
            weeks[week] = r
            week += 1
    return weeks


def playoff_round_label(league: dict, week: int) -> Optional[str]:
    """'Playoffs', 'Semifinals' or 'Finals' for a playoff week, else None."""
    weeks = playoff_weeks(league)
    if week not in weeks:
        return None
    rounds = max(weeks.values())
    if weeks[week] == rounds:
        return "Finals"
    if weeks[week] == rounds - 1:
        return "Semifinals"
    return "Playoffs"


def playoff_issue_label(league: dict, week: int) -> Optional[str]:
    """Title label for the newsletter recapping `week`. Each issue leads into the
    next week's games, so it's named for the round coming up: the issue before
    the first playoff week is "Playoffs", and so on through "Finals". The issue
    recapping the title game is "Championship"."""
    upcoming = playoff_round_label(league, week + 1)
    if upcoming:
        return upcoming
    weeks = playoff_weeks(league)
    if weeks and week == max(weeks):
        return "Championship"
    return None


def remaining_schedule(league_id: str, teams: dict[int, Team], first_week: int, playoff_start: int) -> list[list[tuple]]:
    """Head-to-head pairs for each regular-season week from first_week up to (not
    including) playoff_start, straight from Sleeper's own schedule."""
    schedule = []
    for w in range(first_week, playoff_start):
        by_matchup: dict[Any, list[int]] = {}
        for m in get_matchups(league_id, w):
            if m.get("matchup_id") is not None and m.get("roster_id") in teams:
                by_matchup.setdefault(m["matchup_id"], []).append(m["roster_id"])
        schedule.append([tuple(pair) for pair in by_matchup.values() if len(pair) == 2])
    return schedule


def team_score_model(
    league_id: str, league: dict, teams: dict[int, Team], weekly_scores: list[dict[int, float]], *, preview_week: int
) -> tuple[dict[int, float], dict[int, float]]:
    """Each team's expected weekly score and spread, as used by Championship Odds
    and Next Week's Win Odds: recency-weighted scoring shrunk toward the league
    average, blended with Sleeper's projection for its current starters."""
    projected: dict[int, float] = {}
    projections = get_week_projections(
        str(league.get("season", "")), preview_week, league.get("season_type") or "regular"
    )
    if projections:
        scoring_key = scoring_key_for_league(league)
        for m in get_matchups(league_id, preview_week):
            rid = m.get("roster_id")
            if rid in teams:
                projected[rid] = sum(
                    projected_points_for_player(pid, projections, scoring_key) for pid in (m.get("starters") or [])
                )

    all_scores = [s for wk in weekly_scores for s in wk.values()]
    league_mean = sum(all_scores) / len(all_scores)
    history = {rid: [wk[rid] for wk in weekly_scores if rid in wk] for rid in teams}
    residuals = [s - sum(h) / len(h) for h in history.values() if h for s in h]
    pooled_var = sum(r * r for r in residuals) / len(residuals) if residuals else 0.0
    pooled_var = pooled_var or CHAMPIONSHIP_DEFAULT_SD**2

    mean, sd = {}, {}
    for rid, scores in history.items():
        n = len(scores)
        weights = [CHAMPIONSHIP_RECENCY_DECAY ** (n - 1 - i) for i in range(n)]
        hist_mean = (sum(w * s for w, s in zip(weights, scores)) + CHAMPIONSHIP_SHRINK_WEEKS * league_mean) / (
            sum(weights) + CHAMPIONSHIP_SHRINK_WEEKS
        )
        if projected.get(rid, 0) > 0:
            hist_mean = (1 - CHAMPIONSHIP_PROJECTION_WEIGHT) * hist_mean + CHAMPIONSHIP_PROJECTION_WEIGHT * projected[rid]
        mean[rid] = hist_mean
        own_var = sum((s - sum(scores) / n) ** 2 for s in scores) / n if n else pooled_var
        sd[rid] = math.sqrt((own_var * n + pooled_var * CHAMPIONSHIP_SHRINK_WEEKS * 2) / (n + CHAMPIONSHIP_SHRINK_WEEKS * 2))
    return mean, sd


def win_bounds(teams: dict[int, Team], schedule: list[list[tuple]]) -> tuple[dict[int, float], dict[int, float]]:
    """Each team's current wins and the most it could finish with if it won out."""
    now_wins = {rid: t.wins + 0.5 * t.ties for rid, t in teams.items()}
    max_wins = dict(now_wins)
    for games in schedule:
        for a, b in games:
            max_wins[a] += 1
            max_wins[b] += 1
    return now_wins, max_wins


# Mathematical clinch/elimination, independent of any simulation: a team has
# clinched N spots if fewer than N rivals could even reach its current win total
# (it loses out, they win out); it's eliminated if at least playoff_teams rivals
# already have more wins than it could finish with. Win ties count against
# clinching, since points-for could break them either way.
def has_clinched(rid: int, spots: int, now_wins: dict[int, float], max_wins: dict[int, float]) -> bool:
    return spots > 0 and sum(1 for o in now_wins if o != rid and max_wins[o] >= now_wins[rid]) < spots


def is_eliminated(rid: int, playoff_teams: int, now_wins: dict[int, float], max_wins: dict[int, float]) -> bool:
    return sum(1 for o in now_wins if o != rid and now_wins[o] > max_wins[rid]) >= playoff_teams


def build_championship_odds(
    league_id: str,
    league: dict,
    teams: dict[int, Team],
    weekly_scores: list[dict[int, float]],
    *,
    preview_week: int,
    previous_title_pct: Optional[dict[str, float]] = None,
    sims: int = CHAMPIONSHIP_SIMULATIONS,
) -> Optional[dict]:
    """Monte Carlo playoff/title odds: simulates the rest of the regular season from
    Sleeper's real remaining schedule, seeds the league's own playoff field (record,
    then points for), and plays out the bracket, `sims` times. Each team's weekly
    score is drawn from a normal distribution: the mean blends its recency-weighted
    scoring (shrunk toward the league average) with Sleeper's projection for its
    current starters, so trades and injuries register immediately; the spread is its
    own week-to-week variance, shrunk toward the league's. Returns None once the
    regular season is over or there's nothing to simulate yet."""
    settings = league.get("settings") or {}
    playoff_teams = int(settings.get("playoff_teams") or 0)
    playoff_start = int(settings.get("playoff_week_start") or 0)
    if not weekly_scores or playoff_teams < 2 or len(teams) < playoff_teams or preview_week >= playoff_start:
        return None

    schedule = remaining_schedule(league_id, teams, preview_week, playoff_start)
    mean, sd = team_score_model(league_id, league, teams, weekly_scores, preview_week=preview_week)

    size = 1 << (playoff_teams - 1).bit_length()
    order = _bracket_order(size)
    byes = size - playoff_teams
    rng = random.Random(f"{league_id}-{league.get('season')}-{preview_week}")
    made, bye, title = ({rid: 0 for rid in teams} for _ in range(3))

    now_wins, max_wins = win_bounds(teams, schedule)

    def clinched(rid: int, spots: int) -> bool:
        return has_clinched(rid, spots, now_wins, max_wins)

    def eliminated(rid: int) -> bool:
        return is_eliminated(rid, playoff_teams, now_wins, max_wins)

    for _ in range(sims):
        wins = {rid: t.wins + 0.5 * t.ties for rid, t in teams.items()}
        pf = {rid: t.fpts for rid, t in teams.items()}
        for games in schedule:
            for a, b in games:
                pa, pb = rng.gauss(mean[a], sd[a]), rng.gauss(mean[b], sd[b])
                pf[a] += pa
                pf[b] += pb
                wins[a if pa > pb else b] += 1
        seeds = sorted(teams, key=lambda rid: (-wins[rid], -pf[rid]))[:playoff_teams]
        for i, rid in enumerate(seeds):
            made[rid] += 1
            if i < byes:
                bye[rid] += 1
        slots = [seeds[s - 1] if s <= playoff_teams else None for s in order]
        while len(slots) > 1:
            nxt = []
            for a, b in zip(slots[::2], slots[1::2]):
                if a is None or b is None:
                    nxt.append(b if a is None else a)
                else:
                    nxt.append(a if rng.gauss(mean[a], sd[a]) > rng.gauss(mean[b], sd[b]) else b)
            slots = nxt
        title[slots[0]] += 1

    rows = []
    for rid, t in teams.items():
        title_pct = 100 * title[rid] / sims
        prev = (previous_title_pct or {}).get(t.team_name)
        rows.append(
            {
                "team": t.team_name,
                "avatar_url": t.avatar_url,
                "record": t.record,
                "playoff_pct": 100 * made[rid] / sims,
                "bye_pct": 100 * bye[rid] / sims,
                "title_pct": title_pct,
                "delta": None if prev is None else title_pct - prev,
                "clinched": clinched(rid, playoff_teams),
                "bye_clinched": clinched(rid, byes),
                "eliminated": eliminated(rid),
            }
        )
    rows.sort(key=lambda r: (-r["playoff_pct"], -r["title_pct"]))
    movers = [r for r in rows if r["delta"] is not None and abs(r["delta"]) >= 1]
    return {
        "teams": rows,
        "playoff_teams": playoff_teams,
        "has_byes": byes > 0,
        "has_previous": bool(previous_title_pct),
        "sims": sims,
        "remaining_weeks": len(schedule),
        "biggest_mover": max(movers, key=lambda r: abs(r["delta"])) if movers else None,
    }


def player_age(player_id: str, players: dict, on: Optional[date] = None) -> Optional[int]:
    birth = (players.get(player_id) or {}).get("birth_date")
    if not birth:
        return None
    try:
        y, m, d = map(int, birth.split("-"))
    except ValueError:
        return None
    on = on or datetime.now(timezone.utc).date()
    return on.year - y - ((on.month, on.day) < (m, d))


def age_multiplier(position: Optional[str], age: Optional[int]) -> float:
    curve = AGE_CURVES.get(position or "")
    if not curve or age is None:
        return 1.0
    if age < min(curve):
        return 1.0
    return curve.get(age, AGE_CURVE_FLOOR[position])


def projected_player_value(player_id: str, players: dict, years_ahead: int) -> float:
    """Today's trade value aged forward: young players grow toward YOUTH_PEAK_AGE,
    then each position's age curve takes over."""
    base = trade_player_value(player_id, players)
    pos = (players.get(player_id) or {}).get("position")
    age = player_age(player_id, players)
    if age is None:
        return base
    growth_years = max(0, min(years_ahead, YOUTH_PEAK_AGE - age))
    grown = min(TRADE_VALUE_MAX, base * (1 + YOUTH_GROWTH) ** growth_years)
    return grown * age_multiplier(pos, age + years_ahead)


def _best_lineup_value(entries: list[tuple[str, float, str]]) -> tuple[float, list[str]]:
    pool = sorted(entries, key=lambda e: e[1], reverse=True)
    used: set[str] = set()
    total = 0.0
    for slot in ("QB", "RB", "RB", "WR", "WR", "TE", "FLEX", "FLEX"):
        allowed = ("RB", "WR", "TE") if slot == "FLEX" else (slot,)
        pick = next((e for e in pool if e[0] not in used and e[2] in allowed), None)
        if pick:
            used.add(pick[0])
            total += pick[1]
    return total, list(used)


def build_dynasty_outlook(
    league_id: str, league: dict, rosters: list[dict], teams: dict[int, Team], players: dict
) -> Optional[dict]:
    """Ranks rosters on how good they'll be over the next three seasons: each team's
    best starting lineup is re-valued per season with projected_player_value, then
    blended (OUTLOOK_YEAR_WEIGHTS) with the value of the future picks it owns."""
    try:
        season = int(league.get("season"))
    except (TypeError, ValueError):
        return None
    years = [season + k for k in (1, 2, 3)]
    rounds = int((league.get("settings") or {}).get("draft_rounds") or 3)

    owner = {(y, r, rid): rid for y in years for r in range(1, rounds + 1) for rid in teams}
    for tp in get_traded_picks(league_id):
        try:
            key = (int(tp["season"]), int(tp["round"]), tp["roster_id"])
        except (KeyError, TypeError, ValueError):
            continue
        if key in owner:
            owner[key] = tp.get("owner_id")
    owned: dict[int, list[tuple[int, int]]] = {rid: [] for rid in teams}
    for (y, r, _orig), rid in owner.items():
        if rid in owned:
            owned[rid].append((y, r))

    rows = []
    for roster in rosters:
        rid = roster.get("roster_id")
        if rid not in teams:
            continue
        pids = [
            p for p in (roster.get("players") or [])
            if (players.get(p) or {}).get("position") in ("QB", "RB", "WR", "TE")
        ]
        lineup_values, starters_next = [], []
        for k in (1, 2, 3):
            entries = [(p, projected_player_value(p, players, k), players[p]["position"]) for p in pids]
            total, starters = _best_lineup_value(entries)
            lineup_values.append(total)
            if k == 1:
                starters_next = starters
        ages = [a for a in (player_age(p, players) for p in starters_next) if a is not None]
        pick_value_total = sum(pick_value(y, r, season) for y, r in owned[rid])
        rows.append(
            {
                "team": teams[rid].team_name,
                "avatar_url": teams[rid].avatar_url,
                "lineup": lineup_values,
                "firsts": sum(1 for _y, r in owned[rid] if r == 1),
                "avg_age": sum(ages) / len(ages) if ages else None,
                "raw": sum(w * v for w, v in zip(OUTLOOK_YEAR_WEIGHTS, lineup_values))
                + OUTLOOK_PICK_WEIGHT * pick_value_total,
            }
        )
    if not rows:
        return None

    best_by_year = [max(r["lineup"][i] for r in rows) or 1 for i in range(3)]
    best_raw = max(r["raw"] for r in rows) or 1
    rows.sort(key=lambda r: r["raw"], reverse=True)
    for i, r in enumerate(rows):
        r["outlook"] = round(100 * r["raw"] / best_raw)
        r["year_scores"] = [round(100 * r["lineup"][k] / best_by_year[k]) for k in range(3)]
        trend = r["lineup"][2] / r["lineup"][0] if r["lineup"][0] else 1.0
        if i < OUTLOOK_TOP_TIER:
            r["window"] = "🟢 Built to last" if trend >= 0.85 else "🟡 Win now"
        elif trend < 0.8:
            r["window"] = "🔴 Aging out"
        elif r["firsts"] >= 4 or (r["avg_age"] is not None and r["avg_age"] <= 24.5):
            r["window"] = "🔵 Rebuilding"
        else:
            r["window"] = "⚪ Middle of the pack"
    return {"years": years, "teams": rows}


# Optional extra sections (--extra-sections). Each builder returns one generic
# table section -- {"title", "caption", "header", "rows", plus optional "notes",
# "empty", and per-row "logos"/"headshots" for one column in HTML} -- rendered
# the same way by both renderers, or None when there's nothing to show yet.
def _section(title: str, caption: str, header: list[str], rows: list[list[str]], **extra: Any) -> dict:
    return {"title": title, "caption": caption, "header": header, "rows": rows, **extra}


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _short_player(player_id: str, players: dict) -> str:
    p = players.get(player_id) or {}
    name = p.get("full_name") or f"{p.get('first_name', '')} {p.get('last_name', '')}".strip() or player_id
    return f"{name} ({p.get('position') or '?'})"


def build_win_odds_section(
    league_id: str, league: dict, teams: dict[int, Team], weekly_scores: list[dict[int, float]], *, preview_week: int
) -> Optional[dict]:
    """Head-to-head win probability for every upcoming game, from the same score
    model as Championship Odds: P(A beats B) for two normal scores."""
    if not weekly_scores:
        return None
    mean, sd = team_score_model(league_id, league, teams, weekly_scores, preview_week=preview_week)
    by_matchup: dict[Any, list[int]] = {}
    for m in get_matchups(league_id, preview_week):
        if m.get("matchup_id") is not None and m.get("roster_id") in mean:
            by_matchup.setdefault(m["matchup_id"], []).append(m["roster_id"])
    games = []
    for a, b in (pair for pair in by_matchup.values() if len(pair) == 2):
        p_a = 0.5 * (1 + math.erf((mean[a] - mean[b]) / math.sqrt(2 * (sd[a] ** 2 + sd[b] ** 2))))
        fav, dog, p = (a, b, p_a) if p_a >= 0.5 else (b, a, 1 - p_a)
        games.append((fav, dog, 100 * p))
    if not games:
        return None
    games.sort(key=lambda g: g[2])
    rows = [
        [teams[f].team_name, _pct_label(p), teams[d].team_name, _pct_label(100 - p), f"{mean[f]:.0f}–{mean[d]:.0f}"]
        for f, d, p in games
    ]
    lock, upset = games[-1], games[0]
    notes = [
        f"🔒 Lock of the week: {teams[lock[0]].team_name} ({_pct_label(lock[2])}).",
        f"🚨 Upset alert: {teams[upset[1]].team_name} has a {_pct_label(100 - upset[2])} shot against {teams[upset[0]].team_name}.",
    ]
    return _section(
        f"🎲 Week {preview_week} Win Odds",
        "Each team's chance to win its upcoming game, from the same model as Championship Odds "
        "(scoring so far with recent weeks counting more, plus Sleeper's projections for its current "
        "starters). Closest games first.",
        ["Favorite", "Win %", "Underdog", "Win %", "Expected score"],
        rows,
        notes=notes,
    )


INJURY_STATUS_ORDER = ("Out", "IR", "Sus", "PUP", "Doubtful", "Questionable")


def build_injury_report_section(
    league_id: str, teams: dict[int, Team], players: dict, *, preview_week: int
) -> Optional[dict]:
    """Every starter currently set in an upcoming lineup who carries an injury
    designation on Sleeper -- the lineup each manager has set right now."""
    rows, logos, headshots = [], [], []
    entries = []
    for m in get_matchups(league_id, preview_week):
        rid = m.get("roster_id")
        if rid not in teams:
            continue
        for pid in m.get("starters") or []:
            status = (players.get(pid) or {}).get("injury_status")
            if status in INJURY_STATUS_ORDER:
                entries.append((teams[rid], pid, status))
    if not entries:
        return _section(
            f"🚑 Injury Report (Week {preview_week})", "", [], [],
            empty="No starters with an injury designation in anyone's lineup right now.",
        )
    entries.sort(key=lambda e: (e[0].team_name.lower(), INJURY_STATUS_ORDER.index(e[2])))
    for team, pid, status in entries:
        rows.append([team.team_name, _short_player(pid, players), status])
        logos.append(team.avatar_url)
        headshots.append(pid)
    return _section(
        f"🚑 Injury Report (Week {preview_week})",
        "Starters in each manager's current lineup with an injury designation on Sleeper. Check these "
        "before kickoff.",
        ["Team", "Starter", "Status"],
        rows,
        logos=logos,
        logo_col=0,
        headshots=headshots,
        headshot_col=1,
    )


def build_projection_busters_section(
    league: dict, matchups: list[MatchupResult], players: dict, *, week: int, limit: int = 5
) -> Optional[dict]:
    """This week's starters who beat or missed their Sleeper projection by the most."""
    projections = get_week_projections(str(league.get("season", "")), week, league.get("season_type") or "regular")
    if not projections:
        return None
    scoring_key = scoring_key_for_league(league)
    entries, team_diffs = [], []
    for m in matchups:
        for t in m.teams:
            team_proj = 0.0
            for pid in t["starters"]:
                proj = projected_points_for_player(pid, projections, scoring_key)
                team_proj += proj
                if proj <= 0:
                    continue
                actual = float(t["players_points"].get(pid) or 0)
                entries.append((pid, t["team"], proj, actual))
            if team_proj > 0:
                team_diffs.append((t["team"], t["points"] - team_proj))
    if not entries:
        return None
    entries.sort(key=lambda e: e[3] - e[2], reverse=True)
    chosen = [("📈 Boom", e) for e in entries[:limit]] + [("📉 Bust", e) for e in reversed(entries[-limit:])]
    rows = [
        [label, _short_player(pid, players), team, f"{proj:.1f}", f"{actual:.1f}", f"{actual - proj:+.1f}"]
        for label, (pid, team, proj, actual) in chosen
    ]
    notes = []
    if team_diffs:
        best = max(team_diffs, key=lambda d: d[1])
        worst = min(team_diffs, key=lambda d: d[1])
        notes.append(
            f"Beat its projection by the most: {best[0]} ({best[1]:+.1f}). "
            f"Missed by the most: {worst[0]} ({worst[1]:+.1f})."
        )
    return _section(
        "🎯 Projection Busters",
        f"Week {week} starters vs. Sleeper's own projection for them.",
        ["", "Player", "Manager", "Projected", "Scored", "+/-"],
        rows,
        notes=notes,
        headshots=[pid for _label, (pid, *_rest) in chosen],
        headshot_col=1,
    )


def build_hot_cold_section(
    teams: dict[int, Team], weekly_scores: list[dict[int, float]], *, recent_weeks: int = 3
) -> Optional[dict]:
    """Last-few-weeks scoring average vs. season average, biggest risers first."""
    if len(weekly_scores) <= recent_weeks:
        return None
    entries = []
    for rid, team in teams.items():
        season = [wk[rid] for wk in weekly_scores if rid in wk]
        recent = [wk[rid] for wk in weekly_scores[-recent_weeks:] if rid in wk]
        if not season or not recent:
            continue
        season_avg, recent_avg = sum(season) / len(season), sum(recent) / len(recent)
        entries.append((team, season_avg, recent_avg, recent_avg - season_avg))
    entries.sort(key=lambda e: e[3], reverse=True)
    rows, logos = [], []
    for i, (team, season_avg, recent_avg, delta) in enumerate(entries):
        tag = "🔥" if i < 3 and delta > 0 else "🧊" if i >= len(entries) - 3 and delta < 0 else ""
        rows.append([f"{tag} {team.team_name}".strip(), f"{recent_avg:.1f}", f"{season_avg:.1f}", f"{delta:+.1f}"])
        logos.append(team.avatar_url)
    return _section(
        "🌡️ Hot & Cold",
        f"Each team's average over the last {recent_weeks} weeks vs. its season average.",
        ["Team", f"Last {recent_weeks} avg", "Season avg", "Change"],
        rows,
        logos=logos,
        logo_col=0,
    )


def build_playoff_picture_section(
    league_id: str,
    league: dict,
    teams: dict[int, Team],
    *,
    preview_week: int,
    championship_odds: Optional[dict] = None,
) -> Optional[dict]:
    """Seeds as of today, distance from the playoff cutline, and any team that can
    clinch (or be eliminated) with this week's result."""
    settings = league.get("settings") or {}
    playoff_teams = int(settings.get("playoff_teams") or 0)
    playoff_start = int(settings.get("playoff_week_start") or 0)
    if playoff_teams < 2 or len(teams) <= playoff_teams or preview_week >= playoff_start:
        return None
    schedule = remaining_schedule(league_id, teams, preview_week, playoff_start)
    now_wins, max_wins = win_bounds(teams, schedule)
    seeds = sorted(teams, key=lambda rid: (-now_wins[rid], -teams[rid].fpts))
    last_in, first_out = now_wins[seeds[playoff_teams - 1]], now_wins[seeds[playoff_teams]]
    odds_by_team = {r["team"]: r for r in (championship_odds or {}).get("teams", [])}

    rows, logos = [], []
    for i, rid in enumerate(seeds, start=1):
        team = teams[rid]
        if has_clinched(rid, playoff_teams, now_wins, max_wins):
            status = "✅ Clinched"
        elif is_eliminated(rid, playoff_teams, now_wins, max_wins):
            status = "❌ Eliminated"
        else:
            status = "In" if i <= playoff_teams else "Out"
        gap = now_wins[rid] - first_out if i <= playoff_teams else now_wins[rid] - last_in
        cutline = "—" if gap == 0 else f"{abs(gap):g} {'ahead' if gap > 0 else 'back'}"
        odds = odds_by_team.get(team.team_name)
        odds_cell = (
            _pct_label(odds["playoff_pct"], clinched=odds["clinched"], eliminated=odds["eliminated"]) if odds else "—"
        )
        rows.append([str(i), team.team_name, team.record, f"{team.fpts:.1f}", cutline, odds_cell, status])
        logos.append(team.avatar_url)
        if i == playoff_teams:
            rows.append(["", "— playoff line —", "", "", "", "", ""])
            logos.append(None)

    notes = []
    for a, b in schedule[0] if schedule else []:
        for winner, loser in ((a, b), (b, a)):
            if has_clinched(winner, playoff_teams, now_wins, max_wins):
                continue
            won = {**now_wins, winner: now_wins[winner] + 1}
            capped = {**max_wins, loser: max_wins[loser] - 1}
            if has_clinched(winner, playoff_teams, won, capped):
                notes.append(f"{teams[winner].team_name} clinches a playoff spot with a win in Week {preview_week}.")
            if not is_eliminated(loser, playoff_teams, now_wins, max_wins):
                lost = {**now_wins, winner: now_wins[winner] + 1}
                if is_eliminated(loser, playoff_teams, lost, capped):
                    notes.append(f"{teams[loser].team_name} is eliminated with a loss in Week {preview_week}.")
    if not notes:
        notes.append(f"Nobody can clinch or be eliminated in Week {preview_week} yet.")
    return _section(
        "🧮 Playoff Picture",
        f"Top {playoff_teams} make it, seeded by record and then points for. Cutline is games ahead of the "
        f"first team out (or behind the last team in). {len(schedule)} regular-season weeks left.",
        ["Seed", "Team", "Record", "PF", "Cutline", "Playoff odds", "Status"],
        rows,
        notes=notes,
        logos=logos,
        logo_col=1,
    )


def build_strength_of_schedule_section(
    league_id: str,
    league: dict,
    teams: dict[int, Team],
    weekly_scores: list[dict[int, float]],
    season_matchups: dict[int, list[dict]],
    *,
    preview_week: int,
) -> Optional[dict]:
    """How good each team's opponents have been (by their season scoring average),
    for games already played and for the rest of the regular season."""
    if not weekly_scores:
        return None
    ppg = {}
    for rid in teams:
        scores = [wk[rid] for wk in weekly_scores if rid in wk]
        ppg[rid] = sum(scores) / len(scores) if scores else 0.0

    def opponents(raw: list[dict]) -> list[tuple[int, int]]:
        by_matchup: dict[Any, list[int]] = {}
        for m in raw:
            if m.get("matchup_id") is not None and m.get("roster_id") in teams:
                by_matchup.setdefault(m["matchup_id"], []).append(m["roster_id"])
        return [tuple(p) for p in by_matchup.values() if len(p) == 2]

    past: dict[int, list[float]] = {rid: [] for rid in teams}
    for raw in season_matchups.values():
        if not any(float(m.get("points") or 0) > 0 for m in raw):
            continue
        for a, b in opponents(raw):
            past[a].append(ppg[b])
            past[b].append(ppg[a])
    playoff_start = int((league.get("settings") or {}).get("playoff_week_start") or 0)
    future: dict[int, list[float]] = {rid: [] for rid in teams}
    for games in remaining_schedule(league_id, teams, preview_week, playoff_start) if playoff_start else []:
        for a, b in games:
            future[a].append(ppg[b])
            future[b].append(ppg[a])

    def avg(vals: list[float]) -> Optional[float]:
        return sum(vals) / len(vals) if vals else None

    past_avg = {rid: avg(v) for rid, v in past.items()}
    future_avg = {rid: avg(v) for rid, v in future.items()}

    def ranks(values: dict[int, Optional[float]]) -> dict[int, int]:
        ordered = sorted((rid for rid in values if values[rid] is not None), key=lambda r: values[r], reverse=True)
        return {rid: i for i, rid in enumerate(ordered, start=1)}

    past_rank, future_rank = ranks(past_avg), ranks(future_avg)
    has_future = bool(future_rank)
    order = sorted(teams, key=lambda r: future_rank.get(r, 99) if has_future else past_rank.get(r, 99))
    rows, logos = [], []
    for rid in order:
        cells = [teams[rid].team_name]
        cells.append(f"{past_avg[rid]:.1f} ({_ordinal(past_rank[rid])})" if past_avg[rid] is not None else "—")
        if has_future:
            cells.append(f"{future_avg[rid]:.1f} ({_ordinal(future_rank[rid])})" if future_avg[rid] is not None else "—")
        rows.append(cells)
        logos.append(teams[rid].avatar_url)
    header = ["Team", "Opponents so far"] + (["Opponents left"] if has_future else [])
    return _section(
        "📅 Strength of Schedule",
        "Average season scoring of each team's opponents, for games played and for the rest of the regular "
        "season. 1st = toughest. Sorted by toughest remaining schedule.",
        header,
        rows,
        logos=logos,
        logo_col=0,
    )


FLEX_SLOT_POSITIONS = {
    "FLEX": {"RB", "WR", "TE"},
    "SUPER_FLEX": {"QB", "RB", "WR", "TE"},
    "WRRB_FLEX": {"WR", "RB"},
    "REC_FLEX": {"WR", "TE"},
}


def optimal_lineup_points(player_ids: list[str], points: dict, slots: list[str], players: dict) -> float:
    """Best possible score from a roster's players that week: fill the most
    restrictive slots first, each with its highest-scoring eligible player."""
    def positions(pid: str) -> set[str]:
        p = players.get(pid) or {}
        return set(p.get("fantasy_positions") or [p.get("position")])

    pool = sorted(player_ids, key=lambda pid: float(points.get(pid) or 0), reverse=True)
    used: set[str] = set()
    total = 0.0
    for slot in sorted(slots, key=lambda s: len(FLEX_SLOT_POSITIONS.get(s, {s}))):
        allowed = FLEX_SLOT_POSITIONS.get(slot, {slot})
        pick = next((pid for pid in pool if pid not in used and positions(pid) & allowed), None)
        if pick:
            used.add(pick)
            total += float(points.get(pick) or 0)
    return total


def build_coach_of_season_section(
    league: dict, teams: dict[int, Team], players: dict, season_matchups: dict[int, list[dict]]
) -> Optional[dict]:
    """Season-long lineup efficiency: points actually scored vs. the best lineup
    each manager could have started from their own roster every week."""
    slots = [s for s in league.get("roster_positions") or [] if s not in ("BN", "IR", "TAXI")]
    if not slots:
        return None
    actual = {rid: 0.0 for rid in teams}
    best = {rid: 0.0 for rid in teams}
    perfect = {rid: 0 for rid in teams}
    weeks = 0
    for raw in season_matchups.values():
        if not any(float(m.get("points") or 0) > 0 for m in raw):
            continue
        weeks += 1
        for m in raw:
            rid = m.get("roster_id")
            if rid not in teams:
                continue
            scored = float(m.get("points") or 0)
            optimal = max(scored, optimal_lineup_points(m.get("players") or [], m.get("players_points") or {}, slots, players))
            actual[rid] += scored
            best[rid] += optimal
            perfect[rid] += int(optimal - scored < 0.5)
    if not weeks:
        return None
    order = sorted(teams, key=lambda rid: actual[rid] / best[rid] if best[rid] else 0, reverse=True)
    rows, logos = [], []
    for i, rid in enumerate(order, start=1):
        eff = 100 * actual[rid] / best[rid] if best[rid] else 0
        rows.append([str(i), teams[rid].team_name, f"{eff:.1f}%", f"{best[rid] - actual[rid]:.1f}", str(perfect[rid])])
        logos.append(teams[rid].avatar_url)
    return _section(
        "🧑‍🏫 Coach of the Season",
        f"Lineup efficiency over {weeks} weeks: points scored as a share of the best lineup each manager "
        "could have started from their own roster. Bench points are what that best lineup would have added.",
        ["Rank", "Team", "Efficiency", "Bench points left", "Perfect weeks"],
        rows,
        logos=logos,
        logo_col=1,
    )


MATCHMAKER_DEPTH = {"QB": 1, "RB": 3, "WR": 3, "TE": 1}


def build_trade_matchmaker_section(rosters: list[dict], teams: dict[int, Team], players: dict) -> Optional[dict]:
    """Ranks every roster at each position by its top starters' trade value, then
    pairs each team with the partner that's deep where it's thin and vice versa."""
    strength: dict[int, dict[str, float]] = {}
    for roster in rosters:
        rid = roster.get("roster_id")
        if rid not in teams:
            continue
        by_pos: dict[str, list[float]] = {pos: [] for pos in MATCHMAKER_DEPTH}
        for pid in roster.get("players") or []:
            pos = (players.get(pid) or {}).get("position")
            if pos in by_pos:
                by_pos[pos].append(trade_player_value(pid, players))
        strength[rid] = {
            pos: sum(sorted(vals, reverse=True)[: MATCHMAKER_DEPTH[pos]]) for pos, vals in by_pos.items()
        }
    if len(strength) < 2:
        return None
    rank = {rid: {} for rid in strength}
    for pos in MATCHMAKER_DEPTH:
        for i, rid in enumerate(sorted(strength, key=lambda r: strength[r][pos], reverse=True), start=1):
            rank[rid][pos] = i

    rows, logos = [], []
    for rid in sorted(strength, key=lambda r: teams[r].team_name.lower()):
        deep = min(MATCHMAKER_DEPTH, key=lambda pos: (rank[rid][pos], -strength[rid][pos]))
        thin = max(MATCHMAKER_DEPTH, key=lambda pos: (rank[rid][pos], -strength[rid][pos]))
        best, best_score = None, 0
        for other in strength:
            if other == rid or rank[other][thin] >= rank[rid][thin] or rank[other][deep] <= rank[rid][deep]:
                continue
            score = (rank[rid][thin] - rank[other][thin]) + (rank[other][deep] - rank[rid][deep])
            if score > best_score:
                best, best_score = other, score
        partner = (
            f"{teams[best].team_name}: {_ordinal(rank[best][thin])} at {thin}, {_ordinal(rank[best][deep])} at {deep}"
            if best
            else "—"
        )
        rows.append([
            teams[rid].team_name,
            f"{deep} ({_ordinal(rank[rid][deep])})",
            f"{thin} ({_ordinal(rank[rid][thin])})",
            partner,
        ])
        logos.append(teams[rid].avatar_url)
    return _section(
        "🤝 Trade Matchmaker",
        "Each roster ranked at every position by the trade value of its top starters (QB1, top 3 RBs, "
        "top 3 WRs, TE1). Best match is the team that's strong where you're thin and thin where you're strong.",
        ["Team", "Deepest", "Thinnest", "Best match"],
        rows,
        logos=logos,
        logo_col=0,
    )


def build_faab_efficiency_section(
    league: dict,
    teams: dict[int, Team],
    season_transactions: list[dict],
    season_matchups: dict[int, list[dict]],
) -> Optional[dict]:
    """Points each manager has actually started from waiver/free-agent pickups,
    against the FAAB spent on them."""
    uses_faab = int((league.get("settings") or {}).get("waiver_budget") or 0) > 0
    first_week: dict[tuple[int, str], int] = {}
    spent = {rid: 0 for rid in teams}
    for tx in season_transactions:
        if tx.get("status") != "complete" or tx.get("type") not in ("waiver", "free_agent"):
            continue
        spent_rid = (tx.get("roster_ids") or [None])[0]
        if spent_rid in spent:
            spent[spent_rid] += int((tx.get("settings") or {}).get("waiver_bid") or 0)
        for pid, rid in (tx.get("adds") or {}).items():
            if rid in teams:
                key = (rid, pid)
                week = int(tx.get("leg") or 1)
                first_week[key] = min(first_week.get(key, week), week)
    if not first_week:
        return None
    pickups = {rid: 0 for rid in teams}
    points = {rid: 0.0 for rid in teams}
    for (rid, pid), week in first_week.items():
        pickups[rid] += 1
        for w, raw in season_matchups.items():
            if w < week:
                continue
            for m in raw:
                if m.get("roster_id") == rid and pid in (m.get("starters") or []):
                    points[rid] += float((m.get("players_points") or {}).get(pid) or 0)
    order = sorted(teams, key=lambda rid: points[rid], reverse=True)
    rows, logos = [], []
    for rid in order:
        cells = [teams[rid].team_name, str(pickups[rid]), f"{points[rid]:.1f}"]
        if uses_faab:
            cells += [f"${spent[rid]}", f"{points[rid] / spent[rid]:.1f}" if spent[rid] else "—"]
        rows.append(cells)
        logos.append(teams[rid].avatar_url)
    header = ["Team", "Pickups", "Points started"] + (["FAAB spent", "Points per $"] if uses_faab else [])
    return _section(
        "💰 Waiver Wire ROI",
        "Season to date: points each manager has actually started from players they picked up off waivers or "
        "free agency"
        + (", against the FAAB they spent." if uses_faab else "."),
        header,
        rows,
        logos=logos,
        logo_col=0,
    )


BREAKOUT_MAX_AGE = 24
BREAKOUT_RECENT_WEEKS = 3
BREAKOUT_STARTER_RANK = {"QB": 16, "RB": 30, "WR": 40, "TE": 14}
BREAKOUT_MIN_GAP = 5


def build_breakout_watch_section(
    rosters: list[dict], teams: dict[int, Team], players: dict, season_matchups: dict[int, list[dict]], *, limit: int = 8
) -> Optional[dict]:
    """Young rostered players producing like starters over the last few weeks
    while Sleeper's rankings (and so their trade value) still have them far lower."""
    owner = {pid: r.get("roster_id") for r in rosters for pid in (r.get("players") or [])}
    played = [w for w in sorted(season_matchups) if any(float(m.get("points") or 0) > 0 for m in season_matchups[w])]
    recent_weeks = played[-BREAKOUT_RECENT_WEEKS:]
    if len(recent_weeks) < 2:
        return None
    weekly: dict[str, dict[int, float]] = {}
    for w in recent_weeks:
        for m in season_matchups[w]:
            for pid, pts in (m.get("players_points") or {}).items():
                weekly.setdefault(pid, {})[w] = float(pts or 0)
    recent_avg = {pid: sum(by_w.values()) / len(by_w) for pid, by_w in weekly.items() if len(by_w) >= 2}

    by_pos: dict[str, list[str]] = {pos: [] for pos in BREAKOUT_STARTER_RANK}
    for pid in owner:
        pos = (players.get(pid) or {}).get("position")
        if pos in by_pos:
            by_pos[pos].append(pid)
    candidates = []
    for pos, pids in by_pos.items():
        value_rank = {pid: i for i, pid in enumerate(sorted(pids, key=lambda p: trade_player_value(p, players), reverse=True), start=1)}
        scoring = sorted((p for p in pids if p in recent_avg), key=lambda p: recent_avg[p], reverse=True)
        for i, pid in enumerate(scoring, start=1):
            age = player_age(pid, players)
            gap = value_rank[pid] - i
            if age is not None and age <= BREAKOUT_MAX_AGE and i <= BREAKOUT_STARTER_RANK[pos] and gap >= BREAKOUT_MIN_GAP:
                candidates.append((gap, pid, pos, i, value_rank[pid], age))
    if not candidates:
        return _section(
            "🚀 Breakout Watch", "", [], [],
            empty="No young players are outproducing their rankings by enough to flag this week.",
        )
    candidates.sort(reverse=True)
    rows, headshots = [], []
    for gap, pid, pos, score_rank, value_rank, age in candidates[:limit]:
        rid = owner.get(pid)
        rows.append([
            _short_player(pid, players),
            teams[rid].team_name if rid in teams else "—",
            str(age),
            f"{recent_avg[pid]:.1f}",
            f"{pos}{score_rank}",
            f"{pos}{value_rank}",
        ])
        headshots.append(pid)
    return _section(
        "🚀 Breakout Watch",
        f"Rostered players {BREAKOUT_MAX_AGE} or younger scoring like starters over the last "
        f"{len(recent_weeks)} weeks while Sleeper's rankings (and so trade value) still have them much lower. "
        "Buy before the price catches up.",
        ["Player", "Manager", "Age", f"Last {len(recent_weeks)} avg", "Scoring like", "Valued like"],
        rows,
        headshots=headshots,
        headshot_col=0,
    )


EXTRA_SECTIONS = (
    "win_odds",
    "injury_report",
    "projection_busters",
    "hot_cold",
    "playoff_picture",
    "strength_of_schedule",
    "coach_of_season",
    "trade_matchmaker",
    "faab_efficiency",
    "breakout_watch",
)
# Which existing section each extra section renders right after.
EXTRA_SECTION_ANCHORS = {
    "big_game": ("win_odds", "injury_report"),
    "top_scorers": ("projection_busters",),
    "power_rankings": ("hot_cold",),
    "championship_odds": ("playoff_picture", "strength_of_schedule"),
    "luck_index": ("coach_of_season",),
    "best_gm": ("trade_matchmaker",),
    "waivers": ("faab_efficiency",),
    "draft_tracker": ("breakout_watch",),
}


@dataclass
class NewsletterData:
    league_name: str
    season: str
    week: int
    season_type: str
    season_has_scores: bool
    league_type: str
    matchups: list[MatchupResult]
    closest_games: list[MatchupResult]
    top_scorers: list[dict]
    trades: list[dict]
    trades_period_label: str
    waivers: list[dict]
    standings: list[Team]
    divisional_standings: Optional[list[dict]]
    power_rankings: list[dict]
    luck_index: list[dict]
    rivals: Optional[dict]
    big_games: dict
    draft_rankings: dict
    commissioner_notes: Optional[dict]
    commissioner_avatar_url: Optional[str]
    league_logo_url: Optional[str]
    top_waiver_pickups: list[dict]
    games_started: bool
    weekly_awards: Optional[str]
    best_gms: Optional[list[dict]] = None
    show_waiver_pickups: bool = True
    show_draft_value_tracker: bool = True
    championship_odds: Optional[dict] = None
    rulebook_url: Optional[str] = None
    dynasty_outlook: Optional[dict] = None
    playoff_round: Optional[str] = None
    extra_sections: dict = field(default_factory=dict)

    @property
    def title(self) -> str:
        date_str = datetime.now(timezone.utc).strftime("%B %d, %Y")
        if self.season_type == "off":
            period = date_str
        elif self.season_type == "pre":
            if self.season_has_scores:
                period = f"Preseason Week {self.week} — {date_str}"
            else:
                period = f"Preseason — {date_str}"
        elif self.playoff_round:
            period = f"{self.playoff_round} — Week {self.week} — {date_str}"
        else:
            period = f"Week {self.week} — {date_str}"
        return f"{self.league_name} — {period}"

    @property
    def no_trades_message(self) -> str:
        return f"No trades in the last {TRADE_LOOKBACK_DAYS} days."

    @property
    def in_season(self) -> bool:
        """False during the offseason/preseason, when real games haven't been played
        yet -- gates sections that are meaningless without actual game data (Matchup
        Recap, Closest Games, Top Scorers, Rivals, Big Game of the Week) and the
        structurally preseason-skewed Best Value Picks sub-list."""
        return self.season_type not in ("off", "pre")


def build_newsletter_data(
    league_id: str,
    week: int,
    *,
    players: Optional[dict] = None,
    league: Optional[dict] = None,
    rosters: Optional[list[dict]] = None,
    users: Optional[list[dict]] = None,
    raw_matchups: Optional[list[dict]] = None,
    raw_transactions: Optional[list[dict]] = None,
    lookback_days: Optional[int] = None,
    rivalry_week: int = DEFAULT_RIVALRY_WEEK,
    has_rivalry_week: bool = True,
    season_type: Optional[str] = None,
    season_has_scores: Optional[bool] = None,
    league_type: str = "dynasty",
    commissioner_notes_csv_url: Optional[str] = COMMISSIONER_NOTES_CSV_URL,
    league_logo_url: Optional[str] = None,
    rulebook_url: Optional[str] = None,
    weekly_awards_api_key: Optional[str] = None,
    weekly_awards_model: str = DEFAULT_AWARDS_MODEL,
    weekly_awards_exclude_teams: Optional[list[str]] = None,
    show_waiver_pickups: bool = True,
    show_draft_value_tracker: bool = True,
    show_gm_leaderboard: bool = False,
    championship_history: Optional[dict] = None,
    show_dynasty_outlook: bool = False,
    extra_sections: Optional[list[str]] = None,
) -> NewsletterData:
    league = league if league is not None else get_league(league_id)
    rosters = rosters if rosters is not None else get_rosters(league_id)
    users = users if users is not None else get_users(league_id)
    raw_matchups = raw_matchups if raw_matchups is not None else get_matchups(league_id, week)
    raw_transactions = (
        raw_transactions if raw_transactions is not None else get_recent_transactions(league_id, week)
    )
    players = players if players is not None else get_players()
    if season_type is None or season_has_scores is None:
        nfl_state = get_nfl_state()
        if season_type is None:
            season_type = nfl_state.get("season_type") or "regular"
        if season_has_scores is None:
            season_has_scores = bool(nfl_state.get("season_has_scores", True))

    try:
        current_season = int(league.get("season"))
    except (TypeError, ValueError):
        current_season = datetime.now(timezone.utc).year

    teams = build_teams(rosters, users)
    matchups = build_matchup_results(raw_matchups, teams)
    playable = [m for m in matchups if m.has_scores]
    closest_games = sorted(playable, key=lambda m: m.margin)[:3]
    top_scorers = compute_top_scorers(matchups, players, teams, limit=5)
    waiver_txs = [tx for tx in raw_transactions if tx.get("type") in ("waiver", "free_agent")]
    recent_trades_raw = filter_trades_to_window(raw_transactions, days=lookback_days)
    recent_waivers_raw = filter_transactions_to_window(waiver_txs, days=lookback_days, label="Waivers")
    trades = summarize_transactions(recent_trades_raw, teams, players, current_season=current_season)["trades"]
    waivers = summarize_transactions(recent_waivers_raw, teams, players, current_season=current_season)["waivers"]
    standings = build_standings(teams)
    divisional_standings = build_divisional_standings(teams, league)
    if divisional_standings:
        names = ", ".join(f"{d['name']} ({len(d['standings'])})" for d in divisional_standings)
        print(f"Divisional standings: {names}", file=sys.stderr)
    else:
        print("Divisional standings: league has no divisions configured, using overall standings", file=sys.stderr)
    preview_week = next_preview_week(week, matchups)
    if has_rivalry_week:
        rival_pairs = build_rival_pairs(league_id, rivalry_week)
        rivals = build_rivals_section(
            league_id,
            week,
            teams,
            rival_pairs,
            current_week_matchups=raw_matchups,
            preview_week=preview_week,
        )
    else:
        # Some leagues (e.g. casual redraft) never manually pair up rivals for
        # a rivalry week -- treating week `rivalry_week`'s normal round-robin
        # matchups as if they were curated rivalries would mislabel ordinary
        # games as "Rivals", so skip the section outright instead.
        rivals = None
    big_games = build_big_games(
        league_id,
        week,
        teams,
        standings,
        league,
        preview_week=preview_week,
        current_week_matchups=raw_matchups,
    )
    draft_rankings = build_draft_value_rankings(league, teams, players)

    weekly_scores = build_weekly_scores(league_id, week, teams)
    power_rankings = build_power_rankings(teams, weekly_scores)
    luck_index = build_luck_index(teams, weekly_scores)
    games_started = bool(weekly_scores)
    championship_odds = build_championship_odds(
        league_id,
        league,
        teams,
        weekly_scores,
        preview_week=preview_week,
        previous_title_pct=(championship_history or {}).get(f"{current_season}-{week - 1}"),
    )
    dynasty_outlook = (
        build_dynasty_outlook(league_id, league, rosters, teams, players) if show_dynasty_outlook else None
    )

    season_transactions = get_season_transactions(league_id, week)
    top_waiver_pickups = build_top_waiver_pickups(season_transactions, teams, players)
    best_gms = (
        build_gm_trade_leaderboard(
            season_transactions, teams, players, current_season=current_season, since=gm_leaderboard_start(current_season)
        )
        if show_gm_leaderboard
        else None
    )

    extras: dict[str, dict] = {}
    wanted = [key for key in EXTRA_SECTIONS if key in (extra_sections or [])]
    if wanted:
        season_matchups = {w: (raw_matchups if w == week else get_matchups(league_id, w)) for w in range(1, week + 1)}
        builders = {
            "win_odds": lambda: build_win_odds_section(
                league_id, league, teams, weekly_scores, preview_week=preview_week
            ),
            "injury_report": lambda: build_injury_report_section(league_id, teams, players, preview_week=preview_week),
            "projection_busters": lambda: build_projection_busters_section(league, matchups, players, week=week),
            "hot_cold": lambda: build_hot_cold_section(teams, weekly_scores),
            "playoff_picture": lambda: build_playoff_picture_section(
                league_id, league, teams, preview_week=preview_week, championship_odds=championship_odds
            ),
            "strength_of_schedule": lambda: build_strength_of_schedule_section(
                league_id, league, teams, weekly_scores, season_matchups, preview_week=preview_week
            ),
            "coach_of_season": lambda: build_coach_of_season_section(league, teams, players, season_matchups),
            "trade_matchmaker": lambda: build_trade_matchmaker_section(rosters, teams, players),
            "faab_efficiency": lambda: build_faab_efficiency_section(
                league, teams, season_transactions, season_matchups
            ),
            "breakout_watch": lambda: build_breakout_watch_section(rosters, teams, players, season_matchups),
        }
        for key in wanted:
            try:
                section = builders[key]()
            except SleeperAPIError as exc:
                print(f"Skipping {key} section: {exc}", file=sys.stderr)
                continue
            if section:
                extras[key] = section

    now = datetime.now(timezone.utc)
    commissioner_notes = (
        get_commissioner_notes(commissioner_notes_csv_url, most_recent_newsletter_anchor(now))
        if commissioner_notes_csv_url
        else None
    )
    commissioner_team = next((t for t in teams.values() if t.is_commissioner), None)
    commissioner_avatar_url = commissioner_team.avatar_url if commissioner_team else None
    trades_period_label = f"Last {TRADE_LOOKBACK_DAYS} Days"

    weekly_awards = None
    if weekly_awards_api_key and games_started:
        exclude_lower = {t.strip().lower() for t in (weekly_awards_exclude_teams or [])}

        def _competing(team_name: str) -> bool:
            return team_name.strip().lower() not in exclude_lower

        # Excluded teams (e.g. tanking rosters) never appear by name in the
        # awards material, so they can't get mentioned or roasted. A competing
        # team's game against one is still kept (with the opponent unnamed in
        # the stats packet) -- dropping it outright left that team with no
        # matchup data, and the awards wrote around the hole. This only affects
        # what's fed to the awards prompt; the rest of the newsletter still
        # shows every team as usual.
        awards_matchups = [m for m in matchups if any(_competing(n) for n in m.team_names)]
        awards_standings = [t for t in standings if _competing(t.team_name)]
        awards_closest_games = [m for m in closest_games if any(_competing(n) for n in m.team_names)]
        awards_top_scorers = [s for s in top_scorers if _competing(s["team"])]
        awards_luck_index = [entry for entry in luck_index if _competing(entry["team"])]
        awards_waivers = [w for w in waivers if _competing(w["team"])]

        stats_packet = build_weekly_stats_packet(
            week,
            awards_matchups,
            awards_standings,
            awards_closest_games,
            awards_top_scorers,
            awards_luck_index,
            awards_waivers,
            hidden_teams=exclude_lower,
            players=players,
        )
        weekly_awards = generate_weekly_awards(
            stats_packet,
            league.get("name", "Fantasy League"),
            week,
            api_key=weekly_awards_api_key,
            model=weekly_awards_model,
        )

    return NewsletterData(
        league_name=league.get("name", "Fantasy League"),
        season=str(league.get("season", "")),
        week=week,
        season_type=season_type,
        season_has_scores=season_has_scores,
        league_type=league_type,
        matchups=matchups,
        closest_games=closest_games,
        top_scorers=top_scorers,
        trades=trades,
        trades_period_label=trades_period_label,
        waivers=waivers,
        standings=standings,
        divisional_standings=divisional_standings,
        power_rankings=power_rankings,
        luck_index=luck_index,
        rivals=rivals,
        big_games=big_games,
        draft_rankings=draft_rankings,
        commissioner_notes=commissioner_notes,
        commissioner_avatar_url=commissioner_avatar_url,
        league_logo_url=league_logo_url,
        rulebook_url=rulebook_url,
        top_waiver_pickups=top_waiver_pickups,
        games_started=games_started,
        weekly_awards=weekly_awards,
        best_gms=best_gms,
        show_waiver_pickups=show_waiver_pickups,
        show_draft_value_tracker=show_draft_value_tracker,
        championship_odds=championship_odds,
        dynasty_outlook=dynasty_outlook,
        playoff_round=playoff_issue_label(league, week),
        extra_sections=extras,
    )


def trade_net_swings(trade: dict) -> list[tuple[str, int]]:
    """Per-team net value swing within a trade: how much more (or less) estimated
    value a team received relative to the average of what everyone else in the same
    trade got. For the common 2-team case this is just the symmetric +/- of the value
    gap; generalizes cleanly if a trade ever involves 3+ teams."""
    items = list(trade["teams"].items())
    n = len(items)
    swings = []
    for team_name, info in items:
        if n > 1:
            others_avg = sum(i["received_value"] for tn, i in items if tn != team_name) / (n - 1)
            swing = round(info["received_value"] - others_avg)
        else:
            swing = 0
        swings.append((team_name, swing))
    return swings


def gm_leaderboard_start(season: int) -> datetime:
    """The day after the Super Bowl that opened this league season's trading
    period. The Super Bowl is played on the second Sunday of February."""
    first = date(season, 2, 1)
    second_sunday = first + timedelta(days=(6 - first.weekday()) % 7 + 7)
    return datetime.combine(second_sunday + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)


def build_gm_trade_leaderboard(
    raw_season_transactions: list[dict],
    teams: dict[int, Team],
    players: dict,
    *,
    current_season: int,
    since: datetime,
    limit: int = GM_LEADERBOARD_LIMIT,
) -> list[dict]:
    """Ranks managers by total estimated trade value won, summed across every
    completed trade since `since` -- unlike the Trades section, which only shows
    the top TRADE_DISPLAY_LIMIT most notable trades in a short trailing window,
    this sums every trade's net swing (see trade_net_swings) so a manager who's
    made several modest winning trades still shows up alongside one big blockbuster.
    Recomputed fresh from live transaction history every run, so it keeps moving
    as new trades happen."""
    all_trades = build_trade_entries(raw_season_transactions, teams, players, current_season=current_season)
    totals: dict[str, float] = {}
    counts: dict[str, int] = {}
    for trade in all_trades:
        if not trade["when"] or trade["when"] < since:
            continue
        for team_name, swing in trade_net_swings(trade):
            totals[team_name] = totals.get(team_name, 0) + swing
            counts[team_name] = counts.get(team_name, 0) + 1

    # Only managers who've come out ahead -- in a thin trade market the top N
    # would otherwise include net losers, which reads wrong under "Best GM".
    ranked = sorted(
        ((name, total) for name, total in totals.items() if round(total) > 0),
        key=lambda kv: kv[1],
        reverse=True,
    )
    return [
        {"team": team_name, "net_value": round(total), "trade_count": counts[team_name]}
        for team_name, total in ranked[:limit]
    ]


def _pct_label(p: float, *, clinched: bool = False, eliminated: bool = False) -> str:
    """100% and 0% are reserved for mathematical certainty -- a team that made the
    playoffs in every simulation but hasn't actually clinched still reads >99%."""
    if clinched:
        return "100%"
    if eliminated:
        return "0%"
    if p < 1:
        return "<1%"
    if p >= 99.5:
        return ">99%"
    return f"{p:.0f}%"


def _delta_label(delta: Optional[float]) -> str:
    if delta is None:
        return "new"
    if abs(delta) < 1:
        return "—"
    return f"{'▲' if delta > 0 else '▼'} {abs(delta):.0f}%"


def championship_odds_view(odds: dict) -> tuple[list[dict], str, Optional[str]]:
    """Every team's row, the caption, and an optional biggest-mover line -- shared
    by both renderers."""
    caption = (
        f"{odds['sims']:,} simulations of the last {odds['remaining_weeks']} regular-season weeks and the "
        f"{odds['playoff_teams']}-team playoff, based on each team's scoring so far (recent weeks count more) "
        "and Sleeper's projections for its current starters. 100% means clinched and 0% means eliminated; "
        "otherwise odds top out at >99% and bottom out at <1%."
    )
    mover = odds.get("biggest_mover")
    mover_line = None
    if mover:
        direction = "up" if mover["delta"] > 0 else "down"
        mover_line = f"Biggest mover: {mover['team']}, title odds {direction} {abs(mover['delta']):.0f}% since last week."
    return odds["teams"], caption, mover_line


def dynasty_outlook_view(outlook: dict) -> tuple[list[str], str]:
    y = [str(v)[2:] for v in outlook["years"]]
    header = ["Rank", "Team", "Outlook", *map(str, outlook["years"]), "Avg starter age",
              f"1sts ('{y[0]}–'{y[-1]})", "Window"]
    caption = (
        "Who's built to win beyond this season: every roster aged forward with position-specific age "
        "curves (RBs fade first, QBs last; players under 24 still improve), plus the future picks each "
        "team owns. Each season's score is that team's best starting lineup vs. the league's best that "
        "season (100), so a steady number can still mean a slow decline. Outlook blends the three "
        "seasons with pick value."
    )
    return header, caption


def _extra_sections_markdown(data: NewsletterData, anchor: str) -> list[str]:
    lines = []
    for key in EXTRA_SECTION_ANCHORS.get(anchor, ()):
        section = data.extra_sections.get(key)
        if not section:
            continue
        lines.append(f"## {section['title']}\n")
        if section.get("caption"):
            lines.append(f"_{section['caption']}_\n")
        if section["rows"]:
            lines.append("| " + " | ".join(section["header"]) + " |")
            lines.append("|" + "---|" * len(section["header"]))
            for row in section["rows"]:
                lines.append("| " + " | ".join(row) + " |")
            lines.append("")
        else:
            lines.append(f"_{section.get('empty', 'Nothing to show yet.')}_\n")
        for note in section.get("notes") or []:
            lines.append(f"**{note}**\n")
    return lines


def render_markdown(data: NewsletterData) -> str:
    lines = []
    if data.league_logo_url:
        lines.append(f"![{data.league_name} logo]({data.league_logo_url})\n")
    lines.append(f"# {data.title} Newsletter")
    lines.append(f"_{data.season} Season_\n")
    if data.rulebook_url:
        lines.append(f"📘 [League Rulebook]({data.rulebook_url})\n")

    if data.commissioner_notes:
        lines.append("## Commissioner's Notes\n")
        if not data.commissioner_notes["is_new"]:
            lines.append(
                f"_Nothing new was submitted this week — this note carries over from "
                f"{format_day(data.commissioner_notes['when'])}._\n"
            )
        lines.append(data.commissioner_notes["note"])
        lines.append("")

    if data.weekly_awards:
        lines.append(f"## 🏆 Week {data.week} Awards\n")
        lines.append(data.weekly_awards)
        lines.append("")

    if data.in_season:
        lines.append("## Matchup Recap\n")
        for m in data.matchups:
            if m.is_bye:
                t = m.teams[0]
                lines.append(f"- **{t['team']}** had a bye — {t['points']:.2f} pts")
                continue
            if not m.has_scores:
                lines.append(f"- {' vs '.join(m.team_names)} — not yet played (0.00-0.00)")
                continue
            winner, loser = m.winner, m.loser
            lines.append(
                f"- **{winner['team']}** {winner['points']:.2f} def. "
                f"**{loser['team']}** {loser['points']:.2f} (margin: {m.margin:.2f})"
            )
        lines.append("")

        if data.rivals is not None:
            lines.append("## Rivals\n")
            if data.rivals["results"]:
                for r in data.rivals["results"]:
                    lines.append(
                        f"- Week {r['week']}: **{r['team_a']}** {r['score_a']:.2f} - "
                        f"{r['score_b']:.2f} **{r['team_b']}**"
                    )
            else:
                lines.append("_No rival matchups completed yet this season._")
            if data.rivals["upcoming"]:
                lines.append("")
                for u in data.rivals["upcoming"]:
                    lines.append(f"- **Upcoming (Week {u['week']}):** {u['team_a']} vs {u['team_b']}")
            else:
                lines.append("")
                lines.append("_No rival matchup scheduled for the upcoming week._")
            lines.append("")

        lines.append("## Big Game of the Week\n")
        if data.big_games["available"]:
            lines.append(
                f"_Both teams top {BIG_GAME_TOP_N} in the league; picked for being the closest "
                "projected matchups, highest combined projection as the tiebreaker._\n"
            )
            for g in data.big_games["games"]:
                lines.append(
                    f"- **{g['team_a']}** (proj {g['proj_a']}) vs **{g['team_b']}** (proj {g['proj_b']}) "
                    f"— combined {g['combined']}, projected margin {g['margin']}"
                )
        else:
            lines.append(
                "_Not enough projection data available yet to pick marquee matchups "
                "(needs real per-player point projections, which typically aren't published "
                "until closer to the regular season)._"
            )
        lines.append("")
        lines += _extra_sections_markdown(data, "big_game")

        lines.append("## Closest Games\n")
        if data.closest_games:
            for i, m in enumerate(data.closest_games, start=1):
                winner, loser = m.winner, m.loser
                lines.append(
                    f"{i}. **{winner['team']}** {winner['points']:.2f} - "
                    f"{loser['points']:.2f} **{loser['team']}** (margin: {m.margin:.2f})"
                )
        else:
            lines.append("_No games played this week._")
        lines.append("")

        lines.append("## Top Scorers\n")
        if data.top_scorers:
            for i, s in enumerate(data.top_scorers, start=1):
                lines.append(f"{i}. **{s['player']}** — {s['points']:.2f} pts ({s['team']})")
        else:
            lines.append("_No player data available._")
        lines.append("")
        lines += _extra_sections_markdown(data, "top_scorers")

    lines.append("## Standings\n")
    if data.divisional_standings:
        for division in data.divisional_standings:
            lines.append(f"**{division['name']}**\n")
            lines.append("| Rank | Team | Record | PF | PA |")
            lines.append("|------|------|--------|----|----|")
            for i, team in enumerate(division["standings"], start=1):
                lines.append(
                    f"| {i} | {team.team_name} | {team.record} | {team.fpts:.2f} | {team.fpts_against:.2f} |"
                )
            lines.append("")
    else:
        lines.append("| Rank | Team | Record | PF | PA |")
        lines.append("|------|------|--------|----|----|")
        for i, team in enumerate(data.standings, start=1):
            lines.append(
                f"| {i} | {team.team_name} | {team.record} | {team.fpts:.2f} | {team.fpts_against:.2f} |"
            )
        lines.append("")

    lines.append("## Power Rankings\n")
    if data.power_rankings:
        lines.append(
            "_Blends record, season points, and the last 3 weeks of scoring — not just win-loss._\n"
        )
        for i, p in enumerate(data.power_rankings, start=1):
            lines.append(f"{i}. **{p['team']}** ({p['record']}) — recent avg {p['recent_avg']:.1f} pts")
    else:
        lines.append("_Not enough games played yet to compute power rankings._")
    lines.append("")
    lines += _extra_sections_markdown(data, "power_rankings")

    if data.championship_odds:
        odds = data.championship_odds
        shown, caption, mover_line = championship_odds_view(odds)
        lines.append("## Championship Odds\n")
        lines.append(f"_{caption}_\n")
        header = ["Team", "Record", "Playoffs"] + (["Bye"] if odds["has_byes"] else []) + ["Title"]
        if odds["has_previous"]:
            header.append("vs. Last Week")
        lines.append("| " + " | ".join(header) + " |")
        lines.append("|" + "---|" * len(header))
        for r in shown:
            cells = [f"**{r['team']}**", r["record"], _pct_label(r["playoff_pct"], clinched=r["clinched"], eliminated=r["eliminated"])]
            if odds["has_byes"]:
                cells.append(_pct_label(r["bye_pct"], clinched=r["bye_clinched"], eliminated=r["eliminated"]))
            cells.append(_pct_label(r["title_pct"], eliminated=r["eliminated"]))
            if odds["has_previous"]:
                cells.append(_delta_label(r["delta"]))
            lines.append("| " + " | ".join(cells) + " |")
        lines.append("")
        if mover_line:
            lines.append(f"**{mover_line}**\n")

    lines += _extra_sections_markdown(data, "championship_odds")
    lines.append("## Luck Index\n")
    if data.luck_index:
        lines.append(
            "_All-play record: how each team's actual record compares to if they'd played "
            "every other team, every week. Positive = luckier than their schedule; negative = unlucky._\n"
        )
        for i, l in enumerate(data.luck_index, start=1):
            lines.append(
                f"{i}. **{l['team']}** — record {l['record']}, all-play {l['all_play_record']} "
                f"({l['luck_delta']:+.1f})"
            )
    else:
        lines.append("_Not enough games played yet to compute a luck index._")
    lines.append("")

    lines += _extra_sections_markdown(data, "luck_index")
    lines.append(f"## Trades — {data.trades_period_label} (top {TRADE_DISPLAY_LIMIT})\n")
    if data.trades:
        lines.append(
            "_Value is a rough estimate from Sleeper's own player rankings and a simple "
            "pick-value table — not official ADP or projections. Stars are worth far more "
            "than depth, and each extra piece in a package counts for less than the one "
            "before it. Ranked by a blend of how "
            "lopsided the trade was and how much total value changed hands, so a real "
            "blockbuster outranks a minor move that just happens to be a bit uneven._\n"
        )
        for i, trade in enumerate(data.trades, start=1):
            date_str = format_day(trade["when"])
            headline = f"**Trade {i} ({date_str})"
            if trade["winner"]:
                headline += f" — {trade['winner']} wins it (+{trade['value_diff']} est. value)**"
            else:
                headline += " — looks even**"
            lines.append(headline)
            lines.append("")
            lines.append("| Manager | Received | Value | Net Swing |")
            lines.append("|---|---|---|---|")
            for team_name, swing in trade_net_swings(trade):
                info = trade["teams"][team_name]
                received = ", ".join(item["label"] for item in info["received"]) or "—"
                value = round(info["received_value"])
                lines.append(f"| {team_name} | {received} | {value} | {swing:+d} |")
            lines.append("")
    else:
        lines.append(f"_{data.no_trades_message}_\n")

    if data.best_gms is not None:
        lines.append("## Best GM\n")
        lines.append(
            "_Ranks managers by total estimated trade value won across every trade since "
            "the start of the offseason — same value model as the Trades section above, just "
            "tallied cumulatively instead of trade-by-trade. Recalculated fresh each week as "
            "new trades happen._\n"
        )
        if data.best_gms:
            for i, g in enumerate(data.best_gms, start=1):
                trade_word = "trade" if g["trade_count"] == 1 else "trades"
                lines.append(f"{i}. **{g['team']}** — {g['net_value']:+d} net trade value ({g['trade_count']} {trade_word})")
        else:
            lines.append("_No manager has come out ahead on a trade since the start of the offseason yet._")
        lines.append("")

    lines += _extra_sections_markdown(data, "best_gm")
    lines.append("## Waiver Wire / Free Agency This Week\n")
    if data.waivers:
        for day_label, moves in group_waivers_by_day(data.waivers):
            lines.append(f"**{day_label}:**")
            for w in moves:
                added = ", ".join(w["added"]) or "—"
                dropped = ", ".join(w["dropped"]) or "—"
                faab_str = f" (${w['faab']} FAAB)" if w.get("faab") else ""
                lines.append(f"- **{w['team']}** ({w['type']}{faab_str}): added {added}; dropped {dropped}")
            lines.append("")
    else:
        lines.append("_No waiver or free agent moves this week._")
    lines.append("")
    lines += _extra_sections_markdown(data, "waivers")

    if data.show_waiver_pickups:
        lines.append("## Top 5 Highest-Value Waiver Pickups\n")
        if not data.games_started:
            lines.append("_Will populate once Week 1 games get underway._")
        elif data.top_waiver_pickups:
            lines.append(
                "_Ranked by current player value (Sleeper's own rankings), not FAAB spent -- "
                "tracked cumulatively across the whole season so far._\n"
            )
            for i, p in enumerate(data.top_waiver_pickups, start=1):
                lines.append(f"{i}. {p['player']} — added by {p['team']} — ~{p['value']} value")
        else:
            lines.append("_No waiver or free agent pickups so far this season._")
        lines.append("")

    if data.show_draft_value_tracker:
        is_dynasty = data.league_type == "dynasty"
        lines.append(f"## {'Rookie ' if is_dynasty else ''}Draft Value Tracker\n")
        if data.draft_rankings["available"]:
            lines.append(
                "_Recalculated fresh from Sleeper's own player rankings each run, so this shifts "
                f"week to week as {'rookies' if is_dynasty else 'players'} rise and fall._\n"
            )
            lines.append("**Top 10 Highest Current Value**\n")
            for i, e in enumerate(data.draft_rankings["top_value"], start=1):
                lines.append(
                    f"{i}. {e['player']} — {e['team']} (Round {e['round']}, Pick {e['pick_no']}) "
                    f"— ~{e['current_value']} value"
                )
            lines.append("")
            if data.in_season:
                lines.append("**Top 10 Best Value Picks** _(current value vs. where they were drafted)_\n")
                for i, e in enumerate(data.draft_rankings["best_picks"], start=1):
                    lines.append(
                        f"{i}. {e['player']} — {e['team']} (Round {e['round']}, Pick {e['pick_no']}) "
                        f"— {e['value_gap']:+d} value vs. draft slot"
                    )
        else:
            lines.append(f"_No draft data available for this season's {'rookie ' if is_dynasty else ''}draft yet._")
        lines.append("")

    lines += _extra_sections_markdown(data, "draft_tracker")

    if data.dynasty_outlook:
        header, caption = dynasty_outlook_view(data.dynasty_outlook)
        lines.append("## 🔮 Dynasty Outlook\n")
        lines.append(f"_{caption}_\n")
        lines.append("| " + " | ".join(header) + " |")
        lines.append("|" + "---|" * len(header))
        for i, r in enumerate(data.dynasty_outlook["teams"], start=1):
            age = f"{r['avg_age']:.1f}" if r["avg_age"] is not None else "—"
            lines.append(
                f"| {i} | **{r['team']}** | {r['outlook']} | "
                + " | ".join(str(v) for v in r["year_scores"])
                + f" | {age} | {r['firsts']} | {r['window']} |"
            )
        lines.append("")

    lines.append("Go Giants")
    lines.append("")

    return "\n".join(lines)


def _html_escape(text: str) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _team_logo_html(avatar_url: Optional[str], *, size_px: int = 24) -> str:
    """A small rounded team logo, or nothing if the team never set/uploaded one --
    inline-styled like _bar_html so it survives email clients that strip <style>
    blocks."""
    if not avatar_url:
        return ""
    return (
        f'<img src="{_html_escape(avatar_url)}" alt="" width="{size_px}" height="{size_px}" '
        f'style="border-radius:4px;vertical-align:middle;margin-right:6px;object-fit:cover;">'
    )


def _player_headshot_html(player_id: Optional[str], *, size_px: int = 28) -> str:
    """A small circular player headshot from Sleeper's own player-image CDN, or
    nothing for entries with no real player_id (e.g. team defenses use their NFL
    team abbreviation there, not a numeric id, and simply won't have a photo)."""
    if not player_id or not str(player_id).isdigit():
        return ""
    return (
        f'<img src="https://sleepercdn.com/content/nfl/players/thumb/{player_id}.jpg" alt="" '
        f'width="{size_px}" height="{size_px}" '
        f'style="border-radius:50%;vertical-align:middle;margin-right:6px;object-fit:cover;">'
    )


def _received_list_html(items: list[dict], *, e) -> str:
    """One asset per line for a trade's Received column: a headshot for players,
    a same-size blank spacer for picks/FAAB (which have no photo) so every line
    lines up and reads at the same visual weight instead of picks looking like an
    afterthought."""
    if not items:
        return "—"
    rows = []
    for item in items:
        photo = _player_headshot_html(item.get("player_id"))
        icon = photo if photo else '<span class="spacer"></span>'
        rows.append(f"<li>{icon}{e(item['label'])}</li>")
    return f'<ul class="received">{"".join(rows)}</ul>'


def _bar_html(fraction: float, color: str, *, width_px: int = 160, height_px: int = 12) -> str:
    """A minimal CSS bar, built with a fixed-width outer div and a percentage-width
    inner div -- fully inline-styled (no <style> classes) so it survives email clients
    that strip <style> blocks from the HTML they render."""
    pct = max(0.0, min(1.0, fraction)) * 100
    return (
        f'<div style="background:#e2e2e2;width:{width_px}px;height:{height_px}px;'
        f'border-radius:3px;overflow:hidden;display:inline-block;vertical-align:middle;">'
        f'<div style="background:{color};width:{pct:.0f}%;height:{height_px}px;"></div>'
        f"</div>"
    )


def _extra_sections_html(data: NewsletterData, anchor: str) -> list[str]:
    e = _html_escape
    parts = []
    for key in EXTRA_SECTION_ANCHORS.get(anchor, ()):
        section = data.extra_sections.get(key)
        if not section:
            continue
        parts.append(f"<h2>{e(section['title'])}</h2>")
        if section.get("caption"):
            parts.append(f"<p><em>{e(section['caption'])}</em></p>")
        if section["rows"]:
            parts.append("<table><tr>" + "".join(f"<th>{e(h)}</th>" for h in section["header"]) + "</tr>")
            for i, row in enumerate(section["rows"]):
                cells = [e(c) for c in row]
                if section.get("logo_col") is not None:
                    cells[section["logo_col"]] = _team_logo_html(section["logos"][i]) + cells[section["logo_col"]]
                if section.get("headshot_col") is not None:
                    col = section["headshot_col"]
                    cells[col] = _player_headshot_html(section["headshots"][i]) + cells[col]
                parts.append("<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")
            parts.append("</table>")
        else:
            parts.append(f"<p><em>{e(section.get('empty', 'Nothing to show yet.'))}</em></p>")
        for note in section.get("notes") or []:
            parts.append(f"<p><strong>{e(note)}</strong></p>")
    return parts


def render_html(data: NewsletterData) -> str:
    e = _html_escape
    parts = []
    parts.append("<!doctype html>")
    parts.append("<html lang='en'><head><meta charset='utf-8'>")
    parts.append(f"<title>{e(data.title)} Newsletter</title>")
    parts.append(
        """<style>
body { font-family: -apple-system, Segoe UI, Roboto, Arial, sans-serif; max-width: 800px;
       margin: 2rem auto; padding: 0 1rem; color: #1a1a1a; line-height: 1.5; }
h1 { border-bottom: 3px solid #2c5f2d; padding-bottom: .3rem; }
h2 { color: #2c5f2d; margin-top: 2rem; }
table { border-collapse: collapse; width: 100%; margin-top: .5rem; }
th, td { border: 1px solid #ddd; padding: .4rem .6rem; text-align: left; }
th { background: #2c5f2d; color: white; }
tr:nth-child(even) { background: #f6f6f6; }
ul, ol { padding-left: 1.4rem; }
ul.received { margin: 0; padding-left: 0; list-style: none; }
ul.received li { display: flex; align-items: center; padding: 3px 0; }
ul.received .spacer { display: inline-block; width: 28px; height: 28px; margin-right: 6px; flex: none; }
.subtitle { color: #666; margin-top: -0.5rem; }
table.trades { table-layout: fixed; }
table.trades th:nth-child(1), table.trades td:nth-child(1) { width: 22%; }
table.trades th:nth-child(2), table.trades td:nth-child(2) { width: 46%; }
table.trades th:nth-child(3), table.trades td:nth-child(3) { width: 16%; }
table.trades th:nth-child(4), table.trades td:nth-child(4) { width: 16%; }
table.trades td { word-wrap: break-word; overflow-wrap: break-word; }
.league-logo { display: block; max-width: 200px; margin: 0 auto 1rem; }
</style>"""
    )
    parts.append("</head><body>")
    if data.league_logo_url:
        parts.append(f'<img class="league-logo" src="{e(data.league_logo_url)}" alt="{e(data.league_name)} logo">')
    parts.append(f"<h1>{e(data.title)} Newsletter</h1>")
    parts.append(f"<p class='subtitle'>{e(data.season)} Season</p>")
    if data.rulebook_url:
        parts.append(
            f"<p class='rulebook' style='margin:0 0 1.5rem'>"
            f"📘 <a href=\"{e(data.rulebook_url)}\">League Rulebook</a></p>"
        )

    if data.commissioner_notes:
        commish_logo = _team_logo_html(data.commissioner_avatar_url, size_px=28)
        parts.append(f"<h2>{commish_logo}Commissioner's Notes</h2>")
        if not data.commissioner_notes["is_new"]:
            carried_over_date = e(format_day(data.commissioner_notes["when"]))
            parts.append(
                f"<p><em>Nothing new was submitted this week — this note carries over "
                f"from {carried_over_date}.</em></p>"
            )
        note_html = e(data.commissioner_notes["note"]).replace("\n", "<br>")
        parts.append(f"<p>{note_html}</p>")

    if data.weekly_awards:
        parts.append(f"<h2>🏆 Week {data.week} Awards</h2>")
        for paragraph in data.weekly_awards.split("\n\n"):
            if not paragraph.strip():
                continue
            paragraph_html = e(paragraph).replace("\n", "<br>")
            parts.append(f"<p>{paragraph_html}</p>")

    if data.in_season:
        parts.append("<h2>Matchup Recap</h2><ul>")
        for m in data.matchups:
            if m.is_bye:
                t = m.teams[0]
                parts.append(f"<li><strong>{e(t['team'])}</strong> had a bye — {t['points']:.2f} pts</li>")
                continue
            if not m.has_scores:
                parts.append(f"<li>{e(' vs '.join(m.team_names))} — not yet played (0.00-0.00)</li>")
                continue
            winner, loser = m.winner, m.loser
            parts.append(
                f"<li><strong>{e(winner['team'])}</strong> {winner['points']:.2f} def. "
                f"<strong>{e(loser['team'])}</strong> {loser['points']:.2f} "
                f"(margin: {m.margin:.2f})</li>"
            )
        parts.append("</ul>")

        if data.rivals is not None:
            parts.append("<h2>Rivals</h2>")
            if data.rivals["results"]:
                parts.append("<ul>")
                for r in data.rivals["results"]:
                    parts.append(
                        f"<li>Week {r['week']}: <strong>{e(r['team_a'])}</strong> {r['score_a']:.2f} - "
                        f"{r['score_b']:.2f} <strong>{e(r['team_b'])}</strong></li>"
                    )
                parts.append("</ul>")
            else:
                parts.append("<p><em>No rival matchups completed yet this season.</em></p>")
            if data.rivals["upcoming"]:
                parts.append("<ul>")
                for u in data.rivals["upcoming"]:
                    parts.append(
                        f"<li><strong>Upcoming (Week {u['week']}):</strong> {e(u['team_a'])} vs {e(u['team_b'])}</li>"
                    )
                parts.append("</ul>")
            else:
                parts.append("<p><em>No rival matchup scheduled for the upcoming week.</em></p>")

        parts.append("<h2>Big Game of the Week</h2>")
        if data.big_games["available"]:
            parts.append(
                f"<p><em>Both teams top {BIG_GAME_TOP_N} in the league; picked for being the "
                "closest projected matchups, highest combined projection as the tiebreaker.</em></p>"
            )
            parts.append("<ul>")
            for g in data.big_games["games"]:
                parts.append(
                    f"<li><strong>{e(g['team_a'])}</strong> (proj {g['proj_a']}) vs "
                    f"<strong>{e(g['team_b'])}</strong> (proj {g['proj_b']}) — combined {g['combined']}, "
                    f"projected margin {g['margin']}</li>"
                )
            parts.append("</ul>")
        else:
            parts.append(
                "<p><em>Not enough projection data available yet to pick marquee matchups "
                "(needs real per-player point projections, which typically aren't published "
                "until closer to the regular season).</em></p>"
            )

        parts += _extra_sections_html(data, "big_game")

        parts.append("<h2>Closest Games</h2>")
        if data.closest_games:
            parts.append("<ol>")
            for m in data.closest_games:
                winner, loser = m.winner, m.loser
                parts.append(
                    f"<li><strong>{e(winner['team'])}</strong> {winner['points']:.2f} - "
                    f"{loser['points']:.2f} <strong>{e(loser['team'])}</strong> "
                    f"(margin: {m.margin:.2f})</li>"
                )
            parts.append("</ol>")
        else:
            parts.append("<p><em>No games played this week.</em></p>")

        parts.append("<h2>Top Scorers</h2>")
        if data.top_scorers:
            parts.append("<ol>")
            for s in data.top_scorers:
                headshot = _player_headshot_html(s.get("player_id"))
                parts.append(
                    f"<li>{headshot}<strong>{e(s['player'])}</strong> — {s['points']:.2f} pts ({e(s['team'])})</li>"
                )
            parts.append("</ol>")
        else:
            parts.append("<p><em>No player data available.</em></p>")
        parts += _extra_sections_html(data, "top_scorers")

    parts.append("<h2>Standings</h2>")
    if data.divisional_standings:
        for division in data.divisional_standings:
            parts.append(f"<h3>{e(division['name'])}</h3>")
            parts.append("<table><tr><th>Rank</th><th>Team</th><th>Record</th><th>PF</th><th>PA</th></tr>")
            for i, team in enumerate(division["standings"], start=1):
                logo = _team_logo_html(team.avatar_url)
                parts.append(
                    f"<tr><td>{i}</td><td>{logo}{e(team.team_name)}</td><td>{team.record}</td>"
                    f"<td>{team.fpts:.2f}</td><td>{team.fpts_against:.2f}</td></tr>"
                )
            parts.append("</table>")
    else:
        parts.append("<table><tr><th>Rank</th><th>Team</th><th>Record</th><th>PF</th><th>PA</th></tr>")
        for i, team in enumerate(data.standings, start=1):
            logo = _team_logo_html(team.avatar_url)
            parts.append(
                f"<tr><td>{i}</td><td>{logo}{e(team.team_name)}</td><td>{team.record}</td>"
                f"<td>{team.fpts:.2f}</td><td>{team.fpts_against:.2f}</td></tr>"
            )
        parts.append("</table>")

    parts.append("<h2>Power Rankings</h2>")
    if data.power_rankings:
        parts.append(
            "<p><em>Blends record, season points, and the last 3 weeks of scoring — "
            "not just win-loss.</em></p>"
        )
        parts.append("<table><tr><th>Rank</th><th>Team</th><th>Record</th><th>Recent Avg</th></tr>")
        for i, p in enumerate(data.power_rankings, start=1):
            logo = _team_logo_html(p.get("avatar_url"))
            parts.append(
                f"<tr><td>{i}</td><td>{logo}{e(p['team'])}</td><td>{p['record']}</td>"
                f"<td>{p['recent_avg']:.1f}</td></tr>"
            )
        parts.append("</table>")
    else:
        parts.append("<p><em>Not enough games played yet to compute power rankings.</em></p>")
    parts += _extra_sections_html(data, "power_rankings")

    if data.championship_odds:
        odds = data.championship_odds
        shown, caption, mover_line = championship_odds_view(odds)
        parts.append("<h2>Championship Odds</h2>")
        parts.append(f"<p><em>{e(caption)}</em></p>")
        header = ["Team", "Record", "Playoffs"] + (["Bye"] if odds["has_byes"] else []) + ["Title"]
        if odds["has_previous"]:
            header.append("vs. Last Week")
        parts.append("<table><tr>" + "".join(f"<th>{h}</th>" for h in header) + "</tr>")
        max_title = max((r["title_pct"] for r in shown), default=0) or 1
        for r in shown:
            cells = [f"{_team_logo_html(r.get('avatar_url'))}{e(r['team'])}", r["record"], _pct_label(r["playoff_pct"], clinched=r["clinched"], eliminated=r["eliminated"])]
            if odds["has_byes"]:
                cells.append(_pct_label(r["bye_pct"], clinched=r["bye_clinched"], eliminated=r["eliminated"]))
            cells.append(f"{_bar_html(r['title_pct'] / max_title, '#2c5f2d')} {_pct_label(r['title_pct'], eliminated=r['eliminated'])}")
            if odds["has_previous"]:
                cells.append(_delta_label(r["delta"]))
            parts.append("<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")
        parts.append("</table>")
        if mover_line:
            parts.append(f"<p><strong>{e(mover_line)}</strong></p>")

    parts += _extra_sections_html(data, "championship_odds")

    parts.append("<h2>Luck Index</h2>")
    if data.luck_index:
        parts.append(
            "<p><em>All-play record: how each team's actual record compares to if they'd "
            "played every other team, every week. Positive = luckier than their schedule; "
            "negative = unlucky.</em></p>"
        )
        parts.append(
            "<table><tr><th>Rank</th><th>Team</th><th>Record</th><th>All-Play</th><th>Luck</th></tr>"
        )
        for i, l in enumerate(data.luck_index, start=1):
            color = "#2c5f2d" if l["luck_delta"] >= 0 else "#b23b3b"
            bar = _bar_html(min(abs(l["luck_delta"]) / 50, 1.0), color)
            logo = _team_logo_html(l.get("avatar_url"))
            parts.append(
                f"<tr><td>{i}</td><td>{logo}{e(l['team'])}</td><td>{l['record']}</td>"
                f"<td>{l['all_play_record']}</td><td>{bar} {l['luck_delta']:+.1f}</td></tr>"
            )
        parts.append("</table>")
    else:
        parts.append("<p><em>Not enough games played yet to compute a luck index.</em></p>")

    parts += _extra_sections_html(data, "luck_index")

    parts.append(f"<h2>Trades — {e(data.trades_period_label)} (top {TRADE_DISPLAY_LIMIT})</h2>")
    if data.trades:
        parts.append(
            "<p><em>Value is a rough estimate from Sleeper's own player rankings and a simple "
            "pick-value table — not official ADP or projections. Stars are worth far more "
            "than depth, and each extra piece in a package counts for less than the one "
            "before it. Ranked by a blend of how "
            "lopsided the trade was and how much total value changed hands, so a real "
            "blockbuster outranks a minor move that just happens to be a bit uneven.</em></p>"
        )
        team_logos_by_name = {t.team_name: t.avatar_url for t in data.standings}
        for i, trade in enumerate(data.trades, start=1):
            date_str = e(format_day(trade["when"]))
            if trade["winner"]:
                headline = f"Trade {i} ({date_str}) — {e(trade['winner'])} wins it (+{trade['value_diff']} est. value)"
            else:
                headline = f"Trade {i} ({date_str}) — looks even"
            parts.append(f"<p><strong>{headline}</strong></p>")
            parts.append(
                '<table class="trades"><tr><th>Manager</th><th>Received</th><th>Value</th><th>Net Swing</th></tr>'
            )
            for team_name, swing in trade_net_swings(trade):
                info = trade["teams"][team_name]
                received = _received_list_html(info["received"], e=e)
                value = round(info["received_value"])
                logo = _team_logo_html(team_logos_by_name.get(team_name))
                parts.append(
                    f"<tr><td>{logo}{e(team_name)}</td><td>{received}</td>"
                    f"<td>{value}</td><td>{swing:+d}</td></tr>"
                )
            parts.append("</table>")
    else:
        parts.append(f"<p><em>{e(data.no_trades_message)}</em></p>")

    if data.best_gms is not None:
        parts.append("<h2>Best GM</h2>")
        parts.append(
            "<p><em>Ranks managers by total estimated trade value won across every trade "
            "since the start of the offseason — same value model as the Trades section above, "
            "just tallied cumulatively instead of trade-by-trade. Recalculated fresh each week "
            "as new trades happen.</em></p>"
        )
        if data.best_gms:
            team_logos_by_name = {t.team_name: t.avatar_url for t in data.standings}
            parts.append("<table><tr><th>Rank</th><th>Manager</th><th>Net Trade Value</th><th>Trades</th></tr>")
            max_value = max((abs(g["net_value"]) for g in data.best_gms), default=0) or 1
            for i, g in enumerate(data.best_gms, start=1):
                logo = _team_logo_html(team_logos_by_name.get(g["team"]))
                color = "#2c5f2d" if g["net_value"] >= 0 else "#b23b3b"
                bar = _bar_html(abs(g["net_value"]) / max_value, color)
                parts.append(
                    f"<tr><td>{i}</td><td>{logo}{e(g['team'])}</td>"
                    f"<td>{bar} {g['net_value']:+d}</td><td>{g['trade_count']}</td></tr>"
                )
            parts.append("</table>")
        else:
            parts.append("<p><em>No manager has come out ahead on a trade since the start of the offseason yet.</em></p>")

    parts += _extra_sections_html(data, "best_gm")

    parts.append("<h2>Waiver Wire / Free Agency This Week</h2>")
    if data.waivers:
        for day_label, moves in group_waivers_by_day(data.waivers):
            parts.append(f"<p><strong>{e(day_label)}:</strong></p><ul>")
            for w in moves:
                added = ", ".join(w["added"]) or "—"
                dropped = ", ".join(w["dropped"]) or "—"
                faab_str = f" (${w['faab']} FAAB)" if w.get("faab") else ""
                parts.append(
                    f"<li><strong>{e(w['team'])}</strong> ({e(w['type'])}{faab_str}): "
                    f"added {e(added)}; dropped {e(dropped)}</li>"
                )
            parts.append("</ul>")
    else:
        parts.append("<p><em>No waiver or free agent moves this week.</em></p>")
    parts += _extra_sections_html(data, "waivers")

    if data.show_waiver_pickups:
        parts.append("<h2>Top 5 Highest-Value Waiver Pickups</h2>")
        if not data.games_started:
            parts.append("<p><em>Will populate once Week 1 games get underway.</em></p>")
        elif data.top_waiver_pickups:
            parts.append(
                "<p><em>Ranked by current player value (Sleeper's own rankings), not FAAB spent — "
                "tracked cumulatively across the whole season so far.</em></p>"
            )
            parts.append("<table><tr><th>Rank</th><th>Player</th><th>Added By</th><th>Value</th></tr>")
            max_value = max((p["value"] for p in data.top_waiver_pickups), default=0) or 1
            for i, p in enumerate(data.top_waiver_pickups, start=1):
                headshot = _player_headshot_html(p.get("player_id"))
                bar = _bar_html(p["value"] / max_value, "#2c5f2d")
                parts.append(
                    f"<tr><td>{i}</td><td>{headshot}{e(p['player'])}</td><td>{e(p['team'])}</td>"
                    f"<td>{bar} ~{p['value']}</td></tr>"
                )
            parts.append("</table>")
        else:
            parts.append("<p><em>No waiver or free agent pickups so far this season.</em></p>")

    if data.show_draft_value_tracker:
        is_dynasty = data.league_type == "dynasty"
        parts.append(f"<h2>{'Rookie ' if is_dynasty else ''}Draft Value Tracker</h2>")
        if data.draft_rankings["available"]:
            parts.append(
                "<p><em>Recalculated fresh from Sleeper's own player rankings each run, so this "
                f"shifts week to week as {'rookies' if is_dynasty else 'players'} rise and fall.</em></p>"
            )
            parts.append("<p><strong>Top 10 Highest Current Value</strong></p>")
            parts.append("<table><tr><th>Rank</th><th>Player</th><th>Value</th></tr>")
            top_value = data.draft_rankings["top_value"]
            max_value = max((entry["current_value"] for entry in top_value), default=0) or 1
            for i, entry in enumerate(top_value, start=1):
                bar = _bar_html(entry["current_value"] / max_value, "#2c5f2d")
                headshot = _player_headshot_html(entry.get("player_id"))
                parts.append(
                    f"<tr><td>{i}</td>"
                    f"<td>{headshot}{e(entry['player'])} — {e(entry['team'])} (Round {entry['round']}, "
                    f"Pick {entry['pick_no']})</td>"
                    f"<td>{bar} ~{entry['current_value']}</td></tr>"
                )
            parts.append("</table>")

            if data.in_season:
                parts.append(
                    "<p><strong>Top 10 Best Value Picks</strong> "
                    "<em>(current value vs. where they were drafted)</em></p>"
                )
                parts.append("<table><tr><th>Rank</th><th>Player</th><th>Value vs. Slot</th></tr>")
                best_picks = data.draft_rankings["best_picks"]
                max_gap = max((abs(entry["value_gap"]) for entry in best_picks), default=0) or 1
                for i, entry in enumerate(best_picks, start=1):
                    color = "#2c5f2d" if entry["value_gap"] >= 0 else "#b23b3b"
                    bar = _bar_html(abs(entry["value_gap"]) / max_gap, color)
                    headshot = _player_headshot_html(entry.get("player_id"))
                    parts.append(
                        f"<tr><td>{i}</td>"
                        f"<td>{headshot}{e(entry['player'])} — {e(entry['team'])} (Round {entry['round']}, "
                        f"Pick {entry['pick_no']})</td>"
                        f"<td>{bar} {entry['value_gap']:+d}</td></tr>"
                    )
                parts.append("</table>")
        else:
            parts.append(f"<p><em>No draft data available for this season's {'rookie ' if is_dynasty else ''}draft yet.</em></p>")

    parts += _extra_sections_html(data, "draft_tracker")

    if data.dynasty_outlook:
        header, caption = dynasty_outlook_view(data.dynasty_outlook)
        parts.append("<h2>🔮 Dynasty Outlook</h2>")
        parts.append(f"<p><em>{e(caption)}</em></p>")
        parts.append("<table><tr>" + "".join(f"<th>{e(h)}</th>" for h in header) + "</tr>")
        for i, r in enumerate(data.dynasty_outlook["teams"], start=1):
            age = f"{r['avg_age']:.1f}" if r["avg_age"] is not None else "—"
            bar = _bar_html(r["outlook"] / 100, "#2c5f2d", width_px=80)
            cells = [str(i), f"{_team_logo_html(r.get('avatar_url'))}{e(r['team'])}", f"{bar} {r['outlook']}"]
            cells += [str(v) for v in r["year_scores"]] + [age, str(r["firsts"]), e(r["window"])]
            parts.append("<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")
        parts.append("</table>")

    parts.append("<p>Go Giants</p>")

    parts.append("</body></html>")
    return "\n".join(parts)


def render_sms_summary(data: NewsletterData) -> str:
    """A short plain-text digest, since SMS should be a teaser, not the full newsletter."""
    lines = [data.title]

    if data.trades:
        top_trade = data.trades[0]
        if top_trade["winner"]:
            lines.append(f"Best trade: {top_trade['winner']} wins it (+{top_trade['value_diff']} value)")

    pickups = [w for w in data.waivers if w["added"]]
    if pickups:
        w = pickups[-1]
        lines.append(f"Latest pickup: {w['team']} added {', '.join(w['added'])}")

    if data.closest_games:
        m = data.closest_games[0]
        winner, loser = m.winner, m.loser
        lines.append(
            f"Nail-biter: {winner['team']} {winner['points']:.1f}-{loser['points']:.1f} {loser['team']}"
        )

    if data.top_scorers:
        s = data.top_scorers[0]
        lines.append(f"Top scorer: {s['player']} ({s['points']:.1f} pts, {s['team']})")

    if data.standings:
        leader = data.standings[0]
        lines.append(f"First place: {leader.team_name} ({leader.record})")

    if data.rulebook_url:
        lines.append(f"Rulebook: {data.rulebook_url}")

    return "\n".join(lines)


def _env_list(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def send_email_newsletter(
    data: NewsletterData,
    html_body: str,
    *,
    smtp_host: str,
    smtp_port: int,
    username: str,
    password: str,
    from_addr: str,
    to_addrs: list[str],
) -> None:
    if not to_addrs:
        raise ValueError("No recipient email addresses configured (NEWSLETTER_EMAILS)")

    msg = EmailMessage()
    msg["Subject"] = f"{data.title} Newsletter"
    msg["From"] = from_addr
    msg["To"] = ", ".join(to_addrs)
    msg.set_content(render_markdown(data))
    msg.add_alternative(html_body, subtype="html")

    with smtplib.SMTP(smtp_host, smtp_port) as smtp:
        smtp.starttls()
        smtp.login(username, password)
        smtp.send_message(msg)


def send_commissioner_reminder(
    *,
    smtp_host: str,
    smtp_port: int,
    username: str,
    password: str,
    from_addr: str,
    to_addr: str,
    form_url: str,
) -> None:
    msg = EmailMessage()
    msg["Subject"] = "Commissioner's Notes - this week's newsletter"
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg.set_content(
        "Hey commish,\n\n"
        "Got anything you want to tell the league this week? Fill this out before "
        f"Tuesday morning and it'll go straight into the newsletter:\n\n{form_url}\n"
    )
    with smtplib.SMTP(smtp_host, smtp_port) as smtp:
        smtp.starttls()
        smtp.login(username, password)
        smtp.send_message(msg)


def send_sms_summary(
    text: str,
    *,
    account_sid: str,
    auth_token: str,
    from_number: str,
    to_numbers: list[str],
) -> None:
    if not to_numbers:
        raise ValueError("No recipient phone numbers configured (NEWSLETTER_PHONES)")

    url = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json"
    for to_number in to_numbers:
        resp = requests.post(
            url,
            data={"From": from_number, "To": to_number, "Body": text},
            auth=(account_sid, auth_token),
            timeout=20,
        )
        resp.raise_for_status()


def load_championship_history(latest_dir: Path) -> dict:
    """Title odds from earlier runs, keyed "season-week", so each week's section can
    show movement since the previous week. Lives in latest_dir, which the workflows
    already commit after every run."""
    try:
        return json.loads((latest_dir / CHAMPIONSHIP_HISTORY_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_championship_history(latest_dir: Path, season: str, week: int, odds: dict) -> None:
    history = load_championship_history(latest_dir)
    history[f"{season}-{week}"] = {r["team"]: round(r["title_pct"], 2) for r in odds["teams"]}
    (latest_dir / CHAMPIONSHIP_HISTORY_FILE).write_text(json.dumps(history, indent=2, sort_keys=True), encoding="utf-8")


def _send_marker_path(latest_dir: Path) -> Path:
    return latest_dir / ".last_sent.json"


def already_sent(latest_dir: Path, season: str, week: int) -> bool:
    """Whether a real send (email or SMS) already went out for this exact
    season+week, per the marker committed alongside latest/ -- guards against
    double-sending the same week's newsletter (e.g. a stale GitHub Actions
    schedule tick still firing after its cron was just changed, racing with a
    manual catch-up dispatch)."""
    try:
        marker = json.loads(_send_marker_path(latest_dir).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return marker.get("season") == season and marker.get("week") == week


def mark_sent(latest_dir: Path, season: str, week: int) -> None:
    _send_marker_path(latest_dir).write_text(
        json.dumps({"season": season, "week": week, "sent_at": datetime.now(timezone.utc).isoformat()}),
        encoding="utf-8",
    )


def resolve_current_league_id(league_id: str, *, max_users: int = 4) -> str:
    """When a Sleeper league renews for a new season it gets a new league ID, and
    the new league's previous_league_id points back at the old one. Follow that
    link forward to the league for the current NFL league season, looking through
    the leagues of the commissioner (then a few other members). Returns the given
    ID unchanged if the league hasn't renewed yet or anything fails."""
    try:
        target = int(get_nfl_state().get("league_season") or 0)
        league = get_league(league_id) or {}
        season = int(league.get("season") or 0)
        while season and season < target:
            users = sorted(get_users(league_id), key=lambda u: not u.get("is_owner"))[:max_users]
            renewed = None
            for user in users:
                leagues = fetch_json(f"{API_BASE}/user/{user['user_id']}/leagues/nfl/{season + 1}") or []
                renewed = next((l for l in leagues if str(l.get("previous_league_id")) == str(league_id)), None)
                if renewed:
                    break
            if not renewed:
                break
            print(f"League {league_id} renewed for {season + 1} as {renewed['league_id']}", file=sys.stderr)
            league_id, season = str(renewed["league_id"]), season + 1
    except (SleeperAPIError, ValueError, KeyError) as exc:
        print(f"Couldn't check for a renewed league, using {league_id} ({exc})", file=sys.stderr)
    return league_id


def newsletter_paused(league_id: str, week: int) -> Optional[str]:
    """Why no newsletter goes out for `week`, or None if one should. Newsletters
    run from the preseason through the league's championship, then pause for the
    NFL postseason and the offseason until the next preseason starts."""
    season_type = get_nfl_state().get("season_type")
    if season_type == "off":
        return "it's the offseason -- newsletters pause until the preseason"
    if season_type == "post":
        return "the fantasy season is over (NFL postseason) -- newsletters pause until the preseason"
    weeks = playoff_weeks(get_league(league_id) or {})
    if weeks and week > max(weeks):
        return f"week {week} is past the championship -- newsletters pause until the preseason"
    return None


def determine_week(league_id: str, explicit_week: Optional[int]) -> int:
    if explicit_week is not None:
        return explicit_week
    state = get_nfl_state()
    print(f"Sleeper NFL state: {state}", file=sys.stderr)
    current_week = int(state.get("week") or 1)
    if state.get("season_type") == "pre":
        # Sleeper's `week` during the preseason already means "this is the current
        # preseason week," not "this week is upcoming/in-progress" the way it does
        # in the regular season -- so no "-1" here, unlike below.
        return max(current_week, 1)
    # Recap the most recently completed week, not the upcoming/in-progress one.
    return max(current_week - 1, 1)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--league-id", default=DEFAULT_LEAGUE_ID, help="Sleeper league ID")
    parser.add_argument(
        "--week", type=int, default=None, help="Week to recap (default: most recently completed week)"
    )
    parser.add_argument(
        "--output-dir", default="output", help="Directory to write the newsletter files to"
    )
    parser.add_argument(
        "--latest-dir",
        default="latest",
        help="Directory for an always-current latest.md/latest.html copy (tracked in git, unlike --output-dir)",
    )
    parser.add_argument(
        "--refresh-players", action="store_true", help="Force re-download of the player directory"
    )
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=None,
        help=(
            "Override: only count trades/waiver moves completed in this many trailing days for "
            "both. Default (omit this flag): waivers scope to since the most recent Tuesday "
            "(matching the weekly send schedule); trades scope to the trailing "
            f"{TRADE_LOOKBACK_DAYS} days (TRADE_LOOKBACK_DAYS)."
        ),
    )
    parser.add_argument(
        "--rivalry-week",
        type=int,
        default=DEFAULT_RIVALRY_WEEK,
        help=f"Week the commissioner manually scheduled rivalry matchups for (default: {DEFAULT_RIVALRY_WEEK})",
    )
    parser.add_argument(
        "--no-rivalry-week",
        action="store_true",
        help=(
            "This league never manually pairs up rivals for a rivalry week -- skip the "
            "Rivals section entirely instead of mislabeling that week's normal "
            "round-robin matchups as rivalries."
        ),
    )
    parser.add_argument(
        "--hide-waiver-pickups",
        action="store_true",
        help="Skip the Top 5 Highest-Value Waiver Pickups section entirely.",
    )
    parser.add_argument(
        "--hide-draft-value-tracker",
        action="store_true",
        help="Skip the (Rookie) Draft Value Tracker section entirely.",
    )
    parser.add_argument(
        "--best-gm-leaderboard",
        action="store_true",
        help=(
            "Add a 'Best GM' leaderboard under Trades, ranking the top "
            f"{GM_LEADERBOARD_LIMIT} managers by total trade value won across every trade "
            "since the day after the most recent Super Bowl (recalculated fresh each run)."
        ),
    )
    parser.add_argument(
        "--dynasty-outlook",
        action="store_true",
        help="Add the Dynasty Outlook section: rosters aged forward 1-3 seasons plus future picks.",
    )
    parser.add_argument(
        "--extra-sections",
        default=None,
        help=(
            "Comma-separated optional sections to add, or 'all': " + ", ".join(EXTRA_SECTIONS) + "."
        ),
    )
    parser.add_argument(
        "--season-type",
        choices=["off", "pre", "regular", "post"],
        default=None,
        help="Override the season phase used for the title (default: auto-detected from Sleeper)",
    )
    parser.add_argument(
        "--league-type",
        choices=["dynasty", "redraft"],
        default="dynasty",
        help="Dynasty leagues get the Rookie Draft Value Tracker section; redraft leagues skip it (default: dynasty)",
    )
    parser.add_argument(
        "--send-email", action="store_true", help="Email the newsletter (see README for required env vars)"
    )
    parser.add_argument(
        "--send-sms", action="store_true", help="Text a short summary via Twilio (see README for required env vars)"
    )
    parser.add_argument(
        "--force-send",
        action="store_true",
        help=(
            "Send even if this exact season+week was already sent (per latest-dir's "
            ".last_sent.json marker) -- normally that's skipped so a stray double-trigger "
            "(e.g. a stale GitHub Actions schedule tick firing after its cron just changed, "
            "racing a manual catch-up dispatch) can't email/text the league twice for the "
            "same week. Use this for a deliberate manual resend."
        ),
    )
    parser.add_argument(
        "--remind-commissioner",
        action="store_true",
        help=(
            "Just email the commissioner a reminder with the Commissioner's Notes form link, "
            "then exit (used by the Monday-night reminder workflow; skips newsletter generation)"
        ),
    )
    parser.add_argument(
        "--commissioner-form-url",
        default=COMMISSIONER_FORM_URL,
        help="Google Form link to send in the Monday-night commissioner reminder (default: this league's form)",
    )
    parser.add_argument(
        "--commissioner-notes-csv-url",
        default=COMMISSIONER_NOTES_CSV_URL,
        help="Published-to-web CSV URL for the commissioner notes sheet (default: this league's sheet)",
    )
    parser.add_argument(
        "--league-logo-url",
        default=None,
        help="Image URL to display at the top of the newsletter (default: none)",
    )
    parser.add_argument(
        "--rulebook-url",
        default=None,
        help="Link to the league rulebook, shown under the title (default: none)",
    )
    parser.add_argument(
        "--weekly-awards",
        action="store_true",
        help=(
            "Generate a comedic 'Week N Awards' section via the Claude API from this "
            "week's real results (needs ANTHROPIC_API_KEY; see README). Skipped with "
            "a message if that's not set, same as email/SMS when their secrets are missing."
        ),
    )
    parser.add_argument(
        "--awards-model",
        default=DEFAULT_AWARDS_MODEL,
        help=f"Claude model ID for weekly awards generation (default: {DEFAULT_AWARDS_MODEL})",
    )
    parser.add_argument(
        "--awards-exclude-teams",
        default=None,
        help=(
            "Comma-separated team names to leave out of Week N Awards entirely (e.g. "
            "teams that are tanking) -- they won't be mentioned, roasted, or counted "
            "in any award's stats. Matched case-insensitively. Everywhere else in the "
            "newsletter (Standings, etc.) still shows every team as usual."
        ),
    )
    args = parser.parse_args(argv)

    if args.remind_commissioner:
        # No reminder when tomorrow's newsletter won't go out. On a Monday night,
        # Sleeper's current week is the one Tuesday's newsletter recaps. If
        # Sleeper can't be reached, send the reminder anyway.
        try:
            league_id = resolve_current_league_id(args.league_id)
            paused = newsletter_paused(league_id, int(get_nfl_state().get("week") or 0))
        except SleeperAPIError as exc:
            print(f"Couldn't check the season with Sleeper, sending the reminder anyway ({exc})", file=sys.stderr)
            paused = None
        if paused:
            print(f"Skipping commissioner reminder: {paused}.", file=sys.stderr)
            return 0
        required = ["SMTP_HOST", "SMTP_USERNAME", "SMTP_PASSWORD", "FROM_EMAIL", "COMMISSIONER_EMAIL"]
        missing = [key for key in required if not os.environ.get(key)]
        if missing:
            print(f"Skipping commissioner reminder: not configured yet (missing {', '.join(missing)})", file=sys.stderr)
            return 1
        try:
            send_commissioner_reminder(
                smtp_host=os.environ["SMTP_HOST"],
                smtp_port=int(os.environ.get("SMTP_PORT", "587")),
                username=os.environ["SMTP_USERNAME"],
                password=os.environ["SMTP_PASSWORD"],
                from_addr=os.environ["FROM_EMAIL"],
                to_addr=os.environ["COMMISSIONER_EMAIL"],
                form_url=args.commissioner_form_url,
            )
            print(f"Emailed commissioner reminder to {os.environ['COMMISSIONER_EMAIL']}")
        except smtplib.SMTPException as exc:
            print(f"Failed to send commissioner reminder: {exc}", file=sys.stderr)
            return 1
        return 0

    weekly_awards_api_key = None
    if args.weekly_awards:
        weekly_awards_api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not weekly_awards_api_key:
            print(
                "Skipping weekly awards: --weekly-awards passed but ANTHROPIC_API_KEY not set",
                file=sys.stderr,
            )

    try:
        args.league_id = resolve_current_league_id(args.league_id)
        week = determine_week(args.league_id, args.week)
        paused = newsletter_paused(args.league_id, week) if args.week is None else None
        if paused:
            print(f"No newsletter for league {args.league_id}: {paused}.", file=sys.stderr)
            return 0
        print(f"Generating newsletter for league {args.league_id}, week {week}...", file=sys.stderr)
        players = get_players(force_refresh=args.refresh_players)
        data = build_newsletter_data(
            args.league_id,
            week,
            players=players,
            lookback_days=args.lookback_days,
            rivalry_week=args.rivalry_week,
            has_rivalry_week=not args.no_rivalry_week,
            season_type=args.season_type,
            league_type=args.league_type,
            commissioner_notes_csv_url=args.commissioner_notes_csv_url,
            league_logo_url=args.league_logo_url,
            rulebook_url=args.rulebook_url,
            weekly_awards_api_key=weekly_awards_api_key,
            weekly_awards_model=args.awards_model,
            weekly_awards_exclude_teams=(
                [name.strip() for name in args.awards_exclude_teams.split(",") if name.strip()]
                if args.awards_exclude_teams
                else None
            ),
            show_waiver_pickups=not args.hide_waiver_pickups,
            show_draft_value_tracker=not args.hide_draft_value_tracker,
            show_gm_leaderboard=args.best_gm_leaderboard,
            championship_history=load_championship_history(Path(args.latest_dir)),
            show_dynasty_outlook=args.dynasty_outlook,
            extra_sections=(
                list(EXTRA_SECTIONS)
                if (args.extra_sections or "").strip().lower() == "all"
                else [k.strip() for k in (args.extra_sections or "").split(",") if k.strip()]
            ),
        )
    except SleeperAPIError as exc:
        print(f"Error fetching data from Sleeper: {exc}", file=sys.stderr)
        return 1

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    md_path = output_dir / f"newsletter_week{week}.md"
    html_path = output_dir / f"newsletter_week{week}.html"
    html_body = render_html(data)

    md_path.write_text(render_markdown(data), encoding="utf-8")
    html_path.write_text(html_body, encoding="utf-8")

    print(f"Wrote {md_path}")
    print(f"Wrote {html_path}")

    latest_dir = Path(args.latest_dir)
    latest_dir.mkdir(parents=True, exist_ok=True)
    (latest_dir / "latest.md").write_text(render_markdown(data), encoding="utf-8")
    (latest_dir / "latest.html").write_text(html_body, encoding="utf-8")
    print(f"Wrote {latest_dir / 'latest.md'} (always-current copy)")
    if data.championship_odds:
        save_championship_history(latest_dir, data.season, week, data.championship_odds)

    skip_send = (
        (args.send_email or args.send_sms)
        and not args.force_send
        and already_sent(latest_dir, data.season, week)
    )
    if skip_send:
        print(
            f"Skipping send: {data.season} week {week} was already sent for this league "
            f"(see {latest_dir / '.last_sent.json'}) -- pass --force-send to resend anyway.",
            file=sys.stderr,
        )
    sent_something = False

    if args.send_email and not skip_send:
        required = ["SMTP_HOST", "SMTP_USERNAME", "SMTP_PASSWORD", "FROM_EMAIL", "NEWSLETTER_EMAILS"]
        missing = [key for key in required if not os.environ.get(key)]
        if missing:
            print(f"Skipping email: not configured yet (missing {', '.join(missing)})", file=sys.stderr)
        else:
            try:
                send_email_newsletter(
                    data,
                    html_body,
                    smtp_host=os.environ["SMTP_HOST"],
                    smtp_port=int(os.environ.get("SMTP_PORT", "587")),
                    username=os.environ["SMTP_USERNAME"],
                    password=os.environ["SMTP_PASSWORD"],
                    from_addr=os.environ["FROM_EMAIL"],
                    to_addrs=_env_list("NEWSLETTER_EMAILS"),
                )
                print(f"Emailed newsletter to {', '.join(_env_list('NEWSLETTER_EMAILS'))}")
                sent_something = True
            except (ValueError, smtplib.SMTPException) as exc:
                print(f"Failed to send email: {exc}", file=sys.stderr)
                return 1

    if args.send_sms and not skip_send:
        required = ["TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM_NUMBER", "NEWSLETTER_PHONES"]
        missing = [key for key in required if not os.environ.get(key)]
        if missing:
            print(f"Skipping SMS: not configured yet (missing {', '.join(missing)})", file=sys.stderr)
        else:
            try:
                send_sms_summary(
                    render_sms_summary(data),
                    account_sid=os.environ["TWILIO_ACCOUNT_SID"],
                    auth_token=os.environ["TWILIO_AUTH_TOKEN"],
                    from_number=os.environ["TWILIO_FROM_NUMBER"],
                    to_numbers=_env_list("NEWSLETTER_PHONES"),
                )
                print(f"Texted summary to {', '.join(_env_list('NEWSLETTER_PHONES'))}")
                sent_something = True
            except (ValueError, requests.RequestException) as exc:
                print(f"Failed to send SMS: {exc}", file=sys.stderr)
                return 1

    if sent_something:
        mark_sent(latest_dir, data.season, week)

    return 0


if __name__ == "__main__":
    sys.exit(main())
