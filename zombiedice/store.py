"""Postgres persistence: games, per-tenant stats, Slack OAuth stores,
Mattermost server registrations."""

import json
import os
import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine, text

from . import achievements  # pure catalog (achievements -> engine only); no cycle
from . import engine as eng  # pure logic (imports only `random`); no cycle

SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    id SERIAL PRIMARY KEY,
    team_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'lobby',
    state JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS games_one_open_per_channel
    ON games (team_id, channel_id) WHERE status IN ('lobby', 'active');
CREATE SEQUENCE IF NOT EXISTS game_result_seq;
CREATE SEQUENCE IF NOT EXISTS user_achievement_claim_seq;
CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS user_stats (
    team_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    games INT NOT NULL DEFAULT 0,
    wins INT NOT NULL DEFAULT 0,
    brains INT NOT NULL DEFAULT 0,
    busts INT NOT NULL DEFAULT 0,
    best_turn INT NOT NULL DEFAULT 0,
    PRIMARY KEY (team_id, user_id)
);
CREATE TABLE IF NOT EXISTS mm_servers (
    id SERIAL PRIMARY KEY,
    host TEXT NOT NULL UNIQUE,
    base_url TEXT NOT NULL,
    command_token TEXT NOT NULL,
    bot_token TEXT NOT NULL,
    bot_user_id TEXT,
    callback_secret TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS mm_servers_command_token
    ON mm_servers (command_token);
CREATE TABLE IF NOT EXISTS user_achievements (
    team_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    key TEXT NOT NULL,
    earned_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (team_id, user_id, key)
);
CREATE TABLE IF NOT EXISTS achievement_notifications (
    id BIGSERIAL PRIMARY KEY,
    mm_server_id INT NOT NULL,
    recipient_id TEXT NOT NULL,
    achievement_keys JSONB NOT NULL,
    attempt_count INT NOT NULL DEFAULT 0,
    available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    lease_until TIMESTAMPTZ,
    delivered_at TIMESTAMPTZ,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE games ADD COLUMN IF NOT EXISTS started_at TIMESTAMPTZ;
ALTER TABLE games ADD COLUMN IF NOT EXISTS result_seq BIGINT;
CREATE UNIQUE INDEX IF NOT EXISTS games_result_seq_unique
    ON games (result_seq) WHERE result_seq IS NOT NULL;
CREATE INDEX IF NOT EXISTS achievement_notifications_pending
    ON achievement_notifications (available_at, id)
    WHERE delivered_at IS NULL;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS username TEXT;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS first_roll_busts INT NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS lost_with_12 INT NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS brains_dropped INT NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS luck_outcome DOUBLE PRECISION NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS luck_survival DOUBLE PRECISION NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS luck_rolls INT NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS best_odds DOUBLE PRECISION;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS best_odds_snapshot JSONB;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS flawless_wins INT NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS exact13_wins INT NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS tiebreak_wins INT NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS big_game_wins INT NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS win_streak_current INT NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS win_streak_best INT NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS graveyard_games INT NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS halloween_games INT NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS cup_clears INT NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS max_turn_rolls INT NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS rainbow_rolls INT NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS heads_up_losses INT NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS first_turn_13 INT NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS first_seat_13 INT NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS stoplight_busts INT NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS snipe_wins INT NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS overtake_wins INT NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS zero_brain_streak_current INT NOT NULL DEFAULT 0;
ALTER TABLE user_stats ADD COLUMN IF NOT EXISTS zero_brain_streak_best INT NOT NULL DEFAULT 0;
ALTER TABLE user_achievements ADD COLUMN IF NOT EXISTS claim_seq BIGINT;
WITH ordered AS (
  SELECT team_id, user_id, key,
         row_number() OVER (ORDER BY earned_at, team_id, user_id, key) AS rn
  FROM user_achievements WHERE claim_seq IS NULL
)
UPDATE user_achievements u SET claim_seq = ordered.rn
FROM ordered
WHERE u.team_id = ordered.team_id AND u.user_id = ordered.user_id
  AND u.key = ordered.key;
SELECT setval('user_achievement_claim_seq',
  GREATEST((SELECT COALESCE(MAX(claim_seq), 0) FROM user_achievements), 1));
ALTER TABLE user_achievements
  ALTER COLUMN claim_seq SET DEFAULT nextval('user_achievement_claim_seq');
"""

# Net luck rating = outcome luck + survival luck — the cumulative total shown as
# a player's headline luck number. Kept in one place so the SQL and stats agree.
NET_LUCK_SQL = "(luck_outcome + luck_survival)"

# But the Hall of Luck RANKS by a sample-size-normalized score, not the raw
# total. Net luck is a sum of (near) zero-mean per-roll increments, so its
# spread grows ~sqrt(rolls): a 10k-roll grinder is ~20x as variable as a 25-roll
# player and would dominate both the Luckiest and Cursed tails with identical
# underlying luck. Dividing by sqrt(rolls) yields a scale-stable, z-score-like
# quantity that compares players fairly regardless of volume. GREATEST guards
# the divisor (the MIN_LUCK_ROLLS gate already ensures it's well above zero).
NORM_LUCK_SQL = f"({NET_LUCK_SQL} / sqrt(GREATEST(luck_rolls, 1)))"

# Below this many rolls a player's luck is too small a sample to rank on the
# Hall of Luck — a single wild turn shouldn't crown the luckiest zombie.
MIN_LUCK_ROLLS = 25


def make_engine():
    url = os.environ["DATABASE_URL"]
    url = re.sub(r"^postgres(ql)?://", "postgresql+psycopg2://", url)
    connect_args = {}
    if "rlwy.net" in url or "railway.app" in url:
        connect_args["sslmode"] = "require"
    return create_engine(
        url, pool_pre_ping=True, pool_size=5, connect_args=connect_args
    )


def init_db(db, installation_store=None, state_store=None):
    with db.begin() as conn:
        for stmt in SCHEMA.split(";"):
            if stmt.strip():
                conn.execute(text(stmt))
    if installation_store is not None:
        installation_store.metadata.create_all(db)
    if state_store is not None:
        state_store.metadata.create_all(db)
    # Silently seed already-earned badges before the app serves any request, so
    # a first-rollout veteran's historical badges don't flood them with live
    # unlock DMs on their next turn (Codex v5 P2). Idempotent and cheap once
    # seeded; advisory-lock-guarded against concurrent boot workers.
    seed_earned_achievements(db)


def create_game(db, state):
    """Insert a new lobby; returns the game id, or None if the channel
    already has an open game (enforced by the partial unique index)."""
    with db.begin() as conn:
        row = conn.execute(
            text(
                "INSERT INTO games (team_id, channel_id, status, state) "
                "VALUES (:team, :channel, 'lobby', :state) "
                "ON CONFLICT (team_id, channel_id) "
                "WHERE status IN ('lobby', 'active') DO NOTHING "
                "RETURNING id"
            ),
            {
                "team": state["team_id"],
                "channel": state["channel_id"],
                "state": json.dumps(state),
            },
        ).first()
    return row[0] if row else None


def get_open_game(db, team_id, channel_id):
    """Returns (id, state) of the channel's lobby/active game, or None."""
    with db.connect() as conn:
        row = conn.execute(
            text(
                "SELECT id, state FROM games WHERE team_id = :team "
                "AND channel_id = :channel AND status IN ('lobby', 'active')"
            ),
            {"team": team_id, "channel": channel_id},
        ).first()
    return (row[0], row[1]) if row else None


def get_last_game(db, team_id, channel_id):
    """Returns (id, state) of the channel's most recently played game
    (finished or cancelled), or None if it has never had one."""
    with db.connect() as conn:
        row = conn.execute(
            text(
                "SELECT id, state FROM games WHERE team_id = :team "
                "AND channel_id = :channel AND status IN ('finished', 'cancelled') "
                "ORDER BY id DESC LIMIT 1"
            ),
            {"team": team_id, "channel": channel_id},
        ).first()
    return (row[0], row[1]) if row else None


def _lock_team_results_conn(conn, team_id):
    """Take the team's result-serialization advisory lock on `conn`.

    A single expression, referenced by both _TurnTx.lock_team_results (the
    up-front acquire on a game-ending turn) and _record_game_results_conn (the
    result fold itself), so the lock key can't drift between the two. The lock
    is a pg_advisory_xact_lock, so it's reference-counted and released at
    transaction end; re-acquiring it within the same transaction is free."""
    conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:team, 0))"),
        {"team": team_id},
    )


class _TurnTx:
    """The turn-transaction handle locked_game yields alongside the game state.

    Routes each counter fold to its _record_*_conn on the OPEN connection, so
    the fold commits in the SAME transaction as the game-state UPDATE
    locked_game writes at block exit. That atomicity is what closes the
    double-count window at its source (Codex v3 P2b): a backfill's
    SHARE ROW EXCLUSIVE table lock conflicts with locked_game's ROW EXCLUSIVE,
    so the fold and the backfill are mutually exclusive. The backfill therefore
    sees the game-state change and its additive counter together — both in its
    snapshot (absorbed by the absolute write) or neither (the increment applies
    cleanly afterward) — never a committed finished game with a still-pending
    increment landing on top. Even the reversible luck badges, which reconcile
    can't repair, are safe on this path because the crossing commits atomically.

    Only the two live turn callers (action_roll, action_bank) use this; the
    other callers unpack it and ignore it."""

    def __init__(self, conn):
        self._conn = conn
        # Per-recipient (destination, claimed-keys) accumulated across an
        # action's fold phases, so locked_game flushes ONE Mattermost outbox job
        # per recipient at block exit instead of one per phase — matching how
        # the Slack path unions an action's keys into a single notice (Codex v7
        # #2). Keyed by recipient_id; each value is (destination, set-of-keys).
        self._pending_notifications = {}

    def _accumulate(self, destination, keys):
        """Fold a phase's newly-claimed keys into the pending per-recipient
        notification, so they coalesce into one job. No-op for a silent claim
        (no destination) or a non-Mattermost destination (Slack is inline)."""
        if (
            not keys
            or not destination
            or destination.get("platform") != "mattermost"
        ):
            return
        recipient = destination["recipient_id"]
        _dest, acc = self._pending_notifications.setdefault(
            recipient, (destination, set())
        )
        acc.update(keys)

    def flush_notifications(self):
        """Enqueue one coalesced Mattermost outbox job per recipient for this
        action, then clear the accumulator. Called by locked_game at block exit,
        inside the turn transaction, so the durable job commits atomically with
        the game-state change (like the folds it summarizes)."""
        for destination, keys in self._pending_notifications.values():
            _enqueue_achievement_notification_conn(self._conn, destination, keys)
        self._pending_notifications.clear()

    def lock_team_results(self, team_id):
        """Take the team's result advisory lock up front, before any per-user
        stat-row fold runs in this turn transaction. On a game-ending action the
        service calls this first, so the acquisition order is advisory → stat
        rows for every game-over transaction — the same order
        _record_game_results_conn (which re-acquires the same lock, for free)
        used before the folds were introduced. Two same-team games ending at
        once with a shared player would otherwise invert that order (folding a
        stat row first, then contending on the advisory lock) and deadlock."""
        _lock_team_results_conn(self._conn, team_id)

    def record_bust(self, team_id, user_id, username, first_roll, brains_lost,
                    notification_destination=None):
        newly = _record_bust_conn(
            self._conn, team_id, user_id, username, first_roll, brains_lost,
            notification_destination, enqueue=False,
        )
        self._accumulate(notification_destination, newly)
        return newly

    def record_luck(self, team_id, user_id, username, luck, best_odds=None,
                    best_odds_snapshot=None, notification_destination=None):
        newly = _record_luck_conn(
            self._conn, team_id, user_id, username, luck, best_odds,
            best_odds_snapshot, notification_destination, enqueue=False,
        )
        self._accumulate(notification_destination, newly)
        return newly

    def record_turn_achievements(self, team_id, user_id, username, delta,
                                 notification_destination=None):
        newly = _record_turn_achievements_conn(
            self._conn, team_id, user_id, username, delta,
            notification_destination, enqueue=False,
        )
        self._accumulate(notification_destination, newly)
        return newly

    def record_game_results(self, team_id, players, winner_id, usernames=None,
                            game=None, game_id=None,
                            notification_destinations=None):
        claimed = _record_game_results_conn(
            self._conn, team_id, players, winner_id, usernames, game, game_id,
            notification_destinations, enqueue=False,
        )
        notification_destinations = notification_destinations or {}
        for recipient, keys in claimed.items():
            self._accumulate(notification_destinations.get(recipient), keys)
        return claimed


