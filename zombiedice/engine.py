"""Zombie Dice game engine — pure logic, no Slack/DB dependencies.

Official rules (Steve Jackson Games): 13 dice in the cup —
6 green (3 brain / 1 shotgun / 2 runner), 4 yellow (2/2/2),
3 red (1 brain / 3 shotgun / 2 runner). Draw 3, roll. Brains score,
3 shotguns bust the turn, runners re-roll. Bank anytime between rolls.
First to 13 brains at the end of a full round wins; ties play extra
rounds among the tied players only.

Game state is a plain JSON-serializable dict so it can live in Postgres.
"""

import random

DICE_FACES = {
    "green": ["brain", "brain", "brain", "shotgun", "runner", "runner"],
    "yellow": ["brain", "brain", "shotgun", "shotgun", "runner", "runner"],
    "red": ["brain", "shotgun", "shotgun", "shotgun", "runner", "runner"],
}

FULL_CUP = {"green": 6, "yellow": 4, "red": 3}
WINNING_SCORE = 13
BUST_SHOTGUNS = 3
DICE_PER_ROLL = 3
COLORS = ("green", "yellow", "red")

# Per-color face odds, derived from DICE_FACES so they can never drift out of
# sync with the actual dice. Each die has 6 faces.
SHOTGUN_P = {c: DICE_FACES[c].count("shotgun") / 6 for c in COLORS}
BRAIN_P = {c: DICE_FACES[c].count("brain") / 6 for c in COLORS}

# The "Against All Odds" record only celebrates a bank whose whole-turn survival
# probability was at most this — i.e. odds of at least 20:1 against. Milder banks
# aren't bullshit wins, just sensible ones. 20:1 against means surviving 1 time
# in 21, so the cutoff is 1/21 (≈0.0476), not 1/20 — at 0.05 the true odds are
# only 19:1, which odds_against would (correctly) render as "19:1", breaking the
# ">= 20:1" promise in the UI.
BULLSHIT_WIN_MAX_SURVIVAL = 1 / 21

# Fewer rolls than this and a player's own luck rating is too noisy to show on
# their /zd stats card (the leaderboard's gate is higher — see store).
MIN_LUCK_ROLLS_FOR_STATS = 10


def cup_total(cup):
    return cup["green"] + cup["yellow"] + cup["red"]


def _draw_die(cup, rng):
    pick = int(rng.random() * cup_total(cup))
    for color in ("green", "yellow", "red"):
        if pick < cup[color]:
            cup[color] -= 1
            return color
        pick -= cup[color]
    raise RuntimeError("drew from an empty cup")


def _draw_compositions(cup, brains_pile, k):
    """Exact distribution over the color multisets of `k` dice drawn from the
    cup, mirroring _draw_die (draw without replacement) and roll()'s mid-draw
    refill from the brains pile. Returns [((n_green, n_yellow, n_red), prob)].

    If the cup and pile together can't supply k dice, fewer are drawn — the
    same short draw roll() does when it hits an empty cup with an empty pile.
    Validated against the engine by Monte Carlo (see the luck test harness)."""
    results = {}

    def rec(cup, pile, remaining, prob, drawn):
        total = cup["green"] + cup["yellow"] + cup["red"]
        if remaining == 0 or (total == 0 and not any(pile.values())):
            key = tuple(drawn[c] for c in COLORS)
            results[key] = results.get(key, 0.0) + prob
            return
        if total == 0:  # refill once from the brains pile, exactly as roll() does
            cup = {c: cup[c] + pile[c] for c in COLORS}
            pile = {c: 0 for c in COLORS}
            total = cup["green"] + cup["yellow"] + cup["red"]
        for color in COLORS:
            if cup[color] > 0:
                nc = dict(cup)
                nc[color] -= 1
                nd = dict(drawn)
                nd[color] += 1
                rec(nc, pile, remaining - 1, prob * cup[color] / total, nd)

    rec(dict(cup), dict(brains_pile), k, 1.0, {c: 0 for c in COLORS})
    return list(results.items())


def _shotgun_count_dist(shotgun_probs):
    """Poisson-binomial pmf: P(exactly n shotguns) among independent dice with
    the given per-die shotgun probabilities. Returns a list indexed by n."""
    dist = [1.0]
    for s in shotgun_probs:
        nxt = [0.0] * (len(dist) + 1)
        for i, pv in enumerate(dist):
            nxt[i] += pv * (1 - s)
            nxt[i + 1] += pv * s
        dist = nxt
    return dist


