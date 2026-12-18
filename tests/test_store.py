"""Unit tests for store's pure helpers (no DB): the Wall of Shame backfill
tally that rebuilds lost_with_12 from retained finished-game state."""

from zombiedice import achievements, store


def _game(winner, players):
    """players: list of (user_id, final_score)."""
    return {
        "winner": winner,
        "players": [{"id": pid, "score": score} for pid, score in players],
    }


def test_tally_counts_non_winners_stuck_at_twelve():
    games = [
        ("T1", _game("alice", [("alice", 15), ("bob", 12), ("carol", 8)])),
        ("T1", _game("alice", [("alice", 13), ("bob", 12)])),
        ("T1", _game("dave", [("dave", 14), ("bob", 11)])),  # bob at 11, not 12
    ]
    assert store._tally_heartbreak_losses(games) == {("T1", "bob"): 2}


def test_tally_excludes_the_winner_even_at_twelve():
    # a winner never really sits on 12, but the rule must exclude them anyway
    games = [("T1", _game("alice", [("alice", 12), ("bob", 12)]))]
    assert store._tally_heartbreak_losses(games) == {("T1", "bob"): 1}


def test_tally_keys_by_team():
    games = [
        ("T1", _game("alice", [("alice", 13), ("bob", 12)])),
        ("T2", _game("alice", [("alice", 13), ("bob", 12)])),
    ]
    assert store._tally_heartbreak_losses(games) == {
        ("T1", "bob"): 1,
        ("T2", "bob"): 1,
    }


def test_tally_empty_when_nobody_dies_at_twelve():
    games = [("T1", _game("alice", [("alice", 13), ("bob", 9)]))]
    assert store._tally_heartbreak_losses(games) == {}


def _bust_game(players):
    """players: list of (user_id, busts, first_roll_busts, brains_dropped)."""
    return {
        "players": [
            {"id": pid, "busts": busts, "first_roll_busts": frb,
             "brains_dropped": dropped}
            for pid, busts, frb, dropped in players
        ]
    }


def test_tally_all_game_busts_sums_across_games():
    games = [
        ("T1", _bust_game([("alice", 2, 1, 4), ("bob", 0, 0, 0)])),
        ("T1", _bust_game([("alice", 1, 0, 2)])),
    ]
    assert store._tally_all_game_busts(games) == {("T1", "alice"): (3, 1, 6)}


def test_tally_all_game_busts_includes_finished_games():
    # a regression guard: an earlier version only scanned non-finished
    # games, which silently discarded a player's history from games that
    # had already finished (and been correctly tallied by record_game_results
    # historically) whenever they also had a still-open game to backfill.
    games = [
        ("T1", _bust_game([("alice", 30, 2, 50)])),  # a long-finished game
        ("T1", _bust_game([("alice", 1, 0, 3)])),  # a currently open game
    ]
    assert store._tally_all_game_busts(games) == {("T1", "alice"): (31, 2, 53)}


def test_tally_all_game_busts_keys_by_team():
    games = [
        ("T1", _bust_game([("alice", 1, 1, 2)])),
        ("T2", _bust_game([("alice", 1, 1, 2)])),
    ]
    assert store._tally_all_game_busts(games) == {
        ("T1", "alice"): (1, 1, 2),
        ("T2", "alice"): (1, 1, 2),
    }


def test_tally_all_game_busts_skips_players_with_no_busts():
    games = [("T1", _bust_game([("alice", 0, 0, 0), ("bob", 1, 0, 2)]))]
    assert store._tally_all_game_busts(games) == {("T1", "bob"): (1, 0, 2)}


def test_tally_all_game_busts_defaults_missing_fields_to_zero():
    # games predating the busts/first_roll_busts/brains_dropped fields
    games = [("T1", {"players": [{"id": "alice"}]})]
    assert store._tally_all_game_busts(games) == {}


def _luck_game(players):
    """players: (user_id, luck_outcome, luck_survival, luck_rolls, best_odds,
    snapshot)."""
    return {
        "players": [
            {"id": pid, "luck_outcome": o, "luck_survival": s, "luck_rolls": r,
             "best_odds": b, "best_odds_snapshot": sn}
            for pid, o, s, r, b, sn in players
        ]
    }


