"""Platform-neutral game flow shared by the Slack and Mattermost frontends.

Every entry point takes a per-request platform adapter. The adapter contract
(duck-typed; see slack_platform.SlackAdapter and mattermost.platform):

  post(channel, view) -> msg_ref        raises CantPostError(help_text)
  update(channel, msg_ref, view)        best-effort; skips falsy msg_ref
  ephemeral(text)
  notify(user_id, view)                 best-effort private DM to a user
  is_admin(user_id) -> bool
  permalink(channel, msg_ref, game) -> str   link suffix (leading space) or ""
  mention(game, user_id) -> str
  view_lobby(game, game_id, initial=False)
  view_lobby_closed(game, reason_line)
  view_turn(game, game_id, rolled=False)
  view_turn_end(game, player_id, outcome_line, history, round_no)
  view_game_over(game)
  view_cancelled(game, by_user)
  view_text(text)
  view_leaderboard(rows, shame_rows=None, luck=None, odds_rows=None)
  view_unlock(specs)                    unlock-notice body for notify()
  text_outcome_busted(game, user_id, brains_lost)
  text_outcome_banked(game, user_id, banked, total)
  text_final_round_warning()
  text_nudge(game, user_id, link)
  text_lobby_nudge(game)
  text_cancel_ack()

Views are opaque to this module — only the adapter's post/update interpret
them. Game state may carry extra platform keys (usernames, mm_server_id,
mm_team_domain, platform) that the engine and this module ignore.
"""

import logging
import random

from . import achievements
from . import engine as eng
from . import store

logger = logging.getLogger(__name__)

NUDGE_HOURS = 48
CANCEL_HOURS = 192  # 8 days — after this much inactivity the game is cancelled
STALE_CANCEL_HOURS = 24
MIN_SLOTS = 2


class CantPostError(Exception):
    """The platform couldn't post to the channel; help_text tells the user
    how to let the bot in."""

    def __init__(self, help_text):
        super().__init__(help_text)
        self.help_text = help_text


# ---------- helpers ----------


def parse_new_command(text):
    """Split a slash command's text into (subcommand, slots).

    A bare or `new`-prefixed player count requests autostart: once the lobby
    fills to that many players the game starts on its own, no Start click
    needed. "" -> ("new", None), "4" / "new 4" -> ("new", 4),
    "cancel" -> ("cancel", None). Counts below MIN_SLOTS are ignored.
    """
    tokens = (text or "").strip().lower().split()
    if not tokens:
        return "new", None
    if tokens[0] == "new":
        return "new", _parse_slots(tokens[1:])
    if tokens[0].isdigit():
        return "new", _parse_slots(tokens)
    return tokens[0], None


def _parse_slots(tokens):
    if tokens and tokens[0].isdigit():
        n = int(tokens[0])
        if n >= MIN_SLOTS:
            return n
    return None


def post_turn_message(db, platform, game_id, game, rolled=False):
    """Post a turn message and remember its msg_ref.

    rolled=False is the fresh "your turn" prompt for the next player; rolled=True
    is the live turn message spun up on a player's first roll, leaving the prompt
    behind so each turn reads as its own beat of the conversation.
    """
    msg_ref = platform.post(
        game["channel_id"], platform.view_turn(game, game_id, rolled=rolled)
    )
    with store.locked_game(db, game_id) as (g, tx):
        if g and g["status"] == "active":
            g["turn_msg_ts"] = msg_ref


def finish_turn(db, platform, game_id, game, player_id, outcome_line, history,
                round_no, result, new_message=False, claimed_by_user=None,
                notification_destinations=None):
    """Post-commit render + notify for a closed-out turn — network I/O ONLY.

    All DB folds (the bust/luck/turn-counter writes and, on game-over, the
    result fold) already committed inside the caller's locked_game transaction,
    atomically with the game-state change (P2b). So this holds no transaction:
    it renders the turn-end, either announces game-over or posts the next turn,
    and fires the (already-claimed) unlock notices. `game` is the post-commit
    snapshot; `claimed_by_user`/`notification_destinations` were assembled in
    the lock.

    new_message=True posts the turn-end as a fresh message instead of editing
    game["turn_msg_ts"] — used when a player busts on their very first roll, so
    the "your turn" prompt is left behind like any other first-roll turn.
    """
    end_view = platform.view_turn_end(
        game, player_id, outcome_line, history, round_no
    )
    if new_message:
        platform.post(game["channel_id"], end_view)
    else:
        platform.update(game["channel_id"], game["turn_msg_ts"], end_view)
    claimed_by_user = claimed_by_user or {}
    notification_destinations = notification_destinations or {}
    if result.get("game_over"):
        platform.post(game["channel_id"], platform.view_game_over(game))
    else:
        post_turn_message(db, platform, game_id, game)
    _notify_claimed_achievements(
        platform, claimed_by_user, notification_destinations
    )


