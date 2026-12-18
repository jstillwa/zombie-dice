"""Mattermost renderer tests: @username mentions, literal unicode emoji (no
Slack shortcodes), button integration contexts, terminal views without
actions."""

import re

import pytest

from zombiedice import engine as eng
from zombiedice.mattermost import render

from conftest import ScriptedRng

SERVER = {"id": 7, "callback_secret": "sekret", "base_url": "https://mm.example.com"}

SHORTCODE = re.compile(r":[a-z0-9_+'-]+:")


@pytest.fixture(autouse=True)
def base_url(monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://zd.example.com")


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


def lobby_game():
    g = eng.new_game("mm:mm.example.com:T1", "C1", "U_A")
    eng.add_player(g, "U_B")
    g["usernames"] = {"U_A": "alice", "U_B": "bob"}
    g["mm_team_domain"] = "main"
    return g


def active_game():
    g = lobby_game()
    eng.start_game(g, ScriptedRng([0.9, 0.9]))
    return g


def all_display_text(view):
    parts = [view.message]
    for a in view.props.get("attachments", []):
        parts.append(a.get("text", ""))
        for action in a.get("actions", []):
            parts.append(action["name"])
    return "\n".join(parts)


def all_views():
    g = active_game()
    g["turn"]["rolls"] = 1
    g["turn"]["brains"] = 1
    g["turn"]["last_roll"] = [
        {"color": "green", "face": "brain"},
        {"color": "yellow", "face": "shotgun"},
        {"color": "red", "face": "runner"},
    ]
    g["turn"]["history"] = [
        {"roll": 1, "results": g["turn"]["last_roll"], "cup": 10, "refilled": True},
    ]
    finished = active_game()
    finished["status"] = "finished"
    finished["winner"] = "U_A"
    finished["players"][0]["score"] = 13
    return [
        render.lobby(SERVER, lobby_game(), 9),
        render.lobby_closed(lobby_game(), "game on! Turn order: @alice → @bob"),
        render.turn(SERVER, g, 9),
        render.turn_end(g, "U_A", render.outcome_banked(g, "U_A", 3, 5),
                        g["turn"]["history"], 1),
        render.game_over(finished),
        render.cancelled(lobby_game(), "U_A"),
        render.leaderboard([{"user_id": "U_A", "username": "alice", "wins": 1,
                             "brains": 10, "busts": 0}]),
        render.leaderboard(
            [{"user_id": "U_A", "username": "alice", "wins": 1,
              "brains": 10, "busts": 0}],
            [{"user_id": "U_B", "username": "bob", "first_roll_busts": 2,
              "lost_with_12": 1}],
            luck={"luckiest": [{"user_id": "U_A", "username": "alice",
                               "net_luck": 4.2}],
                  "cursed": [{"user_id": "U_B", "username": "bob",
                             "net_luck": -3.1}]},
            odds_rows=[{"user_id": "U_A", "username": "alice", "best_odds": 1 / 64,
                        "snapshot": {"shotguns": 2, "brains": 5,
                                     "cup": {"green": 0, "yellow": 0, "red": 3},
                                     "banked": 7}}],
        ),
        render.MMView(render.HELP_TEXT),
        render.MMView(render.RULES_TEXT),
        render.MMView(render.expired_text()),
        render.MMView(render.stats_text("alice", {
            "games": 12, "wins": 1, "brains": 10, "busts": 0, "best_turn": 5,
            "luck_outcome": 2.0, "luck_survival": 3.0, "luck_rolls": 80})),
        render.MMView(render.nudge_text(active_game(), "U_A", " [Take your turn!](https://mm.example.com/main/pl/p1)")),
        render.MMView(render.lobby_nudge_text(lobby_game())),
        render.MMView(render.cancel_ack_text()),
        render.MMView(render.outcome_busted(active_game(), "U_A", 2)),
        render.MMView(render.final_round_warning()),
        render.MMView(render.achievements_text("alice", {
            "games": 5, "wins": 1, "brains": 20, "busts": 3, "best_turn": 6})),
        render.MMView(render.unlock_text(
            [{"emoji": "🩸", "name": "First Blood",
              "description": "Win your first game"}])),
    ]


def test_mentions_use_usernames_with_raw_id_fallback():
    g = lobby_game()
    assert render.mention(g, "U_A") == "@alice"
    assert render.mention(g, "U_unknown") == "U_unknown"
    assert render.mention(g, "U_unknown", {"U_unknown": "carol"}) == "@carol"
    assert "@alice" in render.lobby(SERVER, g, 9).message

    no_names = eng.new_game("T", "C", "U_X")
    assert render.mention(no_names, "U_X") == "U_X"


def test_scoreboard_plain_names_but_header_mention():
    g = active_game()
    view = render.turn(SERVER, g, 9)
    scores = view.props["attachments"][-1]["text"]
    assert scores.startswith("Scores:")
    assert "@alice" not in scores and "@bob" not in scores
    assert "alice" in scores and "bob" in scores
    assert "@alice" in view.message  # header still pings the current player

    # no stored name → raw id, still no @
    bare = eng.new_game("T", "C", "U_X")
    eng.start_game(bare, ScriptedRng([]))
    bare_scores = render.turn(SERVER, bare, 9).props["attachments"][-1]["text"]
    assert "U_X" in bare_scores and "@U_X" not in bare_scores


def test_no_slack_shortcodes_anywhere():
    for view in all_views():
        text = all_display_text(view)
        assert not SHORTCODE.search(text), f"shortcode leaked into: {text!r}"


def test_lobby_button_contexts():
    view = render.lobby(SERVER, lobby_game(), 9)
    actions = view.props["attachments"][0]["actions"]
    assert [a["name"] for a in actions] == [
        "🧟 Join", "Leave", "📖 Rules", "🎲 Start game", "Cancel",
    ]
    for a in actions:
        assert a["integration"]["url"] == "https://zd.example.com/mattermost/actions"
        assert a["type"] == "button"
        assert a["id"].isalnum()  # MM's click route 404s on non-alnum ids
        ctx = a["integration"]["context"]
        assert set(ctx) == {"s", "k", "a", "g"}
        assert ctx["s"] == 7 and ctx["k"] == "sekret" and ctx["g"] == 9
    assert {a["integration"]["context"]["a"] for a in actions} == {
        "zd_join", "zd_leave", "zd_rules", "zd_start", "zd_cancel",
    }


def test_turn_buttons_carry_rolls_and_bank_appears_after_first_roll():
    g = active_game()
    view = render.turn(SERVER, g, 9)
    # before the first roll: a single attachment with just Roll
    assert len(view.props["attachments"]) == 1
    actions = view.props["attachments"][0]["actions"]
    assert [a["integration"]["context"]["a"] for a in actions] == ["zd_roll"]
    assert actions[0]["integration"]["context"]["r"] == 0
    assert set(actions[0]["integration"]["context"]) == {"s", "k", "a", "g", "r"}

    g["turn"]["rolls"] = 2
    g["turn"]["brains"] = 4
    view = render.turn(SERVER, g, 9)
    atts = view.props["attachments"]
    # Bank now leads in its own green-accented attachment, Roll sits below it
    assert atts[0]["color"]  # highlighted background accent
    flat = [a for att in atts for a in att.get("actions", [])]
    assert [a["integration"]["context"]["a"] for a in flat] == ["zd_bank", "zd_roll"]
    assert flat[0]["name"] == "🏦 Bank 4 brains"
    assert all(a["integration"]["context"]["r"] == 2 for a in flat)


def test_turn_and_turn_end_show_roll_history_with_cup_counts():
    g = active_game()
    t = g["turn"]
    roll1 = [{"color": "green", "face": "brain"},
             {"color": "yellow", "face": "runner"}]
    roll2 = [{"color": "red", "face": "shotgun"}]
    t["rolls"] = 2
    t["brains"] = 1
    t["last_roll"] = roll2
    t["history"] = [
        {"roll": 1, "results": roll1, "cup": 10, "refilled": True},
        {"roll": 2, "results": roll2, "cup": 8, "refilled": False},
    ]

    msg = render.turn(SERVER, g, 9).message
    assert "Roll 1:  🟩🧠  🟨🦶   ·   ♻️ cup: 10" in msg
    assert "**Roll 2:**  🟥💥" in msg  # latest roll stands out, no cup suffix

    end = render.turn_end(g, "U_A", "outcome", t["history"], 1).message
    assert "Roll 1:  🟩🧠  🟨🦶   ·   ♻️ cup: 10" in end
    assert "**Roll 2:**  🟥💥" in end
    assert end.index("**Roll 2:**") < end.index("outcome")

    # first roll of a turn has no history lines above it
    t["rolls"] = 1
    t["last_roll"] = roll1
    t["history"] = t["history"][:1]
    assert "cup:" not in render.turn(SERVER, g, 9).message


def test_terminal_views_have_no_actions():
    g = active_game()
    finished = active_game()
    finished["status"] = "finished"
    finished["winner"] = "U_A"
    terminal = [
        render.turn_end(g, "U_A", "outcome", [], 1),
        render.lobby_closed(g, "game on!"),
        render.cancelled(g, "U_A"),
        render.game_over(finished),
    ]
    for view in terminal:
        assert "attachments" in view.props  # props are replaced on update
        for a in view.props["attachments"]:
            assert "actions" not in a


def test_leaderboard_username_fallback():
    rows = [
        {"user_id": "U_A", "username": "alice", "wins": 2, "brains": 20, "busts": 1},
        {"user_id": "U_B", "username": None, "wins": 1, "brains": 10, "busts": 0},
    ]
    msg = render.leaderboard(rows).message
    assert "@alice" in msg
    assert "U_B" in msg and "@U_B" not in msg


def test_leaderboard_appends_wall_of_shame():
    rows = [{"user_id": "U_A", "username": "alice", "wins": 2, "brains": 20,
             "busts": 3}]
    shame = [
        {"user_id": "U_B", "username": "bob", "first_roll_busts": 3,
         "lost_with_12": 0, "brains_dropped": 0},
        {"user_id": "U_C", "username": None, "first_roll_busts": 0,
         "lost_with_12": 2, "brains_dropped": 0},
        {"user_id": "U_D", "username": "dave", "first_roll_busts": 0,
         "lost_with_12": 0, "brains_dropped": 7},
    ]
    view = render.leaderboard(rows, shame)
    assert "Hall of Fame" in view.message
    assert "Wall of Shame" not in view.message  # it moved into the attachment
    att = view.props["attachments"][0]
    assert "Wall of Shame" in att["title"]
    # each offender on its own numbered line, worst-first
    assert "Instant wipeouts" in att["text"] and "1) @bob 💥 ×3" in att["text"]
    assert "Died at 12" in att["text"] and "1) U_C 😭 ×2" in att["text"]  # raw id
    assert "@U_C" not in att["text"]
    assert "Total Brains Dropped" in att["text"] and "1) @dave 🧠 ×7" in att["text"]
    # Ash stands guard as a side thumbnail (PUBLIC_BASE_URL set by the fixture)
    assert att["thumb_url"] == "https://zd.example.com/static/evildead_ash.png"


def test_wall_of_shame_lists_top_five_offenders_per_category():
    rows = [{"user_id": "U_A", "username": "alice", "wins": 2, "brains": 20,
             "busts": 3}]
    # six brains-dropped offenders — only the top 5 should appear
    shame = [
        {"user_id": f"U_{i}", "username": None, "first_roll_busts": 0,
         "lost_with_12": 0, "brains_dropped": 10 - i}
        for i in range(6)
    ]
    att = render.leaderboard(rows, shame).props["attachments"][0]
    assert "Total Brains Dropped" in att["text"]
    # worst-first, top 5 shown, 6th omitted
    assert "1) U_0 🧠 ×10" in att["text"]
    assert "5) U_4 🧠 ×6" in att["text"]
    assert "U_5" not in att["text"]  # 6th offender cut off


def test_leaderboard_without_shame_has_no_attachment():
    rows = [{"user_id": "U_A", "username": "alice", "wins": 2, "brains": 20,
             "busts": 3}]
    assert render.leaderboard(rows).props["attachments"] == []


def _luck_and_odds():
    luck = {
        "luckiest": [{"user_id": "U_A", "username": "alice", "net_luck": 4.2}],
        "cursed": [{"user_id": "U_B", "username": None, "net_luck": -3.1}],
    }
    odds = [{"user_id": "U_A", "username": "alice", "best_odds": 1 / 64,
             "snapshot": {"shotguns": 2, "brains": 5,
                          "cup": {"green": 0, "yellow": 0, "red": 3},
                          "banked": 7}}]
    return luck, odds


def test_leaderboard_appends_hall_of_luck_attachment():
    rows = [{"user_id": "U_A", "username": "alice", "wins": 2, "brains": 20,
             "busts": 3}]
    luck, odds = _luck_and_odds()
    view = render.leaderboard(rows, None, luck, odds)
    # Fame stays in the message; luck rides in its own green attachment
    att = view.props["attachments"][-1]
    assert "Hall of Luck" in att["title"]
    assert att["color"] == "#2e7d32"
    assert "Luckiest" in att["text"] and "1) @alice 🍀 +4.2" in att["text"]
    assert "Cursed" in att["text"] and "1) U_B ☠️ -3.1" in att["text"]  # raw id
    assert "@U_B" not in att["text"]
    assert "Against All Odds" in att["text"]
    assert "@alice — **63:1**" in att["text"]
    assert "2 💥" in att["text"] and "5 🧠" in att["text"] and "all-red cup" in att["text"]
    assert "banked **7** 🧠" in att["text"]


def test_shame_and_luck_ride_in_separate_attachments():
    rows = [{"user_id": "U_A", "username": "alice", "wins": 2, "brains": 20,
             "busts": 3}]
    shame = [{"user_id": "U_B", "username": "bob", "first_roll_busts": 3,
              "lost_with_12": 0, "brains_dropped": 0}]
    luck, odds = _luck_and_odds()
    atts = render.leaderboard(rows, shame, luck, odds).props["attachments"]
    titles = [a["title"] for a in atts]
    assert any("Wall of Shame" in t for t in titles)
    assert any("Hall of Luck" in t for t in titles)


def test_stats_luck_line_matches_gate():
    base = {"games": 5, "wins": 1, "brains": 10, "busts": 0, "best_turn": 5,
            "luck_outcome": 2.0, "luck_survival": 3.0}
    thin = dict(base, luck_rolls=eng.MIN_LUCK_ROLLS_FOR_STATS - 1)
    assert "Luck:" not in render.stats_text("alice", thin)
    thick = dict(base, luck_rolls=eng.MIN_LUCK_ROLLS_FOR_STATS + 50)
    text = render.stats_text("alice", thick)
    assert "Luck: **+5.0** (blessed)" in text
    assert "dice +2.0 · nerve +3.0" in text


def test_stats_shows_achievement_summary_and_teaser():
    s = {"games": 5, "wins": 1, "brains": 20, "busts": 3, "best_turn": 6}
    text = render.stats_text("alice", s)
    assert "Achievements:" in text
    assert "/54** unlocked" in text
    assert "/zd achievements" in text


def test_achievements_text_lists_earned_locked_and_secret():
    s = {"games": 5, "wins": 1, "brains": 20, "busts": 3, "best_turn": 6}
    text = render.achievements_text("alice", s)
    assert "**First Blood** ✅" in text  # earned, unicode checkmark
    assert "Shambler" in text and "`5/10`" in text  # locked non-secret + meter
    assert "🔒 **???**" in text  # a locked secret stays hidden
    assert "Cheating Death" not in text
    assert "**" in text and "**Milestones**" in text  # bold + category headers


def test_achievements_text_reveals_secret_name_once_earned():
    text = render.achievements_text("alice", {"exact13_wins": 1})
    assert "Just Enough Brains" in text


def test_achievements_text_unions_the_persisted_earned_set():
    # value-relocked cursed still shows earned via the persisted set (finding 1/6)
    s = {"luck_outcome": 0.0, "luck_survival": 0.0, "luck_rolls": 60}
    text = render.achievements_text("alice", s, {"cursed": 5})
    assert "**Cursed** ✅" in text
    assert "**1/" in text  # header count reflects the union


def test_stats_teaser_labels_latest_by_claim_seq():
    # latest = max claim_seq, not last-in-catalog (finding 6)
    s = {"games": 10, "wins": 1, "brains": 0, "busts": 0, "best_turn": 0}
    earned = {"first_blood": 1, "shambler": 2}  # shambler stamped later
    text = render.stats_text("alice", s, earned)
    assert "latest: 🚶 **Shambler**" in text


def test_stats_teaser_falls_back_to_catalog_order_without_earned():
    s = {"games": 10, "wins": 1, "brains": 0, "busts": 0, "best_turn": 0}
    text = render.stats_text("alice", s)
    assert "latest: 🩸 **First Blood**" in text


def test_stats_teaser_ignores_retired_key_for_latest():
    # A retired/unknown key holds the max claim_seq but isn't in the earned
    # catalog — "latest" is the highest-claim_seq catalog badge (Shambler), not
    # the catalog-order fallback (First Blood). Mirrors the ui test.
    s = {"games": 10, "wins": 1, "brains": 0, "busts": 0, "best_turn": 0}
    earned = {"first_blood": 1, "shambler": 2, "_retired_x": 99}
    text = render.stats_text("alice", s, earned)
    assert "latest: 🚶 **Shambler**" in text


def test_stats_teaser_omits_latest_for_seed_only_set():
    # Seed-sentinel (claim_seq 0) rows have no real unlock order; with only seed
    # rows, OMIT the "latest:" headline entirely — catalog order isn't a truthful
    # substitute (Codex v6 P3). The count still renders. Mirrors the ui test.
    s = {"games": 10, "wins": 1, "brains": 0, "busts": 0, "best_turn": 0}
    earned = {"shambler": 0, "first_blood": 0}
    text = render.stats_text("alice", s, earned)
    assert "latest:" not in text
    assert "Achievements: **3/" in text  # count still shown


def test_stats_teaser_prefers_real_claim_over_seed_sentinel():
    # A genuine live unlock (nonzero) outranks seeded (0) badges. Mirrors the ui test.
    s = {"games": 10, "wins": 1, "brains": 0, "busts": 0, "best_turn": 0}
    earned = {"first_blood": 0, "shambler": 7}
    text = render.stats_text("alice", s, earned)
    assert "latest: 🚶 **Shambler**" in text


def test_unlock_text_reveals_names_and_pointer():
    specs = _newly_earned({"exact13_wins": 0}, {"exact13_wins": 1})
    text = render.unlock_text(specs)
    assert "Achievement unlocked!" in text
    assert "Just Enough Brains" in text
    assert "/zd achievements" in text


def test_bold_is_double_asterisk():
    g = active_game()
    assert "**" in render.turn(SERVER, g, 9).message
    # no single-asterisk Slack bold around the header
    assert not re.search(r"(?<!\*)\*[^*\n]+\*(?!\*)", render.lobby(SERVER, g, 9).message)
