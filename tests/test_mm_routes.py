"""Mattermost blueprint tests: token/secret auth, response-capturing action
flow, and self-serve registration — Flask test client, mocked MMClient."""

import pytest
from flask import Flask

from zombiedice import engine as eng
from zombiedice import service
from zombiedice.mattermost import routes
from zombiedice.mattermost.client import MMApiError

from conftest import ScriptedRng

BRAIN, GREEN, SHOTGUN, NO_SWAP = 0.0, 0.0, 0.55, 0.9


class FakeMMClient:
    fail_create = False
    fail_me = False
    instances = []
    direct_calls = []

    def __init__(self, base_url, bot_token):
        self.base_url = base_url
        self.bot_token = bot_token
        self.created = []
        self.updated = []
        type(self).instances.append(self)

    def create_post(self, channel_id, message, props=None):
        if type(self).fail_create:
            raise MMApiError("forbidden", status_code=403)
        self.created.append((channel_id, message, props))
        return {"id": f"post{len(self.created)}"}

    def update_post(self, post_id, message, props=None):
        self.updated.append((post_id, message, props))
        return {"id": post_id}

    def create_direct_channel(self, user_a, user_b):
        type(self).direct_calls.append((user_a, user_b))
        return {"id": f"dm-{user_a}-{user_b}"}

    def get_user(self, user_id):
        return {"id": user_id, "username": f"user-{user_id}", "roles": "system_user"}

    def get_me(self):
        if type(self).fail_me:
            raise MMApiError("invalid token", status_code=401)
        return {"id": "BOT1", "username": "zombiedice"}


REGISTER_KEY = "test-register-secret"


@pytest.fixture
def web(monkeypatch, fake_store):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://zd.example.com")
    monkeypatch.setattr(routes, "get_db", lambda: "fake-db")
    monkeypatch.setattr(routes, "MMClient", FakeMMClient)
    # Enable self-serve registration for the tests (it's fail-closed by default).
    monkeypatch.setattr(routes, "MM_REGISTER_SECRET", REGISTER_KEY)
    FakeMMClient.instances = []
    FakeMMClient.direct_calls = []
    FakeMMClient.fail_create = False
    FakeMMClient.fail_me = False
    app = Flask(__name__)
    app.register_blueprint(routes.mm_bp)
    return app.test_client()


def seed_server(fake_store):
    return fake_store.upsert_mm_server(
        None, "mm.example.com", "https://mm.example.com",
        "cmdtok", "bottok", "BOT1", "sekret",
    )


TEAM_KEY = "mm:mm.example.com:T1"


def slash(web, text, token="cmdtok", user_id="U_alice", user_name="alice"):
    return web.post("/mattermost/command", data={
        "token": token,
        "team_id": "T1",
        "team_domain": "main",
        "channel_id": "C1",
        "user_id": user_id,
        "user_name": user_name,
        "text": text,
    })


def action(web, ctx, user_id="U_bob", post_id="p1"):
    context = {"s": 1, "k": "sekret", "g": 1, **ctx}
    return web.post("/mattermost/actions", json={
        "user_id": user_id,
        "post_id": post_id,
        "channel_id": "C1",
        "team_id": "T1",
        "context": context,
    })


def seed_lobby(fake_store):
    g = eng.new_game(TEAM_KEY, "C1", "U_alice")
    g["usernames"] = {"U_alice": "alice"}
    g["mm_team_domain"] = "main"
    g["mm_server_id"] = 1
    g["platform"] = "mattermost"
    g["lobby_msg_ts"] = "p1"
    fake_store.games[1] = g
    fake_store.next_id = 2
    return g


def seed_active(fake_store):
    g = seed_lobby(fake_store)
    eng.add_player(g, "U_bob")
    g["usernames"]["U_bob"] = "bob"
    eng.start_game(g, ScriptedRng([NO_SWAP, NO_SWAP]))  # order: alice, bob
    g["turn_msg_ts"] = "tp1"
    return g


def seed_finished(fake_store):
    g = seed_active(fake_store)
    g["status"] = "finished"
    g["winner"] = "U_alice"
    return g


# ---------- auth ----------


def test_command_rejects_bad_token(web, fake_store):
    seed_server(fake_store)
    assert slash(web, "help", token="forged").status_code == 401
    assert slash(web, "help", token="").status_code == 401


