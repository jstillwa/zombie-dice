"""Block Kit builders for lobby, turn, and game-over messages."""

from . import achievements
from . import engine as eng
from .assets import ASH_IMAGE, static_url

COLOR_EMOJI = {
    "green": ":large_green_square:",
    "yellow": ":large_yellow_square:",
    "red": ":large_red_square:",
}
FACE_EMOJI = {"brain": ":brain:", "shotgun": ":boom:", "runner": ":footprints:"}

HELP_TEXT = (
    ":zombie: *Zombie Dice* — eat brains, don't get shotgunned!\n"
    "• `/zd` — start a new game lobby in this channel\n"
    "• `/zd <N>` — new lobby that auto-starts once *N* players have joined\n"
    "• `/zd rematch` — instantly starts a new game with the same players, "
    "no lobby\n"
    "• `/zd nudge` — remind the current player it's their turn\n"
    "• `/zd reprompt` — resend the lobby/turn message if its buttons stop "
    "responding\n"
    "• `/zd cancel` — cancel the channel's game "
    "(game starter or workspace admins; anyone in the game once it's been "
    "idle 24h)\n"
    "• `/zd stats` — your personal stats\n"
    "• `/zd achievements` — your badge collection (there are secrets to find)\n"
    "• `/zd leaderboard` — workspace hall of fame, wall of shame & hall of "
    "luck\n"
    "• `/zd rules` — how to play\n"
    "Games are fully async — take your turn whenever. Idle games are nudged "
    "every 48h and cancelled after 8 days."
)

RULES_TEXT = (
    ":zombie: *How to play Zombie Dice* (official rules)\n"
    "You are a zombie out for brains. Be the first to eat *13 brains* to win.\n\n"
    "*The cup* holds *13 dice* in three colors — the color tells you the odds. "
    "Every die has *6 sides* (some brains, some shotguns, some runners):\n"
    "• *6 green* :large_green_square: — easy victims: "
    "3 :brain: · 1 :boom: · 2 :footprints:\n"
    "• *4 yellow* :large_yellow_square: — a coin flip: "
    "2 :brain: · 2 :boom: · 2 :footprints:\n"
    "• *3 red* :large_red_square: — they fight back: "
    "1 :brain: · 3 :boom: · 2 :footprints:\n\n"
    "*On your turn*, draw 3 dice at random from the cup and roll them. "
    "Each face:\n"
    "• :brain: *Brain* — a victim eaten. A point! Set the die aside.\n"
    "• :boom: *Shotgun* — you got shot. *Three shotguns* and you *bust*: "
    "your turn ends and every brain from this turn is lost.\n"
    "• :footprints: *Runner* — the victim fled. You *carry* that die and "
    "re-roll it on your next roll.\n\n"
    "After each roll, *bank* your brains to score them, or press your luck "
    "and roll again. Every roll is 3 dice: your *carried runners* first, "
    "topped up with fresh dice drawn from the cup. If the cup can't fill 3, "
    "your set-aside brain dice go back in — the brains you've gathered this "
    "turn stay safe.\n\n"
    "When someone banks their 13th brain, everyone else gets *one last "
    "turn* to beat them. Tied leaders battle in extra rounds until one "
    "zombie reigns supreme."
)


def _mention(user_id):
    return f"<@{user_id}>"


def _name(game, user_id):
    """Display name stored at join time, shown as plain text so it doesn't
    ping. Games from before names were stored fall back to a mention."""
    return (game.get("usernames") or {}).get(user_id) or _mention(user_id)


def dice_line(results):
    return "  ".join(f"{COLOR_EMOJI[r['color']]}{FACE_EMOJI[r['face']]}" for r in results)


def _runner_colors(runners):
    """Carried runners summarised by color, e.g. '2 Green, 1 Red'."""
    return ", ".join(
        f"{runners.count(c)} {c.capitalize()}"
        for c in ("green", "yellow", "red")
        if runners.count(c)
    )


def _history_line(entry):
    refill = ":recycle: " if entry.get("refilled") else ""
    return (
        f"Roll {entry['roll']}:  {dice_line(entry['results'])}"
        f"   ·   {refill}cup: {entry['cup']}"
    )


def _history_ctx(history):
    """One small grey line per past roll: dice + how many were left in the cup."""
    return _ctx("\n".join(_history_line(e) for e in history))


def _scoreboard(game):
    # Plain names, not mentions: the scoreboard rides on every turn message,
    # and mentions here would ping every player each time one is posted. The
    # turn header alone pings, and only the player whose turn it is.
    parts = []
    for i, pid in enumerate(game["order"]):
        p = eng.get_player(game, pid)
        marker = "▶ " if game["status"] == "active" and i == game["current"] else ""
        parts.append(f"{marker}{_name(game, pid)} {p['score']}")
    return "Scores: " + " · ".join(parts)