def test_tally_luck_sums_components_across_games():
    games = [
        ("T1", _luck_game([("alice", 1.5, 2.0, 10, None, None),
                           ("bob", 0.0, 0.0, 0, None, None)])),
        ("T1", _luck_game([("alice", -0.5, 1.0, 6, None, None)])),
    ]
    tally = store._tally_luck(games)
    o, s, r, b, sn = tally[("T1", "alice")]
    assert abs(o - 1.0) < 1e-9 and abs(s - 3.0) < 1e-9 and r == 16
    assert ("T1", "bob") not in tally  # no rolls, no record


def test_tally_luck_keeps_the_longest_odds_and_its_snapshot():
    # best_odds is a survival probability: smaller = longer odds = kept.
    snap_a = {"shotguns": 2, "banked": 7}
    snap_b = {"shotguns": 2, "banked": 9}
    games = [
        ("T1", _luck_game([("alice", 0.0, 0.0, 5, 1 / 20, snap_a)])),
        ("T1", _luck_game([("alice", 0.0, 0.0, 5, 1 / 200, snap_b)])),  # longer
        ("T1", _luck_game([("alice", 0.0, 0.0, 5, 1 / 50, {"x": 1})])),
    ]
    _, _, _, best, snap = store._tally_luck(games)[("T1", "alice")]
    assert abs(best - 1 / 200) < 1e-12
    assert snap == snap_b


def test_tally_luck_includes_a_player_with_only_a_record_no_rolls():
    # defensive: a snapshot present but rolls somehow 0 should still be kept
    games = [("T1", _luck_game([("alice", 0.0, 0.0, 0, 1 / 100, {"banked": 5})]))]
    assert ("T1", "alice") in store._tally_luck(games)


def test_tally_luck_keys_by_team():
    games = [
        ("T1", _luck_game([("alice", 1.0, 1.0, 5, None, None)])),
        ("T2", _luck_game([("alice", 2.0, 2.0, 5, None, None)])),
    ]
    tally = store._tally_luck(games)
    assert set(tally) == {("T1", "alice"), ("T2", "alice")}


def test_tally_luck_defaults_missing_fields_to_zero():
    games = [("T1", {"players": [{"id": "alice"}]})]
    assert store._tally_luck(games) == {}


# ---------------- achievement tallies ----------------


def _turn_game(status, players, winner=None, tiebreak=False, created_at=None):
    """players: (user_id, cup_clears, rainbow_rolls, max_turn_rolls, busts,
    score)."""
    return (
        "T1",
        {
            "status": status,
            "winner": winner,
            "tiebreak": tiebreak,
            "players": [
                {"id": pid, "cup_clears": cc, "rainbow_rolls": rr,
                 "max_turn_rolls": mtr, "busts": busts, "score": score}
                for pid, cc, rr, mtr, busts, score in players
            ],
        },
        created_at,
    )


def test_tally_achievements_sums_counters_and_maxes_rolls_across_all_statuses():
    games = [
        _turn_game("active", [("alice", 1, 2, 5, 0, 0)]),
        _turn_game("cancelled", [("alice", 0, 1, 8, 0, 0)]),
    ]
    tally = store._tally_achievements(games)
    a = tally[("T1", "alice")]
    assert a["cup_clears"] == 1
    assert a["rainbow_rolls"] == 3
    assert a["max_turn_rolls"] == 8  # maxed, not summed


def test_tally_achievements_end_of_game_flags_only_for_finished_winner():
    games = [
        # a flawless, exact-13 win in a tiebreak
        _turn_game("finished", [("alice", 0, 0, 0, 0, 13), ("bob", 0, 0, 0, 2, 9)],
                   winner="alice", tiebreak=True),
    ]
    a = store._tally_achievements(games)[("T1", "alice")]
    assert a["flawless_wins"] == 1
    assert a["exact13_wins"] == 1
    assert a["tiebreak_wins"] == 1
    assert a["big_game_wins"] == 0  # only 2 players
    # the loser earns none of the winner-only flags
    assert ("T1", "bob") not in store._tally_achievements(games)


def test_tally_achievements_big_game_needs_six_players():
    players = [(f"p{i}", 0, 0, 0, 0, (13 if i == 0 else 5)) for i in range(6)]
    games = [_turn_game("finished", players, winner="p0")]
    assert store._tally_achievements(games)[("T1", "p0")]["big_game_wins"] == 1


