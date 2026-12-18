"""Engine tests using a scripted RNG to force exact dice outcomes.

RNG call order inside roll(): one .random() per die drawn from the cup,
then one .random() per die for its face.
Draw picks (full 13-die cup): <6/13 green, <10/13 yellow, else red → 0.0 / 0.5 / 0.9.
Face indexes are int(r*6): brain 0.0; shotgun 0.55 (green/yellow); runner 0.7.
"""

from zombiedice import engine


class ScriptedRng:
    def __init__(self, values):
        self.values = list(values)

    def random(self):
        return self.values.pop(0)


BRAIN, SHOTGUN, RUNNER = 0.0, 0.55, 0.7
GREEN = 0.0


def make_game(players, scores=None):
    game = engine.new_game("T1", "C1", players[0])
    for p in players[1:]:
        engine.add_player(game, p)
    # rng 0.9 makes every shuffle swap a no-op, preserving join order
    engine.start_game(game, ScriptedRng([0.9] * len(players)))
    if scores:
        for p, s in zip(game["players"], scores):
            p["score"] = s
    return game


def test_dice_composition():
    assert engine.DICE_FACES["green"].count("brain") == 3
    assert engine.DICE_FACES["green"].count("shotgun") == 1
    assert engine.DICE_FACES["yellow"].count("brain") == 2
    assert engine.DICE_FACES["yellow"].count("shotgun") == 2
    assert engine.DICE_FACES["red"].count("brain") == 1
    assert engine.DICE_FACES["red"].count("shotgun") == 3
    assert all(faces.count("runner") == 2 for faces in engine.DICE_FACES.values())
    assert engine.cup_total(engine.FULL_CUP) == 13


def test_lobby_join_leave():
    game = engine.new_game("T1", "C1", "alice")
    assert engine.add_player(game, "bob")
    assert not engine.add_player(game, "bob")  # no double join
    assert engine.remove_player(game, "bob")
    assert not engine.remove_player(game, "bob")
    assert [p["id"] for p in game["players"]] == ["alice"]


def test_three_brains_then_bank():
    game = make_game(["alice", "bob"])
    rng = ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN])
    result = engine.roll(game, rng)
    assert not result["busted"]
    assert game["turn"]["brains"] == 3
    assert game["turn"]["cup"]["green"] == 3  # drew 3 of 6 greens
    outcome = engine.bank(game)
    assert outcome["banked"] == 3
    assert engine.get_player(game, "alice")["score"] == 3
    assert engine.current_player_id(game) == "bob"


def test_bust_on_three_shotguns():
    game = make_game(["alice", "bob"])
    result = engine.roll(
        game, ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, SHOTGUN])
    )
    assert result["busted"]
    assert not result["game_over"]
    assert engine.get_player(game, "alice")["busts"] == 1
    assert engine.get_player(game, "alice")["score"] == 0
    assert engine.current_player_id(game) == "bob"


def test_first_roll_bust_counts_toward_wall_of_shame():
    game = make_game(["alice", "bob"])
    result = engine.roll(
        game, ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, SHOTGUN])
    )
    assert result["busted"]
    alice = engine.get_player(game, "alice")
    assert alice["busts"] == 1
    assert alice["first_roll_busts"] == 1  # three shotguns off the opening roll
    assert alice["brains_dropped"] == 0  # no brains gathered, none dropped
    assert result["brains_lost"] == 0


def test_bust_drops_gathered_brains_into_brains_dropped():
    game = make_game(["alice", "bob"])
    # roll 1: two brains and a shotgun — a scare, not a bust
    engine.roll(game, ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, SHOTGUN]))
    assert game["turn"]["brains"] == 2
    # roll 2: three more shotguns bust the turn — the 2 gathered brains drop
    result = engine.roll(
        game, ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, SHOTGUN])
    )
    assert result["busted"]
    assert result["brains_lost"] == 2
    alice = engine.get_player(game, "alice")
    assert alice["brains_dropped"] == 2
    assert alice["busts"] == 1
    assert alice["first_roll_busts"] == 0  # busted on roll 2, not the opener


