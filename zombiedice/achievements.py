"""Hidden achievements — pure catalog + evaluation, no DB/platform imports.

Mirrors engine.py: importable by both frontends, the store, and tests without
dragging in Postgres or Slack/Mattermost. A player's stats row (from
store.user_stats) is the only input; every badge is derived from it.

Two surfaces render this data:
- `/zd achievements` lists the whole CATALOG with progress meters. A "secret"
  subset stays `🔒 ??? — "hint"` until earned, then reveals its real name.
- `/zd stats` gains an earned summary and an `(n/total)` teaser.

Emoji are stored as unicode (the platform-neutral form): Slack renders unicode
emoji natively, Mattermost requires it. Only bold syntax and surrounding chrome
differ between the two renderers (see ui.py / mattermost/render.py).
"""

from dataclasses import dataclass
from typing import Callable, Optional

from . import engine as eng

# Net luck (outcome + survival) must clear ±this over at least
# LUCK_ACHIEVEMENT_MIN_ROLLS rolls to earn the two luck badges. Higher than
# engine.MIN_LUCK_ROLLS_FOR_STATS (the stats-card gate) — an achievement should
# be a firmer claim about a player's luck than "enough to show a number".
LUCK_ACHIEVEMENT_MIN_ROLLS = 50

# Odds badges compare the unrounded mathematical ratio to these "N:1 against"
# bars. eng.odds_against() is deliberately a headline-friendly rounded value,
# so it is suitable for display but not qualification: 96:1, for example,
# renders as 100:1 and must remain below a true 100:1 achievement threshold.
BULLSHIT_WIN_ODDS = 20
CHEATING_DEATH_ODDS = 100
SHOULD_BE_DEAD_ODDS = 1000

# Category order also drives the /zd achievements listing order.
MILESTONES = "Milestones"
BRAIN_LADDER = "Brain Ladder"
PRESS_YOUR_LUCK = "Press Your Luck"
WALL_OF_SHAME = "Wall of Shame"
FEATS = "Feats"


@dataclass(frozen=True)
class Achievement:
    key: str
    name: str
    emoji: str
    description: str  # how to earn it (shown once earned, or while locked & not secret)
    category: str
    value_fn: Callable  # stats -> current progress value (a number)
    goal: float  # earned when value_fn(stats) >= goal (subject to gate_fn)
    secret: bool = False
    hint: str = ""  # shown while a secret badge is still locked
    gate_fn: Optional[Callable] = None  # extra bool that must hold to earn
    progress_fn: Optional[Callable] = None  # (current, goal, stats) -> label
    reversible: bool = False  # value can dip back below the bar (net luck); the
    # claim is intentionally sticky once earned, so reconcile must never prune it


# ---------- value / progress helpers ----------


def _net_luck(stats):
    return (stats.get("luck_outcome") or 0.0) + (stats.get("luck_survival") or 0.0)


def _luck_rolls(stats):
    return stats.get("luck_rolls") or 0


def _odds_value(stats):
    """The player's exact best banked 'N:1 against' ratio, or zero when no
    Against All Odds record exists. Keep this unrounded for qualification."""
    best = stats.get("best_odds")
    if best is None or best <= 0:
        return 0
    return (1 / best) - 1


def _luck_gate(stats):
    return _luck_rolls(stats) >= LUCK_ACHIEVEMENT_MIN_ROLLS


def _column(name):
    return lambda s: s.get(name, 0) or 0


def _default_progress(current, goal, stats):
    # Meter reads "1420/1978"; cap the numerator so an earned badge shows a full
    # bar rather than an over-100% count.
    return f"{int(min(current, goal))}/{int(goal)}"


def _odds_progress(current, goal, stats):
    survival = stats.get("best_odds")
    display = eng.odds_against(survival) if survival is not None else 0
    best = "no record yet" if display <= 0 else f"{display}:1"
    return f"{best} → {int(goal)}:1"


