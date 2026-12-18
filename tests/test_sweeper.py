"""sweeper.py tests: nudge-every-48h, cancel-after-8-days, on FakeStore."""

import copy
from datetime import timedelta

from zombiedice import engine as eng
from zombiedice import service, sweeper, store as store_mod

from conftest import ScriptedRng

NO_SWAP = 0.9


def _start_active_game(fake_store, monkeypatch):
    p = _NudgePlatform()
    service.cmd_new(None, p, "T1", "C1", "alice")
    game_id = 1
    service.action_join(None, p, game_id, "bob")
    monkeypatch.setattr(service, "random", ScriptedRng([NO_SWAP, NO_SWAP]))
    service.action_start(None, p, game_id, "alice")
    return game_id


def _run(fake_store, calls):
    def slack_nudge(team, channel, state):
        calls.append(("nudge", team, channel, eng_current(state)))
        return True

    def slack_expiry(team, channel):
        calls.append(("expiry", team, channel))

    sweeper.sweep_once(
        None, slack_nudge, slack_expiry,
        lambda state, channel: calls.append(("mm_nudge", channel)) or True,
        lambda state, channel: calls.append(("mm_expiry", channel)),
    )


def eng_current(state):
    return eng.current_player_id(state) if state.get("status") == "active" else None


class _NudgePlatform:
    """Minimal platform for setup; only post/update/ephemeral are exercised
    during game setup."""

    def __init__(self):
        self.posts = []
        self.updates = []
        self.ephemerals = []
        self._ref = 0

    def post(self, channel, view):
        self._ref += 1
        ref = f"ref{self._ref}"
        self.posts.append((channel, view, ref))
        return ref

    def update(self, channel, msg_ref, view):
        self.updates.append((channel, msg_ref, view))

    def ephemeral(self, text):
        self.ephemerals.append(text)

    def is_admin(self, user_id):
        return False

    def permalink(self, channel, msg_ref, game):
        return ""

    def mention(self, game, user_id):
        return f"<@{user_id}>"

    def view_lobby(self, game, game_id, initial=False):
        return ("lobby", game_id, initial)

    def view_lobby_closed(self, game, reason_line):
        return ("lobby_closed", reason_line)

    def view_turn(self, game, game_id, rolled=False):
        return ("turn", game_id, rolled)

    def view_turn_end(self, game, player_id, outcome_line, history, round_no):
        return ("turn_end", player_id)

    def view_game_over(self, game):
        return ("game_over",)

    def view_cancelled(self, game, by_user):
        return ("cancelled", by_user)

    def view_text(self, text):
        return ("text", text)

    def view_leaderboard(self, rows, shame_rows=None, luck=None, odds_rows=None):
        return ("leaderboard",)

    def text_outcome_busted(self, game, user_id, brains_lost):
        return "busted"

    def text_outcome_banked(self, game, user_id, banked, total):
        return "banked"

    def text_final_round_warning(self):
        return ""

    def text_nudge(self, game, user_id, link):
        return f"nudge:{user_id}:{link}"

    def text_lobby_nudge(self, game):
        return f"lobby-nudge:{game['started_by']}"

    def text_cancel_ack(self):
        return "cancel-ack"


def test_nudge_fires_at_48h_and_records_last_nudge(fake_store, monkeypatch):
    game_id = _start_active_game(fake_store, monkeypatch)
    fake_store.ages[game_id] = 48  # just crossed the nudge threshold

    calls = []
    _run(fake_store, calls)

    assert calls == [("nudge", "T1", "C1", "alice")]
    assert fake_store.games[game_id]["last_nudge_at"] is not None


def test_no_renudge_within_the_same_48h_window(fake_store, monkeypatch):
    game_id = _start_active_game(fake_store, monkeypatch)
    fake_store.ages[game_id] = 50  # idle past 48h, but nudged moments ago
    fake_store.games[game_id]["last_nudge_at"] = fake_store.now.isoformat()

    calls = []
    _run(fake_store, calls)

    assert calls == []  # too soon since the last nudge