def roll_odds(cup, runners, shotguns, brains_pile=None):
    """Analytic odds for the next roll from an exact pre-roll state — how
    likely the roll is to bust, and how many brains/shotguns it owes on
    average, given the cup, carried runners, and shotguns already this turn.

    Returns (p_bust, exp_brains, exp_shotguns). The draw is modelled without
    replacement from the cup (and the brains-pile refill), the faces as
    independent per-color rolls — matching engine.roll() exactly.
    """
    brains_pile = brains_pile or {c: 0 for c in COLORS}
    need = BUST_SHOTGUNS - shotguns  # shotguns this roll must land to bust
    k = DICE_PER_ROLL - len(runners)  # dice drawn from the cup
    runner_shotgun = [SHOTGUN_P[c] for c in runners]

    p_bust = exp_brains = exp_shotguns = 0.0
    for counts, prob in _draw_compositions(cup, brains_pile, max(k, 0)):
        drawn = [c for c, n in zip(COLORS, counts) for _ in range(n)]
        rolled = list(runners) + drawn
        exp_brains += prob * sum(BRAIN_P[c] for c in rolled)
        exp_shotguns += prob * sum(SHOTGUN_P[c] for c in rolled)
        if need <= 0:
            p_bust += prob
        else:
            dist = _shotgun_count_dist(runner_shotgun + [SHOTGUN_P[c] for c in drawn])
            p_bust += prob * sum(dist[need:])
    return p_bust, exp_brains, exp_shotguns


def odds_against(survival):
    """Turn a survival probability into an integer 'N:1 against' ratio for the
    'Against All Odds' story — survival 1/64 → 63:1. Rounded to something that
    reads like a headline: exact under 100:1, nearest 10 up to 1000, nearest
    100 beyond. Returns at least 1."""
    survival = max(min(survival, 1.0), 1e-12)
    ratio = (1 - survival) / survival
    if ratio < 100:
        return max(round(ratio), 1)
    if ratio < 1000:
        return int(round(ratio / 10) * 10)
    return int(round(ratio / 100) * 100)


# Luck accumulators seeded on every fresh turn, and — crucially — backfilled
# onto any turn that predates this feature (see _ensure_turn_luck). A game that
# was mid-turn at deploy time has a serialized turn dict without these keys; the
# next roll/bank must not KeyError on them.
_TURN_LUCK_DEFAULTS = {
    "luck_outcome": 0.0,
    "luck_survival": 0.0,
    "luck_rolls": 0,
    "survival": 1.0,
    "riskiest": None,
}


def _ensure_turn_luck(turn):
    """Legacy-safe: seed missing luck fields on a turn deserialized from before
    the luck feature shipped, so an in-flight game can still roll and bank. A
    turn already carrying them is left untouched (setdefault no-ops)."""
    for key, default in _TURN_LUCK_DEFAULTS.items():
        turn.setdefault(key, default)


def new_turn():
    return {
        "cup": dict(FULL_CUP),
        "brains_pile": {"green": 0, "yellow": 0, "red": 0},
        "runners": [],
        "brains": 0,
        "shotguns": 0,
        "rolls": 0,
        "last_roll": [],
        "history": [],
        "cup_refilled": False,
        # Count of rolls this turn that showed all three dice colors at once —
        # the raw material for the "Rainbow" achievement, folded onto the player
        # at turn end (see _fold_turn_achievements). Legacy turns lack it; every
        # read uses .get(..., 0) so an in-flight pre-feature turn is safe.
        "rainbows": 0,
        # Press-your-luck bookkeeping, accrued per roll (see roll()) and folded
        # into the player at turn end (bust or bank). luck_outcome/luck_survival/
        # luck_rolls are this turn's contribution to the leaderboard's luck
        # rating. survival is the running product of every roll's survival odds
        # — the probability the turn would still be alive here, which is what can
        # reach 1000:1 (a single roll caps near 8:1). riskiest snapshots the
        # turn's single most dangerous moment. Together they're the raw material
        # for the "Against All Odds" record, realized only if the turn is banked
        # (a bust means you didn't keep the brains).
        **dict(_TURN_LUCK_DEFAULTS),
    }


def new_game(team_id, channel_id, started_by):
    return {
        "team_id": team_id,
        "channel_id": channel_id,
        "started_by": started_by,
        "status": "lobby",
        "slots": None,
        "players": [_new_player(started_by)],
        "order": [],
        "current": 0,
        "round": 1,
        "final_round": False,
        "final_round_triggered_by": None,
        "tiebreak": False,
        "turn": None,
        "winner": None,
        "turn_msg_ts": None,
        "lobby_msg_ts": None,
    }


