"""The luck feature's foundation: the analytic per-roll odds must agree with
what the real engine actually does, and the luck accumulators must have the
statistical properties the leaderboard relies on.

roll_odds() is validated against engine.roll() by seeded Monte Carlo — if these
drift apart, every luck number downstream is wrong. The RNG is seeded so the
test is deterministic; tolerances are set well outside the sampling noise at the
chosen trial count.
"""

import random

from zombiedice import engine as eng

# (label, cup, runners, shotguns, brains_pile) — chosen to exercise the tricky
# paths: without-replacement draws, carried runners, the mid-draw brains-pile
# refill, and a short draw when the cup can't fill three.
SCENARIOS = [
    ("full cup", {"green": 6, "yellow": 4, "red": 3}, [], 0,
     {"green": 0, "yellow": 0, "red": 0}),
    ("2 shotguns, all-red cup", {"green": 0, "yellow": 0, "red": 3}, [], 2,
     {"green": 0, "yellow": 0, "red": 0}),
    ("2 shotguns, mixed cup", {"green": 2, "yellow": 2, "red": 2}, [], 2,
     {"green": 0, "yellow": 0, "red": 0}),
    ("1 red runner + draw 2, 2 shotguns",
     {"green": 1, "yellow": 1, "red": 2}, ["red"], 2,
     {"green": 0, "yellow": 0, "red": 0}),
    ("3 runners kept, no draw, 1 shotgun",
     {"green": 5, "yellow": 3, "red": 2}, ["green", "yellow", "red"], 1,
     {"green": 0, "yellow": 0, "red": 0}),
    ("near-empty cup forces refill, 2 shotguns",
     {"green": 0, "yellow": 0, "red": 1}, [], 2,
     {"green": 5, "yellow": 3, "red": 1}),
    ("cup of 2, draw 3 (short draw)",
     {"green": 1, "yellow": 1, "red": 0}, [], 0,
     {"green": 0, "yellow": 0, "red": 0}),
]

TRIALS = 25_000
TOL = 0.02  # generous vs the ~0.006 max sampling error seen at this trial count


def _roll_once(cup, runners, shotguns, brains_pile, rng):
    """Drive one real engine roll from an arbitrary pre-roll state."""
    g = eng.new_game("T", "C", "alice")
    eng.add_player(g, "bob")
    eng.start_game(g, _NoShuffle())
    t = g["turn"]
    t["cup"] = dict(cup)
    t["runners"] = list(runners)
    t["shotguns"] = shotguns
    t["brains_pile"] = dict(brains_pile)
    t["rolls"] = 1  # not an opening roll — uniform bust bookkeeping
    return eng.roll(g, rng)


class _NoShuffle:
    """start_game needs an rng; 0.9 keeps join order (every swap a no-op)."""

    def random(self):
        return 0.9


def test_roll_odds_matches_engine_by_monte_carlo():
    rng = random.Random(20260717)
    worst = 0.0
    for label, cup, runners, shotguns, pile in SCENARIOS:
        a_bust, a_brains, a_shot = eng.roll_odds(cup, runners, shotguns, pile)
        busts = brains = shots = 0
        for _ in range(TRIALS):
            res = _roll_once(cup, runners, shotguns, pile, rng)
            faces = [r["face"] for r in res["results"]]
            busts += res["busted"]
            brains += faces.count("brain")
            shots += faces.count("shotgun")
        for metric, analytic, sim in (
            ("p_bust", a_bust, busts / TRIALS),
            ("E[brains]", a_brains, brains / TRIALS),
            ("E[shotguns]", a_shot, shots / TRIALS),
        ):
            diff = abs(analytic - sim)
            worst = max(worst, diff)
            assert diff < TOL, (
                f"{label}: {metric} analytic={analytic:.4f} sim={sim:.4f} "
                f"diff={diff:.4f}"
            )
    assert worst < TOL


def test_odds_are_exact_where_hand_computable():
    # 2 shotguns held, cup is 3 red: bust unless the single drawn red is a
    # non-shotgun. Red is shotgun 3/6, so p_bust should be exactly 3/6... but
    # three dice are rolled (0 runners -> draw 3), any one shotgun completes the
    # bust. P(no shotgun among 3 red) = (1/2)^3, so p_bust = 1 - 1/8 = 7/8.
    p_bust, _, _ = eng.roll_odds({"green": 0, "yellow": 0, "red": 3}, [], 2)
    assert abs(p_bust - 7 / 8) < 1e-12

    # Fresh full-cup roll can only bust if all three drawn dice are shotguns.
    p_bust, _, _ = eng.roll_odds(dict(eng.FULL_CUP), [], 0)
    assert 0 < p_bust < 0.03  # small but nonzero; matches the MC scenario


def test_odds_against_reads_like_a_headline():
    assert eng.odds_against(1 / 64) == 63
    assert eng.odds_against(0.5) == 1
    assert eng.odds_against(1 / 1201) == 1200  # rounded to nearest 100 past 1000
    assert eng.odds_against(0.0) >= 1  # clamped, never divides by zero


def test_bullshit_win_cutoff_is_a_true_20_to_1():
    # The record promises "at least 20:1 against". 20:1 means surviving 1 in 21,
    # so the cutoff must be 1/21 — a survival of exactly the cutoff renders as
    # 20:1 (not 19:1, which 0.05 would have produced).
    assert abs(eng.BULLSHIT_WIN_MAX_SURVIVAL - 1 / 21) < 1e-12
    assert eng.odds_against(eng.BULLSHIT_WIN_MAX_SURVIVAL) == 20
    # anything the cutoff admits (survival <= cutoff) is >= 20:1
    assert eng.odds_against(eng.BULLSHIT_WIN_MAX_SURVIVAL - 1e-9) >= 20


def test_survival_luck_is_zero_mean_over_fair_play():
    """Surviving earns +p_bust, busting costs -(1-p_bust). Played out honestly,
    the expectation is zero — so grinding games can't inflate a luck ranking;
    only genuinely beating the odds moves it."""
    rng = random.Random(42)
    total = 0.0
    turns = 4000
    for _ in range(turns):
        g = eng.new_game("T", "C", "alice")
        eng.add_player(g, "bob")
        eng.start_game(g, _NoShuffle())
        # Press until bust or a hard cap, then bank — a fixed, blind policy.
        for _ in range(8):
            res = eng.roll(g, rng)
            if res["busted"]:
                break
        else:
            eng.bank(g)
        p = eng.get_player(g, "alice")
        total += p["luck_survival"]
    mean = total / turns
    # Zero-mean in expectation; loose bound for 4000 turns of sampling noise.
    assert abs(mean) < 0.1, f"survival luck mean drifted: {mean:.4f}"