def _ctx(text):
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}


def _section(text):
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def _button(label, action_id, value, style=None):
    btn = {
        "type": "button",
        "text": {"type": "plain_text", "text": label, "emoji": True},
        "action_id": action_id,
        "value": value,
    }
    if style:
        btn["style"] = style
    return btn


def _lobby_hint(game):
    slots = game.get("slots")
    if slots:
        return (
            f"First to 13 :brain: wins. Auto-starts when *{slots}* zombies have "
            f"joined ({len(game['players'])}/{slots}) — the starter can also hit "
            "*Start* early."
        )
    return (
        "First to 13 :brain: wins. Solo play allowed. The game starter "
        "hits *Start* when everyone's in."
    )


def lobby_blocks(game, game_id):
    players = ", ".join(_mention(p["id"]) for p in game["players"]) or "_nobody yet_"
    gid = str(game_id)
    return [
        _section(
            f":zombie: *Zombie Dice* — {_mention(game['started_by'])} is "
            f"raising a horde!\nPlayers ({len(game['players'])}): {players}"
        ),
        _ctx(_lobby_hint(game)),
        {
            "type": "actions",
            "elements": [
                _button(":zombie: Join", "zd_join", gid),
                _button("Leave", "zd_leave", gid),
                _button(":book: Rules", "zd_rules", gid),
                _button(":game_die: Start game", "zd_start", gid, style="primary"),
                _button("Cancel", "zd_cancel", gid, style="danger"),
            ],
        },
    ]


def lobby_closed_blocks(game, reason_line):
    players = ", ".join(_mention(p["id"]) for p in game["players"]) or "_nobody_"
    return [
        _section(f":zombie: *Zombie Dice* — {reason_line}\nPlayers: {players}"),
    ]


def turn_header(game):
    flags = ""
    if game.get("tiebreak"):
        flags = " · :crossed_swords: TIEBREAKER"
    elif game.get("final_round"):
        flags = " · :rotating_light: FINAL ROUND"
    return (
        f":zombie: {_mention(eng.current_player_id(game))}'s turn — "
        f"round {game['round']}{flags}"
    )


def turn_blocks(game, game_id):
    turn = game["turn"]
    history = turn.get("history") or []
    value = f"{game_id}:{turn['rolls']}"
    blocks = [_section(f"*{turn_header(game)}*")]
    # Bank rides at the top, on its own row and styled green, kept well clear of
    # the Roll button down at the bottom — no more fat-fingered banks when you
    # meant to press your luck.
    if turn["rolls"] > 0:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    _button(
                        f":bank: Bank {turn['brains']} brains",
                        "zd_bank",
                        value,
                        style="primary",
                    )
                ],
            }
        )
    if turn["rolls"] == 0:
        blocks.append(_section("_Shake the cup... draw 3 dice... and roll!_"))
    else:
        if len(history) > 1:
            blocks.append(_history_ctx(history[:-1]))
        blocks.append(
            _section(f"Roll {turn['rolls']}:  {dice_line(turn['last_roll'])}")
        )
    cup = turn["cup"]
    cup_line = (
        f":cup_with_straw: Cup Contents: {eng.cup_total(cup)} dice, "
        f"{cup['green']} Green, {cup['yellow']} Yellow, {cup['red']} Red"
    )
    if turn["cup_refilled"]:
        cup_line += "   _(cup refilled!)_"
    status_lines = [
        f":brain: Brains Gathered: *{turn['brains']}*   "
        f":boom: Shotguns: *{turn['shotguns']}/3*",
        cup_line,
    ]
    if turn["runners"]:
        status_lines.append(
            f":footprints: Carrying: {_runner_colors(turn['runners'])}"
        )
    blocks.append(_ctx("\n".join(status_lines)))
    blocks.append(
        {
            "type": "actions",
            "elements": [
                _button(":game_die: Roll", "zd_roll", value, style="primary")
            ],
        }
    )
    blocks.append(_ctx(_scoreboard(game)))
    return blocks


def turn_end_blocks(game, player_id, outcome_line, history, round_no):
    """Final state of a turn message: full roll history, outcome, no buttons."""
    history = history or []
    blocks = [
        _section(f"*:zombie: {_mention(player_id)}'s turn — round {round_no}*")
    ]
    if len(history) > 1:
        blocks.append(_history_ctx(history[:-1]))
    if history:
        last = history[-1]
        blocks.append(
            _section(f"Roll {last['roll']}:  {dice_line(last['results'])}")
        )
    blocks.append(_section(outcome_line))
    blocks.append(_ctx(_scoreboard(game)))
    return blocks