def _new_player(user_id):
    return {
        "id": user_id,
        "score": 0,
        "busts": 0,
        "brains_dropped": 0,
        "brains_banked": 0,
        "best_turn": 0,
        "first_roll_busts": 0,
        # Luck rating, accumulated per roll and persisted like busts (see
        # roll()/bank()): luck_outcome is brains-earned-vs-owed plus
        # shotguns-dodged-vs-owed; luck_survival is the zero-mean press-your-luck
        # score (+p_bust for surviving a roll, -(1-p_bust) for busting), so
        # coin-flips wash out and only beating long odds accumulates. luck_rolls
        # is the sample size behind them. best_odds is the smallest whole-turn
        # survival probability the player has ever banked (their most improbable
        # "Against All Odds" win); best_odds_snapshot narrates it.
        "luck_outcome": 0.0,
        "luck_survival": 0.0,
        "luck_rolls": 0,
        "best_odds": None,
        "best_odds_snapshot": None,
        # Hidden-achievement accumulators, folded at turn end like the luck
        # ones (see _fold_turn_achievements): cup_clears counts banked turns
        # that drank the cup dry and refilled it; max_turn_rolls is the most
        # rolls survived in one turn; rainbow_rolls counts rolls that showed all
        # three dice colors at once; stoplight_busts counts opening-roll busts
        # whose dice landed in traffic-light color order; first_turn_13 /
        # first_seat_13 count 13+ brain banks on the game's opening turn (any
        # seat / seat 0). Backfillable from retained state.
        "cup_clears": 0,
        "max_turn_rolls": 0,
        "rainbow_rolls": 0,
        "stoplight_busts": 0,
        "first_turn_13": 0,
        "first_seat_13": 0,
    }


def get_player(game, user_id):
    return next((p for p in game["players"] if p["id"] == user_id), None)


def add_player(game, user_id):
    if game["status"] != "lobby" or get_player(game, user_id):
        return False
    game["players"].append(_new_player(user_id))
    return True


def remove_player(game, user_id):
    if game["status"] != "lobby":
        return False
    before = len(game["players"])
    game["players"] = [p for p in game["players"] if p["id"] != user_id]
    return len(game["players"]) < before


def start_game(game, rng=random):
    if game["status"] != "lobby" or not game["players"]:
        return False
    order = [p["id"] for p in game["players"]]
    _shuffle(order, rng)
    game["order"] = order
    game["current"] = 0
    game["status"] = "active"
    game["turn"] = new_turn()
    return True


def _shuffle(items, rng):
    for i in range(len(items) - 1, 0, -1):
        j = int(rng.random() * (i + 1))
        items[i], items[j] = items[j], items[i]


def current_player_id(game):
    return game["order"][game["current"]]