def test_actions_reject_bad_secret_without_touching_the_game(
    web, fake_store, monkeypatch
):
    seed_server(fake_store)
    seed_lobby(fake_store)
    calls = []
    monkeypatch.setattr(routes.service, "action_join",
                        lambda *a, **k: calls.append(a))
    res = action(web, {"a": "zd_join", "k": "forged"})
    assert res.status_code == 401
    assert calls == []
    res = action(web, {"a": "zd_join", "s": 999})
    assert res.status_code == 401
    assert calls == []


# ---------- slash command ----------


def test_help_and_rules_are_ephemeral(web, fake_store):
    seed_server(fake_store)
    res = slash(web, "help")
    assert res.status_code == 200
    body = res.get_json()
    assert body["response_type"] == "ephemeral"
    assert "Zombie Dice" in body["text"]
    assert ":zombie:" not in body["text"]

    assert "13 brains" in slash(web, "rules").get_json()["text"]


def test_new_creates_mm_keyed_game_and_posts_lobby(web, fake_store):
    seed_server(fake_store)
    res = slash(web, "")
    assert res.status_code == 200 and res.data == b""

    state = fake_store.games[1]
    assert state["team_id"] == TEAM_KEY
    assert state["platform"] == "mattermost"
    assert state["mm_server_id"] == 1
    assert state["mm_team_domain"] == "main"
    assert state["usernames"] == {"U_alice": "alice"}
    assert state["lobby_msg_ts"] == "post1"

    client = FakeMMClient.instances[0]
    channel, message, props = client.created[0]
    assert channel == "C1" and "@alice" in message
    actions = props["attachments"][0]["actions"]
    assert {a["integration"]["context"]["a"] for a in actions} == {
        "zd_join", "zd_leave", "zd_rules", "zd_start", "zd_cancel",
    }


def test_rematch_auto_starts_with_last_games_players(web, fake_store, monkeypatch):
    seed_server(fake_store)
    seed_finished(fake_store)
    monkeypatch.setattr(service, "random", ScriptedRng([NO_SWAP, NO_SWAP]))
    res = slash(web, "rematch", user_id="U_carol", user_name="carol")
    assert res.status_code == 200 and res.data == b""

    state = fake_store.games[2]
    assert state["status"] == "active"
    assert state["started_by"] == "U_carol"
    assert state["order"] == ["U_carol", "U_alice", "U_bob"]
    assert state["usernames"] == {"U_alice": "alice", "U_bob": "bob", "U_carol": "carol"}

    # no lobby is posted — straight to the "rematch!" announcement, then the
    # first turn prompt, both over REST
    client = FakeMMClient.instances[-1]
    channel, announce, _props = client.created[0]
    assert channel == "C1" and "rematch!" in announce and "@alice" in announce
    _channel, turn_message, _props = client.created[1]
    assert "round 1" in turn_message
    assert state["turn_msg_ts"] == "post2"


def test_rematch_without_prior_game_is_ephemeral(web, fake_store):
    seed_server(fake_store)
    body = slash(web, "rematch").get_json()
    assert body["response_type"] == "ephemeral"
    assert "No previous game" in body["text"]


def test_new_cant_post_returns_invite_help_and_frees_channel(web, fake_store):
    seed_server(fake_store)
    FakeMMClient.fail_create = True
    body = slash(web, "").get_json()
    assert body["response_type"] == "ephemeral"
    assert "/invite @zombiedice" in body["text"]
    assert fake_store.games == {}


def test_reprompt_resends_lobby_as_a_fresh_post(web, fake_store):
    seed_server(fake_store)
    seed_lobby(fake_store)
    res = slash(web, "reprompt")
    assert res.status_code == 200 and res.data == b""
    client = FakeMMClient.instances[-1]
    channel, message, _props = client.created[-1]
    assert channel == "C1" and "@alice" in message
    assert fake_store.games[1]["lobby_msg_ts"] == "post1"


def test_reprompt_resends_turn_as_a_fresh_post(web, fake_store):
    seed_server(fake_store)
    seed_active(fake_store)
    res = slash(web, "reprompt")
    assert res.status_code == 200 and res.data == b""
    client = FakeMMClient.instances[-1]
    _channel, message, _props = client.created[-1]
    assert "round 1" in message
    assert fake_store.games[1]["turn_msg_ts"] == "post1"


