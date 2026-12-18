"""Bolt app: multi-tenant OAuth, /zd command, game button actions.

Game flow lives in service.py; this module parses Slack requests, wraps them
in a SlackAdapter, and delegates.
"""

import logging
import os

from slack_bolt import App
from slack_bolt.oauth.oauth_settings import OAuthSettings
from slack_sdk.errors import SlackApiError
from slack_sdk.oauth.installation_store.sqlalchemy import SQLAlchemyInstallationStore
from slack_sdk.oauth.state_store.sqlalchemy import SQLAlchemyOAuthStateStore
from slack_sdk.web import WebClient

from . import engine as eng
from . import service, store, ui
from .db import get_db
from .slack_platform import SlackAdapter

logger = logging.getLogger(__name__)

db = get_db()
installation_store = SQLAlchemyInstallationStore(
    client_id=os.environ["SLACK_CLIENT_ID"], engine=db
)
state_store = SQLAlchemyOAuthStateStore(engine=db, expiration_seconds=600)
store.init_db(db, installation_store, state_store)

app = App(
    signing_secret=os.environ["SLACK_SIGNING_SECRET"],
    oauth_settings=OAuthSettings(
        client_id=os.environ["SLACK_CLIENT_ID"],
        client_secret=os.environ["SLACK_CLIENT_SECRET"],
        scopes=["commands", "chat:write", "chat:write.public", "im:write",
                "users:read"],
        installation_store=installation_store,
        state_store=state_store,
        install_path="/slack/install",
        redirect_uri_path="/slack/oauth_redirect",
        installation_store_bot_only=True,
    ),
)


def _parse_value(body):
    parts = body["actions"][0]["value"].split(":")
    return int(parts[0]), int(parts[1]) if len(parts) > 1 else None


# ---------- slash command ----------


@app.command("/zd")
def zd_command(ack, command, client, context, respond):
    ack()
    sub, slots = service.parse_new_command(command.get("text"))
    team = context.team_id
    channel = command["channel_id"]
    user = command["user_id"]
    platform = SlackAdapter(client, respond, "slash")

    try:
        if sub == "new":
            name = platform.display_name(user)
            service.cmd_new(
                db, platform, team, channel, user, slots=slots,
                extra_state={"usernames": {user: name}} if name else None,
            )
        elif sub == "rematch":
            name = platform.display_name(user)
            service.cmd_rematch(
                db, platform, team, channel, user,
                extra_state={"usernames": {user: name}} if name else None,
            )
        elif sub == "cancel":
            service.cmd_cancel(db, platform, team, channel, user)
        elif sub == "nudge":
            service.cmd_nudge(db, platform, team, channel)
        elif sub == "reprompt":
            service.cmd_reprompt(db, platform, team, channel)
        elif sub == "stats":
            respond(text=ui.stats_text(
                user, store.user_stats(db, team, user),
                store.earned_achievements(db, team, user),
            ))
        elif sub == "achievements":
            respond(
                blocks=ui.achievements_blocks(
                    user, store.user_stats(db, team, user),
                    store.earned_achievements(db, team, user),
                ),
                text="Zombie Dice achievements",
            )
        elif sub == "leaderboard":
            view = platform.view_leaderboard(
                store.leaderboard(db, team), store.wall_of_shame(db, team),
                luck=store.hall_of_luck(db, team),
                odds_rows=store.against_all_odds(db, team),
            )
            client.chat_postMessage(
                channel=channel, blocks=view["blocks"], text=view["text"]
            )
        elif sub == "rules":
            respond(text=ui.RULES_TEXT)
        else:
            respond(text=ui.HELP_TEXT)
    except Exception:
        logger.exception(
            "zd command failed (sub=%r, team=%s, channel=%s)", sub, team, channel
        )
        respond(text=":warning: Something went wrong running that command — please try again.")


# ---------- lobby actions ----------


