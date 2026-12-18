"""DB-gated integration tests — only run when DATABASE_URL points at a real
Postgres. They cover behaviors FakeStore cannot model: the per-row
DEFAULT nextval claim_seq (distinct stamps within one multi-row INSERT), the
idempotent claim_seq migration, and the atomic-fold-vs-backfill interleave.

Skipped entirely without DATABASE_URL (unit CI has no Postgres); run them
locally against a throwaway database, e.g.

    DATABASE_URL=postgresql://localhost/zd_test \\
        uv run pytest tests/test_store_db.py -q
"""

import json
import os
import threading
import time

import pytest
from sqlalchemy import text

from zombiedice import store

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="requires a real Postgres (set DATABASE_URL)",
)

TEAM = "T_db_test"


@pytest.fixture
def db():
    engine = store.make_engine()
    store.init_db(engine)
    _wipe(engine)
    yield engine
    _wipe(engine)


def _wipe(engine):
    with engine.begin() as conn:
        conn.execute(
            text("DELETE FROM user_achievements WHERE team_id = :t"), {"t": TEAM}
        )
        conn.execute(
            text("DELETE FROM user_stats WHERE team_id = :t"), {"t": TEAM}
        )
        conn.execute(text("DELETE FROM games WHERE team_id = :t"), {"t": TEAM})
        # Clear the boot-seed completed marker so each test's explicit
        # seed_earned_achievements call runs a real scan (init_db, run per test,
        # would otherwise latch it).
        conn.execute(
            text("DELETE FROM app_meta WHERE key = :k"),
            {"k": store._SEED_DONE_KEY},
        )


def test_claim_seq_distinct_within_one_claim(db):
    # One multi-key claim_achievements call emits a single multi-row INSERT;
    # Postgres evaluates the per-row DEFAULT nextval once per row, so each key
    # gets a distinct, increasing claim_seq — the same-statement tie FakeStore
    # can't reproduce. max() must then pick exactly one deterministically.
    store.claim_achievements(db, TEAM, "alice", {"first_blood", "shambler", "ghoul"})
    earned = store.earned_achievements(db, TEAM, "alice")
    assert set(earned) == {"first_blood", "shambler", "ghoul"}
    seqs = sorted(earned.values())
    assert len(set(seqs)) == 3, "claim_seq must be distinct per row"
    # max() resolves to a single key (no None comparison, no tie)
    latest = max(earned, key=earned.get)
    assert earned[latest] == max(earned.values())


def test_claim_seq_ordering_across_txns(db):
    # Separate claim transactions stamp strictly increasing values; the later
    # claim is the latest.
    store.claim_achievements(db, TEAM, "bob", {"first_blood"})
    store.claim_achievements(db, TEAM, "bob", {"shambler"})
    earned = store.earned_achievements(db, TEAM, "bob")
    assert earned["shambler"] > earned["first_blood"]
    assert max(earned, key=earned.get) == "shambler"


def test_claim_seq_migration_backfills_null_rows(db):
    # Pre-seed rows with NULL claim_seq (as they'd exist before the migration),
    # out of earned_at order, then re-run init_db and assert the migration
    # populated every row in earned_at order and advanced the sequence past the
    # max.
    with db.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO user_achievements "
                "(team_id, user_id, key, earned_at, claim_seq) VALUES "
                "(:t, 'carol', 'ghoul', '2024-01-03 00:00+00', NULL), "
                "(:t, 'carol', 'first_blood', '2024-01-01 00:00+00', NULL), "
                "(:t, 'carol', 'shambler', '2024-01-02 00:00+00', NULL)"
            ),
            {"t": TEAM},
        )
    store.init_db(db)  # runs the idempotent migration
    earned = store.earned_achievements(db, TEAM, "carol")
    assert all(v > 0 for v in earned.values()), "no row left with NULL/0 claim_seq"
    # earned_at order is first_blood < shambler < ghoul
    assert earned["first_blood"] < earned["shambler"] < earned["ghoul"]
    # the sequence advanced past the max assigned value, so a new claim outranks
    store.claim_achievements(db, TEAM, "carol", {"revenant"})
    after = store.earned_achievements(db, TEAM, "carol")
    assert after["revenant"] > max(earned.values())


