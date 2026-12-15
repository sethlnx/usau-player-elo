"""Next-tournament college ratings. Never use the target event's roster."""
from collections import defaultdict
from datetime import date, timedelta
import math

DIVISIONS = ("college", "college-d3", "college-women", "college-women-d3")


def cycle(day):
    # Fall 2021 was the delayed 2021 championship season.
    return day.year + int(day.month >= 8 and day.year != 2021)


def program(division, key):
    return (division.removesuffix("-d3"), key)


class CollegeReplay:
    """Read the live player model without creating players or mutating ratings."""

    def __init__(self, con, games, rosters, clubs):
        self.rosters = rosters
        self.clubs = clubs
        self.entries = defaultdict(dict)
        self.ends = {}
        self.starts = {}
        self.events = {}
        for eid, start, end, name, div in con.execute(
                "SELECT event_id,start_date,end_date,name,division FROM events "
                "WHERE division LIKE 'college%' AND start_date IS NOT NULL"):
            if div in DIVISIONS:
                self.events[eid] = (start, end or start, name, div)
        self.games = []
        for g in games:
            eid = g["event_id"]
            if g["division"] not in DIVISIONS or eid not in self.events:
                continue
            a, b = g["home_id"], g["away_id"]
            if a not in clubs or b not in clubs or clubs[a] == clubs[b]:
                continue
            start, end, _, div = self.events[eid]
            self.starts[eid] = start
            self.ends[eid] = end
            for side in (a, b):
                self.entries[eid][program(div, clubs[side])] = side
            self.games.append((eid, clubs[a], clubs[b], g["home_score"], g["away_score"], g["date"]))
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

    def finish_before(self, day):
        for eid in sorted(self.active, key=lambda i: (self.ends[i], i)):
            if self.ends[eid] >= day:
                continue
            for key, side in self.entries[eid].items():
                roster = self.rosters.get(side)
                if roster:
                    self.past[key].append((self.ends[eid], roster))
            self.active.remove(eid)

    def roster_signals(self, key, day, model):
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
            weight = (0.62 ** len(values) * 0.35 ** (cycle(latest) - cycle(played))
                      * min(1., len(roster) / 14) ** 2)
            values.append((rating, len(roster), weight, played.year))
        floor = .8 * max(n for _, n, _, year in values if year == latest.year)
        best = max(r for r, n, _, year in values if year == latest.year and n >= floor)
        weighted = sum(r*w for r, n, w, _ in values) / sum(w for _, _, w, _ in values)
        return (values[0][0], best, weighted, values[0][1], (today-latest).days,
                cycle(today) - cycle(latest))

    def listings(self, day, names):
        """Keep fall and spring teams visible across January's calendar rollover."""
        cutoff = (date.fromisoformat(day) - timedelta(days=365)).isoformat()
        latest = {}
        for eid in sorted(self.ends, key=lambda i: (self.ends[i], i)):
            start, end, name, div = self.events[eid]
            if not cutoff < end <= day:
                continue
            for (_, key), side in self.entries[eid].items():
                size = len(self.rosters.get(side, ()))
                if size:
                    latest[div, key] = dict(division=div, club_key=key, club=names[side],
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
    def __init__(self):
        self.last = None
        self.elo = self.margin = self.fast = self.slow = 0.
        self.results = []
        self.last_played = None

    def ratings(self, day):
        if not self.last:
            return 0., 0., 0., 0.
        years = max(0, cycle(day) - cycle(self.last))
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
    forms = defaultdict(Form)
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


def fit(x, y):
    import numpy as np
    weights = np.zeros(x.shape[1])
    # Ridge logistic regression with no intercept: swapping sides flips odds.
    ridge = 5 * np.eye(len(weights))
    for _ in range(20):
        p = 1 / (1 + np.exp(-x @ weights))
        step = np.linalg.solve((x.T * (p*(1-p))) @ x + ridge,
                               x.T @ (y-p) - ridge @ weights)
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
    groups.update({d: test & known & (divs == d) for d in DIVISIONS})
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


def publish(snapshot, output_dir, scales, listings):
    import csv
    import json
    rows, forms = observations(snapshot)
    report, weights = evaluate(rows)
    names = ("latest", "best", "weighted", "team_elo", "margin", "fast_margin",
             "season_weighted", "size_adjusted", "has_roster", "slow_margin")
    coefficients = {names[i]: round(v, 10) for i, v in weights.items()}
    (output_dir / "college_metrics.json").write_text(
        json.dumps({"weights": coefficients, "scores": report}, indent=2) + "\n")
    today = date.fromisoformat(snapshot["day"])
    by_div = defaultdict(list)
    for row in listings:
        div = row["division"]
        key = program(div, row["club_key"])
        form = forms[key]
        if not form.last:
            continue
        roster = snapshot["current"].get(key)
        features = signals(form, roster, today)
        # A common offset cancels from every intra-division prediction.
        logit = sum(features[i]*w for i, w in weights.items()) - weights[8]
        rating = 1400 + scales[div]*logit/math.log(10)
        recent = [v for d, v in form.results if cycle(d) == cycle(today)][-10:]
        record = f"{recent.count(1.)}–{recent.count(0.)}" if recent else "—"
        if .5 in recent:
            record += f"–{recent.count(.5)}"
        evidence = ("Prior season" if not recent else
                    "Partial roster" if not roster or roster[3] < 10 else
                    "Limited" if len(recent) < 7 or (today-form.last).days > 90 else "Recent")
        row.update(elo=round(rating, 1), last_played=form.last_played,
                   record=record, evidence=evidence)
        by_div[div].append(row)
    with (output_dir / "college_strength.csv").open("w", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=[
            "rank", "club", "club_key", "division", "elo", "roster_size", "season",
            "roster_event", "roster_event_date", "last_played", "record", "evidence"],
            lineterminator="\n")
        writer.writeheader()
        for div in DIVISIONS:
            ordered = sorted(by_div[div], key=lambda r: (-r["elo"], r["club_key"]))
            for rank, row in enumerate(ordered, 1):
                writer.writerow(dict(row, rank=rank))