def test_second_nudge_fires_after_another_48h(fake_store, monkeypatch):
    game_id = _start_active_game(fake_store, monkeypatch)
    fake_store.ages[game_id] = 96
    fake_store.games[game_id]["last_nudge_at"] = (
        fake_store.now - timedelta(hours=48, minutes=1)
    ).isoformat()

    calls = []
    _run(fake_store, calls)

    assert calls == [("nudge", "T1", "C1", "alice")]
    # last_nudge_at refreshed to now
    assert fake_store.games[game_id]["last_nudge_at"] is not None


def test_cancel_and_expiry_announce_after_8_days(fake_store, monkeypatch):
    game_id = _start_active_game(fake_store, monkeypatch)
    fake_store.ages[game_id] = 192  # 8 days
    fake_store.games[game_id]["last_nudge_at"] = (
        fake_store.now - timedelta(hours=96)
    ).isoformat()

    calls = []
    _run(fake_store, calls)

    assert calls == [("expiry", "T1", "C1")]
    assert fake_store.games[game_id]["status"] == "cancelled"


def test_expiry_folds_pending_turn_luck(fake_store, monkeypatch):
    """A game expired by the sweeper mid-turn still folds the current player's
    accrued luck — the rolls happened, so their (often negative) luck counts."""
    game_id = _start_active_game(fake_store, monkeypatch)
    p = _NudgePlatform()
    # alice rolls a scare (2 shotguns + runner): luck accrues but stays pending
    monkeypatch.setattr(
        service, "random", ScriptedRng([0.0, 0.0, 0.0, 0.55, 0.55, 0.7])
    )
    service.action_roll(
        None, p, game_id, "alice", 0, fake_store.games[game_id]["turn_msg_ts"]
    )
    assert fake_store.luck == []  # still pending — turn open

    # 8 days idle → the sweeper cancels it, folding the pending luck first
    fake_store.ages[game_id] = 192
    fake_store.games[game_id]["last_nudge_at"] = (
        fake_store.now - timedelta(hours=96)
    ).isoformat()
    calls = []
    _run(fake_store, calls)

    assert calls == [("expiry", "T1", "C1")]
    assert fake_store.games[game_id]["status"] == "cancelled"
    team, user, _u, luck, best, snap = fake_store.luck[-1]
    assert (team, user) == ("T1", "alice")
    assert luck["rolls"] == 1 and best is None and snap is None


def test_expiry_claims_a_luck_crossing_silently(fake_store, monkeypatch):
    from zombiedice import achievements

    game_id = _start_active_game(fake_store, monkeypatch)
    g = fake_store.games[game_id]
    user = eng_current(g)
    fake_store.stats[("T1", user)] = {
        "luck_outcome": -24.0,
        "luck_survival": 0.0,
        "luck_rolls": achievements.LUCK_ACHIEVEMENT_MIN_ROLLS - 1,
    }
    g["turn"].update({
        "rolls": 1,
        "luck_outcome": -2.0,
        "luck_survival": 0.0,
        "luck_rolls": 1,
    })
    fake_store.ages[game_id] = 192
    _run(fake_store, [])

    assert "cursed" in fake_store.earned[("T1", user)]
    assert fake_store.achievement_notifications == []


def test_uninstall_folds_pending_turn_luck(fake_store, monkeypatch):
    """Bulk cancel (app uninstall) also folds an active game's pending luck."""
    game_id = _start_active_game(fake_store, monkeypatch)
    p = _NudgePlatform()
    monkeypatch.setattr(
        service, "random", ScriptedRng([0.0, 0.0, 0.0, 0.55, 0.55, 0.7])
    )
    service.action_roll(
        None, p, game_id, "alice", 0, fake_store.games[game_id]["turn_msg_ts"]
    )
    store_mod.cancel_team_games(None, "T1")
    assert fake_store.games[game_id]["status"] == "cancelled"
    assert fake_store.luck[-1][1] == "alice" and fake_store.luck[-1][3]["rolls"] == 1


