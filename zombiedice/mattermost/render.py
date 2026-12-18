"""Mattermost renderers, mirroring ui.py.

Differences from Slack are deliberate: literal unicode emoji (Mattermost
shortcode names differ from Slack's), **bold** (Slack's *bold* is italic in
Mattermost), and @username mentions resolved from game["usernames"].

Views are MMView(message, props): message is the post's markdown body,
props carries the interactive attachments. Posts are updated with PUT, which
replaces props wholesale, so every view always carries its complete
attachments — terminal views carry attachments with no actions, which is how
buttons disappear.

Button clicks POST the confidential integration.context back to
/mattermost/actions: s = server id, k = per-server callback secret (the only
authentication — Mattermost doesn't sign callbacks), a = action, g = game id,
r = expected roll count for turn actions.
"""

from dataclasses import dataclass, field

from .. import achievements
from .. import engine as eng
from ..assets import ASH_IMAGE, static_url
from . import public_base_url

COLOR_EMOJI = {"green": "🟩", "yellow": "🟨", "red": "🟥"}
FACE_EMOJI = {"brain": "🧠", "shotgun": "💥", "runner": "🦶"}

HELP_TEXT = (
    "🧟 **Zombie Dice** — eat brains, don't get shotgunned!\n"
    "• `/zd` — start a new game lobby in this channel\n"
    "• `/zd <N>` — new lobby that auto-starts once **N** players have joined\n"
    "• `/zd rematch` — instantly starts a new game with the same players, "
    "no lobby\n"
    "• `/zd nudge` — remind the current player it's their turn\n"
    "• `/zd reprompt` — resend the lobby/turn message if its buttons stop "
    "responding\n"
    "• `/zd cancel` — cancel the channel's game "
    "(game starter or system admins; anyone in the game once it's been "
    "idle 24h)\n"
    "• `/zd stats` — your personal stats\n"
    "• `/zd achievements` — your badge collection (there are secrets to find)\n"
    "• `/zd leaderboard` — the server's hall of fame, wall of shame & hall of "
    "luck\n"
    "• `/zd rules` — how to play\n"
    "Games are fully async — take your turn whenever. Idle games are nudged "
    "every 48h and cancelled after 8 days."
)

RULES_TEXT = (
    "🧟 **How to play Zombie Dice** (official rules)\n"
    "You are a zombie out for brains. Be the first to eat **13 brains** to "
    "win.\n\n"
    "**The cup** holds **13 dice** in three colors — the color tells you the "
    "odds. Every die has **6 sides** (some brains, some shotguns, some "
    "runners):\n"
    "• **6 green** 🟩 — easy victims: 3 🧠 · 1 💥 · 2 🦶\n"
    "• **4 yellow** 🟨 — a coin flip: 2 🧠 · 2 💥 · 2 🦶\n"
    "• **3 red** 🟥 — they fight back: 1 🧠 · 3 💥 · 2 🦶\n\n"
    "**On your turn**, draw 3 dice at random from the cup and roll them. "
    "Each face:\n"
    "• 🧠 **Brain** — a victim eaten. A point! Set the die aside.\n"
    "• 💥 **Shotgun** — you got shot. **Three shotguns** and you **bust**: "
    "your turn ends and every brain from this turn is lost.\n"
    "• 🦶 **Runner** — the victim fled. You **carry** that die and re-roll "
    "it on your next roll.\n\n"
    "After each roll, **bank** your brains to score them, or press your luck "
    "and roll again. Every roll is 3 dice: your **carried runners** first, "
    "topped up with fresh dice drawn from the cup. If the cup can't fill 3, "
    "your set-aside brain dice go back in — the brains you've gathered this "
    "turn stay safe.\n\n"
    "When someone banks their 13th brain, everyone else gets **one last "
    "turn** to beat them. Tied leaders battle in extra rounds until one "
    "zombie reigns supreme."
)


@dataclass
class MMView:
    message: str
    props: dict = field(default_factory=lambda: {"attachments": []})


def mention(game, user_id, extra=None):
    username = (game.get("usernames") or {}).get(user_id)
    if not username and extra:
        username = extra.get(user_id)
    return f"@{username}" if username else user_id