def _fold_game_over_results(tx, platform, game, game_id, claimed_by_user,
                            notification_destinations):
    """On game-over, fold the end-of-game result stats into the OPEN turn
    transaction (via tx), so they commit atomically with the state flip to
    'finished' (P2b). Assembles a notification destination for every player
    (pure — no network) and merges the result-fold's newly-owned claims into
    claimed_by_user. Mutates the two dicts in place."""
    for player in game["players"]:
        notification_destinations.setdefault(
            player["id"], _achievement_destination(platform, player["id"])
        )
    result_claims = tx.record_game_results(
        game["team_id"], game["players"], game["winner"],
        usernames=game.get("usernames"), game=game, game_id=game_id,
        notification_destinations=notification_destinations,
    )
    for user, keys in result_claims.items():
        claimed_by_user.setdefault(user, set()).update(keys)


def _achievement_destination(platform, user):
    """Describe notification ownership to the transactional store layer.

    Real adapters provide this method. The Slack-shaped fallback keeps simple
    third-party/test adapters compatible and preserves inline Slack behavior.
    """
    factory = getattr(platform, "achievement_notification_destination", None)
    if factory is not None:
        return factory(user)
    return {"platform": "slack"}


def _claimed_specs(keys):
    """Catalog-ordered renderer dictionaries for a returned set of keys."""
    return [
        {
            "key": spec.key,
            "name": spec.name,
            "emoji": spec.emoji,
            "description": spec.description,
        }
        for spec in achievements.CATALOG
        if spec.key in keys
    ]


def _notify_claimed_achievements(platform, claimed_by_user, destinations):
    """Send one best-effort inline Slack notice per user for this action.

    Mattermost claims already own durable outbox rows, so this path performs no
    network request for them and the action response never waits on DM setup.
    """
    for user, keys in claimed_by_user.items():
        destination = destinations.get(user)
        if not keys or not destination or destination.get("platform") != "slack":
            continue
        try:
            platform.notify(user, platform.view_unlock(_claimed_specs(keys)))
        except Exception:
            logger.warning(
                "achievement unlock notify failed for user=%s", user,
                exc_info=True,
            )


def _record_turn_luck(tx, game, user, result, notification_destination=None):
    """Fold a completed turn's luck into the turn transaction (bust or bank),
    committing atomically with the game-state update (P2b) — mirroring the bust
    fold. The engine hands back the per-turn delta in result['luck']; a banked
    turn may also carry an 'Against All Odds' snapshot. `tx` is the _TurnTx
    handle locked_game yields."""
    luck = result.get("luck")
    if not luck:
        return set()
    username = (game.get("usernames") or {}).get(user)
    return tx.record_luck(
        game["team_id"], user, username, luck,
        best_odds=result.get("best_odds"),
        best_odds_snapshot=result.get("best_odds_snapshot"),
        notification_destination=notification_destination,
    )


def validate_turn_action(platform, game, user, expected_rolls, msg_ref):
    """Returns an error string, 'stale' for silently-ignored clicks, or None."""
    if game is None or game["status"] != "active":
        return "That game is already over. `/zd` to start a new one!"
    if eng.current_player_id(game) != user:
        return (
            f"Patience, zombie — it's "
            f"{platform.mention(game, eng.current_player_id(game))}'s turn, "
            "not yours."
        )
    if game["turn"]["rolls"] != expected_rolls:
        return "stale"  # double-click or an outdated message
    if game["turn_msg_ts"] and msg_ref and msg_ref != game["turn_msg_ts"]:
        return "stale"
    return None


def can_cancel(db, platform, game_id, game, user):
    if user == game["started_by"]:
        return True
    if eng.get_player(game, user) and store.game_age_hours(db, game_id) >= STALE_CANCEL_HOURS:
        return True
    return platform.is_admin(user)


# ---------- slash subcommands ----------


