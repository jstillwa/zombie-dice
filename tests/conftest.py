"""Shared fakes: an in-memory store monkeypatched over zombiedice.store so
service- and route-level tests run the real game flow with no Postgres."""

import copy
import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from zombiedice import store as store_mod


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


class ScriptedRng:
    def __init__(self, values):
        self.values = list(values)

    def random(self):
        return self.values.pop(0)


class _FakeTurnTx:
    """The turn-transaction handle FakeStore.locked_game yields, mirroring
    store._TurnTx: each method routes to the matching in-memory record_* fold,
    so the service's fold-inside-the-lock code path is exercised identically for
    the real and fake store (the P2b parity contract)."""

    def __init__(self, store):
        self._store = store
        # Per-recipient (destination, keys) coalesced across an action's folds,
        # mirroring store._TurnTx: locked_game flushes ONE Mattermost job per
        # recipient at block exit rather than one per phase (Codex v7 #2).
        self._pending_notifications = {}

    def _accumulate(self, destination, keys):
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
        for destination, keys in self._pending_notifications.values():
            self._store._enqueue_notification(destination, keys)
        self._pending_notifications.clear()

    def lock_team_results(self, team_id):
        # FakeStore has no advisory lock, so this is a functional no-op — but it
        # routes through the store (like every other fold) so the service's
        # game-over code path is identical for both stores (the P2b parity
        # contract) AND a test can spy on the store method to assert the lock
        # fires BEFORE the first per-user fold (the ordering the real store's
        # advisory lock depends on to avoid the concurrent game-over deadlock).
        return self._store.lock_team_results(None, team_id)

    def record_bust(self, team_id, user_id, username, first_roll, brains_lost,
                    notification_destination=None):
        newly = self._store.record_bust(
            None, team_id, user_id, username, first_roll, brains_lost,
            notification_destination, enqueue=False,
        )
        self._accumulate(notification_destination, newly)
        return newly

    def record_luck(self, team_id, user_id, username, luck, best_odds=None,
                    best_odds_snapshot=None, notification_destination=None):
        newly = self._store.record_luck(
            None, team_id, user_id, username, luck, best_odds,
            best_odds_snapshot, notification_destination, enqueue=False,
        )
        self._accumulate(notification_destination, newly)
        return newly

    def record_turn_achievements(self, team_id, user_id, username, delta,
                                 notification_destination=None):
        newly = self._store.record_turn_achievements(
            None, team_id, user_id, username, delta, notification_destination,
            enqueue=False,
        )
        self._accumulate(notification_destination, newly)
        return newly

    def record_game_results(self, team_id, players, winner_id, usernames=None,
                            game=None, game_id=None,
                            notification_destinations=None):
        claimed = self._store.record_game_results(
            None, team_id, players, winner_id, usernames, game, game_id,
            notification_destinations, enqueue=False,
        )
        notification_destinations = notification_destinations or {}
        for recipient, keys in claimed.items():
            self._accumulate(notification_destinations.get(recipient), keys)
        return claimed


