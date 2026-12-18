from datetime import timedelta

from zombiedice import achievement_worker


class FakeDeliveryClient:
    fail = False
    direct_calls = []
    posts = []

    def __init__(self, base_url, bot_token):
        self.base_url = base_url
        self.bot_token = bot_token

    def create_direct_channel(self, bot_user_id, recipient_id):
        type(self).direct_calls.append((bot_user_id, recipient_id))
        if type(self).fail:
            raise RuntimeError("Mattermost unavailable")
        return {"id": f"dm:{recipient_id}"}

    def create_post(self, channel_id, message, props=None):
        type(self).posts.append((channel_id, message, props))
        return {"id": "post1"}


def _seed_server(fake_store):
    return fake_store.upsert_mm_server(
        None,
        "mm.example.com",
        "https://mm.example.com",
        "command-token",
        "bot-token",
        "BOT1",
        "callback-secret",
    )


def _enqueue_unlock(fake_store):
    fake_store.stats[("mm:team", "alice")] = {"busts": 99}
    return fake_store.record_bust(
        None,
        "mm:team",
        "alice",
        "Alice",
        False,
        1,
        notification_destination={
            "platform": "mattermost",
            "server_id": 1,
            "recipient_id": "alice",
        },
    )


def _enqueue_for(fake_store, recipient):
    """Enqueue one Mattermost outbox job for `recipient` directly, mirroring
    the shape record_bust would produce."""
    fake_store.achievement_notifications.append({
        "id": fake_store.next_notification_id,
        "server_id": 1,
        "recipient_id": recipient,
        "achievement_keys": ["shotgun_magnet"],
        "attempt_count": 0,
        "available_at": fake_store.now,
        "lease_until": None,
        "delivered_at": None,
        "last_error": None,
    })
    fake_store.next_notification_id += 1


