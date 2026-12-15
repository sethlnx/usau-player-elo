"""Player-level Elo engine.

Team rating = softmax-weighted mean of rostered players' Elos (weight rises
with rating: better players are assumed to see more playing time). Game updates
account for experience, observed involvement and changes in teammates.

Provisional players (first `provisional_games` games) take an amplified
version of the same delta so newcomers converge faster.

The published model blends the division base with evidence from veteran
teammates. A change in supporting cast can increase a player's learning
rate when there is little independent evidence about their skill.
"""

import math
from datetime import date
from dataclasses import dataclass, field


@dataclass
class EloConfig:
    base_rating: float = 1500.0        # generic fallback (post-replay lookups)
    division_bases: dict = field(default_factory=lambda: {
        "club-men": 1500.0,
        "college": 1300.0,             # prior: college is a weaker level; tuned
        "college-d3": 1100.0,          # prior: D-III below D-I; tuned
        "ufa": 1550.0,                 # prior: UFA rosters skew elite-club
    })
    k_scale: dict = field(default_factory=dict)  # per-division K multiplier
    context_init: bool = False         # True: debut at teammate mean - discount
    rookie_discount: float = 50.0
    k: float = 40.0                    # team-level K per game
    scale: float = 400.0               # logistic scale (fallback)
    # NOT a home field: ultimate is played at neutral tournament sites. This is
    # the bonus for being the team USAU lists first, which is the seed — listed
    # -first wins 70.1% of club games, 78-81% in pools A-D but only ~62% by the
    # semis. PUBLISHED sets it to 0: it imports USAU's seeding judgement into a
    # results-only model, and it is worthless on recent data (paired holdout
    # Δlogloss -0.00003, CI [-0.00211, +0.00197]). Its entire value was in the
    # cold-start seasons, where the ratings knew nothing and the seed did. Kept
    # as a knob because it is credited in BOTH prediction and update; omitted
    # from the update it would feed rating to whoever is listed first, who is
    # systematically the stronger team. See analysis/rankings.py PUBLISHED.
    home_advantage: float = 0.0
    # Per-division logistic scale. The divisions never meet, and their
    # rating-difference -> win-probability curves have different slopes
    # (fit: ~290 club, ~350 college), so one global scale cannot serve both.
    division_scale: dict = field(default_factory=dict)
    tau: float = 150.0                 # softmax temperature; math.inf = plain mean
    mov_norm: float = 7.0              # margin where the MOV multiplier hits 1.0
    use_mov: bool = True
    # Newcomer responsiveness. `provisional_multiplier` (M) is the excess K a
    # debutant gets; `provisional_games` (N) is its scale. `provisional_shape`
    # picks how M decays to 1:
    #   "cliff"       M flat for N games, then 1 — a discontinuity, so a rating
    #                 slews into place and then freezes dead at game N.
    #   "linear"      M ramping down to 1 at game N.
    #   "exponential" 1 + (M-1)*exp(-games/N). Integrates to the SAME total
    #                 excess credit as the cliff, (M-1)*N, so it is the
    #                 apples-to-apples smooth counterpart: same budget, spread
    #                 front-loaded instead of paid flat then cut off.
    #   "hyperbolic"  1 + (M-1)*N/(N+games). Heaviest tail — the integral
    #                 diverges logarithmically, so veterans keep a residual
    #                 excess forever (at M=6, N=20: still 1.31x at 300 games).
    provisional_games: int = 10
    provisional_multiplier: float = 2.0
    provisional_shape: str = "cliff"
    offseason_regression: float = 0.15  # fraction pulled toward base between seasons
    # Optional time decay for a player returning after an inactive spell.
    # `inactivity_decay` is the fraction of the remaining gap to the player's
    # last division base closed per inactive year, compounded continuously.
    # The grace window prevents ordinary gaps between tournaments from being
    # mistaken for ageing. Zero preserves the published model.
    inactivity_decay: float = 0.0
    inactivity_grace_days: int = 90
    # Team momentum is an exponentially weighted history of prediction
    # residuals (result - pregame probability), keyed by canonical club. It
    # changes only the speed of a *post-game* rating update, never the game's
    # predicted probability. Both sides receive the same multiplier, retaining
    # Elo's zero-sum team movement.
    #
    # `momentum_retention` is the fraction of the prior signal retained per
    # club game. `momentum_strength` is the maximum extra K multiplier;
    # zero preserves the published model. `continuation` only accelerates a
    # result that extends a hot/cold streak; `intensity` accelerates any game
    # involving a streaky club, including a reversal.
    momentum_strength: float = 0.0
    momentum_retention: float = 0.75
    momentum_mode: str = "continuation"
    # Per-player stat lines (G/A/D/T at stat-reporting events), ingested only
    # after an event ends. Mechanism A splits each game delta by usage; B
    # transfers rating zero-sum between teammates by net stat quality.
    involvement_credit: bool = False    # A: weight deltas by usage index
    involvement_shrink: float = 4.0     # pseudo-events of neutral 1.0 usage
    involvement_clamp: tuple = (0.25, 3.0)
    stat_transfer_beta: float = 0.0     # B: Elo per net-stat vs team mean (0 = off)
    stat_transfer_clamp: float = 60.0   # per-event cap on a B transfer
    # UFA season-box-score features. These weights act before the generic
    # involvement/transfer mechanisms: completion volume blends into usage,
    # while the four quality weights multiply within-team standardized
    # components. Zero preserves the pre-feature UFA mapping exactly.
    ufa_completion_usage_weight: float = 0.0
    ufa_completion_pct_weight: float = 0.0
    ufa_throwing_yards_weight: float = 0.0
    ufa_receiving_yards_weight: float = 0.0
    ufa_hockey_assists_weight: float = 0.0
    # Fraction of the gap to base closed per game for a player carrying NO
    # softmax weight, scaled by how far below an equal share they sit.
    #
    # Softmax decides how much a player INFLUENCES the team rating; the delta
    # is applied equally regardless. Those two come apart at the bottom: a
    # player 2,300 Elo below his roster's best carries 0.4% of a 25-man team
    # rating against an equal share of 4%, so the results say essentially
    # nothing about him, yet he keeps absorbing team-level noise. With
    # offseason_regression at 0 there is nothing to pull him back, so wherever
    # the 6x provisional window left him is where he stays: 340 players with
    # 100+ games sat below 900 and 13 below zero, one of them on a 54-46
    # record whose rating moved +0.78/game across 100 games.
    #
    # No influence means no evidence, so the rating decays to its prior at a
    # rate set by how little influence it has. Selection could not settle this
    # on logloss — deleting all 340 from every roster moves TEST by <=0.0012,
    # so the objective is blind to them. It is chosen against the pathology
    # instead, at the measured price:
    #   pull   Vencill   100+g below 900   floor   d club TEST
    #   0      209       340               -315     —
    #   0.005  768       149               +227    +0.00068
    #   0.01   1062       54               +554    +0.00141
    #   0.02   1321       10               +779    +0.00298
    #   0.04   1466        0               +953    +0.00584
    # Published at 0.01. Other divisions are free there (mixed -0.00006,
    # college 0.00000, D-III +0.00015, women's +0.00053) and the top of the
    # table does not move (Joe White 3194 -> 3199).
    low_info_anchor: float = 0.0
    # Per-game pull of every rostered player toward the team rating they just
    # played under. This is the answer to within-roster identification, and it
    # is FREE at the team level by construction: T is the softmax-weighted
    # mean, so
    #     dT = sum_i w_i * lam * (T - r_i) = lam * (T - sum_i w_i r_i) = 0.
    # Team strength is untouched to first order; only the SPREAD inside the
    # roster is compressed. That is exactly the quantity the games cannot see.
    #
    # Why it is needed: the delta is applied to every rostered player equally,
    # so nothing in the update distinguishes teammates. Any spread that
    # satisfies the weighted mean is equally consistent with every result, and
    # the spread we ended up with came from provisional-window history and
    # stat transfers rather than from evidence. Left alone it ran away — 219
    # of the top 1,000 ratings were anti-predictive (dropping the player from
    # every roster did not hurt their own teams' predictions), the best player
    # read 3444 against a best club of 2528, and corr(club, player) over the
    # top 300 was 0.697. A player is as good as their team until playing
    # somewhere else proves otherwise; lam sets how fast that prior applies
    # and roster turnover is what overcomes it.
    #
    # REJECTED, with numbers, because it is the obvious idea and it is wrong:
    # crediting the delta in proportion to softmax weight, m_i ∝ w_i^a
    # renormalised so sum_i w_i m_i = 1 (a=0 is equal credit). It makes both
    # the score AND the pathology worse, monotonically —
    #     a     0        0.25     0.5      1.0      1.5
    #     VAL   .45917   .46010   .46122   .46429   .46856
    #     top   3444     3483     3522     3810     4074
    # Paying the star more when the team wins accelerates the runaway. The
    # earlier, cruder version of that idea (unnormalised, so every update
    # overshot by up to 1.4x on a concentrated roster) cost 0.024 and was
    # rejected for the wrong reason; this is the right one.
    roster_shrink: float = 0.0
    veteran_prior: bool = False
    lineup_uncertainty: bool = False