@app.action("zd_join")
def on_join(ack, body, client, respond):
    ack()
    game_id, _ = _parse_value(body)
    platform = SlackAdapter(client, respond, "action")
    user = body["user"]["id"]
    name = platform.display_name(user)
    service.action_join(
        db, platform, game_id, user,
        extra_player={user: name} if name else None,
    )


@app.action("zd_leave")
def on_leave(ack, body, client, respond):
    ack()
    game_id, _ = _parse_value(body)
    platform = SlackAdapter(client, respond, "action")
    service.action_leave(db, platform, game_id, body["user"]["id"])


@app.action("zd_start")
def on_start(ack, body, client, respond):
    ack()
    game_id, _ = _parse_value(body)
    platform = SlackAdapter(client, respond, "action")
    service.action_start(db, platform, game_id, body["user"]["id"])


@app.action("zd_rules")
def on_rules(ack, respond):
    ack()
    # Ephemeral (only the clicker sees it); don't replace the lobby message.
    respond(text=ui.RULES_TEXT, replace_original=False)


@app.action("zd_cancel")
def on_cancel_button(ack, body, client, respond, context):
    ack()
    game_id, _ = _parse_value(body)
    platform = SlackAdapter(client, respond, "action")
    service.action_cancel_button(
        db, platform, context.team_id, body["channel"]["id"], game_id,
        body["user"]["id"],
    )


# ---------- turn actions ----------


@app.action("zd_roll")
def on_roll(ack, body, client, respond):
    ack()
    game_id, expected_rolls = _parse_value(body)
    platform = SlackAdapter(client, respond, "action")
    service.action_roll(
        db, platform, game_id, body["user"]["id"], expected_rolls,
        body.get("message", {}).get("ts"),
    )


@app.action("zd_bank")
def on_bank(ack, body, client, respond):
    ack()
    game_id, expected_rolls = _parse_value(body)
    platform = SlackAdapter(client, respond, "action")
    service.action_bank(
        db, platform, game_id, body["user"]["id"], expected_rolls,
        body.get("message", {}).get("ts"),
    )


# ---------- lifecycle events ----------


@app.event("app_uninstalled")
def on_uninstalled(context):
    team = context.team_id
    store.cancel_team_games(db, team)
    try:
        installation_store.delete_all(
            enterprise_id=context.enterprise_id, team_id=team
        )
    except Exception:
        logger.exception("failed to delete installation for %s", team)


@app.event("tokens_revoked")
def on_tokens_revoked():
    pass  # app_uninstalled handles cleanup


# ---------- expiry announcement (called by the sweeper) ----------


def _bot_client(team_id):
    bot = installation_store.find_bot(enterprise_id=None, team_id=team_id)
    return WebClient(token=bot.bot_token) if bot and bot.bot_token else None


def slack_nudge_announce(team_id, channel_id, state):
    """Sweeper nudge: ping the current player (or the lobby starter) with a
    best-effort permalink to the live turn/lobby message. Returns True if a
    message was posted, False if it couldn't (no bot token for the team) so
    the sweeper leaves last_nudge_at unstamped and retries next sweep."""
    client = _bot_client(team_id)
    if client is None:
        return False
    if state.get("status") == "lobby":
        text = ui.lobby_nudge_text(state["started_by"])
    else:
        user = eng.current_player_id(state)
        link = ""
        msg_ref = state.get("turn_msg_ts")
        if msg_ref:
            try:
                link = " <" + client.chat_getPermalink(
                    channel=channel_id, message_ts=msg_ref
                )["permalink"] + "|Take your turn!>"
            except SlackApiError:
                link = ""
        text = ui.nudge_text(user, link)
    client.chat_postMessage(channel=channel_id, text=text)
    return True


def slack_expiry_announce(team_id, channel_id):
    client = _bot_client(team_id)
    if client is not None:
        client.chat_postMessage(channel=channel_id, text=ui.expired_text())
