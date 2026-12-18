"""service.py game-flow tests on FakeStore + a call-recording FakePlatform."""

from datetime import datetime, timezone

from zombiedice import engine as eng
from zombiedice import service
from zombiedice import store as store_mod

from conftest import ScriptedRng

BRAIN, SHOTGUN, RUNNER = 0.0, 0.55, 0.7
GREEN = 0.0
NO_SWAP = 0.9  # shuffle rng that preserves join order
# Draw values for a full 13-die cup and a red-die shotgun face (see
# test_engine.py header) — used to script stoplight busts.
RED_DRAW, YELLOW_DRAW, GREEN_DRAW = 0.9, 0.5, 0.0
RED_SHOTGUN = 0.3


class FakePlatform:
    def __init__(self, admin=False, fail_post=False):
        self.posts = []  # (channel, view, msg_ref)
        self.updates = []  # (channel, msg_ref, view)
        self.ephemerals = []
        self.notices = []  # (user_id, view) from notify()
        self._admin = admin
        self._fail_post = fail_post
        self._fail_notify = False
        self._ref = 0

    def post(self, channel, view):
        if self._fail_post:
            raise service.CantPostError("cant-post-help")
        self._ref += 1
        ref = f"ref{self._ref}"
        self.posts.append((channel, view, ref))
        return ref

    def update(self, channel, msg_ref, view):
        self.updates.append((channel, msg_ref, view))

    def ephemeral(self, text):
        self.ephemerals.append(text)

    def notify(self, user_id, view):
        if self._fail_notify:
            raise RuntimeError("notify boom")
        self.notices.append((user_id, view))

    def achievement_notification_destination(self, user_id):
        return {"platform": "slack"}

    def is_admin(self, user_id):
        return self._admin

    def permalink(self, channel, msg_ref, game):
        return f" link:{msg_ref}"

    def mention(self, game, user_id):
        return f"<@{user_id}>"

    def view_lobby(self, game, game_id, initial=False):
        return ("lobby", game_id, initial, tuple(p["id"] for p in game["players"]))

    def view_lobby_closed(self, game, reason_line):
        return ("lobby_closed", reason_line)

    def view_turn(self, game, game_id, rolled=False):
        return ("turn", game_id, rolled, eng.current_player_id(game),
                game["turn"]["rolls"])

    def view_turn_end(self, game, player_id, outcome_line, history, round_no):
        return ("turn_end", player_id, outcome_line, round_no, len(history))

    def view_game_over(self, game):
        return ("game_over", game["winner"])

    def view_cancelled(self, game, by_user):
        return ("cancelled", by_user)

    def view_text(self, text):
        return ("text", text)

    def view_leaderboard(self, rows, shame_rows=None, luck=None, odds_rows=None):
        return ("leaderboard", len(rows))

    def view_unlock(self, specs):
        return ("unlock", tuple(a["key"] for a in specs))

    def text_outcome_busted(self, game, user_id, brains_lost):
        return f"busted:{user_id}:{brains_lost}"

    def text_outcome_banked(self, game, user_id, banked, total):
        return f"banked:{user_id}:{banked}:{total}"

    def text_final_round_warning(self):
        return " FINAL-ROUND"

    def text_nudge(self, game, user_id, link):
        return f"nudge:{user_id}:{link}"

    def text_lobby_nudge(self, game):
        return f"lobby-nudge:{game['started_by']}"

    def text_cancel_ack(self):
        return "cancel-ack"


def start_two_player_game(fake_store, monkeypatch, p):
    """new(alice) + join(bob) + start; order is [alice, bob]."""
    service.cmd_new(None, p, "T1", "C1", "alice")
    game_id = 1
    service.action_join(None, p, game_id, "bob")
    monkeypatch.setattr(service, "random", ScriptedRng([NO_SWAP, NO_SWAP]))
    service.action_start(None, p, game_id, "alice")
    return game_id


def test_full_game_flow(fake_store, monkeypatch):
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    g = fake_store.games[game_id]

    # lobby posted, ref remembered; lobby closed + first turn posted
    assert p.posts[0][1][0] == "lobby" and p.posts[0][1][2] is True
    assert g["lobby_msg_ts"] == p.posts[0][2]
    assert g["status"] == "active" and g["order"] == ["alice", "bob"]
    closed = [u for u in p.updates if u[2][0] == "lobby_closed"]
    assert closed[0][2][1] == "game on! Turn order: <@alice> → <@bob>"
    assert p.posts[1][1] == ("turn", game_id, False, "alice", 0)
    turn_ref = p.posts[1][2]
    assert g["turn_msg_ts"] == turn_ref

    # alice's first roll (3 brains) spins up a fresh turn message, leaving the
    # prompt behind; the new message becomes the live turn message
    monkeypatch.setattr(
        service, "random", ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN])
    )
    service.action_roll(None, p, game_id, "alice", 0, turn_ref)
    assert p.posts[-1][1] == ("turn", game_id, True, "alice", 1)
    play_ref = p.posts[-1][2]
    assert play_ref != turn_ref and g["turn_msg_ts"] == play_ref

    # alice banks: the play message is closed out with the banked outcome (and
    # the one-roll history), bob's turn posted
    service.action_bank(None, p, game_id, "alice", 1, play_ref)
    assert p.updates[-1][1] == play_ref
    assert p.updates[-1][2] == ("turn_end", "alice", "banked:alice:3:3", 1, 1)
    assert p.posts[-1][1] == ("turn", game_id, False, "bob", 0)
    assert g["turn_msg_ts"] == p.posts[-1][2]


def test_bust_finishes_turn(fake_store, monkeypatch):
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    turn_ref = fake_store.games[game_id]["turn_msg_ts"]
    updates_before = len(p.updates)
    monkeypatch.setattr(
        service, "random",
        ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, SHOTGUN]),
    )
    # busting on the first roll posts the bust as a fresh message (leaving the
    # prompt behind), then posts bob's turn — the prompt is never edited
    service.action_roll(None, p, game_id, "alice", 0, turn_ref)
    assert len(p.updates) == updates_before
    assert p.posts[-2][1] == ("turn_end", "alice", "busted:alice:0", 1, 1)
    assert p.posts[-1][1] == ("turn", game_id, False, "bob", 0)


def test_first_roll_bust_records_immediately(fake_store, monkeypatch):
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    turn_ref = fake_store.games[game_id]["turn_msg_ts"]
    monkeypatch.setattr(
        service, "random",
        ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, SHOTGUN]),
    )
    service.action_roll(None, p, game_id, "alice", 0, turn_ref)
    assert fake_store.busts[-1] == ("T1", "alice", None, True, 0)


def test_bank_records_luck_through_the_service(fake_store, monkeypatch):
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    turn_ref = fake_store.games[game_id]["turn_msg_ts"]
    monkeypatch.setattr(
        service, "random", ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN])
    )
    service.action_roll(None, p, game_id, "alice", 0, turn_ref)
    play_ref = p.posts[-1][2]
    service.action_bank(None, p, game_id, "alice", 1, play_ref)
    # a luck record was written for the banked turn: one roll, positive outcome
    team, user, _username, luck, _best, _snap = fake_store.luck[-1]
    assert (team, user) == ("T1", "alice")
    assert luck["rolls"] == 1 and luck["outcome"] > 0


