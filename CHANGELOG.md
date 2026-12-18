# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.6.0] - 2026-08-04

### Added

- **17 new achievements** (37 → 54):
  - **First Loser** — lose a heads-up tiebreak for the win.
  - **Fast Food** / **The Early Bird Gets the Brains** — bank 13+ brains on
    your very first turn of a game (any seat / from the first seat).
  - **One-Shot, One Kill** (secret) — win on the very turn you first reach 13,
    as the last player of the round, so nobody else gets a chance to answer.
  - **From the Jaws of Defeat** — win after another player already reached 13
    brains, snatching the win they went for.
  - **The Stoplight** (secret) — bust on your first roll with the dice in
    traffic-light color order (red-yellow-green or green-yellow-red).
  - A Halo-style **single-turn brain ladder** with increasingly absurd names:
    Brain Spree (5), Brain Frenzy (6), Brain Rampage (7), Overbite (8),
    Braintacular (9), Brainatrocity (10), Brainimajaro (11), Brainastrophe
    (12), Brainpocalypse (14), Brainpilled (15). The 13 rung is the existing
    **One-Turn Wonder** — no duplicate badge.
  - **Vegetarian** — bank zero brains on three turns in a row (busts and
    0-brain banks both count). The streak is folded into `user_stats` like the
    win streak, so it bridges across games; an interrupted (cancelled mid-turn)
    turn neither extends nor breaks it.

  Eight new `user_stats` columns back them (`heads_up_losses`, `first_turn_13`,
  `first_seat_13`, `stoplight_busts`, `snipe_wins`, `overtake_wins`,
  `zero_brain_streak_current`, `zero_brain_streak_best`), added automatically
  on boot. The heads-up-loss / snipe / overtake feats are pure functions of the
  retained end-of-game state, so the backfill recomputes them fully for
  pre-feature games; the per-turn counters (stoplight, first-turn feasts) and
  the zero-brain streak populate from new play forward — the streak has no
  retained per-turn data to replay. Run
  `uv run python -m zombiedice.backfill` once after deploying.

## [1.5.0] - 2026-07-20

### Added

- **Hidden achievements** — a catalog of 37 badges to chase, most tied to
  zombie pop culture. Two new surfaces:
  - **`/zd achievements`** lists the whole catalog with live progress meters
    (`1420/1978`), grouped by category. A secret subset stays `🔒 ??? —
    "hint"` until you earn it, then reveals its real name.
  - **`/zd stats`** now shows how many badges you've unlocked (`(7/37)`) plus
    your latest one, so you know there's more to find.

  The roster spans game/win/bust **milestones**; a **brain ladder** whose
  thresholds are zombie-film release years (White Zombie 1932, Night of the
  Living Dead 1968, Dawn of the Dead 1978, …); **press-your-luck** feats
  (bank a turn against 20:1 / 100:1 / 1000:1 odds; net-luck extremes over a
  minimum sample); **shame** markers; and new **feats** (flawless win, two in a
  row, a 6+ player game, an exact-13 win, a tiebreak win, emptying and refilling
  the cup in one turn, 8+ rolls in a turn, a three-color "rainbow" roll, and
  time-based badges for games started 00:00–03:59 UTC or on Halloween).

  When you cross a threshold, the bot sends you a **private DM** naming the
  badge(s) — best-effort, so a delivery failure never interrupts a game. Slack
  DMs require the new **`im:write`** bot scope: workspaces must reinstall the
  app (re-apply `slack-app-manifest.json`) to grant it, and until then Slack
  DMs silently no-op (logged). Mattermost DMs work with the existing bot token.

  Eleven new `user_stats` columns back the feats and are added automatically on
  boot. The pure `achievements.evaluate` layer derives every badge from a
  player's stats row, so the engine stays free of any achievement logic beyond
  three per-turn counters (folded at turn end like the luck/shame stats). Like
  those, the columns can be **backfilled** from retained game state with the
  one-time, idempotent `uv run python -m zombiedice.backfill`, which now also
  reconciles the achievement columns — finished-game flags recompute fully;
  per-turn counters populate from new play forward. Backfill reconciles columns
  only and fires no retroactive DMs.

### Changed

