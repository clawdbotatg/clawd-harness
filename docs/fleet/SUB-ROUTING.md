# Subscription routing — multi-account, usage-aware

> Reading the accounts panel / debugging why a card's graphs look wrong:
> that's [ACCOUNTS-PANEL.md](ACCOUNTS-PANEL.md). This doc is the routing
> machinery behind the numbers.

> Planned waste fix: [ON-DEMAND-SUB-ROUTING-PLAN.md](ON-DEMAND-SUB-ROUTING-PLAN.md)
> moves account selection to prompt time and removes eager idle-session respawns.
> Rollout stages 1–2 are BUILT (2026-08-19): every browser/auto prompt logs a
> `prompt_route` decision (`[route]` lines, stage 1 — always on), and
> `SUB_ROUTE_ON_PROMPT=1` makes the decisions real (`send_prompt` preflight:
> per-session lock, headroom-first `_pool_key`, org-UUID pooling, delivery
> gated on `wait_ready` — SessionStart AND resume-gate resolution). The eager
> sweep still runs until stage 4+ soak. Test: `python3 test_on_demand_routing.py`.

**Status: Phases 0–2, the local switch rule and mid-session handoff (Phase 5)
are BUILT (in the harness).** The fleet-wide relay brain (Phases 3–4) is
still a plan. Mechanisms were studied from
[claw-router](https://github.com/dennisonbertram/claw-router) (local clone at
`projects/claw-router`, gitignored/disposable) and then **implemented in-house**
— the harness is pure-stdlib Python and already owns the child env, a poll
loop, and a persisted registry, so depending on an external bash+jq CLI (and a
second config store it would own) bought us nothing. Credit where due: the
four load-bearing mechanisms below are claw-router's discoveries.

## Goal

N Claude subscriptions, several machines, each running a harness with many
interactive `claude` sessions. Every machine permanently signed into every
subscription; new sessions spawn under the non-exhausted account whose
**weekly window resets soonest** (use-it-or-lose-it — drain the
soonest-resetting sub first; headroom only breaks ties / covers unknown
resets); switching is debounced so it never ping-pongs; running sessions
move only between turns, or when their pool is dead.

## The four mechanisms (all in `server.py` now)

1. **Isolated logins are one env var.** Claude Code keys its credential store
   off `CLAUDE_CONFIG_DIR`: each distinct dir gets its own Keychain item
   (macOS: `Claude Code-credentials-<sha256(NFC(dir))[0:8]>`) or its own
   `<dir>/.credentials.json` (Linux). One OAuth login per (machine × account)
   dir, about every 30 days — Claude Code refreshes its own tokens in between,
   but the login itself expires. An account
   dir's **absolute path keys its Keychain item — never move it**
   (`~/.clawd-accounts/<name>`, `CLAWD_ACCOUNTS_DIR` to override).
2. **Headroom is readable.** `GET api.anthropic.com/api/oauth/usage` with
   `Authorization: Bearer <accessToken>` + `anthropic-beta: oauth-2025-04-20`
   returns per-window utilization (`five_hour`, `seven_day`,
   `seven_day_opus`, `seven_day_sonnet`; each `utilization` 0–100 +
   `resets_at`) plus a newer `limits` array carrying model-scoped caps
   (e.g. the Fable weekly limit as `kind:"weekly_scoped"` with
   `scope.model.display_name` and `percent`) that have no legacy key.
   Headroom = 100 − max(windows, scoped limits). An idle login's
   expired token is renewed by a small `claude -p` run under that login
   (`_ping_rotate`); the CLI saves the new tokens itself.
   **Undocumented — every consumer degrades to "stay put" (keep the last
   snapshot, never flap to a blind guess).** `tools/usage_probe.py` validates
   the whole chain standalone.
3. **Settings sharing.** `settings.json` / `CLAUDE.md` / `skills` / `agents` /
   `hooks` / etc. are symlinked from `~/.claude` into each account dir, and
   `mcpServers` from `~/.claude.json` are merged into the account's
   `.claude.json` once after sign-in — so every account runs an identical
   environment.
4. **Sessions survive an account switch.** A transcript symlinked into the
   other account's `<dir>/projects/<munged-cwd>/` makes `--resume <sid>` work
   under either account. (Used by Phase 5.)

## What's built (direct mode / per-harness)

- **Accounts registry** in `.clawd-harness.sessions.json` (`accounts`,
  `active_account`, `last_switch_at`). `default` = the machine's plain
  `~/.claude` login, added when the roster is empty (it can be removed), empty
  config dir → sessions spawn exactly as before accounts existed.