def test_bust_after_the_first_roll_is_not_an_instant_wipeout():
    game = make_game(["alice", "bob"])
    # roll 1: two shotguns and a runner — a scare, not a bust
    engine.roll(game, ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, RUNNER]))
    assert game["turn"]["shotguns"] == 2
    # roll 2: the carried runner plus fresh draws brings the third shotgun home
    result = engine.roll(game, ScriptedRng([GREEN, GREEN, SHOTGUN, RUNNER, RUNNER]))
    assert result["busted"]
    alice = engine.get_player(game, "alice")
    assert alice["busts"] == 1
    assert alice["first_roll_busts"] == 0  # busted on roll 2, not the opener


def test_runners_carry_over():
    game = make_game(["alice", "bob"])
    engine.roll(game, ScriptedRng([GREEN, GREEN, GREEN, RUNNER, RUNNER, RUNNER]))
    assert game["turn"]["runners"] == ["green", "green", "green"]
    assert engine.cup_total(game["turn"]["cup"]) == 10
    # re-roll keeps the 3 runner dice: no draws, only 3 face rolls
    engine.roll(game, ScriptedRng([BRAIN, BRAIN, BRAIN]))
    assert game["turn"]["brains"] == 3
    assert engine.cup_total(game["turn"]["cup"]) == 10


def test_roll_history_records_dice_and_cup():
    game = make_game(["alice", "bob"])
    engine.roll(game, ScriptedRng([GREEN, GREEN, GREEN, BRAIN, RUNNER, SHOTGUN]))
    # one green runner kept, two drawn from the cup
    engine.roll(game, ScriptedRng([GREEN, GREEN, BRAIN, BRAIN, BRAIN]))
    h = game["turn"]["history"]
    assert [e["roll"] for e in h] == [1, 2]
    assert [e["cup"] for e in h] == [10, 8]
    assert [r["face"] for r in h[0]["results"]] == ["brain", "runner", "shotgun"]
    assert not h[0]["refilled"] and not h[1]["refilled"]
    assert h[1]["results"] == game["turn"]["last_roll"]


def test_bust_and_bank_hand_back_the_turn_history():
    game = make_game(["alice", "bob"])
    result = engine.roll(
        game, ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, SHOTGUN])
    )
    assert result["busted"]
    assert [e["roll"] for e in result["history"]] == [1]
    assert all(r["face"] == "shotgun" for r in result["history"][0]["results"])

    # bob's turn: roll once, bank — bank returns the closed turn's history
    engine.roll(game, ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN]))
    outcome = engine.bank(game)
    assert [e["roll"] for e in outcome["history"]] == [1]
    assert game["turn"]["history"] == []  # fresh turn starts clean


def test_cup_refill_keeps_brain_count():
    game = make_game(["alice", "bob"])
    turn = game["turn"]
    turn["cup"] = {"green": 0, "yellow": 0, "red": 1}
    turn["brains_pile"] = {"green": 5, "yellow": 4, "red": 2}
    turn["brains"] = 11
    result = engine.roll(
        game, ScriptedRng([0.0, GREEN, GREEN, BRAIN, BRAIN, BRAIN])
    )
    assert not result["busted"]
    assert turn["cup_refilled"]
    assert turn["brains"] == 14  # 11 kept + 3 new
    assert turn["history"][-1]["refilled"]
    assert turn["history"][-1]["cup"] == 9  # 11 refilled minus 2 drawn


def test_final_round_and_winner():
    game = make_game(["alice", "bob"], scores=[12, 0])
    engine.roll(game, ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN]))
    engine.bank(game)  # alice -> 15, triggers final round
    assert game["final_round"]
    assert engine.current_player_id(game) == "bob"
    outcome = engine.bank(game)  # bob banks 0, round over
    assert outcome["game_over"]
    assert outcome["winner_id"] == "alice"
    assert game["status"] == "finished"