- Permanently-failing Mattermost achievement-unlock deliveries are now
  **dead-lettered** after `MAX_ATTEMPTS` (10) instead of retrying — and
  re-logging a warning — every hour forever. Jobs that can never succeed (server
  no longer registered, missing bot user id, no valid keys after a catalog
  retirement) reach a terminal state within a few hours of backoff; transient
  failures still retry with the existing bounded backoff.

### Fixed

- Achievement "earned" state is now **persisted** in a new `user_achievements`
  table (added automatically on boot) rather than recomputed on the fly from
  aggregate counters. The unlock DM is claimed atomically (an
  `INSERT ... ON CONFLICT DO NOTHING RETURNING` on the badge key), which fixes
  three correctness bugs at once: a luck badge backed by a non-monotonic value
  (net luck) no longer relocks and re-fires its DM when the value later dips; two
  concurrent threshold crossings (the same player finishing games in two channels
  at once) can no longer both send the same DM; and `/zd achievements` /
  `/zd stats` now pick the "latest" badge by real unlock time instead of catalog
  order. The one-time backfill seeds this table last, so the first play after a
  backfill doesn't DM a flood of already-earned badges.
- Cancelling or expiring a game **mid-turn** now folds the current player's
  in-progress rainbow and roll-count achievement counters (like it already did
  for luck), so Rainbow / Adrenaline Junkie progress from that turn isn't lost.
  The counter and any crossed badge are persisted atomically and silently; the
  badge surfaces in `/zd achievements` without an unlock DM.
- Finished games now receive an authoritative **result sequence** in the same
  transaction as stats and achievement claims. The backfill replays legacy
  games first by (`updated_at`, id), then sequenced games by `result_seq`, so
  delayed result delivery cannot make live and replayed streaks disagree.
- Time-based badges (Graveyard Shift, Thriller Night) key off the true
  **game-start time** (a new `games.started_at`, stamped at lobby→active),
  falling back to lobby-create time for older games — so a lobby left open across
  midnight or the Halloween boundary no longer awards them on the wrong time —
  and that stamp uses `clock_timestamp()` (the wall clock at the moment the
  lobby→active transition commits) rather than `now()` (fixed at transaction
  *start*, before the table/row lock waits), so a transition that only completes
  after a lock wait past a 00:00/04:00/Halloween-UTC boundary records the correct
  side.
- Achievement qualification runs from each locked post-update stats row and
  persists its claim before commit. Slack combines returned keys into one
  best-effort inline notice; Mattermost writes a durable Postgres outbox job and
  delivers it asynchronously with leases and bounded exponential retry. Each
  outbox job is leased **individually, immediately before its own delivery** (not
  the whole batch up front), so a slow tenant server can't let a later job's
  lease expire mid-batch and a second worker reclaim and re-deliver it (duplicate
  DMs).
- A single Mattermost turn action that unlocks badges across **multiple fold
  phases** (e.g. an opening-roll bust that also ends the player's first game
  crosses badges in the bust phase *and* the result phase) now sends **one**
  unlock DM, not one per phase. The turn transaction accumulates all of an
  action's newly-claimed keys per recipient and enqueues a single coalesced
  outbox job at commit — matching how the Slack path already unions an action's
  keys into one notice.
- Running the one-time `python -m zombiedice.backfill` while the app serves no
  longer risks **retroactive unlock DMs**. Its passes rewrite historical feat
  counters upward before the claim-seed pass runs, so a veteran who took a turn
  mid-backfill could have the live path newly "qualify" for a long-ago-earned
  badge and DM it. The backfill now holds a notify-gate advisory lock for its
  whole run; while it's held, live claims still **own** the badge (so it never
  re-announces later) but **suppress the notice** (no Slack DM, no Mattermost
  outbox row). The gate is probed with a non-blocking shared try-lock, so live
  play never stalls on the backfill, and a crashed backfill frees the lock with
  its session.
- Two games on the **same team ending at the same moment** with a shared player
  no longer **deadlock**. The end-of-game result fold takes a per-team advisory
  lock, but after the atomic-fold change the actor's per-user stat rows were
  already folded earlier in the same turn transaction — so two simultaneous
  game-overs could acquire the advisory lock and the shared stat row in opposite
  orders, and Postgres would abort one click with `deadlock detected` (a 500;
  the retry succeeded). Any game-ending roll/bank now takes the team advisory
  lock **up front**, before the actor's folds, restoring the advisory→stat-rows
  acquisition order for every game-over transaction (the re-acquire inside the
  result fold is reference-counted and free).
