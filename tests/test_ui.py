"""Slack Block Kit roll-history rendering: past rolls as one small context
block (dice + cup count per roll), the latest roll full-size in a section."""

import re

from zombiedice import engine as eng
from zombiedice import ui

from conftest import ScriptedRng

ROLL1 = [
    {"color": "green", "face": "brain"},
    {"color": "yellow", "face": "shotgun"},
    {"color": "red", "face": "runner"},
]
ROLL2 = [
    {"color": "green", "face": "brain"},
    {"color": "green", "face": "brain"},
    {"color": "yellow", "face": "runner"},
]
HISTORY = [
    {"roll": 1, "results": ROLL1, "cup": 10, "refilled": True},
    {"roll": 2, "results": ROLL2, "cup": 8, "refilled": False},
]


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


def active_game():
    g = eng.new_game("T1", "C1", "U_A")
    eng.add_player(g, "U_B")
    eng.start_game(g, ScriptedRng([0.9, 0.9]))
    return g


def game_after_two_rolls():
    g = active_game()
    t = g["turn"]
    t["rolls"] = 2
    t["brains"] = 3
    t["last_roll"] = ROLL2
    t["history"] = HISTORY
    return g


def block_texts(blocks):
    return [
        b["text"]["text"] if b["type"] == "section"
        else b["elements"][0]["text"]
        for b in blocks
        if b["type"] in ("section", "context")
    ]


def test_lobby_has_rules_button():
    g = eng.new_game("T1", "C1", "U_A")
    actions = next(b for b in ui.lobby_blocks(g, 5) if b["type"] == "actions")
    action_ids = [e["action_id"] for e in actions["elements"]]
    assert "zd_rules" in action_ids
    rules = next(e for e in actions["elements"] if e["action_id"] == "zd_rules")
    assert "Rules" in rules["text"]["text"]
    assert rules["value"] == "5"


def test_lobby_shows_autostart_hint_when_slots_set():
    g = eng.new_game("T1", "C1", "U_A")
    assert any("Solo play" in t for t in block_texts(ui.lobby_blocks(g, 5)))
    g["slots"] = 3
    texts = block_texts(ui.lobby_blocks(g, 5))
    assert any("Auto-starts" in t and "*3*" in t and "1/3" in t for t in texts)


def test_rules_text_explains_dice_cup_and_carriers():
    # dice colors and their six-sided face counts
    assert "6 green" in ui.RULES_TEXT and "4 yellow" in ui.RULES_TEXT
    assert "3 red" in ui.RULES_TEXT and "6 sides" in ui.RULES_TEXT
    assert "13 dice" in ui.RULES_TEXT  # cup makeup
    assert "carry" in ui.RULES_TEXT  # carried runners explained


def test_turn_blocks_show_past_rolls_small_and_latest_big():
    # blocks[1] is the Bank actions row (see test_bank_button_leads_at_top); the
    # roll history and latest roll follow it.
    blocks = ui.turn_blocks(game_after_two_rolls(), 5)
    history_ctx = blocks[2]
    assert history_ctx["type"] == "context"
    assert history_ctx["elements"][0]["text"] == (
        "Roll 1:  :large_green_square::brain:  "
        ":large_yellow_square::boom:  :large_red_square::footprints:"
        "   ·   :recycle: cup: 10"
    )
    latest = blocks[3]
    assert latest["type"] == "section"
    assert latest["text"]["text"].startswith("Roll 2:  ")
    assert "cup" not in latest["text"]["text"]  # status line right below has it


def test_bank_button_leads_at_top_and_roll_sits_at_bottom():
    g = game_after_two_rolls()
    blocks = ui.turn_blocks(g, 5)
    action_rows = [b for b in blocks if b["type"] == "actions"]
    assert len(action_rows) == 2  # Bank and Roll never share a row

    bank_row = blocks[1]  # directly under the header, away from Roll
    assert bank_row["type"] == "actions"
    bank = bank_row["elements"][0]
    assert bank["action_id"] == "zd_bank"
    assert bank["style"] == "primary"  # highlighted so it pops
    assert "Bank 3 brains" in bank["text"]["text"]

    roll = action_rows[1]["elements"][0]
    assert roll["action_id"] == "zd_roll"

    # before the first roll there's nothing to bank — only the Roll button shows
    g["turn"]["rolls"] = 0
    rows = [b for b in ui.turn_blocks(g, 5) if b["type"] == "actions"]
    assert len(rows) == 1
    assert rows[0]["elements"][0]["action_id"] == "zd_roll"