def test_tiebreak_round():
    game = make_game(["alice", "bob", "carol"], scores=[10, 10, 0])
    engine.roll(game, ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN]))
    engine.bank(game)  # alice -> 13
    engine.roll(game, ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN]))
    engine.bank(game)  # bob -> 13
    outcome = engine.bank(game)  # carol banks 0, round ends tied
    assert not outcome["game_over"]
    assert game["tiebreak"]
    assert game["order"] == ["alice", "bob"]  # carol eliminated
    assert engine.current_player_id(game) == "alice"


def test_solo_game():
    game = make_game(["alice"], scores=[10])
    engine.roll(game, ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN]))
    outcome = engine.bank(game)
    assert outcome["game_over"]
    assert outcome["winner_id"] == "alice"


# ---------------- luck accrual ----------------


def test_luck_outcome_rewards_beating_the_dice():
    # Full cup, draw 3 green, roll 3 brains. Odds are measured against the
    # pre-DRAW state (drawing favorable greens is itself luck), so the baseline
    # is the whole cup drawn without replacement, not three guaranteed greens:
    #   E[brains]   = 3 * (6*3 + 4*2 + 3*1)/(13*6) = 3 * 29/78 = 29/26
    #   E[shotguns] = 3 * (6*1 + 4*2 + 3*3)/(13*6) = 3 * 23/78 = 23/26
    # Got 3 brains, 0 shotguns:
    #   outcome luck = (3 - 29/26) + (23/26 - 0) = 3 - 6/26 = 36/13 ≈ 2.769.
    game = make_game(["alice", "bob"])
    engine.roll(game, ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN]))
    out = engine.bank(game)
    assert abs(out["luck"]["outcome"] - 36 / 13) < 1e-9
    assert out["luck"]["rolls"] == 1
    alice = engine.get_player(game, "alice")
    assert abs(alice["luck_outcome"] - 36 / 13) < 1e-9


def test_survival_luck_credits_surviving_a_dangerous_roll():
    # Rig 2 shotguns held and an all-red cup (3 red). p_bust for the next roll
    # is 7/8, so surviving it earns +7/8 of survival luck.
    game = make_game(["alice", "bob"])
    t = game["turn"]
    t["cup"] = {"green": 0, "yellow": 0, "red": 3}
    t["shotguns"] = 2
    t["brains"] = 4
    t["rolls"] = 1
    # draw 3 red (picks 0.9 -> red); faces brain, runner, runner -> no bust
    out_roll = engine.roll(game, ScriptedRng([0.9, 0.9, 0.9, BRAIN, RUNNER, RUNNER]))
    assert not out_roll["busted"]
    out = engine.bank(game)
    assert abs(out["luck"]["survival"] - 7 / 8) < 1e-9


def test_survival_luck_penalizes_busting_by_survival_probability():
    # Same dangerous state, but this time bust: cost is -(1 - p_bust) = -1/8.
    game = make_game(["alice", "bob"])
    t = game["turn"]
    t["cup"] = {"green": 0, "yellow": 0, "red": 3}
    t["shotguns"] = 2
    t["brains"] = 4
    t["rolls"] = 1
    res = engine.roll(game, ScriptedRng([0.9, 0.9, 0.9, SHOTGUN, RUNNER, RUNNER]))
    assert res["busted"]
    assert abs(res["luck"]["survival"] - (-1 / 8)) < 1e-9
    # busting still folds luck onto the player (recorded like a bust)
    alice = engine.get_player(game, "alice")
    assert abs(alice["luck_survival"] - (-1 / 8)) < 1e-9