def test_bust_records_luck_through_the_service(fake_store, monkeypatch):
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    turn_ref = fake_store.games[game_id]["turn_msg_ts"]
    monkeypatch.setattr(
        service, "random",
        ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, SHOTGUN]),
    )
    service.action_roll(None, p, game_id, "alice", 0, turn_ref)
    # busting also persists luck (recorded like a bust, independent of finish)
    team, user, _username, luck, _best, _snap = fake_store.luck[-1]
    assert (team, user) == ("T1", "alice")
    assert luck["rolls"] == 1 and luck["survival"] < 0  # penalized for busting


def test_later_roll_bust_records_without_first_roll_flag(fake_store, monkeypatch):
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    turn_ref = fake_store.games[game_id]["turn_msg_ts"]
    # roll 1: two shotguns and a runner — a scare, not a bust
    monkeypatch.setattr(
        service, "random",
        ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, RUNNER]),
    )
    service.action_roll(None, p, game_id, "alice", 0, turn_ref)
    play_ref = p.posts[-1][2]
    # roll 2: the third shotgun busts the turn — not an opening-roll wipeout
    monkeypatch.setattr(
        service, "random", ScriptedRng([GREEN, GREEN, SHOTGUN, RUNNER, RUNNER]),
    )
    service.action_roll(None, p, game_id, "alice", 1, play_ref)
    assert fake_store.busts[-1] == ("T1", "alice", None, False, 0)


def test_bust_is_recorded_even_if_the_game_is_cancelled_afterward(fake_store, monkeypatch):
    """A bust is a fact about the turn it happened on — it shouldn't
    disappear just because the game never reaches game_over."""
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    turn_ref = fake_store.games[game_id]["turn_msg_ts"]
    monkeypatch.setattr(
        service, "random",
        ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, SHOTGUN]),
    )
    service.action_roll(None, p, game_id, "alice", 0, turn_ref)
    service.cmd_cancel(None, p, "T1", "C1", "alice")
    assert fake_store.games[game_id]["status"] == "cancelled"
    assert not fake_store.results  # record_game_results never ran
    assert fake_store.busts[-1] == ("T1", "alice", None, True, 0)


def test_game_over_records_results_with_usernames(fake_store, monkeypatch):
    p = FakePlatform()
    service.cmd_new(None, p, "T1", "C1", "alice",
                    extra_state={"usernames": {"alice": "alice.mm"}})
    game_id = 1
    monkeypatch.setattr(service, "random", ScriptedRng([NO_SWAP]))
    service.action_start(None, p, game_id, "alice")
    g = fake_store.games[game_id]
    g["players"][0]["score"] = 12
    turn_ref = g["turn_msg_ts"]

    monkeypatch.setattr(
        service, "random", ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN])
    )
    service.action_roll(None, p, game_id, "alice", 0, turn_ref)
    play_ref = p.posts[-1][2]  # first roll spun up a fresh turn message
    service.action_bank(None, p, game_id, "alice", 1, play_ref)

    assert g["status"] == "finished" and g["winner"] == "alice"
    assert p.posts[-1][1] == ("game_over", "alice")
    team, players, winner, usernames, _game, _game_id = fake_store.results[-1]
    assert (team, winner) == ("T1", "alice")
    assert usernames == {"alice": "alice.mm"}


def test_double_click_and_stale_message_ignored(fake_store, monkeypatch):
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    turn_ref = fake_store.games[game_id]["turn_msg_ts"]
    before = (len(p.posts), len(p.updates), len(p.ephemerals))

    # double-click: expected_rolls doesn't match the game's roll count
    service.action_roll(None, p, game_id, "alice", 5, turn_ref)
    # outdated message: msg_ref doesn't match the live turn message
    service.action_roll(None, p, game_id, "alice", 0, "bogus-ref")
    assert (len(p.posts), len(p.updates), len(p.ephemerals)) == before


def test_wrong_user_gets_ephemeral(fake_store, monkeypatch):
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    turn_ref = fake_store.games[game_id]["turn_msg_ts"]
    service.action_roll(None, p, game_id, "bob", 0, turn_ref)
    assert p.ephemerals[-1] == (
        "Patience, zombie — it's <@alice>'s turn, not yours."
    )


def test_action_join_merges_usernames(fake_store, monkeypatch):
    p = FakePlatform()
    service.cmd_new(None, p, "T1", "C1", "alice",
                    extra_state={"usernames": {"alice": "alice.mm"}})
    service.action_join(None, p, 1, "bob", extra_player={"bob": "bob.mm"})
    g = fake_store.games[1]
    assert g["usernames"] == {"alice": "alice.mm", "bob": "bob.mm"}
    assert [pl["id"] for pl in g["players"]] == ["alice", "bob"]


def test_rematch_without_prior_game_is_ephemeral(fake_store, monkeypatch):
    p = FakePlatform()
    service.cmd_rematch(None, p, "T1", "C1", "alice")
    assert p.ephemerals[-1].startswith("No previous game")
    assert fake_store.games == {}


def test_rematch_auto_starts_with_last_games_players(fake_store, monkeypatch):
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    g = fake_store.games[game_id]
    g["status"] = "finished"
    g["winner"] = "alice"

    p2 = FakePlatform()
    monkeypatch.setattr(service, "random", ScriptedRng([NO_SWAP, NO_SWAP]))
    service.cmd_rematch(None, p2, "T1", "C1", "carol",
                        extra_state={"usernames": {"carol": "carol.mm"}})
    new_id = game_id + 1
    rematch = fake_store.games[new_id]
    assert rematch["status"] == "active"
    assert rematch["started_by"] == "carol"
    assert rematch["order"] == ["carol", "alice", "bob"]
    assert rematch["usernames"] == {"carol": "carol.mm"}

    # no lobby is shown — straight to the "rematch!" announcement, then the
    # first turn prompt
    assert p2.posts[0][1] == (
        "lobby_closed", "rematch! Turn order: <@carol> → <@alice> → <@bob>"
    )
    assert p2.posts[1][1] == ("turn", new_id, False, "carol", 0)
    assert rematch["turn_msg_ts"] == p2.posts[1][2]


def test_rematch_skips_a_player_already_in_last_game(fake_store, monkeypatch):
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    g = fake_store.games[game_id]
    g["status"] = "finished"
    g["winner"] = "alice"

    p2 = FakePlatform()
    monkeypatch.setattr(service, "random", ScriptedRng([NO_SWAP]))
    service.cmd_rematch(None, p2, "T1", "C1", "alice")
    new_id = game_id + 1
    rematch = fake_store.games[new_id]
    assert sorted(pl["id"] for pl in rematch["players"]) == ["alice", "bob"]
    assert rematch["status"] == "active"


def test_rematch_rejected_when_a_game_is_already_open(fake_store, monkeypatch):
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    fake_store.games[game_id]["status"] = "finished"

    p2 = FakePlatform()
    monkeypatch.setattr(service, "random", ScriptedRng([NO_SWAP]))
    service.cmd_rematch(None, p2, "T1", "C1", "alice")  # starts the rematch game
    p3 = FakePlatform()
    service.cmd_rematch(None, p3, "T1", "C1", "dave")
    assert p3.ephemerals[-1].startswith("There's already a Zombie Dice game")
    assert len(fake_store.games) == 2