- **Sign-in ceremony in the harness UI**: the 🧠 accounts panel →
  "sign in · add sub" (no name to type; the folder label is picked for you) →
  `{type:"accountAdd"}` → the harness creates the dir + symlinks and spawns a **normal claude session** in the
  self project with `CLAUDE_CONFIG_DIR` pointed at it; the browser is
  deep-linked into its terminal, where you complete the OAuth login. The
  poller notices credentials appear (~15s) and flips the account to ready —
  no CLI, no SSH. (Do it from a browser on the machine itself: claude opens
  the OAuth page in that machine's browser.)
- **Sessions record their account at spawn** (`account` + resolved
  `config_dir`, persisted) — a `--resume` after a harness restart reuses the
  same dir, and the transcript tailer globs under it.
- **Usage polling**: every ~15s tick the poller checks pending accounts for
  first credentials and refreshes ready accounts' usage every `USAGE_TTL`
  (180s default); snapshots persist so bars render instantly after a restart.
  `{type:"accountsRefresh"}` forces a poll.
- **Local switch rule** (`SUB_AUTOSWITCH=1` default): switch the ACTIVE
  account to the one `_route_key` ranks best — among **cool** accounts
  (< `SUB_HOT` 97%), the soonest weekly reset wins; headroom is the
  tie-break/fallback. A reset-driven switch needs only the `SUB_DEBOUNCE`
  (2h) since reset order is stable; a headroom-fallback switch also needs
  `SUB_HYSTERESIS` (20 pts). The active account being hot (≥ `SUB_HOT`), walled,
  or unable to run the model bypasses the debounce when the target is cool and
  can. This rule only affects NEW spawns; running sessions move by Phase 5's
  rules. Manual override:
  `{type:"accountUse", name}` or the panel's `use` button.
- **Model-capability gate** (`SUB_REQUIRE_FABLE=1` default, 2026-08-09): a pool
  whose plan **can't do fable** is skipped by every routing decision no matter
  how much headroom it has. See the section below. Since 2026-12-20 it gates
  **Fable sessions only**.
- **Per-model windows** (2026-12-20): pct, the weekly reset, and CLI walls are
  read for the session's model (`_session_need`: transcript model, else the
  CLI default from `~/.claude/settings.json` / `SUB_SPAWN_MODEL`). An Opus
  session ignores `7d fable`; unknown model = every window (the old rule).
  Helpers: `_usage_pct`, `_acct_pct`, `_acct_walled`, `_acct_routable`;
  `test_model_routing.py`.
- Wire contract: the `accounts` frame + controls in `docs/WS-PROTOCOL.md`.

## Token accounts (2026-10-06)

A browser login dies ~30 days after sign-in. A `claude setup-token` lasts a
year and works on any machine. So each plan can also run as a **token
account**:

- **Install:** `python3 tools/install_claude_tokens.py <claude-tokens SKILL.md>`
  copies its `CLAUDE_TOKEN_<NAME>=sk-ant-oat01-…` lines into this box's
  `.clawd-harness.env` (that save restarts the harness). On a box: tap the 📚
  claude-tokens skill in any session and say "install".
- **Boot:** each line becomes account `<name>` at `~/.clawd-accounts/<name>`
  (`_adopt_token_accounts`), always ready. The tokens are popped out of the
  harness env; a session gets only its own, as `CLAUDE_CODE_OAUTH_TOKEN`
  (`_auth_env` — every claude spawn goes through it). Nothing is persisted:
  drop the line and the account stops working.
- **Credential gates** (`_read_oauth_creds_ex`) see the token as a healthy
  login with nothing to rotate: no 🔑 button, no refresh ping, no horizon.
- **Usage:** a setup-token only has the inference scope — the usage and profile
  endpoints refuse it. The poller sends a 1-token message and reads the
  `anthropic-ratelimit-unified-{5h,7d}-*` headers + `anthropic-organization-id`
  (`_fetch_usage_token`). That message asks for Fable on every poll
  (`TOKEN_FABLE_EVERY`, 0 since 2026-12-02): a 200 stamps `fable_seen`, and
  only a Fable request's headers carry `…-7d_oi-utilization`, the included
  Fable allowance, which becomes the `7d fable` window (`_oi_window`). It runs
  out near 7d 50%, so without it the router feeds a pool whose Fable is gone.
  A 429 still names the number (haiku then fills in 5h/7d). At 100% the
  reading is reused until its reset and Fable is not asked again — on an org
  with usage credits on, that request would be billed. 401 = revoked: out of
  routing until the env file holds a different token.
