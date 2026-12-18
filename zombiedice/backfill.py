"""One-time reconciliation backfill for the derived player-stat columns.

Recomputes the shame stats (busts/first_roll_busts/brains_dropped/lost_with_12),
the luck columns, and the achievement columns absolutely from the retained games
history, then reconciles the persisted earned-achievement set (seed + prune).
After deploying a change that adds or repairs any of these, run this once:

    uv run python -m zombiedice.backfill

While this command runs it holds a **notify gate** (a session-exclusive
advisory lock) for its whole duration: live play continues normally, but any
achievement a player crosses during the run is claimed **silently** — the badge
is owned (so it won't re-announce afterward), only the unlock DM is suppressed.
This stops a pass that reconstructs a historical feat counter from firing a
retroactive flood of "achievement unlocked" notices for badges earned long ago.
The gate lifts as soon as the command finishes (or its process dies).

It's idempotent (recomputes each player's all-time total and writes it
absolutely), so it's safe to re-run — e.g. if a few games finished while it
ran. Each pass reads the game history and writes its column(s) in a single
transaction that locks the `games` table (SHARE ROW EXCLUSIVE), so it can't
interleave with a turn committing new state, a newly-created game, or another
backfill run. The double-count window earlier revisions warned about — a turn
whose game state committed just before the lock but whose additive counter write
lands just after the pass, counting it twice — is now closed at its source on
the live turn path: action_roll/action_bank fold every counter write into
locked_game's transaction (see store._TurnTx), so it commits atomically with the
game-state change and this backfill's table lock can never split the pair. The
sweeper-expiry, interactive `/zd cancel`, and bulk-uninstall folds are likewise
atomic — every live path folds its counter writes into the game-state
transaction, so none can be split from its state change. The final
earned-achievement pass (below) still RECONCILES claims — pruning any monotonic
false claim a pre-fix double-count already persisted — as defense-in-depth and
to repair history mis-persisted before the atomic fold shipped. For a busy
tenant a quiet moment and/or a second run is tidy but no longer required for
correctness. Passes:

- `lost_with_12`, seeded from the finished-game history the `games` table
  already retains.
- `busts`/`first_roll_busts`/`brains_dropped`, recomputed from every
  retained game regardless of status — only the live bust fold writes these
  three columns (the end-of-game result fold never touches them), so this
  backfill is their sole authoritative source and always recomputes the full
  total rather than topping up a partial one.
- the luck columns (`luck_outcome`/`luck_survival`/`luck_rolls`/`best_odds`),
  likewise recomputed absolutely from every retained game. Same caveat as
  first_roll_busts: games finished before luck tracking shipped carry no
  per-player luck, so they contribute 0 and the stat populates going forward.
- the achievement columns (per-turn `cup_clears`/`rainbow_rolls`/
  `max_turn_rolls`/`stoplight_busts`/`first_turn_13`/`first_seat_13` from
  every retained game, and end-of-game `flawless_wins`/`exact13_wins`/
  `tiebreak_wins`/`big_game_wins`/`heads_up_losses`/`snipe_wins`/
  `overtake_wins`/`graveyard_games`/`halloween_games`/win-streaks from
  finished games, replaying legacy rows by `(updated_at, id)` followed by
  post-deployment rows in authoritative `result_seq` order). The finished-game
  flags recompute fully from retained state — the heads-up-loss/snipe/overtake
  feats are pure functions of the end state, so even pre-feature games
  recompute; the turn counters carry the same caveat as luck — games finished
  before this shipped have no per-turn counters and contribute 0, so those
  columns populate from new play forward. Backfill only reconciles columns; it
  fires no retroactive unlock DMs (notices are for live play forward).
- the persisted earned-achievement set (`user_achievements`), reconciled LAST
  from the just-rewritten `user_stats` counters. This seeds earned-but-unpersisted
  badges (so the first live play after a backfill doesn't DM a flood of
  already-earned ones) AND prunes monotonic false claims that a transient
  double-count persisted before the fix — the self-heal for claims already
  mis-persisted. Reversible luck badges stay sticky and unknown/retired keys are
  left alone. Idempotent and silent (no DMs).
"""

import logging

from . import store
from .db import get_db

logger = logging.getLogger(__name__)


def main():
    logging.basicConfig(level=logging.INFO)
    db = get_db()
    # Hold the notify gate for the whole run so a live turn that observes a
    # counter this backfill has just rewritten upward claims its now-qualified
    # badges SILENTLY (no retroactive DM/outbox) rather than announcing an
    # old feat as a fresh unlock (Codex v7 #1). The badge is still owned, so it
    # won't re-announce once the gate lifts. Crash-safe: a dead process frees
    # the session lock.
    with store.backfill_notify_gate(db):
        updated = store.backfill_lost_with_12(db)
        logger.info("Backfilled lost_with_12 for %d player(s).", updated)
        updated = store.backfill_busts(db)
        logger.info(
            "Backfilled busts/first_roll_busts/brains_dropped for %d player(s).",
            updated,
        )
        updated = store.backfill_luck(db)
        logger.info("Backfilled luck stats for %d player(s).", updated)
        updated = store.backfill_achievements(db)
        logger.info("Backfilled achievement stats for %d player(s).", updated)
        # Reconcile the persisted earned-achievement set LAST, after every
        # counter above is written absolutely, so evaluate sees final stats. This
        # seeds earned-but-unpersisted badges (so the first live play won't DM a
        # flood) AND prunes monotonic false claims a transient double-count
        # persisted before the fix — the self-heal for already-mis-persisted
        # claims.
        reconciled = store.reconcile_earned_achievements(db)
        logger.info("Reconciled %d earned-achievement row(s).", reconciled)


if __name__ == "__main__":
    main()