- Cancelling a game via `/zd cancel` now folds the current player's cut-short
  turn (its luck and rainbow/roll counters) **in the same transaction** as the
  status flip, closing the last non-atomic fold window — matching the roll/bank
  paths, the sweeper, and bulk uninstall.
- App-uninstall cancellation no longer leaves a **JSON/column split-brain** on
  lobby games: the bulk cancel now rewrites `state->>'status'` alongside the
  status column, so the row can't read `cancelled` in one place and `lobby` in
  the other.
- The `/zd leaderboard` command now routes through the platform adapter, so both
  Slack and Mattermost consistently render the Wall of Shame, Hall of Luck, and
  Against All Odds sections alongside the Hall of Fame.
- The "latest unlocked" achievement shown on `/zd stats` is **deterministic**.
  It was chosen by `earned_at`, which is transaction-*start* time — so a slow
  transaction could stamp a later unlock earlier, and every badge claimed in one
  multi-row insert shared a single timestamp, making the headline badge
  nondeterministic. A per-claim `claim_seq` sequence (added automatically on
  boot; pre-existing rows are migrated once in `earned_at` order) gives each
  claimed badge a distinct, increasing stamp, so "latest" is the true most recent
  unlock. The headline also **ignores retired/unknown keys** (reconciliation
  keeps them, so a retired key could otherwise hold the top `claim_seq`), and it
  is **omitted entirely** when a player's only claims are silent seed sentinels
  (see below) whose unlock order is genuinely unknown.
- Achievement claims now **self-heal**. A transient backfill/live-play race could
  briefly double-count a stat and persist a badge the player hadn't really earned
  (e.g. Shotgun Magnet, Double Tap, Brain Donor); because claims are permanent,
  that false badge previously stuck forever. Two changes close this: the one-time
  `uv run python -m zombiedice.backfill` now **reconciles** claims — pruning any
  monotonic badge whose recomputed all-time stat no longer clears its bar (the
  reversible net-luck badges stay sticky by design) as well as seeding earned
  ones — and, at the source, a turn's live counter writes now commit **in the
  same transaction** as the game-state change, so a backfill can no longer split
  the pair and inflate a counter. Reconciliation also repairs any false badge
  persisted before this shipped.
- The first boot after the achievements rollout no longer **floods veterans with
  unlock DMs** for badges their existing stats already earned. `user_achievements`
  starts empty, but the live claim path serves requests immediately — so a
  veteran who played before the operator ran the one-time backfill would have the
  live path claim (and DM/enqueue) every historical badge at once. `init_db` now
  **silently seeds** each player's already-earned badges up front, before the app
  serves any request (idempotent, no DMs). Concurrent Gunicorn workers/replicas
  serialize on a shared advisory lock and each **wait for the seed to finish**
  before becoming ready — a worker that loses the lock blocks rather than serving
  mid-seed (which would reproduce the flood for any veteran it handled before the
  seeder reached that row), and a crashed seeder self-heals as the next waiter
  completes the remainder. So only genuinely new unlocks notify. A durable
  completed-marker latches once a full seed finishes, so steady-state boots skip
  the scan entirely instead of re-scanning every player each time.