def test_against_all_odds_record_needs_an_extreme_banked_survival():
    # One 7/8-bust survival leaves survival prob 1/8 = 0.125, well above the
    # 20:1 bar (1/21 ≈ 0.0476), so a single such roll should NOT set the record.
    game = make_game(["alice", "bob"])
    t = game["turn"]
    t["cup"] = {"green": 0, "yellow": 0, "red": 3}
    t["shotguns"] = 2
    t["brains"] = 4
    t["rolls"] = 1
    engine.roll(game, ScriptedRng([0.9, 0.9, 0.9, BRAIN, RUNNER, RUNNER]))
    out = engine.bank(game)
    assert out["best_odds"] is None
    assert engine.get_player(game, "alice")["best_odds"] is None


def test_against_all_odds_record_captures_the_story_when_extreme():
    # Two consecutive 7/8-bust survivals: whole-turn survival = (1/8)^2 = 1/64,
    # which clears the bar. The record should capture the riskiest moment.
    game = make_game(["alice", "bob"])
    t = game["turn"]
    t["cup"] = {"green": 0, "yellow": 0, "red": 3}
    t["shotguns"] = 2
    t["brains"] = 5
    t["rolls"] = 1
    # roll 1: 3 red -> brain, runner, runner (2 red runners carried)
    engine.roll(game, ScriptedRng([0.9, 0.9, 0.9, BRAIN, RUNNER, RUNNER]))
    # roll 2: keep 2 red runners, draw 1 red -> brain, runner, runner
    engine.roll(game, ScriptedRng([0.9, BRAIN, RUNNER, RUNNER]))
    out = engine.bank(game)
    assert out["best_odds"] is not None
    assert abs(out["best_odds"] - 1 / 64) < 1e-9
    snap = out["best_odds_snapshot"]
    assert snap["shotguns"] == 2  # sat on two shotguns
    assert snap["banked"] == out["banked"]  # brains actually kept
    assert engine.odds_against(out["best_odds"]) == 63


def _strip_luck(turn):
    """Make a turn look like one deserialized from before luck shipped."""
    for k in ("luck_outcome", "luck_survival", "luck_rolls", "survival",
              "riskiest"):
        turn.pop(k, None)
    return turn


def test_legacy_turn_without_luck_fields_can_still_roll_and_bank():
    # An active game persisted before the luck feature: its turn dict has none
    # of the luck keys. The next roll/bank must not KeyError (P1 regression).
    game = make_game(["alice", "bob"])
    _strip_luck(game["turn"])
    engine.roll(game, ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN]))
    out = engine.bank(game)  # bank folds luck — would KeyError unseeded
    assert out["luck"]["rolls"] == 1
    assert engine.get_player(game, "alice")["luck_rolls"] == 1


def test_legacy_turn_without_luck_fields_can_still_bust():
    game = make_game(["alice", "bob"])
    _strip_luck(game["turn"])
    result = engine.roll(
        game, ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, SHOTGUN])
    )
    assert result["busted"]
    assert result["luck"]["rolls"] == 1  # bust path folds luck without KeyError


# ---------------- achievement accumulators ----------------


def test_bank_folds_max_turn_rolls_and_rainbow():
    game = make_game(["alice", "bob"])
    # roll 1: draw green/yellow/red (all three colors = rainbow), all brains so
    # nothing carries into roll 2
    engine.roll(game, ScriptedRng([GREEN, 0.5, 0.9, BRAIN, BRAIN, BRAIN]))
    # roll 2: draw 3 greens — a single color, so NOT a rainbow
    out = engine.roll(game, ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN]))
    assert not out["busted"]
    result = engine.bank(game)
    assert result["achievements"]["max_turn_rolls"] == 2
    assert result["achievements"]["rainbow_rolls"] == 1  # only roll 1 was 3-color
    assert result["achievements"]["cup_clears"] == 0  # cup never emptied
    alice = engine.get_player(game, "alice")
    assert alice["max_turn_rolls"] == 2
    assert alice["rainbow_rolls"] == 1


