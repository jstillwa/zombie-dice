"""Refactor guardrails: SlackAdapter views must equal direct ui.* output, and
the text functions moved into ui.py must equal the pre-refactor literals."""

from slack_sdk.errors import SlackApiError

from zombiedice import engine as eng
from zombiedice import ui
from zombiedice.slack_platform import SlackAdapter

from conftest import ScriptedRng


def _newly_earned(before, after):
    """The earned-diff between two stats rows, as evaluate() dicts — a local
    stand-in for the removed achievements.newly_earned, just to feed unlock
    renderers in these tests (live unlocks flow via store claims, not this)."""
    from zombiedice import achievements

    before_earned = {a["key"] for a in achievements.evaluate(before) if a["earned"]}
    return [
        a for a in achievements.evaluate(after)
        if a["earned"] and a["key"] not in before_earned
    ]


def adapter():
    return SlackAdapter(client=None, respond=None, entrypoint_kind="slash")


def lobby_game():
    g = eng.new_game("T1", "C1", "U_A")
    eng.add_player(g, "U_B")
    return g


def active_game():
    g = lobby_game()
    eng.start_game(g, ScriptedRng([0.9, 0.9]))
    return g


def test_view_lobby_matches_ui():
    g = lobby_game()
    v = adapter().view_lobby(g, 5, initial=True)
    assert v["blocks"] == ui.lobby_blocks(g, 5)
    assert v["text"] == "Zombie Dice: <@U_A> started a game! Join the horde!"
    assert adapter().view_lobby(g, 5)["text"] == "Zombie Dice lobby updated"


def test_view_lobby_closed_matches_ui():
    g = active_game()
    v = adapter().view_lobby_closed(g, "game on! Turn order: <@U_A> → <@U_B>")
    assert v["blocks"] == ui.lobby_closed_blocks(
        g, "game on! Turn order: <@U_A> → <@U_B>"
    )
    assert v["text"] == "Zombie Dice game started"

    disbanded = lobby_game()
    disbanded["players"] = []
    disbanded["status"] = "cancelled"
    v = adapter().view_lobby_closed(disbanded, "everyone left, lobby disbanded.")
    assert v["blocks"] == ui.lobby_closed_blocks(
        disbanded, "everyone left, lobby disbanded."
    )
    assert v["text"] == "Zombie Dice lobby updated"


def test_view_turn_matches_ui():
    g = active_game()
    current = eng.current_player_id(g)
    v = adapter().view_turn(g, 5)
    assert v["blocks"] == ui.turn_blocks(g, 5)
    assert v["text"] == f"Zombie Dice: it's <@{current}>'s turn!"
    assert adapter().view_turn(g, 5, rolled=True)["text"] == (
        f"Zombie Dice: <@{current}> rolled!"
    )


def test_view_turn_end_matches_ui():
    g = active_game()
    history = [
        {"roll": 1, "results": [{"color": "green", "face": "brain"}],
         "cup": 10, "refilled": False},
        {"roll": 2, "results": [{"color": "red", "face": "shotgun"}],
         "cup": 8, "refilled": False},
    ]
    v = adapter().view_turn_end(g, "U_A", "outcome line", history, 2)
    assert v["blocks"] == ui.turn_end_blocks(g, "U_A", "outcome line", history, 2)
    assert v["text"] == "outcome line"


def test_view_game_over_matches_ui():
    g = active_game()
    g["status"] = "finished"
    g["winner"] = "U_A"
    g["players"][0]["score"] = 13
    v = adapter().view_game_over(g)
    assert v["blocks"] == ui.game_over_blocks(g)
    assert v["text"] == "Zombie Dice: <@U_A> wins!"


def test_view_cancelled_and_text_and_leaderboard_match_ui():
    g = lobby_game()
    v = adapter().view_cancelled(g, "U_B")
    assert v["blocks"] == ui.cancelled_blocks(g, "U_B")
    assert v["text"] == "Game cancelled"

    assert adapter().view_text("hello") == {"blocks": None, "text": "hello"}

    rows = [
        {"user_id": "U_A", "games": 3, "wins": 2, "brains": 30, "busts": 1,
         "best_turn": 6, "username": None}
    ]
    shame = [
        {"user_id": "U_A", "username": None, "first_roll_busts": 1,
         "lost_with_12": 0, "brains_dropped": 4}
    ]
    luck = {"luckiest": [], "cursed": []}
    odds = []
    v = adapter().view_leaderboard(rows, shame, luck=luck, odds_rows=odds)
    assert v["blocks"] == ui.leaderboard_blocks(
        rows, shame, luck=luck, odds_rows=odds
    )
    assert v["text"] == "Zombie Dice leaderboard"