def test_tally_achievements_flawless_needs_zero_busts():
    games = [_turn_game("finished", [("alice", 0, 0, 0, 1, 15)], winner="alice")]
    a = store._tally_achievements(games)[("T1", "alice")]
    assert a["flawless_wins"] == 0  # busted once, not flawless
    assert a["exact13_wins"] == 0  # scored 15, not exactly 13


def test_tally_achievements_time_flags_from_created_at_utc():
    games = [
        _turn_game("finished", [("alice", 0, 0, 0, 0, 13)], winner="alice",
                   created_at="2026-10-31T02:30:00+00:00"),  # graveyard + halloween
    ]
    a = store._tally_achievements(games)[("T1", "alice")]
    assert a["graveyard_games"] == 1
    assert a["halloween_games"] == 1
    # a noon, non-Halloween game earns neither
    games2 = [
        _turn_game("finished", [("bob", 0, 0, 0, 0, 13)], winner="bob",
                   created_at="2026-07-18T12:00:00+00:00"),
    ]
    b = store._tally_achievements(games2)[("T1", "bob")]
    assert b["graveyard_games"] == 0 and b["halloween_games"] == 0


def test_tally_achievements_defaults_missing_fields_to_zero():
    games = [("T1", {"status": "active", "players": [{"id": "alice"}]}, None)]
    assert store._tally_achievements(games) == {}


def test_tally_streaks_replays_win_loss_order():
    def fin(winner, players):
        return ("T1", {"status": "finished", "winner": winner,
                       "players": [{"id": p} for p in players]}, None)
    games = [
        fin("alice", ["alice", "bob"]),   # alice 1
        fin("alice", ["alice", "bob"]),   # alice 2 (best so far)
        fin("bob", ["alice", "bob"]),     # alice reset to 0, bob 1
        fin("alice", ["alice", "bob"]),   # alice back to 1
    ]
    streaks = store._tally_streaks(games)
    assert streaks[("T1", "alice")] == (1, 2)  # current 1, best 2
    assert streaks[("T1", "bob")] == (0, 1)    # current 0 (lost last), best 1


def test_tally_streaks_ignores_non_finished_games():
    games = [
        ("T1", {"status": "active", "winner": None,
                "players": [{"id": "alice"}]}, None),
        ("T1", {"status": "finished", "winner": "alice",
                "players": [{"id": "alice"}]}, None),
    ]
    assert store._tally_streaks(games) == {("T1", "alice"): (1, 1)}


def test_tally_streaks_is_order_dependent():
    # _tally_streaks replays in the order it's given — so _lock_game_states must
    # feed it the authoritative legacy/result sequence, not raw id order. Same
    # games, two orders, different current streak proves the order is consumed.
    def fin(winner):
        return ("T1", {"status": "finished", "winner": winner,
                       "players": [{"id": "alice"}, {"id": "bob"}]}, None)
    win, loss = fin("alice"), fin("bob")
    # alice wins last -> current streak 1
    assert store._tally_streaks([loss, win])[("T1", "alice")] == (1, 1)
    # alice wins first, then loses last -> current streak 0 (best still 1)
    assert store._tally_streaks([win, loss])[("T1", "alice")] == (0, 1)


def test_result_sequence_makes_delayed_live_streak_match_replay(fake_store):
    def finished(winner):
        players = [
            {"id": "alice", "score": 13 if winner == "alice" else 8,
             "brains_banked": 13 if winner == "alice" else 8,
             "best_turn": 4, "busts": 1},
            {"id": "bob", "score": 13 if winner == "bob" else 8,
             "brains_banked": 13 if winner == "bob" else 8,
             "best_turn": 4, "busts": 1},
        ]
        return {"status": "finished", "winner": winner, "players": players}

    # Game 1 finished first and is an Alice win, but its result delivery stalls.
    # The later loss and win take effect first; then game 1 lands last.
    fake_store.games = {
        1: finished("alice"),
        2: finished("bob"),
        3: finished("alice"),
    }
    for game_id in (2, 3, 1):
        state = fake_store.games[game_id]
        fake_store.record_game_results(
            None,
            "T1",
            state["players"],
            state["winner"],
            game=state,
            game_id=game_id,
        )

    live = fake_store.stats[("T1", "alice")]
    assert (live["win_streak_current"], live["win_streak_best"]) == (2, 2)
    sequenced = [
        ("T1", fake_store.games[game_id], None)
        for game_id, _seq in sorted(
            fake_store.result_seq.items(), key=lambda item: item[1]
        )
    ]
    replayed = store._tally_streaks(sequenced)[("T1", "alice")]
    assert replayed == (2, 2)
    double_tap = {
        item["key"]: item
        for item in achievements.evaluate({"win_streak_best": replayed[1]})
    }
    assert double_tap["double_tap"]["earned"]

    # A retried delivery sees the persisted sequence and is a no-op.
    before = dict(live)
    assert fake_store.record_game_results(
        None,
        "T1",
        fake_store.games[1]["players"],
        "alice",
        game=fake_store.games[1],
        game_id=1,
    ) == {}
    assert fake_store.stats[("T1", "alice")] == before