def test_cancel_permission_matrix(fake_store, monkeypatch):
    # starter can always cancel
    p = FakePlatform()
    service.cmd_new(None, p, "T1", "C1", "alice")
    service.cmd_cancel(None, p, "T1", "C1", "alice")
    assert fake_store.games[1]["status"] == "cancelled"
    assert p.updates[-1][2] == ("cancelled", "alice")
    assert p.ephemerals[-1] == "cancel-ack"

    # outsider (not a player, not admin) is denied
    p2 = FakePlatform()
    service.cmd_new(None, p2, "T1", "C2", "alice")
    service.cmd_cancel(None, p2, "T1", "C2", "mallory")
    assert fake_store.games[2]["status"] == "lobby"
    assert p2.ephemerals[-1].startswith("Only the game starter")

    # a player can cancel once the game has idled past the threshold
    p3 = FakePlatform()
    service.cmd_new(None, p3, "T1", "C3", "alice")
    service.action_join(None, p3, 3, "bob")
    service.cmd_cancel(None, p3, "T1", "C3", "bob")
    assert fake_store.games[3]["status"] == "lobby"  # not stale yet
    fake_store.ages[3] = service.STALE_CANCEL_HOURS
    service.cmd_cancel(None, p3, "T1", "C3", "bob")
    assert fake_store.games[3]["status"] == "cancelled"

    # an admin who isn't in the game can cancel
    p4 = FakePlatform(admin=True)
    service.cmd_new(None, p4, "T1", "C4", "alice")
    service.cmd_cancel(None, p4, "T1", "C4", "admin-user")
    assert fake_store.games[4]["status"] == "cancelled"


def test_cancel_folds_pending_turn_luck(fake_store, monkeypatch):
    # A turn cut short by cancellation still had rolls — their luck must be
    # recorded, so a player can't shed a bad-luck turn by cancelling.
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    turn_ref = fake_store.games[game_id]["turn_msg_ts"]
    # roll a scare: 2 shotguns + a runner (no bust, no bank, luck pending)
    monkeypatch.setattr(
        service, "random",
        ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, RUNNER]),
    )
    service.action_roll(None, p, game_id, "alice", 0, turn_ref)
    assert fake_store.luck == []  # nothing folded yet — turn still open
    service.cmd_cancel(None, p, "T1", "C1", "alice")
    assert fake_store.games[game_id]["status"] == "cancelled"
    # the pending turn's luck was recorded for the roller (no odds record)
    team, user, _username, luck, best, snap = fake_store.luck[-1]
    assert (team, user) == ("T1", "alice")
    assert luck["rolls"] == 1 and best is None and snap is None
    # and the turn's accumulators were zeroed (folded), not left dangling
    assert fake_store.games[game_id]["turn"]["luck_rolls"] == 0


def test_cancel_before_any_roll_records_no_luck(fake_store, monkeypatch):
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    service.cmd_cancel(None, p, "T1", "C1", "alice")  # nobody has rolled
    assert fake_store.games[game_id]["status"] == "cancelled"
    assert fake_store.luck == []  # no rolls, nothing to fold


def test_lobby_cancel_records_no_luck(fake_store, monkeypatch):
    p = FakePlatform()
    service.cmd_new(None, p, "T1", "C1", "alice")  # lobby, never started
    service.cmd_cancel(None, p, "T1", "C1", "alice")
    assert fake_store.games[1]["status"] == "cancelled"
    assert fake_store.luck == []


def test_cancel_button_checks_game_identity(fake_store, monkeypatch):
    p = FakePlatform()
    service.cmd_new(None, p, "T1", "C1", "alice")
    before = len(p.updates)
    # click from a different (stale) game id is ignored
    service.action_cancel_button(None, p, "T1", "C1", 999, "alice")
    assert len(p.updates) == before
    service.action_cancel_button(None, p, "T1", "C1", 1, "alice")
    assert fake_store.games[1]["status"] == "cancelled"


def test_nudge_lobby_and_active(fake_store, monkeypatch):
    p = FakePlatform()
    service.cmd_nudge(None, p, "T1", "C1")
    assert p.ephemerals[-1] == "No game running in this channel."

    game_id = start_two_player_game(fake_store, monkeypatch, p)
    turn_ref = fake_store.games[game_id]["turn_msg_ts"]
    service.cmd_nudge(None, p, "T1", "C1")
    assert p.posts[-1][1] == ("text", f"nudge:alice: link:{turn_ref}")

    p2 = FakePlatform()
    service.cmd_new(None, p2, "T1", "C2", "carol")
    service.cmd_nudge(None, p2, "T1", "C2")
    assert p2.ephemerals[-1] == "lobby-nudge:carol"


def test_reprompt_lobby_and_active(fake_store, monkeypatch):
    p = FakePlatform()
    service.cmd_reprompt(None, p, "T1", "C1")
    assert p.ephemerals[-1] == "No game running in this channel."

    # lobby: a fresh lobby post, tracked as the new lobby_msg_ts
    service.cmd_new(None, p, "T1", "C1", "alice")
    game_id = 1
    before = len(p.posts)
    service.cmd_reprompt(None, p, "T1", "C1")
    assert len(p.posts) == before + 1
    assert p.posts[-1][1][0] == "lobby"
    assert fake_store.games[game_id]["lobby_msg_ts"] == p.posts[-1][2]

    # active: a fresh turn post, tracked as the new turn_msg_ts
    service.action_join(None, p, game_id, "bob")
    monkeypatch.setattr(service, "random", ScriptedRng([NO_SWAP, NO_SWAP]))
    service.action_start(None, p, game_id, "alice")
    before = len(p.posts)
    service.cmd_reprompt(None, p, "T1", "C1")
    assert len(p.posts) == before + 1
    assert p.posts[-1][1][0] == "turn"
    assert fake_store.games[game_id]["turn_msg_ts"] == p.posts[-1][2]


def test_reprompt_cant_post_is_ephemeral(fake_store, monkeypatch):
    p = FakePlatform()
    service.cmd_new(None, p, "T1", "C1", "alice")
    p._fail_post = True
    service.cmd_reprompt(None, p, "T1", "C1")
    assert p.ephemerals[-1] == "cant-post-help"


def test_cant_post_deletes_game(fake_store, monkeypatch):
    p = FakePlatform(fail_post=True)
    service.cmd_new(None, p, "T1", "C1", "alice")
    assert fake_store.games == {}
    assert p.ephemerals[-1] == "cant-post-help"
    # channel is free again for the next attempt
    p2 = FakePlatform()
    service.cmd_new(None, p2, "T1", "C1", "alice")
    assert len(fake_store.games) == 1


def test_second_game_rejected(fake_store, monkeypatch):
    p = FakePlatform()
    service.cmd_new(None, p, "T1", "C1", "alice")
    service.cmd_new(None, p, "T1", "C1", "bob")
    assert p.ephemerals[-1].startswith("There's already a Zombie Dice game")
    assert len(fake_store.games) == 1


def test_leave_disbands_empty_lobby(fake_store, monkeypatch):
    p = FakePlatform()
    service.cmd_new(None, p, "T1", "C1", "alice")
    service.action_leave(None, p, 1, "alice")
    assert fake_store.games[1]["status"] == "cancelled"
    assert p.updates[-1][2] == ("lobby_closed", "everyone left, lobby disbanded.")


def test_start_denied_for_non_starter_and_empty_lobby(fake_store, monkeypatch):
    p = FakePlatform()
    service.cmd_new(None, p, "T1", "C1", "alice")
    service.action_start(None, p, 1, "bob")
    assert p.ephemerals[-1] == "Only <@alice> can start this game."
    assert fake_store.games[1]["status"] == "lobby"