def test_slow_delivery_does_not_let_a_second_worker_double_deliver(fake_store):
    # Codex v8: each job's HTTP is well within a single lease, but a batch-wide
    # lease taken up front covers the WHOLE batch — so later jobs' leases expire
    # while earlier jobs are still in HTTP, and a second worker reclaims and
    # re-delivers them (duplicate DMs, wasted attempts). Here each delivery
    # advances the clock by just over HALF a lease: one job fits its lease, but
    # two cumulatively outlast a batch-wide lease. Leasing ONE job at a time,
    # right before its work, gives every job a fresh full lease for its own
    # runtime, so a racing worker B can only take jobs A hasn't claimed yet —
    # never re-deliver one A already leased.
    _seed_server(fake_store)
    recipients = ["u1", "u2", "u3", "u4"]
    for r in recipients:
        _enqueue_for(fake_store, r)

    posts = []
    # Just over half a lease: a single job stays within its own lease, but the
    # batch's cumulative runtime blows past one batch-wide lease.
    per_job = timedelta(seconds=achievement_worker.LEASE_SECONDS // 2 + 1)

    class CalmClient:
        # Worker B's client: instant, so B fully delivers anything it claims.
        def __init__(self, base_url, bot_token):
            pass

        def create_direct_channel(self, bot_user_id, recipient_id):
            return {"id": f"dm:{recipient_id}"}

        def create_post(self, channel_id, message, props=None):
            posts.append(channel_id)
            return {"id": "post"}

    class SlowRacingClient(CalmClient):
        # Worker A's client: each delivery advances the clock (slow HTTP) and a
        # competing worker B races in mid-flight to reclaim anything expired.
        def create_direct_channel(self, bot_user_id, recipient_id):
            fake_store.now += per_job
            achievement_worker.deliver_once(
                None, client_factory=CalmClient,
                batch_size=achievement_worker.BATCH_SIZE,
            )
            return {"id": f"dm:{recipient_id}"}

    achievement_worker.deliver_once(
        None, client_factory=SlowRacingClient,
        batch_size=achievement_worker.BATCH_SIZE,
    )

    # Every job delivered exactly once — no recipient double-posted despite the
    # cumulative batch runtime outlasting a lease and a competing worker racing.
    assert sorted(posts) == sorted(f"dm:{r}" for r in recipients), posts
    assert len(posts) == len(set(posts)), f"duplicate delivery: {posts}"
    for row in fake_store.achievement_notifications:
        assert row["delivered_at"] is not None


def test_worker_delivers_queued_unlock_later(fake_store):
    _seed_server(fake_store)
    _enqueue_unlock(fake_store)
    FakeDeliveryClient.fail = False
    FakeDeliveryClient.direct_calls = []
    FakeDeliveryClient.posts = []

    assert achievement_worker.deliver_once(
        None, client_factory=FakeDeliveryClient
    ) == (1, 0)
    job = fake_store.achievement_notifications[0]
    assert job["delivered_at"] == fake_store.now
    assert FakeDeliveryClient.direct_calls == [("BOT1", "alice")]
    assert "Achievement unlocked" in FakeDeliveryClient.posts[0][1]


def test_worker_retries_failures_with_backoff(fake_store):
    _seed_server(fake_store)
    _enqueue_unlock(fake_store)
    FakeDeliveryClient.fail = True

    assert achievement_worker.deliver_once(
        None, client_factory=FakeDeliveryClient
    ) == (0, 1)
    job = fake_store.achievement_notifications[0]
    assert job["attempt_count"] == 1
    assert "Mattermost unavailable" in job["last_error"]
    assert job["available_at"] == (
        fake_store.now + timedelta(seconds=achievement_worker.BASE_RETRY_SECONDS)
    )
    # The backoff window prevents a hot-loop retry.
    assert achievement_worker.deliver_once(
        None, client_factory=FakeDeliveryClient
    ) == (0, 0)

    FakeDeliveryClient.fail = False
    fake_store.now = job["available_at"]
    assert achievement_worker.deliver_once(
        None, client_factory=FakeDeliveryClient
    ) == (1, 0)
    assert job["attempt_count"] == 2
    assert job["delivered_at"] == fake_store.now


def test_expired_notification_lease_is_reclaimable(fake_store):
    _seed_server(fake_store)
    _enqueue_unlock(fake_store)
    leased = fake_store.claim_achievement_notifications(
        None, limit=1, lease_seconds=achievement_worker.LEASE_SECONDS
    )
    assert leased[0]["attempt_count"] == 1

    fake_store.now += timedelta(seconds=achievement_worker.LEASE_SECONDS + 1)
    FakeDeliveryClient.fail = False
    assert achievement_worker.deliver_once(
        None, client_factory=FakeDeliveryClient
    ) == (1, 0)
    job = fake_store.achievement_notifications[0]
    assert job["attempt_count"] == 2
    assert job["delivered_at"] == fake_store.now


def test_retry_backoff_is_capped():
    assert achievement_worker._retry_delay(1) == 5
    assert achievement_worker._retry_delay(999) == achievement_worker.MAX_RETRY_SECONDS


def test_worker_dead_letters_after_max_attempts(fake_store):
    # A job that keeps failing must eventually be dead-lettered instead of
    # re-scheduled forever. attempt_count is incremented on claim, so the
    # dead-letter trips when the post-claim count first reaches MAX_ATTEMPTS.
    # Seed at MAX_ATTEMPTS - 2 so one claim retries (post-claim MAX_ATTEMPTS - 1,
    # still under budget) and the next dead-letters (post-claim MAX_ATTEMPTS).
    _seed_server(fake_store)
    _enqueue_unlock(fake_store)
    job = fake_store.achievement_notifications[0]
    job["attempt_count"] = achievement_worker.MAX_ATTEMPTS - 2
    FakeDeliveryClient.fail = True

    # 1) Under budget: fails and reschedules (no dead-letter yet).
    assert achievement_worker.deliver_once(
        None, client_factory=FakeDeliveryClient
    ) == (0, 1)
    assert job["attempt_count"] == achievement_worker.MAX_ATTEMPTS - 1
    assert job["delivered_at"] is None
    assert not job["last_error"].startswith("DEAD:")

    # 2) Budget exhausted: the next claim hits MAX_ATTEMPTS and dead-letters.
    fake_store.now = job["available_at"]
    assert achievement_worker.deliver_once(
        None, client_factory=FakeDeliveryClient
    ) == (0, 1)
    assert job["attempt_count"] == achievement_worker.MAX_ATTEMPTS
    assert job["delivered_at"] == fake_store.now  # excluded from the pending set
    assert job["last_error"].startswith("DEAD:")

    # 3) A dead-lettered job is no longer claimable — no hot-looping forever.
    fake_store.now += timedelta(hours=2)
    assert achievement_worker.deliver_once(
        None, client_factory=FakeDeliveryClient
    ) == (0, 0)


def test_permanent_failure_still_uses_the_attempt_budget(fake_store):
    # A permanent failure (here: the server was never/ no longer registered, so
    # get_mm_server_by_id returns None) is NOT dead-lettered instantly — we cap
    # by attempts, not by exception type. This keeps the branch simple and also
    # covers the no-valid-keys-after-a-catalog-retirement case. The job retries
    # under budget and is dead-lettered only once it exhausts MAX_ATTEMPTS.
    _enqueue_unlock(fake_store)  # NOTE: no _seed_server -> server_id 1 is unknown
    job = fake_store.achievement_notifications[0]

    attempts = 0
    while job["delivered_at"] is None and attempts < achievement_worker.MAX_ATTEMPTS * 2:
        fake_store.now = job["available_at"]  # skip past the backoff window
        achievement_worker.deliver_once(None, client_factory=FakeDeliveryClient)
        attempts += 1

    assert job["attempt_count"] == achievement_worker.MAX_ATTEMPTS
    assert attempts == achievement_worker.MAX_ATTEMPTS  # retried, not instant-dead
    assert job["last_error"].startswith("DEAD:")
    assert "not registered" in job["last_error"]