- Silently-seeded achievements are no longer mistaken for the **latest unlock**.
  A batch seed inserts keys in sorted order, so their `claim_seq` would encode
  *alphabetical* order — making `/zd stats` headline the alphabetically-last
  seeded badge (e.g. *Zombieland*) as if just unlocked, and even outrank a real
  live claim. Seeded rows now carry a `claim_seq` 0 sentinel ("no real unlock
  order"), which the "latest" picker skips, falling back to catalog order only
  when a real unlock exists — and omitting the headline when only sentinels do.
- A **non-ASCII** `?key=` / form value or slash/callback token on the Mattermost
  routes now returns a clean `401` instead of a `500`: `hmac.compare_digest`
  raises `TypeError` on `str` operands above U+00FF, so all four secret checks
  now go through a shared helper that compares UTF-8 bytes.

### Security

- **Mattermost self-serve registration is now gated behind `MM_REGISTER_SECRET`.**
  The `/mattermost/register` page issues an outbound request to an
  operator-supplied server URL to verify the bot token, which made it an
  unauthenticated blind-SSRF surface whenever `PUBLIC_BASE_URL` was set. The page
  now fails **closed**: with `MM_REGISTER_SECRET` unset it returns `403`
  (disabled), and with it set the secret must be supplied as `?key=…` (threaded
  into the form as a hidden field so the POST carries it) or registration returns
  `401`. **Deploy-contract change:** operators who rely on the self-serve page
  must set `MM_REGISTER_SECRET` and share the key to keep it live.

### Internal

- Removed four dead standalone `record_*` store wrappers (no production or test
  callers; all live folds ride the turn transaction's `_conn` helpers), moving
  their semantics docstrings onto the surviving `_record_*_conn` functions.

## [1.4.0] - 2026-07-17

### Added

- A **Hall of Luck** on the leaderboard, driven by an exact per-roll odds
  model. For every roll the engine computes — from the cup contents, carried
  runners, and shotguns already held — how likely the roll was to bust and how
  many brains/shotguns it owed on average (drawing without replacement, exactly
  as the real dice do; validated against `engine.roll` by Monte Carlo). Three
  new views:
  - **Luckiest** / **Cursed** — players ranked by *net luck*: how many brains
    the dice actually paid versus owed (*outcome luck*), plus a zero-mean
    *survival luck* that credits `+p_bust` for surviving a roll and
    `−(1−p_bust)` for busting on it. Because survival luck averages to zero
    over fair play, grinding games can't inflate a ranking — only genuinely
    beating (or losing to) the odds moves it. A minimum-rolls gate keeps a
    single wild turn off the board.
  - **Against All Odds** — the "most bullshit wins of all time": the most
    improbable *banked* turns on record, told as a story (*"sat on 2 shotguns
    with 5 brains at risk, an all-red cup, pressed on and banked 7 — beat
    63:1"*). Whole-turn survival is the product of each press-your-luck roll's
    odds, so it reaches genuinely extreme ratios. A bust forfeits the record —
    you have to keep the brains.
  - Each player's own luck rating (net, plus the outcome/nerve breakdown) now
    rides on their `/zd stats` card once they've rolled enough to be meaningful.

  New `user_stats` columns (`luck_outcome`, `luck_survival`, `luck_rolls`,
  `best_odds`, `best_odds_snapshot`) are added automatically on boot. Luck is
  recorded the moment a turn ends (bank or bust), independent of how the game
  finishes — the same liveness the shame stats use. Like them it can be
  backfilled with the one-time, idempotent `uv run python -m zombiedice.backfill`,
  which now also reconciles the luck columns from retained game state; same
  caveat as `first_roll_busts` — games finished before this shipped carry no
  per-roll luck and contribute 0, so the stat populates from new play forward.

### Fixed

- The Hall of Luck now ranks the Luckiest/Cursed boards by a
  sample-size-normalized score (net luck ÷ √rolls) rather than the raw
  cumulative total. Net luck is a sum of near-zero-mean per-roll increments, so
  its spread grows with √rolls — ranking on the raw sum let high-volume players
  crowd both tails despite identical underlying luck. The displayed headline
  number is still the cumulative total; only the ordering changed.
- An in-progress game that was mid-turn when this deploy landed could no longer
  Roll or Bank: its serialized turn predated the luck fields, so accruing luck
  raised `KeyError`. Turns are now seeded with legacy-safe luck defaults before
  either action.
- A turn cut short before banking or busting — by a manual `/zd cancel`, an
  8-day sweeper expiry, or an app uninstall — no longer discards its accrued
  luck. The pending turn's luck is folded onto the player (in the same
  transaction that flips the game to cancelled) so a player can't shed a
  bad-luck turn by walking away; no Against All Odds record is awarded, since a
  cancelled turn's brains are forfeited. The store-side cancellation paths write
  the `games` row before the `user_stats` upsert, matching the backfill's
  games-then-stats lock order so a cancellation overlapping a backfill can't
  deadlock.
- Each backfill pass now reads the game history and writes its columns in one
  transaction that locks the `games` table (`SHARE ROW EXCLUSIVE`), so a
  backfill can no longer interleave with a committing turn, a newly-created
  game, or another backfill (a narrow count-once-more window remains that
  self-heals on re-run — see the backfill module docs). A per-row `FOR UPDATE`
  wasn't enough: it couldn't cover rows created, or active games that finished,
  during the pass. Applied to the pre-existing busts/lost-with-12 backfills too.
- The Against All Odds record's cutoff is now a true 20:1 (survival ≤ 1/21).
  It was 0.05, which admitted turns as mild as 19:1 despite the UI promising
  "at least 20:1".

## [1.3.0] - 2026-07-08

### Added

- A third **Wall of Shame** stat: *Total Brains Dropped* — the cumulative
  brains a player lost to busts. Tallied the moment a bust happens (alongside
  `busts`/`first_roll_busts`, independent of how the game finishes) and listed
  worst-first alongside the existing instant-wipeout and died-at-12 rolls.
  (New `brains_dropped` column is added to `user_stats` automatically on boot.)
  Like the other shame stats it can be backfilled from retained game history
  with the one-time, idempotent `uv run python -m zombiedice.backfill`, which
  now also reconciles `brains_dropped` — same caveat as `first_roll_busts`:
  games that already finished before this shipped have no per-bust brains
  record, so their `brains_dropped` stays 0. Ran the backfill in production
  right after deploy: it reconfirmed the 10 players' `busts`/`first_roll_busts`
  (unchanged) and wrote `brains_dropped = 0` for all of them, as expected —
  the stat will populate from new busts going forward.
- The Wall of Shame now lists the **top 5** offenders per category (was 3),
  so more of the dishonourable mentions fit on the board.

## [1.2.1] - 2026-07-06

### Fixed

- Fixed a regression in 1.2.0's `backfill_busts` (then `backfill_open_game_busts`):
  it recomputed a player's busts/first_roll_busts from only their non-finished
  (lobby/active/cancelled) games and wrote it as an absolute total, on the
  wrong assumption that finished games had nothing left to contribute. Anyone
  with a long, correctly-tallied history from finished games *and* a nonzero
  bust in one still-open game had that whole history overwritten by just the
  open game's count. The backfill now sums every retained game regardless of
  status, so it's the authoritative total instead of a partial one. Ran the
  corrected backfill in production to restore the 5 affected rows across two
  workspaces.

## [1.2.0] - 2026-07-06

### Added

- A **Rules** button on the lobby (join) message. Clicking it shows the full
  rules to that player only (ephemeral), so newcomers can read how to play
  without leaving the channel or running a slash command.
- An autostart player count: `/zd <N>` opens a lobby that starts the game on
  its own the moment `N` players have joined — no need to remember to hit
  Start. The lobby shows the live `joined/N` progress, and the starter can
  still hit Start early. (Counts below 2 are ignored.)
- `/zd rematch` instantly starts a new game with the same players as the
  channel's last game — no lobby, no Start click, no rejoining one by one.
  Falls back to the usual "no game to rematch" message if the channel has
  never played.
- `/zd reprompt` resends the channel's current lobby or turn message as a
  fresh post — a manual recovery for when a message's buttons stop
  responding, so play can continue without cancelling the game.
- A **Wall of Shame** below the leaderboard's Hall of Fame, tracking two
  dishonourable stats per player: *instant wipeouts* (busting on the opening
  roll with three shotguns) and *deaths at 12* (losing a game with 12 brains,
  one short of the win). Both are tallied across games and the worst offenders
  are listed, worst first. Ash and his boomstick (pixel art, served from
  `/static/`) stand guard to the side — a Slack image accessory, a Mattermost
  attachment thumbnail — and the section gracefully drops the art when the app
  has no public URL. (New `first_roll_busts` and `lost_with_12` columns are
  added to `user_stats` automatically on boot.)
  - `deaths at 12` can be **backfilled** from the retained finished-game
    history with a one-time, idempotent `uv run python -m zombiedice.backfill`.
    `instant wipeouts` can't be reconstructed for games that already finished
    before this shipped — the per-turn roll history isn't retained once a
    turn ends — but the same backfill does seed them for any game still
    sitting in lobby, active, or cancelled status (see Fixed, below).

### Changed

- The slash command is now `/zd` (shorter to type) instead of `/zombiedice`.
  Slack workspaces must update the command in the app config (re-apply
  `slack-app-manifest.json` or rename the Slash Command trigger); Mattermost
  servers update their slash command's trigger word to `zd`. The `zombiedice`
  bot account name is unchanged.

- A player's first roll now starts a fresh turn message instead of editing the
  "your turn" prompt in place. The prompt is left behind and the rest of the
  turn plays out in the new message, so each turn reads as its own beat of the
  channel conversation.
- The rules text now explains each die color and its six sides (green 3/1/2,
  yellow 2/2/2, red 1/3/2), the 13-dice cup makeup, and how runners are
  carried over and re-rolled on the next roll.
- The **Bank** button now leads at the top of the turn message in a highlighted
  green style, set well apart from the **Roll** button at the bottom, so the two
  can no longer be mixed up with a stray tap.
- Turn messages now notify only the player whose turn it is. The scoreboard
  shows the other players as plain display names (captured when they join)
  instead of @-mentions, which used to ping the whole horde on every turn.
  The game-over message still mentions everyone — win or lose, you hear how
  it ended. Games started before the upgrade keep the old mention rendering.

### Fixed

- Busts and first-roll busts (instant wipeouts) are now tallied into the
  leaderboard/Wall of Shame the moment they happen, instead of waiting for
  the game to finish. Previously a bust was lost for good if its game was
  later cancelled or expired instead of ending in a win. `zombiedice.backfill`
  now also seeds busts/first_roll_busts for any game already sitting in
  lobby, active, or cancelled status when this shipped, so those don't have
  to wait on a game that may never finish.
- `/zd leaderboard` (and every other `/zd` subcommand, on both Slack and
  Mattermost) no longer fails silently on an unexpected error. Slack acks the
  command before doing any work, so an uncaught exception used to vanish with
  no visible response; failures are now caught, logged, and reported back to
  the caller.

## [1.1.0] - 2026-06-12

### Added

- Per-turn roll history in turn messages. Each roll now records its dice, the
  remaining cup count, and a refill flag. Past rolls render as a compact history
  (a context block in Slack, plain lines in Mattermost) with the latest roll
  shown full-size, and turn-end messages keep the whole turn's story instead of
  just the final roll.

### Changed

- Cup status now shows the color breakdown: `Cup: N dice, X Green, Y Yellow,
  Z Red` across both the Slack and Mattermost renderers.

## [1.0.0] - 2026-06-09

### Added

- Initial release: Zombie Dice for Slack and Mattermost served from a single
  deployment.
- Platform-neutral game flow in `service.py` driven by per-request adapters;
  Slack wire payloads are unchanged and guarded by parity tests.
- Slack app built on Bolt with multi-tenant OAuth.
- Mattermost support: a `requests`-based REST client, a unicode-emoji renderer,
  response-capturing slash/action adapters, and a Flask blueprint with
  self-serve server registration at `/mattermost/register`.
- Multi-tenancy via a `team_id` prefix (`mm:<host>:<team_id>`) reusing the
  existing tables; an `mm_servers` table holds per-server tokens and the
  callback secret that authenticates Mattermost button callbacks (Mattermost
  does not sign them).
- Hourly expiry sweeper that routes announcements by team-key prefix.

[Unreleased]: https://github.com/jstillwa/zombie-dice/compare/v1.5.0...HEAD
[1.5.0]: https://github.com/jstillwa/zombie-dice/compare/v1.4.0...v1.5.0
[1.4.0]: https://github.com/jstillwa/zombie-dice/compare/v1.3.0...v1.4.0
[1.3.0]: https://github.com/jstillwa/zombie-dice/compare/v1.2.1...v1.3.0
[1.2.1]: https://github.com/jstillwa/zombie-dice/compare/v1.2.0...v1.2.1
[1.2.0]: https://github.com/jstillwa/zombie-dice/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/jstillwa/zombie-dice/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/jstillwa/zombie-dice/releases/tag/v1.0.0