class FakeStore:
    def __init__(self):
        self.games = {}  # id -> state dict (mutated in place under "lock")
        self.next_id = 1
        self.next_result_seq = 1
        self.result_seq = {}  # game id -> authoritative result order
        self.ages = {}  # id -> hours idle
        self.now = datetime.now(timezone.utc)  # injectable clock for sweeper tests
        self.results = []  # (team, players, winner, usernames, game, game_id)
        self.busts = []  # (team, user, username, first_roll, brains_lost)
        self.luck = []  # (team, user, username, luck, best_odds, snapshot)
        self.turn_achievements = []  # (team, user, username, delta)
        self.stats = {}  # (team, user) -> stats dict
        self.earned = {}  # (team, user) -> {key: claim_seq}
        self._claim_seq = 0  # monotonic per-claim stamp, mirrors real claim_seq
        self.board = {}  # team -> rows
        self.shame = {}  # team -> wall-of-shame rows
        self.luck_board = {}  # team -> {'luckiest': [...], 'cursed': [...]}
        self.odds = {}  # team -> against-all-odds rows
        self.mm_servers = {}  # id -> row dict
        self.achievement_notifications = []
        self.next_notification_id = 1
        # Mirrors store's backfill notify-gate: when True, live claims own the
        # badge but announce nothing (no DM, no outbox row) — Codex v7 #1.
        self.backfill_notifications_suppressed = False

    # ---- games ----

    def create_game(self, db, state):
        for g in self.games.values():
            if (
                g["team_id"] == state["team_id"]
                and g["channel_id"] == state["channel_id"]
                and g["status"] in ("lobby", "active")
            ):
                return None
        game_id = self.next_id
        self.next_id += 1
        self.games[game_id] = copy.deepcopy(state)
        return game_id

    def get_open_game(self, db, team_id, channel_id):
        for game_id, g in self.games.items():
            if (
                g["team_id"] == team_id
                and g["channel_id"] == channel_id
                and g["status"] in ("lobby", "active")
            ):
                return (game_id, copy.deepcopy(g))
        return None

    def get_last_game(self, db, team_id, channel_id):
        for game_id, g in sorted(self.games.items(), reverse=True):
            if (
                g["team_id"] == team_id
                and g["channel_id"] == channel_id
                and g["status"] in ("finished", "cancelled")
            ):
                return (game_id, copy.deepcopy(g))
        return None

    @contextmanager
    def locked_game(self, db, game_id):
        """Mirrors the real locked_game: yields (state, tx) — the state dict and
        a _FakeTurnTx routing counter folds to the in-memory record_* methods,
        so service code is identical for the real and fake store (P2b). Only
        refreshes updated_at (modelled as ages -> 0) when the state actually
        changed, so rejected/no-op clicks don't reset the inactivity clock.

        The fold is synchronous here (no real transaction), so a claim and the
        state change land together within the block — the atomic-step contract
        the service relies on. Yields (None, None) when the game vanished."""
        g = self.games.get(game_id)
        if g is None:
            yield None, None
            return
        persisted_status = g["status"]
        before = json.dumps(g, sort_keys=True, default=str)
        tx = _FakeTurnTx(self)
        yield g, tx
        # Flush the action's coalesced Mattermost notices (one per recipient),
        # mirroring the real locked_game's atomic flush at block exit.
        tx.flush_notifications()
        if (
            persisted_status == "lobby"
            and g.get("status") == "active"
            and g.get("started_at") is None
        ):
            g["started_at"] = self.now.isoformat()
        after = json.dumps(g, sort_keys=True, default=str)
        if before != after:
            self.ages[game_id] = 0

    def lock_team_results(self, db, team_id):
        # No advisory lock in the fake — a functional no-op. Exists so
        # _FakeTurnTx.lock_team_results can route through the store like every
        # other fold, making it spyable: a test monkeypatches this to record the
        # call order and assert the lock fires before the first per-user fold on
        # a game-ending turn (the ordering the real advisory lock relies on).
        return None

    def stale_open_games(self, db, hours):
        return [
            (
                gid, g["team_id"], g["channel_id"], copy.deepcopy(g),
                self.now - timedelta(hours=self.ages.get(gid, 0)),
            )
            for gid, g in self.games.items()
            if g["status"] in ("lobby", "active") and self.ages.get(gid, 0) >= hours
        ]

    def revalidate_sweep_action(self, db, game_id, nudge_hours, cancel_hours,
                                lease_seconds):
        g = self.games.get(game_id)
        if g is None:
            return (None, None)
        if g["status"] not in ("lobby", "active"):
            return (None, g)
        idle = timedelta(hours=self.ages.get(game_id, 0))
        nudge_window = timedelta(hours=nudge_hours)
        if idle < nudge_window:
            return (None, g)  # a turn reset the clock since the snapshot
        if idle >= timedelta(hours=cancel_hours):
            self._fold_pending_luck(g)
            self._fold_pending_achievements(g)
            g["status"] = "cancelled"
            return ("cancel", g)
        last = _parse_iso(g.get("last_nudge_at"))
        if last is not None and (self.now - last) < nudge_window:
            return (None, g)  # already nudged this window
        lease_until = _parse_iso(g.get("nudge_lease_until"))
        if lease_until is not None and self.now < lease_until:
            return (None, g)  # another sweeper holds the lease
        g["nudge_lease_until"] = (
            self.now + timedelta(seconds=lease_seconds)
        ).isoformat()
        return ("nudge", g)  # lease claimed; sweeper finalizes after delivery

    def finalize_nudge(self, db, game_id):
        g = self.games.get(game_id)
        if g is not None:
            g["last_nudge_at"] = self.now.isoformat()
            g.pop("nudge_lease_until", None)

    def release_nudge(self, db, game_id):
        g = self.games.get(game_id)
        if g is not None:
            g.pop("nudge_lease_until", None)

    def game_age_hours(self, db, game_id):
        return float(self.ages.get(game_id, 0.0))

    def delete_game(self, db, game_id):
        self.games.pop(game_id, None)

    def cancel_team_games(self, db, team_id):
        # The fake models the games row as a single dict, so the column and the
        # JSON status are one and the same here — it CANNOT catch a real-store
        # split-brain where the lobby UPDATE flips the column but leaves
        # state->>'status' at 'lobby'. That divergence is asserted in the
        # DB-gated test_cancel_team_games_rewrites_lobby_json instead.
        for g in self.games.values():
            if g["team_id"] == team_id and g["status"] in ("lobby", "active"):
                if g["status"] == "active":
                    self._fold_pending_luck(g)
                    self._fold_pending_achievements(g)
                g["status"] = "cancelled"

    def _fold_pending_luck(self, g):
        """Mirror the real store: fold a terminating active game's pending turn
        luck onto the player and record it (see store._fold_pending_luck)."""
        from zombiedice import engine as eng

        pending = eng.fold_pending_turn_luck(g)
        if pending:
            user, delta = pending
            username = (g.get("usernames") or {}).get(user)
            self.record_luck(None, g["team_id"], user, username, delta)

    def _fold_pending_achievements(self, g):
        """Mirror the real store: fold a terminating active game's pending turn
        achievement counters onto the player and record them (see
        store._fold_pending_achievements)."""
        from zombiedice import engine as eng

        pending = eng.fold_pending_turn_achievements(g)
        if pending:
            user, delta = pending
            username = (g.get("usernames") or {}).get(user)
            self.record_turn_achievements(None, g["team_id"], user, username, delta)

    # ---- stats writes: append to the record lists (for existing assertions)
    # AND fold into self.stats, faithfully mirroring the real SQL upserts so the
    # service's post-write achievement claim sees the true post-write row. ----

    def _row(self, team_id, user_id):
        return self.stats.setdefault((team_id, user_id), {})

    def _enqueue_notification(self, destination, keys):
        """Append one coalesced Mattermost outbox row, mirroring
        store._enqueue_achievement_notification_conn."""
        if (
            not keys
            or not destination
            or destination.get("platform") != "mattermost"
        ):
            return
        self.achievement_notifications.append({
            "id": self.next_notification_id,
            "server_id": destination["server_id"],
            "recipient_id": destination["recipient_id"],
            "achievement_keys": sorted(keys),
            "attempt_count": 0,
            "available_at": self.now,
            "lease_until": None,
            "delivered_at": None,
            "last_error": None,
        })
        self.next_notification_id += 1

    def _claim_post_update(self, team_id, user_id, destination=None,
                           enqueue=True):
        from zombiedice import achievements

        stats = self.stats.get((team_id, user_id))
        if stats is None:
            return set()
        qualified = {
            item["key"]
            for item in achievements.evaluate(stats)
            if item["earned"]
        }
        newly = self.claim_achievements(None, team_id, user_id, qualified)
        # Mirror store._claim_achievements_conn: while a backfill holds the
        # notify gate, own the claim but announce nothing (Codex v7 #1).
        if self.backfill_notifications_suppressed:
            return set()
        if enqueue:
            self._enqueue_notification(destination, newly)
        return newly

    def record_game_results(self, db, team_id, players, winner_id, usernames=None,
                            game=None, game_id=None,
                            notification_destinations=None, enqueue=True):
        if game_id is not None and game_id in self.result_seq:
            return {}
        if game_id is not None:
            self.result_seq[game_id] = self.next_result_seq
            self.next_result_seq += 1
        self.results.append(
            (team_id, copy.deepcopy(players), winner_id, usernames, game, game_id)
        )
        notification_destinations = notification_destinations or {}
        claimed = {}
        game_row = self.games.get(game_id, {}) if game_id else {}
        start_at = game_row.get("started_at") or game_row.get("created_at")
        graveyard, halloween = store_mod._time_flags(start_at)
        tiebreak = bool(game and game.get("tiebreak"))
        big_game = len(players) >= 6
        snipe = 1 if store_mod._is_snipe_win(winner_id, game) else 0
        overtake = 1 if store_mod._is_overtake_win(winner_id, game) else 0
        for p in sorted(players, key=lambda player: player["id"]):
            won = p["id"] == winner_id
            r = self._row(team_id, p["id"])
            r["games"] = r.get("games", 0) + 1
            r["wins"] = r.get("wins", 0) + (1 if won else 0)
            r["brains"] = r.get("brains", 0) + p["brains_banked"]
            r["best_turn"] = max(r.get("best_turn", 0), p["best_turn"])
            if p["id"] != winner_id and p.get("score") == 12:
                r["lost_with_12"] = r.get("lost_with_12", 0) + 1
            if store_mod._is_first_loser(p["id"], winner_id, game):
                r["heads_up_losses"] = r.get("heads_up_losses", 0) + 1
            if won:
                r["snipe_wins"] = r.get("snipe_wins", 0) + snipe
                r["overtake_wins"] = r.get("overtake_wins", 0) + overtake
                if p.get("busts", 0) == 0:
                    r["flawless_wins"] = r.get("flawless_wins", 0) + 1
                if p.get("score") == 13:
                    r["exact13_wins"] = r.get("exact13_wins", 0) + 1
                if tiebreak:
                    r["tiebreak_wins"] = r.get("tiebreak_wins", 0) + 1
                if big_game:
                    r["big_game_wins"] = r.get("big_game_wins", 0) + 1
                prev = r.get("win_streak_current", 0)
                r["win_streak_current"] = prev + 1
                r["win_streak_best"] = max(r.get("win_streak_best", 0), prev + 1)
            else:
                r["win_streak_current"] = 0
                r.setdefault("win_streak_best", 0)
            r["graveyard_games"] = r.get("graveyard_games", 0) + graveyard
            r["halloween_games"] = r.get("halloween_games", 0) + halloween
            newly = self._claim_post_update(
                team_id, p["id"], notification_destinations.get(p["id"]),
                enqueue=enqueue,
            )
            if newly:
                claimed[p["id"]] = newly
        return claimed

    def record_bust(self, db, team_id, user_id, username, first_roll, brains_lost,
                    notification_destination=None, enqueue=True):
        self.busts.append((team_id, user_id, username, first_roll, brains_lost))
        r = self._row(team_id, user_id)
        r["busts"] = r.get("busts", 0) + 1
        r["first_roll_busts"] = r.get("first_roll_busts", 0) + (1 if first_roll else 0)
        r["brains_dropped"] = r.get("brains_dropped", 0) + brains_lost
        return self._claim_post_update(
            team_id, user_id, notification_destination, enqueue=enqueue
        )

    def record_luck(self, db, team_id, user_id, username, luck, best_odds=None,
                    best_odds_snapshot=None, notification_destination=None,
                    enqueue=True):
        self.luck.append(
            (team_id, user_id, username, luck, best_odds, best_odds_snapshot)
        )
        r = self._row(team_id, user_id)
        r["luck_outcome"] = r.get("luck_outcome", 0.0) + luck["outcome"]
        r["luck_survival"] = r.get("luck_survival", 0.0) + luck["survival"]
        r["luck_rolls"] = r.get("luck_rolls", 0) + luck["rolls"]
        # Track best_odds and its snapshot together on the SAME "new minimum"
        # condition, mirroring _record_luck_conn's paired LEASTs — so a real
        # upsert that let the snapshot drift from best_odds isn't invisible here.
        if best_odds is not None and (r.get("best_odds") is None
                                      or best_odds < r["best_odds"]):
            r["best_odds"] = best_odds
            r["best_odds_snapshot"] = best_odds_snapshot
        return self._claim_post_update(
            team_id, user_id, notification_destination, enqueue=enqueue
        )

    def record_turn_achievements(self, db, team_id, user_id, username, delta,
                                 notification_destination=None, enqueue=True):
        self.turn_achievements.append((team_id, user_id, username, delta))
        if not delta:
            return set()
        r = self._row(team_id, user_id)
        r["cup_clears"] = r.get("cup_clears", 0) + delta.get("cup_clears", 0)
        r["rainbow_rolls"] = r.get("rainbow_rolls", 0) + delta.get("rainbow_rolls", 0)
        r["stoplight_busts"] = r.get("stoplight_busts", 0) + delta.get("stoplight_busts", 0)
        r["first_turn_13"] = r.get("first_turn_13", 0) + delta.get("first_turn_13", 0)
        r["first_seat_13"] = r.get("first_seat_13", 0) + delta.get("first_seat_13", 0)
        r["max_turn_rolls"] = max(r.get("max_turn_rolls", 0),
                                  delta.get("max_turn_rolls", 0))
        # The zero-brain streak folds like the SQL CASE: +1 on a zero turn,
        # reset on a banked turn, untouched when the key is absent (an
        # interrupted turn) — mirroring _record_turn_achievements_conn.
        zed = delta.get("zero_brain_turn")
        if zed == 1:
            current = r.get("zero_brain_streak_current", 0) + 1
            r["zero_brain_streak_current"] = current
            r["zero_brain_streak_best"] = max(
                r.get("zero_brain_streak_best", 0), current
            )
        elif zed == 0:
            r["zero_brain_streak_current"] = 0
        return self._claim_post_update(
            team_id, user_id, notification_destination, enqueue=enqueue
        )

    def hall_of_luck(self, db, team_id, limit=5):
        return self.luck_board.get(team_id, {"luckiest": [], "cursed": []})

    def against_all_odds(self, db, team_id, limit=3):
        return self.odds.get(team_id, [])[:limit]

    def user_stats(self, db, team_id, user_id):
        # Return a COPY, like the real store (which builds a fresh dict per
        # call), so a caller holding the returned row can't accidentally mutate
        # the in-memory live row through it.
        row = self.stats.get((team_id, user_id))
        return dict(row) if row is not None else None

    def claim_achievements(self, db, team_id, user_id, keys):
        """Model the real atomic claim: insert the keys not already present and
        return only those newly-inserted (the dedup that makes an unlock fire
        once). Each newly-claimed key gets a distinct, increasing claim_seq in
        sorted-key order — exactly the real column's semantics (Postgres
        evaluates the per-row DEFAULT nextval once per inserted row), so
        'latest' is the max stamp."""
        keys = set(keys)
        if not keys:
            return set()
        row = self.earned.setdefault((team_id, user_id), {})
        newly = keys - set(row)
        for k in sorted(newly):
            self._claim_seq += 1
            row[k] = self._claim_seq
        return newly

    def earned_achievements(self, db, team_id, user_id):
        return dict(self.earned.get((team_id, user_id), {}))

    def claim_achievement_notifications(self, db, limit=10, lease_seconds=120):
        jobs = []
        for row in self.achievement_notifications:
            if len(jobs) >= limit:
                break
            if row["delivered_at"] is not None or row["available_at"] > self.now:
                continue
            if row["lease_until"] is not None and row["lease_until"] > self.now:
                continue
            row["attempt_count"] += 1
            row["lease_until"] = self.now + timedelta(seconds=lease_seconds)
            jobs.append({
                "id": row["id"],
                "server_id": row["server_id"],
                "recipient_id": row["recipient_id"],
                "achievement_keys": list(row["achievement_keys"]),
                "attempt_count": row["attempt_count"],
            })
        return jobs

    def complete_achievement_notification(self, db, notification_id,
                                          attempt_count):
        row = next(
            (r for r in self.achievement_notifications
             if r["id"] == notification_id), None
        )
        if (
            row is None
            or row["attempt_count"] != attempt_count
            or row["delivered_at"] is not None
        ):
            return False
        row["delivered_at"] = self.now
        row["lease_until"] = None
        return True

    def retry_achievement_notification(self, db, notification_id, attempt_count,
                                       error, delay_seconds):
        row = next(
            (r for r in self.achievement_notifications
             if r["id"] == notification_id), None
        )
        if (
            row is None
            or row["attempt_count"] != attempt_count
            or row["delivered_at"] is not None
        ):
            return False
        row["lease_until"] = None
        row["available_at"] = self.now + timedelta(seconds=delay_seconds)
        row["last_error"] = str(error)
        return True

    def dead_letter_achievement_notification(self, db, notification_id,
                                             attempt_count, error):
        row = next(
            (r for r in self.achievement_notifications
             if r["id"] == notification_id), None
        )
        if (
            row is None
            or row["attempt_count"] != attempt_count
            or row["delivered_at"] is not None
        ):
            return False
        # Mirror the real terminal state: delivered_at set (so it's no longer
        # claimable), lease cleared, last_error prefixed 'DEAD:'.
        row["delivered_at"] = self.now
        row["lease_until"] = None
        row["last_error"] = "DEAD: " + str(error)
        return True

    def leaderboard(self, db, team_id, limit=10):
        return self.board.get(team_id, [])[:limit]

    def wall_of_shame(self, db, team_id, limit=10):
        return self.shame.get(team_id, [])[:limit]

    # ---- mm servers (mirrors the SQL contract, incl. secret preservation) ----

    def upsert_mm_server(self, db, host, base_url, command_token, bot_token,
                         bot_user_id, callback_secret):
        for other in self.mm_servers.values():
            if other["command_token"] == command_token and other["host"] != host:
                from sqlalchemy.exc import IntegrityError

                raise IntegrityError("duplicate command_token", None, Exception())
        existing = next(
            (s for s in self.mm_servers.values() if s["host"] == host), None
        )
        if existing:
            existing.update(
                base_url=base_url,
                command_token=command_token,
                bot_token=bot_token,
                bot_user_id=bot_user_id,
            )
            return dict(existing)
        server_id = len(self.mm_servers) + 1
        row = {
            "id": server_id,
            "host": host,
            "base_url": base_url,
            "command_token": command_token,
            "bot_token": bot_token,
            "bot_user_id": bot_user_id,
            "callback_secret": callback_secret,
        }
        self.mm_servers[server_id] = row
        return dict(row)

    def get_mm_server_by_command_token(self, db, command_token):
        row = next(
            (s for s in self.mm_servers.values()
             if s["command_token"] == command_token),
            None,
        )
        return dict(row) if row else None

    def get_mm_server_by_id(self, db, server_id):
        row = self.mm_servers.get(server_id)
        return dict(row) if row else None


_PATCHED = [
    "create_game",
    "get_open_game",
    "get_last_game",
    "locked_game",
    "stale_open_games",
    "revalidate_sweep_action",
    "finalize_nudge",
    "release_nudge",
    "game_age_hours",
    "delete_game",
    "cancel_team_games",
    "user_stats",
    "claim_achievements",
    "earned_achievements",
    "claim_achievement_notifications",
    "complete_achievement_notification",
    "retry_achievement_notification",
    "dead_letter_achievement_notification",
    "leaderboard",
    "wall_of_shame",
    "hall_of_luck",
    "against_all_odds",
    "upsert_mm_server",
    "get_mm_server_by_command_token",
    "get_mm_server_by_id",
]


@pytest.fixture
def fake_store(monkeypatch):
    fs = FakeStore()
    for name in _PATCHED:
        monkeypatch.setattr(store_mod, name, getattr(fs, name))
    return fs