def test_reprompt_without_a_game_is_ephemeral(web, fake_store):
    seed_server(fake_store)
    body = slash(web, "reprompt").get_json()
    assert body["response_type"] == "ephemeral"
    assert "No game running" in body["text"]


def test_stats_uses_username(web, fake_store):
    seed_server(fake_store)
    fake_store.stats[(TEAM_KEY, "U_alice")] = {
        "games": 2, "wins": 1, "brains": 15, "busts": 1, "best_turn": 5,
    }
    body = slash(web, "stats").get_json()
    assert "@alice" in body["text"] and "**1**" in body["text"]


def test_achievements_is_ephemeral_and_secret_aware(web, fake_store):
    seed_server(fake_store)
    fake_store.stats[(TEAM_KEY, "U_alice")] = {
        "games": 5, "wins": 1, "brains": 20, "busts": 3, "best_turn": 6,
    }
    body = slash(web, "achievements").get_json()
    assert body["response_type"] == "ephemeral"
    assert "Achievements for @alice" in body["text"]
    assert "**First Blood** ✅" in body["text"]  # earned
    assert "🔒 **???**" in body["text"]  # a secret stays hidden
    assert ":zombie:" not in body["text"]  # no Slack shortcodes


def test_help_lists_achievements_subcommand(web, fake_store):
    seed_server(fake_store)
    assert "/zd achievements" in slash(web, "help").get_json()["text"]


def test_leaderboard_posts_to_channel(web, fake_store):
    seed_server(fake_store)
    fake_store.board[TEAM_KEY] = [
        {"user_id": "U_alice", "username": "alice", "wins": 3, "brains": 30,
         "busts": 2, "games": 4, "best_turn": 6},
    ]
    fake_store.shame[TEAM_KEY] = [
        {"user_id": "U_bob", "username": "bob", "first_roll_busts": 2,
         "lost_with_12": 1},
    ]
    res = slash(web, "leaderboard")
    assert res.status_code == 200
    channel, message, props = FakeMMClient.instances[0].created[0]
    assert "Hall of Fame" in message and "@alice" in message
    att = props["attachments"][0]
    assert "Wall of Shame" in att["title"] and "@bob" in att["text"]
    assert att["thumb_url"].endswith("/static/evildead_ash.png")


# ---------- button actions ----------


def test_join_returns_in_place_update(web, fake_store):
    seed_server(fake_store)
    seed_lobby(fake_store)
    res = action(web, {"a": "zd_join"}, user_id="U_bob", post_id="p1")
    body = res.get_json()
    assert "update" in body
    assert "@user-U_bob" in body["update"]["message"]
    assert body["update"]["props"]["attachments"][0]["actions"]
    assert fake_store.games[1]["usernames"]["U_bob"] == "user-U_bob"
    # the lobby edit rode the HTTP response; nothing went over REST
    assert all(c.updated == [] for c in FakeMMClient.instances)


def test_slots_slash_autostarts_on_filling_join(web, fake_store, monkeypatch):
    seed_server(fake_store)
    assert slash(web, "2").status_code == 200
    assert fake_store.games[1]["slots"] == 2

    monkeypatch.setattr(service, "random", ScriptedRng([NO_SWAP]))
    # the slash created the lobby as post "post1"; the Join click rides on it
    res = action(web, {"a": "zd_join"}, user_id="U_bob", post_id="post1")
    g = fake_store.games[1]
    assert g["status"] == "active"
    # the lobby closes in place (rides the click response) and the first turn
    # post lands over REST — nobody had to hit Start
    body = res.get_json()
    assert "game on!" in body["update"]["message"]
    _channel, message, _props = FakeMMClient.instances[-1].created[-1]
    assert "round 1" in message


def test_rules_button_returns_ephemeral_without_touching_the_game(web, fake_store):
    seed_server(fake_store)
    g = seed_lobby(fake_store)
    before = dict(g)
    res = action(web, {"a": "zd_rules"}, user_id="U_bob", post_id="p1")
    body = res.get_json()
    assert "update" not in body  # lobby message is left untouched
    assert "13 brains" in body["ephemeral_text"]
    assert "6 green" in body["ephemeral_text"]
    assert "carry" in body["ephemeral_text"]
    assert fake_store.games[1] == before  # no state mutation