def _luck_progress(current, goal, stats):
    return (
        f"{_net_luck(stats):+.1f} net luck over "
        f"{_luck_rolls(stats)}/{LUCK_ACHIEVEMENT_MIN_ROLLS} rolls"
    )


# ---------- the catalog ----------

CATALOG = [
    # Milestones — games & wins & busts, all from existing columns.
    Achievement("patient_zero", "Patient Zero", "🧟",
                "Play your first game", MILESTONES, _column("games"), 1),
    Achievement("shambler", "Shambler", "🚶",
                "Play 10 games", MILESTONES, _column("games"), 10),
    Achievement("ghoul", "Ghoul", "👻",
                "Play 50 games", MILESTONES, _column("games"), 50),
    Achievement("revenant", "Revenant", "🪦",
                "Play 100 games", MILESTONES, _column("games"), 100),
    Achievement("first_blood", "First Blood", "🩸",
                "Win your first game", MILESTONES, _column("wins"), 1),
    Achievement("alpha_of_the_horde", "Alpha of the Horde", "🐺",
                "Win 10 games", MILESTONES, _column("wins"), 10),
    Achievement("apex_predator", "Apex Predator", "🦁",
                "Win 50 games", MILESTONES, _column("wins"), 50),
    Achievement("undying", "Undying", "♾️",
                "Win 100 games", MILESTONES, _column("wins"), 100),
    Achievement("shotgun_magnet", "Shotgun Magnet", "🧲",
                "Bust 100 times", MILESTONES, _column("busts"), 100),

    # Brain ladder — lifetime brains banked, keyed to zombie-film release years.
    Achievement("bakers_dozen", "Baker's Dozen", "🥖",
                "Bank 13 brains all-time", BRAIN_LADDER, _column("brains"), 13),
    Achievement("re_your_brains", "Re: Your Brains", "🎵",
                "Bank 100 brains all-time (JoCo would be proud)",
                BRAIN_LADDER, _column("brains"), 100),
    Achievement("white_zombie", "White Zombie", "🎬",
                "Bank 1932 brains — the first zombie feature film",
                BRAIN_LADDER, _column("brains"), 1932),
    Achievement("night_of_the_living_dead", "Night of the Living Dead", "🌙",
                "Bank 1968 brains — Romero's original",
                BRAIN_LADDER, _column("brains"), 1968),
    Achievement("dawn_of_the_dead", "Dawn of the Dead", "🌅",
                "Bank 1978 brains — the mall is ours",
                BRAIN_LADDER, _column("brains"), 1978),
    Achievement("return_of_the_living_dead", "Return of the Living Dead", "🧟‍♂️",
                "Bank 1985 brains — the ones who coined \"BRAAAINS\"",
                BRAIN_LADDER, _column("brains"), 1985),
    Achievement("twenty_eight_brains_later", "28 Brains Later", "⏳",
                "Bank 2002 brains — don't get infected",
                BRAIN_LADDER, _column("brains"), 2002),
    Achievement("zombieland", "Zombieland", "🎢",
                "Bank 2009 brains — remember rule #1: cardio",
                BRAIN_LADDER, _column("brains"), 2009),
    Achievement("world_war_z", "World War Z", "🌍",
                "Bank 2013 brains — a global outbreak of yours",
                BRAIN_LADDER, _column("brains"), 2013),

    # Press-your-luck — best turn, best banked odds, and net luck.
    # The single-turn brain ladder (a Halo-style medal ramp of increasingly
    # absurd names). The 13 rung is the existing One-Turn Wonder below — no
    # duplicate badge for it.
    Achievement("brain_spree", "Brain Spree", "🍴",
                "Bank 5 brains in a single turn", PRESS_YOUR_LUCK,
                _column("best_turn"), 5),
    Achievement("brain_frenzy", "Brain Frenzy", "🤤",
                "Bank 6 brains in a single turn", PRESS_YOUR_LUCK,
                _column("best_turn"), 6),
    Achievement("brain_rampage", "Brain Rampage", "😈",
                "Bank 7 brains in a single turn", PRESS_YOUR_LUCK,
                _column("best_turn"), 7),
    Achievement("overbite", "Overbite", "🦷",
                "Bank 8 brains in a single turn", PRESS_YOUR_LUCK,
                _column("best_turn"), 8),
    Achievement("braintacular", "Braintacular", "✨",
                "Bank 9 brains in a single turn", PRESS_YOUR_LUCK,
                _column("best_turn"), 9),
    Achievement("brainatrocity", "Brainatrocity", "😱",
                "Bank 10 brains in a single turn", PRESS_YOUR_LUCK,
                _column("best_turn"), 10),
    Achievement("brainimajaro", "Brainimajaro", "🗻",
                "Bank 11 brains in a single turn", PRESS_YOUR_LUCK,
                _column("best_turn"), 11),
    Achievement("brainastrophe", "Brainastrophe", "💥",
                "Bank 12 brains in a single turn", PRESS_YOUR_LUCK,
                _column("best_turn"), 12),
    Achievement("one_turn_wonder", "One-Turn Wonder", "🌟",
                "Bank 13 brains in a single turn", PRESS_YOUR_LUCK,
                _column("best_turn"), 13),
    Achievement("brainpocalypse", "Brainpocalypse", "☄️",
                "Bank 14 brains in a single turn", PRESS_YOUR_LUCK,
                _column("best_turn"), 14),
    Achievement("brainpilled", "Brainpilled", "🥴",
                "Bank 15 brains in a single turn", PRESS_YOUR_LUCK,
                _column("best_turn"), 15),
    Achievement("bullshit_win", "Bullshit Win", "🎲",
                "Bank a turn against odds of at least 20:1", PRESS_YOUR_LUCK,
                _odds_value, BULLSHIT_WIN_ODDS, progress_fn=_odds_progress),
    Achievement("cheating_death", "Cheating Death", "💀",
                "Bank a turn against odds of at least 100:1", PRESS_YOUR_LUCK,
                _odds_value, CHEATING_DEATH_ODDS, secret=True,
                hint="Press your luck far past where any sane zombie would stop.",
                progress_fn=_odds_progress),
    Achievement("should_be_dead", "Should Be Dead", "⚰️",
                "Bank a turn against odds of at least 1000:1", PRESS_YOUR_LUCK,
                _odds_value, SHOULD_BE_DEAD_ODDS, secret=True,
                hint="Survive something that statistically should have ended you.",
                progress_fn=_odds_progress),
    Achievement("born_under_a_lucky_star", "Born Under a Lucky Star", "🍀",
                f"Reach +25 net luck over {LUCK_ACHIEVEMENT_MIN_ROLLS}+ rolls",
                PRESS_YOUR_LUCK, _net_luck, 25,
                gate_fn=_luck_gate, progress_fn=_luck_progress, reversible=True),
    Achievement("cursed", "Cursed", "☠️",
                f"Reach −25 net luck over {LUCK_ACHIEVEMENT_MIN_ROLLS}+ rolls",
                PRESS_YOUR_LUCK, lambda s: -_net_luck(s), 25, secret=True,
                hint="The dice have it in for you. Keep rolling; they'll prove it.",
                gate_fn=_luck_gate, progress_fn=_luck_progress, reversible=True),

    # Shame — the dishonourable tallies.
    Achievement("faceplant", "Faceplant", "🤦",
                "Bust on your very first roll of a turn", WALL_OF_SHAME,
                _column("first_roll_busts"), 1),
    Achievement("so_close", "So Close", "😭",
                "Lose a game sitting on 12 brains", WALL_OF_SHAME,
                _column("lost_with_12"), 1),
    Achievement("brain_donor", "Brain Donor", "🧠",
                "Drop 250 brains to busts all-time", WALL_OF_SHAME,
                _column("brains_dropped"), 250),
    Achievement("first_loser", "First Loser", "🥈",
                "Lose a heads-up tiebreak — the two of you played for the win "
                "and you lost", WALL_OF_SHAME,
                _column("heads_up_losses"), 1),
    Achievement("vegetarian", "Vegetarian", "🥦",
                "Bank zero brains on three turns in a row", WALL_OF_SHAME,
                _column("zero_brain_streak_best"), 3),

    # Feats — new per-game / per-turn tracking.
    Achievement("flawless_feast", "Flawless Feast", "🍽️",
                "Win a game without busting once", FEATS,
                _column("flawless_wins"), 1),
    Achievement("double_tap", "Double Tap", "🔫",
                "Win two games in a row", FEATS,
                _column("win_streak_best"), 2),
    Achievement("horde_master", "Horde Master", "👑",
                "Win a game of 6 or more players", FEATS,
                _column("big_game_wins"), 1),
    Achievement("just_enough_brains", "Just Enough Brains", "🎯",
                "Win a game with exactly 13 brains", FEATS,
                _column("exact13_wins"), 1, secret=True,
                hint="Win by the narrowest possible margin — not one brain more."),
    Achievement("sudden_death", "Sudden Death", "⚔️",
                "Win a tiebreak round", FEATS,
                _column("tiebreak_wins"), 1, secret=True,
                hint="Force a game to overtime, then take it."),
    Achievement("ate_the_whole_cup", "Ate the Whole Cup", "🥤",
                "Bank a turn that emptied and refilled the cup", FEATS,
                _column("cup_clears"), 1, secret=True,
                hint="Draw so many dice in one turn that the cup runs dry — "
                "then keep them."),
    Achievement("adrenaline_junkie", "Adrenaline Junkie", "💉",
                "Take 8 or more rolls in a single turn", FEATS,
                _column("max_turn_rolls"), 8, secret=True,
                hint="Press your luck, and press it, and press it..."),
    Achievement("rainbow", "Rainbow", "🌈",
                "Roll green, yellow, and red dice all in one roll", FEATS,
                _column("rainbow_rolls"), 1, secret=True,
                hint="A single roll showing every color of the horde."),
    Achievement("graveyard_shift", "Graveyard Shift", "🌑",
                "Play a game started between midnight and 4am UTC", FEATS,
                _column("graveyard_games"), 1, secret=True,
                hint="Some zombies only come out in the small hours."),
    Achievement("thriller_night", "Thriller Night", "🎃",
                "Play a game on Halloween (Oct 31, UTC)", FEATS,
                _column("halloween_games"), 1, secret=True,
                hint="'Cause this is thriller, thriller night..."),
    Achievement("fast_food", "Fast Food", "🍔",
                "Bank 13 or more brains on your very first turn of a game",
                FEATS, _column("first_turn_13"), 1),
    Achievement("early_bird", "The Early Bird Gets the Brains", "🐦",
                "Go first and bank 13 or more brains on your very first turn",
                FEATS, _column("first_seat_13"), 1),
    Achievement("one_shot_one_kill", "One-Shot, One Kill", "🪖",
                "Win the game on the turn you first reach 13 brains — as the "
                "last player of the round, nobody else got a chance",
                FEATS, _column("snipe_wins"), 1, secret=True,
                hint="Camp the last seat, take the shot, and let them wonder "
                "where it came from."),
    Achievement("from_the_jaws_of_defeat", "From the Jaws of Defeat", "🦈",
                "Win a round after another player already reached 13 brains — "
                "snatch the win they went for",
                FEATS, _column("overtake_wins"), 1),
    Achievement("stoplight", "The Stoplight", "🚦",
                "Bust on your first roll with the dice in traffic-light order "
                "(red-yellow-green or green-yellow-red)",
                FEATS, _column("stoplight_busts"), 1, secret=True,
                hint="Even a three-shotgun wipeout can be color-coordinated."),
]