def dice_line(results):
    return "  ".join(
        f"{COLOR_EMOJI[r['color']]}{FACE_EMOJI[r['face']]}" for r in results
    )


def _runner_colors(runners):
    """Carried runners summarised by color, e.g. '2 Green, 1 Red'."""
    return ", ".join(
        f"{runners.count(c)} {c.capitalize()}"
        for c in ("green", "yellow", "red")
        if runners.count(c)
    )


def _history_line(entry):
    """One line per past roll: dice + how many were left in the cup."""
    refill = "♻️ " if entry.get("refilled") else ""
    return (
        f"Roll {entry['roll']}:  {dice_line(entry['results'])}"
        f"   ·   {refill}cup: {entry['cup']}"
    )


def _plain_name(game, user_id):
    """Username without the @ so it reads as plain text and doesn't ping."""
    return (game.get("usernames") or {}).get(user_id) or user_id


def _scoreboard(game):
    # Plain names, not mentions: the scoreboard rides on every turn message,
    # and mentions here would ping every player each time one is posted. The
    # turn header alone pings, and only the player whose turn it is.
    parts = []
    for i, pid in enumerate(game["order"]):
        p = eng.get_player(game, pid)
        marker = "▶ " if game["status"] == "active" and i == game["current"] else ""
        parts.append(f"{marker}{_plain_name(game, pid)} {p['score']}")
    return "Scores: " + " · ".join(parts)


def _button(server, label, action, game_id, rolls=None, style=None):
    context = {
        "s": server["id"],
        "k": server["callback_secret"],
        "a": action,
        "g": game_id,
    }
    if rolls is not None:
        context["r"] = rolls
    btn = {
        # The click route is /actions/{action_id:[A-Za-z0-9]+} — ids must be
        # strictly alphanumeric or clicks 404 inside Mattermost.
        "id": action.replace("_", ""),
        "type": "button",
        "name": label,
        "integration": {
            "url": f"{public_base_url()}/mattermost/actions",
            "context": context,
        },
    }
    if style:
        btn["style"] = style
    return btn


def _lobby_hint(game):
    slots = game.get("slots")
    if slots:
        return (
            f"First to 13 🧠 wins. Auto-starts when **{slots}** zombies have "
            f"joined ({len(game['players'])}/{slots}) — the starter can also hit "
            "**Start** early."
        )
    return (
        "First to 13 🧠 wins. Solo play allowed. The game starter "
        "hits **Start** when everyone's in."
    )


def lobby(server, game, game_id):
    players = ", ".join(mention(game, p["id"]) for p in game["players"]) or "_nobody yet_"
    message = (
        f"🧟 **Zombie Dice** — {mention(game, game['started_by'])} is "
        f"raising a horde!\nPlayers ({len(game['players'])}): {players}"
    )
    attachment = {
        "text": _lobby_hint(game),
        "actions": [
            _button(server, "🧟 Join", "zd_join", game_id),
            _button(server, "Leave", "zd_leave", game_id),
            _button(server, "📖 Rules", "zd_rules", game_id),
            _button(server, "🎲 Start game", "zd_start", game_id, style="primary"),
            _button(server, "Cancel", "zd_cancel", game_id, style="danger"),
        ],
    }
    return MMView(message, {"attachments": [attachment]})


def lobby_closed(game, reason_line):
    players = ", ".join(mention(game, p["id"]) for p in game["players"]) or "_nobody_"
    return MMView(f"🧟 **Zombie Dice** — {reason_line}\nPlayers: {players}")


def turn_header(game):
    flags = ""
    if game.get("tiebreak"):
        flags = " · ⚔️ TIEBREAKER"
    elif game.get("final_round"):
        flags = " · 🚨 FINAL ROUND"
    return (
        f"🧟 {mention(game, eng.current_player_id(game))}'s turn — "
        f"round {game['round']}{flags}"
    )