def test_uninstall_claims_pending_turn_counter_silently(fake_store, monkeypatch):
    game_id = _start_active_game(fake_store, monkeypatch)
    g = fake_store.games[game_id]
    user = eng_current(g)
    g["turn"]["rolls"] = 8

    store_mod.cancel_team_games(None, "T1")

    assert fake_store.stats[("T1", user)]["max_turn_rolls"] == 8
    assert "adrenaline_junkie" in fake_store.earned[("T1", user)]
    assert fake_store.achievement_notifications == []


def test_real_turn_resets_the_nudge_cycle(fake_store, monkeypatch):
    game_id = _start_active_game(fake_store, monkeypatch)
    fake_store.ages[game_id] = 48
    calls = []
    _run(fake_store, calls)
    assert calls == [("nudge", "T1", "C1", "alice")]
    first_nudge = fake_store.games[game_id]["last_nudge_at"]

    # a real turn happens: idle clock resets to 0; last_nudge_at stays stale.
    fake_store.ages[game_id] = 0
    calls.clear()
    _run(fake_store, calls)
    assert calls == []  # not idle long enough yet

    # 48h of wall-clock pass (so the prior last_nudge_at is now > 48h old) and
    # the game is idle 48h again: nudge fires once more.
    fake_store.now += timedelta(hours=48)
    fake_store.ages[game_id] = 48
    calls.clear()
    _run(fake_store, calls)
    assert calls == [("nudge", "T1", "C1", "alice")]
    assert fake_store.games[game_id]["last_nudge_at"] != first_nudge


def test_lobby_game_nudges_the_starter(fake_store, monkeypatch):
    p = _NudgePlatform()
    service.cmd_new(None, p, "T1", "C1", "carol")
    game_id = 1
    fake_store.ages[game_id] = 48

    calls = []
    _run(fake_store, calls)

    # lobby has no current player; the nudge callback receives state with
    # status == "lobby" and eng_current returns None
    assert calls == [("nudge", "T1", "C1", None)]
    assert fake_store.games[game_id]["last_nudge_at"] is not None


def test_mattermost_game_routes_to_mm_callbacks(fake_store, monkeypatch):
    p = _NudgePlatform()
    service.cmd_new(None, p, "mm:mm.example.com:T1", "C1", "alice")
    game_id = 1
    service.action_join(None, p, game_id, "bob")
    monkeypatch.setattr(service, "random", ScriptedRng([NO_SWAP, NO_SWAP]))
    service.action_start(None, p, game_id, "alice")
    fake_store.ages[game_id] = 48

    calls = []
    _run(fake_store, calls)

    assert calls == [("mm_nudge", "C1")]
    assert fake_store.games[game_id]["last_nudge_at"] is not None


def test_resumed_game_not_cancelled_from_stale_snapshot(fake_store, monkeypatch):
    """P1(b): if a turn lands between stale_open_games and the claim, the
    live row's updated_at has reset, so the game must NOT be cancelled (or
    nudged) off the stale snapshot."""
    game_id = _start_active_game(fake_store, monkeypatch)
    g = fake_store.games[game_id]
    stale_updated_at = fake_store.now - timedelta(hours=192)
    monkeypatch.setattr(
        store_mod, "stale_open_games",
        lambda db, hours: [
            (game_id, "T1", "C1", copy.deepcopy(g), stale_updated_at)
        ],
    )
    # the live row is fresh — a turn just reset the inactivity clock
    fake_store.ages[game_id] = 0

    calls = []
    _run(fake_store, calls)

    assert calls == []
    assert fake_store.games[game_id]["status"] == "active"
    assert "last_nudge_at" not in fake_store.games[game_id]


