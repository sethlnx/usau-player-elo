"""Next-event team ratings. Never use the target event's roster."""
from collections import defaultdict
from datetime import date, timedelta
import math

COLLEGE = ("college", "college-d3", "college-women", "college-women-d3")


PRO = {"ufa", "pul", "wul"}


def cycle(day, division="college"):
    if not division.startswith(("college", "hs-", "ms-")):
        return day.year
    # Fall 2021 was the delayed 2021 championship season.
    return day.year + int(day.month >= 8 and (day.year != 2021 or not division.startswith("college")))


def program(division, key):
    return (division.removesuffix("-d3"), key)


class TeamReplay:
    """Read the live player model without creating players or mutating ratings."""

    def __init__(self, con, games, rosters, clubs, external=None):
        self.rosters = rosters
        self.entries = defaultdict(dict)
        self.ends = {}
        self.starts = {}
        self.names = {}
        self.events = {}
        for eid, start, end, name, div in con.execute(
                "SELECT event_id,start_date,end_date,name,division FROM events "
                "WHERE start_date IS NOT NULL"):
            self.events[eid] = (start, end or start, name, div)
        self.games = []
        # Keep source IDs for USAU. Imported tournaments use negative IDs.
        # Pro season IDs are too coarse: each fixture is its own prediction.
        imported = external.event_info if external else {}
        next_id = min([0, *imported]) - 1
        for g in games:
            eid, div = g["event_id"], g["division"]
            a, b = g["home_id"], g["away_id"]
            if a not in clubs or b not in clubs or clubs[a] == clubs[b]:
                continue
            played = g["date"] or g["sort"][0]
            if div in PRO:
                eid = next_id
                next_id -= 1
                self.events[eid] = (played, played, g.get("event_name") or
                                    f"{div.upper()} {played}", div)
            elif eid in imported:
                name, start, _, _ = imported[eid]
                # The shared external metadata has no end date. Hold every
                # result until the last scored fixture in this event.
                start = start if len(start) == 10 else played
                prev = self.events.get(eid, (start, played))
                self.events[eid] = (min(prev[0], played), max(prev[1], played), name, div)
            elif eid not in self.events:
                continue
            start, end, _, div = self.events[eid]
            self.starts[eid], self.ends[eid] = start, end
            for side, label in ((a, "home_name"), (b, "away_name")):
                self.entries[eid][program(div, clubs[side])] = side
                if g.get(label):
                    self.names[side] = g[label]
                elif external and clubs[side] in external.team_names:
                    self.names[side] = external.team_names[clubs[side]][1]
            self.games.append((eid, clubs[a], clubs[b], g["home_score"], g["away_score"], played))
        self.pending = sorted(self.starts, key=lambda i: (self.starts[i], i), reverse=True)
        self.past = defaultdict(list)
        self.features = {}
        self.active = set()

    def before_day(self, day, model):
        while self.pending and self.starts[self.pending[-1]] <= day:
            eid = self.pending.pop()
            start = self.starts[eid]
            self.finish_before(start)
            self.features[eid] = {
                key: self.roster_signals(key, start, model)
                for key in self.entries[eid]}
            self.active.add(eid)

    def real_roster(self, side):
        return [pid for pid in self.rosters.get(side, ()) if not str(pid).startswith("ghost:")]

    def finish_before(self, day):
        for eid in sorted(self.active, key=lambda i: (self.ends[i], i)):
            if self.ends[eid] >= day:
                continue
            for key, side in self.entries[eid].items():
                roster = self.real_roster(side)
                if roster:
                    self.past[key].append((self.ends[eid], roster))
            self.active.remove(eid)

    def roster_signals(self, key, day, model):
        division = key[0] if isinstance(key, tuple) else "college"
        history = self.past[key]
        if not history:
            return None
        today = date.fromisoformat(day)
        latest = date.fromisoformat(history[-1][0])
        values = []
        for stamp, roster in reversed(history):
            played = date.fromisoformat(stamp)
            if (latest - played).days > 400:
                break
            # Use player Elo as it stands before the opening game of the day.
            assert all(pid in model.players for pid in roster)
            rating = model.team_rating(roster)
            weight = (0.62 ** len(values) * 0.35 ** (cycle(latest, division) - cycle(played, division))
                      * min(1., len(roster) / 14) ** 2)
            values.append((rating, len(roster), weight, played.year))
        floor = .8 * max(n for _, n, _, year in values if year == latest.year)
        best = max(r for r, n, _, year in values if year == latest.year and n >= floor)
        weighted = sum(r*w for r, n, w, _ in values) / sum(w for _, _, w, _ in values)
        return (values[0][0], best, weighted, values[0][1], (today-latest).days,
                cycle(today, division) - cycle(latest, division))

    def listings(self, day, names):
        """Keep fall and spring teams visible across January's calendar rollover."""
        cutoff = (date.fromisoformat(day) - timedelta(days=365)).isoformat()
        latest = {}
        for eid in sorted(self.ends, key=lambda i: (self.ends[i], i)):
            start, end, name, div = self.events[eid]
            if not cutoff < end <= day:
                continue
            for (_, key), side in self.entries[eid].items():
                if key.startswith("wfdf-national:"):
                    continue
                size = len(self.real_roster(side))
                if size or div not in COLLEGE:
                    latest[div, key] = dict(division=div, club_key=key, club=names.get(side) or self.names[side],
                                            roster_event=name, roster_event_date=start,
                                            season=start[:4], roster_size=size)
        return list(latest.values())

    def snapshot(self, model, day):
        self.finish_before((date.fromisoformat(day) + timedelta(days=1)).isoformat())
        completed = {i: self.events[i] for i, end in self.ends.items() if end <= day}
        return dict(events=completed, games=self.games,
                    features=self.features, day=day,
                    current={key: self.roster_signals(key, day, model) for key in self.past})