CATALOG_BY_KEY = {a.key: a for a in CATALOG}

# Keys whose underlying value can fall back below the bar (net luck), so the
# claim is intentionally sticky and the reconcile pass must never prune it (see
# reconcile_claims / Codex v1 finding 1). Everything else is monotonic.
REVERSIBLE_KEYS = frozenset(a.key for a in CATALOG if a.reversible)


# ---------- evaluation ----------


def _evaluate_one(spec, stats, earned_keys):
    current = spec.value_fn(stats)
    earned = current >= spec.goal
    if earned and spec.gate_fn is not None:
        earned = bool(spec.gate_fn(stats))
    # A badge stays earned once it's been persisted (store.user_achievements),
    # even if its live value later dips back below the threshold — the fix for
    # relockable luck badges (Codex finding 1). earned_keys is that persisted
    # set; None (the pure default) means "no persisted state", so evaluate stays
    # a pure function of stats for the existing tests.
    earned = earned or spec.key in earned_keys
    progress = (spec.progress_fn or _default_progress)(current, spec.goal, stats)
    return {
        "key": spec.key,
        "name": spec.name,
        "emoji": spec.emoji,
        "description": spec.description,
        "category": spec.category,
        "secret": spec.secret,
        "hint": spec.hint,
        "earned": earned,
        "current": current,
        "goal": spec.goal,
        "progress_label": progress,
    }