def test_bust_folds_max_turn_rolls_and_rainbow_but_no_cup_clear():
    game = make_game(["alice", "bob"])
    # roll 1: a rainbow scare — green brain, yellow shotgun, red runner
    engine.roll(game, ScriptedRng([GREEN, 0.5, 0.9, BRAIN, SHOTGUN, RUNNER]))
    # roll 2: keep red runner, draw two, three shotguns total -> bust
    result = engine.roll(game, ScriptedRng([GREEN, GREEN, SHOTGUN, SHOTGUN, RUNNER]))
    assert result["busted"]
    assert result["achievements"]["max_turn_rolls"] == 2
    assert result["achievements"]["rainbow_rolls"] == 1
    assert result["achievements"]["cup_clears"] == 0  # a bust can't clear the cup
    alice = engine.get_player(game, "alice")
    assert alice["max_turn_rolls"] == 2
    assert alice["rainbow_rolls"] == 1
    assert alice["cup_clears"] == 0


def test_cup_clear_counts_only_on_a_bank_that_refilled():
    game = make_game(["alice", "bob"])
    turn = game["turn"]
    turn["cup"] = {"green": 0, "yellow": 0, "red": 1}
    turn["brains_pile"] = {"green": 5, "yellow": 4, "red": 2}
    turn["brains"] = 11
    # draws the last red, empties the cup, refills from the pile — all brains
    result = engine.roll(game, ScriptedRng([0.0, GREEN, GREEN, BRAIN, BRAIN, BRAIN]))
    assert not result["busted"]
    assert turn["cup_refilled"]
    out = engine.bank(game)
    assert out["achievements"]["cup_clears"] == 1
    assert engine.get_player(game, "alice")["cup_clears"] == 1


def test_single_color_roll_is_not_a_rainbow():
    game = make_game(["alice", "bob"])
    engine.roll(game, ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, RUNNER]))
    out = engine.bank(game)
    assert out["achievements"]["rainbow_rolls"] == 0


def test_legacy_turn_without_rainbow_field_folds_safely():
    game = make_game(["alice", "bob"])
    game["turn"].pop("rainbows", None)  # a turn deserialized before this feature
    engine.roll(game, ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN]))
    out = engine.bank(game)  # would KeyError if rainbows weren't .get-defaulted
    assert out["achievements"]["max_turn_rolls"] == 1


def test_fold_pending_turn_achievements_folds_rainbows_and_rolls():
    # A turn cut short by cancel/expiry after a rainbow + several rolls must
    # still contribute those counters (Codex finding 2).
    game = make_game(["alice", "bob"])
    # roll 1: all three colors (rainbow), all brains so nothing carries
    engine.roll(game, ScriptedRng([GREEN, 0.5, 0.9, BRAIN, BRAIN, BRAIN]))
    # roll 2: three greens (single color, not a rainbow)
    engine.roll(game, ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN]))
    pending = engine.fold_pending_turn_achievements(game)
    assert pending is not None
    player_id, delta = pending
    assert player_id == "alice"
    assert delta["max_turn_rolls"] == 2
    assert delta["rainbow_rolls"] == 1
    assert delta["cup_clears"] == 0  # a cancel keeps nothing -> no cup clear
    alice = engine.get_player(game, "alice")
    assert alice["max_turn_rolls"] == 2
    assert alice["rainbow_rolls"] == 1
    assert alice["cup_clears"] == 0


def test_fold_pending_turn_achievements_is_idempotent():
    game = make_game(["alice", "bob"])
    engine.roll(game, ScriptedRng([GREEN, 0.5, 0.9, BRAIN, BRAIN, BRAIN]))
    engine.fold_pending_turn_achievements(game)
    # a second fold sees the zeroed rainbows and already-maxed rolls -> no double
    again = engine.fold_pending_turn_achievements(game)
    assert again is not None
    _pid, delta = again
    assert delta["rainbow_rolls"] == 0  # zeroed on the first fold
    alice = engine.get_player(game, "alice")
    assert alice["rainbow_rolls"] == 1  # not doubled