def cmd_new(db, platform, team, channel, user, extra_state=None, slots=None):
    state = eng.new_game(team, channel, user)
    if slots:
        state["slots"] = slots
    if extra_state:
        state.update(extra_state)
    game_id = store.create_game(db, state)
    if game_id is None:
        platform.ephemeral(
            "There's already a Zombie Dice game in this channel — join it, "
            "or `/zd cancel` it first."
        )
        return
    try:
        msg_ref = platform.post(
            channel, platform.view_lobby(state, game_id, initial=True)
        )
    except CantPostError as e:
        store.delete_game(db, game_id)
        platform.ephemeral(e.help_text)
        return
    with store.locked_game(db, game_id) as (g, tx):
        if g:
            g["lobby_msg_ts"] = msg_ref


def cmd_rematch(db, platform, team, channel, user, extra_state=None):
    """Immediately starts a new game with everyone from the channel's last
    game already joined — no lobby, no Start click needed."""
    last = store.get_last_game(db, team, channel)
    if last is None:
        platform.ephemeral(
            "No previous game in this channel to rematch — `/zd` to start one!"
        )
        return
    _, last_game = last
    state = eng.new_game(team, channel, user)
    for p in last_game["players"]:
        eng.add_player(state, p["id"])
    usernames = dict(last_game.get("usernames") or {})
    if extra_state:
        usernames.update(extra_state.pop("usernames", None) or {})
        state.update(extra_state)
    if usernames:
        state["usernames"] = usernames

    game_id = store.create_game(db, state)
    if game_id is None:
        platform.ephemeral(
            "There's already a Zombie Dice game in this channel — join it, "
            "or `/zd cancel` it first."
        )
        return
    with store.locked_game(db, game_id) as (g, tx):
        if g is None:
            return
        eng.start_game(g, random)
        snapshot = g
    order_line = " → ".join(platform.mention(snapshot, u) for u in snapshot["order"])
    try:
        msg_ref = platform.post(
            channel,
            platform.view_lobby_closed(snapshot, f"rematch! Turn order: {order_line}"),
        )
    except CantPostError as e:
        store.delete_game(db, game_id)
        platform.ephemeral(e.help_text)
        return
    with store.locked_game(db, game_id) as (g, tx):
        if g:
            g["lobby_msg_ts"] = msg_ref
    post_turn_message(db, platform, game_id, snapshot)


def cmd_cancel(db, platform, team, channel, user):
    found = store.get_open_game(db, team, channel)
    if not found:
        platform.ephemeral("No game running in this channel.")
        return
    game_id, game = found
    if not can_cancel(db, platform, game_id, game, user):
        platform.ephemeral(
            "Only the game starter or a workspace admin can cancel — or "
            f"any player once the game has been idle {STALE_CANCEL_HOURS}h."
        )
        return
    with store.locked_game(db, game_id) as (g, tx):
        if g is None or g["status"] not in ("lobby", "active"):
            return
        # Fold the current player's in-progress turn luck AND achievement
        # counters before flipping to cancelled — the rolls happened, so the
        # (often negative) luck and any rainbow/roll counters must count and
        # can't be shed by cancelling. Persist them via tx (mirroring
        # action_roll/action_bank) so the folded counters commit atomically with
        # the status change — no separate follow-up transaction. No notification
        # destination: cancel never DMs, so the claim lands silently (the badge
        # is still claimed immediately, so a later reversal can't erase the
        # crossing — only the notice is suppressed).
        usernames = g.get("usernames") or {}
        pending_luck = eng.fold_pending_turn_luck(g)
        if pending_luck:
            luck_user, luck_delta = pending_luck
            tx.record_luck(
                g["team_id"], luck_user, usernames.get(luck_user), luck_delta
            )
        pending_ach = eng.fold_pending_turn_achievements(g)
        if pending_ach:
            ach_user, ach_delta = pending_ach
            tx.record_turn_achievements(
                g["team_id"], ach_user, usernames.get(ach_user), ach_delta
            )
        g["status"] = "cancelled"
        snapshot = g
    msg_ref = snapshot["turn_msg_ts"] or snapshot["lobby_msg_ts"]
    platform.update(channel, msg_ref, platform.view_cancelled(snapshot, user))
    platform.ephemeral(platform.text_cancel_ack())


def cmd_nudge(db, platform, team, channel):
    found = store.get_open_game(db, team, channel)
    if not found:
        platform.ephemeral("No game running in this channel.")
        return
    game_id, game = found
    if game["status"] == "lobby":
        platform.ephemeral(platform.text_lobby_nudge(game))
        return
    current = eng.current_player_id(game)
    link = platform.permalink(channel, game["turn_msg_ts"], game)
    platform.post(
        channel, platform.view_text(platform.text_nudge(game, current, link))
    )