def test_slots_autostart_when_lobby_fills(fake_store, monkeypatch):
    p = FakePlatform()
    service.cmd_new(None, p, "T1", "C1", "alice", slots=2)
    assert fake_store.games[1]["slots"] == 2

    # filling the second of two slots starts the game with no Start click
    monkeypatch.setattr(service, "random", ScriptedRng([NO_SWAP]))
    service.action_join(None, p, 1, "bob")
    g = fake_store.games[1]
    assert g["status"] == "active" and g["order"] == ["alice", "bob"]
    closed = [u for u in p.updates if u[2][0] == "lobby_closed"]
    assert closed[-1][2][1] == "game on! Turn order: <@alice> → <@bob>"
    assert p.posts[-1][1] == ("turn", 1, False, "alice", 0)
    assert g["turn_msg_ts"] == p.posts[-1][2]


def test_slots_below_target_just_updates_lobby(fake_store, monkeypatch):
    p = FakePlatform()
    service.cmd_new(None, p, "T1", "C1", "alice", slots=3)
    service.action_join(None, p, 1, "bob")
    g = fake_store.games[1]
    assert g["status"] == "lobby"  # 2 of 3 — not full yet
    assert p.updates[-1][2][0] == "lobby"


def test_manual_start_stamps_midnight_inside_locked_transition(
    fake_store, monkeypatch
):
    p = FakePlatform()
    service.cmd_new(None, p, "T1", "C1", "alice")
    fake_store.now = datetime(2026, 1, 2, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(service, "random", ScriptedRng([NO_SWAP]))

    service.action_start(None, p, 1, "alice")

    assert fake_store.games[1]["started_at"] == fake_store.now.isoformat()


def test_slots_autostart_stamps_exact_four_utc_boundary(fake_store, monkeypatch):
    p = FakePlatform()
    service.cmd_new(None, p, "T1", "C1", "alice", slots=2)
    fake_store.now = datetime(2026, 7, 19, 4, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(service, "random", ScriptedRng([NO_SWAP]))

    service.action_join(None, p, 1, "bob")

    assert fake_store.games[1]["started_at"] == fake_store.now.isoformat()
    assert store_mod._time_flags(fake_store.games[1]["started_at"]) == (0, 0)


def test_rematch_stamps_halloween_transition(fake_store, monkeypatch):
    p = FakePlatform()
    service.cmd_new(None, p, "T1", "C1", "alice")
    service.action_join(None, p, 1, "bob")
    fake_store.games[1]["status"] = "finished"
    fake_store.games[1]["winner"] = "alice"
    fake_store.now = datetime(2026, 10, 31, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        service, "random", ScriptedRng([NO_SWAP, NO_SWAP, NO_SWAP])
    )

    service.cmd_rematch(None, p, "T1", "C1", "carol")

    assert fake_store.games[2]["started_at"] == fake_store.now.isoformat()
    assert store_mod._time_flags(fake_store.games[2]["started_at"]) == (0, 1)


def _unlock_keys(notice):
    """The achievement keys carried by a FakePlatform notify() view."""
    _user, view = notice
    return set(view[1])  # ("unlock", (key, ...))


def test_banking_a_cup_clearing_turn_dms_the_current_player(fake_store, monkeypatch):
    # Banking a turn that emptied and refilled the cup crosses Ate the Whole Cup
    # (a per-turn badge, written on bank) — so the banker gets a DM.
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    g = fake_store.games[game_id]
    t = g["turn"]
    t["cup"] = {"green": 0, "yellow": 0, "red": 1}
    t["brains_pile"] = {"green": 5, "yellow": 4, "red": 2}
    t["brains"] = 11
    turn_ref = g["turn_msg_ts"]
    # draws the last red, empties the cup, refills, all brains -> a clean bank
    monkeypatch.setattr(
        service, "random", ScriptedRng([0.0, GREEN, GREEN, BRAIN, BRAIN, BRAIN])
    )
    service.action_roll(None, p, game_id, "alice", 0, turn_ref)
    play_ref = p.posts[-1][2]
    service.action_bank(None, p, game_id, "alice", 1, play_ref)
    assert len(p.notices) == 1
    user, _view = p.notices[0]
    assert user == "alice"
    assert "ate_the_whole_cup" in _unlock_keys(p.notices[0])


def test_first_ever_bank_dms_no_turn_badge_but_bust_can(fake_store, monkeypatch):
    # A player crossing their 100th bust (Shotgun Magnet) is DM'd on the bust.
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    fake_store.stats[("T1", "alice")] = {"busts": 99}
    turn_ref = fake_store.games[game_id]["turn_msg_ts"]
    monkeypatch.setattr(
        service, "random",
        ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, SHOTGUN]),
    )
    service.action_roll(None, p, game_id, "alice", 0, turn_ref)
    assert len(p.notices) == 1
    user, _view = p.notices[0]
    assert user == "alice"
    assert "shotgun_magnet" in _unlock_keys(p.notices[0])


def test_finishing_a_game_dms_winner_and_a_loser_who_crossed_a_milestone(
    fake_store, monkeypatch
):
    p = FakePlatform()
    service.cmd_new(None, p, "T1", "C1", "alice")
    game_id = 1
    service.action_join(None, p, game_id, "bob")
    monkeypatch.setattr(service, "random", ScriptedRng([NO_SWAP, NO_SWAP]))
    service.action_start(None, p, game_id, "alice")
    g = fake_store.games[game_id]
    g["players"][0]["score"] = 12  # alice about to win
    # alice has no wins yet (First Blood on this finish); bob is at 9 games
    # (crosses Shambler's 10th game as a loser on this same finish)
    fake_store.stats[("T1", "alice")] = {"games": 5, "wins": 0}
    fake_store.stats[("T1", "bob")] = {"games": 9, "wins": 0}
    turn_ref = g["turn_msg_ts"]

    monkeypatch.setattr(
        service, "random", ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN])
    )
    service.action_roll(None, p, game_id, "alice", 0, turn_ref)
    play_ref = p.posts[-1][2]
    service.action_bank(None, p, game_id, "alice", 1, play_ref)  # alice -> 15
    # bob's forced last turn; he banks nothing and the game ends
    bob_turn_ref = fake_store.games[game_id]["turn_msg_ts"]
    monkeypatch.setattr(
        service, "random",
        ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, SHOTGUN]),
    )
    service.action_roll(None, p, game_id, "bob", 0, bob_turn_ref)

    assert fake_store.games[game_id]["status"] == "finished"
    notified = {u: _unlock_keys((u, v)) for u, v in p.notices}
    # the winner got First Blood (and Patient Zero already had games>0... crosses
    # first_blood); the losing bob crossed Shambler (10th game) on the same finish
    assert "first_blood" in notified.get("alice", set())
    assert "shambler" in notified.get("bob", set())
    # Bob's bust and game-result claims happened in one click and are combined.
    assert [u for u, _view in p.notices].count("bob") == 1


def _scripted_three_brain_roll(monkeypatch):
    monkeypatch.setattr(
        service, "random", ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN])
    )


def _roll_rig_bank(fake_store, monkeypatch, p, game_id, user, brains):
    """Roll three brains for `user`, rig the turn to exactly `brains`, bank —
    the scripted way to land an exact big turn through the full service path."""
    _scripted_three_brain_roll(monkeypatch)
    service.action_roll(
        None, p, game_id, user, 0, fake_store.games[game_id]["turn_msg_ts"]
    )
    play_ref = p.posts[-1][2]
    fake_store.games[game_id]["turn"]["brains"] = brains
    service.action_bank(None, p, game_id, user, 1, play_ref)