def game_over_blocks(game):
    # Real mentions on purpose: game over is the one moment everyone gets a
    # ping, win or lose.
    winner = eng.get_player(game, game["winner"])
    finals = sorted(game["players"], key=lambda p: -p["score"])
    lines = "\n".join(
        f"{i + 1}. {_mention(p['id'])} — {p['score']} :brain:"
        f"{'  :trophy:' if p['id'] == game['winner'] else ''}"
        for i, p in enumerate(finals)
    )
    return [
        _section(
            f":trophy: *{_mention(winner['id'])} wins with "
            f"{winner['score']} brains!* :zombie::brain:\n\n{lines}"
        ),
        _ctx(
            "GG! `/zd rematch` for an instant rematch with the same crew, "
            "`/zd` for a new one · `/zd leaderboard` for the hall of fame"
        ),
    ]


def cancelled_blocks(game, by_user, reason="cancelled"):
    return [
        _section(
            f":zombie: *Zombie Dice* — game {reason} by {_mention(by_user)}. "
            "The horde returns to its graves. `/zd` to rise again!"
        )
    ]


def expired_text():
    return (
        ":zombie: *Zombie Dice* — this game shambled off after 8 days of "
        "inactivity and has expired. `/zd` to start fresh!"
    )


def _luck_line(s):
    """A luck summary for the personal stats card, or '' before enough rolls to
    say anything meaningful. Net rating plus the tale of the tape: how many
    brains the dice owed vs paid, and how the press-your-luck calls broke."""
    rolls = s.get("luck_rolls") or 0
    if rolls < eng.MIN_LUCK_ROLLS_FOR_STATS:
        return ""
    net = (s.get("luck_outcome") or 0.0) + (s.get("luck_survival") or 0.0)
    verdict = "blessed" if net > 0 else "cursed" if net < 0 else "dead even"
    return (
        f"\n:four_leaf_clover: Luck: *{net:+.1f}* ({verdict}) over {rolls} rolls   "
        f"— dice {s['luck_outcome']:+.1f} · nerve {s['luck_survival']:+.1f}"
    )


def _latest_earned(evald, earned):
    """The badge to headline as "latest". When we have the persisted `earned`
    ({key: claim_seq}), it's the one with the max claim_seq — a distinct,
    increasing per-claim stamp, so the max is the true latest unlock with no
    tie-break needed (Codex finding 6). Retired/unknown keys are excluded from
    the max: reconcile_claims deliberately retains them, so a retired key can
    hold the top claim_seq, but it isn't in the earned catalog — restricting the
    max to catalog-present keys picks the highest-claim_seq badge still in the
    catalog. Keys with claim_seq 0 are also excluded: 0 is the sentinel for a
    silently-seeded already-earned badge (no real unlock order known — a batch
    seed would otherwise encode alphabetical order). When a persisted `earned`
    set is present but yields no real (non-zero, catalog-present) candidate —
    e.g. a veteran whose only claims are seed sentinels — there is NO meaningful
    "latest", so return None and let the caller omit the headline; catalog order
    is not a truthful substitute for an unknown unlock order (Codex v6 P3).

    Only a 2-arg caller (no persisted set at all — `earned` falsy) falls back to
    the catalog-order heuristic (the last-in-catalog earned badge), the pure
    stats-only behavior the pre-persistence path relies on."""
    earned_dicts = [a for a in evald if a["earned"]]
    if not earned_dicts:
        return None
    if earned:
        by_key = {a["key"]: a for a in earned_dicts}
        candidates = {
            k: seq for k, seq in earned.items() if k in by_key and seq
        }
        # A non-empty persisted set with no real candidate is seed-only: its
        # unlock order is unknown, so report no latest rather than a catalog guess.
        return by_key[max(candidates, key=candidates.get)] if candidates else None
    return earned_dicts[-1]


def _achievements_line(s, earned=None):
    """The earned-achievements summary + `(n/total)` teaser for the stats card:
    the most-recently-unlocked earned badge as a headline, and the count so
    players know there's more to find. `earned` is store.earned_achievements's
    {key: claim_seq}; when present it drives both the count union and the true
    "latest" (by claim order)."""
    earned_keys = earned.keys() if earned else None
    n, total = achievements.earned_count(s, earned_keys)
    line = f"\n:trophy: Achievements: *{n}/{total}* unlocked"
    latest = _latest_earned(achievements.evaluate(s, earned_keys), earned)
    if latest:
        line += f"   — latest: {latest['emoji']} *{latest['name']}*"
    line += "   ·   `/zd achievements` to see them all"
    return line