class Form:
    def __init__(self, division="college"):
        self.division = division
        self.last = None
        self.elo = self.margin = self.fast = self.slow = 0.
        self.results = []
        self.last_played = None

    def ratings(self, day):
        if not self.last:
            return 0., 0., 0., 0.
        years = max(0, cycle(day, self.division) - cycle(self.last, self.division))
        return self.elo * .75**years, self.margin * .8**years, self.fast * .55**years, self.slow * .85**years

    def update(self, day, ratings, outcome):
        self.elo, self.margin, self.fast, self.slow = ratings
        self.last = day
        self.results.append((day, outcome))


def team_update(a, b, day, hs, vs):
    """Standard Elo plus slower and faster opponent-adjusted score margins."""
    left, right = a.ratings(day), b.ratings(day)
    result = 1. if hs > vs else 0. if hs < vs else .5
    expected = 1 / (1 + math.exp(right[0] - left[0]))
    margin = (hs-vs) / (hs+vs)
    delta = (.35 * (result-expected),
             .45 * (margin - math.tanh((left[1]-right[1])/2)),
             .95 * (margin - math.tanh((left[2]-right[2])/2)),
             .16 * (margin - math.tanh((left[3]-right[3])/2)))
    a.update(day, [x+d for x, d in zip(left, delta)], result)
    b.update(day, [x-d for x, d in zip(right, delta)], 1-result)


def signals(form, roster, day):
    elo, margin, fast, slow = form.ratings(day)
    if roster:
        last, best, weighted, size, age, years = roster
        recent = (weighted-1400)/100 * .7**years
        reliable = min(1, size/14) ** 2
    else:
        last = best = weighted = 1400
        recent = reliable = 0.
    return ((last-1400)/100, (best-1400)/100, (weighted-1400)/100,
            elo, margin, fast, recent, recent*reliable, float(roster is not None), slow)


def observations(snapshot):
    """Freeze all teams at event start. Release results only after event end."""
    forms = {}
    games = defaultdict(list)
    for eid, a, b, hs, vs, played in snapshot["games"]:
        games[eid].append((a, b, hs, vs, played))
    rows = []
    timeline = []
    for eid, (start, end, name, div) in snapshot["events"].items():
        timeline.extend([(start, 0, eid, div), (end, 1, eid, div)])
    for stamp, finished, eid, div in sorted(timeline):
        day = date.fromisoformat(stamp)
        for a, b, hs, vs, played in games[eid]:
            ka, kb = program(div, a), program(div, b)
            for key in (ka, kb):
                if key not in forms:
                    forms[key] = Form(div)
            if finished:
                team_update(forms[ka], forms[kb], day, hs, vs)
                for key in (ka, kb):
                    forms[key].last_played = max(played, forms[key].last_played or "")
            elif hs != vs:
                r = snapshot["features"][eid]
                home = signals(forms[ka], r[ka], day)
                away = signals(forms[kb], r[kb], day)
                rows.append((eid, stamp, div, int(hs > vs), bool(r[ka] and r[kb]),
                             [x-y for x, y in zip(home, away)]))
    return rows, forms


