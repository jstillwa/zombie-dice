"""Flask blueprint: Mattermost slash command, button callbacks, and the
self-serve server registration page.

Auth model: slash requests are verified against the per-server command token
(Mattermost's only slash-command verification); button callbacks against the
per-server callback secret carried in the confidential integration.context
(Mattermost strips context client-side and doesn't sign callbacks).
"""

import hmac
import html
import logging
import os
import secrets
from urllib.parse import urlsplit

from flask import Blueprint, jsonify, request
from sqlalchemy.exc import IntegrityError

from .. import service, store
from ..db import get_db
from . import public_base_url, render
from .client import MMApiError, MMClient
from .platform import MMActionAdapter, MMSlashAdapter

logger = logging.getLogger(__name__)

mm_bp = Blueprint("mattermost", __name__)

# Gates the self-serve /mattermost/register page. Unset → registration is
# disabled (fail-closed): the page issues an outbound GET to an operator-
# supplied server URL to verify the bot token, so leaving it open is an
# unauthenticated blind-SSRF surface. Operators must set this to enable
# self-serve setup, then share the value as the ?key= / hidden form field.
MM_REGISTER_SECRET = os.environ.get("MM_REGISTER_SECRET")


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _secret_matches(supplied, expected):
    """Constant-time secret comparison that never 500s on non-ASCII input.

    hmac.compare_digest raises TypeError on str operands containing code points
    above U+00FF, so a unicode ?key= / form value / token would surface as a
    500 instead of a clean 401. Encoding both sides to UTF-8 bytes first keeps
    the comparison constant-time (compare_digest on equal-length bytes is safe
    for any input) and simply returns False for a mismatch. A missing/None
    `expected` (e.g. an unset secret) is always a non-match."""
    if not expected:
        return False
    return hmac.compare_digest(supplied.encode(), expected.encode())


def _team_key(server, mm_team_id):
    return f"mm:{server['host']}:{mm_team_id}"


# ---------- slash command ----------


@mm_bp.post("/mattermost/command")
def mm_command():
    db = get_db()
    token = request.form.get("token") or ""
    server = store.get_mm_server_by_command_token(db, token) if token else None
    if server is None or not _secret_matches(token, server["command_token"]):
        return ("invalid token", 401)

    team = _team_key(server, request.form.get("team_id") or "")
    channel = request.form.get("channel_id") or ""
    user = request.form.get("user_id") or ""
    user_name = request.form.get("user_name") or ""
    sub, slots = service.parse_new_command(request.form.get("text"))

    client = MMClient(server["base_url"], server["bot_token"])
    platform = MMSlashAdapter(
        db, server, client,
        extra_usernames={user: user_name} if user_name else None,
    )

    try:
        if sub == "new":
            extra_state = {
                "platform": "mattermost",
                "mm_server_id": server["id"],
                "mm_team_domain": request.form.get("team_domain") or "",
                "usernames": {user: user_name} if user_name else {},
            }
            service.cmd_new(db, platform, team, channel, user,
                            extra_state=extra_state, slots=slots)
        elif sub == "rematch":
            extra_state = {
                "platform": "mattermost",
                "mm_server_id": server["id"],
                "mm_team_domain": request.form.get("team_domain") or "",
                "usernames": {user: user_name} if user_name else {},
            }
            service.cmd_rematch(db, platform, team, channel, user,
                                extra_state=extra_state)
        elif sub == "cancel":
            service.cmd_cancel(db, platform, team, channel, user)
        elif sub == "nudge":
            service.cmd_nudge(db, platform, team, channel)
        elif sub == "reprompt":
            service.cmd_reprompt(db, platform, team, channel)
        elif sub == "stats":
            platform.ephemeral(
                render.stats_text(
                    user_name or user, store.user_stats(db, team, user),
                    store.earned_achievements(db, team, user),
                )
            )
        elif sub == "achievements":
            platform.ephemeral(
                render.achievements_text(
                    user_name or user, store.user_stats(db, team, user),
                    store.earned_achievements(db, team, user),
                )
            )
        elif sub == "leaderboard":
            view = platform.view_leaderboard(
                store.leaderboard(db, team), store.wall_of_shame(db, team),
                luck=store.hall_of_luck(db, team),
                odds_rows=store.against_all_odds(db, team),
            )
            client.create_post(channel, view.message, view.props)
        elif sub == "rules":
            platform.ephemeral(render.RULES_TEXT)
        else:
            platform.ephemeral(render.HELP_TEXT)
    except Exception:
        logger.exception(
            "mm command failed (sub=%r, team=%s, channel=%s)", sub, team, channel
        )
        platform.ephemeral("Something went wrong running that command — please try again.")

    if platform.pending:
        return jsonify(platform.pending)
    return ("", 200)


# ---------- button actions ----------


@mm_bp.post("/mattermost/actions")
def mm_actions():
    db = get_db()
    body = request.get_json(silent=True) or {}
    context = body.get("context") or {}
    server_id = _int_or_none(context.get("s"))
    server = store.get_mm_server_by_id(db, server_id) if server_id else None
    secret = str(context.get("k") or "")
    if server is None or not _secret_matches(secret, server["callback_secret"]):
        return ("invalid token", 401)

    user = body.get("user_id") or ""
    post_id = body.get("post_id") or ""
    channel = body.get("channel_id") or ""
    team = _team_key(server, body.get("team_id") or "")
    action = context.get("a")
    game_id = _int_or_none(context.get("g"))
    rolls = _int_or_none(context.get("r"))

    client = MMClient(server["base_url"], server["bot_token"])

    # Action callbacks carry no user_name; resolve it where the result lands
    # in game state (join) or in a rendered mention (cancel).
    extra_usernames = None
    if action in ("zd_join", "zd_cancel"):
        try:
            username = client.get_user(user).get("username")
            if username:
                extra_usernames = {user: username}
        except MMApiError:
            pass

    platform = MMActionAdapter(db, server, client, post_id, extra_usernames)

    if action == "zd_join":
        service.action_join(db, platform, game_id, user,
                            extra_player=extra_usernames)
    elif action == "zd_leave":
        service.action_leave(db, platform, game_id, user)
    elif action == "zd_start":
        service.action_start(db, platform, game_id, user)
    elif action == "zd_cancel":
        service.action_cancel_button(db, platform, team, channel, game_id, user)
    elif action == "zd_rules":
        platform.ephemeral(render.RULES_TEXT)  # only the clicker sees it
    elif action == "zd_roll":
        service.action_roll(db, platform, game_id, user, rolls, post_id)
    elif action == "zd_bank":
        service.action_bank(db, platform, game_id, user, rolls, post_id)

    return jsonify(platform.pending)