def stats_text(user_id, s, earned=None):
    if not s:
        return f"{_mention(user_id)} has no recorded games yet. `/zd` to fix that!"
    return (
        f"*Stats for {_mention(user_id)}*\n"
        f":trophy: Wins: *{s['wins']}* / {s['games']} games   "
        f":brain: Brains banked: *{s['brains']}*   "
        f":boom: Busts: *{s['busts']}*   "
        f":star2: Best turn: *{s['best_turn']}* brains"
        f"{_luck_line(s)}"
        f"{_achievements_line(s, earned)}"
    )


def _achievement_row(a):
    """One achievement's line for the /zd achievements catalog. Earned badges
    show the emoji, name (revealed even for secrets) and a ✓. A locked secret
    stays hidden as `🔒 ??? — hint`; a locked non-secret shows how to earn it
    plus a progress meter."""
    if a["earned"]:
        return f"{a['emoji']} *{a['name']}* :white_check_mark: — {a['description']}"
    if a["secret"]:
        return f":lock: *???* — _{a['hint']}_"
    return (
        f"{a['emoji']} *{a['name']}* — {a['description']}  "
        f"`{a['progress_label']}`"
    )


def achievements_blocks(user_id, s, earned=None):
    """Full catalog with progress, grouped by category, secret-aware. `earned`
    is store.earned_achievements's {key: claim_seq}; its keys union into the
    earned set so a value-relockable badge still reads as earned (Codex
    finding 1)."""
    evald = achievements.evaluate(s, earned.keys() if earned else None)
    n = sum(1 for a in evald if a["earned"])
    total = len(evald)
    blocks = [
        _section(
            f":trophy: *Achievements for {_mention(user_id)}* — "
            f"*{n}/{total}* unlocked"
        )
    ]
    seen_categories = []
    for a in evald:
        if a["category"] not in seen_categories:
            seen_categories.append(a["category"])
    for category in seen_categories:
        rows = [_achievement_row(a) for a in evald if a["category"] == category]
        blocks.append(_section(f"*{category}*\n" + "\n".join(rows)))
    return blocks


def unlock_blocks(specs):
    """The private DM body announcing newly-earned achievements. Secret badges
    reveal their real name here now that they're earned."""
    lines = "\n".join(f"{a['emoji']} *{a['name']}* — {a['description']}" for a in specs)
    header = (
        ":trophy: *Achievement unlocked!*"
        if len(specs) == 1
        else ":trophy: *Achievements unlocked!*"
    )
    return [
        _section(f"{header}\n{lines}"),
        _ctx("See all: `/zd achievements`"),
    ]


def unlock_fallback_text(specs):
    names = ", ".join(a["name"] for a in specs)
    return f":trophy: Achievement unlocked: {names}"


def outcome_busted(user_id, brains_lost):
    return (
        f":boom::boom::boom: *BUSTED!* {_mention(user_id)} takes three shotgun blasts "
        f"and drops *{brains_lost}* brains. :skull:"
    )


def outcome_banked(user_id, banked, total):
    return f":bank: {_mention(user_id)} banks *{banked}* brains — *{total}* total."


def final_round_warning():
    return " :rotating_light: Final round — last chance to beat them!"


def nudge_text(user_id, link):
    return f"{_mention(user_id)} :zombie: braaains are waiting — it's your roll!{link}"


def lobby_nudge_text(starter_id):
    return f"The game hasn't started — poke {_mention(starter_id)} to hit Start."


def cancel_ack_text():
    return "Game cancelled. :headstone:"


# Fallback texts (chat_postMessage/chat_update `text` next to blocks).


def lobby_posted_text(starter_id):
    return f"Zombie Dice: {_mention(starter_id)} started a game! Join the horde!"


def lobby_updated_text():
    return "Zombie Dice lobby updated"


def game_started_text():
    return "Zombie Dice game started"


def turn_posted_text(user_id):
    return f"Zombie Dice: it's {_mention(user_id)}'s turn!"


def rolled_text(user_id):
    return f"Zombie Dice: {_mention(user_id)} rolled!"


def game_over_text(winner_id):
    return f"Zombie Dice: {_mention(winner_id)} wins!"


def cancelled_fallback_text():
    return "Game cancelled"