def cmd_reprompt(db, platform, team, channel):
    """Resend the lobby or turn message as a brand-new post — a manual
    escape hatch for a message whose buttons stopped responding (a missed
    edit, a stale client render) so play can continue without cancelling."""
    found = store.get_open_game(db, team, channel)
    if not found:
        platform.ephemeral("No game running in this channel.")
        return
    game_id, game = found
    try:
        if game["status"] == "lobby":
            msg_ref = platform.post(channel, platform.view_lobby(game, game_id))
            with store.locked_game(db, game_id) as (g, tx):
                if g and g["status"] == "lobby":
                    g["lobby_msg_ts"] = msg_ref
        else:
            post_turn_message(
                db, platform, game_id, game, rolled=game["turn"]["rolls"] > 0
            )
    except CantPostError as e:
        platform.ephemeral(e.help_text)


# ---------- lobby actions ----------


def action_join(db, platform, game_id, user, extra_player=None):
    started = False
    with store.locked_game(db, game_id) as (g, tx):
        if g is None or g["status"] != "lobby":
            return
        changed = eng.add_player(g, user)
        if extra_player:
            g.setdefault("usernames", {}).update(extra_player)
        if changed and g.get("slots") and len(g["players"]) >= g["slots"]:
            eng.start_game(g, random)
            started = True
        snapshot = g
    if not changed:
        return
    if started:
        _begin_game(db, platform, game_id, snapshot)
    else:
        platform.update(
            snapshot["channel_id"],
            snapshot["lobby_msg_ts"],
            platform.view_lobby(snapshot, game_id),
        )


def action_leave(db, platform, game_id, user):
    with store.locked_game(db, game_id) as (g, tx):
        if g is None or g["status"] != "lobby":
            return
        changed = eng.remove_player(g, user)
        disbanded = changed and not g["players"]
        if disbanded:
            g["status"] = "cancelled"
        snapshot = g
    if not changed:
        return
    if disbanded:
        view = platform.view_lobby_closed(snapshot, "everyone left, lobby disbanded.")
    else:
        view = platform.view_lobby(snapshot, game_id)
    platform.update(snapshot["channel_id"], snapshot["lobby_msg_ts"], view)


def action_start(db, platform, game_id, user):
    error = None
    with store.locked_game(db, game_id) as (g, tx):
        if g is None or g["status"] != "lobby":
            error = "stale"
        elif user != g["started_by"]:
            error = f"Only {platform.mention(g, g['started_by'])} can start this game."
        elif not g["players"]:
            error = "Nobody has joined yet!"
        else:
            eng.start_game(g, random)
        snapshot = g
    if error == "stale":
        return
    if error:
        platform.ephemeral(error)
        return
    _begin_game(db, platform, game_id, snapshot)


def _begin_game(db, platform, game_id, game):
    """Announce the turn order on the now-closed lobby and post the first turn.

    Shared by the manual Start button and slots autostart, so both kick off a
    game identically."""
    order_line = " → ".join(platform.mention(game, u) for u in game["order"])
    platform.update(
        game["channel_id"],
        game["lobby_msg_ts"],
        platform.view_lobby_closed(game, f"game on! Turn order: {order_line}"),
    )
    post_turn_message(db, platform, game_id, game)


def action_cancel_button(db, platform, team, channel, game_id, user):
    found = store.get_open_game(db, team, channel)
    if not found or found[0] != game_id:
        return
    cmd_cancel(db, platform, team, channel, user)


# ---------- turn actions ----------


