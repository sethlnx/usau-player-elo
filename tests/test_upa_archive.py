import unittest
from collections import Counter
from unittest.mock import patch

from bs4 import BeautifulSoup

from scraper.upa_archive import CACHE, collect, results


class UpaArchiveTest(unittest.TestCase):
    def test_video_link_and_forfeit(self):
        row = '<li><a href="/teams/a">BAT</a> vs <a href="/teams/b">B</a> ({}) · Championship Bracket · Video</li>'
        html = BeautifulSoup(row.format('13-15') + row.format('w-f'), 'html.parser')
        match, = results(html, ['Big Ass Truck', 'B'])
        self.assertEqual(match['team_a'], 'Big Ass Truck')
        self.assertEqual(match['score_b'], 15)
        self.assertEqual(match['stage'], 'Championship Bracket')
        with self.assertRaises(ValueError):
            list(results(html, ['BAT', 'B', 'C']))

    @unittest.skipUnless((CACHE / 'champs.pdf').exists(), 'requires cached historical documents')
    def test_archive_offline(self):
        with patch('scraper.upa_archive.page') as page:
            def cached(key, url):
                path = CACHE / (key + '.html')
                if not path.exists():
                    self.skipTest('incomplete local cache')
                return BeautifulSoup(path.read_bytes(), 'html.parser')
            page.side_effect = cached
            fields, games, players = collect()
        self.assertEqual(len(fields), 288)
        self.assertEqual(len(games), 1085)
        self.assertEqual(sum(g['final'] for g in games), 18)
        self.assertEqual(Counter(r['roster'] for r in fields),
                         {'champion': 18, 'season only': 9, 'missing': 261})
        self.assertEqual(Counter(r['evidence'] for r in players), {'champion': 444, 'season': 241})