@contextmanager
def locked_game(db, game_id):
    """Row-locked read-modify-write of a game's state. Serializes
    concurrent button clicks. Yields (state, tx): the mutable state dict (or
    None if the game vanished) and a _TurnTx handle (None if the game vanished)
    that folds counter writes into THIS transaction, so they commit atomically
    with the state UPDATE this saves back on exit — but the state is only
    written if it actually changed.

    Skipping the write (and the updated_at refresh) when nothing changed
    matters: a rejected click (wrong player, stale double-click, re-Join)
    takes the lock, mutates nothing, and must not reset the inactivity clock
    that the sweeper and the 24h cancel-by-anyone rule count from. Otherwise a
    player could keep the current player from ever being nudged just by
    clicking Roll on someone else's turn. (A fold via tx implies the turn
    mutated state, so that path always writes; a fold with no state change
    would still commit its counters — the skip only elides the games UPDATE.)

    Takes an explicit LOCK TABLE games IN ROW EXCLUSIVE MODE up front, before
    the row FOR UPDATE. This is the linchpin that makes the tx fold safe against
    the backfill (P2b): the row FOR UPDATE alone only takes a ROW SHARE table
    lock, which does NOT conflict with the backfill's SHARE ROW EXCLUSIVE — so a
    backfill could otherwise slip between the fold's user_stats write and this
    block's UPDATE games, either double-counting (its absolute write lands, then
    the fold's increment on top) or deadlocking (the fold holds a user_stats row
    the backfill wants, while this block's games UPDATE waits on the backfill's
    table lock — a stats↔games cycle). ROW EXCLUSIVE does conflict with the
    backfill's SHARE ROW EXCLUSIVE, so once acquired here the whole fold-plus-
    UPDATE is mutually exclusive with a backfill, preserving the games→stats
    order. ROW EXCLUSIVE does NOT self-conflict, so concurrent turns on different
    games still run fully in parallel — it's the same mode a plain UPDATE games
    already takes, just acquired at the start. (Verified against real Postgres.)

    started_at (the lobby→active transition stamp that feeds the time-based
    Graveyard Shift / Thriller Night badges) is set with clock_timestamp(), NOT
    now(): now() is fixed at transaction START, before the LOCK TABLE / FOR
    UPDATE waits, so a Start/autostart/rematch that began just before a
    00:00/04:00/Halloween-UTC boundary but only acquired the lock (and thus
    actually transitioned) after it would stamp the pre-boundary side and
    misaward the badge. clock_timestamp() reads the wall clock at the moment the
    UPDATE runs — the true transition time. updated_at stays now(): the exact
    sub-second of the inactivity clock doesn't matter, and keeping it
    transaction-consistent is fine."""
    with db.begin() as conn:
        conn.execute(text("LOCK TABLE games IN ROW EXCLUSIVE MODE"))
        row = conn.execute(
            text("SELECT state, status FROM games WHERE id = :id FOR UPDATE"),
            {"id": game_id},
        ).first()
        if row is None:
            yield None, None
            return
        state, persisted_status = row[0], row[1]
        before = json.dumps(state, sort_keys=True)
        tx = _TurnTx(conn)
        yield state, tx
        # Flush the action's coalesced Mattermost notices (one job per recipient)
        # inside this transaction — before the games UPDATE below or the no-op
        # early return — so they commit atomically with the folds they summarize.
        # A fold can claim a badge without changing serialized state, so flush on
        # the no-op path too.
        tx.flush_notifications()
        after = json.dumps(state, sort_keys=True)
        if before == after:
            return  # no-op lock — don't touch updated_at
        conn.execute(
            text(
                "UPDATE games SET state = :state, status = :status, "
                "started_at = CASE WHEN :persisted_status = 'lobby' "
                "AND :status = 'active' THEN COALESCE(started_at, clock_timestamp()) "
                "ELSE started_at END, updated_at = now() WHERE id = :id"
            ),
            {
                "state": json.dumps(state),
                "status": state["status"],
                "persisted_status": persisted_status,
                "id": game_id,
            },
        )


def stale_open_games(db, hours):
    """Open games idle for at least `hours` (measured from updated_at, which
    only real game actions refresh — nudges and no-op locks deliberately
    don't). Returns (id, team_id, channel_id, state, updated_at).

    The state/updated_at here is a snapshot; the sweeper revalidates against
    the live row under a lock in revalidate_sweep_action before acting, since a
    turn may land between this query and the claim."""
    with db.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT id, team_id, channel_id, state, updated_at FROM games "
                "WHERE status IN ('lobby', 'active') "
                "AND updated_at < now() - make_interval(hours => :hours)"
            ),
            {"hours": hours},
        ).all()
    return [(r[0], r[1], r[2], r[3], r[4]) for r in rows]


def revalidate_sweep_action(db, game_id, nudge_hours, cancel_hours, lease_seconds):
    """Atomically revalidate and decide the sweeper's action for one game
    under a row lock, reading status + updated_at + now() against the LIVE row.

    stale_open_games returns a snapshot that may be stale by the time we lock
    — a player may have taken a turn, resetting updated_at. Acting on the
    snapshot would cancel (or nudge the previous player of) a freshly resumed
    game. So this decides from the live values.

    Returns (action, fresh_state):
      ('cancel', state) — idle >= cancel_hours; status flipped to 'cancelled'
                          (updated_at refreshed; the game is terminal). The
                          cancel is committed here because it's irreversible;
                          the expiry announce is best-effort.
      ('nudge',  state) — idle >= nudge_hours, not nudged in the last
                          nudge_hours, and no other sweeper holds the nudge
                          lease. A short-lived lease (nudge_lease_until =
                          now() + lease_seconds) is claimed here so a
                          concurrent sweeper (overlapping deployments,
                          horizontal scaling) can't also revalidate 'nudge'
                          and post a duplicate. The lease is finalized to the
                          permanent last_nudge_at by finalize_nudge after
                          confirmed delivery, or released by release_nudge
                          on failure; if a sweeper dies mid-nudge the lease
                          auto-expires so the next sweep retries.
      (None,     state) — skip: no longer stale (a turn reset the clock),
                          already nudged this window, lease held by another
                          sweeper, or not lobby/active.

    now() is read in the same transaction as updated_at, so the idle
    computation is skew-free against the DB clock."""
    with db.begin() as conn:
        row = conn.execute(
            text(
                "SELECT state, updated_at, now() FROM games "
                "WHERE id = :id FOR UPDATE"
            ),
            {"id": game_id},
        ).first()
        if row is None:
            return (None, None)
        state, updated_at, now_db = row[0], row[1], row[2]
        if state.get("status") not in ("lobby", "active"):
            return (None, state)
        idle = now_db - updated_at
        nudge_window = timedelta(hours=nudge_hours)
        if idle < nudge_window:
            return (None, state)  # a turn reset the clock since the snapshot
        if idle >= timedelta(hours=cancel_hours):
            # Fold the current player's pending turn luck before persisting the
            # cancellation, in this same transaction — the rolls happened, so
            # the luck counts and can't be lost to expiry. Zeroes the turn
            # accumulators in the state we're about to write. The games UPDATE
            # goes BEFORE the user_stats upsert to match backfill's lock order
            # (games then stats) and avoid a deadlock — see _fold_pending_luck.
            pending_luck = _fold_pending_luck(state)
            pending_ach = _fold_pending_achievements(state)
            state["status"] = "cancelled"
            conn.execute(
                text(
                    "UPDATE games SET state = :state, status = 'cancelled', "
                    "updated_at = now() WHERE id = :id"
                ),
                {"state": json.dumps(state), "id": game_id},
            )
            if pending_luck:
                _record_luck_conn(conn, *pending_luck)
            if pending_ach:
                _record_turn_achievements_conn(conn, *pending_ach)
            return ("cancel", state)
        last = state.get("last_nudge_at")
        if last:
            try:
                last_dt = datetime.fromisoformat(last)
            except (TypeError, ValueError):
                last_dt = None
            if last_dt is not None:
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                if (now_db - last_dt) < nudge_window:
                    return (None, state)  # already nudged this window
        lease_until = _parse_iso(state.get("nudge_lease_until"))
        if lease_until is not None and now_db < lease_until:
            return (None, state)  # another sweeper holds the lease
        claim_until = now_db + timedelta(seconds=lease_seconds)
        conn.execute(
            text(
                "UPDATE games SET state = jsonb_set(state, '{nudge_lease_until}', "
                "to_jsonb(now() + make_interval(secs => :lease))) WHERE id = :id"
            ),
            {"lease": lease_seconds, "id": game_id},
        )
        state["nudge_lease_until"] = claim_until.isoformat()
        return ("nudge", state)


def finalize_nudge(db, game_id):
    """Convert the nudge lease into the permanent last_nudge_at stamp after
    the platform confirmed delivery. Clears nudge_lease_until and sets
    last_nudge_at = now() in one write. Uses to_jsonb(now()) (a literal SQL
    call, not a bound parameter) so there's no :name cast for the parameter
    parser to misread. Doesn't touch updated_at, so the inactivity clock
    keeps ticking from the last real turn."""
    with db.begin() as conn:
        conn.execute(
            text(
                "UPDATE games SET state = jsonb_set("
                "state - 'nudge_lease_until', '{last_nudge_at}', "
                "to_jsonb(now())) WHERE id = :id"
            ),
            {"id": game_id},
        )


def release_nudge(db, game_id):
    """Drop the nudge lease so the next sweep can retry a nudge that wasn't
    delivered (raised exception, or an early return because no bot token /
    no registered Mattermost server). Called instead of finalize_nudge on
    non-delivery; also what a sweeper's lease auto-expires to if it dies."""
    with db.begin() as conn:
        conn.execute(
            text("UPDATE games SET state = state - 'nudge_lease_until' WHERE id = :id"),
            {"id": game_id},
        )


def _parse_iso(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def game_age_hours(db, game_id):
    with db.connect() as conn:
        row = conn.execute(
            text(
                "SELECT EXTRACT(EPOCH FROM (now() - updated_at)) / 3600 "
                "FROM games WHERE id = :id"
            ),
            {"id": game_id},
        ).first()
    return float(row[0]) if row else 0.0


def delete_game(db, game_id):
    with db.begin() as conn:
        conn.execute(text("DELETE FROM games WHERE id = :id"), {"id": game_id})


def cancel_team_games(db, team_id):
    """Cancel a team's open games (e.g. on app uninstall), folding any active
    game's pending turn luck first so a rolled-but-unbanked turn isn't lost.

    Locks the rows FOR UPDATE and folds/persists in one transaction. Active
    games are handled row-by-row (each needs its state read, folded, and
    rewritten); lobby games — no turn, nothing to fold — flip in a single
    UPDATE that rewrites both the status column AND state->>'status' (via
    jsonb_set), so the JSON can't be left reading 'lobby' while the column says
    'cancelled' (locked_game reads state['status'])."""
    with db.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT id, state FROM games "
                "WHERE team_id = :team AND status = 'active' FOR UPDATE"
            ),
            {"team": team_id},
        ).all()
        pending_stats = []
        for game_id, state in rows:
            # UPDATE games before the user_stats upsert, matching backfill's
            # games-then-stats lock order to avoid a deadlock (see
            # _fold_pending_luck).
            pending_luck = _fold_pending_luck(state)
            pending_ach = _fold_pending_achievements(state)
            state["status"] = "cancelled"
            conn.execute(
                text(
                    "UPDATE games SET state = :state, status = 'cancelled', "
                    "updated_at = now() WHERE id = :id"
                ),
                {"state": json.dumps(state), "id": game_id},
            )
            if pending_luck:
                pending_stats.append((pending_luck[1], 0, pending_luck))
            if pending_ach:
                pending_stats.append((pending_ach[1], 1, pending_ach))
        conn.execute(
            text(
                "UPDATE games SET "
                "state = jsonb_set(state, '{status}', '\"cancelled\"'), "
                "status = 'cancelled', updated_at = now() "
                "WHERE team_id = :team AND status = 'lobby'"
            ),
            {"team": team_id},
        )
        # Every affected game row is persisted before any stats lock, preserving
        # the games→stats lock order. Sort users so a bulk uninstall cannot
        # deadlock a multi-participant result transaction on opposite stats rows.
        for _user_id, kind, args in sorted(
            pending_stats, key=lambda item: (item[0], item[1])
        ):
            if kind == 0:
                _record_luck_conn(conn, *args)
            else:
                _record_turn_achievements_conn(conn, *args)


