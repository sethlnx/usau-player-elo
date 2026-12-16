"""Recover pre-2014 US Opens and Nationals from USAU stats and Ultiarchive draws.

The published archive supplies the score, clock and round; USAU supplies every
player observation. Reject changed fields rather than guessing missing rosters.
"""
import argparse
from collections import Counter, defaultdict
from datetime import datetime
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from identity.resolve import norm_name

CACHE = Path(__file__).resolve().parents[1] / 'data' / 'early'
STATS = 'https://archive.usaultimate.org/news/'
ARCHIVE = 'https://ultiarchive.com/tournaments/'
GAME_COUNTS = {'n2011': (61, 61, 61), 'n2012': (57, 58, 59), 'n2013': (50, 50, 50)}
EVENTS = {
    'n2011': ('teams11', '2011-club-championships-team-info', '2011-10-27', '2011-10-30', 'New_York'),
    'n2012': ('teams12', '2012-club-championships-team-info', '2012-10-25', '2012-10-28', 'New_York'),
    'o2012': ('open12', '2012-us-open-statistics', '2012-07-05', '2012-07-08', 'Denver'),
    'o2013': ('open13', '2013-us-open-statistics', '2013-07-04', '2013-07-07', 'New_York'),
    'n2013': ('stats13', '2013-national-championships-statistics', '2013-10-17', '2013-10-20', 'Chicago'),
}
DIVISIONS = {'open': 'club-men', 'mixed': 'club-mixed', 'womens': 'club-women'}
CLUBS = {'CLX': 'The Chad Larson Experience', 'Chad Larson Experience': 'The Chad Larson Experience',
         'Machine': 'Chicago Machine', 'The DOH Abides': "D'oh! Abides", 'Riot': 'Seattle Riot',
         'Ozone': 'Atlanta Ozone'}


def page(key, url):
    path = CACHE / (key + '.html')
    if not path.exists():
        CACHE.mkdir(parents=True, exist_ok=True)
        time.sleep(1)
        data = subprocess.check_output(['curl', '-fsSL', '--max-time', '30', url])
        path.write_bytes(data)
    return BeautifulSoup(path.read_bytes(), 'html.parser')


def team_key(name):
    key = re.sub('[^a-z0-9]', '', norm_name(name))
    return {'clx': 'chadlarsonexperience', 'revolutioncolombia': 'revolution'}.get(key, key)


def rosters(soup):
    # The 2012 stats list mixed first, unlike both 2013 pages.
    fields = {}
    for table in soup.select('table'):
        if table.find('table') or len(table.select('tr')) < 100:
            continue
        teams = defaultdict(list)
        for row in table.select('tr')[1:]:
            team, number, player, *stats = [' '.join(x.get_text(' ', strip=True).split())
                                             for x in row.select('td')]
            if player.lower() == 'unknown' or len(player.split()) < 2:
                continue
            if len(stats) != 4 or not all(x.isdigit() for x in stats):
                raise ValueError(f'Unexpected box score for {player}')
            teams[team_key(team)].append((number, player, *stats))
        fields[frozenset(teams)] = teams
    if len(fields) != 3:
        raise ValueError('Expected three distinct USAU roster tables')
    return fields


def profiles(soup):
    """2011/12 USAU programs list names and numbers, not box scores."""
    teams = {}
    for table in soup.select('table'):
        inner = table.find('table')
        if not inner:
            continue
        team = team_key(next(table.select_one('td').stripped_strings))
        players = []
        for row in inner.select('tr')[1:]:
            number, name, *_ = [' '.join(x.get_text(' ', strip=True).split())
                                for x in row.select('td')]
            if len(name.split()) < 2:
                raise ValueError(f'Check program roster: {team}, {name}')
            players.append((number, name, None, None, None, None))
        if team in teams:
            raise ValueError(f'Ambiguous program roster: {team}')
        teams[team] = players
    return teams


def unpack(value):
    """Decode the schedule embedded in the public HTML (no API calls)."""
    if 'mapValue' in value:
        return {k: unpack(v) for k, v in value['mapValue'].get('fields', {}).items()}
    if 'arrayValue' in value:
        return [unpack(v) for v in value['arrayValue'].get('values', [])]
    return next(iter(value.values()))


def bracket(game, depth=0):
    for side in ('home', 'away'):
        if game[side].get('previous'):
            yield from bracket(game[side]['previous'], depth + 1)
    yield game, depth