def test_rejected_click_does_not_reset_inactivity(fake_store, monkeypatch):
    """P2: a rejected turn click (wrong player) takes the lock, mutates
    nothing, and must not refresh updated_at — otherwise other players could
    keep the current player from ever being nudged by clicking Roll."""
    game_id = _start_active_game(fake_store, monkeypatch)
    fake_store.ages[game_id] = 48  # idle past the nudge threshold
    p = _NudgePlatform()

    # bob clicks Roll on alice's turn — rejected, no state change
    service.action_roll(None, p, game_id, "bob", 0, "ref1")

    assert fake_store.ages[game_id] == 48  # inactivity clock untouched
    assert fake_store.games[game_id]["status"] == "active"
    assert p.ephemerals  # bob got the "patience, zombie" ephemeral


def test_real_turn_does_reset_inactivity(fake_store, monkeypatch):
    """P2 corollary: a genuine turn (state change) still refreshes
    updated_at, so the inactivity clock resets on real play."""
    game_id = _start_active_game(fake_store, monkeypatch)
    fake_store.ages[game_id] = 48
    p = _NudgePlatform()
    # alice (the current player) rolls — a real state change. Use the live
    # turn_msg_ts so the click isn't rejected as a stale double-click.
    monkeypatch.setattr(service, "random", ScriptedRng([0.0] * 6))
    service.action_roll(
        None, p, game_id, "alice", 0, fake_store.games[game_id]["turn_msg_ts"]
    )

    assert fake_store.ages[game_id] == 0  # updated_at refreshed


def test_failed_nudge_not_stamped_and_retries(fake_store, monkeypatch):
    """A nudge callback that raises must release the lease and not stamp
    last_nudge_at, so the next sweep retries instead of waiting 48h."""
    game_id = _start_active_game(fake_store, monkeypatch)
    fake_store.ages[game_id] = 48
    calls = []

    def slack_nudge(team, channel, state):
        calls.append(("nudge", team, channel, eng_current(state)))
        raise RuntimeError("slack is down")

    sweeper.sweep_once(
        None, slack_nudge, lambda *a: calls.append(("expiry", *a)),
        lambda *a: calls.append(("mm_nudge", *a)),
        lambda *a: calls.append(("mm_expiry", *a)),
    )
    assert "last_nudge_at" not in fake_store.games[game_id]
    assert "nudge_lease_until" not in fake_store.games[game_id]  # lease released

    # next sweep (still idle, never stamped) nudges again
    calls.clear()
    sweeper.sweep_once(
        None, slack_nudge, lambda *a: calls.append(("expiry", *a)),
        lambda *a: calls.append(("mm_nudge", *a)),
        lambda *a: calls.append(("mm_expiry", *a)),
    )
    assert calls == [("nudge", "T1", "C1", "alice")]


def test_early_return_nudge_not_stamped_and_retries(fake_store, monkeypatch):
    """A nudge callback that returns falsy (e.g. no bot token / no MM server)
    signals non-delivery: lease released, last_nudge_at unstamped, retries."""
    game_id = _start_active_game(fake_store, monkeypatch)
    fake_store.ages[game_id] = 48
    calls = []

    def slack_nudge(team, channel, state):
        calls.append(("nudge", team, channel, eng_current(state)))
        return False  # no bot token — couldn't post

    sweeper.sweep_once(
        None, slack_nudge, lambda *a: calls.append(("expiry", *a)),
        lambda *a: calls.append(("mm_nudge", *a)),
        lambda *a: calls.append(("mm_expiry", *a)),
    )
    assert "last_nudge_at" not in fake_store.games[game_id]
    assert "nudge_lease_until" not in fake_store.games[game_id]

    calls.clear()
    sweeper.sweep_once(
        None, slack_nudge, lambda *a: calls.append(("expiry", *a)),
        lambda *a: calls.append(("mm_nudge", *a)),
        lambda *a: calls.append(("mm_expiry", *a)),
    )
    assert calls == [("nudge", "T1", "C1", "alice")]