def test_live_threshold_update_retains_notification_ownership_during_seed(
    fake_store
):
    fake_store.stats[("T1", "alice")] = {"games": 9}
    seed_snapshot = dict(fake_store.stats[("T1", "alice")])
    seed_keys = {
        item["key"]
        for item in achievements.evaluate(seed_snapshot)
        if item["earned"]
    }
    # A seed that observed the pre-update row may claim its older milestones.
    fake_store.claim_achievements(None, "T1", "alice", seed_keys)

    state = {
        "status": "finished",
        "winner": "bob",
        "players": [
            {"id": "alice", "score": 5, "brains_banked": 5,
             "best_turn": 2, "busts": 1},
            {"id": "bob", "score": 13, "brains_banked": 13,
             "best_turn": 5, "busts": 1},
        ],
    }
    fake_store.games[1] = state
    claimed = fake_store.record_game_results(
        None,
        "T1",
        state["players"],
        "bob",
        game=state,
        game_id=1,
        notification_destinations={"alice": {"platform": "slack"}},
    )

    assert "shambler" in claimed["alice"]
    # A delayed/repeated silent seed cannot steal or duplicate the live claim.
    post_keys = {
        item["key"]
        for item in achievements.evaluate(fake_store.stats[("T1", "alice")])
        if item["earned"]
    }
    assert fake_store.claim_achievements(
        None, "T1", "alice", post_keys
    ) == set()


def test_tally_achievements_time_flags_key_off_the_start_time_element():
    # The 3rd tuple element is the game-start time (COALESCE(started_at,
    # created_at) in _lock_game_states); _time_flags reads it, not created_at
    # (Codex finding 4). A game "started" at 02:30 on Halloween earns both flags
    # regardless of when its lobby was created.
    games = [
        _turn_game("finished", [("alice", 0, 0, 0, 0, 13)], winner="alice",
                   created_at="2026-10-31T02:30:00+00:00"),  # start time
    ]
    a = store._tally_achievements(games)[("T1", "alice")]
    assert a["graveyard_games"] == 1 and a["halloween_games"] == 1


def test_time_flags_handles_missing_and_naive():
    assert store._time_flags(None) == (0, 0)
    assert store._time_flags("not-a-date") == (0, 0)
    # a naive ISO string is treated as UTC
    assert store._time_flags("2026-10-31T01:00:00") == (1, 1)


# ---------------- claim / earned round-trip (FakeStore mirror of the SQL) ----


def test_claim_achievements_returns_only_newly_inserted(fake_store):
    # First claim inserts both and returns both.
    first = store.claim_achievements(None, "T1", "alice", {"first_blood", "shambler"})
    assert first == {"first_blood", "shambler"}
    # Re-claiming an overlapping set returns only the genuinely new key — the
    # atomic dedup that makes an unlock DM fire once (Codex finding 5).
    second = store.claim_achievements(None, "T1", "alice", {"shambler", "ghoul"})
    assert second == {"ghoul"}
    # An all-already-claimed set returns nothing.
    assert store.claim_achievements(None, "T1", "alice", {"first_blood"}) == set()
    # Empty input never writes.
    assert store.claim_achievements(None, "T1", "alice", set()) == set()


def test_earned_achievements_returns_key_to_claim_seq_map(fake_store):
    store.claim_achievements(None, "T1", "alice", {"first_blood"})
    store.claim_achievements(None, "T1", "alice", {"ghoul"})
    earned = store.earned_achievements(None, "T1", "alice")
    assert set(earned) == {"first_blood", "ghoul"}
    # claim_seq stamps are ordered so "latest" is derivable — ghoul claimed after
    assert earned["ghoul"] > earned["first_blood"]
    assert max(earned, key=earned.get) == "ghoul"
    # a player with no claims gets an empty map
    assert store.earned_achievements(None, "T1", "bob") == {}