def test_moved_texts_equal_previous_literals():
    assert ui.outcome_busted("U1", 2) == (
        ":boom::boom::boom: *BUSTED!* <@U1> takes three shotgun blasts "
        "and drops *2* brains. :skull:"
    )
    assert ui.outcome_banked("U1", 3, 7) == (
        ":bank: <@U1> banks *3* brains — *7* total."
    )
    assert ui.final_round_warning() == (
        " :rotating_light: Final round — last chance to beat them!"
    )
    assert ui.nudge_text("U1", " <https://x|Take your turn!>") == (
        "<@U1> :zombie: braaains are waiting — it's your roll!"
        " <https://x|Take your turn!>"
    )
    assert ui.nudge_text("U1", "") == (
        "<@U1> :zombie: braaains are waiting — it's your roll!"
    )
    assert ui.lobby_nudge_text("U1") == (
        "The game hasn't started — poke <@U1> to hit Start."
    )
    assert ui.cancel_ack_text() == "Game cancelled. :headstone:"


class FakeUsersClient:
    def __init__(self, user=None, fail=False):
        self._user = user
        self._fail = fail

    def users_info(self, user):
        if self._fail:
            raise SlackApiError("boom", {"error": "user_not_found"})
        return {"user": self._user}


def test_display_name_prefers_display_then_real_name():
    u = {
        "name": "jsmith",
        "real_name": "John Smith",
        "profile": {"display_name": "Johnny", "real_name": "John Smith"},
    }
    a = SlackAdapter(FakeUsersClient(u), None, "slash")
    assert a.display_name("U1") == "Johnny"

    u["profile"]["display_name"] = ""  # unset display names come back empty
    assert a.display_name("U1") == "John Smith"

    assert SlackAdapter(
        FakeUsersClient(fail=True), None, "slash"
    ).display_name("U1") is None


def test_text_hooks_delegate_to_ui():
    a = adapter()
    g = lobby_game()
    assert a.text_outcome_busted(g, "U1", 2) == ui.outcome_busted("U1", 2)
    assert a.text_outcome_banked(g, "U1", 3, 7) == ui.outcome_banked("U1", 3, 7)
    assert a.text_final_round_warning() == ui.final_round_warning()
    assert a.text_nudge(g, "U1", "") == ui.nudge_text("U1", "")
    assert a.text_lobby_nudge(g) == ui.lobby_nudge_text("U_A")
    assert a.text_cancel_ack() == ui.cancel_ack_text()
    assert a.mention(g, "U_9") == "<@U_9>"


def test_view_unlock_matches_ui():
    specs = _newly_earned(None, {"games": 1})
    v = adapter().view_unlock(specs)
    assert v["blocks"] == ui.unlock_blocks(specs)
    assert v["text"] == ui.unlock_fallback_text(specs)


class FakeDMClient:
    """Records conversations_open + chat_postMessage for notify() tests."""

    def __init__(self, fail=False):
        self._fail = fail
        self.opened = []
        self.posted = []

    def conversations_open(self, users):
        if self._fail:
            raise SlackApiError("boom", {"error": "missing_scope"})
        self.opened.append(users)
        return {"channel": {"id": f"D-{users}"}}

    def chat_postMessage(self, **kwargs):
        self.posted.append(kwargs)
        return {"ts": "1.0"}


def test_notify_opens_im_and_posts():
    client = FakeDMClient()
    a = SlackAdapter(client, None, "action")
    a.notify("U1", {"blocks": [{"b": 1}], "text": "unlocked"})
    assert client.opened == ["U1"]
    assert client.posted[0]["channel"] == "D-U1"
    assert client.posted[0]["text"] == "unlocked"


def test_notify_swallows_missing_scope_error():
    client = FakeDMClient(fail=True)
    a = SlackAdapter(client, None, "action")
    a.notify("U1", {"blocks": None, "text": "unlocked"})  # must not raise
    assert client.posted == []


def test_help_text_lists_achievements_subcommand():
    assert "/zd achievements" in ui.HELP_TEXT