def test_fold_pending_turn_achievements_none_when_nothing_rolled():
    game = make_game(["alice", "bob"])  # active, but no rolls taken
    assert engine.fold_pending_turn_achievements(game) is None
    # and a lobby game has no turn to fold
    lobby = engine.new_game("T1", "C1", "alice")
    assert engine.fold_pending_turn_achievements(lobby) is None


def test_bust_forfeits_the_against_all_odds_record():
    # Survive a dangerous roll, then bust: brains aren't kept, so no record.
    game = make_game(["alice", "bob"])
    t = game["turn"]
    t["cup"] = {"green": 0, "yellow": 0, "red": 3}
    t["shotguns"] = 2
    t["brains"] = 5
    t["rolls"] = 1
    engine.roll(game, ScriptedRng([0.9, 0.9, 0.9, BRAIN, RUNNER, RUNNER]))
    res = engine.roll(game, ScriptedRng([0.9, SHOTGUN, RUNNER, RUNNER]))
    assert res["busted"]
    alice = engine.get_player(game, "alice")
    assert alice["best_odds"] is None  # bust means the brains were lost


# ---------------- stoplight busts ----------------

# Draw values for a full 13-die cup (see the file header) plus face values for
# the colors the stoplight needs: a red die shows shotgun on int(r*6) in 1..3.
RED_DRAW = 0.9
YELLOW_DRAW = 0.5
GREEN_DRAW = 0.0
RED_SHOTGUN = 0.3


def test_stoplight_bust_counts_red_yellow_green_order():
    game = make_game(["alice", "bob"])
    result = engine.roll(
        game,
        ScriptedRng([RED_DRAW, YELLOW_DRAW, GREEN_DRAW,
                     RED_SHOTGUN, SHOTGUN, SHOTGUN]),
    )
    assert result["busted"]
    alice = engine.get_player(game, "alice")
    assert alice["first_roll_busts"] == 1
    assert alice["stoplight_busts"] == 1
    assert result["achievements"]["stoplight_busts"] == 1


def test_stoplight_bust_counts_the_green_yellow_red_mirror():
    game = make_game(["alice", "bob"])
    result = engine.roll(
        game,
        ScriptedRng([GREEN_DRAW, YELLOW_DRAW, RED_DRAW,
                     SHOTGUN, SHOTGUN, RED_SHOTGUN]),
    )
    assert result["busted"]
    assert engine.get_player(game, "alice")["stoplight_busts"] == 1


def test_first_roll_bust_in_another_color_order_is_not_a_stoplight():
    game = make_game(["alice", "bob"])
    result = engine.roll(
        game,
        ScriptedRng([GREEN_DRAW, GREEN_DRAW, GREEN_DRAW,
                     SHOTGUN, SHOTGUN, SHOTGUN]),
    )
    assert result["busted"]
    alice = engine.get_player(game, "alice")
    assert alice["first_roll_busts"] == 1
    assert alice["stoplight_busts"] == 0  # green-green-green isn't a stoplight
    assert result["achievements"]["stoplight_busts"] == 0


def test_stoplight_needs_the_opening_roll_to_be_the_bust():
    game = make_game(["alice", "bob"])
    # opener: two brains and a shotgun — a scare, not a bust
    engine.roll(game, ScriptedRng([GREEN_DRAW, GREEN_DRAW, GREEN_DRAW,
                                   BRAIN, BRAIN, SHOTGUN]))
    # second roll busts — too late for a stoplight
    result = engine.roll(
        game, ScriptedRng([GREEN_DRAW, GREEN_DRAW, GREEN_DRAW,
                           SHOTGUN, SHOTGUN, SHOTGUN])
    )
    assert result["busted"]
    alice = engine.get_player(game, "alice")
    assert alice["busts"] == 1
    assert alice["first_roll_busts"] == 0
    assert alice["stoplight_busts"] == 0
    assert result["achievements"]["stoplight_busts"] == 0


