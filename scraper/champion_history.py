"""Transcribe standalone champion evidence, never synthetic Elo appearances."""
import csv
from collections import Counter
from hashlib import sha256
from pathlib import Path
import re
import subprocess

from scraper.early_club import CACHE, team_key

# Joe Seidler's 2019-10-28 edition, linked by Ultimate History:
# https://ultimatehistory.com/championship-results/championship-rosters/
URL = ('https://app.box.com/index.php?rm=box_download_shared_file&'
       'shared_name=ip287aztq02lsn3tvs0vq73fm6nozykz&file_id=f_717778273400')
DIGEST = 'f140033377d9a5da09a46046b7b0caabc53220b15f3b97d19a07f3b4980a94c5'
SECTIONS = [('men', 1979, 9, 26), ('women', 1981, 30, 43), ('mixed', 1998, 47, 54)]


def parse_pages(pages):
    for division, _, start, end in SECTIONS:
        year = team = None
        for page in range(start, end + 1):
            for line in pages[page - 1].splitlines():
                line = line.strip()
                header = re.match(r'^(\d{4}) (.+?) \(', line)
                if header:
                    year, team = int(header[1]), header[2]
                    continue
                if (not line or not year or year > 2013 or line.startswith('Page ')
                        or re.match(r'Coach(?:es)?:', line, re.I)):
                    continue
                yield dict(year=year, division=division, champion=team, player_as_printed=line,
                           pdf_page=page)


def read_champions():
    pdf = CACHE / 'champs.pdf'
    if not pdf.exists():
        CACHE.mkdir(parents=True, exist_ok=True)
        pdf.write_bytes(subprocess.check_output(['curl', '-fsSL', '--max-time', '45', URL]))
    if sha256(pdf.read_bytes()).hexdigest() != DIGEST:
        raise ValueError('The document changed; review its page layout before importing')
    text = subprocess.check_output(['pdftotext', '-layout', str(pdf), '-'], encoding='utf-8')
    rows = list(parse_pages(text.split('\f')))
    sizes = Counter((r['year'], r['division']) for r in rows)
    expected = {(y, d) for d, first, _, _ in SECTIONS for y in range(first, 2014)}
    if sizes.keys() != expected or min(sizes.values()) < 7 or max(sizes.values()) > 40:
        raise ValueError(f'Unexpected championship coverage: {expected - sizes.keys()}')
    return rows


def check_winners(rows, events):
    winners = {(r['year'], 'club-' + r['division']): r['champion'] for r in rows}
    for (year, name, _, _, _, division), games, _ in events:
        if 'National Championships' not in name:
            continue
        final, = [game for game in games if game[1] == 'Final']
        a, b, x, y = final[4:]
        if team_key(a if x > y else b) != team_key(winners[year, division]):
            raise ValueError(f'Check {year} {division} champion')


if __name__ == '__main__':
    from scraper.early_club import read_events
    rows = read_champions()
    check_winners(rows, read_events())
    path = CACHE / 'champion_rosters.csv'
    with path.open('w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=rows[0], lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)
    print(f'{len(rows)} champion roster entries; nine overlapping finals verified: {path}')
