"""Recover absent 2024 USAU club series events from the original HTML scrape.

The mirror omitted whole tournaments, not just scores. Never overlay an event
already in the unified corpus. Re-run identity.resolve, rankings and site after
applying. The source database's identity tables are deliberately NOT imported.
"""
import argparse
from pathlib import Path
import sqlite3

from .build_db import DB_PATH


def restore(con, source, *, apply=False):
    """Return (new event id, division, name, rated-score count) for each import."""
    con.execute('ATTACH DATABASE ? AS html', (source.resolve().as_uri() + '?mode=ro',))
    added = []
    try:
        with con:
            con.execute('BEGIN IMMEDIATE')
            events = con.execute("""
                SELECT r.event_id, r.division, r.name, COUNT(*)
                FROM html.events r JOIN html.games g USING(event_id)
                WHERE r.division IN ('club-men', 'club-women', 'club-mixed')
                  AND r.season = 2024 AND r.start_date BETWEEN '2024-09-01' AND '2024-10-31'
                  AND (r.name LIKE '%Sectional Championship%'
                       OR r.name LIKE '%Regional Championship%'
                       OR r.name = '2024 USA Ultimate Club Championships')
                  AND g.status = 'Final' AND g.home_score + g.away_score >= 4
                  AND NOT EXISTS (
                      SELECT 1 FROM main.events m WHERE m.division = r.division
                        AND (m.url = r.url OR (m.start_date = r.start_date AND m.name = r.name)))
                GROUP BY r.event_id ORDER BY r.start_date, r.event_id
            """).fetchall()
            for old, division, name, count in events:
                invalid = con.execute("""
                    SELECT 1 FROM html.games g
                    LEFT JOIN html.event_teams h ON h.event_id=g.event_id AND h.event_team_id=g.home_id
                    LEFT JOIN html.event_teams a ON a.event_id=g.event_id AND a.event_team_id=g.away_id
                    WHERE g.event_id=? AND g.status='Final'
                      AND (h.event_team_id IS NULL OR a.event_team_id IS NULL
                           OR h.event_team_id=a.event_team_id) LIMIT 1
                """, (old,)).fetchone()
                if invalid:
                    raise ValueError(f'Unresolved teams in event {old}: {name}')
                # Allocate a fresh local event ID. HTML event-team IDs are
                # already event-specific; collisions must abort, not overwrite.
                cols = ('season,name,url,city,state,start_date,end_date,club_men_teams,'
                        'has_schedule,division,complete')
                new = con.execute(f'INSERT INTO main.events ({cols}) SELECT {cols} '
                                  'FROM html.events WHERE event_id=?', (old,)).lastrowid
                for table, columns in [
                    ('event_teams', 'event_team_id,display_name,full_name,city,roster_fetched'),
                    ('games', 'game_key,slot,stage,date,time,home_id,away_id,home_score,'
                              'away_score,status,bracket,bracket_place,bracket_type,bracket_round,stage_pub'),
                ]:
                    con.execute(f'INSERT INTO main.{table} (event_id,{columns}) '
                                f'SELECT ?,{columns} FROM html.{table} WHERE event_id=?', (new, old))
                con.execute("""
                    INSERT INTO main.roster_entries
                        (event_team_id,number,name,pronouns,position,height,points,assists,ds,turns)
                    SELECT r.event_team_id,r.number,r.name,r.pronouns,r.position,r.height,
                           r.points,r.assists,r.ds,r.turns
                    FROM html.roster_entries r JOIN html.event_teams t USING(event_team_id)
                    WHERE t.event_id=?
                """, (old,))
                added.append((new, division, name, count))
            if not apply:
                con.rollback()
    finally:
        con.execute('DETACH DATABASE html')
    return added


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=DB_PATH)
    parser.add_argument('--source', type=Path, default=DB_PATH.parent / 'usau_html_reference.db')
    parser.add_argument('--apply', action='store_true', help='commit changes (default: roll back)')
    args = parser.parse_args()
    con = sqlite3.connect(args.db.resolve().as_uri() + '?mode=rw', uri=True)
    try:
        rows = restore(con, args.source, apply=args.apply)
    finally:
        con.close()
    for row in rows:
        print(*row)
    print('Applied' if args.apply else 'Preview:', len(rows), 'events,',
          sum(row[3] for row in rows), 'scored games above the forfeit threshold')


if __name__ == '__main__':
    main()