MODELS = {
    "latest": [0], "best": [1], "weighted": [2], "team_elo": [3],
    "margin": [4, 5], "weighted_team": [2, 3],
    "slow": [9], "blended_margin": [9, 4],
    "simple": [9, 4, 6, 8], "full": [2, 3, 4, 5, 6, 7, 8, 9],
    "combined": [2, 3, 4, 5, 6, 7, 8],
}


def fit(x, y, prior=None, penalty=5):
    import numpy as np
    center = np.zeros(x.shape[1]) if prior is None else prior
    weights = center.copy()
    # Ridge logistic regression with no intercept: swapping sides flips odds.
    ridge = penalty * np.eye(len(weights))
    for _ in range(20):
        p = 1 / (1 + np.exp(-x @ weights))
        step = np.linalg.solve((x.T * (p*(1-p))) @ x + ridge,
                               x.T @ (y-p) - ridge @ (weights-center))
        weights += step
        if abs(step).max() < 1e-8:
            break
    return weights


def metrics(y, logits):
    import numpy as np
    p = 1 / (1 + np.exp(-logits))
    confidence = np.maximum(p, 1-p)
    correct = np.where(logits == 0, .5, (logits > 0) == y)
    calibration = 0.
    for i in range(5, 10):
        mask = (confidence >= i/10) & (confidence < (i+1)/10)
        calibration += abs((confidence[mask]-correct[mask]).sum()) / len(y)
    return {"games": len(y), "log_loss": round(float(np.mean(np.logaddexp(0, logits)-y*logits)), 5),
            "accuracy": round(float(correct.mean()), 5),
            "brier": round(float(np.mean((p-y)**2)), 5),
            "calibration_error": round(float(calibration), 5)}


def evaluate(rows):
    """Select on 2024, refit through 2024, then score fixed 2025–26 holdout."""
    import numpy as np
    years = np.array([int(r[1][:4]) for r in rows])
    months = np.array([int(r[1][5:7]) for r in rows])
    divs = np.array([r[2] for r in rows])
    known = np.array([r[4] for r in rows])
    x = np.array([r[5] for r in rows])
    y = np.array([r[3] for r in rows])
    train = (years >= 2016) & (years < 2024)
    valid = years == 2024
    test = (years >= 2025) & (years <= 2026)
    groups = {"validation": valid & known, "test": test & known,
              "all_test": test, "early": test & known & (months <= 2),
              "fall": test & known & (months >= 8)}
    groups.update({d: test & known & (divs == d) for d in COLLEGE})
    report = {k: {} for k in groups}
    for name, cols in MODELS.items():
        features = x[:, cols]
        first = fit(features[train], y[train])
        final = fit(features[train | valid], y[train | valid])
        for group, mask in groups.items():
            if mask.any():
                coef = first if group == "validation" else final
                report[group][name] = metrics(y[mask], features[mask] @ coef)
        if name == "full":
            weights = dict(zip(cols, final.tolist()))
    return report, weights


FEATURE_NAMES = ("latest", "best", "weighted", "team_elo", "margin", "fast_margin",
                 "season_weighted", "size_adjusted", "has_roster", "slow_margin")


def coefficients(weights):
    return {FEATURE_NAMES[i]: round(v, 10) for i, v in weights.items()}


def evaluate_divisions(rows, divisions_to_rank=()):
    """Estimate division-specific effects, shrinking sparse fits toward a shared prior."""
    import numpy as np
    years = np.array([int(r[1][:4]) for r in rows])
    known = np.array([r[4] for r in rows])
    x = np.array([r[5] for r in rows])
    y = np.array([r[3] for r in rows])
    divisions = np.array([r[2] for r in rows])
    groups = {d: np.flatnonzero(divisions == d) for d in sorted(set(divisions) | set(divisions_to_rank))}
    report = {"divisions": {}, "scores": {}}
    final = {}
    for start, end, period in ((2024, 2024, "validation"), (2025, 2026, "test")):
        train = (years >= 2016) & (years < start)
        test = (years >= start) & (years <= end)
        predictions = {}
        for name in ("latest", "best", "weighted", "team_elo", "blended_margin", "full"):
            cols = MODELS[name]
            features = x[:, cols]
            prior = fit(features[train], y[train])
            logits = np.zeros(len(rows))
            for div, ix in groups.items():
                local = ix[train[ix]]
                weights = fit(features[local], y[local], prior, penalty=40)
                logits[ix] = features[ix] @ weights
                if period == "test" and name == "full":
                    final[div] = dict(zip(cols, weights.tolist()))
                    report["divisions"][div] = {
                        "training_games": len(local), "weights": coefficients(final[div])}
            predictions[name] = logits
        def scores(mask):
            if not mask.any():
                return {}
            return {k: metrics(y[mask], v[mask]) for k, v in predictions.items()}
        report["scores"][period] = scores(test & known)
        report["scores"]["all_" + period] = scores(test)
        if period == "test":
            for div, entry in report["divisions"].items():
                mask = test & (divisions == div)
                entry["test"] = scores(mask & known)
                entry["all_test"] = {k: v for k, v in scores(mask).items()
                                     if k in ("team_elo", "full")}
    return report, final