def test_first_roll_has_no_history_block():
    g = game_after_two_rolls()
    t = g["turn"]
    t["rolls"] = 1
    t["last_roll"] = ROLL1
    t["history"] = HISTORY[:1]
    texts = block_texts(ui.turn_blocks(g, 5))
    assert not any("cup: 10" in t for t in texts)
    assert texts[1].startswith("Roll 1:  ")


def test_turn_message_mentions_only_current_player():
    g = active_game()
    g["usernames"] = {"U_A": "Alice", "U_B": "Bob"}
    texts = block_texts(ui.turn_blocks(g, 5))
    mentioned = {m for t in texts for m in re.findall(r"<@([^>]+)>", t)}
    assert mentioned == {eng.current_player_id(g)}
    scores = next(t for t in texts if t.startswith("Scores:"))
    assert "Alice" in scores and "Bob" in scores


def test_scoreboard_falls_back_to_mentions_without_stored_names():
    # games from before names were stored keep the old mention rendering
    texts = block_texts(ui.turn_blocks(active_game(), 5))
    scores = next(t for t in texts if t.startswith("Scores:"))
    assert "<@U_A>" in scores and "<@U_B>" in scores


def test_game_over_mentions_everyone_despite_stored_names():
    g = active_game()
    g["usernames"] = {"U_A": "Alice", "U_B": "Bob"}
    g["status"] = "finished"
    g["winner"] = "U_A"
    g["players"][0]["score"] = 13
    joined = "\n".join(block_texts(ui.game_over_blocks(g)))
    assert "<@U_A>" in joined and "<@U_B>" in joined


def test_leaderboard_appends_wall_of_shame():
    rows = [{"user_id": "U_A", "wins": 2, "brains": 20, "busts": 3}]
    shame = [
        {"user_id": "U_B", "first_roll_busts": 3, "lost_with_12": 0,
         "brains_dropped": 0},
        {"user_id": "U_C", "first_roll_busts": 1, "lost_with_12": 2,
         "brains_dropped": 0},
        {"user_id": "U_D", "first_roll_busts": 0, "lost_with_12": 0,
         "brains_dropped": 7},
    ]
    joined = "\n".join(block_texts(ui.leaderboard_blocks(rows, shame)))
    assert "Hall of Fame" in joined
    assert "Wall of Shame" in joined
    # each offender on its own numbered line, worst-first, like the Hall of Fame
    assert "Instant wipeouts" in joined
    assert "1) <@U_B> :boom: ×3" in joined
    assert "2) <@U_C> :boom: ×1" in joined
    assert "Died at 12" in joined
    assert "1) <@U_C> :sob: ×2" in joined
    assert "Total Brains Dropped" in joined
    assert "1) <@U_D> :brain: ×7" in joined


def test_wall_of_shame_lists_top_five_offenders_per_category():
    rows = [{"user_id": "U_A", "wins": 2, "brains": 20, "busts": 3}]
    # six brains-dropped offenders — only the top 5 should appear
    shame = [
        {"user_id": f"U_{i}", "first_roll_busts": 0, "lost_with_12": 0,
         "brains_dropped": 10 - i}
        for i in range(6)
    ]
    joined = "\n".join(block_texts(ui.leaderboard_blocks(rows, shame)))
    assert "Total Brains Dropped" in joined
    # worst-first, top 5 shown, 6th omitted
    assert "1) <@U_0> :brain: ×10" in joined
    assert "5) <@U_4> :brain: ×6" in joined
    assert "U_5" not in joined  # 6th offender cut off


def test_leaderboard_without_shame_stays_hall_of_fame_only():
    rows = [{"user_id": "U_A", "wins": 2, "brains": 20, "busts": 3}]
    # a shame list with nobody actually shamed adds no section
    empty_shame = [{"user_id": "U_B", "first_roll_busts": 0, "lost_with_12": 0,
                    "brains_dropped": 0}]
    assert len(ui.leaderboard_blocks(rows)) == 1
    assert len(ui.leaderboard_blocks(rows, empty_shame)) == 1


