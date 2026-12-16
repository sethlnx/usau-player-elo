import json
from collections import defaultdict
import sqlite3
import tempfile
import unittest
from pathlib import Path

from analysis.backtest import DB_PATH
from analysis.site import (add_archived_results, _played_event_ids, bucket_urls, college_finals, load_csv,
                           load_player_box_score_payload,
                           load_player_metric_payload, load_ufa_payload,
                           sidecar_version, ufa_game_ratings, write_views)


class SiteAssetContractTests(unittest.TestCase):
    def test_archive_only_adds_reported_results_to_tournament_view(self):
        tourneys = {'teams': [], 'series': [], 'events': []}
        details = defaultdict(dict)
        add_archived_results(tourneys, details)
        self.assertEqual(set(details), set(range(2005, 2011)))
        self.assertEqual(len(tourneys['events']), 18)
        self.assertEqual(len(tourneys['series']), 1)
        self.assertEqual(len(set(tourneys['series'][0][1])), 18)
        count = 0
        for i, event in enumerate(tourneys['events']):
            self.assertEqual(event[11:], [None, '', 0, 'archive'])
            self.assertEqual(set(details[event[2]][i]), {'archive'})
            record = details[event[2]][i]['archive']
            self.assertEqual(len(record['places']), 16)
            final, = (g for g in record['games'] if g[0] == 'Final')
            winner = final[1] if final[3] > final[4] else final[2]
            self.assertEqual(tourneys['teams'][event[10]], winner)
            self.assertEqual(record['places'][0], ['1', winner])
            count += len(record['games'])
        self.assertEqual(count, 1085)

    def test_team_page_defers_unrelated_views(self):
        payload = {"players": [["A"] + [0]*7 + ["-42"]], "coaches": [], "ufa": {},
                   "clubs": {"completed": [["team"]]},
                   "tourneys": {"teams": ["Team"], "events": [], "series": []}}
        core = {"events": [["2025-01-01", "Cup", 2025, 1]], "gameClubs": ["team"],
                "teamKey": {"Team": "team"}, "teams": {"team": []},
                "headToHead": [], "trends": {}, "coaches": {}, "coachNames": {}}
        with tempfile.TemporaryDirectory() as tmp:
            write_views(Path(tmp), payload, core)
            self.assertEqual(payload["seasons"], [2025])
            self.assertEqual(payload["clubs"]["completed"], [["team"]])
            self.assertFalse({"players", "coaches", "ufa"} & payload.keys())
            self.assertNotIn("events", payload["tourneys"])
            views = {}
            for name, url in payload["viewJs"].items():
                filename, version = url.split("?v=")
                script = (Path(tmp) / filename).read_text()
                self.assertEqual(len(version), 12)
                views[name] = json.loads(json.loads(script.split("=JSON.parse(")[1][:-3]))
            self.assertEqual(views["history"]["rated"], [-42])
            self.assertFalse({"trends", "headToHead", "coaches"} & views["history"].keys())
            self.assertEqual(views["tournaments"]["keys"]["Team"], "team")
            self.assertEqual(views["records"]["clubs"], ["team"])
            self.assertEqual(views["trends"]["events"], core["events"])

    def test_college_finals_match_champion_and_skip_unplayed_games(self):
        events = [[i, "A & B", 2026, div, "", day, "", 4, 0, 0, 1]
                  for i, div, day in [(7, 1, "2026-10-01"), (8, 5, "2026-11-01"),
                                      (9, 0, "2026-12-01"), (10, 1, "2026-12-02")]]
        detail = {i: {"t": [0, 1], "b": [
            ["champ", 0, [[[0, 1, 15, 8, 0]]]],
            ["champ", 0, [[[0, 1, 7, 13 if i != 3 else None, 0]]]]]}
                  for i in range(4)}
        html = college_finals({"events": events, "detail": detail, "teams": ["X", "Y"]})
        self.assertEqual(html.count("<a "), 2)
        self.assertLess(html.index("#t/8"), html.index("#t/7"))
        self.assertIn("A &amp; B", html)
        self.assertIn("<strong>Y</strong><b>13</b>", html)

    def test_played_events_require_a_nonzero_complete_score(self):
        con = sqlite3.connect(":memory:")
        self.addCleanup(con.close)
        con.execute(
            "CREATE TABLE games (event_id INTEGER, home_score INTEGER, "
            "away_score INTEGER)"
        )
        con.executemany(
            "INSERT INTO games VALUES (?, ?, ?)",
            [
                (1, 0, 0),       # Scheduled fixture.
                (2, None, None),
                (3, 8, None),    # Partial score.
                (4, 15, 0),      # Played shutout.
                (5, 12, 12),     # Played draw.
            ],
        )
        self.assertEqual({4, 5}, _played_event_ids(con))

        con.execute(
            "UPDATE games SET home_score=13, away_score=9 WHERE event_id=1"
        )
        self.assertEqual({1, 4, 5}, _played_event_ids(con))

    def test_sidecar_urls_change_with_data_and_generator_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "history.json"
            generator = Path(tmp) / "generator.py"
            source.write_text("first")
            generator.write_text("first")
            first = sidecar_version((source,), (generator,))
            urls = bucket_urls(Path("p"), {0: {}, 31: {}}, first)
            self.assertEqual(f"p/0.js?v={first}", urls["0"])
            self.assertEqual(f"p/31.js?v={first}", urls["31"])

            source.write_text("second")
            self.assertNotEqual(first, sidecar_version((source,), (generator,)))

            source.write_text("first")
            generator.write_text("second")
            self.assertNotEqual(first, sidecar_version((source,), (generator,)))

    def test_trends_preserve_distinct_events_and_population_medians(self):
        from analysis.history_split import _combo

        events = [
            ["2025-05-01", "Tournament A", 2025, 0],
            ["2025-05-01", "Tournament B", 2025, 0],
        ]
        # Player 0 attends both events but finishes outside the season-end top
        # 25. The first event must still occupy its own axis position and carry
        # its population median even though none of the drawn lines attended.
        items = [("0", [[0, 1], [1000, 1000]])]
        items.extend(
            (str(i), [[1], [2000 + i]])
            for i in range(1, 26)
        )

        trend = _combo(
            items, events, [2025], {2025: 0}, str, {}, None, None,
        )

        self.assertEqual(26, trend["n"])
        self.assertEqual(
            [str(i) for i in range(25, 0, -1)],
            [row[0] for row in trend["top"]],
        )
        self.assertTrue(all(row[2] == [1] for row in trend["top"]))
        self.assertEqual([0, 1], trend["med"][0])
        self.assertEqual([1000, 2012.5], trend["med"][1])


    def test_player_metric_payload_preserves_missing_scores_and_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "player_metrics.csv"
            path.write_text(
                "player_id,ovr,thr,pos,off,def,goals,assists,blocks,turnovers,"
                "season,thr_reliability,pos_reliability,off_reliability,"
                "def_reliability,stats_through,history_seasons,"
                "weighted_prior_throw_attempts,model_version\n"
                "7,88,67,74,,68,26,29,4,12,2026,0.7309,0.8,,0.618,"
                "2026-08-08,3,145.5,ufa-eb-v4\n"
            )
            payload, meta = load_player_metric_payload(path)
            missing, missing_meta = load_player_metric_payload(
                Path(tmp) / "absent.csv"
            )
        self.assertEqual(
            [88, 67, 74, None, 68, 26, 29, 4, 12, 2026, 73, 80, None,
             62, "2026-08-08", 3, 145],
            payload["7"],
        )
        self.assertEqual(
            {"modelVersion": "ufa-eb-v4", "season": 2026,
             "statsThrough": "2026-08-08"},
            meta,
        )
        self.assertEqual(({}, {}), (missing, missing_meta))

    def test_box_score_payload_aggregates_complete_events_by_division(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "player_box_scores.csv"
            path.write_text(
                "player_id,season,division,goals,assists,blocks,turnovers,"
                "plus_minus,edge_proxy,team_games,event_end_date,coverage_flags,"
                "model_version\n"
                "7,2025,club-women,3,21,2,17,9,14.82,6,2025-10-26,"
                "gabt-complete,source-aware-edge-v2\n"
                "7,2025,club-mixed,1,2,0,1,2,1.50,6,2025-09-14,"
                "gabt-complete,source-aware-edge-v2\n"
                "9,2025,club-women,4,3,,,7,,6,2025-09-14,"
                "\"missing:blocks,turnovers\",source-aware-edge-v2\n"
            )
            payload, meta = load_player_box_score_payload(path)
            missing, missing_meta = load_player_box_score_payload(
                Path(tmp) / "absent.csv"
            )
        self.assertEqual(3, len(payload["7"]))
        self.assertEqual(
            [2025, -1, 4, 23, 2, 18, 11, 16.32, 1.36, 12, 2, "2025-10-26"],
            payload["7"][0],
        )
        self.assertEqual(
            [2025, 4, 3, 21, 2, 17, 9, 14.82, 2.47, 6, 1, "2025-10-26"],
            payload["7"][2],
        )
        self.assertNotIn("9", payload)
        self.assertEqual({
            "modelVersion": "source-aware-edge-v2",
            "latestSeason": 2025,
            "statsThrough": "2025-10-26",
            "statsThroughBySeasonDivision": {
                "2025|-1": "2025-10-26",
                "2025|3": "2025-09-14",
                "2025|4": "2025-10-26",
            },
        }, meta)
        self.assertEqual(({}, {}), (missing, missing_meta))
    def test_best_roster_without_played_roster_gets_a_lazy_bucket(self):
        from analysis.history_split import split

        history = {
            "events": [["2026-01-01", "Test", 2026, 0]],
            "players": {},
            "teams": {},
            "rosters": {},
            "bestRosters": {"canada:test:club": [0, "2026-01-01", []]},
            "people": [],
            "peoplePid": [],
        }
        _, player_buckets, roster_buckets, _ = split(
            history, {}, {}, player_roles={"9": [2026, 3, 80, 1]},
        )
        role_bucket = player_buckets[9 % 32]
        self.assertEqual([2026, 3, 80, 1], role_bucket["@9"])
        self.assertEqual(1, len(roster_buckets))
        bucket = next(iter(roster_buckets.values()))
        self.assertIn("canada:test:club", bucket["b"])

    def test_revolver_history_includes_wucc_2026(self):
        history = json.loads((DB_PATH.parent / "history.json").read_text())
        wucc_index = next(
            index
            for index, event in enumerate(history["events"])
            if event[1] == "WFDF WUCC 2026" and event[3] == 0
        )
        deltas = history["teams"]["revolver"][0]
        event_indices = []
        current = 0
        for delta in deltas:
            current += delta
            event_indices.append(current)

        self.assertIn(wucc_index, event_indices)



    def test_head_to_head_ignores_draws_and_self_fixtures(self):
        from analysis.history_split import head_to_head_records

        history = {
            "events": [["2026-01-01", "Test", 2026, 0]],
            "games": {
                "0": [
                    [1, 2, 10, 8, 0, 0, 0],
                    [2, 1, 7, 9, 0, 0, 0],
                    [1, 2, 8, 8, 0, 0, 0],
                    [3, 3, 10, 1, 0, 0, 0],
                ]
            },
        }

        self.assertEqual(
            head_to_head_records(history),
            [[1, 2, "2026-01-01", 2, 0]],
        )

    def test_ufa_payload_contains_current_and_historical_rosters(self):
        con = sqlite3.connect(DB_PATH)
        try:
            players = {
                int(row["player_id"]): row
                for row in load_csv("player_elo.csv")
            }
            history = json.loads((DB_PATH.parent / "history.json").read_text())
            payload = load_ufa_payload(con, players, history)
            linked_year, linked_team, linked_player = next(
                (int(year), team, player)
                for year, teams in payload.items()
                for team in teams
                for player in team["roster"]
                if player["linked"]
            )
            role_rows = {
                (linked_player["pid"], linked_year): {
                    "role": "handler", "confidence": "0.75",
                }
            }
            payload_with_roles = load_ufa_payload(
                con, players, history, role_rows,
            )
        finally:
            con.close()

        self.assertIn("2012", payload)
        self.assertTrue(any(team["rating"] is not None for team in payload["2012"]))
        self.assertIn("2025", payload)
        self.assertGreaterEqual(len(payload["2025"]), 20)
        team = payload["2025"][0]
        self.assertTrue(team["name"])
        self.assertGreater(team["wins"] + team["losses"], 0)
        self.assertGreater(len(team["roster"]), 0)
        team_id = team["id"].split(":", 1)[1]
        self.assertEqual(
            ufa_game_ratings(history)[(2025, team_id)],
            team["rating"],
        )
        role_player = next(
            player
            for candidate in payload_with_roles[str(linked_year)]
            if candidate["id"] == linked_team["id"]
            for player in candidate["roster"]
            if player["pid"] == linked_player["pid"]
        )
        self.assertEqual("handler", role_player["role"])
        self.assertEqual(0.75, role_player["roleConfidence"])

if __name__ == "__main__":
    unittest.main()