def test_a_banked_turn_folds_no_stoplight():
    game = make_game(["alice", "bob"])
    engine.roll(game, ScriptedRng([GREEN_DRAW, GREEN_DRAW, GREEN_DRAW,
                                   BRAIN, BRAIN, BRAIN]))
    outcome = engine.bank(game)
    assert outcome["achievements"]["stoplight_busts"] == 0
    assert engine.get_player(game, "alice")["stoplight_busts"] == 0


# ---------------- zero-brain turn flag (Vegetarian streak) ----------------


def test_bust_delta_marks_a_zero_brain_turn():
    game = make_game(["alice", "bob"])
    result = engine.roll(
        game, ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, SHOTGUN])
    )
    assert result["busted"]
    assert result["achievements"]["zero_brain_turn"] == 1


def test_bank_delta_marks_whether_the_turn_banked_zero():
    game = make_game(["alice", "bob"])
    engine.roll(game, ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN]))
    outcome = engine.bank(game)
    assert outcome["achievements"]["zero_brain_turn"] == 0  # banked 3
    # bob banks nothing at all — a voluntary zero bank is still a zero turn
    outcome = engine.bank(game)
    assert outcome["achievements"]["zero_brain_turn"] == 1


def test_fold_pending_turn_delta_has_no_zero_brain_flag():
    # An interrupted turn never completed, so it neither extends nor breaks
    # the streak — the key must be absent from its fold.
    game = make_game(["alice", "bob"])
    engine.roll(game, ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, RUNNER]))
    pending = engine.fold_pending_turn_achievements(game)
    assert pending is not None
    _user, delta = pending
    assert "zero_brain_turn" not in delta


# ---------------- first-turn feasts ----------------


def test_thirteen_bank_on_the_first_turn_counts_turn_and_seat():
    game = make_game(["alice", "bob"])  # order [alice, bob]
    game["turn"]["brains"] = 13
    outcome = engine.bank(game)  # alice, seat 0, round 1
    alice = engine.get_player(game, "alice")
    assert outcome["banked"] == 13
    assert alice["first_turn_13"] == 1
    assert alice["first_seat_13"] == 1
    assert outcome["achievements"]["first_turn_13"] == 1
    assert outcome["achievements"]["first_seat_13"] == 1


def test_thirteen_bank_from_a_later_seat_on_the_first_turn():
    game = make_game(["alice", "bob"])
    game["turn"]["brains"] = 2
    engine.bank(game)  # alice banks small, bob's turn (still round 1)
    game["turn"]["brains"] = 13
    outcome = engine.bank(game)  # bob, seat 1
    bob = engine.get_player(game, "bob")
    assert bob["first_turn_13"] == 1
    assert bob.get("first_seat_13", 0) == 0  # seat 1 is not the early bird
    assert outcome["achievements"]["first_turn_13"] == 1
    assert outcome["achievements"].get("first_seat_13", 0) == 0


def test_thirteen_bank_below_the_goal_or_later_does_not_count():
    game = make_game(["alice", "bob"])
    game["turn"]["brains"] = 12  # one brain short
    outcome = engine.bank(game)
    alice = engine.get_player(game, "alice")
    assert alice.get("first_turn_13", 0) == 0
    assert outcome["achievements"].get("first_turn_13", 0) == 0
    # later rounds don't count either, even for a 13-brain bank
    game["round"] = 2
    game["turn"]["brains"] = 13
    outcome = engine.bank(game)  # bob, round 2
    bob = engine.get_player(game, "bob")
    assert bob.get("first_turn_13", 0) == 0
    assert outcome["achievements"].get("first_turn_13", 0) == 0
