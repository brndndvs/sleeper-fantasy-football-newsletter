# Running the newsletters on autopilot

Everything runs on GitHub Actions in this repo. Nothing depends on Claude Code.
The only outside pieces are:

- **cron-job.org** (free). It starts each workflow at an exact time every week,
  because GitHub's own scheduler is unreliable. It has skipped a week entirely,
  and in late 2026 it was running 5–22 hours late.
- **The secrets already saved in this repo** (Settings → Secrets and variables →
  Actions). These are the email login, the Twilio keys for texts, and
  `ANTHROPIC_API_KEY` for the weekly awards.

## What runs when

| Workflow | File | cron-job.org time (US Eastern) | Request body |
|---|---|---|---|
| Diddy Party commissioner reminder | `redraft-commissioner-reminder.yml` | Monday 5:59 PM | `{"ref":"main"}` |
| Dynasty commissioner reminder | `commissioner-reminder.yml` | Monday 5:58 PM | `{"ref":"main"}` |
| Dynasty newsletter | `weekly-newsletter.yml` | Tuesday 2:58 AM | `{"ref":"main","inputs":{"send":"true"}}` |
| Diddy Party newsletter | `redraft-newsletter.yml` | Tuesday 3:08 AM | `{"ref":"main","inputs":{"send":"true"}}` |

GitHub's own schedule stays on as a fallback. When it fires late, nothing gets
sent twice:

- A newsletter is skipped if that week was already sent. This is tracked in
  `latest/.last_sent.json` and `latest-redraft/.last_sent.json`.
- A commissioner reminder is skipped if one already went out in the last 12
  hours.
- Runs of the same workflow wait in line instead of overlapping.

Keep the two newsletters at least 10 minutes apart. Both save their output to
the repo when they finish.

## One-time setup

### 1. Create a GitHub token that can start workflows

1. On GitHub, go to **Settings → Developer settings → Personal access tokens →
   Fine-grained tokens → Generate new token**.
2. **Token name:** `cron-job.org newsletter`.
3. **Expiration:** pick the longest option offered. Put a reminder in your
   calendar a week before it expires (see "Yearly upkeep").
4. **Repository access:** *Only select repositories* →
   `sleeper-fantasy-football-newsletter`.
5. **Permissions → Repository permissions → Actions: Read and write.** Leave
   everything else alone.
6. Generate it and copy the token (it starts with `github_pat_`). GitHub only
   shows it once. Paste it only into cron-job.org.

### 2. Create the four jobs on cron-job.org

Sign up at <https://cron-job.org>. In your account settings, set the time
zone to **America/New_York**. That way the times above stay correct through
daylight saving changes, with no separate summer and winter jobs.

For each row of the table, click **Create cronjob** and fill in:

- **Title:** the workflow name from the table.
- **URL:**
  `https://api.github.com/repos/brndndvs/sleeper-fantasy-football-newsletter/actions/workflows/<File>/dispatches`
  (replace `<File>` with the file name from the table, e.g. `weekly-newsletter.yml`).
- **Execution schedule:** Custom → pick the weekday, hour and minute from the table.
- **Advanced → Request method:** `POST`.
- **Advanced → Headers** (add each one):
  - `Accept: application/vnd.github+json`
  - `Authorization: Bearer <your github_pat_ token>`
  - `X-GitHub-Api-Version: 2022-11-28`
  - `Content-Type: application/json`
- **Advanced → Request body:** the body from the table, exactly as written.
- **Notifications:** turn on emails for failed executions.

A successful call returns HTTP **204** with an empty response. GitHub then
starts the run, which you can watch in the repo's **Actions** tab.

### 3. Test without emailing anyone

1. Temporarily change the **Dynasty newsletter** job's body to
   `{"ref":"main"}`. Leaving out `"send":"true"` makes it a preview: it builds
   the newsletter and saves it to `latest/`, but emails and texts no one.
2. Click **Test run**. You should get **204**, and a new "Weekly Newsletter"
   run should appear in the Actions tab within a minute.
3. Change the body back to `{"ref":"main","inputs":{"send":"true"}}`.

The other three jobs use the same token and permission. If this test works,
they will too. Testing a commissioner reminder job would actually email the
commissioner.

## Day-to-day

- **If a run fails,** GitHub emails you (the repo owner), and so does
  cron-job.org if you turned on its notifications.
- **To send a newsletter by hand:** Actions tab → pick the workflow → **Run
  workflow** → tick **send**. Tick **force_send** only to deliberately send
  the same week again.
- **To pause a league:** Actions tab → pick the workflow → **⋯ → Disable
  workflow**, and pause its cron-job.org job. Disabling the workflow alone is
  enough to stop every send. Re-enable both to resume.

## Yearly upkeep

- **GitHub token:** create a new one before the old one expires (step 1). Then
  paste it into the `Authorization` header of all four cron-job.org jobs.
- **New Sleeper season:** when a league renews, Sleeper gives it a new league
  ID. You can see it in the league's URL on sleeper.com. Update:
  - Dynasty: `DEFAULT_LEAGUE_ID` in `newsletter.py`
  - Diddy Party: the `--league-id` value in `.github/workflows/redraft-newsletter.yml`
- **Best GM window:** `GM_LEADERBOARD_START` in `newsletter.py`. Set it to the
  day after the Super Bowl, which is when the dynasty trading season starts.
- **Tanking teams left out of the dynasty awards:** `--awards-exclude-teams` in
  `.github/workflows/weekly-newsletter.yml`.
- **Weekly awards:** they need credit on the Anthropic API account that owns
  `ANTHROPIC_API_KEY` (console.anthropic.com). That account is separate from
  any Claude subscription. If the key runs out of credit or the model named in
  `DEFAULT_AWARDS_MODEL` (`newsletter.py`) is retired, the newsletter still
  sends, just without the awards section.
