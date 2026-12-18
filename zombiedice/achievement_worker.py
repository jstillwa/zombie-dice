"""Durable Mattermost achievement-unlock delivery worker.

Gameplay transactions claim achievements and enqueue Mattermost destinations;
this daemon leases those rows and performs the two REST requests later. Leases
make deploy/crash recovery automatic and SKIP LOCKED permits multiple web
processes to run workers safely.
"""

import logging
import threading
import time

from . import achievements, store
from .mattermost import render
from .mattermost.client import MMClient

logger = logging.getLogger(__name__)

BATCH_SIZE = 10
LEASE_SECONDS = 120
POLL_SECONDS = 2
BASE_RETRY_SECONDS = 5
MAX_RETRY_SECONDS = 60 * 60
# Cap total attempts so a permanently-failing job (server unregistered, no bot
# user id, no valid keys after a catalog retirement) is dead-lettered instead of
# re-logging a warning every hour forever. attempt_count is incremented on claim
# AND on a lease-expiry reclaim, so it doubles as a lease generation, not a pure
# failure counter — a high cap tolerates the rare reclaim (120s lease, only on
# crash/deploy) while still terminating a truly stuck job in a few hours.
MAX_ATTEMPTS = 10


def _retry_delay(attempt_count):
    exponent = min(max(attempt_count - 1, 0), 10)
    return min(
        BASE_RETRY_SECONDS * (2 ** exponent),
        MAX_RETRY_SECONDS,
    )


def deliver_once(db, client_factory=None, batch_size=BATCH_SIZE,
                 lease_seconds=LEASE_SECONDS):
    """Deliver up to `batch_size` due outbox jobs; return (delivered, failed).

    Leases ONE job at a time — immediately before doing its two Mattermost REST
    calls — rather than leasing the whole batch up front. A batch-wide lease
    could expire on later jobs while earlier ones spent the lease window on slow
    (up to 2×10s) HTTP, letting a second worker reclaim and re-deliver them:
    duplicate unlock DMs and wasted attempts toward dead-lettering (Codex v8).
    Claiming per job means each job's full `lease_seconds` covers only its own
    runtime. Stops as soon as a claim yields nothing (queue drained for now).

    No database transaction is held during Mattermost network calls.
    """
    client_factory = client_factory or MMClient
    delivered = failed = 0
    for _ in range(batch_size):
        jobs = store.claim_achievement_notifications(
            db, limit=1, lease_seconds=lease_seconds
        )
        if not jobs:
            break  # nothing left ready to run this pass
        if _deliver_job(db, jobs[0], client_factory):
            delivered += 1
        else:
            failed += 1
    return delivered, failed


def _deliver_job(db, job, client_factory):
    """Deliver a single leased job; return True on delivery, False on failure
    (retry scheduled or dead-lettered). Never raises — the loop keeps draining."""
    try:
        server = store.get_mm_server_by_id(db, job["server_id"])
        if server is None:
            raise RuntimeError(
                f"Mattermost server {job['server_id']} is not registered"
            )
        bot_user_id = server.get("bot_user_id")
        if not bot_user_id:
            raise RuntimeError(
                f"Mattermost server {job['server_id']} has no bot user id"
            )
        keys = set(job["achievement_keys"])
        specs = [
            {
                "key": spec.key,
                "name": spec.name,
                "emoji": spec.emoji,
                "description": spec.description,
            }
            for spec in achievements.CATALOG
            if spec.key in keys
        ]
        if not specs:
            raise RuntimeError("achievement notification has no valid keys")
        client = client_factory(server["base_url"], server["bot_token"])
        channel = client.create_direct_channel(bot_user_id, job["recipient_id"])
        view = render.MMView(render.unlock_text(specs))
        client.create_post(channel["id"], view.message, view.props)
        store.complete_achievement_notification(
            db, job["id"], job["attempt_count"]
        )
        return True
    except Exception as exc:
        if job["attempt_count"] >= MAX_ATTEMPTS:
            logger.warning(
                "Mattermost achievement notification %s dead-lettered "
                "after %d attempts",
                job["id"],
                job["attempt_count"],
                exc_info=True,
            )
            store.dead_letter_achievement_notification(
                db, job["id"], job["attempt_count"], exc
            )
        else:
            logger.warning(
                "Mattermost achievement notification %s failed",
                job["id"],
                exc_info=True,
            )
            store.retry_achievement_notification(
                db,
                job["id"],
                job["attempt_count"],
                exc,
                _retry_delay(job["attempt_count"]),
            )
        return False


def _worker_loop(db):
    while True:
        try:
            delivered, failed = deliver_once(db)
        except Exception:
            logger.exception("achievement notification worker pass failed")
            delivered = failed = 0
        if delivered == 0 and failed == 0:
            time.sleep(POLL_SECONDS)


_worker_started = False


def start_achievement_worker(db):
    global _worker_started
    if not _worker_started:
        _worker_started = True
        threading.Thread(
            target=_worker_loop,
            args=(db,),
            name="achievement-notifications",
            daemon=True,
        ).start()