def action_roll(db, platform, game_id, user, expected_rolls, msg_ref):
    # A turn's first roll starts a fresh message for the turn play and leaves
    # the "your turn" prompt behind, so each turn reads as its own beat.
    first_roll = expected_rolls == 0
    result = None
    claimed_by_user = {}
    notification_destinations = {}
    # Roll AND fold every counter write inside the one turn transaction, so the
    # bust/luck/turn-counter (and, on game-over, result) folds commit atomically
    # with the game-state UPDATE (P2b). All network I/O waits until after the
    # block commits — never hold a transaction across a platform call.
    with store.locked_game(db, game_id) as (g, tx):
        error = validate_turn_action(platform, g, user, expected_rolls, msg_ref)
        if error is None:
            round_no = g["round"]
            result = eng.roll(g, random)
            if result["busted"]:
                # If this bust ends the game, take the team result advisory lock
                # BEFORE the actor's per-user stat folds, restoring the
                # advisory→stat-rows acquisition order for every game-over
                # transaction. Keyed off the engine's authoritative
                # result["game_over"] (not a pre-turn final_round snapshot).
                # Without this, two same-team games ending at once with a shared
                # player invert the lock order and deadlock (P2). The re-acquire
                # inside _record_game_results_conn is free.
                if result.get("game_over"):
                    tx.lock_team_results(g["team_id"])
                destination = _achievement_destination(platform, user)
                username = (g.get("usernames") or {}).get(user)
                claimed = set()
                claimed.update(tx.record_bust(
                    g["team_id"], user, username, first_roll,
                    result["brains_lost"],
                    notification_destination=destination,
                ) or set())
                claimed.update(_record_turn_luck(
                    tx, g, user, result, destination
                ) or set())
                claimed.update(tx.record_turn_achievements(
                    g["team_id"], user, username,
                    result.get("achievements"),
                    notification_destination=destination,
                ) or set())
                claimed_by_user = {user: claimed}
                notification_destinations = {user: destination}
                if result.get("game_over"):
                    _fold_game_over_results(
                        tx, platform, g, game_id, claimed_by_user,
                        notification_destinations,
                    )
        snapshot = g
    if error == "stale":
        return
    if error:
        platform.ephemeral(error)
        return

    if result["busted"]:
        outcome = platform.text_outcome_busted(snapshot, user, result["brains_lost"])
        finish_turn(
            db, platform, game_id, snapshot, user, outcome, result["history"],
            round_no, result, new_message=first_roll,
            claimed_by_user=claimed_by_user,
            notification_destinations=notification_destinations,
        )
    elif first_roll:
        post_turn_message(db, platform, game_id, snapshot, rolled=True)
    else:
        platform.update(
            snapshot["channel_id"],
            snapshot["turn_msg_ts"],
            platform.view_turn(snapshot, game_id, rolled=True),
        )


def action_bank(db, platform, game_id, user, expected_rolls, msg_ref):
    result = None
    claimed_by_user = {}
    notification_destinations = {}
    # Bank AND fold every counter write inside the one turn transaction, so the
    # luck/turn-counter (and, on game-over, result) folds commit atomically with
    # the game-state UPDATE (P2b). Luck and turn-counter claims are combined with
    # any end-of-game claims into one inline Slack notice; Mattermost
    # destinations are queued transactionally. All network I/O waits until after
    # the block commits.
    with store.locked_game(db, game_id) as (g, tx):
        error = validate_turn_action(platform, g, user, expected_rolls, msg_ref)
        if error is None:
            round_no = g["round"]
            result = eng.bank(g)
            # If this bank ends the game, take the team result advisory lock
            # BEFORE the actor's per-user stat folds, so the acquisition order
            # is advisory→stat-rows for every game-over transaction (P2). Keyed
            # off result["game_over"], which is authoritative: bank() can set
            # final_round AND end the game in the same call (the player who
            # first reaches WINNING_SCORE is last in the round order), so a
            # pre-turn final_round snapshot would miss it. The re-acquire inside
            # _record_game_results_conn is free.
            if result.get("game_over"):
                tx.lock_team_results(g["team_id"])
            destination = _achievement_destination(platform, user)
            username = (g.get("usernames") or {}).get(user)
            claimed = set(_record_turn_luck(
                tx, g, user, result, destination
            ) or set())
            claimed.update(tx.record_turn_achievements(
                g["team_id"], user, username,
                result.get("achievements"),
                notification_destination=destination,
            ) or set())
            claimed_by_user = {user: claimed}
            notification_destinations = {user: destination}
            if result.get("game_over"):
                _fold_game_over_results(
                    tx, platform, g, game_id, claimed_by_user,
                    notification_destinations,
                )
        snapshot = g
    if error == "stale":
        return
    if error:
        platform.ephemeral(error)
        return

    total = eng.get_player(snapshot, user)["score"]
    outcome = platform.text_outcome_banked(snapshot, user, result["banked"], total)
    if snapshot["final_round"] and not result.get("game_over") and total >= eng.WINNING_SCORE:
        outcome += platform.text_final_round_warning()
    finish_turn(
        db, platform, game_id, snapshot, user, outcome, result["history"], round_no,
        result,
        claimed_by_user=claimed_by_user,
        notification_destinations=notification_destinations,
    )