- **Routing:** a token account fronts its org's poll (spends no rotating grant)
  and wins a same-pool tie (`_route_key`'s last term), so new sessions land on
  tokens and the old logins just expire. `test_token_accounts.py`.
- **Renew** (a year on, or a 401): Austin mints new tokens, republishes the
  skill, re-runs the install on each box.
- **Watched tokens** (2026-12-07): a `CLAUDE_WATCH_<NAME>=sk-ant-oat01-…`
  line is a plan the box shows and never spends (one Austin holds for
  someone else). No account, no routing, no session gets it; the installer
  skips it. `watch_usage_meta` sends one haiku probe per `WATCH_USAGE_TTL`
  (1 h) and the panel draws a read-only card from the `accounts` frame's
  `watch` list.
  Each reading is also written to `~/.clawd-watch/<name>.json`
  (`WATCH_USAGE_DIR`) in the registry's account shape, percentages only, for
  screens that show plans without holding tokens (gizmo's Plans card).

## The capability gate — headroom is not the only way a pool goes unusable

**What happened.** On 2026-08-09 the `slop@buidlguidl.com` org changed plans:
Opus only, no Fable. Nothing in the router noticed, because *every* routing rule
here reads percentages — and the fable-less pool was also the emptiest one on the
machine, so it won every ranking it entered. Sixteen live sessions were sitting
on it. The plan didn't break; it narrowed, and a narrowed plan is invisible to a
capacity router.

**The signal.** A plan that carries fable advertises a weekly fable window in
the usage payload **from 0% used** (verified: `sub3` at `7d fable 0.0%`), so
absence is entitlement, not merely non-use. Confirmed the hard way — a real
`claude -p --model fable` call under each config dir:

| account | fable call | fable window |
|---|---|---|
| `sub3` | `OK` | present |
| `ef` | `OK` | present |
| `clawdteam` (slop org) | `Fable 5 requires usage credits…` | absent |

`_fable_state()` reads `_fetch_usage`'s normalized windows, so it works whether
the number arrives via the legacy per-model keys or the newer `limits` array.
Two rules soften it:

1. Window present → **capable**, and `record_usage()` stamps
   `Account.fable_seen` (persisted; same-pool siblings inherit it).
2. Seen within `FABLE_STICKY` (6h) → still **capable**. Entitlement doesn't
   flicker between polls, so one odd payload can't convict a plan we just saw
   working. It expires, so a *real* plan change is still caught within a day.
3. Otherwise, a good reading with no fable window → **incapable**. No reading
   at all → **unknown**, which stays routable.

**A wrong turn worth not repeating.** It briefly looked like the scoped windows
also drop out when a plan is at its limit: `sub4` showed no fable window at 91%
on clawd-gut while "the same" `sub4` showed `7d fable 2.0%` on clawd-head. They
were not the same subscription — `sub4` is a **config-dir label**, and those two
dirs hold logins into different orgs (`18f36efd` vs `94f7f5f0`). The label lied,
which is exactly the trap [ACCOUNTS-PANEL.md](ACCOUNTS-PANEL.md) documents. The
91%/100% correlation was coincidence: the fable-less org happened to be hot on
those boxes. The "only convict on a healthy reading" rule that briefly followed
was therefore built on nothing, and it re-opened the original bug — a fable-less
pool at 91% is *under* the 97% hot bar, so nothing else would have skipped it.
It was removed. **Always compare pools by org uuid, never by label.**

**Where it applies.** `_route_key` gains a leading capability term, so it *sorts*
rather than filters and any `min(..., key=_route_key)` gets it for free.
`_best_account()` is the choke point every handoff path already goes through
(both rescues, the sweep, the rebalance, new spawns), so gating it covers
"where should this go". `_maybe_autoswitch` treats a capability win like an
exhausted pool — it **bypasses `SUB_DEBOUNCE`**, and can't flap, because the
target passes the gate and the source doesn't. The signed-out survival paths
only *reorder* (capability first, then headroom) — they must never exclude.

**Sessions already parked on a convicted pool get moved.** `_handoff_sweep`
treats an incapable account like a hot one: idle sessions evacuate to `best`.
Idle-only, behind the same background-work veto as every other optional move —
a wrong-plan session is worth a respawn, an in-flight turn or a live background
shell is not. A plan change convicts a *whole pool at once*, which makes this
the one trigger that can fire on every session simultaneously, so it's staged:
at most `SUB_CAP_EVAC_BATCH` (4) per sweep, and never more than
`SUB_HANDOFF_BATCH` (2) moves per sweep for all reasons together.

**In the UI** the account keeps its card on the 🧠 page — signed in, listed,
manually selectable — drawn dashed and dimmed with the reason. Out of rotation
is not the same as signed out, and the panel says which. `get_accounts` carries
`routable: false` + `skipped_because` so the PM doesn't read a greyed-out
97%-free pool as spare capacity.

Regression test: **`python3 test_fable_gate.py`** (pure ranking helpers — builds
no `SessionManager`, so it never touches the live registry).

## Still planned

### Phase 3 — headroom reporting (worker → relay)

Worker piggybacks each harness's `accounts` snapshot (it already receives the
broadcast frame) onto the existing `stats` frame it pushes to the relay —
`accounts: [{name, usagePct, exhausted, checkedAt}]`. Missing data → omit the
field; the relay treats absence as "no opinion".

### Phase 4 — the switch brain moves to the relay

Usage is per-*subscription* (all machines burn the same windows), so the
decision must have exactly one owner or machines flail independently — each
harness's local rule has its own debounce clock. The relay holds
`{active_sub, last_switch_at}` (persisted beside the passkey state), applies
the same rule over the freshest per-sub numbers across all workers (stale
> ~30 min → no switch), and on switch broadcasts an `accountUse` down every
worker's harness WS. Harnesses under a relay should run with
`SUB_AUTOSWITCH=0` so the relay is the only decider. Surface per-sub headroom
bars + the active sub on the machines rung; badge sessions on the non-active
account (the session `account` field already flows).

### Phase 5 — mid-session handoff (BUILT)

`maybe_handoff` runs after every Stop: if the session's plan is drained
(≥ `SUB_EXHAUSTED` used — checked with a LIVE usage fetch, the 3-min poll is
too slow for a dying window — or its login broke) and a better plan is ready,
the session is respawned under it with `--resume`: transcript (+ subagents
dir) symlinked into the target config dir (never clobbering), the session
object replaced under the SAME cid, viewers re-subscribed. A poller-driven
`_handoff_sweep` catches sessions idling on a drained plan that never emit
another Stop (their last turn died on the limit screen). Per-session
`HANDOFF_COOLDOWN` (600s) stops churn. This is the piece that makes the
guarantee hold for LONG-LIVED sessions, not just fresh spawns: no session
ever sits on a dead plan while another has headroom. A session also moves at
`SUB_HOT` (97%), before the wall, when a cool pool exists and it has no
background work running.

**Rebalance (2026-07-09):** the sweep also applies the reset-soonest spend
policy to sessions already running — an IDLE session on a *healthy* pool is
handed off (same mechanics) when the router's best pool's weekly window
resets ≥ `SUB_REBALANCE_MARGIN` (6 h) sooner (`_rebalance_win`). Cross-pool
only (same-org logins share the limit), both weekly clocks must be known
(pct headroom alone never justifies a respawn), idle only, cooldown applies.
**Off by default since 2026-09-06** (`SUB_REBALANCE=1` enables): every
rebalance is a respawn of a healthy session — 16 of head's 30 handoffs that
day — and that churn read as the box bricking itself. Without this, a session spawned on the right
pool *yesterday* kept burning it long after another pool became the
use-it-or-lose-it priority.

## Risks / notes

- **Undocumented endpoint** — may change or vanish. Everything degrades to
  "stay put"; if it breaks, check the claw-router repo for the fix first.
- **Token refresh**: the harness never calls the token endpoint. The real CLI
  renews and saves its own tokens; we only read them.
- **macOS Keychain**: the first `security find-generic-password` per account
  item may prompt — click **Always Allow** once per account on each Mac.
  Linux needs nothing (`.credentials.json`).
- **Rejected: `cr` as installed infra** — external code executing with
  Keychain access on every machine, a second config store, bash+jq deps, and
  its per-launch policy has no cross-machine debounce. We ported the ~200
  load-bearing lines instead.
- **Rejected: static partition** (machine per sub): halves burst capacity
  everywhere and still exhausts one sub while the other idles.
- Fleet code-discipline rule holds: the worker only forwards WS frames; it
  never imports `server.py`.