def test_first_turn_thirteen_from_seat_zero_claims_fast_food_and_early_bird(
    fake_store, monkeypatch
):
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    # alice goes first and banks 14 on the game's opening turn
    _roll_rig_bank(fake_store, monkeypatch, p, game_id, "alice", 14)
    stats = fake_store.stats[("T1", "alice")]
    assert stats["first_turn_13"] == 1
    assert stats["first_seat_13"] == 1
    notified = {u: _unlock_keys((u, v)) for u, v in p.notices}
    assert {"fast_food", "early_bird"} <= notified.get("alice", set())
    # bob busts on his forced last turn; alice still wins the game
    monkeypatch.setattr(
        service, "random",
        ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, SHOTGUN]),
    )
    service.action_roll(
        None, p, game_id, "bob", 0, fake_store.games[game_id]["turn_msg_ts"]
    )
    assert fake_store.games[game_id]["status"] == "finished"
    assert fake_store.games[game_id]["winner"] == "alice"


def test_first_turn_thirteen_from_a_middle_seat_claims_only_fast_food(
    fake_store, monkeypatch
):
    # A 3-player game with bob in the middle seat: his first-turn 13 doesn't
    # make him the early bird, and carol's answer keeps it from being a snipe.
    p = FakePlatform()
    service.cmd_new(None, p, "T1", "C1", "alice")
    game_id = 1
    service.action_join(None, p, game_id, "bob")
    service.action_join(None, p, game_id, "carol")
    monkeypatch.setattr(
        service, "random", ScriptedRng([NO_SWAP, NO_SWAP, NO_SWAP])
    )
    service.action_start(None, p, game_id, "alice")
    # alice banks a modest opener, bob banks 13 on HIS first turn (seat 1)
    _scripted_three_brain_roll(monkeypatch)
    service.action_roll(
        None, p, game_id, "alice", 0, fake_store.games[game_id]["turn_msg_ts"]
    )
    play_ref = p.posts[-1][2]
    service.action_bank(None, p, game_id, "alice", 1, play_ref)  # alice -> 3
    _roll_rig_bank(fake_store, monkeypatch, p, game_id, "bob", 13)
    stats = fake_store.stats[("T1", "bob")]
    assert stats["first_turn_13"] == 1
    assert stats.get("first_seat_13", 0) == 0
    notified = {u: _unlock_keys((u, v)) for u, v in p.notices}
    assert "fast_food" in notified.get("bob", set())
    assert "early_bird" not in notified.get("bob", set())
    # carol answers with a modest bank; bob's 13 holds and he wins — but from
    # a middle seat, so no snipe (and alice triggered nothing)
    _scripted_three_brain_roll(monkeypatch)
    service.action_roll(
        None, p, game_id, "carol", 0, fake_store.games[game_id]["turn_msg_ts"]
    )
    play_ref = p.posts[-1][2]
    service.action_bank(None, p, game_id, "carol", 1, play_ref)  # carol -> 3
    assert fake_store.games[game_id]["winner"] == "bob"
    assert fake_store.stats[("T1", "bob")].get("snipe_wins", 0) == 0
    assert fake_store.stats[("T1", "bob")].get("overtake_wins", 0) == 0


def test_last_seat_first_to_thirteen_claims_one_shot_one_kill(
    fake_store, monkeypatch
):
    # bob sits last and is the first to 13: the game ends on his very bank and
    # nobody else ever got a chance — the snipe.
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    _scripted_three_brain_roll(monkeypatch)
    service.action_roll(
        None, p, game_id, "alice", 0, fake_store.games[game_id]["turn_msg_ts"]
    )
    play_ref = p.posts[-1][2]
    service.action_bank(None, p, game_id, "alice", 1, play_ref)  # alice -> 3
    _roll_rig_bank(fake_store, monkeypatch, p, game_id, "bob", 13)
    assert fake_store.games[game_id]["status"] == "finished"
    assert fake_store.games[game_id]["winner"] == "bob"
    assert fake_store.stats[("T1", "bob")]["snipe_wins"] == 1
    assert fake_store.stats[("T1", "alice")].get("snipe_wins", 0) == 0
    notified = {u: _unlock_keys((u, v)) for u, v in p.notices}
    bob_keys = notified.get("bob", set())
    assert "one_shot_one_kill" in bob_keys
    # banking exactly 13 on that sniped turn also crosses the 13-brain ladder
    assert "one_turn_wonder" in bob_keys and "brain_spree" in bob_keys


def test_overtaking_thirteen_claims_from_the_jaws_of_defeat(
    fake_store, monkeypatch
):
    # alice reaches 13 first and goes for the win; bob answers with 15 and
    # snatches it from her.
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    _roll_rig_bank(fake_store, monkeypatch, p, game_id, "alice", 13)
    g = fake_store.games[game_id]
    assert g["final_round"] and g["final_round_triggered_by"] == "alice"
    _roll_rig_bank(fake_store, monkeypatch, p, game_id, "bob", 15)
    assert fake_store.games[game_id]["status"] == "finished"
    assert fake_store.games[game_id]["winner"] == "bob"
    assert fake_store.stats[("T1", "bob")]["overtake_wins"] == 1
    assert fake_store.stats[("T1", "alice")].get("overtake_wins", 0) == 0
    # alice held the lead into her final turn and kept it to the end of the
    # round — no snipe for her either
    assert fake_store.stats[("T1", "alice")].get("snipe_wins", 0) == 0
    notified = {u: _unlock_keys((u, v)) for u, v in p.notices}
    assert "from_the_jaws_of_defeat" in notified.get("bob", set())


def test_holding_the_lead_home_claims_neither_snipe_nor_overtake(
    fake_store, monkeypatch
):
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    _roll_rig_bank(fake_store, monkeypatch, p, game_id, "alice", 13)
    # bob's forced last turn: he banks a modest 3 and the round closes
    _scripted_three_brain_roll(monkeypatch)
    service.action_roll(
        None, p, game_id, "bob", 0, fake_store.games[game_id]["turn_msg_ts"]
    )
    play_ref = p.posts[-1][2]
    service.action_bank(None, p, game_id, "bob", 1, play_ref)  # bob -> 3
    assert fake_store.games[game_id]["status"] == "finished"
    assert fake_store.games[game_id]["winner"] == "alice"
    assert fake_store.stats[("T1", "alice")].get("snipe_wins", 0) == 0
    assert fake_store.stats[("T1", "alice")].get("overtake_wins", 0) == 0
    notified = {u: _unlock_keys((u, v)) for u, v in p.notices}
    assert "one_shot_one_kill" not in notified.get("alice", set())
    assert "from_the_jaws_of_defeat" not in notified.get("alice", set())


def test_losing_a_heads_up_tiebreak_claims_first_loser(fake_store, monkeypatch):
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    # both reach 13 in round 1 -> heads-up tiebreak rounds
    _roll_rig_bank(fake_store, monkeypatch, p, game_id, "alice", 13)
    _roll_rig_bank(fake_store, monkeypatch, p, game_id, "bob", 13)
    g = fake_store.games[game_id]
    assert g["tiebreak"] and g["order"] == ["alice", "bob"]
    # tiebreak round: alice banks 3 more, bob busts on his opener
    _scripted_three_brain_roll(monkeypatch)
    service.action_roll(
        None, p, game_id, "alice", 0, fake_store.games[game_id]["turn_msg_ts"]
    )
    play_ref = p.posts[-1][2]
    service.action_bank(None, p, game_id, "alice", 1, play_ref)  # alice -> 16
    monkeypatch.setattr(
        service, "random",
        ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, SHOTGUN]),
    )
    service.action_roll(
        None, p, game_id, "bob", 0, fake_store.games[game_id]["turn_msg_ts"]
    )
    assert fake_store.games[game_id]["status"] == "finished"
    assert fake_store.games[game_id]["winner"] == "alice"
    assert fake_store.stats[("T1", "bob")]["heads_up_losses"] == 1
    assert fake_store.stats[("T1", "alice")].get("heads_up_losses", 0) == 0
    notified = {u: _unlock_keys((u, v)) for u, v in p.notices}
    assert "first_loser" in notified.get("bob", set())