def test_wall_of_shame_shows_ash_to_the_side_when_public_url_set(monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://zd.example.com")
    rows = [{"user_id": "U_A", "wins": 2, "brains": 20, "busts": 3}]
    shame = [{"user_id": "U_B", "first_roll_busts": 3, "lost_with_12": 0}]
    blocks = ui.leaderboard_blocks(rows, shame)
    assert any(b["type"] == "divider" for b in blocks)  # Fame/Shame separator
    accessory = blocks[-1]["accessory"]  # Ash rides on the shame section
    assert accessory["type"] == "image"
    assert accessory["image_url"] == "https://zd.example.com/static/evildead_ash.png"
    assert "Ash" in accessory["alt_text"]


def test_wall_of_shame_omits_image_without_public_url(monkeypatch):
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("RAILWAY_PUBLIC_DOMAIN", raising=False)
    rows = [{"user_id": "U_A", "wins": 2, "brains": 20, "busts": 3}]
    shame = [{"user_id": "U_B", "first_roll_busts": 3, "lost_with_12": 0}]
    assert "accessory" not in ui.leaderboard_blocks(rows, shame)[-1]


def _luck_and_odds():
    luck = {
        "luckiest": [{"user_id": "U_A", "net_luck": 7.3},
                     {"user_id": "U_C", "net_luck": 3.1}],
        "cursed": [{"user_id": "U_D", "net_luck": -6.8}],
    }
    odds = [{
        "user_id": "U_A", "best_odds": 1 / 64,
        "snapshot": {"shotguns": 2, "brains": 5,
                     "cup": {"green": 0, "yellow": 0, "red": 3}, "banked": 7},
    }]
    return luck, odds


def test_leaderboard_appends_hall_of_luck():
    rows = [{"user_id": "U_A", "wins": 2, "brains": 20, "busts": 3}]
    luck, odds = _luck_and_odds()
    joined = "\n".join(block_texts(ui.leaderboard_blocks(rows, None, luck, odds)))
    assert "Hall of Luck" in joined
    assert "Luckiest" in joined
    assert "1) <@U_A> :four_leaf_clover: +7.3" in joined
    assert "Cursed" in joined
    assert "1) <@U_D> :skull_and_crossbones: -6.8" in joined
    # the "bullshit win" story, told from the snapshot
    assert "Against All Odds" in joined
    assert "<@U_A> — *63:1*" in joined
    assert "2 :boom:" in joined and "5 :brain:" in joined
    assert "all-red cup" in joined
    assert "banked *7* :brain:" in joined


def test_leaderboard_without_luck_stays_shorter():
    rows = [{"user_id": "U_A", "wins": 2, "brains": 20, "busts": 3}]
    # no luck data, no shame data -> Hall of Fame only
    assert len(ui.leaderboard_blocks(rows)) == 1
    # empty luck lists add no section
    empty = {"luckiest": [], "cursed": []}
    assert len(ui.leaderboard_blocks(rows, None, empty, [])) == 1


def test_stats_shows_luck_only_past_the_roll_gate():
    base = {"games": 5, "wins": 1, "brains": 20, "busts": 3, "best_turn": 6,
            "luck_outcome": 2.0, "luck_survival": 3.0}
    # too few rolls -> no luck line
    thin = dict(base, luck_rolls=eng.MIN_LUCK_ROLLS_FOR_STATS - 1)
    assert "Luck:" not in ui.stats_text("U1", thin)
    # enough rolls -> luck line with net + breakdown
    thick = dict(base, luck_rolls=eng.MIN_LUCK_ROLLS_FOR_STATS + 50)
    text = ui.stats_text("U1", thick)
    assert "Luck: *+5.0* (blessed)" in text
    assert "dice +2.0 · nerve +3.0" in text


def test_stats_shows_achievement_summary_and_teaser():
    s = {"games": 5, "wins": 1, "brains": 20, "busts": 3, "best_turn": 6}
    text = ui.stats_text("U1", s)
    # (n/total) teaser and the see-all pointer
    assert "Achievements:" in text
    assert "/54* unlocked" in text
    assert "/zd achievements" in text


def test_achievements_blocks_list_earned_locked_and_secret():
    # first_blood earned, cheating_death (secret) locked, shambler locked-visible
    s = {"games": 5, "wins": 1, "brains": 20, "busts": 3, "best_turn": 6}
    joined = "\n".join(block_texts(ui.achievements_blocks("U1", s)))
    # earned badge shows name + checkmark
    assert "First Blood" in joined and ":white_check_mark:" in joined
    # a locked non-secret shows how-to + a progress meter
    assert "Shambler" in joined and "`5/10`" in joined
    # a locked secret is hidden behind 🔒 ??? with its hint, name withheld
    assert ":lock: *???*" in joined
    assert "Cheating Death" not in joined
    # the header carries the (n/total)
    assert "unlocked" in joined


def test_achievements_blocks_reveal_secret_name_once_earned():
    s = {"exact13_wins": 1}
    joined = "\n".join(block_texts(ui.achievements_blocks("U1", s)))
    assert "Just Enough Brains" in joined  # secret revealed on earn


def test_achievements_blocks_union_the_persisted_earned_set():
    # cursed is value-relocked (net luck back to 0) but persisted as earned —
    # the display must still reveal it (Codex finding 1/6).
    s = {"luck_outcome": 0.0, "luck_survival": 0.0, "luck_rolls": 60}
    earned = {"cursed": 5}
    joined = "\n".join(block_texts(ui.achievements_blocks("U1", s, earned)))
    assert "Cursed" in joined and ":white_check_mark:" in joined
    # and the header count reflects the union (at least the one persisted badge)
    assert "*1/" in joined


def test_stats_teaser_labels_latest_by_claim_seq():
    # "latest" is the badge with the max claim_seq, not the last-in-catalog one
    # (Codex finding 6). first_blood is later in the catalog than shambler, but
    # here shambler was unlocked more recently.
    s = {"games": 10, "wins": 1, "brains": 0, "busts": 0, "best_turn": 0}
    earned = {"first_blood": 1, "shambler": 2}  # shambler stamped later
    text = ui.stats_text("U1", s, earned)
    assert "latest: 🚶 *Shambler*" in text


def test_stats_teaser_falls_back_to_catalog_order_without_earned():
    # No persisted set (2-arg call): keep the old catalog-order heuristic.
    s = {"games": 10, "wins": 1, "brains": 0, "busts": 0, "best_turn": 0}
    text = ui.stats_text("U1", s)
    # first_blood comes after shambler in the catalog, so it's the fallback latest
    assert "latest: 🩸 *First Blood*" in text


def test_stats_teaser_ignores_retired_key_for_latest():
    # A retired/unknown key (reconcile_claims keeps such keys) holds the max
    # claim_seq, but it isn't in the earned catalog — so "latest" must be the
    # highest-claim_seq badge STILL in the catalog (Shambler), not the
    # catalog-order fallback (First Blood).
    s = {"games": 10, "wins": 1, "brains": 0, "busts": 0, "best_turn": 0}
    earned = {"first_blood": 1, "shambler": 2, "_retired_x": 99}
    text = ui.stats_text("U1", s, earned)
    assert "latest: 🚶 *Shambler*" in text


def test_stats_teaser_omits_latest_for_seed_only_set():
    # Silently-seeded already-earned badges carry claim_seq 0 (no real unlock
    # order). With ONLY seed rows, the unlock order is unknown, so the card must
    # OMIT the "latest:" headline entirely — catalog order is not a truthful
    # substitute (Codex v6 P3). The count still renders.
    s = {"games": 10, "wins": 1, "brains": 0, "busts": 0, "best_turn": 0}
    earned = {"shambler": 0, "first_blood": 0}
    text = ui.stats_text("U1", s, earned)
    assert "latest:" not in text
    assert "Achievements: *3/" in text  # count still shown (union of earned)


def test_stats_teaser_prefers_real_claim_over_seed_sentinel():
    # A genuine live unlock (nonzero claim_seq) outranks seeded (0) badges even
    # when a seeded key sorts later in the catalog.
    s = {"games": 10, "wins": 1, "brains": 0, "busts": 0, "best_turn": 0}
    earned = {"first_blood": 0, "shambler": 7}  # shambler genuinely unlocked
    text = ui.stats_text("U1", s, earned)
    assert "latest: 🚶 *Shambler*" in text


def test_unlock_blocks_reveal_names_and_pointer():
    specs = _newly_earned({"exact13_wins": 0}, {"exact13_wins": 1})
    blocks = ui.unlock_blocks(specs)
    joined = "\n".join(block_texts(blocks))
    assert "Achievement unlocked!" in joined
    assert "Just Enough Brains" in joined  # secret name revealed now earned
    assert "/zd achievements" in joined
    assert "Just Enough Brains" in ui.unlock_fallback_text(specs)


def test_unlock_blocks_pluralize_for_multiple():
    specs = _newly_earned(None, {"games": 1, "wins": 1})
    assert len(specs) >= 2
    joined = "\n".join(block_texts(ui.unlock_blocks(specs)))
    assert "Achievements unlocked!" in joined


def test_turn_end_blocks_show_full_history():
    g = game_after_two_rolls()
    blocks = ui.turn_end_blocks(g, "U_A", "outcome line", HISTORY, 1)
    texts = block_texts(blocks)
    assert any("Roll 1:" in t and ":recycle: cup: 10" in t for t in texts)
    assert any(t.startswith("Roll 2:  ") for t in texts)
    assert texts.index("outcome line") > 0

    # legacy/empty history still renders header + outcome + scoreboard
    bare = block_texts(ui.turn_end_blocks(g, "U_A", "outcome line", [], 1))
    assert "outcome line" in bare and len(bare) == 3