# ---------------- first-loser / snipe / overtake end-state predicates --------


def _end_state(winner, players, tiebreak=False, order=None, triggered_by=None,
               status="finished"):
    """players: list of (user_id, final_score); order defaults to player order."""
    return {
        "status": status,
        "winner": winner,
        "tiebreak": tiebreak,
        "order": order if order is not None else [pid for pid, _ in players],
        "final_round_triggered_by": triggered_by,
        "players": [{"id": pid, "score": score} for pid, score in players],
    }


def test_first_loser_needs_a_heads_up_tiebreak_loss():
    duel = _end_state("alice", [("alice", 14), ("bob", 12)], tiebreak=True,
                      order=["alice", "bob"], triggered_by="alice")
    assert store._is_first_loser("bob", "alice", duel)
    assert not store._is_first_loser("alice", "alice", duel)  # the winner
    # a 3-way tiebreak is not heads-up
    trio = _end_state("alice", [("alice", 15), ("bob", 13), ("carol", 13)],
                      tiebreak=True, order=["alice", "bob", "carol"],
                      triggered_by="alice")
    assert not store._is_first_loser("bob", "alice", trio)
    # ...but whittled down to two, the remaining loser qualifies
    whittled = dict(trio, order=["alice", "bob"])
    assert store._is_first_loser("bob", "alice", whittled)
    assert not store._is_first_loser("carol", "alice", whittled)  # eliminated
    # a plain loss is not a heads-up tiebreak loss
    plain = _end_state("alice", [("alice", 13), ("bob", 8)], triggered_by="alice")
    assert not store._is_first_loser("bob", "alice", plain)


def test_snipe_win_requires_trigger_last_seat_and_no_tiebreak():
    # bob sits last and is first to 13: the game ended on his very bank
    snipe = _end_state("bob", [("alice", 5), ("bob", 13)],
                       order=["alice", "bob"], triggered_by="bob")
    assert store._is_snipe_win("bob", snipe)
    # triggering from an earlier seat means others answered — no snipe
    answered = _end_state("bob", [("alice", 13), ("bob", 15)],
                          order=["alice", "bob"], triggered_by="alice")
    assert not store._is_snipe_win("alice", answered)
    assert not store._is_snipe_win("bob", answered)
    # a tied trigger means the win came later (tiebreak), not instantly
    tied = _end_state("alice", [("alice", 14), ("bob", 13)], tiebreak=True,
                      order=["alice", "bob"], triggered_by="alice")
    assert not store._is_snipe_win("alice", tied)


def test_overtake_win_requires_a_different_trigger_and_no_tiebreak():
    comeback = _end_state("bob", [("alice", 13), ("bob", 15)],
                          order=["alice", "bob"], triggered_by="alice")
    assert store._is_overtake_win("bob", comeback)
    assert not store._is_overtake_win("alice", comeback)  # not the winner
    # holding the lead from the trigger home is not an overtake
    led_wire = _end_state("alice", [("alice", 13), ("bob", 9)],
                          order=["alice", "bob"], triggered_by="alice")
    assert not store._is_overtake_win("alice", led_wire)
    # a tiebreak means the winner was never behind at 13-vs-<13
    tied_then_won = _end_state("bob", [("alice", 14), ("bob", 15)],
                               tiebreak=True, order=["alice", "bob"],
                               triggered_by="alice")
    assert not store._is_overtake_win("bob", tied_then_won)


def test_predicates_are_legend_state_tolerant():
    # pre-feature finished games may lack the trigger field entirely
    legacy = {"status": "finished", "winner": "alice", "tiebreak": False,
              "order": ["alice", "bob"],
              "players": [{"id": "alice", "score": 13},
                          {"id": "bob", "score": 9}]}
    assert not store._is_snipe_win("alice", legacy)  # no trigger on record
    assert not store._is_overtake_win("alice", legacy)
    assert not store._is_first_loser("bob", "alice", legacy)
    assert not store._is_snipe_win("alice", None)
    assert not store._is_overtake_win("alice", None)
    assert not store._is_first_loser("bob", "alice", None)


# ---------------- new-count achievement tallies ----------------


