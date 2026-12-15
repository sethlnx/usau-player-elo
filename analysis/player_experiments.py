"""Walk-forward player experiments against the published Elo and team forecasts."""
from collections import defaultdict
from contextlib import closing
from datetime import date
import math
import sqlite3

from analysis.backtest import DB_PATH, replay
from analysis.rankings import PUBLISHED
from analysis.rating_corpus import load_corpus
from analysis.team_strength import COLLEGE, PRO, TeamReplay
from elo.engine import EloConfig, PlayerElo


CANDIDATES = {
    "baseline": {},
    "rookie": {"rookie": True},
    "uncertainty": {"uncertainty": True},
    "adjusted_margin": {"margin": True},
    "rookie_uncertainty": {"rookie": True, "uncertainty": True},
    "rookie_margin": {"rookie": True, "margin": True},
    "uncertainty_margin": {"uncertainty": True, "margin": True},
    "combined": {"rookie": True, "uncertainty": True, "margin": True},
    "inactivity": {"inactivity_decay": .14, "inactivity_grace_days": 1460},
}


class ExperimentalElo(PlayerElo):
    def __init__(self, cfg):
        super().__init__(cfg)
        self.offset = defaultdict(float)

    def play_game(self, home_roster, away_roster, home_score, away_score,
                  division="club-men", home_team=None, away_team=None):
        p = super().play_game(home_roster, away_roster, home_score, away_score,
                              division, home_team, away_team)
        if home_score + away_score > 0:
            # Online regularized adjusted plus-minus on the margin left
            # unexplained by the pregame Elo gap. The design row is +1/n
            # for teammates and -1/m for opponents. Keep a separate penalty
            # on each player's cumulative correction, centered on zero.
            scale = self.cfg.division_scale.get(division, self.cfg.scale)
            gap = scale * math.log10(p / (1 - p))
            residual = ((home_score - away_score) / (home_score + away_score)
                        - math.tanh(gap / 650))
            for side, sign in ((home_roster, 1), (away_roster, -1)):
                step = sign * 400 * residual / max(10, len(side))
                for pid in side:
                    if str(pid).startswith("ghost:"):
                        continue
                    move = step - .025 * self.offset[pid]
                    self.offset[pid] += move
                    self.players[pid].rating += move
        return p


def run(name, corpus):
    games, rosters, clubs, stats, external = corpus
    with closing(sqlite3.connect(DB_PATH)) as con:
        tracker = TeamReplay(con, games, rosters, clubs, external)
    options = CANDIDATES[name]
    cfg = EloConfig(**{**PUBLISHED,
                       "veteran_prior": options.get("rookie", False),
                       "lineup_uncertainty": options.get("uncertainty", False),
                       "inactivity_decay": options.get("inactivity_decay", 0.),
                       "inactivity_grace_days": options.get("inactivity_grace_days", 90)})
    factory = ExperimentalElo if options.get("margin") else PlayerElo
    records, model = replay("player", games, rosters, clubs, cfg, stats,
                            before_day=tracker.before_day, player_factory=factory)
    return records, tracker.snapshot(model, date.today().isoformat())


def roster_groups(games, rosters, clubs):
    """Identify the first game with a new club from prior appearances only."""
    history = {}
    for g in games:
        movers = rookies = 0
        for side in (g["home_id"], g["away_id"]):
            club = clubs.get(side)
            if not club:
                continue
            for pid in rosters.get(side, ()):
                if str(pid).startswith("ghost:"):
                    continue
                key = (g["division"], pid)
                last, n = history.get(key, (None, 0))
                if n >= 10 and club != last:
                    movers += 1
                if n == 0:
                    rookies += 1
                history[key] = (club, n + 1)
        yield movers, rookies


def player_predictions(records, games, groups):
    for (season, div, day, p, y), game, group in zip(records, games, groups, strict=True):
        if y == .5:
            continue
        year = int(day[:4]) if day else season
        if not 2024 <= year <= 2026:
            continue
        event = (div, day if div in PRO else game["event_id"])
        yield year, event, div, p, y, group


def team_predictions(snapshot):
    """Refit the published features and penalties at each chronological split."""
    import numpy as np
    from analysis.team_strength import MODELS, fit, observations
    rows, _ = observations(snapshot)
    for college in (True, False):
        subset = [r for r in rows if (r[2] in COLLEGE) == college]
        x = np.array([r[5] for r in subset])[:, MODELS["full"]]
        years = np.array([int(r[1][:4]) for r in subset])
        y = np.array([r[3] for r in subset])
        divs = np.array([r[2] for r in subset])
        for start, end in ((2024, 2024), (2025, 2026)):
            train = (years >= 2016) & (years < start)
            test = (years >= start) & (years <= end)
            prior = fit(x[train], y[train])
            for d in sorted(set(divs[test])):
                local = train & (divs == d)
                coef = prior if college else fit(x[local], y[local], prior, penalty=40)
                ix = np.flatnonzero(test & (divs == d))
                probs = 1 / (1 + np.exp(-x[ix] @ coef))
                for i, p in zip(ix, probs):
                    eid, day, div, outcome, known, _ = subset[i]
                    yield int(years[i]), (div, day if div in PRO else eid), div, float(p), outcome, known


