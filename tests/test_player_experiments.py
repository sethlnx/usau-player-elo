import sqlite3
import unittest
from unittest.mock import patch

from analysis.player_experiments import ExperimentalElo, roster_groups, score, summarize
from analysis.rankings import PUBLISHED, published_rosters
from elo.engine import EloConfig, PlayerElo, PlayerState


class PlayerExperimentsTests(unittest.TestCase):
    def test_debuts_share_a_prior_without_influencing_each_other(self):
        model = PlayerElo(EloConfig(veteran_prior=True))
        model.players[1] = PlayerState(1800., games=20)
        model.players[2] = PlayerState(1700., games=10)
        model.pregame_ratings([1, 2, 3, 4], [5, 6], "college")
        expected = 1300 + (450 + .5 * 350) / 9.5
        self.assertEqual(model.players[3].rating, expected)
        self.assertEqual(model.players[4].rating, expected)
        self.assertEqual(model.players[5].rating, 1300)
        self.assertEqual(model.players[1].rating, 1800)

    def test_lineup_effect_is_postgame_and_diminishes_with_evidence(self):
        model = PlayerElo(EloConfig(lineup_uncertainty=True, provisional_multiplier=1))
        for p in range(6):
            model.players[p] = PlayerState(1500., games=20)
        model._apply([1, 2, 3], 0., "club-men")
        model.players[2].inv_events = 1
        model.pregame_ratings([1, 2, 4], [0, 5])
        self.assertEqual(model.previous_lineup[1], {1, 2, 3})
        model._apply([1, 2, 4], 10., "club-men")
        self.assertEqual([model.players[i].rating for i in (1, 2, 4)],
                         [1515., 1512.5, 1510.])
        model._apply([2, 4, 1], 10., "club-men")
        self.assertEqual(model.players[1].rating, 1525.)
        model._apply([1, 2, 3], 10., "club-men")
        self.assertAlmostEqual(model.players[1].rating, 1535 + 5 / 1.5)

    def test_margin_adjustment_never_predicts_its_own_game(self):
        cfg = EloConfig(**PUBLISHED)
        model = ExperimentalElo(cfg)
        base = PlayerElo(cfg)
        args = ([1, 2], [3, 4], 15, 4)
        self.assertEqual(model.play_game(*args), base.play_game(*args))
        self.assertGreater(model.players[1].rating, base.players[1].rating)
        self.assertAlmostEqual(sum(model.offset.values()), 0.)

    def test_club_change_counts_once_and_within_division(self):
        a = dict(division="college", home_id=1, away_id=2)
        b = dict(a, home_id=3)
        games = [a]*10 + [b, b, dict(b, division="club-men")]
        groups = list(roster_groups(games, {1: [1], 2: ["ghost:a"], 3: [1]},
                                    {1: "A", 2: "B", 3: "C"}))
        self.assertEqual(groups[-3:], [(1, 0), (0, 0), (0, 1)])

    def test_paired_comparison_groups_event_and_scores_ties_in_probability(self):
        def rows(p):
            return score([(2025, i, "college", p, 1, True)
                          for i in (1, 1, 2)], team=True)["test"]
        s = summarize(rows(.5), rows(.75))
        self.assertEqual(s["clusters"], 2)
        self.assertEqual(s["accuracy"], .5)
        self.assertGreater(s["loss_delta_95"][0], 0)

    def test_cached_rosters_match_standalone_queries(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE events(event_id, season, division, start_date, end_date, name);
            CREATE TABLE event_teams(event_id, event_team_id, full_name, display_name);
            INSERT INTO events VALUES (1, 2020, 'college', '2020-01-01', '2020-01-02', 'Cup');
            INSERT INTO event_teams VALUES (1, 2, 'Team A', NULL);
        """)
        maps = {2: [1, 2]}, {2: "A"}
        model = PlayerElo(EloConfig(**PUBLISHED))
        with patch("analysis.rankings.load_maps", return_value=maps) as load:
            for basis in ("completed", "best", "upcoming"):
                args = (db, 2020, model, "college", basis)
                self.assertEqual(published_rosters(*args), published_rosters(*args, maps=maps))
            self.assertEqual(load.call_count, 3)
