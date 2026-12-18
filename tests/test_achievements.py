"""Pure tests for the achievements catalog: threshold earned/locked, secret
rendering, earned_count, odds-inversion progress, the luck rolls-gate, and the
reconcile_claims seed/prune diff."""

from zombiedice import achievements
from zombiedice import engine as eng


def _by_key(evald):
    return {a["key"]: a for a in evald}


def test_empty_stats_earns_nothing_and_counts_full_total():
    n, total = achievements.earned_count(None)
    assert n == 0
    assert total == len(achievements.CATALOG)
    # None is treated as an all-zero row (no KeyError, all locked)
    assert all(not a["earned"] for a in achievements.evaluate(None))


def test_games_milestones_flip_exactly_at_threshold():
    assert not _by_key(achievements.evaluate({"games": 9}))["shambler"]["earned"]
    assert _by_key(achievements.evaluate({"games": 10}))["shambler"]["earned"]
    assert _by_key(achievements.evaluate({"games": 49}))["ghoul"]["earned"] is False
    assert _by_key(achievements.evaluate({"games": 50}))["ghoul"]["earned"]


def test_brain_ladder_uses_film_years():
    below = _by_key(achievements.evaluate({"brains": 1931}))
    at = _by_key(achievements.evaluate({"brains": 1932}))
    assert not below["white_zombie"]["earned"]
    assert at["white_zombie"]["earned"]
    # progress meter caps the numerator at the goal once earned
    assert at["white_zombie"]["progress_label"] == "1932/1932"
    assert below["white_zombie"]["progress_label"] == "1931/1932"


def test_secret_locked_shows_hint_not_name_earned_reveals_name():
    locked = _by_key(achievements.evaluate({"exact13_wins": 0}))["just_enough_brains"]
    assert locked["secret"] and not locked["earned"]
    # the renderer decides the 🔒 ??? framing; the data still exposes name+hint
    assert locked["hint"]
    earned = _by_key(achievements.evaluate({"exact13_wins": 1}))["just_enough_brains"]
    assert earned["earned"] and earned["name"] == "Just Enough Brains"


def test_odds_inversion_reads_as_headline_ratio():
    # best_odds is a survival probability; the badge compares its N:1 ratio.
    r = _by_key(achievements.evaluate({"best_odds": 1 / 64}))
    assert r["bullshit_win"]["earned"]  # 63:1 clears 20:1
    assert r["bullshit_win"]["progress_label"] == "63:1 → 20:1"
    assert not r["cheating_death"]["earned"]  # 63:1 short of 100:1
    assert r["cheating_death"]["progress_label"] == "63:1 → 100:1"
    # no record yet reads gracefully
    none = _by_key(achievements.evaluate({}))["bullshit_win"]
    assert none["progress_label"] == "no record yet → 20:1"


def test_odds_thresholds_at_100_and_1000():
    # survival 1/101 -> 100:1 exactly (odds_against rounds to nearest 10 in band)
    r = _by_key(achievements.evaluate({"best_odds": 1 / 101}))
    assert r["cheating_death"]["earned"]
    assert not r["should_be_dead"]["earned"]
    r2 = _by_key(achievements.evaluate({"best_odds": 1 / 1001}))
    assert r2["should_be_dead"]["earned"]


def test_odds_qualification_uses_raw_ratio_not_rounded_display():
    cases = (
        ("bullshit_win", 20, 19.6),
        ("cheating_death", 100, 99.6),
        ("should_be_dead", 1000, 996),
    )
    for key, threshold, merely_rounds_up in cases:
        exact = _by_key(achievements.evaluate({
            "best_odds": 1 / (threshold + 1)
        }))[key]
        assert exact["earned"], key

        below = _by_key(achievements.evaluate({
            "best_odds": 1 / (merely_rounds_up + 1)
        }))[key]
        assert not below["earned"], key
        assert below["progress_label"].startswith(f"{threshold}:1"), key


def test_luck_badges_gated_on_minimum_rolls():
    gate = achievements.LUCK_ACHIEVEMENT_MIN_ROLLS
    # +30 net luck but too few rolls -> not earned despite clearing +25
    thin = {"luck_outcome": 30.0, "luck_survival": 0.0, "luck_rolls": gate - 1}
    assert not _by_key(achievements.evaluate(thin))["born_under_a_lucky_star"]["earned"]
    thick = {"luck_outcome": 30.0, "luck_survival": 0.0, "luck_rolls": gate}
    assert _by_key(achievements.evaluate(thick))["born_under_a_lucky_star"]["earned"]