def _is_heartbreak_loss(player, winner_id):
    """A loss with exactly 12 brains — one short of the win — the Wall of
    Shame's 'died at 12' tally. (The winner always finishes on 13+.)"""
    return player["id"] != winner_id and player.get("score") == 12


def _is_first_loser(player_id, winner_id, game):
    """A heads-up tiebreak loss: the game came down to exactly two tied leaders
    playing for the win, and this player is the one of the two who lost it. The
    final-round `order` holds exactly those contenders, whatever the original
    table size was (a 3+ way tiebreak that whittled down to two still counts)."""
    if not game or not game.get("tiebreak") or player_id == winner_id:
        return False
    order = game.get("order") or []
    return len(order) == 2 and player_id in order


def _is_snipe_win(winner_id, game):
    """Winning on the very bank that first reached 13: the trigger-er was last
    in the round order, so the round — and the game — ended instantly and nobody
    else got a chance to answer. Equivalent end-state test for the live fold and
    the backfill: no tiebreak (a tied trigger means the win came later), the
    winner IS the final-round trigger-er, and the winner sits last in the order
    (untouched by any tiebreak rewrite, since none happened)."""
    if not game or game.get("tiebreak") or winner_id != game.get("winner"):
        return False
    order = game.get("order") or []
    return (winner_id == game.get("final_round_triggered_by")
            and bool(order) and order[-1] == winner_id)


def _is_overtake_win(winner_id, game):
    """Winning after somebody else already reached 13 earlier in the round —
    snatching the win from the player who went for it first. Equivalent
    end-state test: no tiebreak (the winner never tied the trigger-er), and the
    final-round trigger-er is a DIFFERENT player — since the first 13+ bank sets
    the trigger and ends the round, a non-trigger winner could only have crossed
    13 on their final bank, i.e. they were behind (< 13) when the trigger-er
    went for the win, then beat their score."""
    if not game or game.get("tiebreak") or winner_id != game.get("winner"):
        return False
    triggered = game.get("final_round_triggered_by")
    return triggered is not None and triggered != winner_id


def _time_flags(start_at):
    """(graveyard, halloween) for a game's start time, computed in UTC:
    graveyard = started 00:00–03:59 UTC, halloween = Oct 31 UTC. Callers pass
    the game-start time COALESCE(started_at, created_at) — the real start,
    falling back to lobby-create for pre-feature games. Accepts a datetime
    (naive treated as UTC) or an ISO string, and returns two 0/1 ints — 0/0 when
    the timestamp is missing/unparseable."""
    dt = _parse_iso(start_at) if isinstance(start_at, str) else start_at
    if dt is None:
        return 0, 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    graveyard = 1 if 0 <= dt.hour < 4 else 0
    halloween = 1 if (dt.month == 10 and dt.day == 31) else 0
    return graveyard, halloween


def _record_game_results_conn(conn, team_id, players, winner_id, usernames=None,
                              game=None, game_id=None,
                              notification_destinations=None, enqueue=True):
    """The end-of-game result fold on an existing connection, so it can ride
    inside a caller's transaction — specifically the turn transaction
    locked_game yields, which commits the results atomically with the
    game-state UPDATE that flips the game to 'finished' (P2b).

    usernames ({user_id: display name}, both platforms) refreshes the display
    name column; None leaves it NULL/unchanged.

    game/game_id (both optional, for backward compatibility) drive the
    end-of-game achievement columns: game["tiebreak"] and the player count for
    the tiebreak/horde-master badges, and game_id to read the game's start time
    (in this transaction) for the time-based graveyard/halloween badges. The
    win-streak is a read-modify-write folded into the upsert — current +1 on a
    win and reset to 0 on a loss, with best a running high-water mark. The
    absolute source of truth for all of these is backfill_achievements, which
    recomputes them from retained state; this keeps them live between backfills.

    Busts and first-roll busts aren't tallied here — the bust fold
    (_record_bust_conn) persists those the moment they happen, so they aren't
    lost if the game is later cancelled or expires instead of finishing. Newly
    owned claims are returned per user; a repeated sequenced game_id is an
    idempotent no-op.

    Keeps the team pg_advisory_xact_lock and the result_seq assignment, but
    drops its own game-row FOR UPDATE: locked_game already holds that row lock
    for the whole turn transaction, so re-locking is redundant. The advisory
    lock still serializes a team's result folds so result_seq is a clean
    order."""
    usernames = usernames or {}
    notification_destinations = notification_destinations or {}
    tiebreak = bool(game and game.get("tiebreak"))
    player_count = len(players)
    claimed = {}
    # A team's result folds must have one authoritative order. A game may
    # have reached "finished" earlier but stalled before this function;
    # result_seq records the order in which result transactions actually
    # take effect, and the backfill replays that same order. On the live
    # game-over path the service already took this lock up front (before the
    # actor's stat-row folds) via tx.lock_team_results; re-acquiring it here is
    # free (reference-counted) and keeps the same key.
    _lock_team_results_conn(conn, team_id)
    graveyard = halloween = 0
    if game_id is not None:
        game_row = conn.execute(
            text(
                "SELECT result_seq, COALESCE(started_at, created_at) "
                "FROM games WHERE id = :id AND team_id = :team"
            ),
            {"id": game_id, "team": team_id},
        ).first()
        if game_row is None:
            return {}
        if game_row[0] is not None:
            return {}  # idempotent retry: this result was already folded
        graveyard, halloween = _time_flags(game_row[1])
        result_seq = conn.execute(
            text("SELECT nextval('game_result_seq')")
        ).scalar_one()
        conn.execute(
            text("UPDATE games SET result_seq = :seq WHERE id = :id"),
            {"seq": result_seq, "id": game_id},
        )
    # Winner-only end-of-game feats, computed once (see the _is_* helpers).
    snipe_win = 1 if _is_snipe_win(winner_id, game) else 0
    overtake_win = 1 if _is_overtake_win(winner_id, game) else 0
    # The fold is order-independent within one game. A stable user order
    # prevents opposite-row deadlocks with other multi-user maintenance.
    for p in sorted(players, key=lambda player: player["id"]):
        won = p["id"] == winner_id
        lost_with_12 = 1 if _is_heartbreak_loss(p, winner_id) else 0
        flawless = 1 if won and p.get("busts", 0) == 0 else 0
        exact13 = 1 if won and p.get("score") == 13 else 0
        tiebreak_win = 1 if won and tiebreak else 0
        big_game = 1 if won and player_count >= 6 else 0
        heads_up_loss = 1 if _is_first_loser(p["id"], winner_id, game) else 0
        conn.execute(
            text(
                "INSERT INTO user_stats "
                "(team_id, user_id, username, games, wins, brains, best_turn, "
                "lost_with_12, flawless_wins, exact13_wins, tiebreak_wins, "
                "big_game_wins, win_streak_current, win_streak_best, "
                "graveyard_games, halloween_games, heads_up_losses, "
                "snipe_wins, overtake_wins) "
                "VALUES (:team, :user, :username, 1, :win, :brains, :best, "
                ":l12, :flawless, :exact13, :tiebreak, :big, "
                ":streak_start, :streak_start, :graveyard, :halloween, "
                ":heads_up, :snipe, :overtake) "
                "ON CONFLICT (team_id, user_id) DO UPDATE SET "
                "games = user_stats.games + 1, "
                "wins = user_stats.wins + EXCLUDED.wins, "
                "brains = user_stats.brains + EXCLUDED.brains, "
                "best_turn = GREATEST(user_stats.best_turn, EXCLUDED.best_turn), "
                "lost_with_12 = user_stats.lost_with_12 + EXCLUDED.lost_with_12, "
                "flawless_wins = user_stats.flawless_wins + EXCLUDED.flawless_wins, "
                "exact13_wins = user_stats.exact13_wins + EXCLUDED.exact13_wins, "
                "tiebreak_wins = user_stats.tiebreak_wins + EXCLUDED.tiebreak_wins, "
                "big_game_wins = user_stats.big_game_wins + EXCLUDED.big_game_wins, "
                "win_streak_current = CASE WHEN :win = 1 "
                "THEN user_stats.win_streak_current + 1 ELSE 0 END, "
                "win_streak_best = CASE WHEN :win = 1 "
                "THEN GREATEST(user_stats.win_streak_best, "
                "user_stats.win_streak_current + 1) "
                "ELSE user_stats.win_streak_best END, "
                "graveyard_games = user_stats.graveyard_games + EXCLUDED.graveyard_games, "
                "halloween_games = user_stats.halloween_games + EXCLUDED.halloween_games, "
                "heads_up_losses = user_stats.heads_up_losses + EXCLUDED.heads_up_losses, "
                "snipe_wins = user_stats.snipe_wins + EXCLUDED.snipe_wins, "
                "overtake_wins = user_stats.overtake_wins + EXCLUDED.overtake_wins, "
                "username = COALESCE(EXCLUDED.username, user_stats.username)"
            ),
            {
                "team": team_id,
                "user": p["id"],
                "username": usernames.get(p["id"]),
                "win": 1 if won else 0,
                "brains": p["brains_banked"],
                "best": p["best_turn"],
                "l12": lost_with_12,
                "flawless": flawless,
                "exact13": exact13,
                "tiebreak": tiebreak_win,
                "big": big_game,
                "streak_start": 1 if won else 0,
                "graveyard": graveyard,
                "halloween": halloween,
                "heads_up": heads_up_loss,
                "snipe": snipe_win if won else 0,
                "overtake": overtake_win if won else 0,
            },
        )
        newly = _claim_achievements_conn(
            conn,
            team_id,
            p["id"],
            notification_destinations.get(p["id"]),
            enqueue=enqueue,
        )
        if newly:
            claimed[p["id"]] = newly
    return claimed