def score(predictions, team=False):
    result = defaultdict(list)
    for year, event, div, p, y, group in predictions:
        period = "validation" if year == 2024 else "test"
        keys = [period]
        if period == "test":
            keys.append(str(year))
            if div in COLLEGE:
                keys.append("college")
            if div in ("club-men", "club-mixed", "club-women"):
                keys.append("club")
            if team and group:
                keys.append("college_covered" if div in COLLEGE else "other_covered")
            if not team:
                movers, debuts = group
                if movers:
                    keys.append("changed_clubs")
                if debuts >= 5:
                    keys.append("five_division_debuts")
        loss = -math.log(max(1e-15, p if y else 1 - p))
        hit = .5 if p == .5 else float((p > .5) == bool(y))
        row = (event, loss, hit, (p-y)**2, max(p, 1-p))
        for key in keys:
            result[key].append(row)
    return result


def summarize(rows, reference):
    """Paired standard errors clustered by tournament or pro game day."""
    n = len(rows)
    blocks = defaultdict(lambda: [0, 0., 0.])
    for (event, loss, hit, _, _), (other, ref_loss, ref_hit, _, _) in zip(
            rows, reference, strict=True):
        if event != other:
            raise ValueError("replay order changed")
        b = blocks[event]
        b[0] += 1
        b[1] += loss - ref_loss
        b[2] += hit - ref_hit

    def interval(col):
        delta = sum(b[col] for b in blocks.values()) / n
        variance = sum((b[col]-delta*b[0])**2 for b in blocks.values()) / n**2
        radius = 1.96 * math.sqrt(variance)
        return [round(delta - radius, 7), round(delta + radius, 7)]

    calibration = [0.] * 5
    for _, _, hit, _, confidence in rows:
        calibration[min(4, int(10*confidence)-5)] += confidence - hit
    return dict(games=n, clusters=len(blocks),
                log_loss=round(sum(r[1] for r in rows)/n, 7),
                accuracy=round(sum(r[2] for r in rows)/n, 7),
                brier=round(sum(r[3] for r in rows)/n, 7),
                calibration_error=round(sum(map(abs, calibration))/n, 7),
                loss_delta_95=interval(1), accuracy_delta_95=interval(2))


def evaluate(corpus, names, runner=run):
    groups = list(roster_groups(*corpus[:3]))
    baseline = {}
    output = {}
    for name in dict.fromkeys(["baseline", *names]):
        records, snapshot = runner(name, corpus)
        player = score(player_predictions(records, corpus[0], groups))
        team = score(team_predictions(snapshot), team=True)
        output[name] = {}
        for layer, results in (("player", player), ("forecast", team)):
            reference = baseline.setdefault(layer, results)
            output[name][layer] = {key: summarize(rows, reference[key])
                                   for key, rows in results.items()}
            print(name, layer, *(f"{k} {v['accuracy']:.5f}/{v['log_loss']:.6f}"
                                 for k, v in output[name][layer].items()
                                 if k in ("validation", "test", "changed_clubs", "college")),
                  flush=True)
        del records, snapshot
    return output


def split_half(corpus):
    """Estimate the constants in sigma(n)^2 = a^2/n + b^2."""
    import numpy as np
    games, rosters, clubs, stats, _ = corpus
    a, b = [replay("player", games[i::2], rosters, clubs, EloConfig(**PUBLISHED),
                   stats)[1].players for i in (0, 1)]
    n, diff = np.array([
        (a[p].games + b[p].games, (a[p].rating - b[p].rating) / 2)
        for p in a.keys() & b.keys()
        if not str(p).startswith("ghost:") and min(a[p].games, b[p].games) >= 10
    ]).T
    bins = []
    for lo, hi in ((30, 50), (50, 100), (100, 180), (180, 300), (300, 500)):
        select = (n >= lo) & (n < hi)
        bins.append((np.mean(1 / n[select]), 1., np.var(diff[select])))
    x = np.array(bins)
    return np.sqrt(np.linalg.lstsq(x[:, :2], x[:, 2], rcond=None)[0])


if __name__ == "__main__":
    import argparse
    import json
    from pathlib import Path
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--variants", nargs="+", choices=CANDIDATES, default=list(CANDIDATES))
    parser.add_argument("--output", type=Path, default=Path("data/player_experiments.json"))
    parser.add_argument("--split-half", action="store_true",
                        help="Only fit rating uncertainty for the published model")
    args = parser.parse_args()
    if args.split_half:
        print(split_half(load_corpus(include_events=True)))
        raise SystemExit
    report = evaluate(load_corpus(include_events=True), args.variants)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