def roll(game, rng=random):
    """Roll up to 3 dice: kept runners first, the rest drawn from the cup.

    Official rule: if the cup can't supply a draw, the brain dice go back
    in the cup but the brain count is kept.
    """
    turn = game["turn"]
    _ensure_turn_luck(turn)  # legacy-safe for a turn deserialized pre-feature
    # Snapshot the pre-roll state and its odds before any dice are drawn — the
    # baseline the roll's luck is measured against (see _accrue_luck below).
    pre_cup = dict(turn["cup"])
    pre_runners = list(turn["runners"])
    pre_shotguns = turn["shotguns"]
    pre_brains = turn["brains"]
    p_bust, exp_brains, exp_shotguns = roll_odds(
        pre_cup, pre_runners, pre_shotguns, turn["brains_pile"]
    )
    dice = list(turn["runners"])
    turn["runners"] = []
    refilled = False
    while len(dice) < DICE_PER_ROLL:
        if cup_total(turn["cup"]) == 0:
            for color in ("green", "yellow", "red"):
                turn["cup"][color] += turn["brains_pile"][color]
                turn["brains_pile"][color] = 0
            turn["cup_refilled"] = True
            refilled = True
            if cup_total(turn["cup"]) == 0:
                break
        dice.append(_draw_die(turn["cup"], rng))

    results = [
        {"color": color, "face": DICE_FACES[color][int(rng.random() * 6)]}
        for color in dice
    ]
    for r in results:
        if r["face"] == "brain":
            turn["brains"] += 1
            turn["brains_pile"][r["color"]] += 1
        elif r["face"] == "shotgun":
            turn["shotguns"] += 1
        else:
            turn["runners"].append(r["color"])
    # A "rainbow": all three dice colors showing in a single roll (the drawn +
    # carried dice, whatever their faces). Counted per turn and folded onto the
    # player at turn end for the hidden Rainbow achievement.
    if len({r["color"] for r in results}) == 3:
        turn["rainbows"] = turn.get("rainbows", 0) + 1
    turn["last_roll"] = results
    turn["rolls"] += 1
    turn.setdefault("history", []).append(
        {
            "roll": turn["rolls"],
            "results": results,
            "cup": cup_total(turn["cup"]),
            "refilled": refilled,
        }
    )

    busted = turn["shotguns"] >= BUST_SHOTGUNS
    _accrue_luck(turn, results, pre_cup, pre_runners, pre_shotguns, pre_brains,
                 p_bust, exp_brains, exp_shotguns, busted)

    if busted:
        player = get_player(game, current_player_id(game))
        luck_delta = _fold_turn_luck(player, turn)
        ach_delta = _fold_turn_achievements(player, turn, banked=0)
        # A bust banks nothing: the turn extends the player's zero-brain streak
        # (the store folds it into user_stats; see record_turn_achievements).
        ach_delta["zero_brain_turn"] = 1
        player["busts"] += 1
        # The brains gathered this turn are dropped on a bust — the Wall of
        # Shame's total-brains-dropped tally. Tracked per-player here so the
        # backfill can recompute it from retained game state, like busts.
        player["brains_dropped"] = player.get("brains_dropped", 0) + turn["brains"]
        # A bust on the opening roll can only mean all three drawn dice came up
        # shotguns — the Wall of Shame's instant-wipeout tally.
        if turn["rolls"] == 1:
            player["first_roll_busts"] = player.get("first_roll_busts", 0) + 1
        return {
            "results": results,
            "busted": True,
            "brains_lost": turn["brains"],
            "history": turn["history"],
            "luck": luck_delta,
            "achievements": ach_delta,
            **_advance(game),
        }
    return {"results": results, "busted": False, "game_over": False}


def _accrue_luck(turn, results, pre_cup, pre_runners, pre_shotguns, pre_brains,
                 p_bust, exp_brains, exp_shotguns, busted):
    """Fold one roll's outcome into the turn's luck accumulators.

    outcome luck: brains earned beyond what the dice owed, plus shotguns
    dodged relative to expectation — positive means the faces broke your way.
    survival luck: +p_bust for surviving a roll, -(1-p_bust) for busting on
    it. Zero-mean by construction, so fair coin-flips cancel over time and only
    consistently beating (or losing to) the odds accumulates.

    Also tracks the running whole-turn survival probability and snapshots the
    single most improbable roll survived, for the "Against All Odds" record."""
    got_brains = sum(1 for r in results if r["face"] == "brain")
    got_shotguns = sum(1 for r in results if r["face"] == "shotgun")
    turn["luck_outcome"] += (got_brains - exp_brains) + (exp_shotguns - got_shotguns)
    turn["luck_survival"] += p_bust if not busted else -(1 - p_bust)
    turn["luck_rolls"] += 1
    if busted:
        return
    turn["survival"] *= (1 - p_bust)
    # The riskiest single moment survived this turn — snapshot it if this roll
    # was the longest odds yet (smaller survival probability = longer odds).
    if turn["riskiest"] is None or p_bust > turn["riskiest"]["p_bust"]:
        turn["riskiest"] = {
            "p_bust": p_bust,
            "shotguns": pre_shotguns,
            "brains": pre_brains,
            "cup": pre_cup,
            "runners": list(pre_runners),
        }


def _fold_turn_luck(player, turn):
    """Move a turn's accrued luck onto the player and return the folded delta
    (so the caller can persist it incrementally, like record_bust). Called once
    per turn — on bust (from roll) or bank — so luck is recorded regardless of
    how the game ends. Idempotent per turn: zeroes the turn's accumulators after
    folding so a defensive double-call can't double-count."""
    delta = {
        "outcome": turn["luck_outcome"],
        "survival": turn["luck_survival"],
        "rolls": turn["luck_rolls"],
    }
    player["luck_outcome"] = player.get("luck_outcome", 0.0) + delta["outcome"]
    player["luck_survival"] = player.get("luck_survival", 0.0) + delta["survival"]
    player["luck_rolls"] = player.get("luck_rolls", 0) + delta["rolls"]
    turn["luck_outcome"] = turn["luck_survival"] = 0.0
    turn["luck_rolls"] = 0
    return delta


