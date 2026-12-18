"""Lazy shared SQLAlchemy engine.

Lets non-Slack modules (the Mattermost blueprint, the sweeper) get a DB
handle without importing slack_app, which requires Slack env vars.
"""

from . import store

_engine = None


def get_db():
    global _engine
    if _engine is None:
        _engine = store.make_engine()
    return _engine
