"""Build a 2005–10 Nationals recovery checklist, never a partial Elo import."""
import argparse
import csv
import json
import re
from collections import Counter, defaultdict

from scraper.champion_history import URL, read_champions
from scraper.early_club import ARCHIVE, CACHE, page, team_key

OUT = CACHE / 'upa'
DIVISIONS = {'mixed': 'mixed', 'open': 'men', 'womens': 'women'}
ALIASES = {'Slow White and the 7 Dwarfs': 'Slow White', 'The Woodchuck Society': 'Woodchuck Society',
           'BAT': 'Big Ass Truck', 'ï¿½The Salsa Police!': '¡The Salsa Police!',
           'Loose Cannon': 'Loose Canon', 'Bodhi': 'Bohdi'}


def season_rosters(year):
    sources = [('Riot', f'riot{year}', f'https://seattleriot.org/season/{year}/')]
    if year >= 2007:
        slug = '48-2' if year == 2009 else f'{year}-roster'
        sources.append(('Brute Squad', f'brute{year}',
                        f'https://brutesquadultimate.wordpress.com/roster/{slug}/'))
    for team, key, url in sources:
        soup = page(key, url)
        if str(year) not in soup.title.text:
            raise ValueError(f'Wrong season: {url}')
        rows = (soup.find('h4', string='Roster').find_next('ul').select('li')
                if team == 'Riot' else soup.select('table tr'))
        names = []
        for row in rows:
            text = row.get_text(' ', strip=True)
            if re.search(r'\bcoach\b', text, re.I):
                continue
            names.append(re.sub(r'\s*\(captain\)$', '', text, flags=re.I))
        if len(set(names)) != len(names) or not 14 <= len(names) <= 30:
            raise ValueError(f'Check roster: {url}')
        yield team, names, url


def results(soup, teams):
    """Keep reported scores only. No inferred dates, synthetic scores or game order."""
    canonical = {team_key(t): t for t in teams}
    seen = set()
    for item in soup.select('li'):
        sides = item.select('a[href^="/teams/"]')
        if not sides:
            continue
        a, b = [canonical[team_key(t if t in teams else ALIASES.get(t, t))]
                for t in (x.get_text(strip=True) for x in sides)]
        text, label, *_ = item.get_text(' ', strip=True).split(' · ')
        score = re.search(r'\((\d+)-(\d+)\)$', text)
        if not score:
            continue
        x, y = map(int, score.groups())
        seen.update([a, b])
        yield dict(stage=label, team_a=a, team_b=b, score_a=x, score_b=y)
    if seen != set(teams):
        raise ValueError('Scored field disagrees with official standings')


def collect():
    champions = defaultdict(list)
    for r in read_champions():
        champions[r['year'], r['division']].append(r)
    fields, games, players = [], [], []
    for year in range(2005, 2011):
        url = f'https://archive.usaultimate.org/archives/{year}_club.aspx'
        archive = page(f'arclub{year % 100:02}', url)
        tables = [t for t in archive.select('table') if t.get_text(strip=True).startswith('StandingTeam')]
        if len(tables) != 3:
            raise ValueError(f'Check standings: {url}')
        seasons = {team: (names, link) for team, names, link in season_rosters(year)}
        for (slug, division), table in zip(DIVISIONS.items(), tables):
            teams = {}
            for row in table.select('tr')[1:]:
                rank, team, region, *_ = [t.get_text(' ', strip=True) for t in row.select('td')]
                teams[team] = (rank, region)
            winner, runner = list(teams)[:2]
            winners = champions[year, division]
            if len(teams) != 16 or team_key(winners[0]['champion']) != team_key(winner):
                raise ValueError(f'Check division and winner: {year} {division}')
            tourney = 'upa' if year < 2010 else 'national'
            scores = f'{ARCHIVE}{tourney}-championships-club/years/{year}/divisions/club-{slug}'
            field = dict(year=year, division=division)
            matches = list(results(page(f'n{year}-{slug}', scores), teams))
            finals = [g for g in matches if g['stage'] == 'Championship Bracket'
                      and {g['team_a'], g['team_b']} == {winner, runner}]
            final, = finals
            if final['score_a'] == final['score_b'] or (final['score_a'] > final['score_b']) != (final['team_a'] == winner):
                raise ValueError(f'Check final: {scores}')
            games.extend(dict(**field, **g, final=g is final, source=scores) for g in matches)
            for team, (rank, region) in teams.items():
                entry = dict(**field, team=team)
                status = 'missing'
                if team == winner:
                    status = 'champion'
                    players.extend(dict(**entry, name=r['player_as_printed'], evidence='champion',
                                        source=URL + '#page=' + str(r['pdf_page'])) for r in winners)
                if division == 'women' and team in seasons:
                    names, link = seasons.pop(team)
                    if status == 'missing':
                        status = 'season only'
                    players.extend(dict(**entry, name=n, evidence='season', source=link) for n in names)
                fields.append(dict(**entry, rank=rank, region=region, roster=status, standings=url, scores=scores))
        if seasons:
            raise ValueError(f'Unmatched team records: {seasons.keys()}')
    return fields, games, players


def public_results(fields, games):
    """Export only standings and reported scores, never inferred appearances."""
    dates = {2005: ('10-27', '10-30'), 2006: ('10-26', '10-29'),
             2007: ('10-25', '10-28'), 2008: ('10-30', '11-02'),
             2009: ('10-29', '11-01'), 2010: ('10-28', '10-31')}
    for year, (start, end) in dates.items():
        for division in DIVISIONS.values():
            def selected(row):
                return row['year'] == year and row['division'] == division
            teams = list(filter(selected, fields))
            matches = list(filter(selected, games))
            yield dict(year=year, division=division, start=f'{year}-{start}', end=f'{year}-{end}',
                       standings=teams[0]['standings'], scores=teams[0]['scores'],
                       places=[[t['rank'], t['team']] for t in teams],
                       games=[['Final' if g['final'] else g['stage'], g['team_a'], g['team_b'],
                               g['score_a'], g['score_b']] for g in matches])


def profile_leads():
    """Directory links, NOT roster evidence: Wayback may resolve to another season."""
    for year, stamp in [(2007, '20091215041215'), (2008, '20090919075010')]:
        source = f'https://web.archive.org/web/{stamp}/http://club{year}.upa.org/team/open'
        soup = page(f'w{year % 100:02}open', source)
        anchors = soup.select('a[href*="scores.cgi"][href*="team="]')
        if len(anchors) != 16:
            raise ValueError(f'Check team directory: {source}')
        for a in anchors:
            yield dict(directory_year=year, division='men', team=a.get_text(strip=True),
                       directory=source, unverified_profile=a['href'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--site', action='store_true', help='update the reviewed results-only site input')
    parser.add_argument('--profiles', action='store_true', help='also check Wayback directories')
    args = parser.parse_args()
    fields, games, players = collect()
    if args.site:
        records = [json.dumps(r, ensure_ascii=False) for r in public_results(fields, games)]
        (CACHE.parent / 'club_nationals_archive.json').write_text(
            '[\n' + ',\n'.join(records) + '\n]\n', encoding='utf-8')
    OUT.mkdir(exist_ok=True)
    outputs = [('fields', fields), ('scores', games), ('players', players)]
    if args.profiles:
        outputs.append(('profile_leads', list(profile_leads())))
    for name, rows in outputs:
        with (OUT / f'{name}.csv').open('w', encoding='utf-8', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=rows[0], lineterminator='\n')
            writer.writeheader()
            writer.writerows(rows)
        print(name, len(rows))
    print(Counter(r['roster'] for r in fields), Counter(r['evidence'] for r in players))