def _stoplight_bust(turn):
    """1 when the turn's opening roll was a stoplight bust: three shotguns with
    the dice showing traffic-light color order (red-yellow-green or
    green-yellow-red). A first-roll bust is always three fresh drawn dice all
    shotguns, so only the draw order's color sequence decides it. Read from
    turn history, so it's 0 on a banked turn (the opener wasn't a bust) and on
    an empty/legacy turn."""
    history = turn.get("history") or []
    if not history:
        return 0
    first = history[0].get("results") or []
    if len(first) != DICE_PER_ROLL:
        return 0
    if any(r.get("face") != "shotgun" for r in first):
        return 0
    colors = tuple(r.get("color") for r in first)
    if colors in (("red", "yellow", "green"), ("green", "yellow", "red")):
        return 1
    return 0


def _fold_turn_achievements(player, turn, banked):
    """Move a turn's accrued achievement counters onto the player and return the
    folded delta (so the caller can persist it incrementally, like luck). Called
    once per turn — on bust (from roll, banked=0) or bank — mirroring
    _fold_turn_luck. cup_clears counts a banked turn that ran the cup dry and
    refilled it (a bust keeps nothing, so it can't clear the cup for a badge);
    max_turn_rolls is this turn's roll count (the caller GREATESTs it);
    rainbow_rolls is this turn's all-three-colors rolls; stoplight_busts is 1
    for an opening-roll bust in traffic-light color order (see _stoplight_bust).

    Legacy-safe (.get on every field) so a turn deserialized before this feature
    doesn't KeyError. Zeroes the turn's rainbow counter after folding so a
    defensive double-call can't double-count it (rolls/cup_refilled are read-only
    here; cup_clears/stoplight are derived, not accumulated on the turn)."""
    rolls = turn.get("rolls", 0)
    rainbows = turn.get("rainbows", 0)
    cleared = 1 if banked > 0 and turn.get("cup_refilled") else 0
    stoplight = _stoplight_bust(turn)
    player["cup_clears"] = player.get("cup_clears", 0) + cleared
    player["rainbow_rolls"] = player.get("rainbow_rolls", 0) + rainbows
    player["stoplight_busts"] = player.get("stoplight_busts", 0) + stoplight
    player["max_turn_rolls"] = max(player.get("max_turn_rolls", 0), rolls)
    turn["rainbows"] = 0
    return {
        "cup_clears": cleared,
        "rainbow_rolls": rainbows,
        "max_turn_rolls": rolls,
        "stoplight_busts": stoplight,
    }


def fold_pending_turn_luck(game):
    """Fold the current player's in-progress turn luck onto their player record
    when an active game ends mid-turn (manual cancel, sweeper expiry, bulk
    uninstall) — the roll(s) already happened, so the luck (often negative) must
    count and can't be discarded by walking away.

    Unlike bank(), no Against All Odds record is awarded: a cancelled turn's
    brains are forfeited, so its survival wasn't a "win". Returns
    (player_id, delta) for the caller to persist via record_luck, or None when
    there's nothing to fold (no active turn, or no rolls taken yet). Idempotent:
    _fold_turn_luck zeroes the turn's accumulators, so a second call is a no-op.
    """
    if game.get("status") != "active":
        return None
    turn = game.get("turn")
    if not turn:
        return None
    _ensure_turn_luck(turn)
    if turn["luck_rolls"] == 0:
        return None
    player = get_player(game, current_player_id(game))
    if player is None:
        return None
    delta = _fold_turn_luck(player, turn)
    return player["id"], delta


def fold_pending_turn_achievements(game):
    """Fold the current player's in-progress turn achievement counters onto
    their player record when an active game ends mid-turn (manual cancel,
    sweeper expiry, bulk uninstall). Mirrors fold_pending_turn_luck: the rolls
    already happened, so a rainbow rolled or an 8-roll press this turn must
    count and can't be discarded by walking away (Codex finding 2).

    banked=0 — a cancelled turn keeps no brains, so cup_clears stays 0 (you
    can't clear the cup for a badge on a turn you didn't bank), exactly as a
    bust folds. Returns (player_id, delta) for the caller to persist via
    record_turn_achievements, or None when there's nothing to fold (no active
    turn, or no rolls taken yet). Idempotent in effect: _fold_turn_achievements
    zeroes the turn's rainbow counter, and max_turn_rolls is persisted with
    GREATEST — so although a repeat call still returns max_turn_rolls == rolls,
    re-recording it can't inflate the stored value or double-count rainbows."""
    if game.get("status") != "active":
        return None
    turn = game.get("turn")
    if not turn:
        return None
    if turn.get("rolls", 0) == 0:
        return None
    player = get_player(game, current_player_id(game))
    if player is None:
        return None
    delta = _fold_turn_achievements(player, turn, banked=0)
    return player["id"], delta