def _record_bust_conn(conn, team_id, user_id, username, first_roll, brains_lost,
                      notification_destination=None, enqueue=True):
    """The bust tally upsert on an existing connection, so it can ride inside a
    caller's transaction — specifically the turn transaction locked_game yields,
    which commits the bust atomically with the game-state UPDATE so a backfill's
    table lock can never split the pair (P2b).

    Tallies one bust as soon as it happens, independent of how (or whether) the
    game finishes — a cancelled or expired game shouldn't erase a shameful
    moment that already occurred. brains_lost is the turn's gathered-brain count
    dropped to the bust, feeding the Wall of Shame's total-brains-dropped
    tally.

    enqueue=False (used by _TurnTx) claims silently so the caller can coalesce
    one Mattermost notice per recipient across all of an action's folds."""
    conn.execute(
        text(
            "INSERT INTO user_stats "
            "(team_id, user_id, username, games, wins, brains, busts, best_turn, "
            "first_roll_busts, lost_with_12, brains_dropped) "
            "VALUES (:team, :user, :username, 0, 0, 0, 1, 0, :frb, 0, :brains_lost) "
            "ON CONFLICT (team_id, user_id) DO UPDATE SET "
            "busts = user_stats.busts + 1, "
            "first_roll_busts = user_stats.first_roll_busts + EXCLUDED.first_roll_busts, "
            "brains_dropped = user_stats.brains_dropped + EXCLUDED.brains_dropped, "
            "username = COALESCE(EXCLUDED.username, user_stats.username)"
        ),
        {
            "team": team_id,
            "user": user_id,
            "username": username,
            "frb": 1 if first_roll else 0,
            "brains_lost": brains_lost,
        },
    )
    return _claim_achievements_conn(
        conn, team_id, user_id, notification_destination, enqueue=enqueue
    )


def _record_turn_achievements_conn(conn, team_id, user_id, username, delta,
                                   notification_destination=None, enqueue=True):
    """The additive user_stats achievement-counter upsert on an existing
    connection, so it can ride inside a caller's transaction (e.g. a
    cancellation that folds a pending turn's rainbows/rolls and commits the live
    mirror atomically).

    Persists a completed turn's achievement counters the moment they accrue
    (bank or bust), independent of how the game finishes — the same liveness the
    bust/luck folds give their stats. `delta` is the engine's per-turn
    {cup_clears, rainbow_rolls, max_turn_rolls, stoplight_busts, first_turn_13,
    first_seat_13, zero_brain_turn}: all additive except max_turn_rolls, a
    running max (GREATEST). zero_brain_turn is tri-state (1 / 0 / absent) and
    folds the Vegetarian badge's zero-brain streak (zero_brain_streak_current /
    _best) as a read-modify-write, like the win streak — the streak must bridge
    across games, so no in-game or backfill recompute exists for it. No-ops on
    a falsy or all-zero delta so a turn that did nothing noteworthy doesn't
    write. The absolute source of truth for the other counters is
    backfill_achievements, which recomputes them from retained state; this only
    keeps them live between backfills.

    enqueue=False (used by _TurnTx) claims silently so the caller can coalesce
    one Mattermost notice per recipient across all of an action's folds."""
    if not delta:
        return set()
    cup_clears = delta.get("cup_clears", 0)
    rainbow_rolls = delta.get("rainbow_rolls", 0)
    max_turn_rolls = delta.get("max_turn_rolls", 0)
    stoplight_busts = delta.get("stoplight_busts", 0)
    first_turn_13 = delta.get("first_turn_13", 0)
    first_seat_13 = delta.get("first_seat_13", 0)
    # Tri-state: 1 = the completed turn banked zero brains (streak +1),
    # 0 = it banked brains (streak resets), None/absent = not a completed turn
    # (a cancelled mid-turn fold) — the streak is left untouched.
    zed = delta.get("zero_brain_turn")
    if not (cup_clears or rainbow_rolls or max_turn_rolls or stoplight_busts
            or first_turn_13 or first_seat_13) and zed is None:
        return set()
    # The zero-brain streak is a read-modify-write folded into this upsert —
    # like the win streak in _record_game_results_conn — because the streak
    # must bridge across games: per-player in-game state can't see the previous
    # game's ending turns. current +1 on a zero turn / reset on a banked turn,
    # best a running high-water mark. A NULL :zed (interrupted turn) leaves
    # both untouched. There is no backfill for these columns: no retained
    # per-turn data exists to replay a turn-by-turn streak, so they populate
    # from new play forward (see backfill_achievements).
    conn.execute(
        text(
            "INSERT INTO user_stats "
            "(team_id, user_id, username, games, wins, brains, busts, "
            "best_turn, cup_clears, rainbow_rolls, max_turn_rolls, "
            "stoplight_busts, first_turn_13, first_seat_13, "
            "zero_brain_streak_current, zero_brain_streak_best) "
            "VALUES (:team, :user, :username, 0, 0, 0, 0, 0, :cup, :rainbow, "
            ":max_rolls, :stoplight, :first_turn, :first_seat, "
            ":zed_start, :zed_start) "
            "ON CONFLICT (team_id, user_id) DO UPDATE SET "
            "cup_clears = user_stats.cup_clears + EXCLUDED.cup_clears, "
            "rainbow_rolls = user_stats.rainbow_rolls + EXCLUDED.rainbow_rolls, "
            "max_turn_rolls = GREATEST(user_stats.max_turn_rolls, "
            "EXCLUDED.max_turn_rolls), "
            "stoplight_busts = user_stats.stoplight_busts "
            "+ EXCLUDED.stoplight_busts, "
            "first_turn_13 = user_stats.first_turn_13 + EXCLUDED.first_turn_13, "
            "first_seat_13 = user_stats.first_seat_13 + EXCLUDED.first_seat_13, "
            "zero_brain_streak_current = CASE WHEN :zed IS NULL "
            "THEN user_stats.zero_brain_streak_current "
            "WHEN :zed = 1 THEN user_stats.zero_brain_streak_current + 1 "
            "ELSE 0 END, "
            "zero_brain_streak_best = CASE WHEN :zed IS NULL "
            "THEN user_stats.zero_brain_streak_best "
            "WHEN :zed = 1 THEN GREATEST(user_stats.zero_brain_streak_best, "
            "user_stats.zero_brain_streak_current + 1) "
            "ELSE user_stats.zero_brain_streak_best END, "
            "username = COALESCE(EXCLUDED.username, user_stats.username)"
        ),
        {
            "team": team_id,
            "user": user_id,
            "username": username,
            "cup": cup_clears,
            "rainbow": rainbow_rolls,
            "max_rolls": max_turn_rolls,
            "stoplight": stoplight_busts,
            "first_turn": first_turn_13,
            "first_seat": first_seat_13,
            "zed": zed,
            "zed_start": 1 if zed == 1 else 0,
        },
    )
    return _claim_achievements_conn(
        conn, team_id, user_id, notification_destination, enqueue=enqueue
    )


def _record_luck_conn(conn, team_id, user_id, username, luck, best_odds=None,
                      best_odds_snapshot=None, notification_destination=None,
                      enqueue=True):
    """The additive user_stats luck upsert on an existing connection, so it can
    ride inside a caller's transaction (e.g. a cancellation that folds a pending
    turn and commits the live mirror atomically).

    Persists one turn's luck the moment it accrues, independent of how the game
    finishes — the same liveness the bust fold gives the shame stats. luck is
    the per-turn delta {outcome, survival, rolls} from the engine; the three
    components are summed. best_odds/snapshot (a bank's most improbable survived
    turn) are tracked as an all-time minimum survival probability — LEAST across
    games — with the snapshot following whichever game holds it. The absolute
    source of truth is still backfill_luck, which recomputes these from retained
    game state; this only keeps the board live between backfills.

    enqueue=False (used by _TurnTx) claims silently so the caller can coalesce
    one Mattermost notice per recipient across all of an action's folds."""
    snapshot_json = json.dumps(best_odds_snapshot) if best_odds_snapshot else None
    conn.execute(
        text(
            "INSERT INTO user_stats "
            "(team_id, user_id, username, games, wins, brains, busts, "
            "best_turn, luck_outcome, luck_survival, luck_rolls, best_odds, "
            "best_odds_snapshot) "
            "VALUES (:team, :user, :username, 0, 0, 0, 0, 0, :outcome, "
            ":survival, :rolls, :best_odds, :snapshot) "
            "ON CONFLICT (team_id, user_id) DO UPDATE SET "
            "luck_outcome = user_stats.luck_outcome + EXCLUDED.luck_outcome, "
            "luck_survival = user_stats.luck_survival + EXCLUDED.luck_survival, "
            "luck_rolls = user_stats.luck_rolls + EXCLUDED.luck_rolls, "
            "best_odds = CASE WHEN EXCLUDED.best_odds IS NOT NULL AND "
            "(user_stats.best_odds IS NULL OR EXCLUDED.best_odds < user_stats.best_odds) "
            "THEN EXCLUDED.best_odds ELSE user_stats.best_odds END, "
            "best_odds_snapshot = CASE WHEN EXCLUDED.best_odds IS NOT NULL AND "
            "(user_stats.best_odds IS NULL OR EXCLUDED.best_odds < user_stats.best_odds) "
            "THEN EXCLUDED.best_odds_snapshot ELSE user_stats.best_odds_snapshot END, "
            "username = COALESCE(EXCLUDED.username, user_stats.username)"
        ),
        {
            "team": team_id,
            "user": user_id,
            "username": username,
            "outcome": luck["outcome"],
            "survival": luck["survival"],
            "rolls": luck["rolls"],
            "best_odds": best_odds,
            "snapshot": snapshot_json,
        },
    )
    return _claim_achievements_conn(
        conn, team_id, user_id, notification_destination, enqueue=enqueue
    )


def _fold_pending_luck(state):
    """Fold the current player's in-progress turn luck into `state` (mutated in
    place), for a game being terminated mid-turn by a store-side path (sweeper
    expiry, bulk uninstall). The fold zeroes the turn accumulators in the state
    the caller then persists, so a later backfill sees the luck on the player
    (not the live turn) exactly once.

    Returns (team_id, user_id, username, delta) for the caller to persist to
    user_stats via _record_luck_conn, or None if there's nothing to fold (game
    not active, or no rolls taken). The caller MUST do its `UPDATE games` before
    that stats upsert: both this write path and backfill_* must take the games
    lock before the user_stats row lock, or a cancellation overlapping a
    backfill deadlocks (the stats upsert would hold a user_stats row lock while
    its later games UPDATE waits on the backfill's games lock, and the backfill
    would be waiting on that same user_stats row)."""
    pending = eng.fold_pending_turn_luck(state)
    if not pending:
        return None
    user, delta = pending
    username = (state.get("usernames") or {}).get(user)
    return state.get("team_id"), user, username, delta


def _fold_pending_achievements(state):
    """Fold the current player's in-progress turn achievement counters
    (rainbows, the max-rolls candidate) into `state` (mutated in place), for a
    game terminated mid-turn store-side (sweeper expiry, bulk uninstall).
    Mirrors _fold_pending_luck: without this, a turn cut short after a rainbow
    or an 8-roll press is stranded on turn["rainbows"]/turn["rolls"] and lost,
    since the backfill reads only per-player counters (Codex finding 2).

    Returns (team_id, user_id, username, delta) for the caller to persist via
    _record_turn_achievements_conn, or None if there's nothing to fold. Same
    lock-order contract as _fold_pending_luck: the caller MUST do its UPDATE
    games before this stats upsert."""
    pending = eng.fold_pending_turn_achievements(state)
    if not pending:
        return None
    user, delta = pending
    username = (state.get("usernames") or {}).get(user)
    return state.get("team_id"), user, username, delta


# Every column achievements.evaluate needs, in one place so the SELECT and the
# row-dict stay in lockstep. Order matters — it's the tuple index order below.
_USER_STATS_COLS = (
    "games", "wins", "brains", "busts", "best_turn",
    "luck_outcome", "luck_survival", "luck_rolls",
    "first_roll_busts", "lost_with_12", "brains_dropped", "best_odds",
    "flawless_wins", "exact13_wins", "tiebreak_wins", "big_game_wins",
    "win_streak_current", "win_streak_best", "graveyard_games", "halloween_games",
    "cup_clears", "max_turn_rolls", "rainbow_rolls",
    "heads_up_losses", "first_turn_13", "first_seat_13",
    "stoplight_busts", "snipe_wins", "overtake_wins",
    "zero_brain_streak_current", "zero_brain_streak_best",
)