def test_cursed_is_the_negative_luck_mirror():
    gate = achievements.LUCK_ACHIEVEMENT_MIN_ROLLS
    cursed_stats = {"luck_outcome": -30.0, "luck_survival": 0.0, "luck_rolls": gate}
    r = _by_key(achievements.evaluate(cursed_stats))
    assert r["cursed"]["earned"]
    assert not r["born_under_a_lucky_star"]["earned"]
    # cursed is secret; a blessed player hasn't earned it
    blessed = {"luck_outcome": 30.0, "luck_survival": 0.0, "luck_rolls": gate}
    assert not _by_key(achievements.evaluate(blessed))["cursed"]["earned"]


def test_double_tap_needs_a_streak_of_two():
    assert not _by_key(achievements.evaluate({"win_streak_best": 1}))["double_tap"]["earned"]
    assert _by_key(achievements.evaluate({"win_streak_best": 2}))["double_tap"]["earned"]


def test_feats_from_new_columns():
    r = _by_key(achievements.evaluate({
        "flawless_wins": 1, "big_game_wins": 1, "cup_clears": 1,
        "max_turn_rolls": 8, "rainbow_rolls": 1, "graveyard_games": 1,
        "halloween_games": 1, "tiebreak_wins": 1,
    }))
    for key in ("flawless_feast", "horde_master", "ate_the_whole_cup",
                "adrenaline_junkie", "rainbow", "graveyard_shift",
                "thriller_night", "sudden_death"):
        assert r[key]["earned"], key
    # adrenaline junkie needs 8, not 7
    assert not _by_key(achievements.evaluate({"max_turn_rolls": 7}))["adrenaline_junkie"]["earned"]


def test_earned_count_matches_evaluated_earned():
    stats = {"games": 100, "wins": 50, "brains": 2013, "busts": 100,
             "best_turn": 13}
    n, total = achievements.earned_count(stats)
    assert n == sum(1 for a in achievements.evaluate(stats) if a["earned"])
    assert total == len(achievements.CATALOG)


def test_catalog_keys_are_unique_and_reference_real_engine_helpers():
    keys = [a.key for a in achievements.CATALOG]
    assert len(keys) == len(set(keys))
    # odds_against is reused as promised
    assert eng.odds_against(1 / 64) == 63


# ---------------- persisted earned_keys ----------------


def test_earned_keys_keeps_a_value_relocked_badge_earned():
    # Cursed is derived from live net luck; a later lucky streak can pull the
    # value back above −25 and relock it. Once persisted in earned_keys, it must
    # still read as earned (Codex finding 1).
    relocked = {"luck_outcome": 0.0, "luck_survival": 0.0, "luck_rolls": 60}
    # without the persisted set the value no longer clears the bar
    assert not _by_key(achievements.evaluate(relocked))["cursed"]["earned"]
    # with it persisted, the badge stays earned
    r = _by_key(achievements.evaluate(relocked, earned_keys={"cursed"}))
    assert r["cursed"]["earned"]


def test_earned_keys_unions_with_value_earned_badges():
    # A badge earned by value AND one earned only via the persisted set both show.
    stats = {"games": 10}  # shambler earned by value
    r = _by_key(achievements.evaluate(stats, earned_keys={"first_blood"}))
    assert r["shambler"]["earned"]  # by value
    assert r["first_blood"]["earned"]  # by persisted set (wins == 0 here)


def test_earned_count_unions_the_persisted_set():
    stats = {"games": 10}  # one badge by value (shambler)
    base_n, total = achievements.earned_count(stats)
    n, total2 = achievements.earned_count(stats, earned_keys={"cursed", "rainbow"})
    assert total2 == total
    # two persisted keys neither of which is earned by value -> +2
    assert n == base_n + 2


def test_evaluate_stays_pure_without_earned_keys():
    # The no-arg form is unchanged: purely a function of stats (regression guard
    # that the default doesn't leak any persisted state).
    stats = {"games": 50, "wins": 10}
    assert achievements.evaluate(stats) == achievements.evaluate(stats, None)
    assert achievements.evaluate(stats) == achievements.evaluate(stats, set())


# ---------------- reconcile_claims ----------------


def test_reconcile_self_heals_double_count_false_claim():
    # A transient double-count could persist Shotgun Magnet (100 busts) off a
    # single bust. Once the counter self-heals to its true value below the bar,
    # reconcile prunes the artifact — the headline self-heal.
    to_insert, to_delete = achievements.reconcile_claims(
        {"busts": 50}, {"shotgun_magnet"}
    )
    assert to_delete == {"shotgun_magnet"}
    # control: a genuinely-earned claim (100 busts) is kept
    _, keep = achievements.reconcile_claims({"busts": 100}, {"shotgun_magnet"})
    assert keep == set()
    # same for Double Tap (win_streak_best >= 2): one win prunes, two keeps
    _, prune = achievements.reconcile_claims({"win_streak_best": 1}, {"double_tap"})
    assert prune == {"double_tap"}
    _, kept = achievements.reconcile_claims({"win_streak_best": 2}, {"double_tap"})
    assert kept == set()