def _bank_against_all_odds(player, turn):
    """On a bank, realize the turn's most improbable survival as a candidate
    for the player's "Against All Odds" record — but only if the whole-turn
    survival probability cleared the bullshit-win bar and the turn actually
    banked brains (surviving to bank nothing isn't a win). Keeps the single
    longest-odds banked turn the player has ever pulled off."""
    survival = turn.get("survival", 1.0)
    if turn["brains"] <= 0 or survival > BULLSHIT_WIN_MAX_SURVIVAL:
        return
    if player.get("best_odds") is None or survival < player["best_odds"]:
        player["best_odds"] = survival
        snap = dict(turn["riskiest"] or {})
        snap["survival"] = survival
        snap["banked"] = turn["brains"]
        snap["rolls"] = turn["rolls"]
        player["best_odds_snapshot"] = snap


def bank(game):
    player = get_player(game, current_player_id(game))
    turn = game["turn"]
    _ensure_turn_luck(turn)  # legacy-safe for a turn deserialized pre-feature
    banked = turn["brains"]
    history = turn.get("history", [])
    luck_delta = _fold_turn_luck(player, turn)
    ach_delta = _fold_turn_achievements(player, turn, banked=banked)
    _bank_against_all_odds(player, turn)
    # A 13+ brain bank on the game's opening round is a first-turn feast — and
    # from the first seat, the rarer early-bird version. Detected here rather
    # than in the end-of-game result fold: round/seat context is gone once the
    # turn advances, and a cancelled game shouldn't strand the feat anyway.
    if game["round"] == 1 and banked >= WINNING_SCORE:
        player["first_turn_13"] = player.get("first_turn_13", 0) + 1
        ach_delta["first_turn_13"] = ach_delta.get("first_turn_13", 0) + 1
        if game["current"] == 0:
            player["first_seat_13"] = player.get("first_seat_13", 0) + 1
            ach_delta["first_seat_13"] = ach_delta.get("first_seat_13", 0) + 1
    # Every banked turn settles the zero-brain streak: a 0-brain bank (legal
    # after rolling only runners/shotguns) extends it just like a bust; any
    # brains reset it. Cancelled mid-turn folds deliberately omit the key (a
    # turn that never completed neither extends nor breaks the streak).
    ach_delta["zero_brain_turn"] = 1 if banked == 0 else 0
    player["score"] += banked
    player["brains_banked"] += banked
    player["best_turn"] = max(player["best_turn"], banked)
    if player["score"] >= WINNING_SCORE and not game["final_round"]:
        game["final_round"] = True
        game["final_round_triggered_by"] = player["id"]
    return {
        "banked": banked,
        "history": history,
        "luck": luck_delta,
        "achievements": ach_delta,
        "best_odds": player.get("best_odds"),
        "best_odds_snapshot": player.get("best_odds_snapshot"),
        **_advance(game),
    }


def _advance(game):
    """Next player; at the end of a round apply final-round/tiebreak rules.

    Everyone gets an equal number of turns. At round end, if anyone is at
    13+, the highest score wins; tied leaders play extra rounds alone.
    """
    game["current"] += 1
    if game["current"] >= len(game["order"]):
        if game["final_round"]:
            contenders = [p for p in game["players"] if p["id"] in game["order"]]
            top = max(p["score"] for p in contenders)
            leaders = [p for p in contenders if p["score"] == top]
            if len(leaders) == 1:
                game["winner"] = leaders[0]["id"]
                game["status"] = "finished"
                game["turn"] = None
                return {"game_over": True, "winner_id": game["winner"]}
            game["tiebreak"] = True
            game["order"] = [p["id"] for p in leaders]
        game["current"] = 0
        game["round"] += 1
    game["turn"] = new_turn()
    return {"game_over": False, "next_player_id": current_player_id(game)}