def _insert_achievement_claims_conn(conn, team_id, user_id, keys, seed=False):
    """Insert claim keys on an existing transaction and return the keys this
    transaction owns. The primary key is the concurrency arbiter.

    seed=False (live claim): claim_seq takes its DEFAULT nextval, a distinct
    increasing per-row stamp, so max(claim_seq) is the true latest unlock.

    seed=True (backfill/init seed of already-earned badges): claim_seq is
    written as the 0 sentinel instead. A batch seed inserts keys in sorted
    order, so a nextval stamp would encode ALPHABETICAL order, not real unlock
    time — and the stats "latest" headline would then name the alphabetically
    last seeded badge (e.g. `zombieland`) as if it were just unlocked, and could
    even outrank a genuine live claim (Codex v5 P3). The 0 sentinel marks "no
    real unlock order known"; earned_achievements already COALESCEs NULL to 0
    for legacy rows, and _latest_earned ignores 0-seq keys when picking the
    latest (falling back to catalog order)."""
    keys = sorted(set(keys))
    if not keys:
        return set()
    seq_col = ", claim_seq" if seed else ""
    seq_val = ", 0" if seed else ""
    values = ", ".join(
        f"(:team, :user, :k{i}{seq_val})" for i in range(len(keys))
    )
    params = {"team": team_id, "user": user_id}
    params.update({f"k{i}": key for i, key in enumerate(keys)})
    rows = conn.execute(
        text(
            f"INSERT INTO user_achievements (team_id, user_id, key{seq_col}) "
            f"VALUES {values} "
            "ON CONFLICT (team_id, user_id, key) DO NOTHING "
            "RETURNING key"
        ),
        params,
    ).all()
    return {row[0] for row in rows}


def _enqueue_achievement_notification_conn(conn, destination, keys):
    """Persist a Mattermost unlock notification in the claim transaction.

    Slack remains inline and therefore has no durable job. A missing
    destination means a deliberately silent claim (cancellation, expiry,
    uninstall, or other maintenance flow).
    """
    if not destination or destination.get("platform") != "mattermost" or not keys:
        return
    conn.execute(
        text(
            "INSERT INTO achievement_notifications "
            "(mm_server_id, recipient_id, achievement_keys) "
            "VALUES (:server, :recipient, :keys)"
        ),
        {
            "server": destination["server_id"],
            "recipient": destination["recipient_id"],
            "keys": json.dumps(sorted(keys)),
        },
    )


# Fixed key the operator backfill holds (session advisory lock) for its whole
# run, so live badge claims can detect "a backfill is reconstructing counters
# right now" and withhold notifications for the window (see backfill_notify_gate
# / _live_notifications_suppressed / Codex v7 #1). Distinct from _SEED_LOCK_KEY.
_BACKFILL_NOTIFY_LOCK_KEY = 0xBACC  # "BACKfill"


def _live_notifications_suppressed(conn):
    """True while the operator backfill holds the notify-gate advisory lock.

    Uses pg_try_advisory_xact_lock_shared: SHARE mode is contention-free among
    live turns (any number hold it together) but conflicts with the EXCLUSIVE
    lock backfill_notify_gate takes — so a successful SHARE acquire means NO
    backfill is running (not suppressed), and a failed acquire means one IS
    (suppressed). The _xact_ variant auto-releases at transaction end, so the
    momentary shared lock never leaks. A backfill reconstructs historical
    counters that could make an in-flight live turn newly 'qualify' for a badge
    it earned long ago; suppressing the notice (while still claiming the badge)
    for the brief backfill window prevents a retroactive DM flood."""
    got_shared = conn.execute(
        text("SELECT pg_try_advisory_xact_lock_shared(:k)"),
        {"k": _BACKFILL_NOTIFY_LOCK_KEY},
    ).scalar_one()
    return not got_shared


@contextmanager
def backfill_notify_gate(db):
    """Hold the notify-gate EXCLUSIVE advisory lock for the wrapped block.

    The operator backfill wraps its whole run in this so live badge claims (which
    probe the lock in SHARE mode via _live_notifications_suppressed) see it held
    and withhold notifications for the window — a backfill rewriting a historical
    feat counter can otherwise make an in-flight live turn newly 'qualify' for a
    long-ago-earned badge and fire a retroactive DM (Codex v7 #1). The badge is
    still claimed (ownership recorded); only the notice is suppressed, so it also
    won't re-announce after the gate lifts.

    Uses a session-level pg_advisory_lock on a dedicated connection kept open
    across every pass (the passes each run their own db.begin() transactions, so
    a txn-scoped lock wouldn't span them). Released in the finally; if the
    process dies mid-backfill its session ends and Postgres frees the lock, so
    the gate can't wedge live notifications shut permanently. Non-reentrant per
    connection is irrelevant here — only the backfill takes it exclusively, and
    live claims only ever probe in SHARE mode."""
    conn = db.connect()
    try:
        conn.execute(
            text("SELECT pg_advisory_lock(:k)"), {"k": _BACKFILL_NOTIFY_LOCK_KEY}
        )
        yield
    finally:
        conn.execute(
            text("SELECT pg_advisory_unlock(:k)"), {"k": _BACKFILL_NOTIFY_LOCK_KEY}
        )
        conn.close()


def _claim_achievements_conn(conn, team_id, user_id,
                             notification_destination=None, enqueue=True):
    """Evaluate and claim achievements from the locked post-update stats row.

    Every live stats mutation calls this before committing, so another update,
    backfill seed, or reversing luck delta can observe only the complete pair:
    updated counters plus their persisted claims. Mattermost outbox ownership
    is recorded here as part of that same atomic unit.

    enqueue=True (the default, for standalone/maintenance callers) writes the
    Mattermost outbox row here. enqueue=False lets a caller that folds several
    phases in one action (a live turn via _TurnTx) claim silently and enqueue a
    single coalesced job per recipient at the end — so one click can't emit
    multiple DMs for the same action (Codex v7 #2).

    While a backfill holds the notify-gate lock, this still CLAIMS (owns) the
    badge but returns an empty set and skips the enqueue: the returned keys are
    what the caller announces (Slack DM post-commit, Mattermost outbox here), so
    returning nothing withholds both notices while the ownership row is still
    written — a backfill reconstructing a historical counter can't trigger a
    retroactive DM, and the claim being owned means it won't re-announce later
    (Codex v7 #1)."""
    row = conn.execute(
        text(
            f"SELECT {', '.join(_USER_STATS_COLS)} FROM user_stats "
            "WHERE team_id = :team AND user_id = :user FOR UPDATE"
        ),
        {"team": team_id, "user": user_id},
    ).first()
    if row is None:
        return set()
    stats = dict(zip(_USER_STATS_COLS, row))
    qualified = {
        item["key"] for item in achievements.evaluate(stats) if item["earned"]
    }
    newly = _insert_achievement_claims_conn(
        conn, team_id, user_id, qualified
    )
    if _live_notifications_suppressed(conn):
        # Backfill in progress: own the claim, but announce nothing (no Slack
        # DM via the return value, no Mattermost enqueue).
        return set()
    if enqueue:
        _enqueue_achievement_notification_conn(
            conn, notification_destination, newly
        )
    return newly


def user_stats(db, team_id, user_id):
    with db.connect() as conn:
        row = conn.execute(
            text(
                f"SELECT {', '.join(_USER_STATS_COLS)} FROM user_stats "
                "WHERE team_id = :team AND user_id = :user"
            ),
            {"team": team_id, "user": user_id},
        ).first()
    if not row:
        return None
    return dict(zip(_USER_STATS_COLS, row))


def claim_achievements(db, team_id, user_id, keys):
    """Atomically claim newly-earned achievements for a player, returning the
    set of keys THIS call actually inserted (i.e. the badges it's responsible
    for announcing). `keys` is the full set the player currently qualifies for.

    The INSERT ... ON CONFLICT DO NOTHING RETURNING is the crossing claim: under
    concurrency Postgres serializes on the (team, user, key) primary key, so of
    two requests inserting the same key exactly one gets it back in RETURNING —
    the other sees a conflict and returns nothing. That makes the unlock DM fire
    once even when a player finishes games in two channels at the same moment
    (Codex finding 5). Only touches user_achievements — no games lock — so it
    can't deadlock with the backfill's games-then-stats lock order.

    Returns an empty set for an empty `keys` (no write)."""
    if not keys:
        return set()
    with db.begin() as conn:
        return _insert_achievement_claims_conn(conn, team_id, user_id, keys)


def earned_achievements(db, team_id, user_id):
    """{key: claim_seq} for the player's persisted-earned badges — the union
    set the frontends OR into evaluate (so a value-relockable badge still shows
    earned) and the source of the true "latest" unlock.

    Ordered by claim_seq (a per-claim sequence stamped once per inserted row),
    NOT earned_at: earned_at defaults to the transaction-START time, so a
    stalled transaction could stamp a later unlock earlier and every badge in a
    single multi-row claim shares one now(). claim_seq is a distinct, increasing
    value per inserted row (Postgres evaluates the per-row DEFAULT nextval once
    per row), so max(claim_seq) is the true latest with no renderer tie-break.
    COALESCE(..., 0) guards a legacy row the migration hasn't stamped yet so
    max() never compares None. earned_at is kept on the row for display/debug."""
    with db.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT key, COALESCE(claim_seq, 0) FROM user_achievements "
                "WHERE team_id = :team AND user_id = :user"
            ),
            {"team": team_id, "user": user_id},
        ).all()
    return {r[0]: r[1] for r in rows}


def claim_achievement_notifications(db, limit=10, lease_seconds=120):
    """Lease due Mattermost outbox jobs without blocking another worker.

    The HTTP work happens after this transaction commits. attempt_count is
    incremented with the lease and doubles as a lease generation, preventing a
    worker whose lease expired from overwriting a newer worker's outcome.
    """
    with db.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT id, mm_server_id, recipient_id, achievement_keys, "
                "attempt_count FROM achievement_notifications "
                "WHERE delivered_at IS NULL AND available_at <= now() "
                "AND (lease_until IS NULL OR lease_until <= now()) "
                "ORDER BY available_at, id FOR UPDATE SKIP LOCKED LIMIT :limit"
            ),
            {"limit": limit},
        ).all()
        jobs = []
        for row in rows:
            attempt = row[4] + 1
            conn.execute(
                text(
                    "UPDATE achievement_notifications SET "
                    "attempt_count = :attempt, "
                    "lease_until = now() + make_interval(secs => :lease), "
                    "updated_at = now() WHERE id = :id"
                ),
                {"attempt": attempt, "lease": lease_seconds, "id": row[0]},
            )
            keys = row[3]
            if isinstance(keys, str):
                keys = json.loads(keys)
            jobs.append(
                {
                    "id": row[0],
                    "server_id": row[1],
                    "recipient_id": row[2],
                    "achievement_keys": list(keys),
                    "attempt_count": attempt,
                }
            )
    return jobs


def complete_achievement_notification(db, notification_id, attempt_count):
    """Mark the current lease generation delivered."""
    with db.begin() as conn:
        result = conn.execute(
            text(
                "UPDATE achievement_notifications SET delivered_at = now(), "
                "lease_until = NULL, updated_at = now() "
                "WHERE id = :id AND attempt_count = :attempt "
                "AND delivered_at IS NULL"
            ),
            {"id": notification_id, "attempt": attempt_count},
        )
    return bool(result.rowcount)


def retry_achievement_notification(db, notification_id, attempt_count, error,
                                   delay_seconds):
    """Release a failed lease and schedule its next bounded-backoff attempt."""
    with db.begin() as conn:
        result = conn.execute(
            text(
                "UPDATE achievement_notifications SET lease_until = NULL, "
                "available_at = now() + make_interval(secs => :delay), "
                "last_error = :error, updated_at = now() "
                "WHERE id = :id AND attempt_count = :attempt "
                "AND delivered_at IS NULL"
            ),
            {
                "id": notification_id,
                "attempt": attempt_count,
                "delay": delay_seconds,
                "error": str(error)[:4000],
            },
        )
    return bool(result.rowcount)