# ---------- self-serve registration ----------


def _page(body):
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Zombie Dice — Mattermost setup</title>
<style>
body{{font-family:system-ui,sans-serif;max-width:680px;margin:3rem auto;padding:0 1rem;line-height:1.5}}
input{{width:100%;padding:.5rem;margin:.25rem 0 1rem;box-sizing:border-box}}
button{{padding:.5rem 1.5rem;font-size:1rem}}
code{{background:#eee;padding:.1rem .3rem;border-radius:3px}}
.err{{color:#b00020;font-weight:bold}}
li{{margin:.5rem 0}}
</style></head><body>
<h1>🧟 Zombie Dice — Mattermost setup</h1>
{body}
</body></html>"""


def _register_form(error=None, server_url="", command_token="", bot_token="",
                   key=""):
    command_url = f"{public_base_url()}/mattermost/command"
    error_html = f'<p class="err">{html.escape(error)}</p>' if error else ""
    return _page(f"""
{error_html}
<p>Connect your Mattermost server to Zombie Dice. You need to be a
<strong>System Admin</strong> on your server. In the System Console:</p>
<ol>
<li>Enable <strong>Bot Account Creation</strong> and <strong>Custom Slash
Commands</strong> (System Console → Integrations).</li>
<li>Create a bot account named <code>zombiedice</code>
(Integrations → Bot Accounts → Add Bot Account) with the
<strong>post:all</strong> option enabled, and copy its
<strong>token</strong>.</li>
<li>Create a slash command (Integrations → Slash Commands → Add):
command trigger word <code>zd</code>, request method
<code>POST</code>, request URL<br><code>{html.escape(command_url)}</code><br>
and copy the command's <strong>token</strong>.</li>
<li>Paste everything below.</li>
</ol>
<form method="post">
<input type="hidden" name="key" value="{html.escape(key)}">
<label>Mattermost server URL</label>
<input name="server_url" placeholder="https://mattermost.example.com"
 value="{html.escape(server_url)}" required>
<label>Slash command token</label>
<input name="command_token" value="{html.escape(command_token)}" required>
<label>Bot account token</label>
<input name="bot_token" value="{html.escape(bot_token)}" required>
<button type="submit">Register</button>
</form>""")


@mm_bp.route("/mattermost/register", methods=["GET", "POST"])
def mm_register():
    # Fail closed: without a configured secret, self-serve registration (an
    # outbound-request SSRF surface) is disabled entirely.
    if not MM_REGISTER_SECRET:
        return (
            "Registration is disabled. Set MM_REGISTER_SECRET to enable "
            "self-serve setup.",
            403,
        )

    if request.method == "GET":
        # The form only renders for a caller who already holds the secret, and
        # carries it forward as a hidden field so the POST is authorized too.
        key = request.args.get("key") or ""
        if not _secret_matches(key, MM_REGISTER_SECRET):
            return ("invalid registration key", 401)
        return _register_form(key=key)

    key = request.form.get("key") or ""
    if not _secret_matches(key, MM_REGISTER_SECRET):
        return ("invalid registration key", 401)

    server_url = (request.form.get("server_url") or "").strip().rstrip("/")
    command_token = (request.form.get("command_token") or "").strip()
    bot_token = (request.form.get("bot_token") or "").strip()
    if server_url and not server_url.startswith(("http://", "https://")):
        server_url = f"https://{server_url}"
    host = urlsplit(server_url).netloc
    if not (host and command_token and bot_token):
        return _register_form(
            "All three fields are required.", server_url, command_token,
            bot_token, key=key,
        )

    try:
        me = MMClient(server_url, bot_token).get_me()
    except MMApiError as e:
        logger.info("mm register validation failed for %s: %s", host, e)
        return _register_form(
            "Couldn't verify the bot token against that server — check the "
            "server URL and the bot token, then try again.",
            server_url, command_token, bot_token, key=key,
        )

    try:
        store.upsert_mm_server(
            get_db(), host, server_url, command_token, bot_token, me.get("id"),
            callback_secret=secrets.token_urlsafe(32),
        )
    except IntegrityError:
        return _register_form(
            "That slash-command token is already registered to a different "
            "server.", server_url, command_token, bot_token, key=key,
        )

    command_url = f"{public_base_url()}/mattermost/command"
    bot_name = me.get("username") or "zombiedice"
    return _page(f"""
<p><strong>{html.escape(host)}</strong> is registered! 🧠</p>
<p>Verified bot account: <code>@{html.escape(bot_name)}</code></p>
<p>Make sure your <code>/zd</code> slash command's request URL is<br>
<code>{html.escape(command_url)}</code></p>
<p>Then type <code>/zd</code> in any channel to raise a horde.
For private channels, add the bot to the channel first
(<code>/invite @{html.escape(bot_name)}</code>).</p>""")
