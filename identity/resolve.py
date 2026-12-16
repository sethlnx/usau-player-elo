"""Resolve roster name strings to canonical player IDs.

Strategy:
- Normalize names (unicode, whitespace, case).
- A name on two or more teams in the SAME (division, season) collides. It is
  only SPLIT per club when the shards also contradict physically — different
  teams in overlapping date windows, which one body cannot do. Collisions
  without that conflict resolve to a single identity.
- A name appearing in different divisions the same season (college spring +
  club summer) never collides — that's a bridge player, and linking them is
  the whole point of the unified rating. Cross-division links are logged to
  their own review file since they carry the most false-merge risk.
- EXCEPT across gender divisions. USAU's men's divisions (club, college,
  college-d3) and its women's division are not two halves of one career: a
  name in both is two people, so those shards are always split. Mixed bridges
  to either freely, which is what puts every division on one rating scale.
- The date conflict is asymmetric evidence: present, it proves two people;
  absent, it merely fails to disprove them. Same-named players in different
  regions who never coincide therefore merge, and a bad merge corrupts two
  histories where a bad split only loses a link — so every auto-merged
  collision is logged to data/ambiguities.csv for review, and a `block`
  verdict splits one back apart.

Usage: python -m identity.resolve
Writes tables `players` and `roster_players` into data/usau.db, an ambiguity
report at data/ambiguities.csv, and cross-division links at
data/cross_division_links.csv.

Manual review verdicts live in data/link_overrides.csv (norm_name, action,
note, scope, clubs, target, event_ids): action "block" splits that name's
college and club identities (the name match was two different people); an
unscoped "merge" is its inverse and forces one identity for a name the
(division, season) rule called ambiguous. A row with `target` is a scoped
roster spelling correction; `event_ids` limits it to the listed events.
A scoped "merge" joins only the listed divisions and/or canonical clubs for a
name that the gender or collision split would otherwise separate. Use `|`
between scope divisions, clubs, and event IDs. "confirm" marks the bridge
reviewed-OK so audits skip it. See analysis/bridge_audit.py for the review
queue.
"""

import csv
import re
import sqlite3
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "usau.db"
AMBIGUITY_REPORT = DB_PATH.parent / "ambiguities.csv"

# Gender-matching groups. Every division here sits on a Men's or a Women's
# competition level (see scraper.build_db.DIVISIONS), so "has played women's"
# is a division fact, not an inference. Mixed belongs to neither: it is the
# bridge, and a mixed player's group is read off the Pronouns column USAU
# publishes on the roster page.
MENS_DIVISIONS = {"club-men", "college", "college-d3",
                  "masters-men", "grandmasters-men", "greatgrandmasters-men",
                  # New GraphQL-only levels. A single-gender division splits
                  # identity the same way regardless of age or surface: a
                  # "boys" bracket is exclusively male entrants just as
                  # "men" is, and beach draws from the same gendered player
                  # pool as its grass counterpart.
                  "hs-boys", "ms-boys",
                  "ycc-u20-boys", "ycc-u17-boys", "ycc-u15-boys",
                  "beach-men", "beach-masters-men", "beach-grandmasters-men",
                  "beach-greatgrandmasters-men", "league-men"}
WOMENS_DIVISIONS = {"club-women", "college-women", "college-women-d3",
                    "masters-women", "grandmasters-women", "greatgrandmasters-women",
                    "hs-girls", "ms-girls",
                    "ycc-u20-girls", "ycc-u17-girls", "ycc-u15-girls",
                    "beach-women", "beach-masters-women", "beach-grandmasters-women",
                    "beach-greatgrandmasters-women"}
MIXED_DIVISIONS = {"club-mixed", "masters-mixed", "grandmasters-mixed",
                   "greatgrandmasters-mixed",
                   "college-mixed", "hs-mixed", "ms-mixed",
                   "ycc-u20-mixed", "ycc-u17-mixed", "ycc-u15-mixed",
                   "beach-mixed", "beach-masters-mixed", "beach-grandmasters-mixed",
                   "beach-greatgrandmasters-mixed", "beach-legends-mixed",
                   "league-mixed"}