@dataclass
class PlayerState:
    rating: float
    games: int = 0
    division: str = "club-men"  # last division played; offseason regression target
    inv_sum: float = 0.0    # sum of observed usage indices (1.0 = avg teammate)
    inv_events: int = 0
    last_date: str | None = None


class PlayerElo:
    def __init__(self, config: EloConfig | None = None):
        self.cfg = config or EloConfig()
        self.players: dict = {}
        self.momentum: dict = {}
        self.previous_lineup: dict = {}
        self.lineup_changes: dict = {}

    def _state(self, pid) -> PlayerState:
        if pid not in self.players:
            self.players[pid] = PlayerState(self.cfg.base_rating)
        return self.players[pid]

    def _initialize_rookies(self, roster, division):
        base = self.cfg.division_bases.get(division, self.cfg.base_rating)
        # Eight neutral observations prevent one high-rated teammate from
        # setting the prior. Count a veteran fully after twenty games.
        mass, total = 8., 0.
        for pid in roster:
            st = self.players.get(pid)
            if st and st.games:
                w = min(1., st.games / 20)
                total += w * (st.rating - self.cfg.rookie_discount - base)
                mass += w
        for pid in roster:
            if pid not in self.players:
                self.players[pid] = PlayerState(base + total / mass, division=division)

    def _materialize(self, roster: list, division: str):
        """Create ratings for a game's debut players.

        With veteran_prior, use a discounted, partially pooled teammate mean.
        Otherwise debuts start at the division base. With cfg.context_init they
        start at the mean of already-rated teammates minus the rookie discount
        (falling back to the division base). Must run for both rosters BEFORE
        any team_rating call for the game.
        """
        if self.cfg.veteran_prior:
            if any(p not in self.players for p in roster):
                self._initialize_rookies(roster, division)
            return
        start = self.cfg.division_bases.get(division, self.cfg.base_rating)
        if self.cfg.context_init:
            rated = [self.players[p].rating for p in roster if p in self.players]
            if rated:
                start = sum(rated) / len(rated) - self.cfg.rookie_discount
        for pid in roster:
            if pid not in self.players:
                self.players[pid] = PlayerState(start, division=division)

    def age_players(self, rosters: list[list], division: str, event_date: str):
        """Apply leakage-safe inactivity decay immediately before a game."""
        rate = self.cfg.inactivity_decay
        if not 0.0 <= rate <= 1.0:
            raise ValueError("inactivity_decay must be between 0 and 1")
        current = date.fromisoformat(event_date[:10])
        for roster in rosters:
            self._materialize(roster, division)
            for pid in roster:
                st = self.players[pid]
                if st.last_date is not None and rate > 0.0:
                    elapsed = (current - date.fromisoformat(st.last_date[:10])).days
                    inactive = max(0, elapsed - self.cfg.inactivity_grace_days)
                    if inactive:
                        retention = (1.0 - rate) ** (inactive / 365.25)
                        base = self.cfg.division_bases.get(
                            st.division, self.cfg.base_rating
                        )
                        st.rating = base + retention * (st.rating - base)
                st.last_date = event_date[:10]

    def team_rating(self, roster: list) -> float:
        """Softmax-weighted mean of the roster's ratings."""
        ratings = [self._state(p).rating for p in roster]
        if not ratings:
            return self.cfg.base_rating
        if math.isinf(self.cfg.tau):
            return sum(ratings) / len(ratings)
        m = max(ratings)
        weights = [math.exp((r - m) / self.cfg.tau) for r in ratings]
        total = sum(weights)
        return sum(w * r for w, r in zip(weights, ratings)) / total

    def pregame_ratings(self, home_roster: list, away_roster: list,
                        division: str = "club-men") -> tuple[float, float]:
        """(home, away) team ratings as play_game is about to see them.

        Materializes both rosters first. team_rating on its own would reach a
        debutant through _state and create him at the GLOBAL base instead of
        his division's — which is exactly what _materialize's docstring forbids
        reading around, and it silently moves every rating downstream.
        """
        self._materialize(home_roster, division)
        self._materialize(away_roster, division)
        return self.team_rating(home_roster), self.team_rating(away_roster)

    def expect(self, ra: float, rb: float, division: str = "club-men") -> float:
        scale = self.cfg.division_scale.get(division, self.cfg.scale)
        return 1.0 / (1.0 + 10 ** ((rb - ra) / scale))

    def mov_multiplier(self, margin: int) -> float:
        if not self.cfg.use_mov or margin <= 0:
            return 1.0
        return math.log1p(margin) / math.log1p(self.cfg.mov_norm)

    def momentum_multiplier(
        self, home_team, away_team, residual: float,
    ) -> float:
        """Return a shared zero-sum K multiplier from prior club momentum."""
        strength = self.cfg.momentum_strength
        if strength < 0.0:
            raise ValueError("momentum_strength must not be negative")
        if strength == 0.0 or home_team is None or away_team is None:
            return 1.0
        if not 0.0 <= self.cfg.momentum_retention <= 1.0:
            raise ValueError("momentum_retention must be between 0 and 1")
        home = self.momentum.get(home_team, 0.0)
        away = self.momentum.get(away_team, 0.0)
        if self.cfg.momentum_mode == "continuation":
            # Residual is positive for a home result better than prediction.
            # An away continuation has the opposite residual sign.
            signal = (max(0.0, home * residual) +
                      max(0.0, away * -residual)) / 2.0
        elif self.cfg.momentum_mode == "intensity":
            signal = (abs(home) + abs(away)) / 2.0
        else:
            raise ValueError(f"unknown momentum_mode {self.cfg.momentum_mode!r}")
        return 1.0 + strength * signal

    def update_momentum(
        self, home_team, away_team, residual: float,
    ) -> None:
        """Record this game's residual after its ratings have been updated."""
        strength = self.cfg.momentum_strength
        if strength < 0.0:
            raise ValueError("momentum_strength must not be negative")
        if strength == 0.0 or home_team is None or away_team is None:
            return
        retention = self.cfg.momentum_retention
        if not 0.0 <= retention <= 1.0:
            raise ValueError("momentum_retention must be between 0 and 1")
        weight = 1.0 - retention
        self.momentum[home_team] = (
            retention * self.momentum.get(home_team, 0.0) + weight * residual
        )
        self.momentum[away_team] = (
            retention * self.momentum.get(away_team, 0.0) - weight * residual
        )

    def play_game(self, home_roster: list, away_roster: list,
                  home_score: int, away_score: int,
                  division: str = "club-men",
                  home_team=None, away_team=None) -> float:
        """Update ratings; returns the pre-game P(home wins)."""
        self._materialize(home_roster, division)
        self._materialize(away_roster, division)
        ra = self.team_rating(home_roster) + self.cfg.home_advantage
        rb = self.team_rating(away_roster)
        expected = self.expect(ra, rb, division)
        if home_score == away_score:
            outcome = 0.5
        else:
            outcome = 1.0 if home_score > away_score else 0.0
        residual = outcome - expected
        margin = abs(home_score - away_score)
        k = self.cfg.k * self.cfg.k_scale.get(division, 1.0)
        delta = (k * self.mov_multiplier(margin) * residual *
                 self.momentum_multiplier(home_team, away_team, residual))
        self._apply(home_roster, delta, division)
        self._apply(away_roster, -delta, division)
        self.update_momentum(home_team, away_team, residual)
        return expected

    def _usage(self, st: PlayerState) -> float:
        """Shrunk, clamped usage estimate: neutral 1.0 until stats say otherwise."""
        lo, hi = self.cfg.involvement_clamp
        k0 = self.cfg.involvement_shrink
        u = (k0 + st.inv_sum) / (k0 + st.inv_events)
        return min(max(u, lo), hi)

    def observe_stats(self, entries: list):
        """Ingest one team-event's stat lines: [(pid, usage_index, quality), ...].

        Callers must only feed events that have already ended (walk-forward).
        Updates usage history (mechanism A); when stat_transfer_beta > 0, also
        transfers rating zero-sum between the listed teammates by net quality
        (mechanism B) — re-centered after clamping so team totals never move.
        """
        for pid, index, _q in entries:
            st = self._state(pid)
            st.inv_sum += index
            st.inv_events += 1
        beta = self.cfg.stat_transfer_beta
        if beta > 0 and len(entries) > 1:
            mean_q = sum(q for _, _, q in entries) / len(entries)
            cap = self.cfg.stat_transfer_clamp
            ts = [min(max(beta * (q - mean_q), -cap), cap) for _, _, q in entries]
            recenter = sum(ts) / len(ts)
            for (pid, _, _), t in zip(entries, ts):
                self.players[pid].rating += t - recenter

    def provisional(self, games: int) -> float:
        """Excess K multiplier for a player with `games` games played."""
        m, n = self.cfg.provisional_multiplier, self.cfg.provisional_games
        if m <= 1.0 or n <= 0:
            return 1.0
        shape = self.cfg.provisional_shape
        if shape == "cliff":
            return m if games < n else 1.0
        if shape == "linear":
            return max(1.0, m - (m - 1.0) * games / n)
        if shape == "exponential":
            return 1.0 + (m - 1.0) * math.exp(-games / n)
        if shape == "hyperbolic":
            return 1.0 + (m - 1.0) * n / (n + games)
        raise ValueError(f"unknown provisional_shape {shape!r}")

    def _softmax_shares(self, roster: list) -> list:
        """Each player's share of the team rating, 1.0 being an equal share.

        Read BEFORE the delta lands, so it describes the roster the game was
        actually predicted from.
        """
        n = len(roster)
        if n < 2 or math.isinf(self.cfg.tau):
            return [1.0] * n
        ratings = [self._state(p).rating for p in roster]
        m = max(ratings)
        weights = [math.exp((r - m) / self.cfg.tau) for r in ratings]
        total = sum(weights)
        return [w * n / total for w in weights]

    def _apply(self, roster: list, delta: float, division: str):
        if self.cfg.lineup_uncertainty and len(roster) > 1:
            lineup = frozenset(roster)
            for pid in roster:
                old = self.previous_lineup.get(pid)
                if old != lineup:
                    self.previous_lineup[pid] = lineup
                    if old and len(lineup) > 1:
                        novelty = 1 - (len(old & lineup) - 1) / (len(lineup) - 1)
                        st = self.players[pid]
                        # Repeated appearances with one lineup tell us less
                        # about individual skill when the supporting cast changes.
                        boost = novelty / (1 + self.lineup_changes.get(pid, 0.) + st.inv_events)
                        st.rating += delta * boost * min(1., st.games / 10)
                        self.lineup_changes[pid] = self.lineup_changes.get(pid, 0.) + novelty
        if self.cfg.involvement_credit and len(roster) > 1:
            usages = [self._usage(self._state(p)) for p in roster]
            mean_u = sum(usages) / len(usages)
            mults = [u / mean_u for u in usages]   # roster mean stays exactly 1
        else:
            mults = [1.0] * len(roster)
        anchor = self.cfg.low_info_anchor
        lam = self.cfg.roster_shrink
        shares = self._softmax_shares(roster) if anchor > 0 else None
        # Read BEFORE anyone moves, so every player shrinks toward the same
        # team rating the game was predicted from.
        team = self.team_rating(roster) if lam > 0 and len(roster) > 1 else None
        for i, (pid, m) in enumerate(zip(roster, mults)):
            st = self._state(pid)
            prov = self.provisional(st.games)
            st.rating += delta * m * prov
            if team is not None:
                st.rating += lam * (team - st.rating)
            # Only ever pulls players BELOW an equal share: someone carrying
            # the team rating is measured by the result and needs no prior.
            if shares is not None and shares[i] < 1.0:
                base = self.cfg.division_bases.get(division, self.cfg.base_rating)
                st.rating += anchor * (1.0 - shares[i]) * (base - st.rating)
            st.games += 1
            st.division = division

    def new_season(self):
        """Regress every player toward their division's base between seasons.

        Regressing toward the generic base would pull the whole college pool
        up ~(1500-1300)*reg per season — a built-in inflation with no signal
        behind it — so the target is the base of the division last played.
        """
        reg = self.cfg.offseason_regression
        if reg <= 0:
            return
        for st in self.players.values():
            base = self.cfg.division_bases.get(st.division, self.cfg.base_rating)
            st.rating = base + (1 - reg) * (st.rating - base)


class TeamElo:
    """Baseline: plain team-level Elo keyed on any hashable team identity."""

    def __init__(self, config: EloConfig | None = None):
        self.cfg = config or EloConfig()
        self.inner = PlayerElo(self.cfg)

    def play_game(self, home_key, away_key, home_score, away_score,
                  division: str = "club-men") -> float:
        return self.inner.play_game(
            [home_key], [away_key], home_score, away_score, division,
            home_key, away_key,
        )

    def new_season(self):
        self.inner.new_season()

    @property
    def teams(self):
        return self.inner.players