def test_wrong_turn_roll_returns_ephemeral_text(web, fake_store):
    seed_server(fake_store)
    seed_active(fake_store)
    res = action(web, {"a": "zd_roll", "r": 0}, user_id="U_bob", post_id="tp1")
    body = res.get_json()
    assert "update" not in body
    assert body["ephemeral_text"] == (
        "Patience, zombie — it's @alice's turn, not yours."
    )


def test_first_roll_spawns_new_turn_post(web, fake_store, monkeypatch):
    seed_server(fake_store)
    seed_active(fake_store)
    monkeypatch.setattr(
        service, "random", ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN])
    )
    res = action(web, {"a": "zd_roll", "r": 0}, user_id="U_alice", post_id="tp1")
    body = res.get_json()
    # the clicked prompt is left behind; the turn play lands in a fresh post
    assert "update" not in body
    channel, message, props = FakeMMClient.instances[-1].created[-1]
    assert "Roll 1:" in message
    actions = [a for att in props["attachments"] for a in att.get("actions", [])]
    assert {a["integration"]["context"]["a"] for a in actions} == {
        "zd_roll", "zd_bank",
    }
    assert all(a["integration"]["context"]["r"] == 1 for a in actions)
    assert fake_store.games[1]["turn_msg_ts"] == "post1"


def test_subsequent_roll_updates_clicked_post_in_place(web, fake_store, monkeypatch):
    seed_server(fake_store)
    g = seed_active(fake_store)
    monkeypatch.setattr(
        service, "random",
        ScriptedRng([GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN,
                     GREEN, GREEN, GREEN, BRAIN, BRAIN, BRAIN]),
    )
    # first roll moves the turn onto its own post...
    action(web, {"a": "zd_roll", "r": 0}, user_id="U_alice", post_id="tp1")
    play_post = g["turn_msg_ts"]
    assert play_post == "post1"

    # ...and rolling again edits that post in place
    res = action(web, {"a": "zd_roll", "r": 1}, user_id="U_alice",
                 post_id=play_post)
    body = res.get_json()
    assert "Roll 2:" in body["update"]["message"]
    atts = body["update"]["props"]["attachments"]
    actions = [a for att in atts for a in att.get("actions", [])]
    assert all(a["integration"]["context"]["r"] == 2 for a in actions)


def test_stale_double_click_returns_empty_response(web, fake_store):
    seed_server(fake_store)
    seed_active(fake_store)
    res = action(web, {"a": "zd_roll", "r": 4}, user_id="U_alice", post_id="tp1")
    assert res.get_json() == {}


def test_unlock_action_queues_dm_without_opening_direct_channel(
    web, fake_store, monkeypatch
):
    seed_server(fake_store)
    seed_active(fake_store)
    fake_store.stats[(TEAM_KEY, "U_alice")] = {"busts": 99}
    monkeypatch.setattr(
        service, "random",
        ScriptedRng([GREEN, GREEN, GREEN, SHOTGUN, SHOTGUN, SHOTGUN]),
    )

    res = action(
        web, {"a": "zd_roll", "r": 0}, user_id="U_alice", post_id="tp1"
    )

    assert res.status_code == 200
    assert FakeMMClient.direct_calls == []
    jobs = fake_store.achievement_notifications
    assert len(jobs) == 1
    assert jobs[0]["recipient_id"] == "U_alice"
    assert "shotgun_magnet" in jobs[0]["achievement_keys"]


# ---------- registration ----------


def test_register_form_shows_command_url(web, fake_store):
    res = web.get(f"/mattermost/register?key={REGISTER_KEY}")
    assert res.status_code == 200
    assert b"https://zd.example.com/mattermost/command" in res.data
    # the secret is threaded into the form so the POST carries it
    assert f'name="key" value="{REGISTER_KEY}"'.encode() in res.data