def _insert_finished_game_with_busts(db, user_id, busts):
    """A finished game whose retained JSONB carries `busts` for user_id, so
    backfill_busts computes that as the absolute all-time total."""
    state = {
        "team_id": TEAM,
        "status": "finished",
        "players": [{"id": user_id, "busts": busts, "first_roll_busts": 0,
                     "brains_dropped": 0}],
    }
    with db.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO games (team_id, channel_id, status, state) "
                "VALUES (:t, 'C_db', 'finished', :s)"
            ),
            {"t": TEAM, "s": json.dumps(state)},
        )


def test_cancel_team_games_rewrites_lobby_json(db):
    # cancel_team_games flips a lobby game with a single column-only-looking
    # UPDATE, but must also rewrite state->>'status' via jsonb_set — otherwise
    # the row is left split-brained (column 'cancelled', JSON still 'lobby')
    # and locked_game, which reads state['status'], would disagree with the
    # column. FakeStore models the row as one dict and can't catch this, so the
    # assertion belongs here against real Postgres/JSONB.
    state = {"team_id": TEAM, "channel_id": "C_db", "status": "lobby",
             "players": [{"id": "eve"}]}
    with db.begin() as conn:
        gid = conn.execute(
            text(
                "INSERT INTO games (team_id, channel_id, status, state) "
                "VALUES (:t, 'C_db', 'lobby', :s) RETURNING id"
            ),
            {"t": TEAM, "s": json.dumps(state)},
        ).scalar_one()

    store.cancel_team_games(db, TEAM)

    with db.connect() as conn:
        column_status, json_status = conn.execute(
            text("SELECT status, state->>'status' FROM games WHERE id = :id"),
            {"id": gid},
        ).one()
    assert column_status == "cancelled"
    assert json_status == "cancelled", "lobby JSON status left stale (split-brain)"


def test_started_at_uses_statement_time_not_transaction_start(db):
    # P3-b: started_at is stamped with clock_timestamp() (the wall clock at the
    # moment the exit UPDATE runs), NOT now() (fixed at transaction START, before
    # the LOCK TABLE / FOR UPDATE waits). Otherwise a lobby->active transition
    # that began just before a time-badge boundary but only committed after a
    # lock wait would record the pre-boundary side and misaward Graveyard Shift /
    # Thriller Night. We can't force a real lock wait deterministically, so we
    # hold the turn transaction open across a sleep and prove started_at reflects
    # the later statement time. All timestamps are DB-side, so there's no
    # host/DB clock skew.
    state = {"team_id": TEAM, "channel_id": "C_clk", "status": "lobby",
             "players": [{"id": "zoe"}]}
    with db.begin() as conn:
        gid = conn.execute(
            text(
                "INSERT INTO games (team_id, channel_id, status, state) "
                "VALUES (:t, 'C_clk', 'lobby', :s) RETURNING id"
            ),
            {"t": TEAM, "s": json.dumps(state)},
        ).scalar_one()
        t_before = conn.execute(text("SELECT clock_timestamp()")).scalar_one()

    sleep_s = 1.0
    with store.locked_game(db, gid) as (s, tx):
        s["status"] = "active"      # lobby -> active fires the started_at stamp
        time.sleep(sleep_s)         # transaction started ~t_before; now() is frozen there

    with db.connect() as conn:
        started_at = conn.execute(
            text("SELECT started_at FROM games WHERE id = :id"), {"id": gid}
        ).scalar_one()
    # With now() (txn-start), started_at ≈ t_before, so the delta is ~0. With
    # clock_timestamp() it's ≈ t_before + sleep. Half the sleep is a robust bar.
    delta = (started_at - t_before).total_seconds()
    assert delta >= sleep_s / 2, (
        f"started_at looks like transaction-start time, not statement time "
        f"(delta={delta:.3f}s, expected >= {sleep_s / 2:.3f}s)"
    )


