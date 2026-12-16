import sqlite3
import unittest

from bs4 import BeautifulSoup

from analysis.field_strength import cutoffs
from scraper.build_db import SCHEMA
from scraper.champion_history import check_winners, parse_pages
from scraper.early_club import bracket, insert, profiles, read_events, CACHE


class EarlyClubTests(unittest.TestCase):
    def test_program_not_box_score(self):
        html = '''<table><tr><td>Riot<table><tr><td>#</td><td>Name</td></tr>
            <tr><td>7</td><td>Test Player</td></tr></table></td></tr></table>'''
        roster = profiles(BeautifulSoup(html, 'html.parser'))
        self.assertEqual(roster['riot'], [('7', 'Test Player', None, None, None, None)])

    def test_championship_depth(self):
        semi = dict(home={}, away={})
        final = dict(home={'previous': semi}, away={'previous': semi})
        self.assertEqual([depth for _, depth in bracket(final)], [1, 1, 0])

    def test_winner_check_and_page_continuation(self):
        pages = [''] * 54
        pages[8] = '2013 Revolver (CA)\nA Name\nCoach: B Name'
        pages[9] = 'C Name\n2014 Other (NY)\nD Name'
        rows = list(parse_pages(pages))
        self.assertEqual([r['player_as_printed'] for r in rows], ['A Name', 'C Name'])
        event = (2013, 'National Championships', '', '', '', 'club-men')
        game = ('1', 'Final', '', '', 'Other', 'Revolver', 10, 15)
        check_winners(rows, [(event, [game], {})])
        with self.assertRaises(ValueError):
            check_winners(rows, [(event, [game[:-2] + (15, 10)], {})])

    def test_partial_championship_does_not_reset_floor(self):
        history = {'events': [('', 'USA Ultimate National Championships', y, 0)
                              for y in [2012, 2014, 2015]]}
        self.assertEqual(cutoffs(history, {0: 1500, 1: 1750, 2: 1720})[0][0], (1720, 'S'))

    @unittest.skipUnless((CACHE / 'teams11.html').exists(), 'requires cached historical pages')
    def test_complete_archive_replay(self):
        from unittest.mock import patch
        with patch('scraper.early_club.subprocess.check_output', side_effect=unittest.SkipTest('cache incomplete')):
            events = list(read_events())
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript(SCHEMA)
        self.assertEqual(insert(db, events), dict(events=15, games=693, teams=192, roster_entries=4766))
        self.assertFalse(insert(db, events))
        self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
