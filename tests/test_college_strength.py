import sqlite3
import unittest
from datetime import date
from types import SimpleNamespace

from analysis.team_strength import (Form, TeamReplay, cycle, evaluate, evaluate_divisions,
                                    observations, signals, team_update)


class TeamStrengthTests(unittest.TestCase):
    def test_freeze_before_event_and_wait_for_end(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE events(event_id, start_date, end_date, name, division)")
        events = [(1, "2024-03-01", "2024-03-03"), (2, "2024-03-03", "2024-03-03"),
                  (3, "2024-03-04", "2024-03-05")]
        db.executemany("INSERT INTO events VALUES (?, ?, ?, 'Cup', 'college')", events)
        games = [dict(event_id=i, home_id="a", away_id="b", home_score=13,
                      away_score=7, division="college", date=start)
                 for i, start, _ in events]
        tracker = TeamReplay(db, games, {"a": [1], "b": [2]}, {"a": "A", "b": "B"})
        model = SimpleNamespace(players={1: 1700, 2: 1300}, team_rating=lambda r: model.players[r[0]])
        for _, start, _ in events:
            tracker.before_day(start, model)
        model.players[1] = 2000
        rows, forms = observations(tracker.snapshot(model, "2024-03-06"))
        self.assertEqual([False, False, True], [r[4] for r in rows])
        self.assertEqual([0, 0, 4], [r[5][0] for r in rows])
        self.assertEqual(0, rows[1][5][3])
        self.assertGreater(rows[2][5][3], 0)
        self.assertEqual(3, len(forms["college", "A"].results))
        names = {"a": "Team A", "b": "Team B"}
        self.assertEqual(2, len(tracker.listings("2025-01-01", names)))
        self.assertEqual([], tracker.listings("2025-03-06", names))

    def test_partial_listing_and_fall_transition(self):
        tracker = TeamReplay.__new__(TeamReplay)
        tracker.past = {"a": [("2026-05-20", [1]*20), ("2026-10-07", [2]*3)]}
        model = SimpleNamespace(players={1: 1400, 2: 1900}, team_rating=lambda r: model.players[r[0]])
        last, best, weighted, *_ = tracker.roster_signals("a", "2026-11-01", model)
        self.assertEqual((1900, 1400), (last, best))
        self.assertTrue(1400 < weighted < 1500)
        self.assertEqual(cycle(date(2026, 10, 1)), cycle(date(2027, 2, 1)))
        self.assertEqual(cycle(date(2021, 12, 1)), 2021)

    def test_team_signals_are_symmetric_and_regress_at_turnover(self):
        a, b = Form(), Form()
        day = date(2025, 5, 1)
        team_update(a, b, day, 15, 10)
        self.assertEqual(a.ratings(day), tuple(-v for v in b.ratings(day)))
        self.assertLess(a.ratings(date(2025, 9, 1))[0], a.ratings(day)[0])
        self.assertEqual(signals(a, None, day)[8], 0)

    def test_holdout_scores_cannot_change_fit(self):
        rows = [(1, f"{year}-02-01", "college", 1, True, [1.]*10)
                for year in (2019, 2024, 2025)]
        scores, weights = evaluate(rows)
        rows[-1] = (1, "2025-02-01", "college", 0, True, [1.]*10)
        other, refit = evaluate(rows)
        self.assertEqual(weights, refit)
        self.assertNotEqual(scores["test"], other["test"])

    def test_pro_fixtures_share_season_id_but_forecast_each_day(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE events(event_id, start_date, end_date, name, division)")
        games = [dict(event_id=-1, home_id="a", away_id="b", home_score=15,
                      away_score=9, division="pul", date=day)
                 for day in ("2026-04-01", "2026-04-01", "2026-04-02")]
        tracker = TeamReplay(db, games, {"a": ["ghost:a"]}, {"a": "A", "b": "B"})
        for game in games:
            tracker.before_day(game["date"], None)
        rows, _ = observations(tracker.snapshot(None, "2026-04-03"))
        self.assertEqual(3, len(rows))
        self.assertFalse(any(r[4] for r in rows))
        self.assertEqual([0, 0], [r[5][3] for r in rows[:2]])
        self.assertGreater(rows[2][5][3], 0)
        listed = tracker.listings("2026-04-03", {"a": "A", "b": "B"})
        self.assertEqual([0, 0], [r["roster_size"] for r in listed])
        self.assertEqual(2026, cycle(date(2026, 8, 1), "pul"))
        self.assertEqual(2027, cycle(date(2026, 8, 1), "hs-boys"))

    def test_unseen_division_uses_pooled_fit_without_holdout_leakage(self):
        rows = [(1, "2023-03-01", "club-men", 1, True, [1.] * 10),
                (2, "2025-04-01", "wul", 1, False, [1.] * 10)]
        report, weights = evaluate_divisions(rows, ["pul"])
        self.assertEqual(weights["pul"], weights["wul"])
        self.assertGreater(weights["pul"][3], 0)
        self.assertEqual({}, report["scores"]["test"])
        self.assertEqual(1, report["scores"]["all_test"]["full"]["games"])
        rows[-1] = (2, "2025-04-01", "wul", 0, False, [1.] * 10)
        self.assertEqual(weights, evaluate_divisions(rows, ["pul"])[1])