def test_tally_achievements_sums_new_turn_counters_across_all_statuses():
    games = [
        ("T1", {"status": "active", "players": [
            {"id": "alice", "stoplight_busts": 1, "first_turn_13": 1,
             "first_seat_13": 1}]}, None),
        ("T1", {"status": "cancelled", "players": [
            {"id": "alice", "first_turn_13": 1}]}, None),
    ]
    a = store._tally_achievements(games)[("T1", "alice")]
    assert a["stoplight_busts"] == 1
    assert a["first_turn_13"] == 2
    assert a["first_seat_13"] == 1


def test_tally_achievements_counts_snipe_overtake_and_first_loser():
    games = [
        ("T1", _end_state("bob", [("alice", 5), ("bob", 13)],
                          order=["alice", "bob"], triggered_by="bob"), None),
        ("T1", _end_state("bob", [("alice", 13), ("bob", 15)],
                          order=["alice", "bob"], triggered_by="alice"), None),
        ("T1", _end_state("alice", [("alice", 14), ("bob", 12)], tiebreak=True,
                          order=["alice", "bob"], triggered_by="alice"), None),
    ]
    tally = store._tally_achievements(games)
    bob = tally[("T1", "bob")]
    assert bob["snipe_wins"] == 1
    assert bob["overtake_wins"] == 1
    assert bob["heads_up_losses"] == 1
    alice = tally[("T1", "alice")]
    assert alice["snipe_wins"] == 0
    assert alice["overtake_wins"] == 0
    assert alice["heads_up_losses"] == 0


def test_tally_achievements_new_counters_default_missing_fields_to_zero():
    # a pre-feature finished game has no order/trigger field and no turn
    # counters: the new feats tally to zero for it (and nothing crashes)
    legacy = {"status": "finished", "winner": "alice",
              "players": [{"id": "alice", "score": 14, "busts": 1},
                          {"id": "bob", "score": 9, "busts": 1}]}
    tally = store._tally_achievements([("T1", legacy, None)])
    alice = tally[("T1", "alice")]
    assert alice["snipe_wins"] == 0
    assert alice["overtake_wins"] == 0
    assert alice["heads_up_losses"] == 0
    assert alice["stoplight_busts"] == 0
    assert alice["first_turn_13"] == 0
    assert ("T1", "bob") not in tally  # a plain loser earns no slot


# ---------------- zero-brain streak fold (Vegetarian) ----------------


def _zed(fake_store, value):
    fake_store.record_turn_achievements(
        None, "T1", "alice", None,
        {"max_turn_rolls": 1, "zero_brain_turn": value},
    )


def test_zero_brain_streak_increments_and_tracks_best(fake_store):
    _zed(fake_store, 1)
    _zed(fake_store, 1)
    r = fake_store.stats[("T1", "alice")]
    assert r["zero_brain_streak_current"] == 2
    assert r["zero_brain_streak_best"] == 2


def test_zero_brain_streak_resets_on_a_banked_turn_and_best_is_sticky(
    fake_store,
):
    _zed(fake_store, 1)
    _zed(fake_store, 1)
    _zed(fake_store, 0)  # a turn that banked brains
    r = fake_store.stats[("T1", "alice")]
    assert r["zero_brain_streak_current"] == 0
    assert r["zero_brain_streak_best"] == 2  # the earlier drought is kept


def test_zero_brain_streak_crosses_the_vegetarian_bar_at_three(fake_store):
    for _ in range(3):
        _zed(fake_store, 1)
    r = fake_store.stats[("T1", "alice")]
    assert r["zero_brain_streak_best"] == 3
    veg = {a["key"]: a for a in achievements.evaluate(r)}
    assert veg["vegetarian"]["earned"]
    # two is not yet enough
    other = fake_store.stats.setdefault(("T1", "bob"), {})
    other["zero_brain_streak_best"] = 2
    assert not {a["key"]: a for a in achievements.evaluate(other)}[
        "vegetarian"
    ]["earned"]


def test_zero_brain_streak_untouched_by_an_interrupted_turn(fake_store):
    _zed(fake_store, 1)
    _zed(fake_store, 1)
    # a cancelled mid-turn fold carries no zero_brain_turn key at all
    fake_store.record_turn_achievements(
        None, "T1", "alice", None, {"max_turn_rolls": 2}
    )
    r = fake_store.stats[("T1", "alice")]
    assert r["zero_brain_streak_current"] == 2
    assert r["zero_brain_streak_best"] == 2