def test_stoplight_first_roll_bust_claims_the_stoplight(fake_store, monkeypatch):
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    monkeypatch.setattr(
        service, "random",
        ScriptedRng([RED_DRAW, YELLOW_DRAW, GREEN_DRAW,
                     RED_SHOTGUN, SHOTGUN, SHOTGUN]),
    )
    service.action_roll(
        None, p, game_id, "alice", 0, fake_store.games[game_id]["turn_msg_ts"]
    )
    assert fake_store.stats[("T1", "alice")]["stoplight_busts"] == 1
    notified = {u: _unlock_keys((u, v)) for u, v in p.notices}
    assert "stoplight" in notified.get("alice", set())


def _bust_turn(monkeypatch):
    monkeypatch.setattr(
        service, "random",
        ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, SHOTGUN]),
    )


def _start_solo_game(fake_store, monkeypatch, p):
    service.cmd_new(None, p, "T1", "C1", "alice")
    game_id = max(fake_store.games)
    monkeypatch.setattr(service, "random", ScriptedRng([NO_SWAP]))
    service.action_start(None, p, game_id, "alice")
    return game_id


def _all_notified(p):
    notified = {}
    for user, view in p.notices:
        notified.setdefault(user, set()).update(_unlock_keys((user, view)))
    return notified


def test_three_zero_brain_turns_claims_vegetarian(fake_store, monkeypatch):
    # A solo game: nobody else's turns exist to intervene, so three busts in
    # a row are three zero-brain turns in a row.
    p = FakePlatform()
    game_id = _start_solo_game(fake_store, monkeypatch, p)
    for _ in range(2):
        _bust_turn(monkeypatch)
        service.action_roll(
            None, p, game_id, "alice", 0,
            fake_store.games[game_id]["turn_msg_ts"],
        )
    assert fake_store.stats[("T1", "alice")]["zero_brain_streak_best"] == 2
    assert "vegetarian" not in _all_notified(p).get("alice", set())
    _bust_turn(monkeypatch)
    service.action_roll(
        None, p, game_id, "alice", 0,
        fake_store.games[game_id]["turn_msg_ts"],
    )
    assert fake_store.stats[("T1", "alice")]["zero_brain_streak_best"] == 3
    assert "vegetarian" in _all_notified(p).get("alice", set())


def test_zero_brain_streak_bridges_across_games(fake_store, monkeypatch):
    # Two drought turns in a cancelled game plus one in the next game: the
    # streak lives in user_stats, so it bridges the boundary.
    p = FakePlatform()
    game_id = _start_solo_game(fake_store, monkeypatch, p)
    for _ in range(2):
        _bust_turn(monkeypatch)
        service.action_roll(
            None, p, game_id, "alice", 0,
            fake_store.games[game_id]["turn_msg_ts"],
        )
    assert fake_store.stats[("T1", "alice")]["zero_brain_streak_best"] == 2
    service.cmd_cancel(None, p, "T1", "C1", "alice")

    game_id = _start_solo_game(fake_store, monkeypatch, p)
    _bust_turn(monkeypatch)
    service.action_roll(
        None, p, game_id, "alice", 0,
        fake_store.games[game_id]["turn_msg_ts"],
    )
    assert fake_store.stats[("T1", "alice")]["zero_brain_streak_best"] == 3
    assert "vegetarian" in _all_notified(p).get("alice", set())


def test_a_banked_turn_resets_the_zero_brain_streak(fake_store, monkeypatch):
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    # alice busts (streak 1); bob takes his turn; alice banks real brains on
    # her next turn: streak resets, the best of 1 is kept
    _bust_turn(monkeypatch)
    service.action_roll(
        None, p, game_id, "alice", 0,
        fake_store.games[game_id]["turn_msg_ts"],
    )
    _scripted_three_brain_roll(monkeypatch)
    service.action_roll(
        None, p, game_id, "bob", 0,
        fake_store.games[game_id]["turn_msg_ts"],
    )
    play_ref = p.posts[-1][2]
    service.action_bank(None, p, game_id, "bob", 1, play_ref)  # bob -> 3
    _scripted_three_brain_roll(monkeypatch)
    service.action_roll(
        None, p, game_id, "alice", 0,
        fake_store.games[game_id]["turn_msg_ts"],
    )
    play_ref = p.posts[-1][2]
    service.action_bank(None, p, game_id, "alice", 1, play_ref)  # alice -> 3
    stats = fake_store.stats[("T1", "alice")]
    assert stats["zero_brain_streak_current"] == 0
    assert stats["zero_brain_streak_best"] == 1
    # bob's banked turn never started a streak
    assert fake_store.stats[("T1", "bob")].get("zero_brain_streak_best", 0) == 0


class MMFakePlatform(FakePlatform):
    """A FakePlatform whose achievement destination is Mattermost, so claims
    route to the durable outbox (achievement_notifications) instead of an inline
    Slack DM — used to assert one action enqueues one coalesced job."""

    def achievement_notification_destination(self, user_id):
        return {"platform": "mattermost", "server_id": 1, "recipient_id": user_id}


def test_mattermost_game_ending_bust_enqueues_one_coalesced_job(
    fake_store, monkeypatch
):
    # Codex v7 #2: a single Mattermost action that crosses badges in MULTIPLE
    # fold phases (bob's bust ends the game: shotgun_magnet in the bust phase,
    # shambler in the result phase) must enqueue exactly ONE outbox row with both
    # keys — not one row per phase — matching how Slack unions the action's keys.
    p = MMFakePlatform()
    service.cmd_new(None, p, "T1", "C1", "alice")
    game_id = 1
    service.action_join(None, p, game_id, "bob")
    monkeypatch.setattr(service, "random", ScriptedRng([NO_SWAP, NO_SWAP]))
    service.action_start(None, p, game_id, "alice")
    g = fake_store.games[game_id]
    g["players"][0]["score"] = 12  # alice about to win
    # bob is one bust from Shotgun Magnet (100 busts) and one game from Shambler
    # (10 games) — the bust phase crosses the first, the result phase the second.
    fake_store.stats[("T1", "alice")] = {"games": 5, "wins": 0}
    fake_store.stats[("T1", "bob")] = {"games": 9, "wins": 0, "busts": 99}
    turn_ref = g["turn_msg_ts"]

    monkeypatch.setattr(
        service, "random", ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN])
    )
    service.action_roll(None, p, game_id, "alice", 0, turn_ref)
    play_ref = p.posts[-1][2]
    service.action_bank(None, p, game_id, "alice", 1, play_ref)  # alice -> 15
    bob_turn_ref = fake_store.games[game_id]["turn_msg_ts"]
    monkeypatch.setattr(
        service, "random",
        ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, SHOTGUN]),
    )
    service.action_roll(None, p, game_id, "bob", 0, bob_turn_ref)  # bust ends game

    assert fake_store.games[game_id]["status"] == "finished"
    bob_jobs = [
        j for j in fake_store.achievement_notifications
        if j["recipient_id"] == "bob"
    ]
    assert len(bob_jobs) == 1, f"expected one coalesced job, got {bob_jobs}"
    # The single job unions keys crossed in different phases: shotgun_magnet
    # (bust phase, 100th bust) and shambler (result phase, 10th game).
    assert {"shotgun_magnet", "shambler"} <= set(bob_jobs[0]["achievement_keys"])


