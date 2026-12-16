"""Build the published rankings page.

Three tabs: combined USAU/EUF club and player rankings, event-grain Trends,
and a Tournaments browser showing USAU events plus selected WFDF events with
their recovered pools and bracket plus the history of the series they belong to.

The default team table is inline. Other views load classic scripts on demand
so the site also works over file://. Inputs are the published artifacts:

    data/player_elo.csv          player table (>= MIN_GAMES shown)
    data/player_metrics.csv      optional UFA-linked OVR/THR/POS/OFF/DEF scorecard
    data/player_box_scores.csv   optional USAU event-level G/A/B/T and E± proxy
    data/team_elo.csv            clubs, most recent COMPLETED event roster
    data/team_elo_best.csv       clubs, best full-strength roster of 2026
    data/coach_elo.csv           coach impact and results-only Elo
    data/usau.db                 USAU schedules for the Tournaments browser
    data/euf.db                  selected WFDF games for the same browser

Usage: python -m analysis.site   ->   docs/index.html + history.js + t/<season>.js
"""

import collections
import hashlib
from html import escape
import csv
import json
import re
import sqlite3
import os
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from analysis.backtest import DB_PATH
from analysis.box_scores import STAT_FIELDS as BOX_STAT_FIELDS
from analysis.field_strength import TIER_NAMES as FIELD_TIER_NAMES
from analysis.field_strength import classify as classify_strength
from analysis.history_split import BUCKETS as HIST_BUCKETS
from analysis.history_split import multi_division_clubs, trend_series_range
from analysis.history_split import split as split_history
from analysis.rankings import DIVCODE, PUBLISHED, TEAM_DIVISIONS
from ufa.link import resolve_links
from analysis.tournaments import build as build_tournaments

# docs/ rather than site/: GitHub Pages can serve a branch's root or its
# /docs folder and nothing else, so putting the page here makes the project
# URL itself the app. Environment overrides build a sister site without
# mutating the Elo publication.
DATA_DIR = Path(os.environ.get("RANKINGS_DATA_DIR", DB_PATH.parent))
OUT = Path(os.environ.get(
    "RANKINGS_SITE_OUT", DB_PATH.parent.parent / "docs" / "index.html"
))
RATING_NAME = os.environ.get("RATING_NAME", "Elo")

# Each view loads its own script. Large histories are further split by bucket.
HIST_OUT = OUT.parent / "history.js"
BOX_OUT = OUT.parent / "box_scores.js"
BOX_GLOBAL = "__USAU_BOX_SCORES__"

# Bucketed by SEASON, not by event. Per-event files would be 3,810 of them at
# ~170 bytes gzipped each, where request overhead costs more than the body and
# every rebuild churns the whole directory; per-season is ten files of 12-65 KB
# and a session that stays inside one year pays once.
TDET_DIR = OUT.parent / "t"
NATIONALS_ARCHIVE = Path(__file__).resolve().parents[1] / "data/club_nationals_archive.json"
TDET_GLOBAL = "__USAU_TDET__"

SIDECAR_GENERATORS = (
    Path(__file__).resolve(),
    Path(__file__).with_name("field_strength.py"),
    Path(__file__).with_name("history_split.py"),
    Path(__file__).with_name("tournaments.py"),
)

# The three history tiers. Each bucket file assigns its own key on the tier's
# global, so nothing assumes load order and two buckets in flight cannot race.
PLAY_DIR = OUT.parent / "p"
PLAY_GLOBAL = "__USAU_PLAY__"
ROST_DIR = OUT.parent / "r"
ROST_GLOBAL = "__USAU_ROST__"
GAME_DIR = OUT.parent / "g"
GAME_GLOBAL = "__USAU_GAME__"

# The player table's display floor, matching the ranking convention: below 30
# games a rating still sits inside the engine's provisional window.
MIN_GAMES = 30
ROLE_CODE = {"unknown": 0, "cutter": 1, "hybrid": 2, "handler": 3}
ROLE_SOURCE_CODE = {
    "none": 0, "position": 1, "prior-position": 2, "ufa": 3,
    "prior-ufa": 4, "usau-stats": 5, "prior-usau-stats": 6,
    "override": 7, "prior-override": 8,
}


def _played_event_ids(con):
    """Return events with real scores, not unplayed 0–0 fixtures."""
    return {eid for (eid,) in con.execute(
        """SELECT DISTINCT event_id FROM games
           WHERE home_score IS NOT NULL AND away_score IS NOT NULL
             AND home_score + away_score > 0""")}


def ufa_game_ratings(history):
    """Return each UFA team's postgame Elo at the end of each season."""
    events = history.get("events", [])
    out = {}
    for key, encoded in history.get("teams", {}).items():
        if not key.startswith("ufa:"):
            continue
        event_index = 0
        for delta, payload in zip(*encoded):
            event_index += delta
            if event_index >= len(events):
                continue
            event = events[event_index]
            if len(event) > 3 and event[3] == DIVCODE["ufa"]:
                out[(event[2], key[4:])] = payload[0]
    return out


