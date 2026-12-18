"""Hourly sweeper for stale games on both platforms.

Instead of expiring a game the moment it's been idle 48h, the sweeper nudges
the player whose turn it is (or the lobby starter) every NUDGE_HOURS. Only
after CANCEL_HOURS (8 days) of continuous inactivity is the game cancelled.

The team_id prefix doubles as the platform discriminator: Mattermost games
are keyed "mm:<server_host>:<mm_team_id>", everything else is Slack.
"""

import logging
import threading
import time

from . import store
from .service import CANCEL_HOURS, NUDGE_HOURS

logger = logging.getLogger(__name__)

# How long a nudge lease holds: long enough to cover the platform post +
# finalize (seconds), short enough that a sweeper that dies mid-nudge
# auto-releases before the next hourly pass. Two sweepers firing within this
# window can't both claim the same game.
NUDGE_LEASE_SECONDS = 120


def sweep_once(db, slack_nudge, slack_expiry, mm_nudge, mm_expiry):
    """slack_nudge(team_id, channel_id, state) -> truthy if delivered;
    slack_expiry(team_id, channel_id); mm_nudge(state, channel_id) -> truthy
    if delivered; mm_expiry(state, channel_id).

    stale_open_games supplies candidates; revalidate_sweep_action revalidates
    each one atomically against the live row (a turn may have landed between
    the snapshot and the revalidation) and returns the action plus the fresh
    state. For a nudge it also claims a short-lived lease so a concurrent
    sweeper can't post a duplicate; the lease is finalized to the permanent
    last_nudge_at after confirmed delivery, or released on failure so the
    next sweep retries. The nudge text is built from the fresh state, so a
    turn that lands after the lock can still ping the previous player — a
    benign, best-effort race that doesn't reset the inactivity clock.

    Cancellation is committed up-front in revalidate_sweep_action; its
    announce is best-effort and a failed announce doesn't un-cancel the
    game."""
    for game_id, team, channel, _snapshot, _updated_at in store.stale_open_games(
        db, NUDGE_HOURS
    ):
        action, state = store.revalidate_sweep_action(
            db, game_id, NUDGE_HOURS, CANCEL_HOURS, NUDGE_LEASE_SECONDS
        )
        if action == "cancel":
            try:
                if team.startswith("mm:"):
                    mm_expiry(state, channel)
                else:
                    slack_expiry(team, channel)
            except Exception:
                logger.exception("failed to announce expiry for game %s", game_id)
        elif action == "nudge":
            delivered = False
            try:
                if team.startswith("mm:"):
                    delivered = bool(mm_nudge(state, channel))
                else:
                    delivered = bool(slack_nudge(team, channel, state))
            except Exception:
                logger.exception("failed to nudge for game %s", game_id)
            if not delivered:
                store.release_nudge(db, game_id)  # free the lease → retry next sweep
                continue
            try:
                store.finalize_nudge(db, game_id)
            except Exception:
                logger.exception("failed to finalize nudge for game %s", game_id)


def _sweep_loop(db, slack_nudge, slack_expiry, mm_nudge, mm_expiry):
    while True:
        time.sleep(3600)
        try:
            sweep_once(db, slack_nudge, slack_expiry, mm_nudge, mm_expiry)
        except Exception:
            logger.exception("sweeper pass failed")


_sweeper_started = False


def start_sweeper(db, slack_nudge, slack_expiry, mm_nudge, mm_expiry):
    global _sweeper_started
    if not _sweeper_started:
        _sweeper_started = True
        threading.Thread(
            target=_sweep_loop,
            args=(db, slack_nudge, slack_expiry, mm_nudge, mm_expiry),
            daemon=True,
        ).start()
