"""Renders a past week with the title the first playoff issue will carry."""
import sys
import newsletter as nl

real_title = nl.NewsletterData.title.fget


def playoff_title(self):
    week, rnd = self.week, self.playoff_round
    self.week, self.playoff_round = 15, "Playoffs"
    try:
        return real_title(self)
    finally:
        self.week, self.playoff_round = week, rnd


nl.NewsletterData.title = property(playoff_title)
sys.exit(nl.main(sys.argv[1:]))