def test_already_earned_achievement_fires_no_notice(fake_store, monkeypatch):
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    # alice has long since earned both badges this bust could touch — Shotgun
    # Magnet (100 busts) and Faceplant (a first-roll bust) — and both are already
    # CLAIMED in user_achievements, so the atomic claim returns nothing new.
    fake_store.stats[("T1", "alice")] = {"busts": 150, "first_roll_busts": 5}
    fake_store.earned[("T1", "alice")] = {"shotgun_magnet": 1, "faceplant": 2}
    turn_ref = fake_store.games[game_id]["turn_msg_ts"]
    monkeypatch.setattr(
        service, "random",
        ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, SHOTGUN]),
    )
    service.action_roll(None, p, game_id, "alice", 0, turn_ref)
    assert p.notices == []  # already claimed — nothing new to DM


def test_concurrent_claims_of_the_same_badge_dm_once(fake_store, monkeypatch):
    # Two serialized writes around the same threshold return ownership only to
    # the transaction that crosses it. The service sends only returned keys.
    p = FakePlatform()
    start_two_player_game(fake_store, monkeypatch, p)
    fake_store.stats[("T1", "alice")] = {"busts": 99}
    destination = p.achievement_notification_destination("alice")
    first = fake_store.record_bust(
        None, "T1", "alice", None, False, 0, destination
    )
    second = fake_store.record_bust(
        None, "T1", "alice", None, False, 0, destination
    )
    service._notify_claimed_achievements(
        p, {"alice": first}, {"alice": destination}
    )
    service._notify_claimed_achievements(
        p, {"alice": second}, {"alice": destination}
    )
    magnet_dms = [n for n in p.notices if "shotgun_magnet" in _unlock_keys(n)]
    assert len(magnet_dms) == 1  # claimed once, DM'd once


def test_relockable_luck_badge_never_refires_after_net_luck_dips(fake_store, monkeypatch):
    # Cursed is derived from live net luck. Once claimed, a later lucky streak
    # that pulls net luck back above −25 must NOT relock it or re-fire its DM
    # (Codex finding 1).
    p = FakePlatform()
    start_two_player_game(fake_store, monkeypatch, p)
    gate = eng.MIN_LUCK_ROLLS_FOR_STATS  # any value; achievements gate is higher
    from zombiedice import achievements
    fake_store.stats[("T1", "alice")] = {
        "luck_outcome": -24.0, "luck_survival": 0.0,
        "luck_rolls": achievements.LUCK_ACHIEVEMENT_MIN_ROLLS + gate,
    }
    destination = p.achievement_notification_destination("alice")
    crossed = fake_store.record_luck(
        None, "T1", "alice", None,
        {"outcome": -2.0, "survival": 0.0, "rolls": 0},
        notification_destination=destination,
    )
    service._notify_claimed_achievements(
        p, {"alice": crossed}, {"alice": destination}
    )
    assert "cursed" in _unlock_keys(p.notices[-1])  # earned + DM'd once
    # net luck recovers back above the bar — value would relock the badge
    reversed_claims = fake_store.record_luck(
        None, "T1", "alice", None,
        {"outcome": 30.0, "survival": 0.0, "rolls": 0},
        notification_destination=destination,
    )
    before = len(p.notices)
    service._notify_claimed_achievements(
        p, {"alice": reversed_claims}, {"alice": destination}
    )
    assert len(p.notices) == before  # no re-fire
    # and it still shows earned in the display (persisted set unions in)
    earned = fake_store.earned_achievements(None, "T1", "alice")
    stats = fake_store.user_stats(None, "T1", "alice")
    r = {a["key"]: a for a in achievements.evaluate(stats, earned.keys())}
    assert r["cursed"]["earned"]


def test_cancel_after_a_rainbow_turn_persists_the_counter(fake_store, monkeypatch):
    # A turn cut short by cancellation after a rainbow roll still contributes
    # that counter — it can't be shed by cancelling (Codex finding 2).
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    turn_ref = fake_store.games[game_id]["turn_msg_ts"]
    # roll a rainbow (all three colors), all brains so the turn stays open
    monkeypatch.setattr(
        service, "random", ScriptedRng([GREEN, 0.5, 0.9, BRAIN, BRAIN, BRAIN])
    )
    service.action_roll(None, p, game_id, "alice", 0, turn_ref)
    assert fake_store.turn_achievements == []  # nothing folded yet — turn open
    service.cmd_cancel(None, p, "T1", "C1", "alice")
    assert fake_store.games[game_id]["status"] == "cancelled"
    # the pending turn's rainbow + roll count were recorded for the roller
    team, user, _username, delta = fake_store.turn_achievements[-1]
    assert (team, user) == ("T1", "alice")
    assert delta["rainbow_rolls"] == 1
    assert delta["max_turn_rolls"] == 1
    assert delta["cup_clears"] == 0  # a cancel keeps nothing
    # the counter is folded into the live mirror, and no DM fired (silent cancel)
    assert fake_store.stats[("T1", "alice")]["rainbow_rolls"] == 1
    assert "rainbow" in fake_store.earned[("T1", "alice")]
    assert fake_store.achievement_notifications == []
    assert p.notices == []


def test_a_notify_that_raises_does_not_break_game_flow(fake_store, monkeypatch):
    p = FakePlatform()
    p._fail_notify = True
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    fake_store.stats[("T1", "alice")] = {"busts": 99}  # will cross Shotgun Magnet
    turn_ref = fake_store.games[game_id]["turn_msg_ts"]
    monkeypatch.setattr(
        service, "random",
        ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, SHOTGUN]),
    )
    # the bust still finishes the turn and moves to bob despite notify raising
    service.action_roll(None, p, game_id, "alice", 0, turn_ref)
    assert fake_store.busts[-1][1] == "alice"
    assert p.posts[-1][1] == ("turn", game_id, False, "bob", 0)


def test_finish_passes_game_and_game_id_to_record_results(fake_store, monkeypatch):
    p = FakePlatform()
    service.cmd_new(None, p, "T1", "C1", "alice")
    game_id = 1
    monkeypatch.setattr(service, "random", ScriptedRng([NO_SWAP]))
    service.action_start(None, p, game_id, "alice")
    g = fake_store.games[game_id]
    g["players"][0]["score"] = 12
    turn_ref = g["turn_msg_ts"]
    monkeypatch.setattr(
        service, "random", ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN])
    )
    service.action_roll(None, p, game_id, "alice", 0, turn_ref)
    play_ref = p.posts[-1][2]
    service.action_bank(None, p, game_id, "alice", 1, play_ref)
    _team, _players, _winner, _usernames, game, gid = fake_store.results[-1]
    assert gid == game_id
    assert game is not None and game["winner"] == "alice"