def dead_letter_achievement_notification(db, notification_id, attempt_count,
                                         error):
    """Terminally give up on a job that has exhausted its attempt budget.

    Reuses the existing columns (no schema change): sets delivered_at = now() so
    the pending partial index excludes the row and no worker ever claims it
    again, clears the lease, and prefixes last_error with 'DEAD:' so the terminal
    state is legible in the row. Guarded by the same
    attempt_count/delivered_at lease-generation check as retry/complete."""
    with db.begin() as conn:
        result = conn.execute(
            text(
                "UPDATE achievement_notifications SET delivered_at = now(), "
                "lease_until = NULL, last_error = :error, updated_at = now() "
                "WHERE id = :id AND attempt_count = :attempt "
                "AND delivered_at IS NULL"
            ),
            {
                "id": notification_id,
                "attempt": attempt_count,
                "error": ("DEAD: " + str(error))[:4000],
            },
        )
    return bool(result.rowcount)


def leaderboard(db, team_id, limit=10):
    with db.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT user_id, games, wins, brains, busts, best_turn, username "
                "FROM user_stats WHERE team_id = :team "
                "ORDER BY wins DESC, brains DESC, user_id LIMIT :limit"
            ),
            {"team": team_id, "limit": limit},
        ).all()
    return [
        {
            "user_id": r[0],
            "games": r[1],
            "wins": r[2],
            "brains": r[3],
            "busts": r[4],
            "best_turn": r[5],
            "username": r[6],
        }
        for r in rows
    ]


def wall_of_shame(db, team_id, limit=10):
    """Players who've earned a dishonourable mention — an opening-roll wipeout
    (3 shotguns off the bat), a loss with 12 brains, or brains dropped to busts
    — worst offenders first."""
    with db.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT user_id, username, first_roll_busts, lost_with_12, brains_dropped "
                "FROM user_stats WHERE team_id = :team "
                "AND (first_roll_busts > 0 OR lost_with_12 > 0 OR brains_dropped > 0) "
                "ORDER BY (first_roll_busts + lost_with_12 + brains_dropped) DESC "
                "LIMIT :limit"
            ),
            {"team": team_id, "limit": limit},
        ).all()
    return [
        {
            "user_id": r[0],
            "username": r[1],
            "first_roll_busts": r[2],
            "lost_with_12": r[3],
            "brains_dropped": r[4],
        }
        for r in rows
    ]


def _luck_row(r):
    return {
        "user_id": r[0],
        "username": r[1],
        "luck_outcome": r[2],
        "luck_survival": r[3],
        "luck_rolls": r[4],
        "net_luck": r[2] + r[3],
    }


def hall_of_luck(db, team_id, limit=5):
    """The luckiest and most-cursed zombies, each ranked most-extreme-first —
    but only players past MIN_LUCK_ROLLS, so a single wild turn can't top either
    list. Returns {'luckiest', 'cursed'}; a player can only appear on one side
    (net luck has one sign, so the normalized score shares it).

    Ranks by the sample-size-normalized score (see NORM_LUCK_SQL) so a
    high-volume player isn't favored by the wider spread that raw cumulative
    luck accrues — but still surfaces net_luck as the displayed headline
    number, keeping the 'total headline' presentation."""
    with db.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT user_id, username, luck_outcome, luck_survival, luck_rolls "
                f"FROM user_stats WHERE team_id = :team AND luck_rolls >= {MIN_LUCK_ROLLS} "
                f"ORDER BY {NORM_LUCK_SQL} DESC LIMIT :limit"
            ),
            {"team": team_id, "limit": limit},
        ).all()
        cursed = conn.execute(
            text(
                "SELECT user_id, username, luck_outcome, luck_survival, luck_rolls "
                f"FROM user_stats WHERE team_id = :team AND luck_rolls >= {MIN_LUCK_ROLLS} "
                f"ORDER BY {NORM_LUCK_SQL} ASC LIMIT :limit"
            ),
            {"team": team_id, "limit": limit},
        ).all()
    luckiest = [_luck_row(r) for r in rows if (r[2] + r[3]) > 0]
    cursed = [_luck_row(r) for r in cursed if (r[2] + r[3]) < 0]
    return {"luckiest": luckiest, "cursed": cursed}


def against_all_odds(db, team_id, limit=3):
    """The most improbable banked turns on record — smallest whole-turn
    survival probability first. Each carries its snapshot (shotguns held,
    brains at risk, cup left, what was rolled) so the board can tell the
    story. Only players who've ever cleared the bullshit-win bar appear."""
    with db.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT user_id, username, best_odds, best_odds_snapshot "
                "FROM user_stats WHERE team_id = :team AND best_odds IS NOT NULL "
                "ORDER BY best_odds ASC LIMIT :limit"
            ),
            {"team": team_id, "limit": limit},
        ).all()
    out = []
    for r in rows:
        snap = r[3]
        if isinstance(snap, str):
            try:
                snap = json.loads(snap)
            except (TypeError, ValueError):
                snap = None
        out.append({
            "user_id": r[0],
            "username": r[1],
            "best_odds": r[2],
            "snapshot": snap,
        })
    return out


def _tally_heartbreak_losses(finished_games):
    """finished_games: iterable of (team_id, state dict). Returns
    {(team_id, user_id): count} of losses with exactly 12 brains across the
    retained finished-game history."""
    counts = {}
    for team_id, state in finished_games:
        winner_id = (state or {}).get("winner")
        for p in (state or {}).get("players", []):
            if _is_heartbreak_loss(p, winner_id):
                key = (team_id, p["id"])
                counts[key] = counts.get(key, 0) + 1
    return counts


def _lock_game_states(conn, finished_only=False, with_created_at=False):
    """Read (team_id, state) for the games a backfill reconciles from, after
    taking a table-level lock on `games` within the caller's transaction.

    with_created_at=True instead returns (team_id, state, start_at) rows —
    the shape the achievements backfill needs for its time-based columns and its
    win-streak replay. start_at is COALESCE(started_at, created_at): the real
    game-start time, falling back to lobby-create for pre-feature games (see
    _time_flags / Codex finding 4). Rows are ordered by completion time
    (updated_at) with an id tie-break, NOT by id: games in different channels
    overlap, so a lower-id game can finish AFTER a higher-id one. Legacy rows
    without result_seq are replayed first, in their best historical
    approximation (updated_at, id); sequenced rows follow in authoritative
    result_seq order. New live folds and future replays therefore agree even
    when a result write for an earlier-finished game stalls behind a later one.
    _tally_streaks consumes this order; _tally_achievements is order-independent.

    A per-row FOR UPDATE isn't enough here: it only locks the rows this SELECT
    returns, so a game created *after* the read — or, for finished_only, an
    active game that finishes *during* the pass and increments its stat live —
    would be missed by the tally yet still overwritten by the absolute write.
    So we lock the whole table in SHARE ROW EXCLUSIVE mode, which conflicts with
    the ROW EXCLUSIVE locks that locked_game's turn UPDATEs and new-game INSERTs
    take. Once the backfill holds it, no game can commit new state until the
    read-and-write transaction finishes, and no new game row can appear — the
    tally and the absolute write see the same, complete snapshot. The mode
    self-conflicts, so two backfills can't interleave either.

    The double-count window earlier revisions warned about is now closed at its
    source on the live turn path: action_roll/action_bank fold their additive
    record_* writes into locked_game's transaction (see _TurnTx), so a turn's
    game-state change and its counter increment commit together. This table lock
    conflicts with locked_game's ROW EXCLUSIVE, so the backfill sees the pair
    together — both in its snapshot (absorbed by the absolute write) or neither
    (the increment applies cleanly afterward), never a committed finished game
    with a pending increment still to land. The sweeper-expiry, interactive
    /zd cancel, and bulk-uninstall folds are all atomic the same way — every live
    path now folds its counter writes into the game-state transaction, so none
    can be split from its state change. reconcile_earned_achievements remains as
    defense-in-depth (and to repair claims mis-persisted before this shipped): it
    rewrites each counter absolutely and prunes any now-unearned monotonic
    claim."""
    conn.execute(text("LOCK TABLE games IN SHARE ROW EXCLUSIVE MODE"))
    where = "WHERE status = 'finished' " if finished_only else ""
    if with_created_at:
        rows = conn.execute(
            text(
                "SELECT team_id, state, COALESCE(started_at, created_at) "
                f"FROM games {where}ORDER BY "
                "CASE WHEN result_seq IS NULL THEN 0 ELSE 1 END, "
                "CASE WHEN result_seq IS NULL THEN updated_at END, "
                "CASE WHEN result_seq IS NULL THEN id END, result_seq"
            )
        ).all()
        return [(r[0], r[1], r[2]) for r in rows]
    rows = conn.execute(
        text(f"SELECT team_id, state FROM games {where}")
    ).all()
    return [(r[0], r[1]) for r in rows]


def backfill_lost_with_12(db):
    """Reconcile the lost_with_12 column from the retained finished-game
    history — a one-time seed for games played before the stat existed.

    Idempotent: recomputes each player's all-time total from the games table
    and writes it absolutely (not additively), so the live per-finish
    increments never double-count and the pass can be safely re-run. Only
    lost_with_12 is rebuildable — first-roll wipeouts aren't derivable, since
    the per-roll history that would reveal them isn't persisted. Reads and
    writes in one FOR UPDATE-locked transaction (see _lock_game_states).
    Returns the number of (team, user) rows updated."""
    with db.begin() as conn:
        counts = _tally_heartbreak_losses(
            _lock_game_states(conn, finished_only=True)
        )
        for (team_id, user_id), cnt in counts.items():
            conn.execute(
                text(
                    "UPDATE user_stats SET lost_with_12 = :cnt "
                    "WHERE team_id = :team AND user_id = :user"
                ),
                {"cnt": cnt, "team": team_id, "user": user_id},
            )
    return len(counts)


def _tally_all_game_busts(all_games):
    """all_games: iterable of (team_id, state dict) for every game row,
    regardless of status. Returns {(team_id, user_id): (busts,
    first_roll_busts, brains_dropped)} summed from each player's in-game
    counters.

    Deliberately spans every status, not just non-finished ones: a
    finished game's counters are also the true, final tally for that game,
    so including them makes this the authoritative total rather than an
    increment to reconcile against whatever record_game_results already
    wrote."""
    counts = {}
    for team_id, state in all_games:
        for p in (state or {}).get("players", []):
            busts = p.get("busts", 0)
            frb = p.get("first_roll_busts", 0)
            dropped = p.get("brains_dropped", 0)
            if busts or frb or dropped:
                key = (team_id, p["id"])
                b, f, d = counts.get(key, (0, 0, 0))
                counts[key] = (b + busts, f + frb, d + dropped)
    return counts


def backfill_busts(db):
    """Reconciles busts/first_roll_busts/brains_dropped from the complete
    retained games history — every status, not just lobby/active/cancelled.

    Idempotent: recomputes each player's all-time total from the games
    table and writes it absolutely, so it's safe to re-run any time,
    regardless of what the live bust fold (_record_bust_conn) has
    incrementally written in the interim. This is the authoritative source for
    these three columns — the result fold (_record_game_results_conn) never
    touches them, only the bust fold does — so a partial recompute (e.g. only
    non-finished games) would wipe out a player's history from already-finished
    games instead of topping it up. Reads and writes in one FOR UPDATE-locked
    transaction (see
    _lock_game_states) so it can't interleave with live play or another
    backfill. Returns the number of (team, user) rows updated."""
    with db.begin() as conn:
        counts = _tally_all_game_busts(_lock_game_states(conn))
        for (team_id, user_id), (busts, frb, dropped) in counts.items():
            conn.execute(
                text(
                    "INSERT INTO user_stats "
                    "(team_id, user_id, games, wins, brains, busts, best_turn, "
                    "first_roll_busts, lost_with_12, brains_dropped) "
                    "VALUES (:team, :user, 0, 0, 0, :busts, 0, :frb, 0, :dropped) "
                    "ON CONFLICT (team_id, user_id) DO UPDATE SET "
                    "busts = :busts, first_roll_busts = :frb, "
                    "brains_dropped = :dropped"
                ),
                {
                    "team": team_id, "user": user_id,
                    "busts": busts, "frb": frb, "dropped": dropped,
                },
            )
    return len(counts)