def turn(server, game, game_id):
    t = game["turn"]
    history = t.get("history") or []
    lines = [f"**{turn_header(game)}**"]
    if t["rolls"] == 0:
        lines.append("_Shake the cup... draw 3 dice... and roll!_")
    else:
        lines.extend(_history_line(e) for e in history[:-1])
        lines.append(f"**Roll {t['rolls']}:**  {dice_line(t['last_roll'])}")
    cup = t["cup"]
    cup_line = (
        f"🥤 Cup Contents: {eng.cup_total(cup)} dice, "
        f"{cup['green']} Green, {cup['yellow']} Yellow, {cup['red']} Red"
    )
    if t["cup_refilled"]:
        cup_line += "   _(cup refilled!)_"
    lines.append(
        f"🧠 Brains Gathered: **{t['brains']}**   "
        f"💥 Shotguns: **{t['shotguns']}/3**"
    )
    lines.append(cup_line)
    if t["runners"]:
        lines.append(f"🦶 Carrying: {_runner_colors(t['runners'])}")

    roll_btn = _button(
        server, "🎲 Roll", "zd_roll", game_id, rolls=t["rolls"], style="primary"
    )
    if t["rolls"] > 0:
        bank_btn = _button(
            server, f"🏦 Bank {t['brains']} brains", "zd_bank", game_id,
            rolls=t["rolls"], style="success",
        )
        # Bank leads in its own green-accented attachment, set well apart from
        # the Roll button below so the two are hard to mix up.
        attachments = [
            {"color": "#43a047", "actions": [bank_btn]},
            {"text": _scoreboard(game), "actions": [roll_btn]},
        ]
    else:
        attachments = [{"text": _scoreboard(game), "actions": [roll_btn]}]
    return MMView("\n".join(lines), {"attachments": attachments})


def turn_end(game, player_id, outcome_line, history, round_no):
    """Final state of a turn message: full roll history, outcome, no buttons."""
    history = history or []
    lines = [f"**🧟 {mention(game, player_id)}'s turn — round {round_no}**"]
    lines.extend(_history_line(e) for e in history[:-1])
    if history:
        last = history[-1]
        lines.append(f"**Roll {last['roll']}:**  {dice_line(last['results'])}")
    lines.append(outcome_line)
    return MMView("\n".join(lines), {"attachments": [{"text": _scoreboard(game)}]})


def game_over(game):
    # Real mentions on purpose: game over is the one moment everyone gets a
    # ping, win or lose.
    winner = eng.get_player(game, game["winner"])
    finals = sorted(game["players"], key=lambda p: -p["score"])
    lines = "\n".join(
        f"{i + 1}. {mention(game, p['id'])} — {p['score']} 🧠"
        f"{'  🏆' if p['id'] == game['winner'] else ''}"
        for i, p in enumerate(finals)
    )
    return MMView(
        f"🏆 **{mention(game, winner['id'])} wins with "
        f"{winner['score']} brains!** 🧟🧠\n\n{lines}\n\n"
        "GG! `/zd rematch` for an instant rematch with the same crew, "
        "`/zd` for a new one · `/zd leaderboard` for the hall of fame"
    )


def cancelled(game, by_user, reason="cancelled", extra=None):
    return MMView(
        f"🧟 **Zombie Dice** — game {reason} by {mention(game, by_user, extra)}. "
        "The horde returns to its graves. `/zd` to rise again!"
    )


def expired_text():
    return (
        "🧟 **Zombie Dice** — this game shambled off after 8 days of "
        "inactivity and has expired. `/zd` to start fresh!"
    )


def _luck_line(s):
    rolls = s.get("luck_rolls") or 0
    if rolls < eng.MIN_LUCK_ROLLS_FOR_STATS:
        return ""
    net = (s.get("luck_outcome") or 0.0) + (s.get("luck_survival") or 0.0)
    verdict = "blessed" if net > 0 else "cursed" if net < 0 else "dead even"
    return (
        f"\n🍀 Luck: **{net:+.1f}** ({verdict}) over {rolls} rolls   "
        f"— dice {s['luck_outcome']:+.1f} · nerve {s['luck_survival']:+.1f}"
    )