def load_ufa_payload(con, player_rows, history, role_rows=None):
    """Return UFA seasons rated after each team's latest game."""
    try:
        links = resolve_links(con)
        teams = con.execute(
            "SELECT team_id, year, city, full_name, wins, losses "
            "FROM ufa_teams ORDER BY year DESC, full_name"
        ).fetchall()
        rosters = con.execute(
            "SELECT player_id, year, team_id, first_name, last_name "
            "FROM ufa_players ORDER BY last_name, first_name"
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    game_ratings = ufa_game_ratings(history)
    role_rows = role_rows or {}

    by_team = collections.defaultdict(list)
    for upid, year, team, first, last in rosters:
        pid = links.get(upid)
        row = player_rows.get(pid)
        name = row["player"] if row else " ".join(
            part for part in (first or "", last or "") if part
        ).strip()
        role = role_rows.get((str(pid), int(year))) if pid is not None else None
        if role is None and row:
            role = row
        by_team[(year, team)].append({
            "pid": str(pid) if pid is not None else "",
            "name": name or str(upid),
            "elo": float(row["elo"]) if row else None,
            "linked": row is not None,
            "role": (role or {}).get("role", "unknown"),
            "roleConfidence": float((role or {}).get("confidence",
                                                     (role or {}).get("role_confidence", 0))),
        })

    out = collections.defaultdict(list)
    for team, year, city, full_name, wins, losses in teams:
        roster = by_team[(year, team)]
        rated = sum(p["elo"] is not None for p in roster)
        rating = game_ratings.get((year, team))
        roster.sort(key=lambda p: (
            p["elo"] is None, -(p["elo"] or 0), p["name"].lower()))
        out[str(year)].append({
            "id": f"{year}:{team}",
            "year": year,
            "name": full_name or team,
            "city": city or "",
            "wins": wins or 0,
            "losses": losses or 0,
            "rating": round(rating, 1) if rating is not None else None,
            "rated": rated,
            "roster": roster,
        })
    for rows in out.values():
        rows.sort(key=lambda r: (
            r["rating"] is None, -(r["rating"] or 0), r["name"].lower()))
    return dict(out)
def load_csv(name):
    p = DATA_DIR / name
    with open(p, newline="") as f:
        return list(csv.DictReader(f))


def load_player_metric_payload(path):
    """Return the optional scorecard in the compact browser payload contract.

    Player arrays are [OVR, THR, POS, OFF, DEF, G, A, B, T, season,
    THR reliability, POS reliability, OFF reliability, DEF reliability,
    stats-through date, history seasons, recency-weighted prior throws].
    Missing attribute scores remain null; they are never rendered as zero.
    """
    if not path.exists():
        return {}, {}
    with path.open(newline="") as handle:
        rows = list(csv.DictReader(handle))
    if not rows:
        return {}, {}

    def integer(row, field):
        value = row.get(field)
        return int(float(value)) if value not in (None, "") else None

    def reliability(row, field):
        value = row.get(field)
        return round(100 * float(value)) if value not in (None, "") else None

    payload = {
        row["player_id"]: [
            integer(row, "ovr"), integer(row, "thr"), integer(row, "pos"),
            integer(row, "off"), integer(row, "def"), integer(row, "goals"),
            integer(row, "assists"), integer(row, "blocks"),
            integer(row, "turnovers"), integer(row, "season"),
            reliability(row, "thr_reliability"),
            reliability(row, "pos_reliability"),
            reliability(row, "off_reliability"),
            reliability(row, "def_reliability"), row.get("stats_through", ""),
            integer(row, "history_seasons"),
            integer(row, "weighted_prior_throw_attempts"),
        ]
        for row in rows if row.get("player_id")
    }
    return payload, {
        "modelVersion": rows[0].get("model_version", ""),
        "season": max(integer(row, "season") or 0 for row in rows),
        "statsThrough": max(row.get("stats_through", "") for row in rows),
    }


def load_player_box_score_payload(path):
    """Return compact complete-GABT player-season-division rows and provenance.

    Each array is [season, division code (-1 means all), G, A, B, T, +/-,
    E±, E±/team game, team games, events, stats-through date].
    """
    if not path.exists():
        return {}, {}
    with path.open(newline="") as handle:
        rows = [
            row for row in csv.DictReader(handle)
            if row.get("player_id") and row.get("coverage_flags") == "gabt-complete"
        ]
    if not rows:
        return {}, {}

    grouped = {}
    stats_through = {}
    for row in rows:
        division = DIVCODE.get(row.get("division"), 0)
        for division_code in (-1, division):
            coverage_key = f"{int(row['season'])}|{division_code}"
            stats_through[coverage_key] = max(
                stats_through.get(coverage_key, ""), row.get("event_end_date", ""),
            )
            key = (row["player_id"], int(row["season"]), division_code)
            aggregate = grouped.setdefault(key, {
                **{field: 0 for field in BOX_STAT_FIELDS},
                "plus_minus": 0, "edge_proxy": 0.0, "team_games": 0,
                "events": 0, "stats_through": "",
            })
            for field in BOX_STAT_FIELDS:
                aggregate[field] += int(float(row[field]))
            aggregate["plus_minus"] += int(float(row["plus_minus"]))
            aggregate["edge_proxy"] += float(row["edge_proxy"])
            aggregate["team_games"] += int(float(row.get("team_games") or 0))
            aggregate["events"] += 1
            aggregate["stats_through"] = max(
                aggregate["stats_through"], row.get("event_end_date", ""),
            )

    payload = collections.defaultdict(list)
    for (player_id, season, division), row in sorted(grouped.items()):
        per_game = (
            round(row["edge_proxy"] / row["team_games"], 2)
            if row["team_games"] else None
        )
        payload[player_id].append([
            season, division, row["goals"], row["assists"], row["blocks"],
            row["turnovers"], row["plus_minus"], round(row["edge_proxy"], 2),
            per_game, row["team_games"], row["events"], row["stats_through"],
        ])
    latest = max(int(row["season"]) for row in rows)
    return dict(payload), {
        "modelVersion": rows[0].get("model_version", ""),
        "latestSeason": latest,
        "statsThrough": max(row.get("event_end_date", "") for row in rows),
        "statsThroughBySeasonDivision": stats_through,
    }


def bucket_urls(directory, buckets, version):
    """Bucket key -> cache-busted URL, relative to the page."""
    return {
        str(k): f"{directory.name}/{k}.js?v={version}" for k in sorted(buckets)
    }

def content_version(paths):
    """Fingerprint every source that can change a sidecar's index contract."""
    digest = hashlib.sha256()
    for path in paths:
        if not path.exists():
            continue
        digest.update(path.name.encode())
        with path.open("rb") as source:
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
    return digest.hexdigest()[:12]


def sidecar_version(data_paths, generator_paths=SIDECAR_GENERATORS):
    """Fingerprint sidecar data and the code that determines its payload."""
    return content_version((*generator_paths, *data_paths))


def write_buckets(directory, global_name, buckets):
    """One file per bucket. Each creates the tier's global itself and writes
    only its own key, so nothing assumes load order and two buckets in flight
    cannot clobber each other. Files for keys that no longer exist are swept:
    a stale bucket the page never asks for is still a stale bucket in git."""
    directory.mkdir(parents=True, exist_ok=True)
    for key, part in sorted(buckets.items()):
        (directory / f"{key}.js").write_text(
            f"(window.{global_name}=window.{global_name}||{{}})[{key}]="
            + json.dumps(part, separators=(",", ":")) + ";\n")
    live = {str(k) for k in buckets}
    for stale in directory.glob("*.js"):
        if stale.stem not in live:
            stale.unlink()



def college_finals(tourneys):
    """Link the four latest championship scores to their full brackets."""
    labels = {DIVCODE[key]: label for key, label in (
        ("college", "Men’s"), ("college-women", "Women’s"),
        ("college-d3", "Men’s D-III"), ("college-women-d3", "Women’s D-III"),
        ("college-mixed", "Mixed"))}
    cards = []
    for ix, event in sorted(enumerate(tourneys["events"]),
                            key=lambda pair: pair[1][5] or pair[1][4], reverse=True):
        if event[3] not in labels or event[10] < 0:
            continue
        detail = tourneys["detail"][ix]
        for kind, rank, rounds in detail["b"]:
            if kind != "champ" or rank or not rounds or len(rounds[-1]) != 1:
                continue
            game = rounds[-1][0]
            if not game or None in game[2:4] or game[2] == game[3]:
                continue
            a, b, x, y, _ = game
            if x < y:
                a, b, x, y = b, a, y, x
            # Multiple flights can have finals. Match the tournament card.
            if detail["t"][a] != event[10]:
                continue
            winner, runner = (escape(tourneys["teams"][detail["t"][i]]) for i in (a, b))
            cards.append(
                f'<a href="#t/{escape(str(event[0]))}">'
                f'<small>{escape(event[1])} · {labels[event[3]]}</small>'
                f'<span><strong>{winner}</strong><b>{x}</b></span>'
                f'<span>{runner}<b>{y}</b></span></a>')
            break
        if len(cards) == 4:
            break
    if not cards:
        return ""
    return ('<div class="college-finals"><h2>Latest college finals</h2><div>'
            + "".join(cards) + "</div></div>")


def add_archived_results(tourneys, buckets):
    """Append to the browser only, after ratings, forecasts and history are frozen."""
    events, teams, series = (tourneys[k] for k in ('events', 'teams', 'series'))
    names = {name: i for i, name in enumerate(teams)}
    club_codes = {DIVCODE['club-' + d] for d in ('men', 'women', 'mixed')}
    sid = next((e[9] for e in events if e[3] in club_codes and
                e[1] == 'USA Ultimate National Championships'), len(series))
    if sid == len(series):
        series.append(['Club Nationals', []])
    series[sid][0] = 'Club Nationals'
    siblings = series[sid][1]
    existing = {(events[i][2], events[i][3]) for i in siblings}
    for record in json.loads(NATIONALS_ARCHIVE.read_text(encoding='utf-8')):
        year, division = record['year'], record['division']
        code = DIVCODE['club-' + division]
        if (year, code) in existing:
            continue  # Prefer a fully imported event if one becomes available.
        champion = record['places'][0][1]
        if champion not in names:
            names[champion] = len(teams)
            teams.append(champion)
        i = len(events)
        name = 'UPA Championships' if year < 2010 else 'USA Ultimate National Championships'
        events.append([f'nationals-{year}-{division}', name, year, code,
                       record['start'], record['end'], 'Sarasota, FL', len(record['places']),
                       4, sid, names[champion], None, '', 0, 'archive'])
        siblings.append(i)
        buckets[year][i] = {'archive': record}
    siblings.sort(key=lambda i: (events[i][2], events[i][3]))


def write_views(directory, payload, core):
    """Move optional screens off the critical path. Fingerprint each independently."""
    payload["seasons"] = sorted({e[2] for e in core["events"]}, reverse=True)
    tourneys = payload["tourneys"]
    views = {
        "players": payload.pop("players"),
        "coaches": payload.pop("coaches"),
        "ufa": payload.pop("ufa") or {},
        "tournaments": {k: tourneys.pop(k) for k in ("events", "series", "teams")},
        "records": {"clubs": core.get("gameClubs", []), "games": core.pop("headToHead")},
        "trends": {"events": core["events"], "trends": core.pop("trends")},
        "staff": {k: core.pop(k, {}) for k in ("coaches", "coachNames")},
        "history": core,
    }
    # Tournament team links only need the alias map, not club trajectories.
    views["tournaments"]["keys"] = {
        name: key for name, key in core.get("teamKey", {}).items()
        if key in core.get("teams", {})}
    # Club rosters need only link eligibility, not 70k complete player rows.
    core["rated"] = [int(r[8]) for r in views["players"]]
    payload["viewJs"] = {}
    for name, data in views.items():
        # JSON.parse avoids compiling a large JavaScript array literal.
        raw = json.dumps(data, separators=(",", ":"))
        script = (f'(window.__USAU_VIEW__=window.__USAU_VIEW__||{{}})["{name}"]='
                  f'JSON.parse({json.dumps(raw)});\n')
        filename = name + ".js"
        (directory / filename).write_text(script)
        version = hashlib.sha256(script.encode()).hexdigest()[:12]
        payload["viewJs"][name] = f"{filename}?v={version}"


def build():
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    euf_db = DB_PATH.parent / "euf.db"
    euf_con = None
    wucc_ids = []
    if euf_db.exists():
        euf_con = sqlite3.connect(f"file:{euf_db}?mode=ro", uri=True)
        wucc_ids = [row[0] for row in euf_con.execute(
            "SELECT event_id FROM events WHERE name = 'WFDF WUCC 2026'"
        )]
    # Every event's recovered shape, for the Tournaments tab. Derived here
    # rather than replayed: analysis.tournaments reads the same schedule the
    # tracker does and infers pools and brackets from the results.
    supplemental = [(euf_con, "wfdf", wucc_ids)] if euf_con else []
    tourneys = build_tournaments(con, supplemental)
    all_players = load_csv("player_elo.csv")
    total_rated = len(all_players)
    players = [r for r in all_players if int(r["games"]) >= MIN_GAMES]
    player_stats, player_stats_meta = load_player_metric_payload(
        DATA_DIR / "player_metrics.csv"
    )
    box_score_path = DATA_DIR / "player_box_scores.csv"
    player_box_scores, player_box_score_meta = load_player_box_score_payload(
        box_score_path
    )
    shown_player_ids = {row["player_id"] for row in players}
    player_box_scores = {
        player_id: rows for player_id, rows in player_box_scores.items()
        if player_id in shown_player_ids
    }
    box_score_version = sidecar_version((box_score_path,))
    ufa = None
    clubs = {
        "completed": load_csv("team_elo.csv"),
        "best": load_csv("team_elo_best.csv"),
        "upcoming": load_csv("team_elo_upcoming.csv"),
    }
    forecast_paths = [DATA_DIR / name for name in ("college_strength.csv", "team_strength.csv")
                      if RATING_NAME == "Elo" and (DATA_DIR / name).exists()]
    forecasts = [r for path in forecast_paths for r in load_csv(path.name)]
    divisions = {r["division"] for r in forecasts}
    forecast_divs = sorted(DIVCODE[d] for d in divisions)
    if forecasts:
        for basis, rows in clubs.items():
            clubs[basis] = [r for r in rows if r["division"] not in divisions]
        clubs["completed"].extend(forecasts)
    coach_path = DATA_DIR / "coach_elo.csv"
    coaches = load_csv("coach_elo.csv") if coach_path.exists() else []
    coach_metrics_path = DATA_DIR / "coach_metrics.json"
    coach_metrics = (
        json.loads(coach_metrics_path.read_text())
        if coach_metrics_path.exists() else {}
    )


    # Trajectories for the drill-down, written by analysis.rankings from the
    # same replay that produced the CSVs. Optional: if it is missing the page
    # still builds, it just has nothing to open when a name is clicked.
    hist_path = DATA_DIR / "history.json"
    history = (json.loads(hist_path.read_text()) if hist_path.exists()
               else {"events": [], "players": {}, "teams": {}})
    role_path = DATA_DIR / "player_roles.csv"
    role_rows = (
        {(r["player_id"], int(r["season"])): r
         for r in load_csv("player_roles.csv")}
        if role_path.exists() else {}
    )
    role_history = collections.defaultdict(list)
    for (pid, season), row in role_rows.items():
        role_history[pid].append([
            season,
            ROLE_CODE.get(row.get("role", "unknown"), 0),
            round(100 * float(row.get("confidence", 0))),
            ROLE_SOURCE_CODE.get(row.get("source", "none"), 0),
        ])
    for pid, rows in role_history.items():
        rows.sort(key=lambda row: row[0])
        role_history[pid] = [value for row in rows for value in row]
    ufa = load_ufa_payload(
        con, {int(r["player_id"]): r for r in all_players}, history, role_rows,
    )
    version_inputs = (DB_PATH, euf_db, hist_path, NATIONALS_ARCHIVE) + (
        (role_path,) if role_path.exists() else ()
    )
    if forecast_divs:
        version_inputs += tuple(forecast_paths)
    asset_version = sidecar_version(version_inputs)

    # Gender-matching group, decided in identity.resolve and carried on
    # player_elo.csv: 1 = male-matching, 2 = female-matching, 0 = no evidence.
    # It rides on each player row for the table, and as a pid -> code
    # map for Trends, which works off history.json's own keys. The map is
    # restricted to players the history file actually holds, since the table
    # rows already carry their own code.
    GCODE = {"m": 1, "w": 2}
    genders = {r["player_id"]: GCODE[r["gender"]]
               for r in all_players if r.get("gender") in GCODE}
    # How load-bearing each rating is, from analysis/identify.py: a true
    # leave-one-out, positive when the results are better explained WITH the
    # player's rating than without it. Optional and partial by design — one
    # replay per player, so it covers the top 1,000 rather than all 39,000 —
    # and the page shows the flag only where it was actually measured.
    loo_path = DATA_DIR / "player_loo.csv"
    loo = {}
    # A replay under an older model cannot validate the current ratings.
    if loo_path.exists() and loo_path.stat().st_mtime >= (DATA_DIR / "player_elo.csv").stat().st_mtime:
        with open(loo_path, newline="") as f:
            loo = {r["player_id"]: float(r["loo"]) for r in csv.DictReader(f)}

    # Thresholds, not the raw sign. Since roster_shrink compressed the table,
    # 541 of the measured 1,000 sit inside |loo| < 0.001 — genuinely
    # indistinguishable, and flagging on `loo <= 0` would mark 394 players on
    # the strength of noise. Only a clearly negative reading is called out.
    def loo_code(pid):
        """2 supported, 1 indistinguishable, 0 not load-bearing, -1 unmeasured."""
        v = loo.get(pid)
        if v is None:
            return -1
        return 0 if v <= -0.002 else 2 if v >= 0.003 else 1

    # Tournament detail out of the payload and into per-season files. Keys are
    # event indices into the tournament list.
    finals = college_finals(tourneys)
    tdetail = tourneys.pop("detail")
    tourney_sources = tourneys.pop("eventSources")
    tbuckets = collections.defaultdict(dict)
    for ix, det in tdetail.items():
        tbuckets[tourneys["events"][int(ix)][2]][ix] = det

    # Field strength, appended to each event row rather than built into it:
    # tournaments.py recovers an event's SHAPE from the schedule and never
    # touches ratings, and that is worth keeping true. Rows gain [11] = score
    # and [12] = tier letter, or nothing at all where there is no answer.
    verdicts, strength_cuts = classify_strength(history, tourneys["events"])
    for row, verdict in zip(tourneys["events"], verdicts):
        row.extend(verdict if verdict else [None, ""])
    # [13] = 1 where the event has no PLAYED game yet, which is what the
    # Tournaments filter means by "upcoming". Keyed on results rather than on
    # the calendar deliberately: the mirror publishes scores for events dated
    # ahead of today (Vacationland 2026 carries 40 of them three days out), so
    # a date test would file a tournament you can already read results for
    # under "nothing has happened yet". Results are also what the page can
    # actually show, which is the question a reader is really asking.
    played = _played_event_ids(con)
    if euf_con:
        played.update(f"wfdf:{eid}" for eid in _played_event_ids(euf_con))
    for row, source in zip(tourneys["events"], tourney_sources):
        row.append(0 if row[0] in played else 1)
        row.append(source)
    tourneys["strengthNotes"] = FIELD_TIER_NAMES
    # Forecast divisions have only current strengths. Keep the legacy
    # roster preference for builds without the predictive model.
    rating_by_div = {}
    rating_by_name = collections.defaultdict(list)
    for row in clubs["best"] + clubs["completed"]:
        try:
            rating = float(row["elo"])
            div = DIVCODE.get(row["division"])
        except (KeyError, TypeError, ValueError):
            continue
        if div is None:
            continue
        key = (row["club"].strip().lower(), div)
        if key not in rating_by_div:
            rating_by_div[key] = rating
        rating_by_name[row["club"].strip().lower()].append((div, rating))
    scale_by_div = {
        DIVCODE[division]: scale
        for division, scale in PUBLISHED["division_scale"].items()
        if division in DIVCODE
    }
    for ix, det in tdetail.items():
        event = tourneys["events"][int(ix)]
        div = event[3]
        values = []
        for global_team in det["t"]:
            name = tourneys["teams"][global_team]
            value = rating_by_div.get((name.strip().lower(), div))
            if value is None and div not in forecast_divs:
                candidates = rating_by_name.get(name.strip().lower(), [])
                if len({candidate_div for candidate_div, _ in candidates}) == 1:
                    value = candidates[0][1]
            values.append(value)
        det["r"] = values
        det["s"] = scale_by_div.get(div, PUBLISHED["division_scale"].get(
            "club-men", 260.0))
        det["q"] = tourneys["rounds"]
    # division -> [[score, letter], ...]. Published because the bar is not the
    # same in every division and a letter with a hidden threshold is a riddle.
    tourneys["strengthCuts"] = strength_cuts

    # The same two facts, re-keyed by HISTORY event index so the drill-down can
    # print them per row without touching the tournaments payload. The champion
    # arrives as a display name and is stored as the model key the panel links
    # on, since three divisions share printed names.
    hev_by_key = {(e[0], e[1], e[2], e[3]): i
                  for i, e in enumerate(history.get("events", []))}
    alias = history.get("teamKey", {})
    event_meta = {}
    for row, verdict in zip(tourneys["events"], verdicts):
        i = hev_by_key.get((row[4][:10], row[1][:46], row[2], row[3]))
        if i is None:
            continue
        name = tourneys["teams"][row[10]] if row[10] >= 0 else None
        event_meta[i] = [(verdict or [None, ""])[0], (verdict or [None, ""])[1],
                         alias.get(name, name)]

    add_archived_results(tourneys, tbuckets)

    # The trajectory corpus, sliced into a resident core and three lazy tiers.
    # Player names come from the ranked table rather than history.json's own
    # name pool: the two key sets are identical (every rated trajectory is a
    # >= MIN_GAMES player), so the pool is only ever needed alongside a roster.
    hcore, hplay, hrost, hgame = split_history(
        history, {r["player_id"]: r["player"] for r in players}, genders,
        event_meta, role_history)
    metrics_path = DATA_DIR / "metrics.json"
    model_metrics = json.loads(metrics_path.read_text()) if metrics_path.exists() else {}

    payload = {
        "generated": date.today().isoformat(),
        "model": RATING_NAME,
        "metrics": model_metrics,
        "ratingPeriod": model_metrics.get("period"),
        "minGames": MIN_GAMES,
        "totalRated": total_rated,
        "scale": PUBLISHED["division_scale"]["club-men"],
        # The player tier keys on `pid % buckets`, which the page reproduces
        # directly. Clubs cannot — their bucket rides on rostByClub instead.
        "buckets": HIST_BUCKETS,
        # Which divisions the Rankings and Trends pickers may offer. Team
        # tables include the European divisions; the USAU tournament browser
        # has its own narrower eventDivs list.
        "divs": sorted(
            {ev[3] for ev in tourneys["events"]}
            | {DIVCODE.get(r["division"], 0)
               for rows in clubs.values() for r in rows}
            | {DIVCODE["pul"], DIVCODE["wul"]}
            | ({DIVCODE["ufa"]} if ufa else set())
        ),
        "eventDivs": sorted({ev[3] for ev in tourneys["events"]}),
        # Append compact role fields; indices 0-12 are a public payload
        # contract used throughout the page and must never be reordered.
        "players": [[r["player"], float(r["elo"]), float(r["lo90"]), float(r["hi90"]),
                     int(r["games"]), r["last_club"], int(r["last_season"]),
                     int(r["rank"]), r["player_id"], genders.get(r["player_id"], 0),
                     str(int(r["divisions"])), str(int(r["divisions_now"])),
                     loo_code(r["player_id"]),
                     ROLE_CODE.get(r.get("role", "unknown"), 0),
                     round(100 * float(r.get("role_confidence", 0)))]
                    for r in players],
        "playerStats": player_stats,
        "playerStatsMeta": player_stats_meta,
        "playerBoxScoreMeta": player_box_score_meta,
        "boxScoreJs": (
            f"{BOX_OUT.name}?v={box_score_version}" if player_box_scores else None
        ),
        # `genders` used to ride here for Trends, which walked every
        # trajectory to find its own top 25. Trends is precomputed now, and
        # the table's own filter reads the code off each player row, so the
        # 356 KB map has no reader left.
        # Club rows carry both names: `club` as USAU prints it and `club_key`,
        # the model identity the drill-down opens on. Ranks are per division,
        # so the table shows one division at a time.
        "forecastDivs": forecast_divs,
        "forecastScales": {d: scale_by_div[d] for d in forecast_divs},
        "clubs": {k: [[int(r["rank"]), r["club"], float(r["elo"]),
                       int(r["roster_size"]), r["roster_event"],
                       DIVCODE.get(r["division"], 0), r["club_key"]]
                      + ([r["last_played"], r["record"], r["evidence"]]
                         if "last_played" in r else [])
                      for r in v] for k, v in clubs.items()},
        "coaches": [[r["coach"], r["coach_key"], float(r["impact_elo"]),
                     float(r["results_elo"]), int(r["games"]), int(r["teams"]),
                     r["last_team"], r["last_team_key"], int(r["last_season"]),
                     str(int(r["divisions"])), int(r["impact_rank"]),
                     int(r["results_rank"])]
                    for r in coaches],
        "coachMetrics": coach_metrics,
        "tourneys": tourneys,
        # Every sidecar URL carries one build fingerprint. Their payloads share
        # integer indices, so mixing a cached old core with new player buckets
        # produces plausible-looking but false events and branching curves.
        "tourneyJs": bucket_urls(TDET_DIR, tbuckets, asset_version),
        "playJs": bucket_urls(PLAY_DIR, hplay, asset_version),
        "rostJs": bucket_urls(ROST_DIR, hrost, asset_version),
        "gameJs": bucket_urls(GAME_DIR, hgame, asset_version),
        "ufa": ufa,
    }

    OUT.parent.mkdir(parents=True, exist_ok=True)
    lo, hi = trend_series_range(hcore)
    n_events, n_series = len(tourneys["events"]), len(tourneys["series"])
    write_views(OUT.parent, payload, hcore)
    if player_box_scores:
        BOX_OUT.write_text(
            f"window.{BOX_GLOBAL}="
            + json.dumps(player_box_scores, separators=(",", ":")) + ";\n"
        )
    elif BOX_OUT.exists():
        BOX_OUT.unlink()
    write_buckets(TDET_DIR, TDET_GLOBAL, tbuckets)
    write_buckets(PLAY_DIR, PLAY_GLOBAL, hplay)
    write_buckets(ROST_DIR, ROST_GLOBAL, hrost)
    write_buckets(GAME_DIR, GAME_GLOBAL, hgame)
    # Two figures in the Trends note describe the payload, so they are measured
    # off it rather than typed into the prose. Both had gone stale by the time
    # college women's arrived — the drawn-line range read "67 to 164" while a
    # view now reaches 192, and the multi-division club count said 301 against
    # an actual 461. history_split owns the encoding, so it does the counting.
    OUT.write_text(TEMPLATE
                   .replace("__COLLEGE_FINALS__", finals)
                   .replace("__DATA__", json.dumps(payload, separators=(",", ":")))
                   .replace("__SIMULATOR__", (Path(__file__).with_name(
                       "tournament_sim.js")).read_text())
                   .replace("__TRENDN__", f"{lo} to {hi}")
                   .replace("__MULTIDIV__", f"{multi_division_clubs(hcore):,}")
                   .replace("Elo", RATING_NAME))
    (OUT.parent / ".nojekyll").write_text("")
    kb, hkb = OUT.stat().st_size / 1024, HIST_OUT.stat().st_size / 1024
    bkb = BOX_OUT.stat().st_size / 1024 if BOX_OUT.exists() else 0
    print(f"wrote {OUT} ({kb:,.0f} KB) + {HIST_OUT.name} ({hkb:,.0f} KB) + .nojekyll")
    print(f"  first paint needs {kb:,.0f} KB, {hkb:,.0f} KB of history on demand; "
          f"{BOX_OUT.name} ({bkb:,.0f} KB) loads only when box scores open; "
          f"the rest is faulted in per panel:")
    for d in (TDET_DIR, PLAY_DIR, ROST_DIR, GAME_DIR):
        files = sorted(d.glob("*.js"))
        sizes = [p.stat().st_size / 1024 for p in files]
        print(f"    {d.name}/  {len(files):>3} buckets, "
              f"{sum(sizes):>6,.0f} KB total, {max(sizes):>4,.0f} KB worst fault")
    print(f"  {len(players):,} players (>={MIN_GAMES} games), "
          f"{len(clubs['completed'])} clubs")
    print(f"  {n_events:,} tournaments in "
          f"{n_series:,} series")
    if euf_con:
        euf_con.close()
    con.close()


TEMPLATE = r"""<!doctype html>
<html lang="en" class="booting">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>USAU + International Player-Elo Rankings</title>
<style>
:root {
  --bg:#f4f5f4; --surface:#fcfcfb; --ink:#12140f; --ink-2:#52544c; --ink-3:#86887e;
  --line:#e2e3dd; --line-strong:#c9cbc2; --accent:#1baf7a; --warn:#eb6834;
  --win:#1baf7a; --lose:#e34948; --chip:#ececE6;
  --font:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
  --mono:ui-monospace,"SF Mono","Cascadia Code",Menlo,Consolas,monospace;
  /* Series palette for the multi-series trend chart. Eight hues x four dash
     patterns distinguishes 32 lines; the chart draws 25. */
  --s1:#2a78d6; --s2:#008300; --s3:#e87ba4; --s4:#eda100;
  --s5:#1baf7a; --s6:#eb6834; --s7:#4a3aa7; --s8:#e34948;
}
@media (prefers-color-scheme:dark){:root{
  --bg:#14150f; --surface:#1c1d16; --ink:#f4f4ee; --ink-2:#c3c3b8; --ink-3:#8b8c80;
  --line:#34352c; --line-strong:#45463b; --accent:#199e70; --warn:#d95926;
  --win:#199e70; --lose:#e66767; --chip:#2a2b22;
  --s1:#3987e5; --s2:#3aa53a; --s3:#d55181; --s4:#d89a1e;
  --s5:#199e70; --s6:#d95926; --s7:#9085e9; --s8:#e66767;
}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 var(--font);
     -webkit-font-smoothing:antialiased}
header{padding:22px 20px 0;max-width:1180px;margin:0 auto}
h1{font-size:19px;margin:0 0 2px;letter-spacing:-.01em}
.sub{color:var(--ink-3);font-size:13px;margin-bottom:16px}
.headrow{display:flex;align-items:center;justify-content:space-between;gap:10px;
  flex-wrap:wrap}
.headrow h1{flex:1;min-width:220px}
.refresh-link{flex:none;font-size:13px;line-height:1;text-decoration:none;
  padding:7px 11px;border:1px solid var(--line-strong);border-radius:7px;
  background:var(--surface);color:var(--ink-2)}
.refresh-link:hover,.refresh-link:focus-visible{border-color:var(--accent);
  color:var(--ink);outline:none}
nav{display:flex;gap:4px;border-bottom:1px solid var(--line);max-width:1180px;margin:0 auto;
    padding:0 20px}
nav button{background:none;border:0;padding:9px 15px;font:inherit;font-size:14px;
  color:var(--ink-3);cursor:pointer;border-bottom:2px solid transparent;margin-bottom:-1px}
nav button:hover{color:var(--ink)}
nav button.on{color:var(--ink);border-bottom-color:var(--accent);font-weight:550}
main{max-width:1180px;margin:0 auto;padding:20px}
section{display:none} section.on{display:block}
.college-finals{margin-bottom:18px}
.college-finals h2{font-size:15px;margin:0 0 8px}
.college-finals>div{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,240px),1fr));gap:8px}
.college-finals a{border:1px solid var(--line);border-radius:8px;padding:10px 12px;
  color:var(--ink);text-decoration:none;font-size:13px;overflow-wrap:anywhere}
.college-finals a:hover,.college-finals a:focus-visible{border-color:var(--accent)}
.college-finals small{display:block;color:var(--ink-2);font-size:12px;margin-bottom:6px}
.college-finals span{display:flex;justify-content:space-between;gap:8px;line-height:1.6}
.college-finals b{font-variant-numeric:tabular-nums}
/* Keep empty tables hidden until the team data has been parsed. */
#boot{display:none;padding:40px 0 60px;max-width:560px}
html.booting #boot{display:block}
html.booting main > section{display:none !important}
html.booting nav button{pointer-events:none;opacity:.45}
#boot h2{font-size:15px;margin:0 0 6px;font-weight:600}
#boot p{margin:0;font-size:13px;color:var(--ink-3);line-height:1.6}
#boot .track{height:3px;border-radius:2px;background:var(--line);
  overflow:hidden;margin:16px 0 12px}
#boot .track i{display:block;height:100%;width:38%;border-radius:2px;
  background:var(--accent);animation:boot 1.15s ease-in-out infinite}
@keyframes boot{0%{transform:translateX(-105%)}100%{transform:translateX(305%)}}
@media (prefers-reduced-motion:reduce){#boot .track i{animation:none;width:100%}}
.bar{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:14px}
input[type=search],select{font:inherit;font-size:14px;padding:6px 10px;border-radius:7px;
  border:1px solid var(--line-strong);background:var(--surface);color:var(--ink)}
input[type=search]{min-width:210px}
label.chk{display:inline-flex;align-items:center;gap:6px;font-size:14px;color:var(--ink-2);
  cursor:pointer;user-select:none}
button.act{font:inherit;font-size:13px;padding:6px 12px;border-radius:7px;cursor:pointer;
  border:1px solid var(--line-strong);background:var(--surface);color:var(--ink-2)}
button.act:hover{border-color:var(--accent);color:var(--ink)}
table{width:100%;border-collapse:collapse;background:var(--surface);
  border:1px solid var(--line);border-radius:10px;overflow:hidden}
th,td{text-align:left;padding:7px 11px;border-bottom:1px solid var(--line);font-size:14px}
th{font-size:11.5px;text-transform:uppercase;letter-spacing:.05em;color:var(--ink-3);
   font-weight:600;background:var(--chip)}
tr:last-child td{border-bottom:0}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums;font-family:var(--mono);
  font-size:13px}
td.rk{color:var(--ink-3);font-family:var(--mono);font-size:12.5px;width:44px}
/* Head-to-head results use a diverging scale: the hue gives the direction of
   the record and the fill grows with |wins - losses| / games. The printed
   W-L remains the source of truth for readers who cannot distinguish color. */
.result{font-weight:650}
.result.pos{--result-color:var(--win)}
.result.neg{--result-color:var(--lose)}
.result.even{background:var(--chip);color:var(--ink-2)}
.result.pos.tone1,.result.neg.tone1{
  background:color-mix(in srgb,var(--result-color) 12%,transparent)}
.result.pos.tone2,.result.neg.tone2{
  background:color-mix(in srgb,var(--result-color) 21%,transparent)}
.result.pos.tone3,.result.neg.tone3{
  background:color-mix(in srgb,var(--result-color) 30%,transparent)}
.result.pos.tone4,.result.neg.tone4{
  background:color-mix(in srgb,var(--result-color) 39%,transparent)}
.result.pos.tone5,.result.neg.tone5{
  background:color-mix(in srgb,var(--result-color) 48%,transparent)}
.matrixwrap{overflow:auto;border:1px solid var(--line);border-radius:10px;
  background:var(--surface);max-height:72vh}
.matrixwrap table{border:0;border-radius:0;min-width:max-content}
.matrixwrap th,.matrixwrap td{white-space:nowrap}
.matrixwrap th.mxclub,.matrixwrap td.mxclub{position:sticky;left:0;z-index:2;
  min-width:210px;max-width:280px;overflow:hidden;text-overflow:ellipsis;
  background:var(--surface)}
.matrixwrap th.mxclub{z-index:4;background:var(--chip)}
.matrixwrap th.mxopp,.matrixwrap td.mxresult{width:52px;min-width:52px;
  text-align:center;padding-left:5px;padding-right:5px}
.matrixwrap th.mxopp{position:sticky;top:0;z-index:3}
.matrixwrap th.mxclub{top:0}
.matrixwrap td.mxself{color:var(--ink-3);background:var(--chip)}
.recordkey{display:inline-flex;align-items:center;gap:5px;margin-left:5px}
.recordkey i{display:inline-block;width:13px;height:13px;border-radius:3px}
.recordkey .good{background:color-mix(in srgb,var(--win) 42%,transparent)}
.recordkey .bad{background:color-mix(in srgb,var(--lose) 42%,transparent)}
/* An unpinned rating is marked, not silently printed as if it were measured.
   Muted rather than alarming: it says "we cannot see this", not "this is wrong". */
td.band.unsupported{color:var(--ink-3)}
td.band.weaksup{color:var(--ink-2)}
.unsup{color:var(--warn);font-weight:600;cursor:help}
.muted{color:var(--ink-3)} .note{font-size:12.5px;color:var(--ink-3);margin-top:10px;
  line-height:1.6;max-width:820px}
.role{display:inline-block;border:1px solid var(--line);border-radius:999px;
  padding:1px 7px;font-size:11px;white-space:nowrap;background:var(--chip)}
.role.r3{border-color:color-mix(in srgb,var(--accent) 55%,var(--line))}
.role.r1{border-color:color-mix(in srgb,var(--warn) 55%,var(--line))}
.role.r0{color:var(--ink-3);border-style:dashed}
button.act.prim{border-color:var(--accent);color:var(--ink)}
button.act:disabled{opacity:.42;cursor:default;border-color:var(--line)}
button.act:disabled:hover{border-color:var(--line);color:var(--ink-2)}
/* Pinned players: a shortlist built from the players table, shown as a
   sticky sidebar and carried in the URL so the exact list can be shared. */
.pwrap{display:flex;gap:16px;align-items:flex-start}
.ptblwrap{flex:1;min-width:0;overflow-x:auto}
th.pin,td.pin{width:24px;padding:7px 2px;text-align:center}
#playerTable.stats{min-width:880px}
.ovr-pill{display:inline-block;min-width:27px;padding:2px 6px;text-align:center;
  border-radius:6px;background:color-mix(in srgb,var(--accent) 18%,var(--chip));
  color:var(--accent);font-weight:700}
td.stat-missing{color:var(--ink-3)}
button.pinbtn{background:none;border:0;cursor:pointer;font-size:14px;opacity:.32;
  padding:0;line-height:1}
button.pinbtn:hover{opacity:.75}
button.pinbtn.on{opacity:1}
#pinSidebar{width:270px;flex:none;background:var(--surface);border:1px solid var(--line);
  border-radius:10px;padding:12px 13px;position:sticky;top:14px}
#pinSidebar.collapsed{display:none}
.pinhead{display:flex;align-items:center;justify-content:space-between;gap:8px;
  margin-bottom:8px}
.pinhead h3{margin:0;font-size:12px;text-transform:uppercase;letter-spacing:.05em;
  color:var(--ink-3);font-weight:600}
.pinactions{display:flex;gap:6px}
.pinactions button.act{font-size:11.5px;padding:3px 8px}
.pinrow{display:flex;align-items:center;gap:8px;padding:5px 0;
  border-bottom:1px solid var(--line);font-size:13.5px}
.pinrow:last-child{border-bottom:0}
.pinrow .nmlink{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pinrow .n{font-family:var(--mono);font-size:12px;color:var(--ink-2)}
button.unpin{background:none;border:0;color:var(--ink-3);cursor:pointer;font-size:15px;
  line-height:1;padding:0 2px;flex:none}
button.unpin:hover{color:var(--lose)}
.pinaddwrap{position:relative;margin-top:10px}
#pinadd{width:100%;box-sizing:border-box;font-size:13px;padding:5px 8px}
#pinaddResults{display:none;position:absolute;left:0;right:0;top:100%;margin-top:2px;
  background:var(--surface);border:1px solid var(--line-strong);border-radius:7px;
  max-height:220px;overflow-y:auto;z-index:5;box-shadow:0 6px 18px rgba(0,0,0,.16)}
#pinaddResults.on{display:block}
.pinhit{padding:6px 9px;cursor:pointer;font-size:13px}
.pinhit:hover{background:var(--chip)}
.pinhit .muted{font-size:11.5px}
@media (max-width:860px){
  .pwrap{flex-direction:column}
  #pinSidebar{width:100%;position:static}
}
/* A simulated result is a coin flip, not a played game. Dashed and desaturated
   so it can never be mistaken for a real one you typed in. */
.t.w.simd{background:color-mix(in srgb,var(--ink-3) 13%,transparent) !important;
  border-style:dashed !important;border-color:var(--ink-3) !important}
.t.w.simd .nm::after,.g .t.w.simd > span:first-child::after{content:' ~';color:var(--ink-3)}
.count{font-size:12.5px;color:var(--ink-3)}
/* Pool cards and bracket lines, shared by every recovered tournament shape */
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(258px,1fr));gap:12px}
.card{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:12px 13px}
.card h3{margin:0 0 9px;font-size:12px;text-transform:uppercase;letter-spacing:.05em;
  color:var(--ink-3);font-weight:600}
.g{display:flex;align-items:center;gap:6px;padding:4px 0;font-size:13.5px}
.g .t{flex:1;padding:3px 7px;border-radius:6px;cursor:pointer;border:1px solid transparent;
  display:flex;justify-content:space-between;gap:8px;align-items:baseline}
.g .t:hover{border-color:var(--line-strong)}
.g .t.w{background:color-mix(in srgb,var(--win) 15%,transparent);border-color:var(--win);
  font-weight:600}
.g .t.l{opacity:.44}
/* A played game is not a control: the result came from USAU's schedule, not
   from a click, so the line drops its affordances and keeps its highlight. */
.g .t.fact,.m .t.fact{cursor:default}
.g .t.fact:hover{border-color:transparent}
.m .t.fact:hover{background:none}
.g .p{font-family:var(--mono);font-size:11.5px;color:var(--ink-3)}
.g .vs{color:var(--ink-3);font-size:11px}
.stand{width:100%;font-size:13px;margin-top:8px}
.stand td{padding:2.5px 0;border:0;font-size:13px}
.stand td.w{text-align:right;font-family:var(--mono);color:var(--ink-3);font-size:12px}
.seed{display:inline-block;width:17px;color:var(--ink-3);font-family:var(--mono);font-size:11px}
/* Bracket geometry. A CSS grid with explicit row spans does the alignment for
   free: a semi spans the two rows its quarters occupy, so align-items:center
   drops it exactly level with the midpoint between them. Connector geometry
   then follows from the row pitch (--mh + --rg) rather than magic numbers. */
.bracket{--mh:66px; --rg:10px; --cg:30px;
  display:grid; grid-template-columns:repeat(4,minmax(148px,1fr));
  grid-template-rows:auto repeat(4,var(--mh));
  column-gap:var(--cg); row-gap:var(--rg); align-items:center; margin-top:4px}
.round h4{margin:0 0 2px;font-size:11px;text-transform:uppercase;letter-spacing:.05em;
  color:var(--ink-3);font-weight:600}
.m{background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:4px;
   position:relative;display:flex;flex-direction:column;justify-content:center;gap:1px}
.m .t{display:flex;gap:6px;padding:3px 6px;border-radius:5px;
  cursor:pointer;font-size:13px;align-items:baseline}
.m .t:hover{background:var(--chip)}
.m .t.w{background:color-mix(in srgb,var(--win) 15%,transparent);font-weight:600}
.m .t.l{opacity:.42}
.m .t.tbd{color:var(--ink-3);cursor:default}
.m .t.tbd:hover{background:none}
.m .nm{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.m .p{font-family:var(--mono);font-size:11px;color:var(--ink-3)}
/* seed chip: which pool slot, or which earlier match, feeds this line */
.m .sd{font-family:var(--mono);font-size:9.5px;color:var(--ink-3);background:var(--chip);
  border-radius:3px;padding:1px 3px;min-width:26px;text-align:center;flex:none}
/* outgoing stub, and incoming stub + vertical join drawn by the <i> */
.m.out::after{content:'';position:absolute;left:100%;top:50%;
  width:calc(var(--cg)/2);border-top:1px solid var(--line-strong)}
.m > i.cin{position:absolute;right:100%;top:50%;transform:translateY(-50%);
  width:calc(var(--cg)/2);height:var(--span,0px);
  border-left:1px solid var(--line-strong)}
.m > i.cin::after{content:'';position:absolute;left:0;top:50%;
  width:calc(var(--cg)/2);border-top:1px solid var(--line-strong)}
.champline{margin-top:14px;font-size:13px;color:var(--ink-2)}
.champline b{background:color-mix(in srgb,var(--accent) 18%,transparent);
  border:1px solid var(--accent);border-radius:6px;padding:3px 9px}
.odds td.bar-c{width:38%;padding-right:12px}
.oddsbar{height:7px;border-radius:4px;background:var(--accent);min-width:1px}
.champ{background:color-mix(in srgb,var(--accent) 13%,transparent);border-color:var(--accent)}
@media (max-width:860px){
  .bracket{grid-template-columns:1fr;grid-template-rows:none;row-gap:6px}
  .bracket > *{grid-column:1 !important;grid-row:auto !important}
  .m.out::after,.m > i.cin{display:none}
}
/* drill-down overlay */
.nmlink{cursor:pointer;border-bottom:1px dotted var(--line-strong)}
.nmlink:hover{color:var(--accent);border-bottom-color:var(--accent)}
#scrim{position:fixed;inset:0;background:rgba(0,0,0,.42);display:none;z-index:40}
#scrim.on{display:block}
#detail{position:fixed;top:0;right:0;bottom:0;width:min(760px,100vw);z-index:41;
  background:var(--surface);border-left:1px solid var(--line-strong);
  overflow-y:auto;padding:18px 22px 40px;display:none;
  box-shadow:-10px 0 40px rgba(0,0,0,.18)}
#detail.on{display:block}
#detail h2{font-size:18px;margin:0 0 2px;letter-spacing:-.01em}
.dhead{display:flex;align-items:baseline;justify-content:space-between;gap:12px}
.dhead h2{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
button.dpin{flex:none}
button.dpin.on{border-color:var(--accent);color:var(--ink)}
#detail .meta{color:var(--ink-3);font-size:13px;margin-bottom:14px}
#detail .close{position:absolute;top:14px;right:18px;font-size:20px;line-height:1;
  background:none;border:0;color:var(--ink-3);cursor:pointer;padding:4px 8px}
#detail .close:hover{color:var(--ink)}
.chart{width:100%;height:190px;display:block;margin:2px 0 6px}
.chart .ln{fill:none;stroke:var(--accent);stroke-width:2}
.chart .dot{fill:var(--accent)}
.chart .ax{stroke:var(--line);stroke-width:1}
.chart .gl{stroke:var(--line);stroke-width:1;stroke-dasharray:2 3}
.chart text{fill:var(--ink-3);font-size:10px;font-family:var(--mono)}
.chart .hit{fill:transparent;cursor:crosshair}
#tip{position:fixed;pointer-events:none;background:var(--ink);color:var(--bg);
  font-size:11.5px;padding:4px 7px;border-radius:5px;display:none;z-index:50;
  font-family:var(--mono);white-space:nowrap}
#tip.on{display:block}
.hist td.d{font-family:var(--mono);font-size:12px;color:var(--ink-3);white-space:nowrap}
.hist td.r{text-align:right;font-family:var(--mono);font-size:13px}
.hist td.dl{text-align:right;font-family:var(--mono);font-size:11.5px}
.up{color:var(--win)} .dn{color:var(--lose)}

/* multi-series trend chart */
.tgrid{display:grid;grid-template-columns:1fr 210px;gap:16px;align-items:start}
@media (max-width:860px){.tgrid{grid-template-columns:1fr}}
.tchart{width:100%;height:auto;display:block}
.tchart .gl{stroke:var(--line);stroke-width:1;stroke-dasharray:2 3}
.tchart .ax{stroke:var(--line);stroke-width:1}
.tchart text{fill:var(--ink-3);font-size:10px;font-family:var(--mono)}
.tchart text.sx{text-anchor:middle}
/* Dimming is two class writes plus one root class: the root carries .dim,
   only the hovered group and its legend row carry .hot. */
.tchart .sg{fill:none;stroke:currentColor;stroke-width:1.5;opacity:.85}
.tchart .sg circle{fill:currentColor;stroke:var(--surface);stroke-width:.6;
  cursor:ew-resize}
.tchart .sg .hit{stroke-width:10;stroke-opacity:0}
.tchart.dim .sg{opacity:.15}
.tchart.dim .sg.hot{opacity:1;stroke-width:2.5}
/* Capped so a 164-series legend does not stretch the page metres deep. */
.legend{display:flex;flex-direction:column;gap:1px;max-height:432px;overflow-y:auto}
.lhead{font-size:11.5px;color:var(--ink-3);font-family:var(--mono);
  padding:0 4px 6px;border-bottom:1px solid var(--line);margin-bottom:5px}
.lrow{display:grid;grid-template-columns:16px 1fr auto;gap:8px;align-items:center;
  padding:2px 4px;border-radius:5px;cursor:pointer;font-size:13px;opacity:.92}
.lrow:hover{background:var(--chip)}
.legend.dim .lrow{opacity:.4}
.legend.dim .lrow.hot{opacity:1;background:var(--chip);font-weight:550}
.lrow .sw{width:14px;height:3px;overflow:visible}
.lrow .lbl{color:var(--ink);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.lrow .pk{font-family:var(--mono);font-size:11.5px;color:var(--ink-3);text-align:right}
.trankhead{display:flex;align-items:flex-start;justify-content:space-between;gap:8px}
.trankhead #tlhead{min-width:0}
.trankhead button{border:0;background:none;color:var(--accent);font:inherit;
  padding:0;cursor:pointer;white-space:nowrap}
.trankhead button:hover{text-decoration:underline}
.tchart .scrubzone{fill:transparent;cursor:ew-resize}
.tchart .scrubline{display:none;stroke:var(--accent);stroke-width:1;
  pointer-events:none;vector-effect:non-scaling-stroke}
.tchart.scrubbing .scrubline{display:block}
.tchart.locked .scrubline{stroke-width:2}
/* drill-down: back button + inline roster row */
#detail .back{position:absolute;top:17px;right:52px;font-size:13px;line-height:1;
  background:none;border:0;color:var(--ink-3);cursor:pointer;padding:4px 6px;display:none}
#detail .back.on{display:block}
#detail .back:hover{color:var(--ink)}
.hist td.tm{font-size:13px}
.hist tr.rost td{background:var(--chip);font-size:12.5px;line-height:1.85;
  color:var(--ink-2)}
.hist tr.rost .nmlink{color:var(--ink)}
/* An event row opens onto the games behind it. Same caret as the roster
   disclosure above, so the two read as the same gesture. */
.hist .disc{cursor:pointer;user-select:none}
.hist .disc::before{content:'\25b8';display:inline-block;width:12px;font-size:10px;
  color:var(--ink-3);transition:transform .12s ease}
.hist tr.open .disc::before{transform:rotate(90deg)}
.hist .disc:hover{color:var(--accent)}
.hist tr.gms > td{background:var(--chip);padding:7px 12px 9px 26px}
.gsum{font-size:11.5px;color:var(--ink-3);margin:0 0 5px;
  text-transform:uppercase;letter-spacing:.04em}
.gtbl{width:100%;border-collapse:collapse}
.gtbl td{border:0;padding:2px 10px 2px 0;font-size:13px}
.gtbl td.st{font-size:11.5px;color:var(--ink-3);white-space:nowrap;width:34%}
.gtbl td.wl{font-family:var(--mono);font-size:12px;width:22px;text-align:center}
.gtbl td.sc{font-family:var(--mono);font-size:12.5px;text-align:right;width:62px}
/* Every circle is an actual tournament/rating-event update. The connecting
   path runs directly between consecutive event ratings. */
/* Past ~40 series the field has to thin out or it reads as a single smear;
   isolation on hover is what makes an individual line legible. */
.tchart[data-dense] .sg{opacity:.5;stroke-width:1.1}
.tchart[data-dense].dim .sg{opacity:.08}
.tchart[data-dense].dim .sg.hot{opacity:1;stroke-width:2.5}
.lrow .pk.na{opacity:.42}
/* roster-by-season browser in a club panel, collapsed by default */
.rsec{margin:2px 0 18px;border:1px solid var(--line);border-radius:10px;
  background:var(--surface)}
.rsec > summary{cursor:pointer;list-style:none;padding:9px 13px;font-size:11.5px;
  text-transform:uppercase;letter-spacing:.05em;color:var(--ink-3);font-weight:600;
  display:flex;align-items:center;gap:7px;user-select:none}
.rsec > summary::-webkit-details-marker{display:none}
.rsec > summary::before{content:'\25b8';font-size:10px}
.rsec[open] > summary::before{content:'\25be'}
.rsec > summary:hover{color:var(--ink)}
.rtabs{display:flex;flex-wrap:wrap;gap:4px;padding:0 13px 10px}
.rtab{font:inherit;font-size:12.5px;font-family:var(--mono);padding:3px 9px;
  border-radius:6px;cursor:pointer;border:1px solid var(--line-strong);
  background:var(--surface);color:var(--ink-2)}
.rtab:hover{border-color:var(--accent);color:var(--ink)}
.rtab.on{background:var(--chip);border-color:var(--accent);color:var(--ink);
  font-weight:600}
#rpane{padding:0 13px 13px}
.rsum{font-size:12px;color:var(--ink-3);margin:0 0 9px;line-height:1.6}

.ufatbl td:nth-child(2){min-width:300px}
.evlist{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:7px}
.evcard{display:block;width:100%;box-sizing:border-box;text-align:left;
  background:var(--surface);border:1px solid var(--line);border-radius:8px;
  padding:8px 10px;color:var(--ink);font:inherit;cursor:pointer}
.evcard:hover{background:var(--chip);border-color:var(--line-strong)}
.evtitle{font-size:13px;line-height:1.3;font-weight:600;white-space:nowrap;
  overflow:hidden;text-overflow:ellipsis}
.evtitle .evdiv{text-transform:uppercase;letter-spacing:.03em;font-size:11px;
  color:var(--ink-3)}
.evloc{font-size:11.5px;color:var(--ink-3);white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis;margin-top:1px}
.evfacts{display:flex;align-items:baseline;gap:10px;margin-top:6px;font-size:12px}
.evfact{min-width:0;white-space:nowrap}
.evfact:first-child{flex:1;overflow:hidden;text-overflow:ellipsis}
.evfact b{font-size:10px;text-transform:uppercase;letter-spacing:.04em;
  color:var(--ink-3);font-weight:600;margin-right:3px}
.evfact .crown{overflow:hidden;text-overflow:ellipsis;vertical-align:bottom}
.evfact .muted{font-family:var(--mono)}
.tag{display:inline-block;font-size:10.5px;text-transform:uppercase;
  letter-spacing:.04em;padding:1px 6px;border-radius:4px;background:var(--chip);
  color:var(--ink-3);font-weight:600;white-space:nowrap}
.tag.t4{background:color-mix(in srgb,var(--accent) 20%,transparent);color:var(--ink)}
.tag.t3{background:color-mix(in srgb,var(--accent) 11%,transparent)}
/* Field strength reads as a LADDER, so unlike the series tag it is shaded by
   rank rather than flagged at the top: S is solid, D is barely there. The
   letter carries the meaning; the fill just makes a column of them scannable. */
.fs{display:inline-block;min-width:15px;text-align:center;font-size:10.5px;
  font-weight:700;padding:1px 5px;border-radius:4px;font-family:var(--mono);
  border:1px solid transparent}
.fsS{background:var(--accent);color:var(--bg)}
.fsA{background:color-mix(in srgb,var(--accent) 45%,transparent);color:var(--ink)}
.fsB{background:color-mix(in srgb,var(--accent) 22%,transparent)}
.fsC{background:var(--chip);color:var(--ink-3)}
.fsD{color:var(--ink-3);border-color:var(--line)}
/* The division's ladder under the header. Rungs the event did not reach are
   dimmed, so the eye lands on the one it did without hunting. */
.fsline{margin-top:5px;display:flex;align-items:center;gap:7px;flex-wrap:wrap}
.fsbar{display:inline-flex;align-items:center;gap:3px;opacity:.5}
.fsbar .fs{min-width:13px;padding:0 4px;font-size:9.5px}
.fsbar .fs.now{outline:2px solid var(--accent);outline-offset:1px}
.fsbar i{font-style:normal;font-family:var(--mono);font-size:10px;
  color:var(--ink-3);margin-right:5px}
.crown{color:var(--accent);font-weight:600}
#tvhead{margin:0 0 14px}
#tvhead h2{font-size:20px;margin:0 0 3px;letter-spacing:-.01em}
#tvhead .meta{color:var(--ink-3);font-size:13px}
.sect{font-size:13px;margin:24px 0 9px;color:var(--ink-2)}
.sect .muted{font-weight:400}
/* The series-history division picker sits inside its own heading, so it takes
   the heading's scale rather than the filter bars' 14px. */
.sect select{font:inherit;font-size:12px;padding:2px 6px;margin-left:9px;
  vertical-align:baseline;border-radius:6px}
/* Bracket geometry, parameterised. A recovered bracket runs from one round to
   seven, so columns, rows and the connector pitch are all set inline per
   tournament. */
.tbr{--mh:50px; --rg:8px; --cg:26px; display:grid; column-gap:var(--cg);
  row-gap:var(--rg); align-items:center; margin-top:4px; overflow-x:auto}
.tbr .m{background:var(--surface);border:1px solid var(--line);border-radius:8px;
  padding:3px;position:relative;display:flex;flex-direction:column;
  justify-content:center;gap:1px}
.tbr .m.empty{background:none;border-style:dashed;opacity:.35}
.tbr .t{display:flex;gap:6px;padding:2px 6px;border-radius:5px;font-size:12.5px;
  align-items:baseline}
.tbr .t.w{background:color-mix(in srgb,var(--win) 15%,transparent);font-weight:600}
.tbr .t.l{opacity:.5}
.tbr .nm{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tbr .p{font-family:var(--mono);font-size:11.5px;color:var(--ink-2)}
.tbr .sd{font-family:var(--mono);font-size:9.5px;color:var(--ink-3);
  background:var(--chip);border-radius:3px;padding:1px 3px;min-width:22px;
  text-align:center;flex:none}
.tbr .m.out::after{content:'';position:absolute;left:100%;top:50%;
  width:calc(var(--cg)/2);border-top:1px solid var(--line-strong)}
.tbr .m > i.cin{position:absolute;right:100%;top:50%;transform:translateY(-50%);
  width:calc(var(--cg)/2);height:var(--span,0px);
  border-left:1px solid var(--line-strong)}
.tbr .m > i.cin::after{content:'';position:absolute;left:0;top:50%;
  width:calc(var(--cg)/2);border-top:1px solid var(--line-strong)}
@media (max-width:860px){
  .tbr{grid-template-columns:1fr !important;grid-template-rows:none !important;
       row-gap:6px}
  .tbr > *{grid-column:1 !important;grid-row:auto !important}
  .tbr .m.out::after,.tbr .m > i.cin{display:none}
}
.stand td.pd{text-align:right;font-family:var(--mono);color:var(--ink-3);
  font-size:11.5px;padding-left:8px}
.forecast-head{margin:0 0 12px}
.forecast-head h3{font-size:18px;margin:0 0 3px}
.forecast-game{display:grid;grid-template-columns:minmax(0,1fr) 18px minmax(0,1fr);
  gap:5px;align-items:stretch;margin:6px 0}
.forecast-game .vs{align-self:center;text-align:center;color:var(--ink-3);
  font-size:10px;text-transform:uppercase}
.forecast-pick{min-width:0;border:1px solid var(--line);border-radius:7px;
  background:var(--bg);color:var(--ink-2);font:inherit;font-size:12px;
  padding:6px 8px;cursor:pointer;display:flex;justify-content:space-between;
  align-items:center;gap:6px;text-align:left}
.forecast-pick:hover{border-color:var(--accent);color:var(--ink)}
.forecast-pick.on{background:color-mix(in srgb,var(--win) 16%,transparent);
  border-color:var(--win);color:var(--ink);font-weight:650}
.forecast-pick.out{opacity:.48}
.forecast-pick.locked{cursor:default}
.forecast-pick.pending{border-style:dashed;color:var(--ink-3);cursor:default}
.forecast-pick .score,.forecast-pick .seed,.forecast-pick .odds{font-family:var(--mono);
  font-size:10.5px;color:var(--ink-3);flex:none}
.forecast-pool .stand{margin-top:10px}
.forecast-pool .stand td{font-size:12px;padding:3px 0}
.forecast-pool .stand td:last-child{text-align:right;font-family:var(--mono)}
.forecast-open{font-size:10.5px;color:var(--ink-3);margin-top:8px}
.forecast-bracket{display:flex;align-items:stretch;gap:18px;overflow-x:auto;
  padding:2px 0 8px}
.forecast-round{min-width:220px;display:grid;grid-template-rows:auto 1fr;gap:9px}
.forecast-round h4{font-size:11px;text-transform:uppercase;letter-spacing:.05em;
  color:var(--ink-3);margin:0 0 1px}
.forecast-round-games{display:flex;flex-direction:column;justify-content:space-around;
  gap:9px}
.forecast-match{border:1px solid var(--line);border-radius:9px;
  background:var(--surface);padding:3px 7px}
.forecast-match .forecast-game{grid-template-columns:1fr;margin:3px 0;gap:3px}
.forecast-match .vs{display:none}
.forecast-champion{border:1px solid var(--accent);border-radius:9px;
  padding:10px 12px;margin-top:10px;background:color-mix(in srgb,var(--accent) 8%,transparent)}
.forecast-champion b{color:var(--accent)}
.forecast-note{margin:12px 0;font-size:12.5px;color:var(--ink-3)}
.forecast-missing{border:1px dashed var(--line-strong);border-radius:9px;
  padding:12px;color:var(--ink-3);font-size:12.5px}
</style>

<div id="scrim"></div>
<div id="detail"><button class="back" id="dback">&lsaquo; Back</button>
  <button class="close" id="dclose">&times;</button>
  <div id="dbody"></div></div>
<div id="tip"></div>
<header>
  <div class="headrow">
    <h1>USAU + International Player-Elo Rankings</h1>
    <a class="refresh-link"
       href="https://github.com/sethlnx/usau-player-elo/actions/workflows/refresh-rankings.yml"
       target="_blank" rel="noopener noreferrer"
       title="Open the authenticated GitHub Actions refresh">Refresh rankings</a>
  </div>
  <div class="sub" id="sub"></div>
</header>
<nav>
  <button data-t="rankings" class="on">Rankings</button>
  <button data-t="events">Tournaments</button>
  <button data-t="trends">Trends</button>
</nav>
<main>
<div id="boot">
  <h2>Loading rankings&hellip;</h2>
  <div class="track"><i></i></div>
  <p>Loading team ratings…</p>
</div>


<section id="rankings" class="on">
  __COLLEGE_FINALS__
  <div class="bar">
    <select id="rtype">
      <option value="club">Teams</option>
      <option value="player">Players</option>
      <option value="coach">Coaches</option>
    </select>
    <select id="rdiv"></select>
    <select id="ryear">
      <option value="all">All years</option>
    </select>
  </div>
  <div id="clubRankings">
    <div class="bar">
      <input type="search" id="cq" placeholder="Search team…" autocomplete="off">
      <select id="clubView" aria-label="Club rankings view">
        <option value="ranking">Ranking table</option>
        <option value="matrix">Results matrix</option>
      </select>
      <select id="basis">
        <option value="completed">Most recent completed roster</option>
        <option value="best">Best full-strength roster of 2026</option>
        <option value="upcoming">Next event roster</option>
      </select>
      <span id="h2hControl">
        <label for="h2hTeam">Head-to-head vs</label>
        <select id="h2hTeam">
          <option value="">Off</option>
        </select>
        <span id="h2hTimeframeControl" hidden>
          <label for="h2hTimeframe">Time frame</label>
          <select id="h2hTimeframe">
            <option value="all">All time</option>
            <option value="10">10 years</option>
            <option value="5">5 years</option>
            <option value="3">3 years</option>
            <option value="2">2 years</option>
            <option value="1">1 year</option>
          </select>
        </span>
      </span>
      <span class="count" id="ccount"></span>
    </div>
    <p class="note" id="strengthNote" hidden></p>
    <div id="clubTableWrap">
      <table><thead><tr>
        <th class="n">#</th><th>Club</th><th>Division</th><th class="n">Elo</th>
        <th class="n" id="sizeHead">Roster</th><th id="sourceHead">Rated off</th>
        <th id="evidenceHead" hidden>Evidence</th>
        <th class="n" id="winHead" hidden>Win chance</th>
        <th class="n" id="h2hHead" hidden>W–L</th>
      </tr></thead><tbody id="ctb"></tbody></table>
      <p class="note" id="h2hNote" hidden></p>
    </div>
    <div id="clubMatrix" hidden></div>
    <div id="ufaRankings" hidden>
      <table class="ufatbl"><thead><tr>
        <th class="n">#</th><th>Team</th><th class="n">Season</th>
        <th class="n">W–L</th><th class="n">Team Elo</th><th class="n">Roster</th>
      </tr></thead><tbody id="ufatb"></tbody></table>
      <p class="note" id="ufanote"></p>
    </div>
    <p class="note" id="cnote"></p>
  </div>

  <div id="playerRankings" hidden>
    <div class="bar">
      <input type="search" id="q" placeholder="Search player or club…" autocomplete="off">
      <label class="chk"><input type="checkbox" id="only26" checked> Current 2026 rosters only</label>
      <select id="ming">
        <option value="30">30+ games</option>
        <option value="60">60+ games</option>
        <option value="120">120+ games</option>
        <option value="200">200+ games</option>
      </select>
      <select id="pgen">
        <option value="all">All genders</option>
        <option value="1">Male-matching</option>
        <option value="2">Female-matching</option>
      </select>
      <select id="prole">
        <option value="all">All roles</option>
        <option value="3">Handlers</option>
        <option value="2">Hybrids</option>
        <option value="1">Cutters</option>
        <option value="0">Unclassified</option>
      </select>
      <label class="chk" id="pstatsControl" hidden>
        <input type="checkbox" id="pstats"> UFA attributes
      </label>
      <label class="chk" id="pboxControl" hidden>
        <input type="checkbox" id="pbox"> Box scores
      </label>
      <span class="count" id="pcount"></span>
      <button class="act" id="pinToggle" title="Show or hide your pinned players list">
        &#128204; Pinned <span id="pinbadge">0</span></button>
    </div>
    <div class="pwrap">
    <div class="ptblwrap">
    <table id="playerTable"><thead><tr id="phead">
      <th class="pin"></th>
      <th class="n">#</th><th>Player</th><th class="n">Elo</th><th>90% band</th>
      <th>Role</th><th class="n">G</th><th>Last club</th><th class="n">Yr</th>
    </tr></thead><tbody id="ptb"></tbody></table>
    <p class="note" id="pnote"></p>
    </div>
    <aside id="pinSidebar" class="collapsed">
      <div class="pinhead">
        <h3>Pinned players</h3>
        <div class="pinactions">
          <button class="act" id="pinlink">Copy link</button>
          <button class="act" id="pinclear">Clear</button>
        </div>
      </div>
      <div id="pinlist"></div>
      <div class="pinaddwrap">
        <input type="search" id="pinadd" placeholder="Add another player…" autocomplete="off">
        <div id="pinaddResults"></div>
      </div>
      <p class="note" style="margin:8px 0 0">Pins are saved in this browser and baked into
      the page URL, so copying the address bar shares this exact list.</p>
    </aside>
    </div>
  </div>

  <div id="coachRankings" hidden>
    <div class="bar">
      <input type="search" id="coachq" placeholder="Search coach or team…" autocomplete="off">
      <select id="coachSort">
        <option value="impact">Impact Elo</option>
        <option value="results">Results-only Elo</option>
      </select>
      <select id="coachGames">
        <option value="5">5+ covered games</option>
        <option value="20">20+ covered games</option>
        <option value="50">50+ covered games</option>
        <option value="100">100+ covered games</option>
      </select>
      <span class="count" id="coachCount"></span>
    </div>
    <table><thead><tr>
      <th class="n">#</th><th>Coach</th><th class="n">Impact Elo</th>
      <th class="n">Results Elo</th><th class="n">G</th><th class="n">Teams</th>
      <th>Last team</th><th class="n">Yr</th>
    </tr></thead><tbody id="coachTb"></tbody></table>
    <p class="note" id="coachNote"></p>
  </div>
</section>

<section id="events">
  <div id="tlist">
    <div class="bar">
      <input type="search" id="eq" placeholder="Search tournament, city…" autocomplete="off">
      <select id="ediv"></select>
      <select id="eyear"></select>
      <select id="etier">
        <option value="all">All tournaments</option>
        <option value="series">Championship series</option>
        <option value="4">Nationals &amp; majors</option>
        <option value="3">Regionals</option>
        <option value="2">Sectionals</option>
        <option value="1">Conference</option>
        <option value="0">Regular season</option>
      </select>
      <select id="estr">
        <option value="all">Any field</option>
        <option value="S">S — championship-grade</option>
        <option value="A">A — elite</option>
        <option value="B">B — strong</option>
        <option value="C">C — some ranked clubs</option>
        <option value="D">D — no ranked clubs</option>
      </select>
      <select id="esort">
        <option value="date">Newest first</option>
        <option value="str">Hardest field first</option>
        <option value="region">Region, then newest</option>
      </select>
      <select id="estate" aria-label="Filter by completion">
        <option value="all">All events</option>
        <option value="done">Completed</option>
        <option value="up">Upcoming</option>
      </select>
      <span class="count" id="ecount"></span>
    </div>
    <div id="etb" class="evlist"></div>
    <p class="note" id="enote"></p>
  </div>
  <div id="tview" style="display:none">
    <div class="bar"><button class="act" id="eback">&lsaquo; All tournaments</button></div>
    <div id="tvhead"></div>
    <div class="bar">
      <button class="act" id="tpre" aria-expanded="false">Tournament forecast</button>
    </div>
    <div id="tforecast" hidden>
      <div id="tfhead"></div>
      <div class="bar">
        <button class="act prim" id="tffav">Pick Elo favorites</button>
        <button class="act" id="tfreset">Reset picks</button>
        <span class="count" id="tfstatus" aria-live="polite"></span>
      </div>
      <p class="note">Pick each game winner. Pool standings seed the bracket,
      and each bracket pick advances immediately. Played results are locked;
      Elo breaks any tied pool record that the selected winners do not resolve.</p>
      <div id="tfpools" class="grid"></div>
      <div id="tfbracket"></div>
    </div>
    <div id="tvbody"></div>
    <p class="note" id="tvnote"></p>
  </div>
</section>

<section id="trends">
  <div class="bar">
    <select id="tsub">
      <option value="p">Players</option>
      <option value="c">Clubs</option>
      <option value="h">Coaches</option>
    </select>
    <select id="tdiv"></select>
    <select id="tgen">
      <option value="all">All genders</option>
      <option value="1">Male-matching</option>
      <option value="2">Female-matching</option>
    </select>
    <select id="tcoachmetric" hidden>
      <option value="h">Impact Elo</option>
      <option value="w">Results-only Elo</option>
    </select>
    <select id="tmode">
      <option value="elo">Elo</option>
      <option value="med">Above event median</option>
    </select>
    <span class="count" id="tcount"></span>
  </div>
  <div class="tgrid">
    <div id="tchart"></div>
    <div>
      <div class="lhead trankhead"><span id="tlhead"></span><button id="tunlock"
        type="button" hidden>Latest</button></div>
      <div class="legend" id="tlegend"></div>
    </div>
  </div>
  <p class="note" id="tnote"></p>
</section>


</main>
<script>
__SIMULATOR__
</script>
<script>
const D = __DATA__;
const IS_GLICKO = D.model.startsWith('Glicko');
const PERIOD_LABEL = {
  game: 'one game',
  day: 'one tournament day',
  tournament: 'one tournament',
}[D.ratingPeriod] || '';
const $ = s => document.querySelector(s);
const esc = s => String(s).replace(/[&<>"]/g, c =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const pct = v => (v*100).toFixed(1) + '%';
const NDIV = D.divs.length;

/* The caveat that has to travel with any cross-gender comparison on this page.
   Men's and women's players never meet, so their ratings are commensurable
   only through the mixed division both play in — a bridge, not a head-to-head.
   Read a female-matching rating as a position within a pool linked to the
   men's pool by shared players, not as a prediction of a game that no USAU
   series ever schedules. */
const GENDER_NOTE =
  `mixed division, where men's and women's players share a roster. That makes ` +
  `a rating comparable ACROSS divisions only as far as the bridge carries: club ` +
  `men's and club women's teams never play each other, so a cross-gender gap is ` +
  `an inference through mixed, not a head-to-head result. Male- and ` +
  `female-matching come from division play where it exists, the roster page's ` +
  `Pronouns column otherwise, and a first-name likelihood (98.6% accurate on ` +
  `held-out players) for the mixed-only remainder; players no rule places are ` +
  `left out of both filtered views.`;

/* ---------- tabs ---------- */
function showTab(id) {
  document.querySelectorAll('nav button').forEach(
    x => x.classList.toggle('on', x.dataset.t === id));
  document.querySelectorAll('section').forEach(
    s => s.classList.toggle('on', s.id === id));
  if (id === 'trends' && !$('#tsvg')) drawTrends();
  if (id === 'events' && curEvent === null) drawEvents();
}
document.querySelectorAll('nav button').forEach(
  b => b.onclick = () => showTab(b.dataset.t));
function drawRankings() {
  const type = $('#rtype').value;
  $('#ryear').options[0].textContent = type === 'club' && ($('#rdiv').value !== String(DIVCODE_UFA) || D.forecastDivs.includes(DIVCODE_UFA))
    ? 'Current strength' : 'All years';
  if (type !== 'club' && $('#rdiv').value === String(DIVCODE_UFA))
    $('#rdiv').value = 'all';
  $('#clubRankings').hidden = type !== 'club';
  $('#playerRankings').hidden = type !== 'player';
  $('#coachRankings').hidden = type !== 'coach';
  if (type === 'player') drawPlayers();
  else if (type === 'coach') drawCoaches();
  else drawClubs();
}
$('#rtype').onchange = drawRankings;
$('#rdiv').onchange = drawRankings;
$('#ryear').onchange = drawRankings;

const heldOut = D.metrics.held_out_2024_2025;
$('#sub').textContent =
  (D.forecastDivs.length
    ? `Current strength covers ${D.forecastDivs.length} divisions. Ratings combine opponent-adjusted results with player Elo where rosters are available. `
    : 'Team ratings use player Elo from event rosters. ') +
  'Select a division to compare teams. Tournaments includes USAU and selected official WFDF events.' +
  (IS_GLICKO && PERIOD_LABEL ? ` Ratings update after ${PERIOD_LABEL}.` : '') +
  (heldOut?.n ? ` Player model, held-out 2024–25: ${(heldOut.accuracy * 100).toFixed(1)}% ` +
    `accuracy · ${heldOut.logloss.toFixed(3)} log loss over ` +
    `${heldOut.n.toLocaleString()} games.` : '') +
  ` Generated ${D.generated || ''}.`;

/* ---------- clubs ---------- */
const CNOTE = {
  completed: 'Each club rated off the most recent event it has actually finished. ' +
    'This is the default published table.',
  best: "Each club rated off its strongest roster of 2026 that was at least 80% the size " +
    "of its own largest squad. The floor matters: without it, taking a max over rosters " +
    "picks the smallest one, because a mean over an elite subset beats a mean over a full squad.",
  upcoming: 'Each club rated off the roster it has registered for its next event. ' +
    'Rosters post weeks ahead, so these are provisional until the games are played — ' +
    'but for a club that fielded a B-squad last time out, this is the truer number. ' +
    'This table empties out between events: a club with nothing registered is not in it.'
};
/* EUCS does not distinguish these roster bases. */
const EU_ROSTER_NOTE =
  ' EUCS Ranking publishes season rosters rather than event-specific completed ' +
  'and upcoming rosters. Its captured season roster is used in the completed ' +
  'and best views; European teams are omitted from the next-event view.';
const COLLEGE_NOTE =
  `All ${NDIV} divisions share one rating scale, so the unfiltered view is one ` +
  'overall list. European teams enter through EUCS results and captured season ' +
  'rosters; a European name reuses a USAU identity only when that exact name is ' +
  'unique in both corpora and appears in both during the same season. Treat the ' +
  'cross-continent order as provisional: EUF publishes no stable player IDs. ' +
  'College roster bases also mean less because a squad is often registered for ' +
  'the season rather than the event.';
const referenceDates = new Map();
function h2hReferenceDate(year) {
  return referenceDates.get(year) || '';
}
function h2hCutoffDate(reference, timeFrame) {
  if (timeFrame === 'all') return '';
  const cutoff = new Date(`${reference}T00:00:00Z`);
  cutoff.setUTCFullYear(cutoff.getUTCFullYear() - +timeFrame);
  return cutoff.toISOString().slice(0, 10);
}
function h2hRecord(team, opponent, year, timeFrame = 'all') {
  if (!team || !opponent || team === opponent) return null;
  const a = GCIX.get(team), b = GCIX.get(opponent);
  if (a == null || b == null) return null;
  const lo = Math.min(a, b), hi = Math.max(a, b);
  const through = h2hReferenceDate(year);
  if (!through) return null;
  const first = timeFrame === 'all'
    ? (year === 'all' ? '' : `${year}-01-01`)
    : h2hCutoffDate(through, timeFrame);
  let wins = 0, losses = 0, games = 0;
  // The exporter sorts by (lower club, higher club, date). Find the first
  // matchup directly instead of allocating a second index of every game.
  let left = 0, right = H2H.length;
  while (left < right) {
    const mid = (left + right) >>> 1, row = H2H[mid];
    if (row[0] < lo || (row[0] === lo && row[1] < hi)) left = mid + 1;
    else right = mid;
  }
  for (let i = left; i < H2H.length; i++) {
    const [aIndex, bIndex, eventDate, firstWins, secondWins] = H2H[i];
    if (aIndex !== lo || bIndex !== hi) break;
    if (eventDate < first || eventDate > through) continue;
    const aWins = a === lo ? firstWins : secondWins;
    const bWins = a === lo ? secondWins : firstWins;
    wins += aWins;
    losses += bWins;
    games += aWins + bWins;
  }
  return games ? [wins, losses, games] : null;
}
function h2hCell(team, opponent, year, timeFrame = 'all') {
  const loading = opponent && tierState('v', 'records') === 'load';
  const record = loading ? null : h2hRecord(team, opponent, year, timeFrame);
  const body = loading ? '…' : record ? `${record[0]}–${record[1]}` : '—';
  const title = loading ? 'Loading game results…' : record ? `${record[2]} games` :
    (team === opponent ? 'Selected team' : 'No recorded games');
  const tone = record ? ` result ${recordTone(record)}` : '';
  const hidden = opponent ? '' : ' hidden';
  return `<td class="n h2hCell${tone}"${hidden} title="${title}">${body}</td>`;
}
function recordTone(record) {
  if (!record) return '';
  const balance = (record[0] - record[1]) / record[2];
  if (balance === 0) return 'even';
  return `${balance > 0 ? 'pos' : 'neg'} tone${Math.ceil(Math.abs(balance) * 5)}`;
}
function resultCell(team, opponent, year, timeFrame, rowName, opponentName) {
  if (team === opponent)
    return `<td class="mxresult mxself" title="${esc(rowName)}">—</td>`;
  const record = h2hRecord(team, opponent, year, timeFrame);
  if (!record)
    return `<td class="mxresult" title="No recorded games between ${esc(rowName)} and ` +
      `${esc(opponentName)}">—</td>`;
  const body = `${record[0]}–${record[1]}`;
  return `<td class="mxresult result ${recordTone(record)}" title="${esc(rowName)} ` +
    `vs ${esc(opponentName)}: ${body} over ${record[2]} game${record[2] === 1 ? '' : 's'}">` +
    `${body}</td>`;
}
function drawH2HMatrix(rows, rankOf, historical, year, timeFrame) {
  const matrix = $('#clubMatrix');
  // One club may rank in multiple divisions. A result belongs to the club
  // identity, so keep its highest-ranked appearance rather than drawing
  // duplicate rows and a false diagonal between them.
  const seen = new Set(), shown = [];
  for (const row of rows) {
    const key = h2hTeamKey(row, historical);
    if (seen.has(key)) continue;
    seen.add(key);
    shown.push({
      row, key, rank: rankOf.get(row),
      name: historical ? row.name : row.row[1],
      div: historical ? row.snap.div : row.row[5],
    });
    if (shown.length === 25) break;
  }
  const head = shown.map(x =>
    `<th class="mxopp n" scope="col" title="#${x.rank} ${esc(x.name)}">#${x.rank}</th>`
  ).join('');
  const body = shown.map(x =>
    `<tr><td class="mxclub"><span class="rk">${x.rank}</span> ` +
    `<span class="nmlink" data-club="${esc(x.key)}">${esc(x.name)}</span> ` +
    `<span class="tag">${esc(EDIVL[x.div] || '')}</span></td>` +
    shown.map(y => resultCell(x.key, y.key, year, timeFrame, x.name, y.name)).join('') +
    `</tr>`
  ).join('');
  matrix.innerHTML = `<div class="matrixwrap"><table class="h2hmatrix">` +
    `<thead><tr><th class="mxclub" scope="col">Club</th>${head}</tr></thead>` +
    `<tbody>${body}</tbody></table></div>`;
  return shown.length;
}
function h2hTeamKey(row, historical) {
  return historical ? row.key : row.row[6];
}
function h2hPeriodLabel(year, timeFrame) {
  if (timeFrame === 'all')
    return year === 'all' ? 'all available time' : `the ${year} season`;
  const through = h2hReferenceDate(year);
  return through ? `since ${h2hCutoffDate(through, timeFrame)}` :
    `${timeFrame}-year window`;
}
function updateH2HControls(pop, historical, year) {
  const select = $('#h2hTeam'), before = select.value;
  const signature = [year, $('#rdiv').value, $('#basis').value].join('/');
  if (select.dataset.population !== signature) {
    select.dataset.population = signature;
    const options = pop.map((r, i) => {
      const key = h2hTeamKey(r, historical);
      const name = historical ? r.name : r.row[1];
      return `<option value="${esc(key)}">#${i + 1} ${esc(name)}</option>`;
    }).join('');
    select.innerHTML = '<option value="">Off</option>' + options;
    select.value = pop.some(r => h2hTeamKey(r, historical) === before) ? before : '';
  }
  const selected = select.value;
  const timeFrame = $('#h2hTimeframe').value;
  $('#h2hTimeframeControl').hidden = !selected;
  const name = selected
    ? (pop.find(r => h2hTeamKey(r, historical) === selected) || {}).name ||
      ((pop.find(r => h2hTeamKey(r, historical) === selected) || {}).row || [])[1]
    : '';
  $('#h2hHead').hidden = !selected;
  $('#h2hHead').textContent = selected ? `W–L vs ${name}` : 'W–L';
  $('#h2hNote').hidden = !selected;
  $('#h2hNote').textContent = selected
    ? ((!tierState('v', 'records') || tierState('v', 'records') === 'load')
      ? `Loading game results…`
      : tierState('v', 'records') === 'fail'
        ? `Game results could not be loaded.`
        : `Head-to-head records for ${name}; ${h2hPeriodLabel(year, timeFrame)}. ` +
          `Teams with no recorded games show —.`)
    : '';
  return selected;
}
function h2hTeamCell(row, historical, selected, year, timeFrame) {
  return h2hCell(h2hTeamKey(row, historical), selected, year, timeFrame);
}
const DIVCODE_UFA = 50;
function drawUfa() {
  if (!viewReady('ufa', '#ccount', drawRankings)) return;
  const year = $('#ryear').value;
  const q = $('#cq').value.trim().toLowerCase();
  const all = D.ufa || {};
  const years = Object.keys(all).sort((a, b) => +b - +a);
  const selected = year === 'all' ? years : years.filter(y => y === year);
  const rows = selected.flatMap(y => (all[y] || []).filter(r =>
    !q || `${r.name} ${r.city}`.toLowerCase().includes(q)
  ));
  const ranks = new Map();
  selected.forEach(y => {
    (all[y] || []).forEach((r, i) => ranks.set(r.id, i + 1));
  });
  $('#clubTableWrap').hidden = true;
  $('#clubMatrix').hidden = true;
  $('#ufaRankings').hidden = false;
  $('#cnote').hidden = true;
  $('#ufanote').hidden = false;
  $('#basis').hidden = true;
  $('#strengthNote').hidden = true;
  $('#clubView').disabled = true;
  $('#h2hControl').hidden = true;
  $('#ufatb').innerHTML = rows.map(r => {
    const rosterLabel = `${r.roster.length} listed · ${r.rated} linked`;
    return `<tr><td class="rk">${ranks.get(r.id)}</td><td>` +
      `<span class="nmlink" data-club="${esc(ufaKey(r))}">${esc(r.name)}</span> ` +
      `<span class="muted">${esc(r.city)}</span></td>` +
      `<td class="n">${r.year}</td>` +
      `<td class="n">${r.wins}–${r.losses}</td>` +
      `<td class="n">${r.rating === null ? '—' : r.rating.toFixed(0)}</td>` +
      `<td class="n">${rosterLabel}</td></tr>`;
  }).join('');
  const latest = years[0];
  $('#ccount').textContent = q
    ? `${rows.length} of ${selected.reduce((n, y) => n + (all[y] || []).length, 0)} ` +
      `UFA teams match`
    : `${rows.length} UFA teams`;
  $('#ufanote').innerHTML =
    `UFA seasons ${years[years.length - 1]}–${latest}; ` +
    `${year === 'all' ? 'all seasons shown' : `showing ${year}`}. ` +
    `Team Elo is the rating after that team’s latest game in the selected ` +
    `season. Roster details and current linked player ratings appear in the ` +
    `shared club detail panel.`;
}
// Rank and search the full population, but only create visible batches of rows.
function renderRows(selector, rows, markup) {
  const body = $(selector), table = body.closest('table');
  let more = table.nextElementSibling;
  if (!more?.classList.contains('moreRows')) {
    more = document.createElement('button');
    more.className = 'act moreRows';
    table.after(more);
  }
  body.replaceChildren();
  let offset = 0;
  function append() {
    const chunk = rows.slice(offset, offset + 100);
    body.insertAdjacentHTML('beforeend', chunk.map(markup).join(''));
    offset += chunk.length;
    more.hidden = offset >= rows.length;
    more.textContent = `Show more (${offset} of ${rows.length.toLocaleString()})`;
  }
  more.onclick = append;
  append();
}

function coverageNote(year, div) {
  return +year >= 2011 && +year <= 2013 && ['all', '0', '3', '4'].includes(String(div))
    ? ` Club coverage: ${+year === 2011 ? 'Nationals only' : 'U.S. Open and Nationals only'}.`
    : '';
}
function drawClubs() {
  const ufa = String(DIVCODE_UFA) === $('#rdiv').value;
  if (ufa && ($('#ryear').value !== 'all' || !D.forecastDivs.includes(DIVCODE_UFA))) {
    drawUfa();
    return;
  }
  $('#clubTableWrap').hidden = false;
  $('#clubMatrix').hidden = $('#clubView').value !== 'matrix';
  $('#ufaRankings').hidden = true;
  $('#cnote').hidden = false;
  $('#ufanote').hidden = true;
  $('#basis').disabled = false;
  $('#clubView').disabled = false;
  $('#h2hControl').hidden = $('#clubView').value === 'matrix';
  const year = $('#ryear').value;
  const historical = year !== 'all';
  const div = $('#rdiv').value;
  const q = $('#cq').value.trim().toLowerCase();
  const matrixView = $('#clubView').value === 'matrix';
  const mixedList = div === 'all' && D.forecastDivs.length > 0;
  const forecast = !historical && (D.forecastDivs.includes(+div) || mixedList);
  $('#basis').hidden = historical || forecast;
  if ($('#basis').hidden) $('#basis').value = 'completed';
  const basis = $('#basis').value;
  $('#sizeHead').textContent = forecast ? 'Last 10' : 'Roster';
  $('#sourceHead').textContent = forecast ? 'Last played' : 'Roster event';
  $('#evidenceHead').hidden = !forecast;
  $('#strengthNote').hidden = !forecast || matrixView;
  $('#strengthNote').textContent = mixedList
    ? 'Compare ratings within a division. Select one division and a head-to-head opponent to see win probabilities.'
    : 'Current strength estimates who would win today. Select a head-to-head opponent for win probabilities. Last 10 covers up to ten games this season.';

  if (historical && !viewReady('history', '#ccount', drawRankings)) return;
  if (matrixView && !viewReady('records', '#clubMatrix', drawRankings)) return;

  // The number is the club's position in the selected population, assigned
  // before search. Searching is a lookup, not a re-ranking.
  let pop;
  if (historical) {
    const y = +year;
    pop = Object.entries(H.teams || {}).map(([key, entry]) => {
      let snap = null;
      for (const point of decode(entry)) {
        if (point.season === y && (div === 'all' || point.div === +div)) {
          snap = point;
        }
      }
      return snap ? {key, name: clubLabel(key), snap} : null;
    }).filter(Boolean);
    pop.sort((a, b) => b.snap.elo - a.snap.elo ||
      a.key.localeCompare(b.key));
  } else {
    pop = (D.clubs[basis] || [])
      .filter(r => div === 'all' || r[5] === +div)
      .slice().sort((a, b) => b[2] - a[2])
      .map(r => ({row: r}));
  }
  const timeFrame = $('#h2hTimeframe').value;
  const selected = matrixView ? '' : updateH2HControls(pop, historical, year);

  if (selected && tierState('v', 'records') == null)
    faultTier('v', 'records', drawRankings);
  const opponent = forecast && !mixedList && selected ? pop.find(r => r.row[6] === selected)?.row : null;
  $('#winHead').hidden = !opponent;
  if (opponent) {
    $('#winHead').textContent = 'Win chance';
    $('#strengthNote').textContent = `Win chance estimates each team's probability of beating ${opponent[1]} today. The time frame filters only past results.`;
  }
  const rankOf = new Map();
  pop.forEach((r, i) => rankOf.set(r, i + 1));
  const rows = q ? pop.filter(r => {
    const name = historical ? r.name : r.row[1];
    const event = historical ? r.snap.event : r.row[4];
    return name.toLowerCase().includes(q) ||
      String(event).toLowerCase().includes(q);
  }) : pop;
  if (matrixView) {
    const shown = drawH2HMatrix(rows, rankOf, historical, year, timeFrame);
    const what = div === 'all' ? 'clubs' : `${DIVLABEL[div]} clubs`;
    $('#ccount').textContent = `${shown} of ${rows.length.toLocaleString()} matching ${what} shown`;
    $('#cnote').innerHTML =
      `Head-to-head records for ${year === 'all' ? 'all available seasons' : year}; ` +
      `the top 25 unique clubs in the selected ranking are shown. Search narrows ` +
      `the matrix. <span class="recordkey"><i class="good"></i>Winning record ` +
      `<i class="bad"></i>Losing record</span>. Stronger color means a more ` +
      `decisive record; tied and missing records remain neutral.`;
    return;
  }
  renderRows('#ctb', rows, r => {
    if (historical) {
      const p = r.snap, rank = rankOf.get(r);
      return `<tr><td class="rk" title="#${rank} of ${pop.length.toLocaleString()} clubs in ${year}">` +
        `${rank}</td>` +
        `<td><span class="nmlink" data-club="${esc(r.key)}">${esc(r.name)}</span></td>` +
        `<td><span class="tag">${esc(EDIVL[p.div] || '')}</span></td>` +
        `<td class="n">${p.elo.toFixed(0)}</td><td class="n">${p.n ?? '—'}</td>` +
        `<td class="muted" style="font-size:13px">${esc(p.event)}</td>` +
        h2hTeamCell(r, historical, selected, year, timeFrame) + `</tr>`;
    }
    const p = r.row;
    const odds = opponent && p[6] !== selected
      ? (100 / (1 + 10 ** ((opponent[2] - p[2]) / D.forecastScales[p[5]]))).toFixed(1) + '%'
      : '—';
    const scope = div === 'all' ? 'the overall list' : `${DIVLABEL[p[5]]} clubs`;
    return `<tr><td class="rk" title="#${rankOf.get(r)} of ${scope}">` +
      `${rankOf.get(r)}</td>` +
      `<td><span class="nmlink" data-club="${esc(p[6])}">${esc(p[1])}</span></td>` +
      `<td><span class="tag">${esc(EDIVL[p[5]] || '')}</span></td>` +
      `<td class="n">${p[2].toFixed(0)}</td>` +
      (forecast
        ? `<td class="n">${esc(p[8] || "—")}</td><td>${esc(p[7] || "—")}</td>` +
          `<td title="${esc(p[4])} · ${p[3]} listed"><span class="tag">${esc(p[9] || "Roster only")}</span></td>`
        : `<td class="n">${p[3]}</td><td class="muted" style="font-size:13px">${esc(p[4])}</td>`) +
      (opponent ? `<td class="n"><b>${odds}</b></td>` : '') +
      h2hTeamCell(r, historical, selected, year, timeFrame) + `</tr>`;
  });
  const what = div === 'all' ? 'clubs' : `${DIVLABEL[div]} clubs`;
  $('#ccount').textContent = q
    ? `${rows.length} of ${pop.length} ${what} match`
    : `${pop.length.toLocaleString()} ${what}`;
  if (forecast) {
    $('#cnote').textContent = 'Seasons start in August for school and college teams and January for others. Prior season means no games this season. Results only and Roster only indicate missing data. Partial roster means fewer than ten players listed. Limited means fewer than seven games this season or over 90 days since the last event.';
    return;
  }
  $('#cnote').textContent = (historical
    ? `Showing each club after its last ${year} event in ` +
      `${div === 'all' ? 'all divisions' : EDIVL[div]}.` + coverageNote(year, div)
    : CNOTE[basis] + ' ' + COLLEGE_NOTE) + EU_ROSTER_NOTE;
}
$('#h2hTeam').onchange = drawClubs;
$('#h2hTimeframe').onchange = drawClubs;
$('#clubView').onchange = drawClubs;
$('#cq').oninput = drawClubs;
$('#basis').onchange = drawClubs;

/* ---------- coaches ---------- */
function drawCoaches() {
  const q = $('#coachq').value.trim().toLowerCase();
  const sort = $('#coachSort').value;
  const minGames = +$('#coachGames').value;
  const year = $('#ryear').value;
  const historical = year !== 'all';
  const div = $('#rdiv').value;
  if (!viewReady('coaches', '#coachCount', drawRankings)) return;
  if (historical && (!viewReady('history', '#coachCount', drawRankings) ||
                     !viewReady('staff', '#coachCount', drawRankings))) return;
  let pop = (D.coaches || []).map(row => {
    if (!historical) return {row, snap: null};
    let snap = null;
    for (const point of decodeCoach((H.coaches || {})[row[1]])) {
      if (point.season === +year && (div === 'all' || point.div === +div))
        snap = point;
    }
    return snap ? {row, snap} : null;
  }).filter(Boolean);
  pop = pop.filter(item => {
    const games = item.snap ? item.snap.games : item.row[4];
    if (games < minGames) return false;
    if (historical || div === 'all') return true;
    return (BigInt(item.row[9]) & (1n << BigInt(+div))) !== 0n;
  });
  const value = item => item.snap
    ? item.snap[sort] : item.row[sort === 'impact' ? 2 : 3];
  pop.sort((a, b) => value(b) - value(a) ||
    a.row[0].localeCompare(b.row[0]));
  const rankOf = new Map();
  pop.forEach((item, index) => rankOf.set(item, index + 1));
  const rows = q ? pop.filter(item => {
    const team = item.snap ? clubLabel(item.snap.club) : item.row[6];
    return `${item.row[0]} ${team}`.toLowerCase().includes(q);
  }) : pop;
  renderRows('#coachTb', rows, item => {
    const row = item.row, snap = item.snap, rank = rankOf.get(item);
    const team = snap ? clubLabel(snap.club) : row[6];
    const impact = snap ? snap.impact : row[2];
    const results = snap ? snap.results : row[3];
    const games = snap ? snap.games : row[4];
    return `<tr><td class="rk">${rank}</td>` +
      `<td><span class="nmlink" data-coach="${esc(row[1])}">${esc(row[0])}</span></td>` +
      `<td class="n">${impact.toFixed(0)}</td><td class="n">${results.toFixed(0)}</td>` +
      `<td class="n">${games}</td><td class="n">${snap ? '—' : row[5]}</td>` +
      `<td class="muted" style="font-size:13px">${esc(team || '—')}</td>` +
      `<td class="n">${snap ? snap.season : row[8]}</td></tr>`;
  });
  $('#coachCount').textContent = q
    ? `${rows.length} of ${pop.length} coaches match`
    : `${pop.length.toLocaleString()} coaches`;
  const coverage = (D.coachMetrics || {}).coverage || {};
  const held = (D.coachMetrics || {}).held_out_2024_2025 || {};
  const score = held.n
    ? ` On the same ${held.n.toLocaleString()} covered 2024–25 games, log loss was ` +
      `${held.roster.logloss.toFixed(3)} for roster Elo, ` +
      `${held.impact.logloss.toFixed(3)} with coach impact, and ` +
      `${held.results_only.logloss.toFixed(3)} for results-only Elo.`
    : '';
  $('#coachNote').textContent =
    `Impact Elo starts at 1500 (neutral) and updates from results after accounting ` +
    `for both teams’ pre-game roster Elo; it measures repeated over- or ` +
    `under-performance relative to player strength. Results Elo ignores rosters ` +
    `and rates the two published coaching staffs only. A staff is the mean of its ` +
    `coaches, and each listed coach receives the staff’s update. Games missing a ` +
    `published coach on either side are excluded, not treated as average` +
    (coverage.eligible_games
      ? ` — ${coverage.rated_games.toLocaleString()} of ` +
        `${coverage.eligible_games.toLocaleString()} USAU games are covered.`
      : '.') + score;
}
$('#coachq').oninput = drawCoaches;
$('#coachSort').onchange = drawCoaches;
$('#coachGames').onchange = drawCoaches;
/* ---------- players ---------- */
/* Leave-one-out verdict per rating, measured in analysis/identify.py for the
   top 1,000 only. It is a statement about IDENTIFIABILITY, not about the
   player: teammates share a game result, so a rating can
   drift somewhere the games never pin down. Where that has happened the band
   printed beside it understates the uncertainty, and saying so is more honest
   than inventing a wider one — converting a logloss delta into an Elo
   interval is not something this corpus can calibrate. */
const LOOCLASS = {0: 'unsupported', 1: '', 2: '', '-1': ''};
const ROLECODE = {unknown: 0, cutter: 1, hybrid: 2, handler: 3};
const ROLELABEL = {0: 'Unclassified', 1: 'Cutter', 2: 'Hybrid', 3: 'Handler'};
const ROLESOURCE = {
  0: 'none', 1: 'position', 2: 'prior position', 3: 'UFA stats',
  4: 'prior UFA stats', 5: 'USAU stats', 6: 'prior USAU stats',
  7: 'manual override', 8: 'prior manual override'
};
const LOOTIP = {
  0: 'Removing this player from every roster does NOT hurt the prediction of ' +
     'their own teams\u2019 games — the results are explained at least as well ' +
     'without this rating. Treat the number as unpinned.',
  1: 'Measured, and the effect is too small to call either way: the games ' +
     'neither clearly support this rating nor clearly contradict it.',
  2: 'Load-bearing — removing this player measurably degrades the prediction ' +
     'of their own teams\u2019 games, so the rating carries real information.',
  '-1': 'Not measured — leave-one-out covers the top 1,000 by rating.'
};
function roleTag(code, confidence, source) {
  const label = ROLELABEL[code] || ROLELABEL[0];
  const title = code === 0
    ? 'Insufficient role evidence'
    : `${confidence}% confidence · ${source || 'inferred'}`;
  return `<span class="role r${code}" title="${esc(title)}">${label}</span>`;
}
const PYEARS = new Map();
let ONLY26_BEFORE_YEAR = true;
function loadAllPlayerHistory(done) {
  const keys = Object.keys(D.playJs || {});
  let left = keys.length, ok = true;
  if (!left) { done(true); return; }
  keys.forEach(key => faultTier('p', key, good => {
    ok = ok && good;
    if (--left === 0) done(ok);
  }));
}
function playerYearMap(pid) {
  pid = String(pid);
  // A roster can ask for a season before this player's lazy bucket lands.
  // Do not memoise that temporary absence as an empty career.
  if (!Object.prototype.hasOwnProperty.call(PLAY, pid)) return new Map();
  if (PYEARS.has(pid)) return PYEARS.get(pid);
  const out = new Map();
  for (const point of decode(PLAY[pid])) {
    // Trajectories are chronological, so the last point wins for a
    // year/division and is the player's Elo after that year's last event.
    out.set(`${point.season}|${point.div}`, point);
    out.set(String(point.season), point);
  }
  PYEARS.set(pid, out);
  return out;
}
function historicalPlayer(p, year, div) {
  return playerYearMap(p[8]).get(div === 'all'
    ? String(year) : `${year}|${div}`) || null;
}
function playerRole(p, season) {
  if (season == null) return [p[13] || 0, p[14] || 0, 'inferred'];
  const run = PLAY['@' + p[8]] || [];
  for (let i = 0; i < run.length; i += 4) {
    if (run[i] === season) return [run[i + 1], run[i + 2],
                                   ROLESOURCE[run[i + 3]] || 'inferred'];
  }
  return [0, 0, 'none'];
}
const PLAYER_STATS = D.playerStats || {};
const PLAYER_STATS_META = D.playerStatsMeta || {};
const HAS_PLAYER_STATS = Object.keys(PLAYER_STATS).length > 0;
$('#pstatsControl').hidden = !HAS_PLAYER_STATS;
let PLAYER_BOX = null;
const PLAYER_BOX_META = D.playerBoxScoreMeta || {};
const HAS_PLAYER_BOX = !!D.boxScoreJs;
let BOX_LOADING = false;
$('#pboxControl').hidden = !HAS_PLAYER_BOX;
function playerBoxScore(pid, season, division) {
  const rows = (PLAYER_BOX && PLAYER_BOX[String(pid)]) || [];
  return rows.find(row => row[0] === season && row[1] === division) || null;
}
function loadBoxScores(done) {
  if (PLAYER_BOX) { done(true); return; }
  if (BOX_LOADING || !D.boxScoreJs) { done(false); return; }
  BOX_LOADING = true;
  $('#pbox').disabled = true;
  const script = document.createElement('script');
  script.src = D.boxScoreJs;
  script.async = true;
  script.onload = () => {
    PLAYER_BOX = window.__USAU_BOX_SCORES__ || null;
    delete window.__USAU_BOX_SCORES__;
    BOX_LOADING = false;
    $('#pbox').disabled = false;
    done(!!PLAYER_BOX);
  };
  script.onerror = () => {
    BOX_LOADING = false;
    $('#pbox').disabled = false;
    done(false);
  };
  document.head.appendChild(script);
}
const PLAYER_STAT_DESC = {
  THR: 'Huck rate and accuracy, throwing yards per attempt, and assists plus hockey assists per attempt.',
  POS: 'Completion rate, throwaway and stall avoidance, and catch security.',
};
function playerStatCell(stats, valueIndex, reliabilityIndex, label) {
  const value = stats[valueIndex];
  if (value == null) return `<td class="n stat-missing" title="No supported ${label} estimate">—</td>`;
  const reliability = stats[reliabilityIndex];
  const rel = reliability == null ? '' : ` Reliability ${reliability}%.`;
  const description = PLAYER_STAT_DESC[label] ? ` ${PLAYER_STAT_DESC[label]}` : '';
  const prior = stats[15]
    ? ` Prior: ${stats[15]} earlier season${stats[15] === 1 ? '' : 's'}, ${stats[16]} recency-weighted throws.`
    : ' Prior: role average.';
  return `<td class="n" title="${label} ${value}.${description}${rel}${prior} UFA stats through ${esc(stats[14])}.">${value}</td>`;
}
function drawPlayers() {
  if (!viewReady('players', '#pcount', drawRankings)) return;
  const q = $('#q').value.trim().toLowerCase();
  const year = $('#ryear').value;
  const historical = year !== 'all';
  const statsBox = $('#pstats');
  const boxCheck = $('#pbox');
  statsBox.disabled = historical || !HAS_PLAYER_STATS;
  boxCheck.disabled = !HAS_PLAYER_BOX || BOX_LOADING;
  const boxOn = HAS_PLAYER_BOX && !!PLAYER_BOX && boxCheck.checked;
  const statsOn = !boxOn && !historical && HAS_PLAYER_STATS && statsBox.checked;
  const div = $('#rdiv').value;
  const boxSeason = historical ? +year : (PLAYER_BOX_META.latestSeason || 2026);
  const boxDivision = div === 'all' ? -1 : +div;
  $('#playerTable').classList.toggle('stats', statsOn || boxOn);
  $('#phead').innerHTML = boxOn
    ? `<th class="pin"></th><th class="n">#</th><th>Player</th>` +
      `<th class="n">G</th><th class="n">A</th><th class="n">B</th>` +
      `<th class="n">T</th><th class="n">+/-</th><th class="n">E±</th>` +
      `<th class="n">E±/G</th><th>Role</th><th class="n">Yr</th>`
    : statsOn
      ? `<th class="pin"></th><th class="n">#</th><th>Player</th>` +
        `<th class="n">OVR</th><th class="n">THR</th><th class="n">POS</th>` +
        `<th class="n">OFF</th><th class="n">DEF</th><th class="n">G</th>` +
        `<th class="n">A</th><th class="n">B</th><th class="n">T</th>` +
        `<th>Role</th><th class="n">Yr</th>`
      : `<th class="pin"></th><th class="n">#</th><th>Player</th>` +
        `<th class="n">Elo</th><th>90% band</th><th>Role</th>` +
        `<th class="n">G</th><th>Last club</th><th class="n">Yr</th>`;
  const only26Box = $('#only26');
  if (historical) {
    if (!only26Box.disabled) ONLY26_BEFORE_YEAR = only26Box.checked;
    only26Box.checked = false;
    only26Box.disabled = true;
  } else {
    if (only26Box.disabled) only26Box.checked = ONLY26_BEFORE_YEAR;
    only26Box.disabled = false;
  }
  const only26 = !historical && only26Box.checked;
  const ming = +$('#ming').value;
  const gen = $('#pgen').value, role = $('#prole').value;

  if (historical && !viewReady('history', '#pcount', drawRankings)) return;
  if (historical &&
      !Object.keys(D.playJs || {}).every(k => tierState('p', k) === 'ok')) {
    $('#pcount').textContent = 'Loading player history…';
    $('#pnote').textContent = 'Loading season data…';
    loadAllPlayerHistory(ok => {
      if (ok) drawPlayers();
      else $('#pnote').textContent =
        'The season ratings could not be loaded.';
    });
    return;
  }

  // Rank is a property of the player within the population the toggles define.
  let pop = D.players.filter(p => p[4] >= ming);
  if (statsOn) pop = pop.filter(p => PLAYER_STATS[String(p[8])]);
  if (boxOn) {
    pop = pop.filter(p => playerBoxScore(p[8], boxSeason, boxDivision));
  }
  if (only26) pop = pop.filter(p => p[6] === 2026);
  if (gen !== 'all') pop = pop.filter(p => p[9] === +gen);

  if (historical) {
    const y = +year;
    pop = pop.map(p => ({
      p, snap: historicalPlayer(p, y, div), role: playerRole(p, y),
    })).filter(r => r.snap);
    if (role !== 'all') pop = pop.filter(r => r.role[0] === +role);
    pop.sort((a, b) => b.snap.elo - a.snap.elo ||
      String(a.p[8]).localeCompare(String(b.p[8]), undefined, {numeric: true}));
  } else {
    // Division is a bitmask of where the player turned out, and WHICH mask
    // depends on the current-roster toggle.
    if (div !== 'all') {
      const bit = 1n << BigInt(+div);
      pop = pop.filter(p => (BigInt(only26 ? p[11] : p[10]) & bit) !== 0n);
    }
    if (role !== 'all') pop = pop.filter(p => p[13] === +role);
    pop = pop.map(p => ({p, snap: null, role: playerRole(p, null)}));
  }
  if (boxOn) {
    pop.sort((a, b) => {
      const av = playerBoxScore(a.p[8], boxSeason, boxDivision)[7];
      const bv = playerBoxScore(b.p[8], boxSeason, boxDivision)[7];
      return bv - av ||
        String(a.p[8]).localeCompare(String(b.p[8]), undefined, {numeric: true});
    });
  }

  const rankOf = new Map();
  pop.forEach((r, i) => rankOf.set(r, i + 1));
  const rows = q ? pop.filter(r => r.p[0].toLowerCase().includes(q) ||
                                   String(historical ? clubLabel(r.snap.club) : r.p[5])
                                     .toLowerCase().includes(q))
                 : pop;
  renderRows('#ptb', rows, r => {
    const p = r.p, snap = r.snap;
    const elo = snap ? snap.elo : p[1];
    const club = snap ? clubLabel(snap.club) : p[5];
    const yr = snap ? snap.season : p[6];
    const rank = rankOf.get(r);
    const rankTitle = boxOn
      ? `#${rank} of ${pop.length.toLocaleString()} players with complete G/A/B/T`
      : statsOn
        ? `#${rank} of ${pop.length.toLocaleString()} players with UFA stats`
        : snap
          ? `#${rank} of ${pop.length.toLocaleString()} players in ${year}`
          : `#${p[7]} of all ${D.totalRated.toLocaleString()} rated players`;
    const prefix = `<tr><td class="pin"><button class="pinbtn${PINNED.has(String(p[8])) ? ' on' : ''}" ` +
      `data-pinid="${p[8]}" title="${PINNED.has(String(p[8])) ? 'Remove from pinned list' : 'Pin to sidebar list'}">` +
      `&#128204;</button></td>` +
      `<td class="rk" title="${rankTitle}">${rank}</td>` +
      `<td><span class="nmlink" data-pid="${p[8]}">${esc(p[0])}</span></td>`;
    if (boxOn) {
      const box = playerBoxScore(p[8], boxSeason, boxDivision);
      const provenance = `${box[10]} complete event${box[10] === 1 ? '' : 's'}, ` +
        `${box[9]} team games, through ${box[11]}. Player appearances are unavailable.`;
      const formula = `${PLAYER_BOX_META.modelVersion || 'GABT proxy'}: ` +
        `0.5815G + 0.6926A + 0.3715B - 0.1302T. ${provenance}`;
      return prefix +
        `<td class="n">${box[2]}</td><td class="n">${box[3]}</td>` +
        `<td class="n">${box[4]}</td><td class="n">${box[5]}</td>` +
        `<td class="n">${box[6]}</td>` +
        `<td class="n" title="${esc(formula)}">${box[7].toFixed(2)}</td>` +
        `<td class="n" title="E± per team game. ${esc(provenance)}">` +
        `${box[8] == null ? '—' : box[8].toFixed(2)}</td>` +
        `<td>${roleTag(r.role[0], r.role[1], r.role[2])}</td>` +
        `<td class="n">${box[0]}</td></tr>`;
    }
    if (statsOn) {
      const stats = PLAYER_STATS[String(p[8])];
      return prefix +
        `<td class="n"><span class="ovr-pill" title="Game-style 1–99 OVR: reference midpoint 60, plus 10 per Elo standard deviation">${stats[0]}</span></td>` +
        playerStatCell(stats, 1, 10, 'THR') +
        playerStatCell(stats, 2, 11, 'POS') +
        playerStatCell(stats, 3, 12, 'OFF') +
        playerStatCell(stats, 4, 13, 'DEF') +
        `<td class="n">${stats[5]}</td><td class="n">${stats[6]}</td>` +
        `<td class="n">${stats[7]}</td><td class="n">${stats[8]}</td>` +
        `<td>${roleTag(r.role[0], r.role[1], r.role[2])}</td>` +
        `<td class="n">${stats[9]}</td></tr>`;
    }
    return prefix +
      `<td class="n">${elo.toFixed(0)}</td>` +
      (snap ? `<td class="band muted" title="Historical Elo; current uncertainty band not shown">—</td>` :
        `<td class="band ${LOOCLASS[p[12]] || ''}" title="${esc(LOOTIP[p[12]] || '')}">` +
        `[${p[2].toFixed(0)}, ${p[3].toFixed(0)}]${p[12] === 0 ? ' <span class="unsup">?</span>' : ''}</td>`) +
      `<td>${roleTag(r.role[0], r.role[1], r.role[2])}</td>` +
      `<td class="n">${p[4]}</td><td class="muted" style="font-size:13px">${esc(club)}</td>` +
      `<td class="n">${yr}</td></tr>`;
  });
  const populationLabel = boxOn ? ' players with complete G/A/B/T'
    : statsOn ? ' players with UFA stats' : ' players';
  $('#pcount').textContent = q
    ? `${rows.length.toLocaleString()} of ${pop.length.toLocaleString()} match`
    : `${pop.length.toLocaleString()}${populationLabel}`;
  if (boxOn) {
    const division = div === 'all' ? 'all divisions' : EDIVL[div];
    const through = (PLAYER_BOX_META.statsThroughBySeasonDivision || {})[
      `${boxSeason}|${boxDivision}`
    ];
    $('#pnote').textContent =
      `${boxSeason} complete USAU G/A/B/T in ${division}, through ` +
      `${through || 'the latest reported event'}. E± is the ` +
      `${PLAYER_BOX_META.modelVersion || 'versioned'} yardage-trained proxy; E±/G ` +
      `uses team games because player appearances are unavailable. Complete-event ` +
      `E± feeds Elo only after the event ends; partial-stat events are excluded.`;
  } else if (historical) {
    const division = div === 'all' ? 'all divisions' : EDIVL[div];
    $('#pnote').textContent =
      `Showing each player's Elo after their last ${year} event in ${division}. ` +
      `Historical uncertainty bands are not available.` + coverageNote(year, div);
  } else if (statsOn) {
    $('#pnote').textContent =
      `${PLAYER_STATS_META.season || 2026} cumulative UFA player statistics through ` +
      `${PLAYER_STATS_META.statsThrough || 'the latest Final'}. Game-style 1–99 ` +
      `scores anchor the OVR reference midpoint at 60 and an average role-adjusted ` +
      `attribute at 70. THR measures throwing pressure and creation; POS measures ` +
      `possession security. Earlier seasons lose half their weight each year, while ` +
      `small samples shrink toward the role average. These presentation attributes ` +
      `do not feed Elo directly; source per-game E± does. Hover one for its ` +
      `components, prior, and reliability.`;
  } else {
    $('#pnote').textContent = PLAYER_NOTE;
  }
}
$('#q').oninput = drawPlayers;
['#only26', '#ming', '#pgen', '#prole'].forEach(id => $(id).onchange = drawPlayers);
$('#pstats').addEventListener('change', () => {
  if ($('#pstats').checked) $('#pbox').checked = false;
  drawPlayers();
});
$('#pbox').addEventListener('change', () => {
  if (!$('#pbox').checked) { drawPlayers(); return; }
  $('#pstats').checked = false;
  loadBoxScores(ok => {
    if (!ok) $('#pbox').checked = false;
    drawPlayers();
  });
});
const PLAYER_NOTE = IS_GLICKO
  ? `Searching does not renumber anything — a player keeps the rank they hold in ` +
    `the current list. The toggles do change the population and therefore the rank; ` +
    `hover one to see its denominator. Ratings update after ${PERIOD_LABEL}; ` +
    `all games inside that period use its opening ratings. Bands are native 90% ` +
    `Glicko-2 intervals: rating deviation shrinks as results accumulate and ` +
    `expands during inactivity. ` +
    `Players below ${D.minGames} games are omitted because their estimates remain ` +
    `too uncertain for a useful ordered list. Ratings themselves do not decay, so ` +
    `\"2026 rosters only\" is on by default instead of mixing eras. A player carries ` +
    `one rating across every division; the division filters describe where they ` +
    `played, not separate ratings. All ${NDIV} divisions share one scale, bridged ` +
    `by the ${GENDER_NOTE}`
  : `New players start near the division average, adjusted for experienced teammates. ` +
    `Ratings can move faster when a player changes lineups. The 90% bands estimate ` +
    `uncertainty from replaying different samples of games. Players need ${D.minGames} ` +
    `games to appear here. Search preserves rank within the selected filters. ` +
    `Hover over a rank for the player's position among ${D.totalRated.toLocaleString()} ` +
    `rated players. Ratings carry across seasons. A player carries one ` +
    `rating across every division; filters describe where they played. All ` +
    `${NDIV} divisions share one scale, bridged by the ${GENDER_NOTE}`;
$('#pnote').textContent = PLAYER_NOTE;

/* ---------- drill-down: play history + rating curve ---------- */
// View data is installed on demand, independently of the first table.
let H = {events: [], teams: {}, coaches: {}, coachNames: {}, teamKey: {}};
let TK = {};      // display name -> normalized club key
let TN = {};      // normalized club key -> current display spelling
let CN = [];      // affiliation index -> normalized club key
let BSEASON = null;   // the season BR applies to (the current one)
let HEV = [];     // [date, name, season, divisionCode]
let GC = [], GST = [];
let GCIX = new Map();
let H2H = []; // sorted by club pair, then date
let GSIDE = {};   // eventIdx -> Set(club index), from the core
// eventIdx -> [field strength score, letter, champion club key]. Per event,
// so a club's history row can print the grade and a crown without any fault.
let EMETA = {};
let RBC = {};     // clubKey -> {b: roster bucket, evs: [eventIdx], has: Set}
let UFA_BY_KEY = new Map();
let HREADY = false;
let rated = new Set();
$('#ryear').insertAdjacentHTML('beforeend', D.seasons.map(y =>
  `<option value="${y}">${y}</option>`).join(''));

/* Filled by faulted buckets rather than by the core, and never reset: a
   bucket that has landed stays landed. PEOPLE/PPID GROW — each roster bucket
   carries its own slice of the name pool and mergeRosters rebases the indices
   as it appends, so a name in two buckets is simply stored twice. */
let PLAY = {};    // pid -> encoded trajectory              (tier p)
let ROST = {};    // "<clubKey>|<eventIdx>" -> people indices (tier r)
let BR = {};      // clubKey -> [event, date, people indices] (tier r)
let PEOPLE = [], PPID = [];
// Games behind each event, grouped by event index and stored once per game:
// [homeClubIx, awayClubIx, homeScore, awayScore, stageIx, homeDelta, awayDelta]
// against GC/GST. The deltas are what the game did to each CLUB's rating.
let GMS = {};     // eventIdx -> game rows                   (tier g)

function applyHistory(h) {
  Object.assign(H, h);
  rated = new Set(h.rated.map(String));
  TK = H.teamKey || {};
  TN = H.teamNames || {};
  CN = H.clubNames || [];
  BSEASON = H.bestSeason;
  HEV = H.events || [];
  GC = H.gameClubs || []; GST = H.gameStages || [];
  GCIX = new Map(GC.map((k, i) => [k, i]));
  // Who appears in an event's games. The event table marks a row expandable
  // only where the model scored games, and asking GMS for that would fault
  // every season of every panel just to draw the table.
  GSIDE = {};
  const sides = H.gameSides || {};
  for (const ev in sides) {
    const s = new Set();
    let i = 0;
    for (const d of sides[ev]) { i += d; s.add(i); }
    GSIDE[ev] = s;
  }
  EMETA = H.eventMeta || {};
  // A club's roster bucket rides on this entry rather than on a string hash
  // the emitter and the page both have to implement identically.
  RBC = {};
  const rbc = H.rostByClub || {};
  for (const ck in rbc) {
    const a = rbc[ck], evs = [];
    let i = 0;
    for (let k = 1; k < a.length; k++) { i += a[k]; evs.push(i); }
    RBC[ck] = {b: a[0], evs, has: new Set(evs)};
  }
  HREADY = true;
}

function ufaKey(row) {
  return `ufa:${row.team || String(row.id).split(':').slice(1).join(':')}`;
}
function installUfaHistory() {
  const all = D.ufa || {};
  const byKey = new Map();
  const years = Object.keys(all).sort((a, b) => +a - +b);
  for (const year of years) {
    for (const row of all[year]) {
      const ckey = ufaKey(row);
      let group = byKey.get(ckey);
      if (!group) {
        group = {rows: [], byYear: new Map()};
        byKey.set(ckey, group);
      }
      group.rows.push(row);
      group.byYear.set(+year, row);
      TK[ckey] = ckey;
      TN[ckey] = row.name;
    }
  }
  UFA_BY_KEY = byKey;
}

/* ---------- lazy tiers ---------- */
/* Four corpora sit beside the page and arrive only when something needs them:
   tournament shapes (t), player trajectories (p), club rosters (r) and the
   games behind an event row (g). All four load the same way — a classic
   <script>, because a file:// page cannot fetch() its own directory but can
   still load a script from it — and all four settle through faultTier.

   Each bucket file assigns its own key on the tier's global, so nothing
   assumes load order and two buckets in flight write different keys. */
const TIER = {
  v: {urls: 'viewJs', glob: '__USAU_VIEW__', merge: installView},
  t: {urls: 'tourneyJs', glob: '__USAU_TDET__', merge: p => Object.assign(EDET, p)},
  p: {urls: 'playJs',    glob: '__USAU_PLAY__', merge: p => Object.assign(PLAY, p)},
  r: {urls: 'rostJs',    glob: '__USAU_ROST__', merge: mergeRosters},
  g: {urls: 'gameJs',    glob: '__USAU_GAME__', merge: p => Object.assign(GMS, p)},
};
function playerBucket(pid) {
  const n = D.buckets || 1;
  return ((+pid % n) + n) % n;
}
const TSTATE = new Map();   // "<tier>/<key>" -> 'load' | 'ok' | 'fail'
const TWAIT = new Map();    // same id -> [callback], drained on settle
const TREFRESH = new Set(); // buckets already retried past the shared CDN cache
const tierState = (tier, key) => TSTATE.get(tier + '/' + key);

/* Roster buckets index their own name pool from 0, so merging one means
   appending its pool to the global arrays and rebasing every index against
   where that slice landed. Deltas are decoded here, once, rather than on
   every read. */
function mergeRosters(part) {
  const base = PEOPLE.length;
  for (const n of part.p) PEOPLE.push(n);
  for (const p of part.i) PPID.push(p);
  const abs = enc => {
    const out = [];
    let i = base;
    for (const d of enc) { i += d; out.push(i); }
    return out;
  };
  for (const rk in part.r) ROST[rk] = abs(part.r[rk]);
  for (const ck in part.b) {
    const e = part.b[ck];
    BR[ck] = [e[0], e[1], abs(e[2])];
  }
}

/* `done(ok)` fires once the bucket has settled, immediately if it already
   has. `refreshTier` owns the one allowed re-request: it uses a unique URL to
   recover when a Pages edge cached an old payload or a transient 404. */
function faultTier(tier, key, done, refresh = false) {
  const id = tier + '/' + key, st = TSTATE.get(id);
  if (st === 'ok' || st === 'fail') { done(st === 'ok'); return; }
  if (!TWAIT.has(id)) TWAIT.set(id, []);
  TWAIT.get(id).push(done);
  if (st === 'load') return;
  const spec = TIER[tier], url = ((D[spec.urls] || {})[key]);
  const finish = ok => {
    TSTATE.set(id, ok ? 'ok' : 'fail');
    (TWAIT.get(id) || []).splice(0).forEach(fn => fn(ok));
  };
  if (!url) { finish(false); return; }
  TSTATE.set(id, 'load');
  const s = document.createElement('script');
  s.src = refresh
    ? url + (url.includes('?') ? '&' : '?') + 'refresh=' + Date.now()
    : url;
  s.async = true;
  s.onload = () => {
    const bag = window[spec.glob], part = bag && bag[key];
    if (part) {
      spec.merge(part, key);
      delete bag[key];   // the live store owns it now
    }
    finish(!!part);
  };
  s.onerror = () => finish(false);
  document.head.appendChild(s);
}
function refreshTier(tier, key, done) {
  const id = tier + '/' + key;
  if (TREFRESH.has(id)) { done(false); return; }
  TREFRESH.add(id);
  TSTATE.delete(id);
  faultTier(tier, key, done, true);
}
// Per-event division tag in the drill-down table, indexed by DIVCODE. It used
// to be a 3-slot array with an `|| 'club'` fallback, which silently labelled
// every mixed and women's event as club men's the moment those divisions
// existed. Keep this the same length as DIVCODE.
const DIVTAG = ["men's", "college men's", "college men's D-III", 'mixed',
                "women's", "college women's", "college women's D-III",
                "masters men's", "masters women's", "masters mixed",
                "grand masters men's", "grand masters women's", "grand masters mixed",
                "great grand masters men's", "great grand masters women's",
                "great grand masters mixed", "Europe open", "Europe mixed",
                "Europe women's",
                'college mixed', 'high school boys', 'high school girls',
                'high school mixed', 'middle school boys', 'middle school girls',
                'middle school mixed', 'YCC U-20 boys', 'YCC U-20 girls',
                'YCC U-20 mixed', 'YCC U-17 boys', 'YCC U-17 girls',
                'YCC U-17 mixed', 'YCC U-15 boys', 'YCC U-15 girls',
                'YCC U-15 mixed', "beach men's", "beach women's", 'beach mixed',
                "beach masters men's", "beach masters women's", 'beach masters mixed',
                "beach grand masters men's", "beach grand masters women's",
                'beach grand masters mixed',
                "beach great grand masters men's", "beach great grand masters women's",
                'beach great grand masters mixed', 'beach legends mixed',
                "league men's", 'league mixed', 'UFA',
                "Canada grand masters mixed", "Canada grand masters open",
                "Canada grand masters women's", 'Canada ouvert', 'Canada féminin',
                'Canada mixte', "Canada open", "Canada women's", 'Canada mixed',
                "Canada junior open", "Canada junior women's",
                "Canada junior open regional", "Canada junior women's regional",
                "Canada masters open", "Canada masters mixed", "Canada masters women's",
                "Canada all-star game", "Canada open A", "Canada open B",
                "Canada junior open A", "Canada junior open B",
                "Canada junior women's A", "Canada junior women's B",
                "Canada advanced/intermediate", "Canada beginner/intermediate",
                "Canada advanced", "Canada intermediate", "Canada beginner",
                "Canada senior", "Canada junior", "Canada junior mixed",
                "Canada mixed masters", "Canada women's masters"];
DIVTAG[84] = 'PUL';
DIVTAG[85] = 'WUL';
/* One club's games at one event, from its own side of the net. Only the games
   the model scored are here, so an expanded event IS the Δ beside it. */
function gamesAt(ckey, evIdx) {
  const rows = GMS[evIdx], me = GCIX.get(ckey);
  if (!rows || me === undefined) return [];
  const out = [];
  for (const r of rows) {
    const home = r[0] === me;
    if (!home && r[1] !== me) continue;
    out.push({opp: GC[home ? r[1] : r[0]], mine: home ? r[2] : r[3],
              theirs: home ? r[3] : r[2], stage: GST[r[4]] || '',
              d: (home ? r[5] : r[6]) || 0});
  }
  return out;
}
/* Whether an event row is worth expanding, answered from the core index so
   that drawing a 60-row table costs no game buckets at all. */
function hasGames(ckey, evIdx) {
  const me = GCIX.get(ckey), s = GSIDE[evIdx];
  return me !== undefined && s !== undefined && s.has(me);
}
// player_id -> its row in the ranked table, so a drill-down rebuilds its own
// header instead of reading it off whichever element happened to be clicked.
const PBY = new Map();
// H.teams is keyed on the lowercased model identity; never render that raw.
const clubLabel = k => TN[k] || k;

/* ---------- pinned players: a shortlist that travels in the URL ---------- */
// Pins live in `?p=id,id,id`, independent of the hash router (which owns
// #p//#c//#t deep links) — so a shared link can carry a shortlist and,
// separately, whatever hash the recipient's own click history lands on.
// localStorage is the "come back tomorrow" copy; the query string is what a
// shared link actually carries, and it wins over localStorage on first load.
let PINNED = new Set();
const PIN_CAP = 20;
const pinsFromUrl = new URLSearchParams(location.search).get('p');
(pinsFromUrl !== null ? pinsFromUrl : (localStorage.getItem('usau-pinned') || ''))
  .split(',').map(s => s.trim()).filter(Boolean).forEach(id => {
    if (/^-?\d+$/.test(id) && PINNED.size < PIN_CAP) PINNED.add(id);
  });
function savePins() {
  const ids = [...PINNED];
  localStorage.setItem('usau-pinned', ids.join(','));
  const u = new URL(location.href);
  if (ids.length) u.searchParams.set('p', ids.join(',')); else u.searchParams.delete('p');
  history.replaceState(null, '', u.pathname + u.search + location.hash);
}
function setPinSidebarOpen(open) {
  $('#pinSidebar').classList.toggle('collapsed', !open);
  $('#pinToggle').classList.toggle('on', open);
  localStorage.setItem('usau-pinned-open', open ? '1' : '0');
}
function togglePin(id) {
  id = String(id);
  if (PINNED.has(id)) PINNED.delete(id);
  else { if (PINNED.size >= PIN_CAP || !PBY.has(id)) return; PINNED.add(id); }
  savePins();
  drawPlayers();
  renderPinSidebar();
  if (PINNED.size) setPinSidebarOpen(true);
}
function renderPinSidebar() {
  $('#pinbadge').textContent = PINNED.size;
  $('#pinlist').innerHTML = PINNED.size ? [...PINNED].map(id => {
    const p = PBY.get(id);
    return p ? `<div class="pinrow"><span class="nmlink" data-pid="${id}">${esc(p[0])}</span>` +
      `<span class="n">${p[1].toFixed(0)}</span>` +
      `<button class="unpin" data-unpin="${id}" title="Remove from list">&times;</button></div>` : '';
  }).join('') : `<p class="note" style="margin:2px 0 0">Nobody pinned yet. Click ` +
    `&#128204; beside a name in the table, or search below.</p>`;
}
$('#pinToggle').onclick = () => setPinSidebarOpen($('#pinSidebar').classList.contains('collapsed'));
$('#pinlist').addEventListener('click', e => {
  const un = e.target.closest('[data-unpin]'); if (un) { togglePin(un.dataset.unpin); return; }
  const nm = e.target.closest('[data-pid]'); if (nm) openDetail('p', nm.dataset.pid);
});
$('#pinclear').onclick = () => { PINNED.clear(); savePins(); drawPlayers(); renderPinSidebar(); };
$('#pinlink').onclick = () => {
  const b = $('#pinlink'), was = b.textContent;
  const flash = t => { b.textContent = t; setTimeout(() => { b.textContent = was; }, 1300); };
  navigator.clipboard.writeText(location.href).then(() => flash('Copied!'), () => {
    // Clipboard permission denied (older browser, non-secure context, or a
    // sandboxed embed) — select the address bar's worth of text instead of
    // failing silently, so the link can still be copied by hand.
    const r = document.createRange(); const sel = getSelection();
    const tmp = document.createElement('span'); tmp.textContent = location.href;
    tmp.style.cssText = 'position:fixed;opacity:0';
    document.body.appendChild(tmp); r.selectNodeContents(tmp);
    sel.removeAllRanges(); sel.addRange(r);
    flash('Select & copy \u2318C');
    setTimeout(() => tmp.remove(), 1400);
  });
};
// Add-another-player: a small live search inside the sidebar itself, scoped
// to name only, so a pin can be added without touching the main table's
// filters — which may currently be hiding the very player being added.
$('#pinadd').addEventListener('input', () => {
  const q = $('#pinadd').value.trim().toLowerCase();
  const out = $('#pinaddResults');
  if (!q) { out.innerHTML = ''; out.classList.remove('on'); return; }
  const hits = (D.players || []).filter(p => !PINNED.has(String(p[8])) &&
    p[0].toLowerCase().includes(q)).slice(0, 8);
  out.innerHTML = hits.length ? hits.map(p =>
    `<div class="pinhit" data-add="${p[8]}">${esc(p[0])} ` +
    `<span class="muted">${esc(p[5])}</span></div>`).join('')
    : `<div class="pinhit muted">No match</div>`;
  out.classList.add('on');
});
$('#pinaddResults').addEventListener('click', e => {
  const h = e.target.closest('[data-add]'); if (!h) return;
  togglePin(h.dataset.add);
  $('#pinadd').value = ''; $('#pinaddResults').innerHTML = ''; $('#pinaddResults').classList.remove('on');
});
document.addEventListener('click', e => {
  if (!e.target.closest('.pinaddwrap')) $('#pinaddResults').classList.remove('on');
});
renderPinSidebar();
// A pinned link should show its list on arrival without a click; a returning
// visitor's own open/closed choice is remembered instead.
setPinSidebarOpen(pinsFromUrl !== null ? PINNED.size > 0
  : localStorage.getItem('usau-pinned-open') === '1');
if (pinsFromUrl !== null && PINNED.size) {
  $('#rtype').value = 'player';
}

/* Stored delta-encoded: rebuild absolute event indices. `runs` (players only)
   is the run-length club affiliation: [startIdx, clubIdx] pairs positioned
   against THIS subject's own point list, clubIdx -1 meaning unresolved. */
function decode(entry) {
  if (!entry) return [];
  const deltas = entry[0], vals = entry[1], runs = entry[2] || [];
  const out = []; let i = 0, r = 0, club = '';
  for (let k = 0; k < deltas.length; k++) {
    i += deltas[k];
    while (r < runs.length && runs[r] === k) {
      club = runs[r + 1] >= 0 ? (CN[runs[r + 1]] || '') : '';
      r += 2;
    }
    const ev = HEV[i];
    if (!ev) continue;
    const v = vals[k];
    out.push({date: ev[0], event: ev[1], season: ev[2], div: ev[3], evIdx: i,
              elo: Array.isArray(v) ? v[0] : v,
              n: Array.isArray(v) ? v[1] : null,
              // Clubs only: [elo, rosterSize, wins, losses]. A club that
              // played no scored game at an event has a size and no record.
              w: Array.isArray(v) ? v[2] : null,
              l: Array.isArray(v) ? v[3] : null, club: club});
  }
  return out;
}

function decodeCoach(entry) {
  if (!entry) return [];
  const out = []; let eventIndex = 0;
  for (let i = 0; i < entry[0].length; i++) {
    eventIndex += entry[0][i];
    const event = HEV[eventIndex], value = entry[1][i];
    if (!event || !Array.isArray(value)) continue;
    out.push({
      date: event[0], event: event[1], season: event[2], div: event[3],
      evIdx: eventIndex, impact: value[0], results: value[1],
      games: value[2], club: value[3] || '', elo: value[0],
    });
  }
  return out;
}

const DAY = 864e5;
const asDay = s => Date.parse(s) / DAY;

/* Rating curve. x is real calendar time, so a gap in a career shows as a gap
   rather than being collapsed into an evenly-spaced sequence. */
function chart(pts) {
  if (pts.length < 2) return '<p class="muted" style="font-size:13px">' +
    'Not enough events to plot.</p>';
  const W = 700, Hh = 190, L = 44, R = 10, T = 12, B = 010 + 18;
  const xs = pts.map(p => asDay(p.date)), ys = pts.map(p => p.elo);
  const x0 = Math.min(...xs), x1 = Math.max(...xs);
  let y0 = Math.min(...ys), y1 = Math.max(...ys);
  const pad = Math.max(40, (y1 - y0) * 0.15); y0 -= pad; y1 += pad;
  const px = v => L + (W - L - R) * (x1 === x0 ? .5 : (v - x0) / (x1 - x0));
  const py = v => T + (Hh - T - B) * (1 - (v - y0) / (y1 - y0));
  let s = `<svg class="chart" viewBox="0 0 ${W} ${Hh}" preserveAspectRatio="none">`;
  // y gridlines at round numbers
  const step = (y1 - y0) > 900 ? 500 : (y1 - y0) > 350 ? 200 : 100;
  for (let g = Math.ceil(y0 / step) * step; g < y1; g += step) {
    s += `<line class="gl" x1="${L}" x2="${W - R}" y1="${py(g).toFixed(1)}" ` +
         `y2="${py(g).toFixed(1)}"/><text x="4" y="${(py(g) + 3).toFixed(1)}">${g}</text>`;
  }
  // year ticks
  const yr0 = new Date(pts[0].date).getUTCFullYear(),
        yr1 = new Date(pts[pts.length - 1].date).getUTCFullYear();
  for (let y = yr0; y <= yr1; y++) {
    const d = asDay(y + '-01-01');
    if (d < x0 || d > x1) continue;
    s += `<text x="${(px(d) - 12).toFixed(1)}" y="${Hh - 4}">${y}</text>`;
  }
  s += `<polyline class="ln" points="${pts.map((p,i) =>
        px(xs[i]).toFixed(1) + ',' + py(p.elo).toFixed(1)).join(' ')}"/>`;
  pts.forEach((p, i) => {
    s += `<circle class="dot" cx="${px(xs[i]).toFixed(1)}" cy="${py(p.elo).toFixed(1)}" r="2.6"/>`;
    s += `<circle class="hit" cx="${px(xs[i]).toFixed(1)}" cy="${py(p.elo).toFixed(1)}" r="9" ` +
         `data-tip="${esc(p.date + '  ' + p.elo + '  ' + p.event)}"/>`;
  });
  return s + '</svg>';
}

function histTable(pts, isTeam, ckey) {
  const rows = pts.slice().reverse().map((p, i, arr) => {
    const nxt = arr[i + 1];
    const d = nxt ? p.elo - nxt.elo : null;
    const dl = d === null ? '' :
      `<span class="${d >= 0 ? 'up' : 'dn'}">${d >= 0 ? '+' : ''}${d}</span>`;
    let mid;
    if (isTeam) {
      const rk = ckey + '|' + p.evIdx;
      mid = RBC[ckey] && RBC[ckey].has.has(p.evIdx)
        ? `<td class="n"><span class="nmlink" data-roster="${esc(rk)}">` +
          `${p.n ?? ''}</span></td>`
        : `<td class="n">${p.n ?? ''}</td>`;
    } else {
      mid = `<td class="tm">` + (p.club
        ? `<span class="nmlink" data-club="${esc(p.club)}">` +
          `${esc(clubLabel(p.club))}</span>`
        : `<span class="muted">—</span>`) + `</td>`;
    }
    // The event opens onto its games — a club's own, a player's through the
    // club they turned out for. A player whose event-team never resolved to a
    // club identity has nothing to open, and neither does an event whose games
    // the model dropped.
    const gk = isTeam ? ckey : p.club;
    const ev = gk && hasGames(gk, p.evIdx)
      ? `<span class="disc" data-games="${esc(gk + '|' + p.evIdx)}" ` +
        `data-kind="${isTeam ? 'c' : 'p'}" data-d="${d === null ? '' : d}">` +
        `${esc(p.event)}</span>`
      : esc(p.event);
    // A club's row says how the weekend actually went before it says what it
    // did to the rating: the record, a crown where they won the thing, and
    // how hard the field was. A player's row keeps the club column instead —
    // the record there would be the club's, not theirs.
    const meta = EMETA[p.evIdx] || [];
    const won = isTeam && meta[2] && meta[2] === ckey;
    const res = !isTeam ? ''
      : `<td class="n">` + (p.w === null || p.w === undefined
          ? `<span class="muted">\u2014</span>`
          : `${won ? '<span class="crown">\u25b2</span> ' : ''}${p.w}\u2013${p.l}`) +
        `</td>`;
    const fs = !isTeam ? '' : `<td class="n">${strChip(p.div, meta[0], meta[1])}</td>`;
    return `<tr><td class="d">${p.date}</td>` +
           `<td>${ev}<span class="muted" style="font-size:11.5px">` +
           ` ${DIVTAG[p.div] || DIVTAG[0]}</span></td>` + res + fs + mid +
           `<td class="r">${p.elo}</td><td class="dl">${dl}</td></tr>`;
  }).join('');
  return `<table class="hist"><thead><tr><th>Date</th><th>Event</th>` +
         (isTeam ? '<th class="n">Result</th><th class="n">Field</th>' +
                   '<th class="n">Roster</th>' : '<th>Team</th>') +
         `<th class="n">Elo after</th><th class="n">Δ</th></tr></thead>` +
         `<tbody>${rows}</tbody></table>`;
}

function coachHistTable(points) {
  const rows = points.slice().reverse().map(point =>
    `<tr><td class="d">${point.date}</td><td>${esc(point.event)} ` +
    `<span class="muted" style="font-size:11.5px">${DIVTAG[point.div] || DIVTAG[0]}</span></td>` +
    `<td>${point.club ? `<span class="nmlink" data-club="${esc(point.club)}">` +
      `${esc(clubLabel(point.club))}</span>` : '—'}</td>` +
    `<td class="n">${point.impact}</td><td class="n">${point.results}</td>` +
    `<td class="n">${point.games}</td></tr>`).join('');
  return `<table class="hist"><thead><tr><th>Date</th><th>Event</th><th>Team</th>` +
    `<th class="n">Impact</th><th class="n">Results</th><th class="n">G</th>` +
    `</tr></thead><tbody>${rows}</tbody></table>`;
}

/* The games behind one event, in the order the model replayed them, each with
   what it did to the CLUB's rating.

   Those game moves rarely add up to the Δ on the row, and the gap is the
   interesting part: a club's rating is the softmax mean of whoever took the
   field, so between two events it also moves because a different squad showed
   up (and because those players played elsewhere in between). Truck Stop's
   U.S. Open row reads +248 off +53 of actual results — the other +195 is the
   A-squad replacing the B-squad that went 2-4 at Pro Elite Challenge East.
   A club panel therefore splits the row into both parts rather than showing a
   total that looks wrong.

   In a player panel the moves are still the club's: the engine amplifies each
   game's delta by where a player sits in their provisional window, so their
   share of the same game differs from their teammates' and the row's Δ is
   their own. */
function gamesPane(ckey, evIdx, rowDelta, kind) {
  const gs = gamesAt(ckey, evIdx);
  const w = gs.filter(g => g.mine > g.theirs).length;
  const tot = gs.reduce((s, g) => s + g.d, 0);
  const sgn = v => (v >= 0 ? '+' : '') + v;
  const swing = v => v === 0
    ? `<span class="muted">0</span>`
    : `<span class="${v > 0 ? 'up' : 'dn'}">${sgn(v)}</span>`;
  const body = gs.map(g => {
    const won = g.mine > g.theirs;
    const opp = H.teams[g.opp]
      ? `<span class="nmlink" data-club="${esc(g.opp)}">` +
        `${esc(clubLabel(g.opp))}</span>`
      : esc(clubLabel(g.opp));
    return `<tr><td class="st">${esc(g.stage)}</td><td>${opp}</td>` +
           `<td class="wl ${won ? 'up' : 'dn'}">${won ? 'W' : 'L'}</td>` +
           `<td class="sc">${g.mine}–${g.theirs}</td>` +
           `<td class="dl">${swing(g.d)}</td></tr>`;
  }).join('');
  const rest = rowDelta === null ? 0 : rowDelta - tot;
  const head = `${esc(clubLabel(ckey))} · ${gs.length} game` +
    `${gs.length === 1 ? '' : 's'} · ${w}-${gs.length - w} · ` +
    (kind === 'c'
      ? (IS_GLICKO ? `${swing(tot)} event result update`
                   : `${swing(tot)} from results`) +
        (Math.abs(rest) >= 1 ? ` · ${swing(rest)} from a changed roster` : '')
      : `club ${swing(tot)}`);
  return `<p class="gsum">${head}</p>` +
         `<table class="gtbl"><tbody>${body}</tbody></table>`;
}

/* The games are the one thing an event row does NOT already have: the table
   knew the row was expandable from the core index, but the scores behind it
   live in that season's bucket. Open the row first, fill it when the bucket
   lands — the click is answered either way. */
function toggleGames(el) {
  const tr = el.closest('tr'), nx = tr.nextElementSibling;
  if (nx && nx.classList.contains('gms')) {
    nx.remove(); tr.classList.remove('open'); return;
  }
  // lastIndexOf, because a club key is free to contain the separator.
  const rk = el.dataset.games, c = rk.lastIndexOf('|');
  const ckey = rk.slice(0, c), evIdx = +rk.slice(c + 1);
  const d = el.dataset.d === '' ? null : +el.dataset.d;
  const kind = el.dataset.kind;
  const row = document.createElement('tr');
  row.className = 'gms';
  row.innerHTML = `<td colspan="5"><p class="gsum muted">Loading games\u2026</p></td>`;
  tr.after(row);
  tr.classList.add('open');
  faultTier('g', HEV[evIdx][2], ok => {
    if (!row.isConnected) return;
    row.innerHTML = `<td colspan="5">` + (ok
      ? gamesPane(ckey, evIdx, d, kind)
      : `<p class="gsum muted">The games behind this event could not be ` +
        `loaded.</p>`) + `</td>`;
  });
}

/* Roster people indices arrive absolute: mergeRosters decodes the bucket's
   deltas and rebases them as it appends the bucket's names to the pool. */
function rosterOf(rk) { return ROST[rk] || []; }
/* Names as links, or plain text for anyone below the trajectory floor: they
   were on the roster and are not dropped, there is just nothing to open. The
   floor is the ranked table's own — every rated trajectory belongs to a
   player with MIN_GAMES behind them, so PBY and the trajectory corpus hold
   exactly the same people, and PBY is the copy already in the page. */
function nameList(ids) {
  return ids.map(i => rated.has(PPID[i])
    ? `<span class="nmlink" data-pid="${esc(PPID[i])}">${esc(PEOPLE[i])}</span>`
    : `<span class="muted">${esc(PEOPLE[i])}</span>`).join(', ');
}

/* Most recent season first, and most recent event first inside it. Which
   events a club has a roster for comes from the core index, so the tabs are
   drawable before the club's roster bucket has landed. */
function rosterSeasons(ckey) {
  const rb = RBC[ckey];
  if (!rb) return [];
  const by = new Map();
  for (const ei of rb.evs) {
    const ev = HEV[ei];
    if (!ev) continue;
    if (!by.has(ev[2])) by.set(ev[2], []);
    by.get(ev[2]).push(ei);
  }
  return [...by.entries()].sort((a, b) => b[0] - a[0]).map(e => ({
    season: e[0],
    eis: e[1].sort((a, b) => (HEV[b][0] || '').localeCompare(HEV[a][0] || ''))}));
}
function rosterDivision(grp) {
  const selected = $('#rdiv').value;
  const actual = new Set(grp.eis.map(ei => HEV[ei] && HEV[ei][3])
    .filter(d => d !== undefined));
  if (selected !== 'all' && (!actual.size || actual.has(+selected))) {
    return selected;
  }
  return actual.size === 1 ? String([...actual][0]) : 'all';
}

function loadRosterRatings(ckey, season, ids) {
  const keys = new Set();
  for (const i of ids) {
    const pid = String(PPID[i]);
    if (!rated.has(pid) || Object.prototype.hasOwnProperty.call(PLAY, pid)) continue;
    const key = playerBucket(pid);
    const st = tierState('p', key);
    if (st !== 'ok' && st !== 'fail') keys.add(key);
  }
  if (!keys.size) return;
  let left = keys.size;
  const settled = () => {
    if (--left) return;
    const activeClub = cur && cur.kind === 'c' ? (TK[cur.key] || cur.key) : null;
    const sec = $('#dbody .rsec'), tab = sec && sec.querySelector('.rtab.on');
    if (activeClub !== ckey || !sec || !tab || +tab.dataset.season !== season) return;
    const pane = sec.querySelector('#rpane');
    pane.innerHTML = rosterPane(ckey, season);
    pane.dataset.season = season;
  };
  keys.forEach(key => faultTier('p', key, settled));
}

function rosterPlayerRating(pid, season, div) {
  pid = String(pid);
  if (!rated.has(pid)) return {elo: null, loading: false};
  if (!Object.prototype.hasOwnProperty.call(PLAY, pid)) {
    const st = tierState('p', playerBucket(pid));
    return {elo: null, loading: st !== 'ok' && st !== 'fail'};
  }
  const point = playerYearMap(pid).get(
    div === 'all' ? String(season) : `${season}|${div}`);
  return {elo: point ? point.elo : null, loading: false};
}

/* ONE roster per season. For past seasons that is the union of every played
   event's listed squad. For the CURRENT season it is the best full-strength
   roster reported by the source — the same squad team_elo_best.csv rates the
   club off — which may be registered for an event not yet played; the Ev
   column then says how many of the season's played events each person was
   actually listed for, 0 meaning registered only. */
function ufaRosterPane(ckey, season) {
  const group = UFA_BY_KEY.get(ckey);
  const row = group && group.byYear.get(+season);
  if (!row) return '';
  const roster = (row.roster || []).slice().sort((a, b) =>
    (a.elo === null) - (b.elo === null) ||
    (b.elo || 0) - (a.elo || 0) ||
    a.name.localeCompare(b.name));
  const body = roster.map((player, i) =>
    `<tr><td class="rk">${i + 1}</td><td>` +
    (player.pid && rated.has(player.pid)
      ? `<span class="nmlink" data-pid="${esc(player.pid)}">${esc(player.name)}</span>`
      : `<span class="muted">${esc(player.name)}</span>`) +
    `</td><td>${roleTag(ROLECODE[player.role] || 0,
                         Math.round(100 * (player.roleConfidence || 0)),
                         'UFA season stats')}</td>` +
    `<td class="n">${player.elo === null ? '—' : player.elo.toFixed(0)}</td>` +
    `</tr>`).join('');
  return `<p class="rsum">${roster.length} listed players · ${row.rated} linked ` +
    `players. Team Elo comes from game results; these are current linked player ` +
    `ratings for the ${season} UFA roster.</p>` +
    `<table class="hist"><thead><tr><th class="n">#</th><th>Player</th>` +
    `<th>Role</th><th class="n">Elo</th></tr></thead><tbody>${body}</tbody></table>`;
}
function rosterPane(ckey, season) {
  if (UFA_BY_KEY.has(ckey)) return ufaRosterPane(ckey, season);
  const grp = rosterSeasons(ckey).find(g => g.season === season) || {eis: []};
  const forecast = grp.eis.some(i => D.forecastDivs.includes(HEV[i][3]));
  const br = season === BSEASON && !forecast ? BR[ckey] : null;
  const seen = new Map();
  grp.eis.forEach(ei => rosterOf(ckey + '|' + ei).forEach(
    i => seen.set(i, (seen.get(i) || 0) + 1)));
  const ids = br ? br[2] : [...seen.keys()];
  if (!ids.length) return '';
  const div = rosterDivision(grp);
  loadRosterRatings(ckey, season, ids);
  const rows = ids.map(i => {
    const pid = String(PPID[i]);
    const rating = rosterPlayerRating(pid, season, div);
    return {pid, name: PEOPLE[i], ev: seen.get(i) || 0,
            elo: rating.elo, loading: rating.loading, linked: rated.has(pid)};
  });
  // Strongest for THIS season first. Missing trajectories go last
  // alphabetically rather than inheriting a current rating or becoming zero.
  rows.sort((a, b) => {
    if ((a.elo === null) !== (b.elo === null)) return a.elo === null ? 1 : -1;
    if (a.elo !== null && a.elo !== b.elo) return b.elo - a.elo;
    return a.name.localeCompare(b.name) || a.pid.localeCompare(b.pid);
  });
  const body = rows.map((r, i) =>
    `<tr><td class="rk">${i + 1}</td><td>` +
    (r.linked
      ? `<span class="nmlink" data-pid="${esc(r.pid)}">${esc(r.name)}</span>`
      : `<span class="muted">${esc(r.name)}</span>`) +
    `</td><td class="n" title="Elo after this player’s last ` +
    `${div === 'all' ? 'event' : EDIVL[div] + ' event'}">` +
    `${r.loading ? '…' : r.elo === null ? '—' : r.elo.toFixed(0)}</td>` +
    `<td class="n">${r.ev}</td></tr>`).join('');
  const rosterSource = ckey.startsWith('euf:') ? 'EUCS Ranking' : 'USAU';
  const sum = br
    ? `${rows.length} players — best full-strength roster reported by ` +
      `${rosterSource}, registered for ${esc(br[0])} (${br[1]}). This is the ` +
      `squad the "best" club table rates off; Ev counts the ${grp.eis.length} ` +
      `played event${grp.eis.length === 1 ? '' : 's'} this season, 0 meaning ` +
      `registered but not yet played with.`
    : `${rows.length} players · ${grp.eis.length} event` +
      `${grp.eis.length === 1 ? '' : 's'}: ` +
      grp.eis.map(ei => esc(HEV[ei][1])).join(', ');
  const scope = div === 'all' ? season : `${season} ${EDIVL[div]}`;
  return `<p class="rsum">${sum} Elo is after each player's last ` +
    `${esc(scope)} event.</p>` +
    `<table class="hist"><thead><tr><th class="n">#</th><th>Player</th>` +
    `<th class="n">Elo</th><th class="n" title="Played events listed for, of ` +
    `${grp.eis.length} this season">Ev</th></tr></thead>` +
    `<tbody>${body}</tbody></table>`;
}
function rosterSection(ckey) {
  const groups = rosterSeasons(ckey);
  // A club whose only current-season listing is an upcoming registration has
  // no played roster yet — the best roster alone justifies the season tab.
  if (BR[ckey] && !groups.some(g => g.season === BSEASON))
    groups.unshift({season: BSEASON, eis: []});
  if (!groups.length) return '';
  const requested = $('#ryear').value;
  const matched = requested !== 'all' && groups.some(g => g.season === +requested);
  const selected = matched ? +requested : groups[0].season;
  return `<details class="rsec" data-ck="${esc(ckey)}"${matched ? ' open' : ''}>` +
    `<summary>Rosters by season</summary><div class="rtabs">` + groups.map(g =>
      `<button class="rtab${g.season === selected ? ' on' : ''}" ` +
      `data-season="${g.season}">${g.season}</button>`).join('') +
    `</div><div id="rpane" data-season="${selected}">` +
    (matched ? rosterPane(ckey, selected) : '') + `</div></details>`;
}

function toggleRoster(el) {
  const tr = el.closest('tr'), nx = tr.nextElementSibling;
  if (nx && nx.classList.contains('rost')) { nx.remove(); return; }
  const ids = rosterOf(el.dataset.roster);
  // toggleRoster reuses nameList, so the plain-text floor rule is stated once.
  const html = nameList(ids);
  const row = document.createElement('tr');
  row.className = 'rost';
  row.innerHTML = `<td colspan="5">${ids.length} listed — ${html}</td>`;
  tr.after(row);
}

// Where the panel has been, so a roster/affiliation hop can be walked back.
let navStack = [], cur = null;

/* Self-resolving: the caller supplies only the identity, because roster links
   and history-table links have no name/elo/rank to read off.

   Everything below the header comes out of a sidecar — the core, then the one
   bucket holding this subject — so if either is still in flight the panel
   opens on a waiting state and re-renders itself the moment it lands. Opening
   regardless, rather than swallowing the click, is what keeps a deep link
   honest while the corpus is on its way. */


/* The bucket a panel cannot be drawn without: a player's trajectory, or a
   club's rosters. A club with no roster on record anywhere — 14 of them —
   has no entry in the core index and so needs nothing faulted. */
function detailDep(kind, key) {
  if (kind === 'p') return ['p', playerBucket(key)];
  if (kind === 'h') return null;
  const ckey = TK[key] || key;
  if (UFA_BY_KEY.has(ckey)) return null;
  const rb = RBC[ckey];
  return rb ? ['r', rb.b] : null;
}

function openDetail(kind, key, opts) {
  opts = opts || {};
  const needed = ['history'];
  if (kind === 'p') needed.push('players');
  if (kind === 'h') needed.push('coaches', 'staff');
  if (kind === 'c' && key.startsWith('ufa:')) needed.push('ufa');
  const missing = needed.filter(k => tierState('v', k) !== 'ok');
  const dep = !missing.length ? detailDep(kind, key) : null;
  const st = dep ? tierState(dep[0], dep[1]) : 'ok';
  if (missing.length || st !== 'ok') {
    // A player row knows its own name from the ranked table. A club key is
    // only spellable once the core has landed with the naming tables; before
    // that the key itself is all there is.
    const title = kind === 'p'
      ? ((PBY.get(String(key)) || [key])[0])
      : kind === 'h'
        ? ((D.coaches || []).find(row => row[1] === key) || [key])[0]
        : (HREADY ? clubLabel(TK[key] || key) : key);
    const dead = missing.some(k => tierState('v', k) === 'fail') || st === 'fail';
    $('#dbody').innerHTML = `<h2>${esc(title)}</h2>` +
      `<p class="note">` + (dead
        ? `The history behind this panel could not be loaded. Rankings, ` +
          `Tournaments do not need it and are unaffected.`
        : `Loading rating histories\u2026 this panel will fill in by itself.`) +
      `</p>`;
    cur = {kind, key};
    $('#detail').classList.add('on'); $('#scrim').classList.add('on');
    if (!dead && missing.length) {
      let remaining = missing.length;
      for (const k of missing) faultTier('v', k, () => {
        if (--remaining === 0 && cur?.kind === kind && cur.key === key)
          openDetail(kind, key, opts);
      });
    }
    // Re-open only if the panel is still the one that asked. Clicking through
    // three names while a bucket is in flight redraws the last, not all three.
    if (!dead && dep) faultTier(dep[0], dep[1], () => {
      if (cur && cur.kind === kind && cur.key === key) openDetail(kind, key, opts);
    });
    return;
  }
  let ckey = key, title, parts = [];
  if (kind === 'p') {
    const row = PBY.get(String(key));
    if (row) {
      title = row[0];
      parts.push(`Elo <b>${row[1].toFixed(0)}</b>`, `${row[4]} games`,
                 `#${row[7]} of ${D.totalRated.toLocaleString()} rated`);
      const role = playerRole(row, row[6]);
      parts.push(roleTag(role[0], role[1], role[2]));
    } else {
      // Every rated trajectory belongs to a player in the ranked table, so
      // this is a hand-typed pid rather than anything the page ever linked.
      title = 'Player ' + key;
    }
  } else if (kind === 'h') {
    const row = (D.coaches || []).find(item => item[1] === key);
    title = (H.coachNames || {})[key] || (row ? row[0] : key);
    if (row) {
      parts.push(`impact Elo <b>${row[2].toFixed(0)}</b>`,
                 `results Elo <b>${row[3].toFixed(0)}</b>`,
                 `${row[4]} covered games`, `${row[5]} teams`);
    }
  } else {
    ckey = TK[key] || key;
    title = clubLabel(ckey);
    if (UFA_BY_KEY.has(ckey) && ($('#ryear').value !== 'all' ||
        !D.clubs.completed.some(r => r[6] === ckey && r[7]))) {
      const group = UFA_BY_KEY.get(ckey);
      const row = group.rows[group.rows.length - 1];
      parts.push(`Elo <b>${row.rating === null ? '—' : row.rating.toFixed(0)}</b>`,
                 `roster ${row.roster.length}`,
                 `${row.wins}–${row.losses} in ${row.year}`);
    } else {
      // Prefer the selected division when one program plays both open and D-III events.
      const tbl = D.clubs[$('#basis').value] || [];
      const row = tbl.find(r => r[6] === ckey && r[5] === +$('#rdiv').value)
        || tbl.find(r => r[6] === ckey);
      if (row) {
        const n = tbl.filter(r => r[5] === row[5]).length;
        parts.push(`${row[7] ? 'Current strength' : 'Elo'} <b>${row[2].toFixed(0)}</b>`,
                   row[7] ? `last played ${esc(row[7])} · ${esc(row[9])}` : `roster ${row[3]}`,
                   `#${row[0]} of ${n} ${DIVLABEL[row[5]]} clubs`);
      }
    }
  }
  const pts = kind === 'h'
    ? decodeCoach((H.coaches || {})[key])
    : decode(kind === 'p' ? PLAY[key] : H.teams[ckey]);
  const peak = pts.length ? Math.max(...pts.map(p => p.elo)) : null;
  const peakAt = pts.find(p => p.elo === peak);
  if (peak !== null) parts.push(
    `${kind === 'c' && !UFA_BY_KEY.has(ckey) ? 'Historical roster peak' : 'peak'} <b>${peak}</b> after ${esc(peakAt.event)} (${peakAt.date})`);
  const pinHead = kind === 'p'
    ? `<button class="act dpin${PINNED.has(String(key)) ? ' on' : ''}" data-pinid="${esc(String(key))}">` +
      `${PINNED.has(String(key)) ? '\u{1F4CC} Pinned' : '\u{1F4CC} Pin'}</button>`
    : '';
  $('#dbody').innerHTML =
    `<div class="dhead"><h2>${esc(title)}</h2>${pinHead}</div>` +
    `<div class="meta">${parts.join(' · ')}</div>` + chart(pts) +
    `<p class="note" style="margin:0 0 14px">` +
    (kind === 'h'
      ? `Each point is both coach ratings after that event. Impact accounts for ` +
        `pre-game roster Elo; results Elo does not. ${pts.length} event` +
        `${pts.length === 1 ? '' : 's'} on record`
      : kind === 'c' && UFA_BY_KEY.has(ckey)
        ? `Each point is the rating after one UFA game. ${pts.length} games on record; ` +
          `click one in the table for its score`
        : kind === 'c' && pts.some(p => D.forecastDivs.includes(p.div))
        ? 'The chart shows roster Elo after each event. Current strength also accounts for opponent-adjusted results. Open an event for scores.'
        : `Each point is the rating after that event — a weekend tournament is one ` +
          `step, not one point per game. ${pts.length} event${pts.length === 1 ? '' : 's'} ` +
          `on record; click one in the table for the games behind it`) +
    (kind === 'p'
      ? (IS_GLICKO
        ? ', which are the games of the club they turned out for. Glicko-2 updates ' +
          `after ${PERIOD_LABEL}; each game line gets an equal share of its period’s ` +
          'club move, while the Δ on the event row is the player’s own'
        : ', which are the games of the club they turned out for. The per-game move ' +
          'shown there is the club’s; provisional players can move by a different ' +
          'amount, so the Δ on the event row is their own')
      : '') + `.</p>` +
    (kind === 'c' ? rosterSection(ckey) : '') +
    (pts.length
      ? (kind === 'h' ? coachHistTable(pts) : histTable(pts, kind === 'c', ckey))
      : '');
  if (opts.push !== false) {
    const top = navStack[navStack.length - 1];
    if (!top || top.kind !== kind || top.key !== key) navStack.push({kind, key});
  }
  cur = {kind, key};
  $('#dback').classList.toggle('on', navStack.length > 1);
  const h = '#' + kind + '/' + encodeURIComponent(key);
  if (location.hash !== h) location.hash = h;
  $('#detail').classList.add('on'); $('#scrim').classList.add('on');
}
$('#dback').onclick = () => {
  if (navStack.length < 2) return;
  navStack.pop();
  const t = navStack[navStack.length - 1];
  openDetail(t.kind, t.key, {push: false});
};
/* `silent` is for the router, which is already acting on the hash it wants.
   Otherwise closing returns to whatever the panel was opened ON TOP OF: a
   tournament view stays put rather than being torn down with the panel that
   a team name inside it opened. */
function closeDetail(silent) {
  const was = cur;
  $('#detail').classList.remove('on'); $('#scrim').classList.remove('on');
  $('#tip').classList.remove('on'); $('#dback').classList.remove('on');
  navStack = []; cur = null;
  if (silent === true || !was || !location.hash) return;
  const back = curEvent !== null ? tournamentHash(EVS[curEvent][0]) : '#';
  if (location.hash !== back) location.hash = back;
}
$('#dclose').onclick = () => closeDetail();
$('#scrim').onclick = () => closeDetail();
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeDetail(); });

$('#detail').addEventListener('click', e => {
  const pin = e.target.closest('[data-pinid]');
  if (!pin) return;
  togglePin(pin.dataset.pinid);
  const on = PINNED.has(pin.dataset.pinid);
  pin.classList.toggle('on', on);
  pin.textContent = on ? '\u{1F4CC} Pinned' : '\u{1F4CC} Pin';
});
$('#detail').addEventListener('mousemove', e => {
  const h = e.target.closest('[data-tip]'); const tip = $('#tip');
  if (!h) { tip.classList.remove('on'); return; }
  tip.textContent = h.dataset.tip;
  tip.style.left = (e.clientX + 14) + 'px';
  tip.style.top = (e.clientY - 26) + 'px';
  tip.classList.add('on');
});

$('#ptb').addEventListener('click', e => {
  const pin = e.target.closest('[data-pinid]'); if (pin) { togglePin(pin.dataset.pinid); return; }
  const el = e.target.closest('[data-pid]'); if (el) openDetail('p', el.dataset.pid);
});
$('#ctb').addEventListener('click', e => {
  const el = e.target.closest('[data-club]'); if (el) openDetail('c', el.dataset.club);
});
$('#coachTb').addEventListener('click', event => {
  const coach = event.target.closest('[data-coach]');
  if (coach) openDetail('h', coach.dataset.coach);
});
$('#ufatb').addEventListener('click', e => {
  const el = e.target.closest('[data-club]');
  if (el) openDetail('c', el.dataset.club);
});
/* Every link and disclosure inside the panel: roster-size cells, event rows,
   affiliation cells, and the people inside an expanded roster. */
$('#dbody').addEventListener('click', e => {
  const coach = e.target.closest('[data-coach]');
  if (coach) { openDetail('h', coach.dataset.coach); return; }
  const tb = e.target.closest('.rtab');
  if (tb) {
    const sec = tb.closest('.rsec');
    sec.querySelectorAll('.rtab').forEach(x => x.classList.toggle('on', x === tb));
    const pane = sec.querySelector('#rpane');
    pane.dataset.season = tb.dataset.season;
    pane.innerHTML = rosterPane(sec.dataset.ck, +tb.dataset.season);
    return;
  }
  const summary = e.target.closest('.rsec > summary');
  if (summary) {
    const sec = summary.closest('.rsec');
    setTimeout(() => {
      const pane = sec.querySelector('#rpane');
      if (sec.open && !pane.innerHTML) {
        pane.innerHTML = rosterPane(sec.dataset.ck, +pane.dataset.season);
      }
    }, 0);
    return;
  }
  const g = e.target.closest('[data-games]');
  if (g) { toggleGames(g); return; }
  const r = e.target.closest('[data-roster]');
  if (r) { toggleRoster(r); return; }
  const p = e.target.closest('[data-pid]');
  if (p) { openDetail('p', p.dataset.pid); return; }
  const c = e.target.closest('[data-club]');
  if (c) openDetail('c', c.dataset.club);
});

/* ---------- tournaments: recovered pools and brackets ---------- */
/* Everything USAU does not publish about an event's shape is recovered in
   analysis/tournaments.py — pools as cliques in the co-play graph, bracket
   rounds from the stage label with the feeders wired from the results. This
   half only draws it. Games are encoded against the event's own field:
   [homeLocal, awayLocal, homeScore, awayScore, dateIndex]. */
const TV = D.tourneys || {teams: [], series: [], events: [], rounds: [],
                          tiers: []};
let EVS = [], ESER = [], ETM = [];
/* Event index -> shape, faulted one SEASON at a time through faultTier.
   Nothing in the list needs it: the champion column reads a global team index
   off the event row precisely so that 400 rendered rows pull no games. */
const EDET = {};
const EVBYID = new Map();
const tournamentHash = eid => '#t/' + encodeURIComponent(String(eid));
const EDIVL = ["Club Men's", "College Men's", "College Men's D-III",
               'Club Mixed', "Club Women's",
               "College Women's", "College Women's D-III",
               "Masters Men's", "Masters Women's", "Masters Mixed",
               "Grand Masters Men's", "Grand Masters Women's", "Grand Masters Mixed",
               "Great Grand Masters Men's", "Great Grand Masters Women's",
               "Great Grand Masters Mixed", "Europe Open", "Europe Mixed",
               "Europe Women's",
               'College Mixed', 'High School Boys', 'High School Girls',
               'High School Mixed', 'Middle School Boys', 'Middle School Girls',
               'Middle School Mixed', 'YCC U-20 Boys', 'YCC U-20 Girls',
               'YCC U-20 Mixed', 'YCC U-17 Boys', 'YCC U-17 Girls',
               'YCC U-17 Mixed', 'YCC U-15 Boys', 'YCC U-15 Girls',
               'YCC U-15 Mixed', "Beach Men's", "Beach Women's", 'Beach Mixed',
               "Beach Masters Men's", "Beach Masters Women's", 'Beach Masters Mixed',
               "Beach Grand Masters Men's", "Beach Grand Masters Women's",
               'Beach Grand Masters Mixed',
               "Beach Great Grand Masters Men's", "Beach Great Grand Masters Women's",
               'Beach Great Grand Masters Mixed', 'Beach Legends Mixed',
               "League Men's", 'League Mixed', 'UFA'];
EDIVL.push(...DIVTAG.slice(EDIVL.length));

/* Event geography is only city/state in the upstream record. Translate the
   venue state through USA Ultimate's division-specific region boundaries;
   college and club do not use the same map. This is a venue region, not a
   claim that every team in an invitational belongs to that region. */
function regionIndex(groups) {
  const out = {};
  groups.forEach(([region, states]) =>
    states.split(' ').forEach(state => { out[state] = region; }));
  return out;
}
const COLLEGE_DIVS = new Set([1, 2, 5, 6]);
const COLLEGE_REGIONS = regionIndex([
  ['Atlantic Coast', 'DC DE MD NC SC VA'],
  ['Great Lakes', 'IL IN KY MI'],
  ['Metro East', 'CT NJ NY'],
  ['New England', 'MA ME NH RI VT'],
  ['North Central', 'IA MN ND NE SD WI'],
  ['Northwest', 'AK ID MT OR UT WA'],
  ['Ohio Valley', 'OH PA WV'],
  ['South Central', 'AR CO KS MO OK TX WY'],
  ['Southeast', 'AL FL GA LA MS TN'],
  ['Southwest', 'AZ CA HI NM NV'],
]);
const CLUB_REGIONS = regionIndex([
  ['Great Lakes', 'IL IN KY MI OH'],
  ['Mid-Atlantic', 'DC DE MD NJ PA VA WV'],
  ['North Central', 'IA KS MN MO ND NE SD WI'],
  ['Northeast', 'CT MA ME NH NY RI VT'],
  ['Northwest', 'AK ID MT OR UT WA'],
  ['South Central', 'AR CO NM OK TX WY'],
  ['Southeast', 'AL FL GA LA MS NC SC TN'],
  ['Southwest', 'AZ CA HI NV'],
]);
function eventGeo(e) {
  const match = /(?:^|,\s*)([A-Z]{2})$/.exec(e[6] || '');
  const state = match ? match[1] : '';
  const regions = COLLEGE_DIVS.has(e[3]) ? COLLEGE_REGIONS : CLUB_REGIONS;
  return [regions[state] || 'Unknown region', state];
}
const EVENT_GEO = new Map();
/* Rankings and Trends include the European divisions. Tournaments are backed
   by the USAU event corpus and therefore use the narrower eventDivs set. */
const DIVS_PRESENT = new Set(D.divs || EDIVL.map((_, i) => i));
const EVENT_DIVS_PRESENT = new Set(D.eventDivs || D.divs || []);
function divisionOptions(present) {
  return '<option value="all">All divisions</option>' +
    EDIVL.map((label, i) => [label, i])
      .filter(([, i]) => present.has(i))
      .map(([label, i]) => `<option value="${i}">${esc(label)}</option>`).join('');
}
['#rdiv', '#tdiv'].forEach(sel => {
  $(sel).innerHTML = divisionOptions(DIVS_PRESENT);
});
$('#ediv').innerHTML = divisionOptions(EVENT_DIVS_PRESENT);

// Field strength, appended to each event row by site.py: [11] score, [12]
// tier letter. Scored in analysis/field_strength.py against the division's
// OWN season, so an S in club women's means what an S means in college.
const STRNOTE = TV.strengthNotes || {};
// division -> [[score, letter], ...], high to low. Not the same ladder in
// every division: see analysis/field_strength.py.
const STRCUT = TV.strengthCuts || {};
// A bracket's key is the placing it decides; 'champ' is the title.
const BRLABEL = {champ: 'Championship bracket', gtg: 'Game to go'};
const brLabel = k => BRLABEL[k] ||
  (/^\d+(st|nd|rd|th)$/.test(k) ? k + ' place bracket'
                                : k.charAt(0).toUpperCase() + k.slice(1) + ' bracket');
const MON = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
/* "Aug 1-3, 2025", collapsing the month when a weekend does not cross one. */
function daterange(a, b) {
  if (!a) return '';
  const p = s => [MON[+s.slice(5, 7) - 1], +s.slice(8, 10), s.slice(0, 4)];
  const [m1, d1, y1] = p(a);
  if (!b || b === a) return `${m1} ${d1}, ${y1}`;
  const [m2, d2, y2] = p(b);
  if (y1 !== y2) return `${m1} ${d1}, ${y1} \u2013 ${m2} ${d2}, ${y2}`;
  return m1 === m2 ? `${m1} ${d1}\u2013${d2}, ${y1}`
                   : `${m1} ${d1} \u2013 ${m2} ${d2}, ${y1}`;
}

/* ---------- list ---------- */
/* Opens on the most recent season — "what happened lately" is the question
   this tab is usually asked. `selected` is explicit: relying on a browser
   auto-selecting the first option makes the default a side effect of the
   order the options happened to be inserted in. */
function installEvents(data) {
  TV.keys = data.keys;
  EVS = data.events; ETM = data.teams; ESER = data.series;
  EVS.forEach((e, i) => EVBYID.set(String(e[0]), i));
  const EYEARS = [...new Set(EVS.map(e => e[2]))].sort((a, b) => b - a);
  $('#eyear').innerHTML = '<option value="all">All years</option>' +
  EYEARS.map((y, i) => `<option value="${y}"${i ? '' : ' selected'}>${y}</option>`).join('');

  eventNotes();
}

/* A field-strength chip: the letter, with the score and the bar it cleared
   behind it on hover. Something the model never rated carries neither, and
   says so with a dash rather than a D — "no ranked clubs came" and "we have
   no idea" are not the same claim. Shared by the tournament list and the
   club drill-down, which is why it takes the parts rather than a row. */
function strChip(div, score, letter) {
  if (!letter) return `<span class="muted">\u2014</span>`;
  const cut = (STRCUT[div] || []).find(c => c[1] === letter);
  return `<span class="fs fs${letter}" title="field ${score} average Elo \u2014 ` +
    `${esc(STRNOTE[letter] || '')}` +
    (cut && cut[0] !== null ? ` (${EDIVL[div]} ${letter} starts at ${cut[0]})`
                            : '') +
    `">${letter}</span>`;
}
const strCell = e => strChip(e[3], e[11], e[12]);

/* The division's own ladder, with the event's rung marked. A letter whose
   threshold is invisible is a riddle, and these thresholds MOVE: an S is the
   weakest championship in the calibration period (club: 2014+), a different average Elo in
   college than in club men's. D has no threshold — it is "below C". */
function strBar(div, letter) {
  const cuts = STRCUT[div];
  if (!cuts) return '';
  return ` <span class="fsbar">` + cuts.map(([at, t]) =>
    `<span class="fs fs${t}${t === letter ? ' now' : ''}" ` +
    `title="${esc(EDIVL[div])} ${t}${at === null ? ': below C'
                                    : ': ' + at + ' and up'}">${t}</span>` +
    (at === null ? '' : `<i>${at}</i>`)).join('') + `</span>`;
}

function drawEvents() {
  if (!viewReady('tournaments', '#ecount', drawEvents)) return;
  const q = $('#eq').value.trim().toLowerCase(), div = $('#ediv').value;
  const yr = $('#eyear').value, tier = $('#etier').value;
  const str = $('#estr').value, sort = $('#esort').value;
  const state = $('#estate').value;
  let rows = EVS;
  if (div !== 'all') rows = rows.filter(e => e[3] === +div);
  if (yr !== 'all') rows = rows.filter(e => e[2] === +yr);
  if (tier === 'series') rows = rows.filter(e => e[8] > 0);
  else if (tier !== 'all') rows = rows.filter(e => e[8] === +tier);
  if (str !== 'all') rows = rows.filter(e => e[12] === str);
  if (state === 'done') rows = rows.filter(e => !e[13]);
  else if (state === 'up') rows = rows.filter(e => e[13]);
  if (q) rows = rows.filter(e => e[1].toLowerCase().includes(q) ||
                                 e[6].toLowerCase().includes(q) ||
                                 ESER[e[9]][0].toLowerCase().includes(q));
  const total = rows.length;
  // The cap is a DOM budget, not a filter: the count says how many matched so
  // a narrower search is an obvious next move. An unrated event sorts last on
  // strength rather than as a zero — it is unmeasured, not weak.
  if (sort === 'str') {
    rows = rows.slice().sort((a, b) =>
      (b[11] ?? -1) - (a[11] ?? -1) ||
      (b[4] || '').localeCompare(a[4] || ''));
  } else if (sort === 'region') {
    if (!EVENT_GEO.size) EVS.forEach(e => EVENT_GEO.set(e, eventGeo(e)));
    rows = rows.slice().sort((a, b) => {
      const ag = EVENT_GEO.get(a), bg = EVENT_GEO.get(b);
      return ag[0].localeCompare(bg[0]) || ag[1].localeCompare(bg[1]) ||
        (a[6] || '').localeCompare(b[6] || '') ||
        (b[4] || '').localeCompare(a[4] || '');
    });
  } else {
    rows = rows.slice().sort((a, b) =>
      (b[4] || '').localeCompare(a[4] || ''));
  }
  const shown = rows.slice(0, 400);
  $('#etb').innerHTML = shown.map(e => {
    const n = ESER[e[9]][1].length;
    const ch = e[10] >= 0 ? `<span class="crown">${esc(ETM[e[10]])}</span>`
                          : '<span class="muted">\u2014</span>';
    return `<button type="button" class="evcard" data-ev="${e[0]}">` +
      `<div class="evtitle"><span class="evdiv">${esc(EDIVL[e[3]] || '')}</span>` +
      ` - ${esc(e[1])}</div>` +
      `<div class="evloc">${esc(e[6] || 'Location unavailable')}</div>` +
      `<div class="evfacts"><span class="evfact"><b>Winner</b> ${ch}</span>` +
      (e[14] === 'archive' ? '<span class="evfact">Results only</span>' : '') +
      `<span class="evfact"><b>Teams</b> ${e[7]}</span>` +
      `<span class="evfact"><b>Editions</b> ${n}</span></div></button>`;
  }).join('');
  $('#ecount').textContent = `${total.toLocaleString()} tournament` +
    (total === 1 ? '' : 's') + (total > shown.length
      ? ` \u00b7 showing ${shown.length}` : '');
}
// Search change fires on blur and can detach the card being clicked.
$('#eq').oninput = drawEvents;
['#ediv', '#eyear', '#etier', '#estr', '#esort', '#estate'].forEach(s => {
  $(s).onchange = drawEvents;
});
$('#etb').addEventListener('click', e => {
  const tr = e.target.closest('[data-ev]');
  if (tr) location.hash = tournamentHash(tr.dataset.ev);
});

/* ---------- standings ---------- */
/* Wins first, then the head-to-head record INSIDE the tied group, then point
   differential. Every game here has a score, so the real tiebreakers are
   available and rating never enters. */
function standingsOf(games, teams) {
  const st = new Map(teams.map(t => [t, {t, w: 0, l: 0, pf: 0, pa: 0}]));
  games.forEach(g => {
    const h = st.get(g[0]), a = st.get(g[1]);
    h.pf += g[2]; h.pa += g[3]; a.pf += g[3]; a.pa += g[2];
    if (g[2] > g[3]) { h.w++; a.l++; } else if (g[3] > g[2]) { a.w++; h.l++; }
  });
  const rows = [...st.values()];
  rows.forEach(r => r.pd = r.pf - r.pa);
  rows.sort((x, y) => (y.w - x.w) || (y.pd - x.pd) || (y.pf - x.pf));
  // Re-sort each equal-win block on the games its members played each other.
  for (let i = 0; i < rows.length; ) {
    let j = i;
    while (j < rows.length && rows[j].w === rows[i].w) j++;
    if (j - i > 1) {
      const grp = new Set(rows.slice(i, j).map(r => r.t)), h2h = new Map();
      grp.forEach(t => h2h.set(t, 0));
      games.forEach(g => {
        if (!grp.has(g[0]) || !grp.has(g[1]) || g[2] === g[3]) return;
        const w = g[2] > g[3] ? g[0] : g[1];
        h2h.set(w, h2h.get(w) + 1);
      });
      const blk = rows.slice(i, j).sort((x, y) =>
        (h2h.get(y.t) - h2h.get(x.t)) || (y.pd - x.pd) || (y.pf - x.pf));
      rows.splice(i, j - i, ...blk);
    }
    i = j;
  }
  return rows;
}

/* ---------- one tournament ---------- */
let curEvent = null;

function evTeamCell(name) {
  // Clubs the model tracks open their trajectory; anyone else is plain text.
  // Matched on the model KEY, since three divisions share printed names.
  const k = TV.keys[name];
  return k
    ? `<span class="nmlink" data-club="${esc(k)}">${esc(name)}</span>` : esc(name);
}

function archiveTable(record) {
  const render = ([stage, a, b, x, y]) =>
    `<tr><td>${esc(stage)}</td><td>${esc(a)}</td><td class="n">${x}–${y}</td><td>${esc(b)}</td></tr>`;
  const final = record.games.find(g => g[0] === 'Final');
  const rest = record.games.filter(g => g !== final);
  return `<h3 class="sect">Championship final</h3><table><tbody>${render(final)}</tbody></table>` +
    `<h3 class="sect">Final standings</h3><table><thead><tr><th>Place</th><th>Team</th></tr></thead>` +
    `<tbody>${record.places.map(([rank, team]) =>
      `<tr><td>${esc(rank)}</td><td>${esc(team)}</td></tr>`).join('')}</tbody></table>` +
    `<details><summary>Other reported scores (${rest.length})</summary><div class="evscroll">` +
    `<table><thead><tr><th>Stage</th><th>Team</th><th class="n">Score</th><th>Team</th></tr></thead>` +
    `<tbody>${rest.map(render).join('')}</tbody></table></div></details>`;
}

/* The header is drawable from the event row alone — date, place, division,
   tier, size and champion all live there — so it paints at once and only the
   games wait on the season bucket. `curEvent` is claimed up front rather than
   at the end: a bucket landing checks it before redrawing, so clicking through
   three events while one season is in flight redraws the last, not all three. */
function drawTournament(i) {
  const e = EVS[i], det = EDET[i];
  curEvent = i;
  $('#tpre').disabled = !det || !det.f || !Array.isArray(det.f.p) || !det.f.p.length;
  const ser = ESER[e[9]], sibs = ser[1];
  const facts = [daterange(e[4], e[5]), e[6], EDIVL[e[3]], TV.tiers[e[8]],
                 `${e[7]} teams`].filter(Boolean).map(esc);
  // The grade gets the same chip it has in the list, and says out loud that
  // the bar it cleared is this DIVISION's, since that bar moves.
  const grade = e[14] === 'archive'
    ? 'Results only · Incomplete rosters. These games do not affect Elo.'
    : e[12]
    ? `<span class="fs fs${e[12]}">${e[12]}</span> ${e[11]} ` +
      `<span class="muted">average Elo \u00b7 ${EDIVL[e[3]]} field</span>`
    : `<span class="muted">field ungraded</span>`;
  facts.push(e[10] >= 0 ? `champion <b>${esc(ETM[e[10]])}</b>`
                        : 'no champion on record');
  $('#tvhead').innerHTML = `<h2>${esc(e[1])}</h2>` +
    `<div class="meta">${facts.join(' \u00b7 ')}</div>` +
    `<div class="meta fsline">${grade}${e[14] === 'archive' ? '' : strBar(e[3], e[12])}</div>`;
  if (!det) {
    const st = tierState('t', e[2]), settled = st === 'ok' || st === 'fail';
    const retry = settled && !TREFRESH.has('t/' + e[2]);
    $('#tvbody').innerHTML = retry
      ? `<p class="muted">Refreshing ${e[2]} games\u2026</p>`
      : settled
        ? `<p class="muted">This tournament's games come from <code>` +
          `${esc((D.tourneyJs || {})[e[2]] || 't/' + e[2] + '.js')}</code>, ` +
          `which could not be loaded or did not match this build. The ` +
          `tournament list is unaffected.</p>`
        : `<p class="muted">Loading ${e[2]} games\u2026</p>`;
    $('#tvnote').innerHTML = '';
    if (retry)
      refreshTier('t', e[2], () => { if (curEvent === i) drawTournament(i); });
    else if (!settled)
      faultTier('t', e[2], () => { if (curEvent === i) drawTournament(i); });
    return;
  }
  const nm = l => ETM[det.t[l]];
  let html = det.archive ? archiveTable(det.archive) : '';
  // Pools, lettered in playing order. A pool whose teams have already played
  // in an earlier one is a placement round robin, and says so.
  if (det.p?.length) {
    html += `<h3 class="sect">Pool play <span class="muted">\u2014 recovered ` +
      `from the results; USAU publishes no pool labels worth the name</span></h3>` +
      `<div class="grid">` + det.p.map(([later, gs], pi) => {
        const teams = [...new Set(gs.flatMap(g => [g[0], g[1]]))];
        const st = standingsOf(gs, teams);
        return `<div class="card"><h3>Pool ${POOLTAG[pi]}` +
          (later ? ' \u2014 placement' : '') + `</h3>` +
          gs.map(g => evGameRow(g, nm)).join('') +
          `<table class="stand">` + st.map((r, j) =>
            `<tr><td><span class="seed">${POOLTAG[pi]}${j + 1}</span>` +
            `${evTeamCell(nm(r.t))}</td><td class="w">${r.w}\u2013${r.l}</td>` +
            `<td class="pd">${r.pd > 0 ? '+' : ''}${r.pd}</td></tr>`).join('') +
          `</table></div>`;
      }).join('') + `</div>`;
  }
  // EVERY bracket is drawn, including the one-game ones. They used to collapse
  // into the table below on the grounds that a four-row grid headed "Final" is
  // a waste of a section for "3rd place: DiG beat Mooncatchers" — but that hid
  // most of what an event actually decided. The 2026 Lehigh Valley Invite
  // publishes TEN men's brackets and six of them are single games, so the old
  // rule drew four and buried the rest in a flat list that never said they
  // were brackets at all. A one-game bracket renders as a 1x1 grid under its
  // own heading, which is short and says what it is.
  // One kind can legitimately appear twice: an event running two flights off
  // one schedule yields two trees deciding the same placement, and collapsing
  // them would throw a flight away. So repeats are NUMBERED rather than
  // merged — the 2026 Lehigh men's draw shows "Championship bracket" and
  // "Championship bracket · flight 2" instead of the same heading twice.
  const seen = {};
  html += (det.b || []).map(b => {
    const n = (seen[b[0]] = (seen[b[0]] || 0) + 1);
    const total = det.b.filter(x => x[0] === b[0]).length;
    return evBracket(b[0], b[1], b[2], nm, det, total > 1 ? n : 0);
  }).join('');

  // What is left is only what no bracket claimed: crossovers, play-ins, and
  // anything the label placed nowhere.
  const extra = det.o || [];
  if (extra.length) {
    html += `<h3 class="sect">Placement &amp; other games <span class="muted">` +
      `\u2014 crossovers, play-ins, and anything the organiser's own label ` +
      `does not put in a bracket</span></h3>` +
      `<table><thead><tr><th>Round</th><th>Result</th>` +
      `<th class="n">Score</th></tr></thead><tbody>` +
      extra.map(([g, stage]) => {
        const hw = g[2] >= g[3];
        return `<tr><td class="muted">${esc(stage || '\u2014')}</td><td>` +
          `${evTeamCell(nm(g[hw ? 0 : 1]))} ` +
          `<span class="muted">${g[2] === g[3] ? 'tied' : 'def.'}</span> ` +
          `${evTeamCell(nm(g[hw ? 1 : 0]))}</td>` +
          `<td class="n">${Math.max(g[2], g[3])}\u2013${Math.min(g[2], g[3])}</td></tr>`;
      }).join('') + `</tbody></table>`;
  }
  if (!det.archive && !det.p.length && !det.b.length && !det.o.length)
    html += `<p class="muted">No completed games on record for this event.</p>`;

  // The series history. Shown whenever there is more than this instance —
  // across seasons AND across divisions, since a Sectional's men's and
  // women's halves are one tournament run twice on the same weekend.
  //
  // A series that spans divisions gets a picker, defaulting to the one being
  // viewed. Pro Elite Challenge West runs men's, mixed and women's on one
  // weekend, so an undivided list interleaved three tournaments and asked the
  // reader to filter twenty rows by eye to answer "who won this before?".
  let seriesRows = null;
  if (sibs.length > 1) {
    const divs = [...new Set(sibs.map(j => EVS[j][3]))].sort((a, b) => a - b);
    seriesRows = d => sibs.slice().reverse()
      .filter(j => d === 'all' || EVS[j][3] === d)
      .map(j => {
        const s = EVS[j];
        const ch = s[10] >= 0 ? `<span class="crown">${esc(ETM[s[10]])}</span>`
                              : '<span class="muted">\u2014</span>';
        return `<tr class="ev" data-ev="${s[0]}"${j === i ? ' style="font-weight:600"' : ''}>` +
          `<td class="n">${s[2]}</td><td><span class="tag">` +
          `${esc(EDIVL[s[3]] || '')}</span></td><td>${esc(s[1])}</td>` +
          `<td class="n">${s[7]}</td><td class="n">${strCell(s)}</td>` +
          `<td>${ch}</td></tr>`;
      }).join('');
    // One division in the series means nothing to pick between, and the column
    // already says which it is.
    const start = divs.length > 1 ? e[3] : 'all';
    const pick = divs.length > 1
      ? ` <select id="sdiv">` +
        divs.map(d => `<option value="${d}"${d === e[3] ? ' selected' : ''}>` +
                      `${esc(EDIVL[d] || '')}</option>`).join('') +
        `<option value="all">All divisions</option></select>`
      : '';
    html += `<h3 class="sect">${esc(ser[0])} <span class="muted">\u2014 ` +
      `<span id="scount">${sibs.length}</span> instances on record</span>` +
      `${pick}</h3>` +
      `<div class="evscroll"><table class="evtbl"><thead><tr><th class="n">Year</th><th>Division</th>` +
      `<th>Event</th><th class="n">Teams</th><th class="n">Field</th>` +
      `<th>Champion</th></tr></thead><tbody id="sbody">${seriesRows(start)}</tbody></table></div>`;
  }
  $('#tvbody').innerHTML = html;
  // Re-rendered rather than re-drawn: drawTournament rebuilds the whole view
  // and would reset the picker to the viewed division on every change. Row
  // clicks survive because #tvbody delegates them.
  const sd = $('#sdiv');
  if (sd) sd.onchange = () => {
    const d = sd.value === 'all' ? 'all' : +sd.value;
    $('#sbody').innerHTML = seriesRows(d);
    $('#scount').textContent = $('#sbody').children.length;
  };
  if (sd) $('#scount').textContent = $('#sbody').children.length;
  if (det.archive) {
    $('#tvnote').innerHTML = `Sources: <a href="${esc(det.archive.standings)}">USA Ultimate standings</a>` +
      ` · <a href="${esc(det.archive.scores)}">Ultiarchive scores</a>. Only reported scores are shown.`;
    return;
  }
  $('#tvnote').innerHTML =
    `USAU publishes a flat fixture list per event and nothing about its shape, ` +
    `so the shape here is <b>recovered</b>. A pool is a set of teams that have ` +
    `all played each other, found as a clique in the co-play graph and chosen ` +
    `to span the fewest calendar days — that is what separates an opening pool ` +
    `of three from a placement pool of four reusing two of its teams. Bracket ` +
    `ROUNDS come from the organiser's own stage label, never from the results: ` +
    `a win-chain through mislabelled pool play looks exactly like a nine-round ` +
    `bracket, and showing none beats inventing one. Only the feeders are ` +
    `inferred, a slot reading back to the game that team won. Anything the ` +
    `label does not place lands in Other games under whatever it was called. ` +
    `Standings break ties on head-to-head inside the tied group, then point ` +
    `differential. The series history opens on the division you are looking at ` +
    `and the picker beside it switches to the others, since a tournament ` +
    `running three divisions on one weekend is three separate histories. Team ` +
    `names in <span class="nmlink">this style</span> open that club's rating ` +
    `history.`;
}
let forecastEvent = null;
let forecastPicks = {p: {}, b: {}};

function forecastStorageKey(i) {
  return `usau-tournament-forecast:${EVS[i][0]}`;
}

function loadForecastPicks(i) {
  try {
    const value = JSON.parse(localStorage.getItem(forecastStorageKey(i)) || '{}');
    return {
      p: value.p && typeof value.p === 'object' ? value.p : {},
      b: value.b && typeof value.b === 'object' ? value.b : {},
    };
  } catch (_) {
    return {p: {}, b: {}};
  }
}

function saveForecastPicks() {
  if (forecastEvent === null) return;
  try {
    const empty = !Object.keys(forecastPicks.p).length &&
      !Object.keys(forecastPicks.b).length;
    if (empty) localStorage.removeItem(forecastStorageKey(forecastEvent));
    else localStorage.setItem(forecastStorageKey(forecastEvent),
                              JSON.stringify(forecastPicks));
  } catch (_) {}
}

function forecastSeedLabel(det, source) {
  if (!Array.isArray(source)) return 'TBD';
  if (source[0] === 0) {
    const pool = det.f.p[source[1]];
    const label = pool ? String(pool[0]).replace(/^pool\s+/i, '') : '?';
    return `${label}${source[2] + 1}`;
  }
  if (source[0] === 1) {
    const bracket = det.f.b;
    const rank = bracket[1] + bracket[2].length - 1 - source[1];
    return `Winner of ${(det.q && det.q[rank]) || 'round'} ${source[2] + 1}`;
  }
  return 'TBD';
}

function forecastSide(det, game, team, source, score) {
  if (team === null) {
    return `<span class="forecast-pick pending"><span>${esc(forecastSeedLabel(det, source))}</span>` +
      `<span class="seed">TBD</span></span>`;
  }
  const picked = game.winner === team;
  const out = game.winner !== null && !picked;
  const classes = ['forecast-pick', picked ? 'on' : '', out ? 'out' : '',
                   game.locked ? 'locked' : ''].filter(Boolean).join(' ');
  const opponent = game.home === team ? game.away : game.home;
  const homeRating = det.r && det.r[game.home];
  const awayRating = det.r && det.r[game.away];
  const homePercent = Number.isFinite(homeRating) && Number.isFinite(awayRating)
    ? Math.round(TournamentSim.winProbability(
        homeRating, awayRating, Number.isFinite(det.s) && det.s > 0 ? det.s : 260
      ) * 100)
    : null;
  const percent = homePercent === null ? null
    : game.home === team ? homePercent : 100 - homePercent;
  const value = game.locked && Number.isFinite(score)
    ? `<span class="score">${score}</span>`
    : opponent !== null && percent !== null
      ? `<span class="odds">${percent}%</span>` : '';
  return `<button class="${classes}" data-forecast-kind="${game.kind}" ` +
    `data-forecast-key="${esc(game.key)}" data-forecast-team="${team}" ` +
    `aria-pressed="${picked}"${game.locked ? ' disabled' : ''}>` +
    `<span>${esc(ETM[det.t[team]])}</span>${value}</button>`;
}

function forecastGameMarkup(det, game) {
  return `<div class="forecast-game">` +
    forecastSide(det, game, game.home, game.sources && game.sources[0],
                 game.homeScore) +
    `<span class="vs">vs</span>` +
    forecastSide(det, game, game.away, game.sources && game.sources[1],
                 game.awayScore) + `</div>`;
}

function forecastBracketMarkup(i, det, state) {
  if (!Array.isArray(det.f.b)) {
    return `<h3 class="sect">Championship bracket</h3>` +
      `<div class="forecast-missing">No championship draw is published, and no ` +
      `prior edition with the same pool sizes supplies a safe template.</div>`;
  }
  const sourceIx = det.f.b[0], source = EVS[sourceIx];
  const note = sourceIx === i
    ? `This is the organiser's published championship draw.`
    : `Projected from ${esc(source[1])}, the latest matching edition with the ` +
      `same pool sizes. The organiser has not published this bracket yet.`;
  const rounds = state.bracket.rounds.map((round, roundIndex) => {
    const rank = state.bracket.rootRank + state.bracket.rounds.length - 1 - roundIndex;
    const label = (det.q && det.q[rank]) || `Round ${roundIndex + 1}`;
    const games = round.map(game => {
      if (!game) return '';
      game.kind = 'b';
      return `<div class="forecast-match">${forecastGameMarkup(det, game)}</div>`;
    }).join('');
    return `<div class="forecast-round"><h4>${esc(label)}</h4>` +
      `<div class="forecast-round-games">${games}</div></div>`;
  }).join('');
  const champion = state.bracket.champion === null ? ''
    : `<div class="forecast-champion">Your champion: ` +
      `<b>${esc(ETM[det.t[state.bracket.champion]])}</b></div>`;
  return `<h3 class="sect">Championship bracket</h3>` +
    `<p class="forecast-note">${note}</p>` +
    `<div class="forecast-bracket">${rounds}</div>${champion}`;
}

function renderForecast(i) {
  const det = EDET[i];
  if (forecastEvent !== i) {
    forecastEvent = i;
    forecastPicks = loadForecastPicks(i);
  }
  const available = det && det.f && Array.isArray(det.f.p) && det.f.p.length;
  $('#tpre').disabled = !available;
  $('#tffav').disabled = !available;
  if (!available) {
    $('#tfhead').innerHTML = `<div class="forecast-head"><h3>Tournament forecast</h3>` +
      `<div class="meta">This event has no complete published pool pairings.</div></div>`;
    $('#tfpools').innerHTML = '';
    $('#tfbracket').innerHTML = '';
    $('#tfstatus').textContent = '';
    $('#tfreset').disabled = true;
    return;
  }

  const state = TournamentSim.resolveForecast(det, forecastPicks);
  const entrants = new Set(state.pools.flatMap(pool =>
    pool.games.flatMap(game => [game.home, game.away])));
  $('#tfhead').innerHTML = `<div class="forecast-head"><h3>Tournament forecast</h3>` +
    `<div class="meta">${entrants.size} entrants \u00b7 ${state.pools.length} opening ` +
    `pool${state.pools.length === 1 ? '' : 's'} \u00b7 ${esc(D.model)} ratings</div></div>`;
  $('#tfpools').innerHTML = state.pools.map((pool, poolIndex) => {
    const games = pool.games.map(game => {
      game.kind = 'p';
      return forecastGameMarkup(det, game);
    }).join('');
    const standings = pool.standings.map((row, rank) =>
      `<tr><td><span class="seed">${forecastSeedLabel(det, [0, poolIndex, rank])}</span> ` +
      `${esc(ETM[det.t[row.team]])}</td><td>${row.wins}\u2013${row.losses}</td></tr>`
    ).join('');
    const open = pool.games.filter(game => game.winner === null).length;
    return `<div class="card forecast-pool"><h3>${esc(pool.label)}</h3>${games}` +
      `<table class="stand">${standings}</table>` +
      `<div class="forecast-open">${open ? `${open} pick${open === 1 ? '' : 's'} remaining` :
        'Pool complete \u00b7 bracket seed set'}</div></div>`;
  }).join('');
  $('#tfbracket').innerHTML = forecastBracketMarkup(i, det, state);

  const poolOpen = state.pools.reduce((sum, pool) =>
    sum + pool.games.filter(game => game.winner === null).length, 0);
  const bracketOpen = state.bracket.rounds.flat().filter(game =>
    game && game.home !== null && game.away !== null && game.winner === null).length;
  $('#tfstatus').textContent = state.bracket.champion !== null
    ? `${ETM[det.t[state.bracket.champion]]} wins your forecast`
    : poolOpen ? `${poolOpen} pool pick${poolOpen === 1 ? '' : 's'} remaining`
      : `${bracketOpen} bracket pick${bracketOpen === 1 ? '' : 's'} remaining`;
  $('#tfreset').disabled = !Object.keys(forecastPicks.p).length &&
    !Object.keys(forecastPicks.b).length;
}

$('#tforecast').addEventListener('click', event => {
  const pick = event.target.closest('[data-forecast-kind]');
  if (!pick || pick.disabled) return;
  const kind = pick.dataset.forecastKind;
  const key = pick.dataset.forecastKey;
  const team = +pick.dataset.forecastTeam;
  const selected = Number(forecastPicks[kind][key]) === team;
  if (selected) delete forecastPicks[kind][key];
  else forecastPicks[kind][key] = team;
  if (kind === 'p') {
    forecastPicks.b = {};
  } else {
    const round = +key.split(':')[0];
    for (const downstream of Object.keys(forecastPicks.b)) {
      if (+downstream.split(':')[0] > round) delete forecastPicks.b[downstream];
    }
  }
  saveForecastPicks();
  renderForecast(forecastEvent);
});

$('#tffav').onclick = () => {
  const det = EDET[forecastEvent];
  forecastPicks = TournamentSim.favoritePicks(det);
  saveForecastPicks();
  renderForecast(forecastEvent);
};
$('#tfreset').onclick = () => {
  forecastPicks = {p: {}, b: {}};
  saveForecastPicks();
  renderForecast(forecastEvent);
};
$('#tpre').onclick = () => {
  const open = $('#tforecast').hidden;
  $('#tforecast').hidden = !open;
  $('#tvbody').hidden = open;
  $('#tvnote').hidden = open;
  $('#tpre').setAttribute('aria-expanded', String(open));
  if (open) renderForecast(curEvent);
};

const POOLTAG = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'.split('');

function evGameRow(g, nm) {
  const hw = g[2] > g[3], tie = g[2] === g[3];
  const side = (l, sc, win) =>
    `<div class="t ${tie ? '' : win ? 'w' : 'l'} fact"><span>${esc(nm(l))}</span>` +
    `<span class="p">${sc}</span></div>`;
  return `<div class="g">${side(g[0], g[2], hw)}<span class="vs">v</span>` +
         `${side(g[1], g[3], !hw)}</div>`;
}

/* One bracket as a CSS grid. Rounds arrive outermost first and each is exactly
   twice the next, so a round of n games sits on a row step of ROWS/n and the
   incoming connector spans one pitch of the round before it.

   `root` is the rank the innermost column actually reached — 0 for a bracket
   that played its final, 1 for a Regional that stopped at two semifinals. The
   column headings count out from there, so a bracket with no final is headed
   Quarterfinals/Semifinals rather than having its rounds shifted in to
   manufacture one. */
function evBracket(kind, root, rounds, nm, det, flight) {
  const MH = 50, RG = 8, PITCH = MH + RG;
  const ROWS = rounds[0].length, cols = rounds.length;
  const seed = evSeeds(det);
  const at = (c, r, span) =>
    `grid-column:${c};grid-row:${r}${span > 1 ? ' / span ' + span : ''}`;
  const head = rounds.map((rd, r) => {
    const rank = root + cols - 1 - r;
    return `<div class="round" style="${at(r + 1, 1)}"><h4>` +
      `${esc(TV.rounds[rank] || 'Round of ' + (2 << rank))}</h4></div>`;
  }).join('');
  const body = rounds.map((rd, r) => {
    const step = ROWS / rd.length;
    const span = r === 0 ? 0 : PITCH * (ROWS / rounds[r - 1].length);
    return rd.map((g, i) => {
      if (!g) return '';
      const line = (l, sc, other, win) =>
        `<div class="t ${sc === other ? '' : win ? 'w' : 'l'}">` +
        `<span class="sd">${seed.get(l) || ''}</span>` +
        `<span class="nm">${evTeamCell(nm(l))}</span><span class="p">${sc}</span></div>`;
      return `<div class="m${r < cols - 1 ? ' out' : ''}" style="${at(r + 1, i * step + 2, step)}">` +
        (span ? `<i class="cin" style="--span:${span}px"></i>` : '') +
        line(g[0], g[2], g[3], g[2] > g[3]) + line(g[1], g[3], g[2], g[3] > g[2]) +
        `</div>`;
    }).join('');
  }).join('');
  return `<h3 class="sect">${esc(brLabel(kind))}` +
    (flight ? ` <span class="muted">\u00b7 flight ${flight}</span>` : '') + `</h3>` +
    `<div class="tbr" style="grid-template-columns:repeat(${cols},minmax(150px,1fr));` +
    `grid-template-rows:auto repeat(${ROWS},${MH}px)">${head}${body}</div>`;
}

/* A team's pool finish, for the chip on each bracket line: which slot walked
   out of pool play into this game. */
function evSeeds(det) {
  const out = new Map();
  det.p.forEach(([later, gs], pi) => {
    if (later) return;
    const teams = [...new Set(gs.flatMap(g => [g[0], g[1]]))];
    standingsOf(gs, teams).forEach((r, j) => {
      if (!out.has(r.t)) out.set(r.t, POOLTAG[pi] + (j + 1));
    });
  });
  return out;
}
function openTournament(eid) {
  if (tierState('v','tournaments') !== 'ok') {
    showTab('events');
    viewReady('tournaments', '#ecount', routeHash);
    return;
  }
  const i = EVBYID.get(String(eid));
  if (i === undefined) { closeTournament(); return; }
  if (curEvent !== i) {
    $('#tforecast').hidden = true;
    $('#tvbody').hidden = false;
    $('#tvnote').hidden = false;
    $('#tpre').setAttribute('aria-expanded', 'false');
    drawTournament(i);
  }
  $('#tlist').style.display = 'none';
  $('#tview').style.display = '';
  showTab('events');
  window.scrollTo(0, 0);
}
function closeTournament() {
  curEvent = null;
  $('#tview').style.display = 'none';
  $('#tlist').style.display = '';
}
$('#eback').onclick = () => { location.hash = '#'; };
$('#tvbody').addEventListener('click', ev => {
  const c = ev.target.closest('[data-club]');
  if (c) { openDetail('c', c.dataset.club); return; }
  const tr = ev.target.closest('[data-ev]');
  if (tr) location.hash = tournamentHash(tr.dataset.ev);
});

/* ---------- deep links ---------- */
// Club keys carry spaces and punctuation ('rhino slam!', 'cookie mon$terz'),
// so the key is percent-encoded rather than concatenated raw.
// Until the trajectory file lands nothing can be validated, so a deep link is
// taken at face value; openDetail shows the waiting state and re-resolves it.
const known = (kind, key) => !HREADY || (kind === 'p'
  ? rated.has(String(key))
  : kind === 'h'
    ? !H.coaches || !!H.coaches[key]
    : !!H.teams[TK[key] || key] || key.startsWith('ufa:'));
function routeHash() {
  const m = /^#([hpct])\/(.+)$/.exec(location.hash || '');
  // A tournament is a VIEW, not the overlay panel: it owns the tab, and any
  // club panel opened from inside it is layered on top and closed first.
  if (m && m[1] === 't') {
    if (cur) closeDetail(true);
    let eid;
    try { eid = decodeURIComponent(m[2]); } catch (err) { eid = m[2]; }
    openTournament(eid);
    return;
  }
  // Only a bare hash tears the tournament down. A club panel opened from
  // inside one is layered ON it and must leave it standing.
  if (!m) {
    if (cur) closeDetail(true);
    if (curEvent !== null) { closeTournament(); drawEvents(); }
    return;
  }
  let key;
  try { key = decodeURIComponent(m[2]); } catch (err) { key = m[2]; }
  if (cur && cur.kind === m[1] && cur.key === key) return;
  if (!known(m[1], key)) { closeDetail(true); return; }
  if (curEvent === null && (m[1] === 'p' || m[1] === 'c' || m[1] === 'h')) {
    $('#rtype').value = m[1] === 'p' ? 'player' : m[1] === 'h' ? 'coach' : 'club';
    drawRankings();
    showTab('rankings');
  }
  openDetail(m[1], key);
}
window.addEventListener('hashchange', routeHash);

/* ---------- trends: season charts, everyone who reached a top 25 ---------- */
// Eight hues x eight dash patterns = 64 distinguishable strokes. The union of
// every season's top 25 runs to 164 series in the densest view, so past 64 a
// combination repeats and the legend, not the stroke, is the identifier.
const DASH = ['none', '5 3', '2 3', '8 3 2 3',
              '12 4', '1 3', '7 3 1 3', '3 3 9 3'];
// Codes match the DIVCODE written into each event by analysis.rankings.
const DIVLABEL = {all: 'all divisions', 0: "club men's", 1: "college men's",
                  2: "college men's D-III", 3: 'club mixed',
                  4: "club women's", 5: "college women's",
                  6: "college women's D-III",
                  7: "masters men's", 8: "masters women's", 9: 'masters mixed',
                  10: "grand masters men's", 11: "grand masters women's",
                  12: 'grand masters mixed',
                  13: "great grand masters men's", 14: "great grand masters women's",
                  15: 'great grand masters mixed',
                  16: 'Europe open', 17: 'Europe mixed', 18: "Europe women's",
                  19: 'college mixed', 20: 'high school boys', 21: 'high school girls',
                  22: 'high school mixed', 23: 'middle school boys',
                  24: 'middle school girls', 25: 'middle school mixed',
                  26: 'YCC U-20 boys', 27: 'YCC U-20 girls', 28: 'YCC U-20 mixed',
                  29: 'YCC U-17 boys', 30: 'YCC U-17 girls', 31: 'YCC U-17 mixed',
                  32: 'YCC U-15 boys', 33: 'YCC U-15 girls', 34: 'YCC U-15 mixed',
                  35: "beach men's", 36: "beach women's", 37: 'beach mixed',
                  38: "beach masters men's", 39: "beach masters women's",
                  40: 'beach masters mixed',
                  41: "beach grand masters men's", 42: "beach grand masters women's",
                  43: 'beach grand masters mixed',
                  44: "beach great grand masters men's",
                  45: "beach great grand masters women's",
                  46: 'beach great grand masters mixed', 47: 'beach legends mixed',
                  48: "league men's", 49: 'league mixed', 50: 'UFA',
                  51: 'Canada grand masters mixed', 52: 'Canada grand masters open',
                  53: "Canada grand masters women's", 54: 'Canada ouvert',
                  55: 'Canada féminin', 56: 'Canada mixte', 57: 'Canada open',
                  58: "Canada women's", 59: 'Canada mixed',
                  60: 'Canada junior open', 61: "Canada junior women's",
                  62: 'Canada junior open regional',
                  63: "Canada junior women's regional",
                  64: 'Canada masters open', 65: 'Canada masters mixed',
                  66: "Canada masters women's", 67: 'Canada all-star game',
                  68: 'Canada open A', 69: 'Canada open B',
                  70: 'Canada junior open A', 71: 'Canada junior open B',
                  72: "Canada junior women's A", 73: "Canada junior women's B",
                  74: 'Canada advanced/intermediate',
                  75: 'Canada beginner/intermediate',
                  76: 'Canada advanced', 77: 'Canada intermediate',
                  78: 'Canada beginner', 79: 'Canada senior',
                  80: 'Canada junior', 81: 'Canada junior mixed',
                  82: 'Canada mixed masters', 83: "Canada women's masters",
                  84: 'PUL', 85: 'WUL'};
// Codes match the payload's gender map: 1 male-matching, 2 female-matching.
const GENLABEL = {all: '', 1: ' male-matching', 2: ' female-matching'};
const trendCache = {};

/* Every retained trajectory point is a source rating event. `history.events`
   keeps those identities by index: date/name/division are display metadata
   and are deliberately not used to merge events. */
function decodeTrendEvents(deltas) {
  const out = [];
  let event = 0;
  for (const delta of deltas) { event += delta; out.push(event); }
  return out;
}

function trendData(kind, div, gen) {
  const ck = kind + '|' + div + '|' + (kind === 'p' ? gen : 'all');
  if (trendCache[ck]) return trendCache[ck];
  const raw = (H.trends || {})[ck];
  if (!raw) {
    trendCache[ck] = {top: [], events: [], med: new Map(), n: 0};
    return trendCache[ck];
  }
  const medEvents = decodeTrendEvents(raw.med[0]);
  const med = new Map(medEvents.map((event, i) => [event, raw.med[1][i]]));
  trendCache[ck] = {
    top: raw.top.map(t => ({
      key: t[0], label: t[1], events: decodeTrendEvents(t[2]), vals: t[3],
    })),
    events: medEvents,
    med,
    n: raw.n,
  };
  return trendCache[ck];
}

const trendDivision = event => {
  const code = (HEV[event] || [,,, ''])[3];
  return DIVLABEL[code] || EDIVL[code] || `Division ${code}`;
};

const TREND_W = 900, TREND_H = 460, TREND_T = 18;
const TREND_R = 12, TREND_B = 34, TREND_L = 52;

function trendChart(series, events) {
  const W = TREND_W, Hh = TREND_H, T = TREND_T;
  const Rm = TREND_R, B = TREND_B, L = TREND_L;
  let y0 = Infinity, y1 = -Infinity;
  series.forEach(sr => sr.events.forEach((_, i) => {
    const y = seriesVal(sr, i);
    if (y < y0) y0 = y;
    if (y > y1) y1 = y;
  }));
  if (!events.length || !isFinite(y0)) {
    return '<p class="muted" style="font-size:13px">Nothing to plot.</p>';
  }
  const eventPosition = new Map(events.map((event, i) => [event, i]));
  const lastPosition = events.length - 1;
  const pad = (y1 - y0) * 0.06 || 40; y0 -= pad; y1 += pad;
  const px = event => L + (W - L - Rm) *
    (lastPosition ? eventPosition.get(event) / lastPosition : 0.5);
  const py = value => T + (Hh - T - B) * (1 - (value - y0) / (y1 - y0));
  let svg = `<svg class="tchart" id="tsvg" viewBox="0 0 ${W} ${Hh}" ` +
    `preserveAspectRatio="none"` +
    (series.length > 40 ? ` data-dense=""` : ``) + `>`;
  const step = curMode === 'med' ? 100 : 200;
  for (let grid = Math.ceil(y0 / step) * step; grid < y1; grid += step) {
    const y = py(grid).toFixed(1);
    svg += `<line class="gl" x1="${L}" x2="${W - Rm}" y1="${y}" y2="${y}"/>` +
      `<text x="4" y="${(py(grid) + 3).toFixed(1)}">${grid}</text>`;
  }
  svg += `<line class="ax" x1="${L}" x2="${W - Rm}" ` +
    `y1="${Hh - B}" y2="${Hh - B}"/>` +
    `<rect class="scrubzone" x="${L}" y="${T}" width="${W - L - Rm}" ` +
    `height="${Hh - T - B}"/>`;
  let tickYear = null, lastLabelX = -Infinity;
  events.forEach(event => {
    const year = (HEV[event] || [,, null])[2];
    if (year === tickYear || year === null) return;
    tickYear = year;
    const position = px(event), x = position.toFixed(1);
    svg += `<line class="gl" x1="${x}" x2="${x}" y1="${T}" y2="${Hh - B}"/>`;
    // An ordinal axis can put adjacent calendar years close together when one
    // year contains far fewer events. Keep the grid line but skip labels that
    // would collide.
    if (position - lastLabelX >= 38) {
      svg += `<text class="sx" x="${x}" y="${Hh - B + 16}">${year}</text>`;
      lastLabelX = position;
    }
  });
  series.forEach((sr, si) => {
    const dash = DASH[Math.floor(si / 8) % DASH.length];
    const path = sr.events.map((event, i) =>
      `${px(event).toFixed(1)},${py(seriesVal(sr, i)).toFixed(1)}`);
    svg += `<g class="sg" data-series="${si}" style="color:var(--s${si % 8 + 1})"` +
      (dash === 'none' ? '' : ` stroke-dasharray="${dash}"`) + `>`;
    if (path.length > 1) {
      svg += `<polyline points="${path.join(' ')}"/>` +
        `<polyline class="hit" stroke-dasharray="none" points="${path.join(' ')}"/>`;
    }
    sr.events.forEach((event, i) => {
      const ev = HEV[event] || [];
      const value = seriesVal(sr, i);
      const detail = `${sr.label} · ${ev[0] || ''} · ${ev[1] || 'Event'} · ` +
        `${trendDivision(event)} · ${trendValueText(value)}`;
      svg += `<circle class="tp" data-point="${i}" cx="${px(event).toFixed(1)}" ` +
        `cy="${py(value).toFixed(1)}" r="2.2"><title>${esc(detail)}</title></circle>`;
    });
    svg += `</g>`;
  });
  return svg + `<line class="scrubline" id="tscrubline" x1="${L}" x2="${L}" ` +
    `y1="${T}" y2="${Hh - B}"/></svg>`;
}

let hotIdx = null, pinIdx = null;
let lockedTrendEventPosition = null, shownTrendEventPosition = null;
let curSeries = [], curEvents = [], curMed = new Map(), curMode = 'elo';
let trendEventPositions = new Map();
const seriesVal = (series, i) => curMode === 'med'
  ? series.vals[i] - curMed.get(series.events[i])
  : series.vals[i];
const trendValueText = value =>
  (curMode === 'med' && value > 0 ? '+' : '') + Math.round(value);

function trendCalendarYear(event) {
  const meta = HEV[event], date = meta && meta[0];
  return typeof date === 'string' && date.length >= 4 ? date.slice(0, 4) : null;
}

function trendValueAtPosition(series, position, eventYear) {
  let lo = 0, hi = series.events.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    const midPosition = trendEventPositions.get(series.events[mid]);
    if (Number.isFinite(midPosition) && midPosition <= position) lo = mid + 1;
    else hi = mid;
  }
  const pointIndex = lo - 1;
  if (pointIndex < 0) return null;
  const pointEvent = series.events[pointIndex];
  const pointPosition = trendEventPositions.get(pointEvent);
  const pointValue = seriesVal(series, pointIndex);
  if (!Number.isFinite(pointValue) || !Number.isFinite(pointPosition)) return null;
  if (pointPosition === position) return pointValue;

  const nextIndex = pointIndex + 1;
  if (nextIndex >= series.events.length) {
    const pointYear = trendCalendarYear(pointEvent);
    return eventYear !== null && pointYear === eventYear ? pointValue : null;
  }
  const nextEvent = series.events[nextIndex];
  const nextPosition = trendEventPositions.get(nextEvent);
  const nextValue = seriesVal(series, nextIndex);
  if (!Number.isFinite(nextValue) || !Number.isFinite(nextPosition) ||
      nextPosition <= pointPosition) return null;
  const fraction = (position - pointPosition) /
    (nextPosition - pointPosition);
  return pointValue + (nextValue - pointValue) * fraction;
}

function trendEventX(eventIndex) {
  if (curEvents.length === 1) return (TREND_L + TREND_W - TREND_R) / 2;
  return TREND_L + (TREND_W - TREND_L - TREND_R) *
    eventIndex / (curEvents.length - 1);
}

function trendEventPositionFromPointer(e) {
  const svg = $('#tsvg');
  if (!svg || !curEvents.length) return null;
  const bounds = svg.getBoundingClientRect();
  const x = (e.clientX - bounds.left) * TREND_W / bounds.width;
  const y = (e.clientY - bounds.top) * TREND_H / bounds.height;
  if (x < TREND_L || x > TREND_W - TREND_R ||
      y < TREND_T || y > TREND_H - TREND_B) return null;
  if (curEvents.length === 1) return 0;
  const ratio = (x - TREND_L) / (TREND_W - TREND_L - TREND_R);
  return ratio * (curEvents.length - 1);
}

function setTrendMarker(eventPosition, locked = false) {
  const svg = $('#tsvg'), line = $('#tscrubline');
  if (!svg || !line) return;
  const visible = eventPosition !== null;
  svg.classList.toggle('scrubbing', visible);
  svg.classList.toggle('locked', visible && locked);
  if (!visible) return;
  const x = trendEventX(eventPosition).toFixed(1);
  line.setAttribute('x1', x); line.setAttribute('x2', x);
}

function renderTrendSnapshot(eventPosition, state) {
  if (!curEvents.length) {
    $('#tlegend').innerHTML = ''; $('#tlhead').textContent = '';
    $('#tunlock').hidden = true;
    return;
  }
  eventPosition = Math.max(0, Math.min(curEvents.length - 1, eventPosition));
  const eventIndex = Math.round(eventPosition);
  const event = curEvents[eventIndex];
  const eventMeta = HEV[event];
  const eventYear = trendCalendarYear(event);
  const ranked = curSeries.map((series, seriesIndex) => {
    const value = trendValueAtPosition(series, eventPosition, eventYear);
    if (value === null) return null;
    return {series, seriesIndex, value};
  }).filter(Boolean);
  ranked.sort((a, b) => b.value - a.value ||
    a.series.label.localeCompare(b.series.label) ||
    a.seriesIndex - b.seriesIndex);
  const kind = $('#tsub').value;
  $('#tlegend').innerHTML = ranked.map(({series, seriesIndex, value}) => {
    const dash = DASH[Math.floor(seriesIndex / 8) % DASH.length];
    const link = kind === 'p' ? `data-pid="${esc(series.key)}"`
      : kind === 'h' ? `data-coach="${esc(series.key)}"`
      : `data-club="${esc(series.key)}"`;
    return `<div class="lrow${hotIdx === seriesIndex ? ' hot' : ''}" ` +
      `data-series="${seriesIndex}" style="color:var(--s${seriesIndex % 8 + 1})">` +
      `<svg class="sw" viewBox="0 0 14 3"><line x1="0" y1="1.5" x2="14" y2="1.5" ` +
      `stroke="currentColor" stroke-width="3"` +
      (dash === 'none' ? '' : ` stroke-dasharray="${dash}"`) + `/></svg>` +
      `<span class="lbl nmlink" ${link} title="${esc(series.label)}">` +
      `${esc(series.label)}</span><span class="pk">${trendValueText(value)}</span></div>`;
  }).join('');
  $('#tlegend').classList.toggle('dim', hotIdx !== null);
  $('#tlegend').scrollTop = 0;
  const ev = eventMeta || [];
  const label = state === 'locked' ? 'Locked' : state === 'latest' ? 'Latest' : 'Scrubbing';
  $('#tlhead').textContent = `${label} · ${ev[0] || ''} · ${ev[1] || 'Event'} · ` +
    `${ranked.length} current`;
  $('#tunlock').hidden = state !== 'locked';
  shownTrendEventPosition = eventPosition;
}

function drawTrends() {
  if (!viewReady('trends', '#tchart', drawTrends)) return;
  const subject = $('#tsub').value;
  const kind = subject === 'h' ? $('#tcoachmetric').value : subject;
  const mode = $('#tmode').value, div = $('#tdiv').value;
  const gen = $('#tgen').value;
  $('#tgen').disabled = subject !== 'p';
  $('#tcoachmetric').hidden = subject !== 'h';
  const dat = trendData(kind, div, gen);
  hotIdx = null; pinIdx = null;
  lockedTrendEventPosition = null; shownTrendEventPosition = null;
  curMode = mode; curEvents = dat.events; curMed = dat.med; curSeries = dat.top;
  trendEventPositions = new Map(curEvents.map((event, index) => [event, index]));
  $('#tchart').innerHTML = trendChart(curSeries, curEvents);
  $('#tlegend').classList.remove('dim');
  if (curEvents.length) renderTrendSnapshot(curEvents.length - 1, 'latest');
  else {
    $('#tlegend').innerHTML = ''; $('#tlhead').textContent = '';
    $('#tunlock').hidden = true;
  }
  setTrendMarker(null);
  const plottedDates = curEvents.map(event => (HEV[event] || [''])[0]).filter(Boolean);
  const first = plottedDates.length ? plottedDates[0] : '';
  const last = plottedDates.length ? plottedDates[plottedDates.length - 1] : '';
  const span = first ? ` · ${first.slice(0, 4)}–${last.slice(0, 4)}` : '';
  const noun = subject === 'p' ? 'players' : subject === 'h' ? 'coaches' : 'clubs';
  $('#tcount').textContent = `${curSeries.length} of ` +
    `${dat.n.toLocaleString()} ${noun} have finished a season in the top 25 · ` +
    `${DIVLABEL[div]}${subject === 'p' ? GENLABEL[gen] : ''}${span}`;
}

function pinTrendSeries(i) {
  pinIdx = pinIdx === i ? null : i;
  setHot(pinIdx);
}

// Two element writes plus one class on each root, never 25 inline styles.
const seriesEls = i => [
  $('#tsvg') && $('#tsvg').querySelector('.sg[data-series="' + i + '"]'),
  $('#tlegend').querySelector('.lrow[data-series="' + i + '"]')];
function setHot(i) {
  if (i === hotIdx) return;
  if (hotIdx !== null) seriesEls(hotIdx).forEach(e => e && e.classList.remove('hot'));
  hotIdx = i;
  if (i !== null) seriesEls(i).forEach(e => e && e.classList.add('hot'));
  const svg = $('#tsvg');
  if (svg) svg.classList.toggle('dim', i !== null);
  $('#tlegend').classList.toggle('dim', i !== null);
}
$('#tlegend').addEventListener('mouseover', e => {
  const r = e.target.closest('.lrow'); if (r) setHot(+r.dataset.series);
});
$('#tlegend').addEventListener('mouseleave', () => setHot(pinIdx));
$('#tchart').addEventListener('mouseover', e => {
  const group = e.target.closest('.sg');
  if (group) setHot(+group.dataset.series);
});
$('#tchart').addEventListener('pointermove', e => {
  if (lockedTrendEventPosition !== null) return;
  const eventPosition = trendEventPositionFromPointer(e);
  if (eventPosition === null || eventPosition === shownTrendEventPosition) return;
  renderTrendSnapshot(eventPosition, 'scrub');
  setTrendMarker(eventPosition);
});
$('#tchart').addEventListener('mouseleave', () => {
  setHot(pinIdx);
  if (lockedTrendEventPosition === null && curEvents.length) {
    renderTrendSnapshot(curEvents.length - 1, 'latest');
    setTrendMarker(null);
  }
});
$('#tchart').addEventListener('click', e => {
  const svg = $('#tsvg');
  const eventPosition = lockedTrendEventPosition === null && svg &&
      svg.classList.contains('scrubbing')
    ? shownTrendEventPosition : trendEventPositionFromPointer(e);
  if (eventPosition === null) return;
  lockedTrendEventPosition = eventPosition;
  renderTrendSnapshot(eventPosition, 'locked');
  setTrendMarker(eventPosition, true);
});
$('#tunlock').onclick = () => {
  lockedTrendEventPosition = null;
  if (curEvents.length) renderTrendSnapshot(curEvents.length - 1, 'latest');
  setTrendMarker(null);
};
$('#tlegend').addEventListener('click', e => {
  const lab = e.target.closest('[data-pid],[data-club],[data-coach]');
  if (lab) {
    if (lab.dataset.pid) openDetail('p', lab.dataset.pid);
    else if (lab.dataset.coach) openDetail('h', lab.dataset.coach);
    else openDetail('c', lab.dataset.club);
    return;
  }
  const r = e.target.closest('.lrow'); if (!r) return;
  pinTrendSeries(+r.dataset.series);
});
$('#tsub').onchange = drawTrends;
$('#tdiv').onchange = drawTrends;
$('#tgen').onchange = drawTrends;
$('#tmode').onchange = drawTrends;
$('#tcoachmetric').onchange = drawTrends;
$('#tnote').textContent =
  `One point per tournament, using the rating after that event. Professional ` +
  `fixtures are one-game rating events, so those divisions update per game. ` +
  `Every subject that has ever finished a season inside the top 25 gets a line — ` +
  `__TRENDN__ of them depending on the view. Keeping season-end eligibility ` +
  `prevents a small tournament from qualifying its entire field; the plotted ` +
  `ratings themselves are not reduced to seasons. Consecutive event ratings ` +
  `are connected directly. Move across the chart to rank the sidebar at the ` +
  `nearest event; click the chart to lock that snapshot, then choose Latest to ` +
  `resume scrubbing. Hover a point for its event details. Hover a line or legend ` +
  `row to isolate it; click a legend row to pin it, and click a name to open its ` +
  `full history. The sidebar includes each subject from their first event through ` +
  `their final event in the selected division. Between appearances, a subject ` +
  `remains current only when another later rating event exists in that scope. ` +
  `"Above event median" ` +
  `subtracts the median post-event rating of every rated subject who participated ` +
  `in that same source event. Narrowing the division keeps only events in it — ` +
  `__MULTIDIV__ club identities play in more than one, and each is plotted on its ` +
  `own record in whichever division you are looking at. Distinct source events ` +
  `remain distinct even when a tournament name or date repeats across divisions. ` +
  `Gender works the other way and selects whole people, since nobody changes ` +
  `group between events; it is inert for clubs and coaches. Both controls narrow the ` +
  `population before season-end top-25 eligibility is computed. All ${NDIV} ` +
  `divisions share one rating scale, bridged by the ${GENDER_NOTE}`;

function eventNotes() {
$('#enote').innerHTML =
  `Club Nationals from 2005–2010 are results only. Club ratings start with 2011 Nationals. ` +
  `Every event in the corpus with a completed game, plus scheduled future ` +
  `events whose games have not started: ${EVS.length.toLocaleString()} across ` +
  `${ESER.length.toLocaleString()} tournament series. Click a row for that ` +
  `event's pools and bracket, and for the other years the same tournament has ` +
  `run. <b>Editions</b> counts the instances on record — the same tournament ` +
  `in another division counts, since a Sectional's men's and women's halves are ` +
  `one weekend run twice. The champion is the winner of the championship ` +
  `bracket's final where the schedule names one; events that finished on pool ` +
  `play, or whose stage labels name no final, show a dash. Regions are inferred ` +
  `from the event venue's state using the division's USA Ultimate region map.`;

$('#enote').innerHTML +=
  ` <b>Field</b> is the average Elo in the room: how hard the tournament was ` +
  `to be at, from who turned up rather than from what the event is called. A ` +
  `Regional can outrank a Nationals feeder, and Florida Warm Up outranks the ` +
  `championship it feeds. Each club is counted at <b>the rating it walked in ` +
  `with</b> — its last result before the event started — so nothing done at ` +
  `the event, or after it, moves the number, and a club with no rating yet is ` +
  `left out rather than guessed at. The average is taken against half a ` +
  `Nationals field of merely typical clubs, which barely touches a 16-team ` +
  `draw and drags a two-team showcase most of the way back to ordinary: two ` +
  `results are not evidence of a tournament.<br>` +
  `<b>The bars are per division</b>, pinned at both ends to that division's ` +
  `own record. <span class="fs fsS">S</span> is the <i>weakest national ` +
  `championship in the calibration period</i> (club: 2014 onward) — ` +
  `a thinner championship later becomes the new floor rather than dropping ` +
  `out. <span class="fs fsC">C</span> is its <i>median event</i>, and A and B ` +
  `split the gap. So an S says "the average team here was as strong as the ` +
  `average team at this division's Nationals" and a D says "a below-average ` +
  `field for this division" — the same claims everywhere, at different ` +
  `numbers. ` +
  Object.keys(STRCUT).sort().map(d =>
    `<span style="white-space:nowrap">${esc(EDIVL[d])} ` +
    STRCUT[d].slice(0, 4).map(([at, t]) =>
      `<span class="fs fs${t}">${t}</span>\u2009${at}`).join(' ') +
    `</span>`).join(' \u00b7 ') +
  `. The cut is a label on a continuous number — a high C is a low B — so the ` +
  `rating rides on the chip. A dash is not a D: it means not one club in the ` +
  `field had a rating yet.`;

}

function installView(data, name) {
  switch (name) {
    case 'history': applyHistory(data); if (D.ufa) installUfaHistory(); break;
    case 'staff': Object.assign(H, data); break;
    case 'trends': H.trends = data.trends; HEV = data.events; break;
    case 'tournaments': installEvents(data); break;
    case 'players':
      D.players = data;
      for (const row of data) PBY.set(String(row[8]), row);
      for (const id of PINNED) if (!PBY.has(id)) PINNED.delete(id);
      renderPinSidebar();
      break;
    case 'records':
      GCIX = new Map(data.clubs.map((key, i) => [key, i]));
      H2H = data.games;
      for (const [, , stamp] of H2H) {
        if (!/^\d{4}-\d{2}-\d{2}$/.test(stamp)) continue;
        const year = stamp.slice(0, 4);
        if (stamp > h2hReferenceDate(year)) referenceDates.set(year, stamp);
      }
      // A year without matches uses the latest earlier result.
      let through = '';
      for (const year of [...D.seasons].reverse()) {
        through = h2hReferenceDate(String(year)) || through;
        referenceDates.set(String(year), through);
      }
      referenceDates.set('all', through);
      break;
    case 'ufa': D.ufa = data; installUfaHistory(); break;
    default: D[name] = data;
  }
}

// Re-read the active controls when a file arrives. Ignore duplicate requests
// from keystrokes during the same download.
const waitingViews = new Map();
function viewReady(name, target, resume) {
  const state = tierState('v', name);
  if (state === 'ok') return true;
  if (state === 'fail') {
    $(target).textContent = 'Could not load ' + name + '. Reload to retry.';
    return false;
  }
  $(target).textContent = 'Loading ' + name + '…';
  if (!waitingViews.has(name)) waitingViews.set(name, new Set());
  const callbacks = waitingViews.get(name);
  if (!callbacks.has(resume)) {
    callbacks.add(resume);
    faultTier('v', name, () => { callbacks.delete(resume); resume(); });
  }
  return false;
}

document.documentElement.classList.remove('booting');
drawRankings();
routeHash();
</script>
</html>
"""


if __name__ == "__main__":
    build()