def _tally_luck(all_games):
    """all_games: iterable of (team_id, state dict) for every game row,
    regardless of status. Returns {(team_id, user_id): (luck_outcome,
    luck_survival, luck_rolls, best_odds, best_odds_snapshot)} folded from each
    player's in-game luck counters, keeping the minimum best_odds (longest odds)
    and its snapshot across all of a player's games.

    Spans every status for the same reason _tally_all_game_busts does: a
    finished game's per-player luck is its true final tally, so including it
    makes this the authoritative total rather than an increment."""
    counts = {}
    for team_id, state in all_games:
        for p in (state or {}).get("players", []):
            outcome = p.get("luck_outcome", 0.0)
            survival = p.get("luck_survival", 0.0)
            rolls = p.get("luck_rolls", 0)
            best = p.get("best_odds")
            snap = p.get("best_odds_snapshot")
            if not rolls and best is None:
                continue
            key = (team_id, p["id"])
            o, s, r, b, sn = counts.get(key, (0.0, 0.0, 0, None, None))
            o += outcome
            s += survival
            r += rolls
            if best is not None and (b is None or best < b):
                b, sn = best, snap
            counts[key] = (o, s, r, b, sn)
    return counts


def backfill_luck(db):
    """Reconciles the luck columns from the complete retained games history —
    every status, like backfill_busts.

    Idempotent: recomputes each player's all-time luck from the games table and
    writes it absolutely, so it's safe to re-run regardless of what record_luck
    has written incrementally. This is the authoritative source for the luck
    columns. Same caveat as first_roll_busts: games that finished before luck
    tracking shipped carry no per-player luck, so they contribute 0 — the stat
    populates from new play forward. Reads and writes in one FOR UPDATE-locked
    transaction (see _lock_game_states) so it can't interleave with live play
    or another backfill. Returns the number of (team, user) rows updated."""
    with db.begin() as conn:
        counts = _tally_luck(_lock_game_states(conn))
        for (team_id, user_id), (outcome, survival, rolls, best, snap) in counts.items():
            conn.execute(
                text(
                    "INSERT INTO user_stats "
                    "(team_id, user_id, games, wins, brains, busts, best_turn, "
                    "luck_outcome, luck_survival, luck_rolls, best_odds, "
                    "best_odds_snapshot) "
                    "VALUES (:team, :user, 0, 0, 0, 0, 0, :outcome, :survival, "
                    ":rolls, :best_odds, :snapshot) "
                    "ON CONFLICT (team_id, user_id) DO UPDATE SET "
                    "luck_outcome = :outcome, luck_survival = :survival, "
                    "luck_rolls = :rolls, best_odds = :best_odds, "
                    "best_odds_snapshot = :snapshot"
                ),
                {
                    "team": team_id, "user": user_id,
                    "outcome": outcome, "survival": survival, "rolls": rolls,
                    "best_odds": best,
                    "snapshot": json.dumps(snap) if snap else None,
                },
            )
    return len(counts)


_ACHIEVEMENT_COUNTER_COLS = (
    "cup_clears", "rainbow_rolls", "max_turn_rolls",
    "stoplight_busts", "first_turn_13", "first_seat_13",
    "flawless_wins", "exact13_wins", "tiebreak_wins", "big_game_wins",
    "graveyard_games", "halloween_games",
    "heads_up_losses", "snipe_wins", "overtake_wins",
)


def _tally_achievements(games):
    """games: iterable of (team_id, state, start_at) for every game row,
    regardless of status. Returns {(team_id, user_id): {col: value}} for the
    achievement columns that aren't win-streaks. Two groups, tallied together:

    - cup_clears / rainbow_rolls / stoplight_busts / first_turn_13 /
      first_seat_13 (summed) and max_turn_rolls (maxed) from each player's
      in-game counters across EVERY game — recorded live per turn like busts,
      so a cancelled or expired game still contributes.
    - flawless_wins / exact13_wins / tiebreak_wins / big_game_wins /
      heads_up_losses / snipe_wins / overtake_wins and graveyard_games /
      halloween_games from FINISHED games only — these are written at game
      finish (record_game_results), so only finished games count, matching how
      games/wins are tallied. The three new win/loss feats are pure functions
      of the retained end state (see _is_first_loser / _is_snipe_win /
      _is_overtake_win), so even pre-feature games recompute fully. Time flags
      come from the game-start time in UTC (COALESCE(started_at, created_at);
      see _time_flags).

    A player gets an entry only if they have at least one nonzero contribution,
    mirroring the other _tally_* helpers (an all-zero absolute write is a no-op
    anyway)."""
    counts = {}

    def slot(key):
        return counts.setdefault(key, {c: 0 for c in _ACHIEVEMENT_COUNTER_COLS})

    for team_id, state, start_at in games:
        state = state or {}
        players = state.get("players", [])
        for p in players:
            cup = p.get("cup_clears", 0)
            rainbow = p.get("rainbow_rolls", 0)
            mx = p.get("max_turn_rolls", 0)
            stoplight = p.get("stoplight_busts", 0)
            first_turn = p.get("first_turn_13", 0)
            first_seat = p.get("first_seat_13", 0)
            if cup or rainbow or mx or stoplight or first_turn or first_seat:
                s = slot((team_id, p["id"]))
                s["cup_clears"] += cup
                s["rainbow_rolls"] += rainbow
                s["max_turn_rolls"] = max(s["max_turn_rolls"], mx)
                s["stoplight_busts"] += stoplight
                s["first_turn_13"] += first_turn
                s["first_seat_13"] += first_seat
        if state.get("status") != "finished":
            continue
        winner_id = state.get("winner")
        graveyard, halloween = _time_flags(start_at)
        big_game = len(players) >= 6
        tiebreak = bool(state.get("tiebreak"))
        snipe = 1 if _is_snipe_win(winner_id, state) else 0
        overtake = 1 if _is_overtake_win(winner_id, state) else 0
        for p in players:
            key = (team_id, p["id"])
            if graveyard or halloween:
                s = slot(key)
                s["graveyard_games"] += graveyard
                s["halloween_games"] += halloween
            if p["id"] == winner_id:
                s = slot(key)
                if p.get("busts", 0) == 0:
                    s["flawless_wins"] += 1
                if p.get("score") == 13:
                    s["exact13_wins"] += 1
                if tiebreak:
                    s["tiebreak_wins"] += 1
                if big_game:
                    s["big_game_wins"] += 1
                s["snipe_wins"] += snipe
                s["overtake_wins"] += overtake
            elif _is_first_loser(p["id"], winner_id, state):
                s = slot(key)
                s["heads_up_losses"] += 1
    return counts


def _tally_streaks(games):
    """games: iterable of (team_id, state, start_at) for every game row, in
    result order (legacy completion approximation followed by result_seq; see
    _lock_game_states). Returns
    {(team_id, user_id): (current, best)} by replaying each player's win/loss
    sequence across FINISHED games in the given order — win_streak_current
    increments on a win and resets to 0 on a loss, win_streak_best is the
    running high-water mark. Replaying this ordering matches the live
    per-finish folds. Only
    players who appear in a finished game get an entry."""
    current, best = {}, {}
    for team_id, state, _start_at in games:
        state = state or {}
        if state.get("status") != "finished":
            continue
        winner_id = state.get("winner")
        for p in state.get("players", []):
            key = (team_id, p["id"])
            if p["id"] == winner_id:
                current[key] = current.get(key, 0) + 1
                best[key] = max(best.get(key, 0), current[key])
            else:
                current[key] = 0
                best.setdefault(key, 0)
    return {k: (current[k], best.get(k, 0)) for k in current}


def backfill_achievements(db):
    """Reconciles the achievement columns from the complete retained games
    history: the per-turn counters (cup_clears/rainbow_rolls/max_turn_rolls/
    stoplight_busts/first_turn_13/first_seat_13) from every status, and the
    end-of-game columns (flawless/exact13/tiebreak/big-game wins, heads-up
    losses, snipe/overtake wins, graveyard/halloween games, win-streaks) from
    finished games.

    Idempotent: recomputes each player's all-time totals and writes them
    absolutely, so it's safe to re-run regardless of what the live
    record_turn_achievements / record_game_results writes have accumulated. This
    is the authoritative source for these columns. Same split as the other
    backfills: an old finished game still carries its busts/score/player list, so
    the finished-game flags (flawless/exact13/tiebreak/big-game/heads-up-loss/
    snipe/overtake/graveyard/halloween/win-streaks) recompute fully from
    retained state — the three new win/loss feats are pure functions of the end
    state, so even pre-feature games recompute. Only the per-turn counters
    (cup_clears/rainbow_rolls/max_turn_rolls/stoplight_busts/first_turn_13/
    first_seat_13) weren't recorded before this feature shipped, so a
    pre-feature game contributes 0 to them and those columns populate from new
    play forward. The zero-brain streak columns (zero_brain_streak_current/
    _best) are deliberately NOT touched here at all: no retained per-turn data
    exists to replay a turn-by-turn streak, so the live fold
    (_record_turn_achievements_conn) is their only source, and a backfill
    absolute write could only erase them. Reads and writes in
    one lock-held transaction (see _lock_game_states) so it can't interleave with
    live play or another backfill. Returns the number of (team, user) rows
    updated."""
    with db.begin() as conn:
        games = _lock_game_states(conn, with_created_at=True)
        counts = _tally_achievements(games)
        streaks = _tally_streaks(games)
        keys = set(counts) | set(streaks)
        for team_id, user_id in keys:
            c = counts.get((team_id, user_id), {col: 0 for col in _ACHIEVEMENT_COUNTER_COLS})
            cur, best = streaks.get((team_id, user_id), (0, 0))
            conn.execute(
                text(
                    "INSERT INTO user_stats "
                    "(team_id, user_id, games, wins, brains, busts, best_turn, "
                    "cup_clears, rainbow_rolls, max_turn_rolls, stoplight_busts, "
                    "first_turn_13, first_seat_13, flawless_wins, "
                    "exact13_wins, tiebreak_wins, big_game_wins, graveyard_games, "
                    "halloween_games, heads_up_losses, snipe_wins, overtake_wins, "
                    "win_streak_current, win_streak_best) "
                    "VALUES (:team, :user, 0, 0, 0, 0, 0, :cup, :rainbow, :max_rolls, "
                    ":stoplight, :first_turn, :first_seat, "
                    ":flawless, :exact13, :tiebreak, :big, :graveyard, :halloween, "
                    ":heads_up, :snipe, :overtake, :cur, :best) "
                    "ON CONFLICT (team_id, user_id) DO UPDATE SET "
                    "cup_clears = :cup, rainbow_rolls = :rainbow, "
                    "max_turn_rolls = :max_rolls, stoplight_busts = :stoplight, "
                    "first_turn_13 = :first_turn, first_seat_13 = :first_seat, "
                    "flawless_wins = :flawless, "
                    "exact13_wins = :exact13, tiebreak_wins = :tiebreak, "
                    "big_game_wins = :big, graveyard_games = :graveyard, "
                    "halloween_games = :halloween, heads_up_losses = :heads_up, "
                    "snipe_wins = :snipe, overtake_wins = :overtake, "
                    "win_streak_current = :cur, win_streak_best = :best"
                ),
                {
                    "team": team_id, "user": user_id,
                    "cup": c["cup_clears"], "rainbow": c["rainbow_rolls"],
                    "max_rolls": c["max_turn_rolls"],
                    "stoplight": c["stoplight_busts"],
                    "first_turn": c["first_turn_13"],
                    "first_seat": c["first_seat_13"],
                    "flawless": c["flawless_wins"],
                    "exact13": c["exact13_wins"], "tiebreak": c["tiebreak_wins"],
                    "big": c["big_game_wins"], "graveyard": c["graveyard_games"],
                    "halloween": c["halloween_games"],
                    "heads_up": c["heads_up_losses"], "snipe": c["snipe_wins"],
                    "overtake": c["overtake_wins"],
                    "cur": cur, "best": best,
                },
            )
    return len(keys)