# USAU youth "boys" brackets are frequently OPEN: many states and YCC programs
# run a single high-school bracket and girls enter it. A girls' entry there is
# therefore not proof of male entry the way "men" is, which is what the
# open-bracket exemption in main() turns on. Adult men's divisions are not
# affected and never qualify for that exemption.
YOUTH_MENS_DIVISIONS = {"hs-boys", "ms-boys",
                        "ycc-u20-boys", "ycc-u17-boys", "ycc-u15-boys"}


def division_gender(division: str) -> str | None:
    if division in MENS_DIVISIONS:
        return "m"
    if division in WOMENS_DIVISIONS:
        return "w"
    return None


def pronoun_gender(pronouns: str | None) -> str | None:
    """'H' -> m, 'S/T' -> w, anything ambiguous or absent -> None.

    USAU stores the roster Pronouns column as slash-joined initials: H(e),
    S(he), T(hey), Z(e). Only a clean he-or-she reading is used. 'T' alone,
    the Z forms and the 42 rows carrying both H and S say nothing about which
    gender-matching ratio the player counts against, so they stay unknown
    rather than being guessed into a bucket.
    """
    if not pronouns:
        return None
    tokens = {t.strip().upper() for t in pronouns.split("/") if t.strip()}
    has_h, has_s = "H" in tokens, "S" in tokens
    if has_h and not has_s:
        return "m"
    if has_s and not has_h:
        return "w"
    return None


# First-name likelihood fallback, applied only after division and pronoun
# evidence are exhausted. Both thresholds were measured, not picked: see the
# note at the call site in main().
NAME_MIN_SIGHTINGS = 5
NAME_MIN_SHARE = 0.95


def first_name(display_name: str) -> str:
    """ASCII-folded lowercase first token — the key the prior is built on."""
    s = unicodedata.normalize("NFKD", display_name)
    s = s.encode("ascii", "ignore").decode().strip().lower()
    parts = s.split()
    return parts[0] if parts else ""


def name_gender(name_counts, class_total, fn: str) -> str | None:
    """P(first name | gender) vote, or None when the name is too rare or mixed.

    Compares likelihoods rather than the raw male share so the 83/17 class
    imbalance of the labelled pool cannot drag every borderline name male.
    """
    seen = name_counts.get(fn)
    if not seen or seen["m"] + seen["w"] < NAME_MIN_SIGHTINGS:
        return None
    lm = seen["m"] / max(class_total["m"], 1)
    lw = seen["w"] / max(class_total["w"], 1)
    if lm + lw == 0:
        return None
    gender, share = ("m", lm / (lm + lw)) if lm >= lw else ("w", lw / (lm + lw))
    return gender if share >= NAME_MIN_SHARE else None


SCHEMA = """
DROP TABLE IF EXISTS players;
DROP TABLE IF EXISTS roster_players;
CREATE TABLE players (
    player_id INTEGER PRIMARY KEY,
    display_name TEXT NOT NULL,
    norm_name TEXT NOT NULL,
    ambiguous INTEGER DEFAULT 0,
    gender TEXT NOT NULL DEFAULT '',
    gender_source TEXT NOT NULL DEFAULT ''
);
CREATE TABLE roster_players (
    event_team_id TEXT NOT NULL,
    name TEXT NOT NULL,
    player_id INTEGER NOT NULL REFERENCES players(player_id),
    PRIMARY KEY (event_team_id, name)
);
"""