def test_atomic_fold_vs_backfill_never_deadlocks_or_double_counts(db):
    # P2b linchpin: a live turn fold (locked_game holds the games ROW EXCLUSIVE
    # table lock, writes user_stats via tx.record_bust, then UPDATEs games on
    # exit) interleaved with backfill_busts (SHARE ROW EXCLUSIVE table lock,
    # absolute user_stats write) must (a) never deadlock and (b) never leave a
    # double-counted total. The two table-lock modes conflict, so the fold and
    # the backfill are mutually exclusive: the fold either fully precedes the
    # backfill's absolute write (which then overwrites to the true total) or
    # fully follows it (the increment lands on the true base). Without the
    # start-of-lock LOCK TABLE this deadlocks — the regression this guards.
    user = "dave"
    # Retained history says dave has 1 all-time bust (the game's JSONB). The
    # live fold represents that same bust's live mirror write.
    _insert_finished_game_with_busts(db, user, 1)

    # Fetch the real game id (SERIAL may not start at 1 across test runs).
    with db.connect() as conn:
        gid = conn.execute(
            text("SELECT id FROM games WHERE team_id = :t ORDER BY id LIMIT 1"),
            {"t": TEAM},
        ).scalar_one()

    hold = threading.Event()
    release = threading.Event()
    errors = []

    def turn():
        try:
            with store.locked_game(db, gid) as (state, tx):
                tx.record_bust(TEAM, user, None, False, 0)
                hold.set()  # fold done; signal the backfill to race us
                release.wait(timeout=5)  # hold the turn open across the race
        except Exception as e:  # noqa: BLE001 - record any deadlock/error
            errors.append(("turn", type(e).__name__, str(e)[:200]))

    def backfill():
        try:
            hold.wait(timeout=5)  # start only after the turn has folded
            time.sleep(0.2)       # ensure we're mid-turn, before its exit UPDATE
            store.backfill_busts(db)
        except Exception as e:  # noqa: BLE001
            errors.append(("backfill", type(e).__name__, str(e)[:200]))
        finally:
            release.set()  # let the turn commit whether we blocked or not

    t1 = threading.Thread(target=turn)
    t2 = threading.Thread(target=backfill)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert not errors, f"unexpected error / deadlock: {errors}"
    # A consistent, non-doubled total. backfill_busts writes the absolute 1 from
    # retained state; the live fold's +1 mirror either was absorbed (final 1) or
    # applied after (final 2) — never 3 (a double-count) and never a deadlock.
    final = store.user_stats(db, TEAM, user)["busts"]
    assert final in (1, 2), f"double-count or corruption: busts={final}"


