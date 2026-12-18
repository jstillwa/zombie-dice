"""Mattermost platform adapters for service.py.

Both adapters stash their reply into self.pending instead of making an HTTP
call wherever the platform lets the pending HTTP response carry it:

- MMSlashAdapter: ephemeral() becomes the slash-command JSON response.
- MMActionAdapter: an update() aimed at the clicked post becomes the
  {"update": ...} action response (Mattermost edits the post in place), and
  ephemeral() becomes its "ephemeral_text". Updates to other posts and all
  new posts go over REST.
"""

import logging

from .. import engine as eng
from .. import store
from ..service import CantPostError
from . import render
from .client import MMApiError, MMClient

logger = logging.getLogger(__name__)

CANT_POST_HELP = (
    "I couldn't post in this channel. Invite the bot first with "
    "`/invite @zombiedice` (or add it via the channel's Members menu), "
    "then try again."
)


class _MMAdapterBase:
    def __init__(self, db, server, client, extra_usernames=None):
        self.db = db
        self.server = server
        self.client = client
        # Usernames known from the request itself (slash user_name, or a
        # REST lookup) for users who may not be in game["usernames"].
        self.extra_usernames = extra_usernames or {}

    # ---- messaging ----

    def post(self, channel, view):
        try:
            res = self.client.create_post(channel, view.message, view.props)
        except MMApiError as e:
            raise CantPostError(CANT_POST_HELP) from e
        return res["id"]

    def update(self, channel, msg_ref, view):
        if not msg_ref:
            return
        try:
            self.client.update_post(msg_ref, view.message, view.props)
        except MMApiError as e:
            logger.warning("update_post failed: %s", e)

    def achievement_notification_destination(self, user_id):
        """Route live unlock ownership to the durable Postgres outbox."""
        return {
            "platform": "mattermost",
            "server_id": self.server["id"],
            "recipient_id": user_id,
        }

    def is_admin(self, user_id):
        try:
            u = self.client.get_user(user_id)
            return "system_admin" in (u.get("roles") or "").split()
        except MMApiError:
            return False

    def permalink(self, channel, msg_ref, game):
        team_domain = game.get("mm_team_domain")
        if not (msg_ref and team_domain):
            return ""
        url = f"{self.server['base_url']}/{team_domain}/pl/{msg_ref}"
        return f" [Take your turn!]({url})"

    def mention(self, game, user_id):
        return render.mention(game, user_id, self.extra_usernames)

    # ---- views ----

    def view_lobby(self, game, game_id, initial=False):
        return render.lobby(self.server, game, game_id)

    def view_lobby_closed(self, game, reason_line):
        return render.lobby_closed(game, reason_line)

    def view_turn(self, game, game_id, rolled=False):
        return render.turn(self.server, game, game_id)

    def view_turn_end(self, game, player_id, outcome_line, history, round_no):
        return render.turn_end(game, player_id, outcome_line, history, round_no)

    def view_game_over(self, game):
        return render.game_over(game)

    def view_cancelled(self, game, by_user):
        return render.cancelled(game, by_user, extra=self.extra_usernames)

    def view_text(self, text):
        return render.MMView(text)

    def view_leaderboard(self, rows, shame_rows=None, luck=None, odds_rows=None):
        return render.leaderboard(rows, shame_rows, luck=luck, odds_rows=odds_rows)

    def view_unlock(self, specs):
        return render.MMView(render.unlock_text(specs))

    # ---- platform-flavored texts ----

    def text_outcome_busted(self, game, user_id, brains_lost):
        return render.outcome_busted(game, user_id, brains_lost)

    def text_outcome_banked(self, game, user_id, banked, total):
        return render.outcome_banked(game, user_id, banked, total)

    def text_final_round_warning(self):
        return render.final_round_warning()

    def text_nudge(self, game, user_id, link):
        return render.nudge_text(game, user_id, link)

    def text_lobby_nudge(self, game):
        return render.lobby_nudge_text(game)

    def text_cancel_ack(self):
        return render.cancel_ack_text()


class MMSlashAdapter(_MMAdapterBase):
    """pending is the slash-command JSON response (ephemeral by default)."""

    def __init__(self, db, server, client, extra_usernames=None):
        super().__init__(db, server, client, extra_usernames)
        self.pending = None

    def ephemeral(self, text):
        self.pending = {"response_type": "ephemeral", "text": text}


class MMActionAdapter(_MMAdapterBase):
    """pending is the integration-action JSON response."""

    def __init__(self, db, server, client, clicked_post_id, extra_usernames=None):
        super().__init__(db, server, client, extra_usernames)
        self.clicked_post_id = clicked_post_id
        self.pending = {}

    def ephemeral(self, text):
        self.pending["ephemeral_text"] = text

    def update(self, channel, msg_ref, view):
        if not msg_ref:
            return
        if msg_ref == self.clicked_post_id:
            self.pending["update"] = {"message": view.message, "props": view.props}
        else:
            super().update(channel, msg_ref, view)


def mm_nudge_announce(db, state, channel_id):
    """Sweeper nudge for a Mattermost game: ping the current player (or the
    lobby starter) with a permalink to the live turn/lobby message. Returns
    True if a message was posted, False if it couldn't (the server is no
    longer registered) so the sweeper leaves last_nudge_at unstamped and
    retries next sweep."""
    server_id = state.get("mm_server_id")
    server = store.get_mm_server_by_id(db, server_id) if server_id else None
    if server is None:
        logger.warning(
            "mm server %s no longer registered; skipping nudge announce", server_id
        )
        return False
    if state.get("status") == "lobby":
        text = render.lobby_nudge_text(state)
    else:
        user = eng.current_player_id(state)
        link = ""
        team_domain = state.get("mm_team_domain")
        msg_ref = state.get("turn_msg_ts")
        if msg_ref and team_domain:
            url = f"{server['base_url']}/{team_domain}/pl/{msg_ref}"
            link = f" [Take your turn!]({url})"
        text = render.nudge_text(state, user, link)
    MMClient(server["base_url"], server["bot_token"]).create_post(channel_id, text)
    return True


def mm_expiry_announce(db, state, channel_id):
    """Sweeper announcer for expired Mattermost games."""
    server_id = state.get("mm_server_id")
    server = store.get_mm_server_by_id(db, server_id) if server_id else None
    if server is None:
        logger.warning(
            "mm server %s no longer registered; skipping expiry announce", server_id
        )
        return
    MMClient(server["base_url"], server["bot_token"]).create_post(
        channel_id, render.expired_text()
    )
