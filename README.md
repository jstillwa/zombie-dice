# 🧟 Zombie Dice for Slack & Mattermost

Press-your-luck dice game ([Zombie Dice](https://www.sjgames.com/dice/zombiedice/),
Steve Jackson Games) played right in a Slack or Mattermost channel. Multi-tenant,
async-friendly, with persistent stats and a leaderboard. One deployment serves
both platforms concurrently.

## How it works

- `/zd` opens a lobby in the channel — Join / Rules / Start buttons
  (the Rules button shows the full rules privately, only to whoever clicks it)
- `/zd <N>` opens a lobby that auto-starts the moment `N` players have joined,
  so nobody has to remember to hit Start
- `/zd rematch` instantly starts a new game with the same players as the
  channel's last game — no lobby, no Start click
- Each turn is one message that updates in place as the player rolls
- 🧠 brains score, 💥 three shotguns bust the turn, 🦶 runners re-roll
- First to 13 brains (everyone gets equal turns, ties go to tiebreaker rounds)
- Fully async: take your turn whenever; `/zd nudge` pokes the current
  player; idle games are nudged every 48h and cancelled after 8 days
- `/zd reprompt` resends the lobby/turn message if its buttons stop
  responding
- **Hidden achievements** — 54 badges spanning milestones, a zombie-film "brain
  ladder", a Halo-style single-turn brain ladder (Braintacular, Brainatrocity,
  …), press-your-luck feats, shame markers, and secret unlocks. Crossing a
  threshold DMs you the badge; `/zd achievements` lists the whole catalog with
  live progress meters (secret ones stay `🔒 ???` until earned)
- `/zd stats` (your record + achievement teaser) · `/zd leaderboard` (Hall of
  Fame + a Wall of Shame tallying opening-roll wipeouts, losses with 12 brains,
  and total brains dropped to busts + a Hall of Luck ranking the
  luckiest/most-cursed players by how far they beat the dice, and an "Against All
  Odds" record of the most improbable banked turns) · `/zd achievements` ·
  `/zd rules` · `/zd cancel` · `/zd help`

## Stack

Python 3.12+ / [Bolt for Python](https://tools.slack.dev/bolt-python/) (HTTP mode,
multi-tenant OAuth) / Postgres via SQLAlchemy / Flask + gunicorn / deployed on
[Railway](https://railway.app). Dependencies managed with [uv](https://docs.astral.sh/uv/).

## Development

```sh
uv sync
uv run pytest
```

## Deployment (Railway)

The service expects:

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | Postgres (Railway plugin reference) |
| `SLACK_CLIENT_ID` | from the Slack app's Basic Information |
| `SLACK_CLIENT_SECRET` | from the Slack app's Basic Information |
| `SLACK_SIGNING_SECRET` | from the Slack app's Basic Information |
| `PUBLIC_BASE_URL` | optional; enables the Mattermost integration (e.g. `https://zombie-dice.example.com`) |
| `MM_REGISTER_SECRET` | optional; gates Mattermost self-serve registration — unset disables the page (403). Set to a random secret, then open `/mattermost/register?key=<secret>` |

Until those are set the app boots in setup mode (serving `/health` only).
Tables are created automatically on first boot.

The leaderboard's Wall of Shame stats can be seeded with a one-time,
idempotent backfill (safe to re-run):

```sh
uv run python -m zombiedice.backfill
```

It seeds "died at 12" from existing finished games, and recomputes
busts/first-roll wipeouts/brains-dropped and the luck stats from every
retained game regardless of status (finished, active, cancelled) —
record_game_results never writes those columns, so this backfill is their sole
source of truth and always recomputes the full total rather than topping up a
partial one. It also reconciles the achievement stat columns: end-of-game
feats (flawless/exact-13/tiebreak/big-game wins, heads-up losses,
snipe/overtake wins, graveyard/Halloween games, win streaks) recompute fully
from retained finished games; per-turn counters (cup clears, rainbows,
stoplights, first-turn feasts) and the Vegetarian zero-brain streak populate
from new play forward. Safe to re-run any time, including alongside live play
— while it runs, badges crossed in live play are claimed silently, so no
retroactive unlock DMs fire.

Already-earned achievement *badges* are seeded automatically on every boot
(silently, before the app serves requests), so the first rollout doesn't DM
veterans a flood of unlock notices for badges their existing stats already
qualify for — you don't need to run the backfill for that. The backfill's final
pass additionally reconciles those claims (seeding from the freshly-recomputed
columns and pruning any monotonic false claim), so run it once after seeding the
stat columns above if you want the claims reconciled against the full history.

The Slack app itself is defined by `slack-app-manifest.json` (request URLs point
at the Railway domain).

### Installing (or reinstalling) on a Slack workspace

Always install through the app's own OAuth flow: visit
`https://<domain>/slack/install` in a browser and click **Allow**. This is the
only path that persists the workspace's bot token. Slack redirects back to
`/slack/oauth_redirect` with a signed `state`, Bolt exchanges the code, and the
installation is saved to the `slack_bots` table — which is where every later
`/zd` request looks up its token. The same URL is used to reinstall (e.g. after
a scope change); it simply overwrites the existing row.

> **Do not** use the **Install to Workspace** / **Reinstall to Workspace**
> button on the app's config page at `api.slack.com/apps`. That button skips the
> OAuth redirect (no `state`), so the token is **never written to the database**,
> even though Slack reports the app as installed. The app then fails every
> command with:
>
> > *We apologize, but for some unknown reason, your installation with this app
> > is no longer available. Please reinstall this app into your workspace.*
>
> If you see that message, reinstall via `https://<domain>/slack/install` to
> repair the missing row. (Bolt logs the underlying cause as
> `AuthorizeResult ... was not found`.)

## Mattermost

When `PUBLIC_BASE_URL` is set, the same deployment serves Mattermost servers.
Registration is self-serve at
`https://<domain>/mattermost/register?key=<MM_REGISTER_SECRET>` and requires the
`MM_REGISTER_SECRET` env var to be set: the page issues an outbound request to
an operator-supplied server URL to verify the bot token, so it fails closed —
with the secret unset the page is disabled (`403`), and the `?key=` value must
match it or registration returns `401` (the key is threaded into the form as a
hidden field so the POST carries it too). With the key in hand, a System Admin
enables Bot Accounts and Custom Slash Commands, creates a `zombiedice` bot (with
post:all) and a `/zd` slash command pointing at
`https://<domain>/mattermost/command`, then pastes the server URL plus both
tokens into the form. Games, stats, and the leaderboard are tenant-keyed as
`mm:<server_host>:<team_id>` in the same tables Slack uses.

Security model: slash requests are verified against the per-server command
token; button callbacks are authenticated by a per-server secret carried in
the buttons' confidential `integration.context` (Mattermost strips context
client-side and does not sign callbacks). If a server's callback secret is
ever compromised, rotate it manually — note this dead-buttons that server's
live games:

```sql
UPDATE mm_servers SET callback_secret = '<new random secret>', updated_at = now()
WHERE host = '<server host>';
```