def test_concurrent_game_endings_do_not_deadlock(db):
    # P2: two same-team games ending at once, sharing a player. Each game-ending
    # turn takes the team result advisory lock UP FRONT (tx.lock_team_results),
    # BEFORE the actor's per-user stat folds — restoring the advisory->stat-rows
    # acquisition order for every game-over transaction. Each thread's result
    # fold also touches the OTHER thread's actor row, so pre-fix the two invert
    # lock order and deadlock: thread A holds row user_a (its record_bust) plus
    # the advisory (taken only inside the result fold) and wants user_b, while
    # thread B holds row user_b and wants the advisory. Taking the advisory lock
    # first makes the second thread block on IT alone (holding no stat rows), so
    # they serialize instead of deadlocking.
    U_A, U_B = "user_a", "user_b"
    # Each result folds BOTH players, so each thread's fold reaches into the
    # other thread's actor row — the cross-contention the advisory lock must
    # serialize.
    players = [
        {"id": U_A, "brains_banked": 13, "best_turn": 13, "busts": 0, "score": 13},
        {"id": U_B, "brains_banked": 5, "best_turn": 5, "busts": 1, "score": 5},
    ]

    with db.begin() as conn:
        gid_a, gid_b = (
            conn.execute(
                text(
                    "INSERT INTO games (team_id, channel_id, status, state) "
                    "VALUES (:t, :c, 'active', :s) RETURNING id"
                ),
                {
                    "t": TEAM, "c": chan,
                    "s": json.dumps({
                        "team_id": TEAM, "channel_id": chan,
                        "status": "active", "players": players,
                    }),
                },
            ).scalar_one()
            for chan in ("C_end_a", "C_end_b")
        )

    a_holds = threading.Event()
    errors = []

    def end_game(gid, actor, winner, wait_before=None):
        try:
            if wait_before is not None:
                # B starts only once A holds the advisory lock + its own actor
                # row, so A deterministically wins the advisory race and B has
                # to contend for it.
                wait_before.wait(timeout=5)
            with store.locked_game(db, gid) as (state, tx):
                tx.lock_team_results(TEAM)  # advisory FIRST (the fix)
                tx.record_bust(TEAM, actor, None, False, 0)  # this actor's row
                if wait_before is None:
                    a_holds.set()      # A holds advisory + its actor row
                    time.sleep(0.5)    # keep the tx open so B contends
                tx.record_game_results(TEAM, players, winner, game_id=gid)
        except Exception as e:  # noqa: BLE001 - capture any deadlock/error
            errors.append((actor, type(e).__name__, str(e)[:200]))

    t1 = threading.Thread(target=end_game, args=(gid_a, U_A, U_A))
    t2 = threading.Thread(target=end_game, args=(gid_b, U_B, U_B, a_holds))
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)

    assert not t1.is_alive() and not t2.is_alive(), "a thread hung (lock wait)"
    # Pre-fix, one thread surfaces "deadlock detected"; the fix serializes on the
    # advisory lock, so both folds complete cleanly.
    assert not errors, f"unexpected error / deadlock: {errors}"
    with db.connect() as conn:
        seqs = conn.execute(
            text("SELECT result_seq FROM games WHERE team_id = :t ORDER BY id"),
            {"t": TEAM},
        ).all()
    assert all(r[0] is not None for r in seqs), "a result fold didn't commit"


def test_reconcile_earned_achievements_seeds_and_prunes(db):
    # reconcile_earned_achievements seeds authoritatively-earned badges, prunes
    # monotonic false claims a transient double-count may have persisted, and
    # leaves reversible luck badges and retired/unknown keys untouched.
    user = "frank"
    # games=10, wins=1 authoritatively earns patient_zero, shambler, first_blood
    # (games>=1, games>=10, wins>=1). busts=0 does NOT earn shotgun_magnet
    # (needs 100), and the luck columns stay 0 so born_under_a_lucky_star is NOT
    # value-earned — it must survive only because it's reversible + persisted.
    with db.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO user_stats (team_id, user_id, games, wins) "
                "VALUES (:t, :u, 10, 1)"
            ),
            {"t": TEAM, "u": user},
        )
    # Pre-persist a stale monotonic claim (no supporting busts), a reversible
    # luck badge (below the current bar), and a retired/unknown key.
    store.claim_achievements(
        db, TEAM, user,
        {"shotgun_magnet", "born_under_a_lucky_star", "_retired_x"},
    )

    store.reconcile_earned_achievements(db)

    earned = set(store.earned_achievements(db, TEAM, user))
    # Authoritative badges were seeded.
    assert {"patient_zero", "shambler", "first_blood"} <= earned
    # The monotonic false claim (busts=0, needs 100) was pruned.
    assert "shotgun_magnet" not in earned
    # The reversible luck badge stays sticky; the retired key is left alone.
    assert "born_under_a_lucky_star" in earned
    assert "_retired_x" in earned


