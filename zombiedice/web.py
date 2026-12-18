"""Flask entrypoint. Runs in setup mode (health + instructions only) until
DATABASE_URL and the Slack credentials are configured. The Mattermost
blueprint mounts only when PUBLIC_BASE_URL is also set (rollout gate)."""

import os

from flask import Flask, redirect, request

flask_app = Flask(__name__)

REQUIRED_ENV = (
    "DATABASE_URL",
    "SLACK_CLIENT_ID",
    "SLACK_CLIENT_SECRET",
    "SLACK_SIGNING_SECRET",
)
_missing = [k for k in REQUIRED_ENV if not os.environ.get(k)]


@flask_app.get("/health")
def health():
    return {"ok": True, "configured": not _missing}


if not _missing:
    from slack_bolt.adapter.flask import SlackRequestHandler

    from .db import get_db
    from .achievement_worker import start_achievement_worker
    from .mattermost.platform import mm_expiry_announce, mm_nudge_announce
    from .slack_app import app as bolt_app, slack_expiry_announce, slack_nudge_announce
    from .sweeper import start_sweeper

    handler = SlackRequestHandler(bolt_app)

    @flask_app.route("/slack/events", methods=["POST"])
    def slack_events():
        return handler.handle(request)

    @flask_app.route("/slack/install", methods=["GET"])
    def slack_install():
        return handler.handle(request)

    @flask_app.route("/slack/oauth_redirect", methods=["GET"])
    def slack_oauth_redirect():
        return handler.handle(request)

    @flask_app.get("/")
    def index():
        return redirect("/slack/install")

    if os.environ.get("PUBLIC_BASE_URL"):
        from .mattermost.routes import mm_bp

        flask_app.register_blueprint(mm_bp)

    db = get_db()
    start_sweeper(
        db,
        slack_nudge_announce,
        slack_expiry_announce,
        lambda state, channel: mm_nudge_announce(db, state, channel),
        lambda state, channel: mm_expiry_announce(db, state, channel),
    )
    start_achievement_worker(db)
else:

    @flask_app.get("/")
    def setup():
        return (
            "<h1>🧟 Zombie Dice</h1><p>Deployed, but not configured yet. "
            f"Missing environment variables: <code>{', '.join(_missing)}</code></p>",
            200,
        )