def norm_name(name: str) -> str:
    """Normalized match key, with diacritics folded.

    An accent is a data-entry choice, not an identity signal — 'Zachary
    Hébert' (2025) and 'Zachary Hebert' (2026) are one player on one club,
    split into two careers by the accent alone. Folding is safe because the
    splits a name appearing on multiple clubs in a season, so a fold can only
    merge within a single club-season, never across two people on two clubs.
    """
    s = unicodedata.normalize("NFKD", name)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[.’']", "", s)          # periods and apostrophes
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s


# Clubs entered under inconsistent names across seasons. Keyed on the normalized
# (lowercased, seed-stripped) variant -> canonical display name. This is the
# club-level analogue of the player alias table; extend as more are found.
CLUB_ALIASES = {
    "rhino": "Rhino Slam!",   # Portland Rhino Slam! registered as "Rhino" in 2025
    # Eugene's Dark Star registered as "Dark Star-D" in 2023-24. Same city, no
    # concurrent "Dark Star" entry either year, and 15-19 shared players across
    # each naming boundary. Left unmerged it split six careers in two
    # (Wayte, Moll, Bosworth, Anderson, Koenigsberg, Dillender-Kinast).
    "dark star-d": "Dark Star",
}


def canonical_club(full_name: str | None, display_name: str | None) -> str:
    """Display-cased club name with cross-season aliases merged.

    Single source of truth for club identity: the player resolver (via
    norm_club below), the team rankings, and the time series all route club
    names through here, so an alias added to CLUB_ALIASES takes effect in
    every place a club is grouped — including which players count as teammates.
    """
    s = (full_name or display_name or "?").strip()
    s = re.sub(r"\s*\(\d+\)\s*$", "", s)       # seed suffix
    s = re.sub(r"\s+", " ", s)
    return CLUB_ALIASES.get(s.lower(), s)


def norm_club(full_name: str | None, display_name: str | None) -> str:
    """Normalized (lowercased) canonical club key for identity matching."""
    return canonical_club(full_name, display_name).lower()


def school_base(club: str) -> str:
    """The school in a youth club key, before any squad or mascot suffix.

    'durham school of the arts (scoober doo)' -> 'durham school of the arts'
    'lakeside high school-jv (lakeside hs vikings)' -> 'lakeside high school'

    Deliberately exact after that trim: it is the evidence the open-bracket
    exemption rests on, so a near-match must NOT pass. 'east chapel hill' and
    'east chapel hill high school' stay distinct, costing recall to keep two
    same-named people from being fused on a loose school match.
    """
    return re.split(r"\s*[-(]", club)[0].strip()


def load_overrides(path: Path) -> dict[str, str]:
    """norm_name -> action ('block' | 'confirm') from the review file."""
    if not path.exists():
        return {}
    with open(path, newline="") as f:
        return {norm_name(r["norm_name"]): r["action"].strip().lower()
                for r in csv.DictReader(f) if r.get("norm_name")}



def load_scoped_aliases(
        path: Path,
) -> dict[str, tuple[str, set[int], set[str], set[str]]]:
    """Return reviewed raw-name -> canonical-name roster corrections.

    Each correction may be limited by event ID, division, and canonical club.
    The scope is intentionally explicit so a nickname correction cannot merge
    a separate same-named player elsewhere in the corpus.
    """
    if not path.exists():
        return {}
    aliases = {}
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            if (row.get("action") or "").strip().lower() != "merge":
                continue
            target = norm_name(row.get("target") or "")
            if not target:
                continue
            source = norm_name(row.get("norm_name") or "")
            events = {int(v) for v in (row.get("event_ids") or "").split("|")
                      if v.strip().isdigit()}
            divisions = {v.strip() for v in (row.get("scope") or "").split("|")
                         if v.strip()}
            clubs = {norm_club(v, v) for v in (row.get("clubs") or "").split("|")
                     if v.strip()}
            if source:
                aliases[source] = (target, events, divisions, clubs)
    return aliases

def load_merge_scopes(path: Path) -> dict[str, dict[str, dict[str, tuple]]]:
    """Return scoped merge groups indexed by normalized division or club."""
    if not path.exists():
        return {}
    out = defaultdict(lambda: {"divisions": {}, "clubs": {}})
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            if (row.get("action") or "").strip().lower() != "merge":
                continue
            nname = norm_name(row.get("norm_name", ""))
            divisions = tuple(sorted({d.strip() for d in
                                      (row.get("scope") or "").split("|")
                                      if d.strip()}))
            clubs = tuple(sorted({norm_club(c, c) for c in
                                  (row.get("clubs") or "").split("|")
                                  if c.strip()}))
            if not nname or (len(divisions) < 2 and len(clubs) < 2):
                continue
            group = ("scoped-merge", divisions, clubs)
            for division in divisions:
                out[nname]["divisions"][division] = group
            for club in clubs:
                out[nname]["clubs"][club] = group
    return dict(out)


def has_date_conflict(windows: list[tuple[str, str, str, int]]) -> bool:
    """True if two DIFFERENT clubs at DIFFERENT events hold overlapping dates.

    One body cannot be at two tournaments the same weekend, so such a clash
    proves the name covers at least two people. `windows` is
    (club, start, end, event_id); end falls back to start for single-day events.

    Pairs inside the SAME event are ignored. Being listed on two rosters at one
    tournament is an administrative artifact — a player entered on both a club's
    main and B squad, or a duplicate entry — not evidence of two humans. Counting
    those split 159 names that nothing else separates (37% of all splits),
    stranding 3,408 games: Ben Thoennes appears on both Dark Star and Oregon
    Eruption! at Eugene Summer Solstice 2019, which shattered a 331-game career
    into four shards of 184/89/65/6.

    O(n log n) by start date — only adjacent-in-time pairs can overlap once
    sorted, but a long multi-day event can straddle several later ones, so the
    inner scan runs until the next start clears the running max end.
    """
    ws = sorted((s, e or s, c, ev) for c, s, e, ev in windows)
    for i, (_, end_i, club_i, ev_i) in enumerate(ws):
        for start_j, _, club_j, ev_j in ws[i + 1:]:
            if start_j > end_i:
                break
            if club_j != club_i and ev_j != ev_i:
                return True
    return False


def retain_ids(overlap):
    """Assign each old ID once, prioritizing the largest shared roster history.

    Only relabel identities *after* resolution. A name collision may split an
    old ID, or an override merge several; neither should renumber bystanders.
    """
    retained, used = {}, set()
    for key, pid in sorted(overlap, key=lambda pair: (-overlap[pair], pair[1], pair[0])):
        if key not in retained and pid not in used:
            retained[key] = pid
            used.add(pid)
    return retained


def main():
    con = sqlite3.connect(DB_PATH)
    overrides = load_overrides(AMBIGUITY_REPORT.parent / "link_overrides.csv")
    aliases = load_scoped_aliases(AMBIGUITY_REPORT.parent / "link_overrides.csv")
    merge_scopes = load_merge_scopes(AMBIGUITY_REPORT.parent / "link_overrides.csv")
    blocked = {n for n, a in overrides.items() if a == "block"}
    scoped_names = set(merge_scopes)
    merged = {n for n, a in overrides.items()
              if a == "merge" and n not in scoped_names}
    # Event-team ID + source roster name is stable across replays. Do not
    # depend on scan order: one new split otherwise shifts every later ID.
    prior = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='roster_players'").fetchone()
    last_id = (con.execute("SELECT COALESCE(MAX(player_id), 0) FROM players").fetchone()[0]
               if prior else 0)
    join = ("LEFT JOIN roster_players rp ON rp.event_team_id=re.event_team_id "
            "AND rp.name=re.name" if prior else "")
    rows = con.execute(f"""
        SELECT re.event_team_id, re.name, et.full_name, et.display_name,
               ev.season, ev.division, ev.start_date, ev.end_date, ev.event_id,
               re.pronouns, {"rp.player_id" if prior else "NULL"}
        FROM roster_entries re
        JOIN event_teams et ON et.event_team_id = re.event_team_id
        JOIN events ev ON ev.event_id = et.event_id
        {join}
    """).fetchall()

    # norm_name -> (division, season) -> set of clubs; and every roster row
    appearances = defaultdict(lambda: defaultdict(set))
    divisions_of = defaultdict(set)   # nname -> {division}, for the bridge log
    windows = defaultdict(list)   # nname -> [(club, start, end, event_id)]
    roster_rows = []  # (event_team_id, raw_name, nname, club, season, division, pg, old_id)
    display_for = {}
    # nname -> {'m','w'} from DIVISION play only, which is the hard evidence.
    genders_of = defaultdict(set)
    # Evidence for the open-bracket exemption below: the schools a name entered
    # under on the youth BOYS side and on the WOMEN'S side, and whether it ever
    # played an adult men's division, which disqualifies it outright.
    boys_schools = defaultdict(set)
    womens_schools = defaultdict(set)
    adult_mens = set()
    for (etid, raw_name, full_name, disp, season, division,
         start_date, end_date, event_id, pronouns, old_id) in rows:
        raw_nname = norm_name(raw_name)
        club = norm_club(full_name, disp)
        if not raw_nname:
            continue
        alias = aliases.get(raw_nname)
        if alias is not None:
            target, event_ids, divisions, clubs = alias
            if ((event_ids and event_id not in event_ids)
                    or (divisions and division not in divisions)
                    or (clubs and club not in clubs)):
                alias = None
        nname = alias[0] if alias is not None else raw_nname
        canonical_display = (nname.title() if alias is not None else
                             re.sub(r"\s+", " ", raw_name).strip())
        appearances[nname][(division, season)].add(club)
        divisions_of[nname].add(division)
        dg = division_gender(division)
        if dg:
            genders_of[nname].add(dg)
        if division in YOUTH_MENS_DIVISIONS:
            boys_schools[nname].add(school_base(club))
        elif division in MENS_DIVISIONS:
            adult_mens.add(nname)
        elif division in WOMENS_DIVISIONS:
            womens_schools[nname].add(school_base(club))
        if start_date:
            windows[nname].append((club, start_date, end_date, event_id))
        roster_rows.append((etid, raw_name, nname, club, season, division,
                            pronoun_gender(pronouns), old_id))
        display_for.setdefault(nname, canonical_display)

    # A name played in BOTH a men's division and the women's division is two
    # people, not a bridge — no body is eligible for both series. Their shards
    # are split by gender group, and their mixed rows are routed by the roster
    # page's own Pronouns column. Mixed rows that pronouns cannot place get a
    # third shard: guessing would corrupt a real career, while an unplaced
    # shard only loses the link (see the asymmetry note below).
    split_gender = {n for n, gs in genders_of.items() if len(gs) > 1}

    # EXCEPT where the men's side is an open youth bracket. 1,496 of the raw
    # gender splits have no adult men's play at all, and splitting those cuts a
    # woman's career in half: Sadie Jezierski's 13-game Westfield High School
    # shard is severed from her 250-game XIST and 315-game Pawnee Rangers
    # careers, and 440 of the 770 rated shards this produces fall under the
    # site's minimum-games cutoff, so they vanish from the table entirely.
    #
    # The test is deliberately narrow. The SAME SCHOOL must appear on both the
    # boys and the women's side — near-proof rather than inference — and any
    # adult men's appearance disqualifies the name outright. That is 470 names.
    # The looser "two or more women's divisions" reading would reach 762, but
    # it rests on inference about who plays what, so it is not taken here.
    open_bracket = {n for n in split_gender
                    if n not in adult_mens
                    and boys_schools[n] & womens_schools[n]}
    split_gender -= open_bracket

    # ambiguous = 2+ clubs within the SAME (division, season). Cross-division
    # same-season appearances are bridge players, not collisions.
    #
    # Ambiguity is career-wide by construction: the split key is (name, club),
    # so one colliding season splits every OTHER season too, even the clean
    # ones. 86% of ambiguous names were unambiguous in at least one
    # division-season, so the raw rule over-splits badly.
    #
    # So a raw collision only SPLITS when the shards also contradict physically
    # — different teams in overlapping date windows. Multi-club seasons without
    # that (a youth or fifth-year player on several summer rosters, a name
    # entered under two spellings of one club) collapse to one identity, which
    # stops the shards from re-debuting at the division base and re-burning a
    # provisional window each. Note the asymmetry this accepts: a conflict
    # PROVES two people, while its absence only fails to disprove them, so
    # two same-named players in different regions who never coincide now merge
    # wrongly. Reviewed `block` verdicts are the correction for those.
    raw_ambiguous = {
        nname for nname, scopes in appearances.items()
        if any(len(clubs) > 1 for clubs in scopes.values())
    }
    conflicting = {n for n in raw_ambiguous if has_date_conflict(windows[n])}
    ambiguous_names = conflicting - merged

    con.executescript(SCHEMA)
    player_ids: dict[tuple, int] = {}   # identity key -> player_id
    display_of: dict[int, str] = {}     # player_id -> display name, for the name prior

    def player_key(nname: str, club: str, division: str, pg: str | None) -> tuple:
        scopes = merge_scopes.get(nname, {})
        scoped_merge = scopes.get("clubs", {}).get(club)
        if scoped_merge is None:
            scoped_merge = scopes.get("divisions", {}).get(division)
        if scoped_merge is not None:
            key = (nname, "scoped-merge", scoped_merge)
        elif nname in ambiguous_names:
            key = (nname, club)
        elif nname in blocked:          # reviewed: college/club are two people
            key = (nname, division)
        elif nname in merged:
            key = (nname,)
        elif nname in split_gender:
            key = (nname, division_gender(division) or pg or "?")
        else:
            key = (nname,)

        return key

    overlap = Counter()
    for _, _, nname, club, _, division, pg, old_id in roster_rows:
        if old_id is not None:
            overlap[player_key(nname, club, division, pg), old_id] += 1
    retained = retain_ids(overlap)
    del overlap

    # Gender-matching evidence per resolved identity. Division play is
    # decisive: any women's-division appearance makes a player female-matching,
    # any men's-division appearance male-matching, and the split above
    # guarantees no identity now holds both. Mixed-only players fall back to
    # the pronoun majority across their roster rows, and stay unknown when
    # that is silent or contradictory.
    seen = set()
    div_evidence: dict[int, set] = defaultdict(set)
    pro_evidence: dict[int, list] = defaultdict(list)
    for etid, raw_name, nname, club, season, division, pg, _ in roster_rows:
        key = player_key(nname, club, division, pg)
        if key not in player_ids:
            if key not in retained:
                last_id += 1
            pid = retained.get(key, last_id)
            con.execute(
                "INSERT INTO players (player_id, display_name, norm_name, ambiguous) VALUES (?,?,?,?)",
                (pid, display_for[nname], nname, int(nname in ambiguous_names)))
            player_ids[key] = pid
            display_of[pid] = display_for[nname]
        pid = player_ids[key]
        dg = division_gender(division)
        # An open youth bracket is not male evidence for the girls playing in
        # it; without this their div_evidence holds both 'm' and 'w' and the
        # identity falls through to the first-name prior instead of resolving
        # to 'w' off their women's-division play.
        if dg == "m" and nname in open_bracket and division in YOUTH_MENS_DIVISIONS:
            dg = None
        if dg:
            div_evidence[pid].add(dg)
        elif pg:
            pro_evidence[pid].append(pg)
        if (etid, raw_name) not in seen:
            seen.add((etid, raw_name))
            con.execute(
                "INSERT OR IGNORE INTO roster_players (event_team_id, name, player_id) VALUES (?,?,?)",
                (etid, raw_name, pid))

    genders, sources = {}, {}
    for pid in player_ids.values():
        dg = div_evidence.get(pid, set())
        if len(dg) == 1:
            genders[pid], sources[pid] = next(iter(dg)), "division"
            continue
        votes = pro_evidence.get(pid, [])
        m, w = votes.count("m"), votes.count("w")
        g = "m" if m > w else "w" if w > m else ""
        genders[pid] = g
        sources[pid] = "pronouns" if g else ""

    # Third pass, for mixed-only players USAU published no pronouns for: a
    # first-name likelihood learned from the players the first two passes DID
    # place. 11,010 identities reach here, and dropping them all would empty
    # the site's gender filter of a tenth of the corpus.
    #
    # It must be a LIKELIHOOD, P(name | gender), not the raw share of a name
    # that is male. The labelled pool is 83% men, so a posterior threshold
    # passes male names trivially and female names almost never: it placed the
    # unplaced at 4.7 men per woman. Dividing by each class's total removes
    # that, and the calibration check is external — mixed rosters are
    # gender-balanced by USAU's ratio rules, so the answer should come out near
    # even. It does: 1.09 men per woman.
    #
    # Held out on a BALANCED half of the labelled pool (balanced for the same
    # reason), min 5 sightings and a 0.95 likelihood share score 98.6% accurate
    # at 63% coverage; on the real unplaced population it places 72%. The other
    # 3,124 keep gender='' and show only under "all genders" — a rare first
    # name is not evidence of anything.
    name_counts, class_total = defaultdict(Counter), Counter()
    for pid, g in genders.items():
        if g:
            name_counts[first_name(display_of[pid])][g] += 1
            class_total[g] += 1
    for pid, g in genders.items():
        if g:
            continue
        guess = name_gender(name_counts, class_total, first_name(display_of[pid]))
        if guess:
            genders[pid], sources[pid] = guess, "name"
    con.executemany("UPDATE players SET gender=?, gender_source=? WHERE player_id=?",
                    [(g, sources[pid], pid) for pid, g in genders.items() if g])
    con.commit()

    # Every raw collision is logged, split or not: the auto-merged ones are now
    # the false-merge risk and need review more than the split ones do.
    with open(AMBIGUITY_REPORT, "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["norm_name", "verdict", "division", "season", "clubs"])
        for nname in sorted(raw_ambiguous):
            verdict = "split" if nname in ambiguous_names else "auto-merged"
            for (division, season), clubs in sorted(appearances[nname].items()):
                if len(clubs) > 1:
                    w.writerow([nname, verdict, division, season,
                                "; ".join(sorted(clubs))])

    # bridge players: same (unambiguous) name in two or more divisions -> one
    # identity. Highest false-merge risk in the system, so log every one for
    # review. Gender-split names are excluded: they are no longer one identity.
    bridge_report = AMBIGUITY_REPORT.parent / "cross_division_links.csv"
    n_bridges = 0
    with open(bridge_report, "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["norm_name", "divisions", "teams", "review"])
        for nname in sorted(divisions_of):
            if (len(divisions_of[nname]) > 1 and nname not in ambiguous_names
                    and nname not in blocked and nname not in split_gender):
                teams = sorted({c for _k, cs in appearances[nname].items()
                                for c in cs})
                w.writerow([nname, "; ".join(sorted(divisions_of[nname])),
                            "; ".join(teams), overrides.get(nname, "")])
                n_bridges += 1

    n_players = con.execute("SELECT count(*) FROM players").fetchone()[0]
    n_links = con.execute("SELECT count(*) FROM roster_players").fetchone()[0]
    by_gender = dict(con.execute(
        "SELECT gender, count(*) FROM players GROUP BY gender"))
    print(f"{n_players} players, {n_links} roster links; "
          f"{len(raw_ambiguous)} name collisions -> {len(ambiguous_names)} split "
          f"per-club on a same-weekend conflict, "
          f"{len(raw_ambiguous) - len(ambiguous_names)} auto-merged; "
          f"{len(split_gender)} names split across men's/women's "
          f"({len(open_bracket)} exempted as open youth brackets); "
          f"{n_bridges} cross-division bridge players\n"
          f"gender-matching: {by_gender.get('m', 0)} male, "
          f"{by_gender.get('w', 0)} female, {by_gender.get('', 0)} unknown "
          f"(by " + ", ".join(
              f"{src or 'none'} {n}" for src, n in con.execute(
                  "SELECT gender_source, count(*) FROM players "
                  "WHERE gender<>'' GROUP BY gender_source ORDER BY 2 DESC")) + ")\n"
          f"reports: {AMBIGUITY_REPORT}, {bridge_report}")
    con.close()


if __name__ == "__main__":
    main()