def test_seed_earned_achievements_seeds_silently_with_zero_seq(db):
    # P2/P3: seed_earned_achievements claims a veteran's already-earned badges
    # up front (so live play doesn't DM them) and stamps them with the claim_seq
    # 0 sentinel (so they aren't presented as a freshly-ordered "latest").
    user = "grace"
    with db.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO user_stats (team_id, user_id, games, wins, brains) "
                "VALUES (:t, :u, 10, 1, 100)"
            ),
            {"t": TEAM, "u": user},
        )

    seeded = store.seed_earned_achievements(db)
    assert seeded >= 1

    earned = store.earned_achievements(db, TEAM, user)
    # games>=10 -> patient_zero + shambler; wins>=1 -> first_blood;
    # brains>=13/100 -> bakers_dozen + re_your_brains.
    assert {"patient_zero", "shambler", "first_blood",
            "bakers_dozen", "re_your_brains"} <= set(earned)
    # Every seeded row carries the 0 sentinel — no synthetic "latest" order.
    assert all(v == 0 for v in earned.values()), earned

    # Idempotent: a second run seeds nothing new and doesn't change the rows.
    assert store.seed_earned_achievements(db) == 0
    assert store.earned_achievements(db, TEAM, user) == earned


def test_seed_then_live_claim_gets_real_seq_and_wins_latest(db):
    # A genuine live unlock AFTER seeding gets a real (nonzero) claim_seq, so it
    # outranks the 0-seq seeded badges as "latest" — the seed doesn't poison the
    # ordering of real unlocks.
    user = "heidi"
    with db.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO user_stats (team_id, user_id, games, wins) "
                "VALUES (:t, :u, 10, 0)"
            ),
            {"t": TEAM, "u": user},
        )
    store.seed_earned_achievements(db)  # seeds patient_zero + shambler at seq 0
    seeded = store.earned_achievements(db, TEAM, user)
    assert seeded and all(v == 0 for v in seeded.values())

    # A real live claim (e.g. first win crosses First Blood) stamps a real seq.
    store.claim_achievements(db, TEAM, user, {"first_blood"})
    earned = store.earned_achievements(db, TEAM, user)
    assert earned["first_blood"] > 0
    # The real unlock is the unique max, so it's the true "latest".
    assert max(earned, key=earned.get) == "first_blood"


def test_seed_marker_skips_the_scan_on_later_boots(db):
    # k3 v5 minor: once a full seed completes it latches an app_meta marker, so
    # later boots skip the whole user_stats scan instead of re-running it. Prove
    # a user_stats row added AFTER the marker is set is NOT seeded by a second
    # call (the scan was skipped), while a marker reset re-enables seeding.
    with db.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO user_stats (team_id, user_id, games) "
                "VALUES (:t, 'kal', 10)"
            ),
            {"t": TEAM},
        )
    assert store.seed_earned_achievements(db) >= 1  # seeds kal, sets marker
    with db.connect() as conn:
        marked = conn.execute(
            text("SELECT value FROM app_meta WHERE key = :k"),
            {"k": store._SEED_DONE_KEY},
        ).scalar_one()
    assert marked == "true"

    # A newly-arriving veteran row after the marker is set is NOT seeded — the
    # scan is skipped. (In production such a player is a live participant whose
    # own claims fire normally; this only proves the boot scan is elided.)
    with db.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO user_stats (team_id, user_id, games) "
                "VALUES (:t, 'lena', 10)"
            ),
            {"t": TEAM},
        )
    assert store.seed_earned_achievements(db) == 0  # marker => scan skipped
    assert store.earned_achievements(db, TEAM, "lena") == {}

    # Clearing the marker (as _wipe does between tests) re-enables the scan.
    with db.begin() as conn:
        conn.execute(
            text("DELETE FROM app_meta WHERE key = :k"),
            {"k": store._SEED_DONE_KEY},
        )
    assert store.seed_earned_achievements(db) >= 1
    assert "shambler" in store.earned_achievements(db, TEAM, "lena")