def leaderboard_blocks(rows, shame_rows=None, luck=None, odds_rows=None):
    if not rows:
        return [_section("No games finished yet. `/zd` to make history!")]
    medals = [":first_place_medal:", ":second_place_medal:", ":third_place_medal:"]
    lines = "\n".join(
        f"{medals[i] if i < 3 else f'{i + 1}.'} {_mention(r['user_id'])} — "
        f":trophy: {r['wins']} wins · :brain: {r['brains']} brains · "
        f":boom: {r['busts']} busts"
        for i, r in enumerate(rows)
    )
    blocks = [_section(f":zombie: *Zombie Dice — Hall of Fame*\n\n{lines}")]
    shame = _wall_of_shame_text(shame_rows or [])
    if shame:
        blocks.append({"type": "divider"})
        blocks.append(_shame_section(shame))
    luck_text = _hall_of_luck_text(luck or {}, odds_rows or [])
    if luck_text:
        blocks.append({"type": "divider"})
        blocks.append(_section(luck_text))
    return blocks


def _shame_section(text):
    """Ash and his boomstick stand guard to the right of the roll of dishonour
    (when the app has a public URL to serve the art from)."""
    section = _section(text)
    url = static_url(ASH_IMAGE)
    if url:
        section["accessory"] = {
            "type": "image",
            "image_url": url,
            "alt_text": "Ash from Evil Dead brandishing his boomstick",
        }
    return section


def _shame_lines(rows, key, emoji, header):
    """A category header followed by one ranked offender per line — worst
    first, like the Hall of Fame — or '' when nobody qualifies."""
    leaders = sorted((r for r in rows if r.get(key)), key=lambda r: -r[key])[:5]
    if not leaders:
        return ""
    lines = [header]
    for i, r in enumerate(leaders, 1):
        lines.append(f"{i}) {_mention(r['user_id'])} {emoji} ×{r[key]}")
    return "\n".join(lines)


def _wall_of_shame_text(rows):
    parts = [
        _shame_lines(
            rows, "first_roll_busts", ":boom:",
            ":boom::boom::boom: *Instant wipeouts* (3 shotguns on the opening "
            "roll):",
        ),
        _shame_lines(
            rows, "lost_with_12", ":sob:",
            ":sob: *Died at 12* (lost one brain from glory):",
        ),
        _shame_lines(
            rows, "brains_dropped", ":brain:",
            ":brain: *Total Brains Dropped* (brains lost to busts):",
        ),
    ]
    body = "\n\n".join(p for p in parts if p)
    if not body:
        return ""
    return f":skull: *Zombie Dice — Wall of Shame*\n\n{body}"


def _cup_phrase(cup):
    """A cup summary for the odds story, e.g. 'all-red cup' / '3 dice left'."""
    if not cup:
        return "an empty cup"
    present = [(c, cup.get(c, 0)) for c in ("green", "yellow", "red")]
    present = [(c, n) for c, n in present if n]
    total = sum(n for _, n in present)
    if len(present) == 1:
        return f"an all-{present[0][0]} cup"
    return f"{total} dice left"


def _odds_story(row):
    """One 'Against All Odds' line: who, the odds beaten, and the moment."""
    snap = row.get("snapshot") or {}
    odds = eng.odds_against(row["best_odds"])
    shotguns = snap.get("shotguns", 0)
    brains = snap.get("brains", 0)
    cup = _cup_phrase(snap.get("cup"))
    banked = snap.get("banked", brains)
    return (
        f"{_mention(row['user_id'])} — *{odds}:1* — sat on {shotguns} "
        f":boom: with {brains} :brain: at risk, {cup}, pressed on and banked "
        f"*{banked}* :brain:"
    )


def _luck_lines(rows, emoji, header):
    """A ranked luck category — most-extreme first — or '' when empty."""
    if not rows:
        return ""
    lines = [header]
    for i, r in enumerate(rows, 1):
        lines.append(f"{i}) {_mention(r['user_id'])} {emoji} {r['net_luck']:+.1f}")
    return "\n".join(lines)


def _hall_of_luck_text(luck, odds_rows):
    parts = [
        _luck_lines(
            luck.get("luckiest", []), ":four_leaf_clover:",
            ":four_leaf_clover: *Luckiest* (beat the dice by the widest margin):",
        ),
        _luck_lines(
            luck.get("cursed", []), ":skull_and_crossbones:",
            ":skull_and_crossbones: *Cursed* (the dice gods forsook them):",
        ),
    ]
    if odds_rows:
        story = [":game_die: *Against All Odds* (most bullshit wins of all time):"]
        for r in odds_rows:
            story.append(f"• {_odds_story(r)}")
        parts.append("\n".join(story))
    body = "\n\n".join(p for p in parts if p)
    if not body:
        return ""
    return f":four_leaf_clover: *Zombie Dice — Hall of Luck*\n\n{body}"