def _latest_earned(evald, earned):
    """The badge to headline as "latest". With the persisted `earned`
    ({key: claim_seq}), it's the one with the max claim_seq — a distinct,
    increasing per-claim stamp, so the max is the true latest unlock with no
    tie-break needed (Codex finding 6). Retired/unknown keys are excluded from
    the max: reconcile_claims retains them, so a retired key can hold the top
    claim_seq while being absent from the earned catalog — restricting the max
    to catalog-present keys picks the highest-claim_seq badge still in the
    catalog. Keys with claim_seq 0 are also excluded: 0 is the sentinel for a
    silently-seeded already-earned badge (no real unlock order — a batch seed
    would otherwise encode alphabetical order). When a persisted `earned` set is
    present but yields no real (non-zero, catalog-present) candidate — a veteran
    whose only claims are seed sentinels — there is NO meaningful "latest", so
    return None and let the caller omit the headline; catalog order is not a
    truthful substitute for an unknown unlock order (Codex v6 P3). Only a 2-arg
    caller (no persisted set at all) falls back to the catalog-order heuristic
    (last-in-catalog earned badge). Mirrors ui._latest_earned."""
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
    line = f"\n🏆 Achievements: **{n}/{total}** unlocked"
    latest = _latest_earned(achievements.evaluate(s, earned_keys), earned)
    if latest:
        line += f"   — latest: {latest['emoji']} **{latest['name']}**"
    line += "   ·   `/zd achievements` to see them all"
    return line


def stats_text(username, s, earned=None):
    if not s:
        return f"@{username} has no recorded games yet. `/zd` to fix that!"
    return (
        f"**Stats for @{username}**\n"
        f"🏆 Wins: **{s['wins']}** / {s['games']} games   "
        f"🧠 Brains banked: **{s['brains']}**   "
        f"💥 Busts: **{s['busts']}**   "
        f"🌟 Best turn: **{s['best_turn']}** brains"
        f"{_luck_line(s)}"
        f"{_achievements_line(s, earned)}"
    )


def _achievement_row(a):
    """One achievement's line for the /zd achievements catalog. Earned badges
    reveal name (even secrets) with a ✅; a locked secret stays 🔒 ??? + hint; a
    locked non-secret shows how to earn it plus a progress meter."""
    if a["earned"]:
        return f"{a['emoji']} **{a['name']}** ✅ — {a['description']}"
    if a["secret"]:
        return f"🔒 **???** — _{a['hint']}_"
    return f"{a['emoji']} **{a['name']}** — {a['description']}  `{a['progress_label']}`"


def achievements_text(username, s, earned=None):
    """Full catalog with progress, grouped by category, secret-aware. `earned`
    is store.earned_achievements's {key: claim_seq}; its keys union into the
    earned set so a value-relockable badge still reads as earned (Codex
    finding 1)."""
    evald = achievements.evaluate(s, earned.keys() if earned else None)
    n = sum(1 for a in evald if a["earned"])
    total = len(evald)
    lines = [f"🏆 **Achievements for @{username}** — **{n}/{total}** unlocked"]
    seen = []
    for a in evald:
        if a["category"] not in seen:
            seen.append(a["category"])
    for category in seen:
        lines.append(f"\n**{category}**")
        lines.extend(
            _achievement_row(a) for a in evald if a["category"] == category
        )
    return "\n".join(lines)


def unlock_text(specs):
    """The private DM body announcing newly-earned achievements. Secret badges
    reveal their real name here now that they're earned."""
    header = (
        "🏆 **Achievement unlocked!**"
        if len(specs) == 1
        else "🏆 **Achievements unlocked!**"
    )
    lines = [header]
    lines.extend(f"{a['emoji']} **{a['name']}** — {a['description']}" for a in specs)
    lines.append("\nSee all: `/zd achievements`")
    return "\n".join(lines)


def _shame_name(row):
    return f"@{row['username']}" if row.get("username") else row["user_id"]


def _shame_block(rows, key, emoji, header):
    """A category header followed by one ranked offender per line — worst
    first, like the Hall of Fame — or '' when nobody qualifies."""
    leaders = sorted((r for r in rows if r.get(key)), key=lambda r: -r[key])[:5]
    if not leaders:
        return ""
    lines = [header]
    for i, r in enumerate(leaders, 1):
        lines.append(f"{i}) {_shame_name(r)} {emoji} ×{r[key]}")
    return "\n".join(lines)