def fixtures(soup, zone):
    doc, = [body['schedule'] for el in soup.select('script[type="application/json"]')
            if 'schedule' in (body := json.loads(json.loads(el.text)['body']).get('fields', {}))]
    schedule = unpack(doc)
    teams = schedule['teams']
    title = True
    for stage in schedule['stages']:
        for group in stage['gameGroups']:
            label = group['name']
            if group['type'] == 'pool':
                games = [(game, None, rd['startTime']) for rd in group['rounds'] for game in rd['games']]
            else:
                games = [(game, depth, game.get('startTime')) for game, depth in bracket(group['game'])]
            for game, depth, stamp in games:
                a, b = game['home'], game['away']
                if 'score' not in a or 'score' not in b:
                    continue
                ids = [side.get('teamId') or group['seeds'][side['seedId']] for side in (a, b)]
                home, away = [teams[k]['name'] for k in ids]
                dt = datetime.fromtimestamp(int(stamp)/1000, ZoneInfo('America/' + zone))
                stage_name = label
                if depth is not None and title:
                    stage_name = ['Final', 'Semifinals', 'Quarterfinals', 'Round of 16'][depth]
                yield (game['id'], stage_name, dt.date().isoformat(), dt.strftime('%I:%M %p'),
                       home, away, int(a['score']), int(b['score']))
            if group['type'] == 'bracket':
                title = False


def read_events():
    for key, (source, slug, start, end, zone) in EVENTS.items():
        info = page(source, STATS + slug + '/')
        program = source.startswith('teams')
        fields = profiles(info) if program else rosters(info)
        nationals = key.startswith('n')
        tournament = 'national-championships' if nationals else 'us-open-championships'
        name = 'USA Ultimate National Championships' if nationals else 'US Open Ultimate Championships'
        for index, (suffix, division) in enumerate(DIVISIONS.items()):
            url = f'{ARCHIVE}{tournament}-club/years/{key[1:]}/divisions/club-{suffix}'
            soup = page(key + '-' + suffix, url)
            games = list(fixtures(soup, zone))
            teams = sorted({team for game in games for team in game[4:6]})
            keys = frozenset(map(team_key, teams))
            players = {k: fields[k] for k in keys} if program else fields[keys]
            expected = GAME_COUNTS[key][index] if nationals else 31
            if (len(games) != expected or len({g[0] for g in games}) != expected
                    or len(teams) != (16 if nationals else 8) or len(teams) != len(players)
                    or min(map(len, players.values())) < 7
                    or any(not start <= g[2] <= end or g[4] == g[5] or g[6] == g[7] for g in games)
                    or sum(g[1] == 'Final' for g in games) != 1):
                raise ValueError(f'Invalid schedule or rosters: {key} {division}')
            # Compare the decoded tree with the separately rendered list. It
            # includes unscored placement fixtures, which are not observations.
            scores = Counter()
            for li in soup.select('li'):
                score = re.search(r'\((\d+)-(\d+)\)', li.get_text(' ', strip=True))
                if score:
                    a, b = [x.get_text(strip=True) for x in li.select('a[href^="/teams/"]')]
                    scores[a, b, *map(int, score.groups())] += 1
            if scores != Counter(g[4:] for g in games):
                raise ValueError(f'Game list and schedule differ: {url}')
            yield (int(key[1:]), name, url, start, end, division), games, {
                team: players[team_key(team)] for team in teams}


def insert(con, events):
    counts = Counter()
    with con:
        for event, games, teams in events:
            year, name, url, start, end, division = event
            if con.execute('SELECT 1 FROM events WHERE division=? AND (url=? OR '
                           '(name=? AND start_date=?))', (division, url, name, start)).fetchone():
                continue
            eid = con.execute('INSERT INTO events(season,name,url,start_date,end_date,division,'
                              'has_schedule,complete) VALUES(?,?,?,?,?,?,1,1)', event).lastrowid
            ids = {}
            for team, players in teams.items():
                tid = f'early:{year}:{division}:{start}:{team_key(team)}'
                ids[team] = tid
                con.execute('INSERT INTO event_teams(event_team_id,event_id,display_name,full_name,'
                            'roster_fetched) VALUES(?,?,?,?,1)', (tid, eid, team, CLUBS.get(team, team)))
                con.executemany('INSERT INTO roster_entries(event_team_id,number,name,points,assists,'
                                'ds,turns) VALUES(?,?,?,?,?,?,?)', [(tid, *p) for p in players])
                counts['roster_entries'] += len(players)
            con.executemany('INSERT INTO games(event_id,game_key,stage,date,time,home_id,away_id,'
                            "home_score,away_score,status) VALUES(?,?,?,?,?,?,?,?,?,'Final')",
                            [(eid, k, label, d, t, ids[a], ids[b], x, y)
                             for k, label, d, t, a, b, x, y in games])
            counts.update(events=1, games=len(games), teams=len(teams))
    return counts


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, help='existing database copy; omit for validation only')
    args = parser.parse_args()
    events = list(read_events())
    for event, games, teams in events:
        print(event[0], event[1], event[-1], len(games), sum(map(len, teams.values())),
              next(g[4:] for g in games if g[1] == 'Final'))
    if args.db:
        con = sqlite3.connect(args.db.resolve().as_uri() + '?mode=rw', uri=True)
        try:
            print(insert(con, events))
        finally:
            con.close()
