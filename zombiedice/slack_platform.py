"""Slack platform adapter for service.py.

Delegates rendering 1:1 to ui.py and messaging to the request's WebClient,
preserving the exact wire payloads of the pre-refactor handlers.
"""

import logging

from slack_sdk.errors import SlackApiError

from . import engine as eng
from . import ui
from .service import CantPostError

logger = logging.getLogger(__name__)


class SlackAdapter:
    """Per-request adapter. entrypoint_kind is 'slash' or 'action': action
    response_url replies must carry replace_original=False."""

    def __init__(self, client, respond, entrypoint_kind):
        self.client = client
        self.respond = respond
        self.entrypoint_kind = entrypoint_kind

    # ---- messaging ----

    def post(self, channel, view):
        kwargs = {"channel": channel, "text": view["text"]}
        if view["blocks"] is not None:
            kwargs["blocks"] = view["blocks"]
        try:
            res = self.client.chat_postMessage(**kwargs)
        except SlackApiError as e:
            raise CantPostError(
                "I couldn't post in this channel "
                f"(`{e.response['error']}`). Invite me first with "
                "`/invite @Zombie Dice`, then try again."
            ) from e
        return res["ts"]

    def update(self, channel, msg_ref, view):
        if not msg_ref:
            return
        try:
            self.client.chat_update(
                channel=channel, ts=msg_ref, blocks=view["blocks"], text=view["text"]
            )
        except SlackApiError as e:
            logger.warning("chat_update failed: %s", e)

    def ephemeral(self, text):
        if self.entrypoint_kind == "slash":
            self.respond(text=text)
        else:
            self.respond(text=text, replace_original=False)

    def notify(self, user_id, view):
        """Best-effort private DM to a user (the achievement unlock notice).
        Opens the bot's IM with the user, then posts to it. Requires the
        `im:write` bot scope — a workspace that hasn't reinstalled to grant it
        gets a SlackApiError here, which is logged and swallowed, so DMs simply
        don't flow until the reinstall. Never raises into game flow."""
        try:
            im = self.client.conversations_open(users=user_id)
            channel = im["channel"]["id"]
            self.client.chat_postMessage(
                channel=channel, blocks=view["blocks"], text=view["text"]
            )
        except SlackApiError as e:
            logger.warning("notify DM to %s failed: %s", user_id, e)

    def achievement_notification_destination(self, user_id):
        """Slack unlocks remain inline and best-effort in the action request."""
        return {"platform": "slack"}

    def display_name(self, user):
        """Best-effort display name, captured at join time so scoreboards can
        show players without pinging them. None when the lookup fails."""
        try:
            u = self.client.users_info(user=user)["user"]
        except SlackApiError:
            return None
        profile = u.get("profile") or {}
        return (
            profile.get("display_name")
            or profile.get("real_name")
            or u.get("real_name")
            or u.get("name")
        )

    def is_admin(self, user):
        try:
            u = self.client.users_info(user=user)["user"]
            return bool(
                u.get("is_admin") or u.get("is_owner") or u.get("is_primary_owner")
            )
        except SlackApiError:
            return False

    def permalink(self, channel, msg_ref, game):
        try:
            res = self.client.chat_getPermalink(channel=channel, message_ts=msg_ref)
            return f" <{res['permalink']}|Take your turn!>"
        except SlackApiError:
            return ""

    def mention(self, game, user_id):
        return f"<@{user_id}>"

    # ---- views: {"blocks": ..., "text": fallback} ----

    def view_lobby(self, game, game_id, initial=False):
        text = (
            ui.lobby_posted_text(game["started_by"])
            if initial
            else ui.lobby_updated_text()
        )
        return {"blocks": ui.lobby_blocks(game, game_id), "text": text}

    def view_lobby_closed(self, game, reason_line):
        # The closed lobby is shown both when a game starts (status flipped
        # to active) and when everyone leaves (status cancelled).
        text = (
            ui.game_started_text()
            if game["status"] == "active"
            else ui.lobby_updated_text()
        )
        return {"blocks": ui.lobby_closed_blocks(game, reason_line), "text": text}

    def view_turn(self, game, game_id, rolled=False):
        current = eng.current_player_id(game)
        text = ui.rolled_text(current) if rolled else ui.turn_posted_text(current)
        return {"blocks": ui.turn_blocks(game, game_id), "text": text}

    def view_turn_end(self, game, player_id, outcome_line, history, round_no):
        return {
            "blocks": ui.turn_end_blocks(
                game, player_id, outcome_line, history, round_no
            ),
            "text": outcome_line,
        }

    def view_game_over(self, game):
        return {
            "blocks": ui.game_over_blocks(game),
            "text": ui.game_over_text(game["winner"]),
        }

    def view_cancelled(self, game, by_user):
        return {
            "blocks": ui.cancelled_blocks(game, by_user),
            "text": ui.cancelled_fallback_text(),
        }

    def view_text(self, text):
        return {"blocks": None, "text": text}

    def view_leaderboard(self, rows, shame_rows=None, luck=None, odds_rows=None):
        return {
            "blocks": ui.leaderboard_blocks(
                rows, shame_rows, luck=luck, odds_rows=odds_rows
            ),
            "text": "Zombie Dice leaderboard",
        }

    def view_unlock(self, specs):
        return {
            "blocks": ui.unlock_blocks(specs),
            "text": ui.unlock_fallback_text(specs),
        }

    # ---- platform-flavored texts ----

    def text_outcome_busted(self, game, user_id, brains_lost):
        return ui.outcome_busted(user_id, brains_lost)

    def text_outcome_banked(self, game, user_id, banked, total):
        return ui.outcome_banked(user_id, banked, total)

    def text_final_round_warning(self):
        return ui.final_round_warning()

    def text_nudge(self, game, user_id, link):
        return ui.nudge_text(user_id, link)

    def text_lobby_nudge(self, game):
        return ui.lobby_nudge_text(game["started_by"])

    def text_cancel_ack(self):
        return ui.cancel_ack_text()