def test_turn_folds_commit_before_any_network_io(fake_store, monkeypatch):
    # P2b: every counter fold (bust/luck/turn-counter and, on game-over, the
    # result fold) rides inside locked_game's transaction, so it must land
    # before finish_turn does any platform post/update. FakeStore folds
    # synchronously in-lock, so we snapshot the network-I/O count at each fold
    # and assert nothing was posted/updated for this action yet.
    p = FakePlatform()
    service.cmd_new(None, p, "T1", "C1", "alice")
    game_id = 1
    monkeypatch.setattr(service, "random", ScriptedRng([NO_SWAP]))
    service.action_start(None, p, game_id, "alice")
    g = fake_store.games[game_id]
    g["players"][0]["score"] = 12  # alice one bank from winning -> game_over
    turn_ref = g["turn_msg_ts"]

    baseline = {"io": None}
    real_results = fake_store.record_game_results

    def spy_results(*args, **kwargs):
        # at the moment the result fold runs, the game is already flipped to
        # 'finished' in the same locked step, and NO network I/O has happened
        baseline["io"] = len(p.posts) + len(p.updates)
        assert fake_store.games[game_id]["status"] == "finished"
        return real_results(*args, **kwargs)

    monkeypatch.setattr(fake_store, "record_game_results", spy_results)
    monkeypatch.setattr(
        service, "random", ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN])
    )
    service.action_roll(None, p, game_id, "alice", 0, turn_ref)
    play_ref = p.posts[-1][2]
    io_before_bank = len(p.posts) + len(p.updates)
    service.action_bank(None, p, game_id, "alice", 1, play_ref)

    # the result fold ran, and it ran before this action's network I/O
    assert baseline["io"] == io_before_bank
    # and the render/announce network I/O did happen afterward (turn-end +
    # game-over posts)
    assert len(p.posts) + len(p.updates) > io_before_bank


def test_bust_fold_and_state_change_are_one_atomic_step(fake_store, monkeypatch):
    # P2b: a bust's stats fold and the game-state change commit together. Via
    # FakeStore the fold is synchronous within locked_game, so after the action
    # both the bust tally AND the persisted claim reflect the single step.
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    fake_store.stats[("T1", "alice")] = {"busts": 99}  # crosses Shotgun Magnet
    turn_ref = fake_store.games[game_id]["turn_msg_ts"]
    monkeypatch.setattr(
        service, "random",
        ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, SHOTGUN]),
    )
    service.action_roll(None, p, game_id, "alice", 0, turn_ref)
    # the bust tally, the crossed claim, and the turn advance all landed together
    assert fake_store.stats[("T1", "alice")]["busts"] == 100
    assert "shotgun_magnet" in fake_store.earned[("T1", "alice")]
    assert eng.current_player_id(fake_store.games[game_id]) == "bob"


def _spy_fold_order(fake_store, monkeypatch):
    """Record the order of the team-lock acquire and the per-user stat folds by
    wrapping the store methods the turn transaction calls. Returns the shared
    event list; each entry is the method name. Used to assert the game-ending
    lock fires BEFORE the first fold — the ordering the real store's advisory
    lock relies on to avoid the concurrent-game-over deadlock (P2). Without this
    the service call sites could be deleted and the whole suite would stay green
    (the DB test hand-scripts the ordering and the fake's lock is a no-op)."""
    events = []
    for name in ("lock_team_results", "record_bust", "record_luck",
                 "record_turn_achievements", "record_game_results"):
        real = getattr(fake_store, name)

        def wrapper(*args, __name=name, __real=real, **kwargs):
            events.append(__name)
            return __real(*args, **kwargs)

        monkeypatch.setattr(fake_store, name, wrapper)
    return events


def test_game_ending_bank_locks_team_results_before_any_fold(fake_store, monkeypatch):
    # P2: a bank that ends the game must take the team result lock UP FRONT,
    # before the actor's per-user stat folds — else two same-team game-overs
    # sharing a player invert lock order and deadlock. Assert the lock is the
    # very first store call of the fold sequence.
    p = FakePlatform()
    service.cmd_new(None, p, "T1", "C1", "alice")
    game_id = 1
    monkeypatch.setattr(service, "random", ScriptedRng([NO_SWAP]))
    service.action_start(None, p, game_id, "alice")
    g = fake_store.games[game_id]
    g["players"][0]["score"] = 12  # one bank from winning -> game_over
    turn_ref = g["turn_msg_ts"]
    monkeypatch.setattr(
        service, "random", ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN])
    )
    service.action_roll(None, p, game_id, "alice", 0, turn_ref)
    play_ref = p.posts[-1][2]

    events = _spy_fold_order(fake_store, monkeypatch)
    service.action_bank(None, p, game_id, "alice", 1, play_ref)

    assert g["status"] == "finished"  # this bank really ended the game
    assert events, "no folds ran on the game-ending bank"
    assert events[0] == "lock_team_results", (
        f"lock must fire before the first fold; got {events}"
    )
    assert "record_game_results" in events  # the game-over result fold ran


def test_game_ending_bust_locks_team_results_before_any_fold(fake_store, monkeypatch):
    # P2, bust path: a bust ends the game only when final_round was set on a
    # prior turn. alice banks 13 (triggers final_round), then bob — last in the
    # order — busts, ending the game. That game-ending bust must also take the
    # team lock before the actor's bust/luck/turn folds.
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)  # order [alice, bob]
    g = fake_store.games[game_id]
    g["players"][0]["score"] = 12  # alice one bank from winning
    turn_ref = g["turn_msg_ts"]

    # alice rolls 3 brains -> 15 and banks: triggers final_round, hands off to bob
    monkeypatch.setattr(
        service, "random", ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN])
    )
    service.action_roll(None, p, game_id, "alice", 0, turn_ref)
    play_ref = p.posts[-1][2]
    service.action_bank(None, p, game_id, "alice", 1, play_ref)
    assert g["final_round"] and eng.current_player_id(g) == "bob"
    bob_turn_ref = p.posts[-1][2]

    # bob busts on his first roll — last player in the final round -> game_over
    monkeypatch.setattr(
        service, "random",
        ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, SHOTGUN]),
    )
    events = _spy_fold_order(fake_store, monkeypatch)
    service.action_roll(None, p, game_id, "bob", 0, bob_turn_ref)

    assert g["status"] == "finished"  # bob's bust ended the game
    assert events, "no folds ran on the game-ending bust"
    assert events[0] == "lock_team_results", (
        f"lock must fire before the first fold; got {events}"
    )
    assert "record_bust" in events  # bob's bust still folded


def test_non_game_ending_turn_does_not_lock_team_results(fake_store, monkeypatch):
    # Guard the guard: an ordinary (non-final) bust/bank must NOT take the team
    # lock — it's only acquired on the game_over path, so a mid-game turn keeps
    # running fully parallel with other teams' turns.
    p = FakePlatform()
    game_id = start_two_player_game(fake_store, monkeypatch, p)
    turn_ref = fake_store.games[game_id]["turn_msg_ts"]
    events = _spy_fold_order(fake_store, monkeypatch)
    monkeypatch.setattr(
        service, "random",
        ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, SHOTGUN]),
    )
    service.action_roll(None, p, game_id, "alice", 0, turn_ref)  # plain bust
    assert fake_store.games[game_id]["status"] == "active"
    assert "lock_team_results" not in events
    assert "record_bust" in events  # the bust still folded


def test_parse_new_command():
    assert service.parse_new_command("") == ("new", None)
    assert service.parse_new_command(None) == ("new", None)
    assert service.parse_new_command("new") == ("new", None)
    assert service.parse_new_command("4") == ("new", 4)
    assert service.parse_new_command("new 4") == ("new", 4)
    assert service.parse_new_command("NEW 5") == ("new", 5)
    assert service.parse_new_command("1") == ("new", None)  # below MIN_SLOTS
    assert service.parse_new_command("cancel") == ("cancel", None)
    assert service.parse_new_command("  nudge  ") == ("nudge", None)
    assert service.parse_new_command("rematch") == ("rematch", None)
    assert service.parse_new_command("reprompt") == ("reprompt", None)