# Fixed key for the boot-time seed advisory lock. Any constant works — it only
# needs to be stable and distinct from the per-team result lock (which is keyed
# by hashtextextended(team, 0), a different key space is unnecessary but the
# collision odds are negligible and a spurious wait would just serialize two
# seeders, which is the intent anyway).
_SEED_LOCK_KEY = 0x5EED  # "SEED"

# app_meta marker set once the boot seed has completed a full scan, so later
# boots skip the whole user_stats scan instead of re-running it every time (k3
# v5 minor). Checked and written INSIDE the seed advisory lock so it's a
# serialized, crash-safe latch: a seeder that dies before setting it leaves it
# unset, and the next boot re-seeds.
_SEED_DONE_KEY = "earned_achievements_seeded"


def seed_earned_achievements(db):
    """Silently seed each player's already-earned badges into user_achievements
    — seed ONLY, no prune, no DMs — so the very first live play after this app
    version boots doesn't flood veterans with unlock notices for badges their
    existing stats already qualify for (Codex v5 P2).

    On the initial 1.5-style rollout user_achievements is empty, but the web
    process serves the live claim path immediately; without this, a veteran who
    busts/banks/finishes before the operator runs `python -m zombiedice.backfill`
    would have _claim_achievements_conn take ownership of every historical badge
    at once and DM/enqueue them all. Running this from init_db (before the app
    serves any request) claims those already-earned badges silently up front, so
    only genuinely new unlocks notify. Seeded rows carry the claim_seq 0 sentinel
    so they're never presented as a freshly-ordered "latest" (see
    _insert_achievement_claims_conn / _latest_earned).

    Idempotent: a badge already persisted is an ON CONFLICT DO NOTHING no-op, so
    later boots are cheap and re-running is safe. Guarded by a session-level
    advisory lock on a fixed key so concurrent gunicorn workers/replicas booting
    together don't all seed at once. Every caller takes the SAME lock in BLOCKING
    mode, so they serialize: the first holder seeds while the rest wait, and a
    loser does NOT become ready mid-seed — that would let it serve a veteran's
    result before the seeder reached that veteran's row and reproduce the very
    DM flood this prevents (Codex v6 P2). Once a waiter finally acquires the
    lock, the prior holder has finished, so the waiter's own scan finds every
    badge already claimed and no-ops out cheaply (ON CONFLICT DO NOTHING). This
    also self-heals a crash: if the first holder dies mid-seed its session ends,
    Postgres frees the lock, and the next waiter's scan completes the remainder —
    no boot becomes ready on a partial seed, and none can hang forever on a dead
    seeder. (pg_try_advisory_lock is attempted first only to skip the redundant
    round-trip when the lock is free.)

    Skips the whole scan once a durable app_meta marker records that a full seed
    already completed, so steady-state boots don't re-scan every user_stats row
    every time (k3 v5 minor). The marker is checked and written INSIDE the seed
    advisory lock, so it's a serialized, crash-safe latch: a seeder that dies
    before writing it leaves it unset and the next boot re-seeds.

    Does NOT prune false claims — that's the backfill's
    reconcile_earned_achievements job (seed + prune); this boot path only seeds,
    to stay a fast, safe, notification-suppressing step. Returns the number of
    (team, user) rows this call seeded (0 when a prior holder already did, or
    when the marker shows seeding is already complete)."""
    with db.connect() as conn:
        got = conn.execute(
            text("SELECT pg_try_advisory_lock(:k)"), {"k": _SEED_LOCK_KEY}
        ).scalar_one()
        if not got:
            # A concurrent worker holds the seed lock. Block until it finishes
            # rather than becoming ready mid-seed; the acquire returns only once
            # the prior holder releases (or its session dies and Postgres frees
            # the lock). Below we then check the marker: normally the prior
            # holder set it and we skip, but if it crashed mid-seed the marker is
            # unset and we complete the remainder — so we never serve on a
            # partial seed.
            conn.execute(
                text("SELECT pg_advisory_lock(:k)"), {"k": _SEED_LOCK_KEY}
            )
        try:
            done = conn.execute(
                text("SELECT 1 FROM app_meta WHERE key = :k"),
                {"k": _SEED_DONE_KEY},
            ).first()
            if done is not None:
                return 0  # a prior boot already completed a full seed
            users = conn.execute(
                text("SELECT team_id, user_id FROM user_stats "
                     "ORDER BY team_id, user_id")
            ).all()
            seeded = 0
            for team_id, user_id in users:
                # Each user in its own committed transaction, matching the live
                # claim path's user_stats -> user_achievements lock order (via
                # _insert_achievement_claims_conn's ON CONFLICT), so a live claim
                # racing this boot seed can't deadlock.
                with db.begin() as txn:
                    row = txn.execute(
                        text(
                            f"SELECT {', '.join(_USER_STATS_COLS)} FROM user_stats "
                            "WHERE team_id = :t AND user_id = :u"
                        ),
                        {"t": team_id, "u": user_id},
                    ).first()
                    stats = dict(zip(_USER_STATS_COLS, row)) if row else {}
                    earned = {
                        item["key"]
                        for item in achievements.evaluate(stats)
                        if item["earned"]
                    }
                    if not earned:
                        continue
                    inserted = _insert_achievement_claims_conn(
                        txn, team_id, user_id, earned, seed=True
                    )
                    if inserted:
                        seeded += 1
            # Full scan completed: latch the marker so later boots skip it. Only
            # reached if the loop didn't raise, so a crash mid-seed leaves it
            # unset and the next boot re-seeds.
            with db.begin() as txn:
                txn.execute(
                    text(
                        "INSERT INTO app_meta (key, value) VALUES (:k, 'true') "
                        "ON CONFLICT (key) DO NOTHING"
                    ),
                    {"k": _SEED_DONE_KEY},
                )
            return seeded
        finally:
            conn.execute(
                text("SELECT pg_advisory_unlock(:k)"), {"k": _SEED_LOCK_KEY}
            )


def reconcile_earned_achievements(db):
    """Reconcile user_achievements against each player's authoritative stats:
    seed the badges they've earned but don't yet have persisted, AND prune the
    monotonic false claims a transient double-count may have persisted before
    the fix. Run LAST in backfill.main() — after the bust/luck/achievement
    passes have written every absolute counter — so evaluate sees the final row.

    Seeding keeps the original purpose (the first live play after a backfill
    doesn't DM a flood of already-earned badges; silent, idempotent). Pruning is
    the self-heal: a persisted key whose absolute counter no longer clears the
    bar and isn't reversible was a double-count artifact (e.g. a Shotgun Magnet
    off a single win before the atomic fold shipped) and is deleted — directly
    answering "rerunning the backfill cannot repair an incorrect persisted
    claim." Reversible luck badges stay sticky and unknown/retired keys are
    untouched (see achievements.reconcile_claims).

    Per-user short transaction, reading stats fresh and FOR UPDATE inside the
    reconcile transaction. That FOR UPDATE is the safety linchpin: it serializes
    reconcile against each live _claim_achievements_conn (which locks the same
    user_stats row FOR UPDATE) using the SAME user_stats -> user_achievements
    lock order as the live path, so no games lock is needed and there's no
    deadlock. A genuine live monotonic unlock is reflected in retained game
    state (finished games are never deleted), so it IS authoritatively earned
    and never pruned; if reconcile commits before a live claim it read
    pre-increment stats, so any artifact it deletes was never earned by that
    value and the live claim re-inserts its legitimate key afterward. Runs last
    in main() so no concurrent backfill exists. Returns the number of (team,
    user) rows changed (seeded and/or pruned)."""
    reconciled = 0
    with db.connect() as conn:
        users = conn.execute(
            text("SELECT team_id, user_id FROM user_stats ORDER BY team_id, user_id")
        ).all()
    for team_id, user_id in users:
        with db.begin() as conn:
            row = conn.execute(
                text(
                    f"SELECT {', '.join(_USER_STATS_COLS)} FROM user_stats "
                    "WHERE team_id = :t AND user_id = :u FOR UPDATE"
                ),
                {"t": team_id, "u": user_id},
            ).first()
            stats = dict(zip(_USER_STATS_COLS, row)) if row else {}
            persisted = {
                r[0]
                for r in conn.execute(
                    text(
                        "SELECT key FROM user_achievements "
                        "WHERE team_id = :t AND user_id = :u"
                    ),
                    {"t": team_id, "u": user_id},
                ).all()
            }
            to_insert, to_delete = achievements.reconcile_claims(stats, persisted)
            if to_insert:
                # Silent seed (no notification_destination): reconcile never DMs.
                # seed=True stamps the 0 sentinel so these already-earned badges
                # aren't presented as a freshly-ordered "latest" unlock (P3).
                _insert_achievement_claims_conn(
                    conn, team_id, user_id, to_insert, seed=True
                )
            if to_delete:
                conn.execute(
                    text(
                        "DELETE FROM user_achievements WHERE team_id = :t "
                        "AND user_id = :u AND key = ANY(:keys)"
                    ),
                    {"t": team_id, "u": user_id, "keys": list(to_delete)},
                )
            if to_insert or to_delete:
                reconciled += 1
    return reconciled


# ---------- Mattermost server registrations ----------


def _mm_server_row(row):
    return {
        "id": row[0],
        "host": row[1],
        "base_url": row[2],
        "command_token": row[3],
        "bot_token": row[4],
        "bot_user_id": row[5],
        "callback_secret": row[6],
    }


_MM_SERVER_COLS = (
    "id, host, base_url, command_token, bot_token, bot_user_id, callback_secret"
)


def upsert_mm_server(db, host, base_url, command_token, bot_token, bot_user_id,
                     callback_secret):
    """Register (or re-register) a Mattermost server keyed by host.

    On re-registration the existing callback_secret is kept — rotating it
    would invalidate the buttons of every live game on that server. Returns
    the stored row (with the effective secret)."""
    with db.begin() as conn:
        row = conn.execute(
            text(
                "INSERT INTO mm_servers "
                "(host, base_url, command_token, bot_token, bot_user_id, callback_secret) "
                "VALUES (:host, :base_url, :command_token, :bot_token, :bot_user_id, "
                ":callback_secret) "
                "ON CONFLICT (host) DO UPDATE SET "
                "base_url = EXCLUDED.base_url, "
                "command_token = EXCLUDED.command_token, "
                "bot_token = EXCLUDED.bot_token, "
                "bot_user_id = EXCLUDED.bot_user_id, "
                "updated_at = now() "
                f"RETURNING {_MM_SERVER_COLS}"
            ),
            {
                "host": host,
                "base_url": base_url,
                "command_token": command_token,
                "bot_token": bot_token,
                "bot_user_id": bot_user_id,
                "callback_secret": callback_secret,
            },
        ).first()
    return _mm_server_row(row)


def get_mm_server_by_command_token(db, command_token):
    with db.connect() as conn:
        row = conn.execute(
            text(
                f"SELECT {_MM_SERVER_COLS} FROM mm_servers "
                "WHERE command_token = :token"
            ),
            {"token": command_token},
        ).first()
    return _mm_server_row(row) if row else None


def get_mm_server_by_id(db, server_id):
    with db.connect() as conn:
        row = conn.execute(
            text(f"SELECT {_MM_SERVER_COLS} FROM mm_servers WHERE id = :id"),
            {"id": server_id},
        ).first()
    return _mm_server_row(row) if row else None