def _wall_of_shame_body(rows):
    """The shame roll as attachment text (its title rides on the attachment),
    or '' when nobody's earned a dishonourable mention."""
    parts = [
        _shame_block(
            rows, "first_roll_busts", "💥",
            "💥💥💥 **Instant wipeouts** (3 shotguns on the opening roll):",
        ),
        _shame_block(
            rows, "lost_with_12", "😭",
            "😭 **Died at 12** (lost one brain from glory):",
        ),
        _shame_block(
            rows, "brains_dropped", "🧠",
            "🧠 **Total Brains Dropped** (brains lost to busts):",
        ),
    ]
    return "\n\n".join(p for p in parts if p)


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
    snap = row.get("snapshot") or {}
    odds = eng.odds_against(row["best_odds"])
    shotguns = snap.get("shotguns", 0)
    brains = snap.get("brains", 0)
    banked = snap.get("banked", brains)
    return (
        f"{_shame_name(row)} — **{odds}:1** — sat on {shotguns} 💥 with "
        f"{brains} 🧠 at risk, {_cup_phrase(snap.get('cup'))}, pressed on and "
        f"banked **{banked}** 🧠"
    )


def _luck_block(rows, emoji, header):
    if not rows:
        return ""
    lines = [header]
    for i, r in enumerate(rows, 1):
        lines.append(f"{i}) {_shame_name(r)} {emoji} {r['net_luck']:+.1f}")
    return "\n".join(lines)


def _hall_of_luck_body(luck, odds_rows):
    parts = [
        _luck_block(
            luck.get("luckiest", []), "🍀",
            "🍀 **Luckiest** (beat the dice by the widest margin):",
        ),
        _luck_block(
            luck.get("cursed", []), "☠️",
            "☠️ **Cursed** (the dice gods forsook them):",
        ),
    ]
    if odds_rows:
        story = ["🎲 **Against All Odds** (most bullshit wins of all time):"]
        for r in odds_rows:
            story.append(f"• {_odds_story(r)}")
        parts.append("\n".join(story))
    return "\n\n".join(p for p in parts if p)


def leaderboard(rows, shame_rows=None, luck=None, odds_rows=None):
    if not rows:
        return MMView("No games finished yet. `/zd` to make history!")
    medals = ["🥇", "🥈", "🥉"]
    lines = "\n".join(
        f"{medals[i] if i < 3 else f'{i + 1}.'} "
        f"{'@' + r['username'] if r.get('username') else r['user_id']} — "
        f"🏆 {r['wins']} wins · 🧠 {r['brains']} brains · "
        f"💥 {r['busts']} busts"
        for i, r in enumerate(rows)
    )
    message = f"🧟 **Zombie Dice — Hall of Fame**\n\n{lines}"
    attachments = []
    body = _wall_of_shame_body(shame_rows or [])
    if body:
        # The shame roll rides in a blood-red attachment with Ash's boomstick
        # standing guard as a thumbnail off to the side.
        attachment = {
            "color": "#8b0000",
            "title": "🧟 Zombie Dice — Wall of Shame",
            "text": body,
        }
        url = static_url(ASH_IMAGE)
        if url:
            attachment["thumb_url"] = url
        attachments.append(attachment)
    luck_body = _hall_of_luck_body(luck or {}, odds_rows or [])
    if luck_body:
        attachments.append({
            "color": "#2e7d32",  # a lucky green, set apart from the shame red
            "title": "🍀 Zombie Dice — Hall of Luck",
            "text": luck_body,
        })
    if not attachments:
        return MMView(message)
    return MMView(message, {"attachments": attachments})


def outcome_busted(game, user_id, brains_lost):
    return (
        f"💥💥💥 **BUSTED!** {mention(game, user_id)} takes three shotgun blasts "
        f"and drops **{brains_lost}** brains. 💀"
    )


def outcome_banked(game, user_id, banked, total):
    return f"🏦 {mention(game, user_id)} banks **{banked}** brains — **{total}** total."


def final_round_warning():
    return " 🚨 Final round — last chance to beat them!"


def nudge_text(game, user_id, link):
    return f"{mention(game, user_id)} 🧟 braaains are waiting — it's your roll!{link}"


def lobby_nudge_text(game):
    return (
        f"The game hasn't started — poke {mention(game, game['started_by'])} "
        "to hit Start."
    )


def cancel_ack_text():
    return "Game cancelled. 🪦"
