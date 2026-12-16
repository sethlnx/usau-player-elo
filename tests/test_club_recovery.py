import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from identity import resolve
from scraper.build_db import SCHEMA
from scraper.restore_club_series import restore


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / 'html.db'
        self.main = self.root / 'main.db'
        self.db = sqlite3.connect(self.main.as_uri(), uri=True)
        self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA)
        self.db.execute("INSERT INTO events(event_id,season,name,url) VALUES(1,2018,'Other','other')")
        self.db.commit()
        with sqlite3.connect(self.source) as html:
            html.executescript(SCHEMA)
            for i, division in enumerate(['club-men', 'club-women', 'college'], 1):
                html.execute("""INSERT INTO events(event_id,season,name,url,start_date,end_date,division)
                             VALUES(?,2024,'2024 USA Ultimate Club Championships','url',
                                    '2024-10-24','2024-10-27',?)""", (i, division))
                for team in ('a', 'b'):
                    key = f'{team}{i}'
                    html.execute('INSERT INTO event_teams(event_team_id,event_id,full_name) VALUES(?,?,?)',
                                 (key, i, key))
                    html.execute('INSERT INTO roster_entries(event_team_id,name) VALUES(?,?)',
                                 (key, f'Player {key}'))
                html.execute("""INSERT INTO games(event_id,game_key,stage,home_id,away_id,
                              home_score,away_score,status) VALUES(?,'key','Final',?,?,15,8,'Final')""",
                             (i, f'a{i}', f'b{i}'))
        html.close()

    def test_preview_and_idempotent_recovery(self):
        self.assertEqual(len(restore(self.db, self.source)), 2)
        self.assertEqual(self.db.execute('SELECT count(*) FROM games').fetchone(), (0,))
        rows = restore(self.db, self.source, apply=True)
        self.assertEqual([(i, div) for i, div, _, _ in rows], [(2, 'club-men'), (3, 'club-women')])
        self.assertEqual(restore(self.db, self.source, apply=True), [])
        self.assertEqual(self.db.execute('SELECT count(*) FROM roster_entries').fetchone(), (4,))
        self.assertEqual(self.db.execute('SELECT sum(home_score) FROM games').fetchone(), (30,))
        self.assertEqual(self.db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_unresolved_team_rolls_back_all_divisions(self):
        with sqlite3.connect(self.source) as html:
            html.execute("DELETE FROM event_teams WHERE event_team_id='a2'")
        html.close()
        with self.assertRaisesRegex(ValueError, 'Unresolved teams'):
            restore(self.db, self.source, apply=True)
        self.assertEqual(self.db.execute('SELECT count(*) FROM events').fetchone(), (1,))

    def test_resolver_keeps_old_links_when_earlier_scan_rows_appear(self):
        restore(self.db, self.source, apply=True)
        with patch.object(resolve, 'DB_PATH', self.main), \
                patch.object(resolve, 'AMBIGUITY_REPORT', self.root / 'ambiguities.csv'), \
                patch('builtins.print'):
            resolve.main()
            before = dict(self.db.execute('SELECT name,player_id FROM roster_players'))
            self.db.execute("INSERT INTO roster_entries(rowid,event_team_id,name) VALUES(-1,'b1','Added')")
            self.db.commit()
            resolve.main()
        after = dict(self.db.execute('SELECT name,player_id FROM roster_players'))
        self.assertGreater(after.pop('Added'), max(before.values()))
        self.assertEqual(after, before)

    def test_split_and_merge_prioritize_largest_overlap(self):
        self.assertEqual(resolve.retain_ids({(('split', 'small'), 1): 2, (('split', 'big'), 1): 4,
                                             (('merged',), 2): 2, (('merged',), 3): 3}),
                         {('split', 'big'): 1, ('merged',): 3})