def test_seed_waits_for_a_concurrent_seeder_instead_of_returning_early(db):
    # P2 (v6): a startup worker that loses the seed advisory lock must NOT return
    # ready immediately — it would serve a veteran's result mid-seed and
    # reproduce the DM flood. It must block until the seeder releases. We hold
    # the seed lock on one connection (simulating a winner mid-seed) and assert a
    # concurrent seed_earned_achievements call is still blocked, then completes
    # only once we release — and seeds the veteran.
    user = "ivan"
    with db.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO user_stats (team_id, user_id, games, wins) "
                "VALUES (:t, :u, 10, 1)"
            ),
            {"t": TEAM, "u": user},
        )

    holder = db.connect()
    holder.execute(
        text("SELECT pg_advisory_lock(:k)"), {"k": store._SEED_LOCK_KEY}
    )
    done = threading.Event()
    result = {}

    def waiter():
        try:
            result["seeded"] = store.seed_earned_achievements(db)
        except Exception as e:  # noqa: BLE001
            result["error"] = (type(e).__name__, str(e)[:200])
        finally:
            done.set()

    t = threading.Thread(target=waiter)
    t.start()
    try:
        # While we hold the lock, the waiter must be blocked (not ready).
        assert not done.wait(timeout=1.0), "seed returned before the seeder finished"
        # Nothing seeded yet — the waiter hasn't run its scan.
        assert store.earned_achievements(db, TEAM, user) == {}
    finally:
        holder.execute(
            text("SELECT pg_advisory_unlock(:k)"), {"k": store._SEED_LOCK_KEY}
        )
        holder.close()

    # Once released, the waiter acquires the lock, runs its (idempotent) scan,
    # and seeds the veteran's already-earned badges.
    assert done.wait(timeout=10), "waiter never completed after release"
    t.join(timeout=5)
    assert "error" not in result, result
    earned = store.earned_achievements(db, TEAM, user)
    assert {"patient_zero", "shambler", "first_blood"} <= set(earned)
    assert all(v == 0 for v in earned.values())


def _mm_dest(user_id):
    return {"platform": "mattermost", "server_id": 1, "recipient_id": user_id}


def test_backfill_gate_suppresses_live_claim_notifications(db):
    # Codex v7 #1: while the operator backfill holds the notify gate, a live claim
    # OWNS the badge but announces nothing — no Mattermost outbox row, and an
    # empty "newly" so the Slack path stays silent too. Once the gate lifts, a
    # fresh claim announces normally. The gate is probed contention-free (SHARE
    # try-lock), so the live claim never blocks on the backfill.
    user = "judy"
    # A stat row that authoritatively earns shotgun_magnet (busts>=100), as if the
    # backfill had just reconstructed it upward from history. The outbox has no
    # team scoping, so clear any stale rows for this recipient up front to keep
    # the count assertions robust across re-runs.
    with db.begin() as conn:
        conn.execute(
            text("DELETE FROM achievement_notifications WHERE recipient_id = :u"),
            {"u": user},
        )
        conn.execute(
            text(
                "INSERT INTO user_stats (team_id, user_id, busts) "
                "VALUES (:t, :u, 100)"
            ),
            {"t": TEAM, "u": user},
        )

    # Live claim WHILE the gate is held.
    with store.backfill_notify_gate(db):
        with db.begin() as conn:
            newly = store._claim_achievements_conn(conn, TEAM, user, _mm_dest(user))
        assert newly == set(), "gate must suppress the announced key set"
        # The badge is still OWNED (claim row written), so it won't re-announce.
        owned = store.earned_achievements(db, TEAM, user)
        assert "shotgun_magnet" in owned
        # No Mattermost outbox row was enqueued.
        assert conn_count_outbox(db, user) == 0, "gate must suppress the enqueue"

    # Gate released: a genuinely new claim now announces. Give the user another
    # earnable-but-unclaimed badge by bumping a fresh counter.
    with db.begin() as conn:
        conn.execute(
            text("UPDATE user_stats SET games = 1 WHERE team_id = :t AND user_id = :u"),
            {"t": TEAM, "u": user},
        )
        newly = store._claim_achievements_conn(conn, TEAM, user, _mm_dest(user))
    assert "patient_zero" in newly, "post-gate claim must announce normally"
    assert conn_count_outbox(db, user) >= 1, "post-gate claim must enqueue"


def conn_count_outbox(db, user_id):
    with db.connect() as conn:
        return conn.execute(
            text(
                "SELECT count(*) FROM achievement_notifications "
                "WHERE recipient_id = :u"
            ),
            {"u": user_id},
        ).scalar_one()