def test_reconcile_preserves_reversible_luck_badges():
    # Net luck back to 0 (below the ±25 bar) but cursed was earned earlier — the
    # claim is intentionally sticky, so reconcile must NOT prune it.
    stats = {"luck_outcome": 0.0, "luck_survival": 0.0, "luck_rolls": 60}
    _, to_delete = achievements.reconcile_claims(stats, {"cursed"})
    assert to_delete == set()


def test_reconcile_seeds_newly_authoritative():
    # A player who's earned a badge by value but has nothing persisted gets it
    # in to_insert (the seed path).
    to_insert, to_delete = achievements.reconcile_claims({"games": 1}, set())
    assert to_insert == {"patient_zero"}
    assert to_delete == set()


def test_reconcile_ignores_unknown_keys():
    # A decommissioned/retired key no longer in the catalog is never pruned.
    to_insert, to_delete = achievements.reconcile_claims({}, {"retired_badge"})
    assert to_delete == set()
    assert "retired_badge" not in to_insert


# ---------------- single-turn brain ladder ----------------


def test_brain_ladder_rungs_flip_at_their_best_turn():
    rungs = ["brain_spree", "brain_frenzy", "brain_rampage", "overbite",
             "braintacular", "brainatrocity", "brainimajaro", "brainastrophe",
             "one_turn_wonder", "brainpocalypse", "brainpilled"]
    for i, key in enumerate(rungs):
        goal = 5 + i
        below = _by_key(achievements.evaluate({"best_turn": goal - 1}))
        at = _by_key(achievements.evaluate({"best_turn": goal}))
        assert not below[key]["earned"], key
        assert at[key]["earned"], key
        assert at[key]["progress_label"] == f"{goal}/{goal}", key
    # a 15-brain turn clears the whole ramp
    top = _by_key(achievements.evaluate({"best_turn": 15}))
    assert all(top[key]["earned"] for key in rungs)


def test_brain_ladder_skips_thirteen_because_one_turn_wonder_covers_it():
    # The ladder's 13 rung is the pre-existing One-Turn Wonder — there must be
    # exactly one badge for banking 13 brains in a single turn, no duplicate.
    thirteen = [
        a for a in achievements.CATALOG
        if a.goal == 13 and a.value_fn({"best_turn": 13}) == 13
    ]
    assert [a.key for a in thirteen] == ["one_turn_wonder"]


def test_brain_ladder_rungs_use_best_turn_not_lifetime_brains():
    # 2000 lifetime brains but a best turn of 4 clears no rung
    r = _by_key(achievements.evaluate({"brains": 2000, "best_turn": 4}))
    assert not r["brain_spree"]["earned"]


# ---------------- new one-off feats ----------------


def test_new_one_off_feats_flip_at_one():
    cases = {
        "first_loser": {"heads_up_losses": 1},
        "fast_food": {"first_turn_13": 1},
        "early_bird": {"first_seat_13": 1},
        "one_shot_one_kill": {"snipe_wins": 1},
        "from_the_jaws_of_defeat": {"overtake_wins": 1},
        "stoplight": {"stoplight_busts": 1},
    }
    for key, stats in cases.items():
        assert not _by_key(achievements.evaluate({}))[key]["earned"], key
        assert _by_key(achievements.evaluate(stats))[key]["earned"], key


def test_snipe_and_stoplight_are_secrets_with_hints():
    for key in ("one_shot_one_kill", "stoplight"):
        spec = achievements.CATALOG_BY_KEY[key]
        assert spec.secret and spec.hint, key


def test_early_bird_is_stricter_than_fast_food():
    # A later-seat first-turn feast earns Fast Food but not the early bird
    r = _by_key(achievements.evaluate({"first_turn_13": 3}))
    assert r["fast_food"]["earned"]
    assert not r["early_bird"]["earned"]
    # ...and the seat-0 counter implies both badges' subject matter
    r2 = _by_key(achievements.evaluate({"first_turn_13": 1, "first_seat_13": 1}))
    assert r2["fast_food"]["earned"] and r2["early_bird"]["earned"]


def test_vegetarian_needs_three_zero_brain_turns():
    assert not _by_key(achievements.evaluate(
        {"zero_brain_streak_best": 2}))["vegetarian"]["earned"]
    assert _by_key(achievements.evaluate(
        {"zero_brain_streak_best": 3}))["vegetarian"]["earned"]
    # it reads the lifetime best streak, not the current one
    assert _by_key(achievements.evaluate(
        {"zero_brain_streak_current": 0,
         "zero_brain_streak_best": 4}))["vegetarian"]["earned"]