def evaluate(stats, earned_keys=None):
    """Every achievement's status for a player. `stats` is a store.user_stats
    row (or None for a player with no games yet — treated as all-zero). Returns
    a list of dicts, one per CATALOG entry, in catalog order.

    earned_keys is the player's persisted-earned set (store.earned_achievements
    keys); a badge shows earned if its live value clears the bar OR it's in that
    set. Defaults to an empty set, so with no argument evaluate is a pure
    function of stats — today's behavior, and what the pure tests exercise."""
    stats = stats or {}
    earned_keys = earned_keys or set()
    return [_evaluate_one(spec, stats, earned_keys) for spec in CATALOG]


def earned_count(stats, earned_keys=None):
    """(n_earned, total) — drives the `(7/37)` teaser on the stats card. Unions
    the persisted earned_keys, like evaluate."""
    evald = evaluate(stats, earned_keys)
    return sum(1 for a in evald if a["earned"]), len(evald)


def reconcile_claims(stats, persisted_keys):
    """(to_insert, to_delete) for a player, the pure core of the reconcile pass.

    to_insert: authoritatively-earned keys not yet persisted — the seed set.
    to_delete: persisted keys that are in the catalog, are NOT authoritatively
    earned, and are NOT reversible — i.e. monotonic double-count artifacts (a
    Shotgun Magnet off a single win, a Double Tap off one win, a Brain Donor
    the counter self-heals below). Reversible luck badges (born_under_a_lucky_
    star, cursed) stay sticky once earned, so they're never pruned even when
    live net luck has dipped back below the bar (Codex v1 finding 1). Unknown /
    retired keys (no longer in the catalog) are left untouched — the
    `& set(CATALOG_BY_KEY)` guard — so a decommissioned badge isn't deleted.

    `authoritative` is evaluate(stats) with NO earned_keys, i.e. the pure
    value-derived earned set — stickiness is deliberately NOT OR'd in, so a
    counter that was inflated then corrected reads as not-earned and its
    artifact claim becomes deletable."""
    authoritative = {a["key"] for a in evaluate(stats) if a["earned"]}
    persisted = set(persisted_keys)
    to_insert = authoritative - persisted
    to_delete = (persisted & set(CATALOG_BY_KEY)) - authoritative - REVERSIBLE_KEYS
    return to_insert, to_delete