def test_register_validates_and_preserves_secret_on_reregister(web, fake_store):
    res = web.post("/mattermost/register", data={
        "key": REGISTER_KEY,
        "server_url": "https://mm.example.com",
        "command_token": "cmdtok",
        "bot_token": "bottok",
    })
    assert res.status_code == 200
    assert b"/mattermost/command" in res.data
    assert b"@zombiedice" in res.data
    server = fake_store.mm_servers[1]
    assert server["host"] == "mm.example.com"
    assert server["bot_user_id"] == "BOT1"
    original_secret = server["callback_secret"]

    res = web.post("/mattermost/register", data={
        "key": REGISTER_KEY,
        "server_url": "mm.example.com",  # scheme-less form input
        "command_token": "rotated-cmdtok",
        "bot_token": "new-bottok",
    })
    assert res.status_code == 200
    server = fake_store.mm_servers[1]
    assert len(fake_store.mm_servers) == 1
    assert server["command_token"] == "rotated-cmdtok"
    assert server["bot_token"] == "new-bottok"
    assert server["callback_secret"] == original_secret


def test_register_rejects_bad_bot_token(web, fake_store):
    FakeMMClient.fail_me = True
    res = web.post("/mattermost/register", data={
        "key": REGISTER_KEY,
        "server_url": "https://mm.example.com",
        "command_token": "cmdtok",
        "bot_token": "wrong",
    })
    assert b"verify the bot token" in res.data
    assert fake_store.mm_servers == {}


def test_register_requires_secret(web, fake_store):
    # GET without a key, or with a wrong one, never renders the form.
    assert web.get("/mattermost/register").status_code == 401
    assert web.get("/mattermost/register?key=nope").status_code == 401
    # POST without a key, or with a wrong one, never reaches validation/upsert.
    res = web.post("/mattermost/register", data={
        "server_url": "https://mm.example.com",
        "command_token": "cmdtok",
        "bot_token": "bottok",
    })
    assert res.status_code == 401
    res = web.post("/mattermost/register", data={
        "key": "wrong",
        "server_url": "https://mm.example.com",
        "command_token": "cmdtok",
        "bot_token": "bottok",
    })
    assert res.status_code == 401
    assert fake_store.mm_servers == {}
    # With the right key, the existing success path runs.
    res = web.get(f"/mattermost/register?key={REGISTER_KEY}")
    assert res.status_code == 200
    res = web.post("/mattermost/register", data={
        "key": REGISTER_KEY,
        "server_url": "https://mm.example.com",
        "command_token": "cmdtok",
        "bot_token": "bottok",
    })
    assert res.status_code == 200
    assert fake_store.mm_servers[1]["host"] == "mm.example.com"


def test_register_rejects_non_ascii_key(web, fake_store):
    # A non-ASCII ?key= / form value must clean-401, not 500: hmac.compare_digest
    # raises TypeError on str operands with code points above U+00FF, so the
    # _secret_matches helper encodes to bytes first.
    res = web.get("/mattermost/register?key=kéy")
    assert res.status_code == 401
    res = web.post("/mattermost/register", data={
        "key": "kéy",
        "server_url": "https://mm.example.com",
        "command_token": "cmdtok",
        "bot_token": "bottok",
    })
    assert res.status_code == 401
    assert fake_store.mm_servers == {}


def test_actions_reject_non_ascii_secret(web, fake_store, monkeypatch):
    # Guards the pre-existing callback-secret site: the server is found by id, so
    # the non-ASCII secret reaches _secret_matches — pre-fix compare_digest would
    # 500; now it 401s cleanly without touching the game.
    seed_server(fake_store)
    seed_lobby(fake_store)
    calls = []
    monkeypatch.setattr(routes.service, "action_join",
                        lambda *a, **k: calls.append(a))
    res = action(web, {"a": "zd_join", "k": "sékret"})
    assert res.status_code == 401
    assert calls == []


def test_register_disabled_without_env(web, fake_store, monkeypatch):
    # With no secret configured, registration is fail-closed on both methods.
    monkeypatch.setattr(routes, "MM_REGISTER_SECRET", None)
    assert web.get("/mattermost/register").status_code == 403
    res = web.post("/mattermost/register", data={
        "server_url": "https://mm.example.com",
        "command_token": "cmdtok",
        "bot_token": "bottok",
    })
    assert res.status_code == 403
    assert fake_store.mm_servers == {}