def publish(snapshot, output_dir, scales, listings):
    import csv
    import json
    rows, forms = observations(snapshot)
    report, college_weights = evaluate([r for r in rows if r[2] in COLLEGE])
    (output_dir / "college_metrics.json").write_text(
        json.dumps({"weights": coefficients(college_weights), "scores": report}, indent=2) + "\n")
    today = date.fromisoformat(snapshot["day"])
    listings = {(r["division"], r["club_key"]): dict(r) for r in listings}
    # EUCS publishes season registrations even when no event scores are
    # available. Only use those rosters for today's table, never the backtest.
    counterparts = {"euf-open": "club-men", "euf-mixed": "club-mixed", "euf-women": "club-women"}
    with (output_dir / "team_elo.csv").open() as source:
        for r in csv.DictReader(source):
            key = r["division"], r["club_key"]
            if key[0] not in counterparts:
                continue
            stamp = r["roster_event_date"]
            if (0 <= (today - date.fromisoformat(stamp)).days < 365
                    and stamp > listings.get(key, {}).get("roster_event_date", "")):
                listings[key] = r
    other, fitted = evaluate_divisions([r for r in rows if r[2] not in COLLEGE],
                                      {d for d, _ in listings if d not in COLLEGE})
    (output_dir / "team_strength_metrics.json").write_text(json.dumps(other, indent=2) + "\n")
    by_div = defaultdict(list)
    for row in listings.values():
        div = row["division"]
        weights = college_weights if div in COLLEGE else fitted[div]
        key = program(div, row["club_key"])
        if div in counterparts:
            # A linked European club can have a newer WUCC appearance.
            world = counterparts[div], key[1]
            if world in forms and (key not in forms or forms[world].last > forms[key].last):
                key = world
        form = forms.get(key) or Form(div)
        roster = snapshot["current"].get(key)
        if div in counterparts and "elo" in row:
            registered = date.fromisoformat(row["roster_event_date"])
            age = (today - registered).days
            if not roster or age < roster[4]:
                rating = float(row["elo"])
                roster = (rating, rating, rating, int(row["roster_size"]), age,
                          cycle(today, div) - cycle(registered, div))
        features = signals(form, roster, today)
        # A common offset cancels from every intra-division prediction.
        logit = sum(features[i]*w for i, w in weights.items()) - weights[8]
        rating = 1400 + scales[div]*logit/math.log(10)
        recent = [v for d, v in form.results if cycle(d, div) == cycle(today, div)][-10:]
        record = f"{recent.count(1.)}–{recent.count(0.)}" if recent else "—"
        if .5 in recent:
            record += f"–{recent.count(.5)}"
        evidence = ("Roster only" if not form.last else
                    "Prior season" if not recent else
                    "Results only" if not roster else
                    "Partial roster" if roster[3] < 10 else
                    "Limited" if len(recent) < 7 or (today-form.last).days > 90 else "Recent")
        row.update(elo=round(rating, 1), last_played=form.last_played or "—",
                   record=record, evidence=evidence)
        by_div[div].append(row)
    for filename, divisions in (("college_strength.csv", COLLEGE),
                                ("team_strength.csv", sorted(set(by_div) - set(COLLEGE)))):
        with (output_dir / filename).open("w", newline="") as out:
            writer = csv.DictWriter(out, fieldnames=[
                "rank", "club", "club_key", "division", "elo", "roster_size", "season",
                "roster_event", "roster_event_date", "last_played", "record", "evidence"],
                lineterminator="\n")
            writer.writeheader()
            for div in divisions:
                ordered = sorted(by_div[div], key=lambda r: (-r["elo"], r["club_key"]))
                for rank, row in enumerate(ordered, 1):
                    writer.writerow(dict(row, rank=rank))