def test_successful_nudge_is_finalized(fake_store, monkeypatch):
    """A nudge callback that returns truthy is finalized (lease cleared,
    last_nudge_at stamped), so it isn't re-nudged within the same 48h window."""
    game_id = _start_active_game(fake_store, monkeypatch)
    fake_store.ages[game_id] = 48
    calls = []

    def slack_nudge(team, channel, state):
        calls.append(("nudge", team, channel, eng_current(state)))
        return True

    sweeper.sweep_once(
        None, slack_nudge, lambda *a: calls.append(("expiry", *a)),
        lambda *a: calls.append(("mm_nudge", *a)),
        lambda *a: calls.append(("mm_expiry", *a)),
    )
    assert fake_store.games[game_id]["last_nudge_at"] is not None
    assert "nudge_lease_until" not in fake_store.games[game_id]

    # a second sweep the same window is a no-op (already nudged)
    calls.clear()
    sweeper.sweep_once(
        None, slack_nudge, lambda *a: calls.append(("expiry", *a)),
        lambda *a: calls.append(("mm_nudge", *a)),
        lambda *a: calls.append(("mm_expiry", *a)),
    )
    assert calls == []


def test_lease_blocks_concurrent_sweeper(fake_store, monkeypatch):
    """Two sweepers can't both nudge the same game: the first claim sets a
    lease the second sees and skips, so no duplicate message."""
    game_id = _start_active_game(fake_store, monkeypatch)
    fake_store.ages[game_id] = 48
    calls = []

    def slack_nudge(team, channel, state):
        calls.append(("nudge", team, channel, eng_current(state)))
        return True

    # First sweeper claims the lease and delivers, but simulate it not yet
    # finalizing by claiming directly and leaving the lease in place.
    action, _ = store_mod.revalidate_sweep_action(
        None, game_id, 48, 192, sweeper.NUDGE_LEASE_SECONDS
    )
    assert action == "nudge"
    assert "nudge_lease_until" in fake_store.games[game_id]

    # A concurrent sweeper pass sees the lease and skips — no nudge posted.
    sweeper.sweep_once(
        None, slack_nudge, lambda *a: calls.append(("expiry", *a)),
        lambda *a: calls.append(("mm_nudge", *a)),
        lambda *a: calls.append(("mm_expiry", *a)),
    )
    assert calls == []  # blocked by the held lease

    # Releasing the lease lets a later sweeper claim and deliver.
    store_mod.release_nudge(None, game_id)
    sweeper.sweep_once(
        None, slack_nudge, lambda *a: calls.append(("expiry", *a)),
        lambda *a: calls.append(("mm_nudge", *a)),
        lambda *a: calls.append(("mm_expiry", *a)),
    )
    assert calls == [("nudge", "T1", "C1", "alice")]


def test_expired_lease_allows_reclaim(fake_store, monkeypatch):
    """If a sweeper dies mid-nudge its lease auto-expires, so the next sweep
    can reclaim without an explicit release."""
    game_id = _start_active_game(fake_store, monkeypatch)
    fake_store.ages[game_id] = 48
    # claim a lease
    action, _ = store_mod.revalidate_sweep_action(
        None, game_id, 48, 192, sweeper.NUDGE_LEASE_SECONDS
    )
    assert action == "nudge"
    # advance the clock past the lease window (sweeper died)
    fake_store.now += timedelta(seconds=sweeper.NUDGE_LEASE_SECONDS + 1)
    fake_store.ages[game_id] = 48  # still idle
    # a fresh sweeper can reclaim
    action, _ = store_mod.revalidate_sweep_action(
        None, game_id, 48, 192, sweeper.NUDGE_LEASE_SECONDS
    )
    assert action == "nudge"
