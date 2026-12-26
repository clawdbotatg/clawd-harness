# EXPECTATIONS.md — the subscription-routing contract

Written 2026-07-08 (Claude + Austin), after the 🧠 rework. **This file is the
contract.** If reality diverges from anything below, that's a bug — point an
agent at this file, tell it what you saw, and the "when it breaks" section at
the bottom says what evidence to gather. Deep mechanics: `docs/fleet/SUB-ROUTING.md`.

## The three promises

### 1. Sign in once per (subscription × machine), and it sticks
One OAuth ceremony stores a refresh token in that machine's Keychain
(per-account `CLAUDE_CONFIG_DIR` under `~/.clawd-accounts/<name>`; `default` =
plain `~/.claude`). Claude Code renews its own access tokens indefinitely —
reboots, harness restarts, and `--resume` all reuse the stored login. You
should never re-do a ceremony **unless Anthropic invalidates the grant
server-side** (rare, but it happened to five logins at once before 2026-07-08).
The contract when that happens:
- the harness notices within one poll (~3 min), flips the login to
  `needs-login`, and **excludes it from routing** — nothing spawns onto a dead
  login, and no session silently burns one;
- the 🧠 page shows a red ⚠ `needs sign-in` chip on the affected plan card
  plus a one-tap `sign in again` button in the machine's section.
You should never *discover* a dead login by watching a session fail on it.

*(2026-09-06 correction: "sticks" has a ~30-day horizon — see the 2026-09-06
entry below. The store reports it (`refreshTokenExpiresAt`); the 🧠 card
shows it inside 3 days; the poller retires the login 30 min before it.)*

**2026-07-08 addendum — why logins kept dying, and why the next sign-in
should be the last (see "Root cause" below).** Before this date, promise 1
was structurally broken by the harness itself: idle logins died over and
over (the log shows `clawd` re-signed-in **12 times** on heart). That was not
Anthropic randomly revoking, and it was not the user's fault. It is fixed,
and the fix is verifiable in the log.

### 2. New work always lands on the pool whose weekly window resets soonest
*(Policy changed 2026-07-09 at Austin's direction — it was "most headroom"
before. "With room" redefined 2026-07-11 evening after the session-wall
incident: the eligibility bar is now **cool** — < `SUB_HOT` = 97% of the
most-constrained window, which in practice is the fast-burning **5h session
window** — not < 95. The number is Austin's: spend the soonest-resetting
pool down to ~3% left, then hop — retuned from 5–10% on 2026-07-23, again at
Austin's direction, after the old bar left ~6% of a weekly window to expire
unspent. See "the session wall" below.)* Among
**cool** pools,
every new session spawns under the one whose **weekly (7d) window resets soonest**, on
that machine, at that instant (fresh poll first; a reading older than 3×TTL
is a **fallback tier**, not ignored — see 2026-08-22 below: when every fresh
pool is hot, a stale-but-cool pool younger than `USAGE_STALE_TRUST` (12 h)
is routed to rather than a fresh-but-walled one). Rationale, in Austin's words: a 50% pool and a 60% pool are *both
eligible* — weekly headroom is use-it-or-lose-it, so **drain the one that
resets soonest first**; picking by raw headroom spreads load evenly and
forfeits capacity at every reset. Once a pool's week resets, its clock jumps
+7 days and it goes to the back of the queue; once it crosses the hot bar
(`SUB_HOT` 97%) it drops out of eligibility and the next-soonest takes over. Headroom (the
most-constrained window, incl. model-scoped ones like `7d fable`) is now only
the **tie-break**, and the fallback when a pool's reset time is unknown.
Anti-flap: reset order is stable between polls, so a reset-driven switch
needs only the debounce; a headroom-driven fallback switch still needs
`SUB_HYSTERESIS` (20) points too.

**Expected visible behavior (not a bug):** all machines may pin the SAME
pool and drain it hard while other pools sit half-empty — that's the policy
working. The 🧠 page's "router →" line says which; the log's switch line says
why (`weekly resets Nh sooner — spend it before it's forfeited`).

**Fable has its own weekly allowance, and it is the one that runs out
first.** *(Added 2026-12-02. Austin: "I have four subscriptions… switch to the
one with the most headroom… what I don't want is to pay API rates.")* A plan's
included Fable use ends at about **half** its weekly window — five walls in a
row landed at 7d 51–56%. The router only read the weekly number, called that
pool cool, and kept every session on it until the CLI asked "switch models or
continue on usage credits?" in each one. "Continue" there is **paid** (usage
credits), not the subscription. Now, for a **token account**, the poller asks
for Fable on every poll and reads the allowance itself (`7d fable` on the account card, from the
`7d_oi` response headers). It counts like any other window: at `SUB_HOT`
(97%) the pool gets no new sessions and idle ones move off, **before** the
dialog. A plan with only a browser login has no Fable probe: its Fable wall is
learned from the dialog. If the dialog shows up, any wording of it moves the
session.
Promise: **you should never have to answer that dialog while another
subscription has Fable left.** If you do, it's a bug — bring the log line.
Money guard that needs no code: turn usage credits off for the org at
claude.ai → Settings → Usage; then "continue" cannot bill.

**A full Fable window walls Fable only.** *(Added 2026-12-20. Austin: "I'm
using Opus 5.5 … give me the subscription that allows Opus 5.5 and resets the
soonest.")* Every window above is read **for the session's model**: an Opus
session counts `5h` and `7d` but not `7d fable`; a Fable session (or one whose
model is unknown) counts them all. The model is the session's transcript model,
or for a new session the CLI default (`model` in `~/.claude/settings.json`,
override `SUB_SPAWN_MODEL`). So with three pools out of Fable but with Opus
room, an Opus session goes to the one that resets soonest, not to the one pool
with Fable left. The Fable gate below applies only to Fable sessions, and a
CLI wall caused by the Fable window alone (`wallModel:"fable"`) leaves the
pool open for Opus. The same goes for a CLI message that names one model when
no usage window reads full: only that model is walled. A full `5h` or `7d`
window, or a "spend limit" message with no full window, walls the whole pool.

**Eligibility has a prerequisite: the pool's plan must be able to do the
work.** *(Added 2026-08-09, after the slop@buidlguidl.com org changed to an
Opus-only plan and the router — which reads nothing but percentages — kept
routing to it precisely because it was the emptiest pool on the machine.)* A
plan that no longer carries **fable** is skipped by every routing decision at
any headroom, and idle sessions already parked on it are moved off. It stays
signed in, stays listed on the 🧠 page (dashed + dimmed, with the reason), and
stays manually selectable — **skipped by the router is not signed out**. The
guarantee has a floor: if *no* pool passes the gate, the router routes on
capacity alone rather than stranding you, and says so in the log. Knobs:
`SUB_REQUIRE_FABLE=0` (off), `SUB_FABLE_OK=<name>` (trust one anyway),
`SUB_NO_FABLE=<name>` (block one anyway). Full mechanism + why the detection
degrades the way it does: `docs/fleet/SUB-ROUTING.md` → "The capability gate".

### 3. With headroom on the machine, you are never stuck
**The guarantee:** if the machine a session runs on holds a working login for
any pool with headroom, work continues. When a session's pool drains
(≥ `SUB_EXHAUSTED` = 99% used, or its login breaks), the session is respawned
under the best pool with `--resume`, transcript linked across, same cid, same
viewers. This is not theoretical: `~/Library/Logs/clawd-harness.log` shows it
firing in production (`[handoff …] clawd → ef (plan drained; resuming under
the fresh one)`). A bare 429 from the usage endpoint is not a drain; it counts
only together with a bounced prompt or a limit banner.

**Running sessions follow promise 2 too (added 2026-07-09 evening, at
Austin's direction).** Handoff used to be drain-rescue only: a session
spawned on yesterday's best pool would sit there for days while the
soonest-resetting pool forfeited capacity ("I have a session burning slop
but 100% it should be burning austingriffith — it resets the soonest").
Now the poller sweep also **rebalances**: an IDLE session on a healthy pool
moves — same seamless `--resume` handoff, same cid — whenever the router's
best pool's weekly window resets ≥ 6 h sooner (`SUB_REBALANCE_MARGIN`;
**off by default since 2026-09-06** — `SUB_REBALANCE=1` turns it on; every
rebalance is a kill + `--resume` of a healthy session, and that churn read as
the box bricking itself). Guard rails: never mid-turn (idle only),
never between logins of the SAME pool (one org, several config dirs — moving
buys nothing), only when both reset clocks are actually known (a blind/stale
poll is not a routing signal), and the per-session `HANDOFF_COOLDOWN` (10 min)
caps churn. Log signature: `[handoff …] slop → sub2 (rebalance: weekly resets
59h sooner — spend it before it's forfeited)`.

**Never see a rate limit (added 2026-07-11 evening, at Austin's direction —
"what I really really want is to never see a rate limit").** Four layers,
outermost first:
1. **Routing watches headroom, not banners** (the primary mechanism, per
   Austin: "look at how much is left; at 5–10% left switch to the next one
   with headroom that resets soonest" — retuned to ~3% left 2026-07-23): a
   pool ≥ `SUB_HOT` = 97% on its
   most-constrained window (incl. the 5h session window) gets no new work
   while any cooler pool exists — so reset-soonest stops piling every
   session onto one pool until it walls.
2. **Preemptive evacuation:** the sweep moves an idle session off a hot pool
   to a cool one (`pool N% hot — evacuating before the limit wall`), and the
   on-Stop check (live endpoint read) does the same the moment a turn
   finishes — before the wall, not after.
3. **The banner itself is a tripwire:** the harness watches each session's
   raw PTY stream for the CLI's limit banner ("You've hit your session
   limit…" / the "Stop and wait for limit to reset" menu). On sight it
   confirms against the live usage endpoint (so a session merely *quoting*
   the banner — like this very file — is a no-op on a cool pool) and hands
   off within seconds: an eaten prompt is **redelivered**, and a turn cut
   mid-flight gets an automatic **"continue"** (`LIMIT_CONTINUE=0` opts out).
   *Honesty note (2026-07-12): this scan has not yet caught a wall in
   production — the 03:2x incident slipped past it. Layer 4 exists because
   of that, and logs the PTY evidence needed to fix the scan if it keeps
   missing.*
4. **The send watchdog (added 2026-07-12, ~3:20am, after a live miss):**
   every message the harness delivers must produce a `UserPromptSubmit`
   hook within ~2 s — but a hard-walled CLI answers with its limit line
   and fires **no hook at all** (nothing sets `busy`, so even the stuck
   sweep waits its full 10 min). So `send_message` arms a watchdog: total
   hook-silence `SEND_WATCHDOG` (10 s) after a delivery IS the bounce
   signal — no hook dependency, no terminal parsing. It logs the
   ANSI-stripped PTY tail (`send got NO hook in 10s on <acct> … pty tail:`)
   and feeds the same endpoint-confirmed rescue: dead pool → handoff +
   **redeliver the message**; healthy pool → no-op (a wedged-but-unwalled
   CLI is never respawned blind — that's the frozen-tty runbook's case).

**The two honest caveats:**
- **Handoff is per-machine.** A session on heart can only switch between
  logins *heart* holds. A pool signed in only on leftclaw cannot rescue heart.
  Corollary: every machine should hold every subscription's login — the ⚠
  chips on the 🧠 page are the to-do list for that.
- **You may glimpse the limit banner for a few seconds.** If a window dies
  mid-turn, Anthropic prints its limit message inside that claude and the
  turn ends early — the harness can't intercept text inside the child. The
  heal comes from whichever fires first:
  1. the **PTY tripwire** (layer 3 above) — seconds, auto-redeliver /
     auto-continue included (not yet observed firing in production — see
     the honesty note above);
  2. the next **Stop** hook → `maybe_handoff` moves it immediately;
  3. **your next message** — a prompt that lands on a hard-dead plan (≥100%
     used / login refused) bounces off the CLI's limit line **with no hook
     of any kind** (not even `UserPromptSubmit` — proven live 03:2x), so
     the **send watchdog** (layer 4) catches the silence at ~10 s, confirms
     against the endpoint, hands off, and **redelivers your bounced
     message** (~15–25 s total; log: `send got NO hook in 10s …` then
     `prompt bounced off dead plan … rescuing now and redelivering`);
  4. the stuck-session sweep — a busy-but-hook-silent session on a dead
     plan is reclaimed after `BUSY_STUCK` (10 min) + poll lag. Before
     2026-07-11 evening this backstop was the COMMON path (627 s and 881 s
     stucks observed in production); it is now the rare last resort.
  You should never have to *act* on a banner, only occasionally see one
  flash. When every pool on the machine is genuinely hot there is nowhere
  to hop — that's real exhaustion, not a bug.

So the invariant, phrased for pointing at later: **"I have a sub with
headroom signed into this machine, therefore I can keep working; a rate
limit may flash past, but the session heals and resumes the work by itself —
I never type around a limit."**

## What the 🧠 page means (display contract)

- **Plans board (top, fleet mode):** ONE card per usage pool. A pool's
  identity is the **organization UUID from the OAuth token** (via the
  undocumented `/api/oauth/profile` endpoint) — *not* the email, because one
  email can hold seats in several orgs (proven in this fleet:
  `austingriffith` max 20x and `Ethereum Foundation` max 5x share
  austin.griffith@ethereum.org), and *not* `.claude.json`, because files go
  stale against the keychain (proven: head's "clawd" dir actually held
  austin's max login).
- Each card: org name, tier (`max 20x` / `pro` …), the **freshest machine's**
  windows, and one chip per machine+login (`🖥️ heart (ef) · 4% · 1s · 2 live`,
  freshest first). Within one pool, chips differing = polling lag, nothing
  else. Dead logins fold into their pool's card as ⚠ chips — a signed-out
  login is a footnote on a healthy plan, not a separate scary card.
- **Machine sections (below):** sorted freshest-check-first, offline last.
  Sign-in ceremonies, pinning, and removal live here. A failing usage poll
  says so on the card (`⚠ usage poll: … — showing the last good reading`)
  instead of silently going stale.
- Identity self-heals: every ~3-min poll re-fetches the token-bound identity,
  so a re-login under an old nickname corrects its own label within minutes.
- **A card drawn dashed + dimmed** with `⚠ this plan doesn't carry fable` is a
  pool the router is skipping on capability, not capacity (promise 2). Its
  headroom number is greyed for the same reason: on that plan it isn't capacity
  you can spend. The card stays because the login is fine — that's the whole
  distinction the styling is carrying, so don't "fix" it into a dead card.

### The 🔑 "sign in to X" button (2026-09-14)

Logins die ~30 days after each sign-in (server-side; rotation does not extend
it — `ef` rotated 3×/day for a week and died on schedule). Austin does not
want to chase every dead login, only the high-leverage one. So a session's
top-right pill (model · ctx · 🔑 account) grows a **yellow `🔑 sign in to
<identity>` button** exactly when a signed-out login would be the router's
pick for that session's next prompt: the pool it is on (or would be moved to)
is dead, walled, ≥ `SUB_HOT` while the signed-out one is cooler, or
≥ `SUB_HYSTERESIS` points behind it. Same thresholds as prompt-time routing,
so the button never asks for a sign-in the router wouldn't use. A signed-out
login with a working same-org sibling never earns the button (one limit).
The signed-out pool's number is its last TRUSTED reading only (younger than
`USAGE_STALE_TRUST`, from after its weekly reset) — **never a guess**. The
first cut called a reset-since window "empty": it sent Austin to sign in to
EF, whose org was hot on other boxes, then to clawd (2026-09-14, the "woah
woah woah" report). Now a login with no trusted number is offered only when
nothing live is usable, and the fleet page re-checks the target's org against
every machine's fresh numbers before showing the button. Tapping it opens that
login's sign-in ceremony (`accountAdd`, the 🧠 card's "sign in again" path).
Wire: `sessions` row `loginCta`; code `SessionManager.login_cta`;
`test_login_cta.py`.

## Changes that implemented this (2026-07-08, chronological)

| commit | what |
|---|---|
| `e6f89ba` | 🧠 page reworked: fleet plan summary, machines sorted by freshest check, binding-window labels, poll-error lines |
| `321e6f5` | one card per plan (then keyed by email), signed-out logins folded in as chips, 3-min polls, 429 → treated exhausted |
| `47a6798` | plans keyed by **org uuid** (email only as fallback); identity refreshed every poll; chips name the login |
| `d4cd882` | identity from the **OAuth profile endpoint** — token truth beats stale files; org name + tier displayed |
| `0f9f0e3` | org-less dead logins merge into their email's unique pool (no more twin signed-out cards); tier-first subtitles |
| `fc77c82` | docs: the relay box (h.atg.link UI) does NOT auto-pull — a UI deploy ends with a pull there |
| `d116eb2`+`1fe0048` | identity headlines every card (nicknames demoted to small print, then dropped from display); machine panel groups by pool |

**2026-07-09** (the day the real killer was found — and the day GOAL.md was written):

| commit | what |
|---|---|
| `479b417` | **root cause v2**: Cloudflare 1010 was killing logins — refresh via curl; infra errors can never mark a login dead; single-consumer rule; timestamped creds log |
| `f159900` | GOAL.md — the two non-negotiables in the user's words |
| `d5a5152` | add-sub is one button — folder labels auto-picked server-side |
| `faece99` | the 429 death-spiral: never poll with known-expired tokens; honor Retry-After; 'limited' placeholders explain themselves |
| `52432b2` | back off on token-endpoint 429s too (the refresh retry was its own hammer) |
| `c32e2e3` | **routing policy change (Austin):** spend the pool whose weekly window resets soonest — headroom is only the tie-break (`_route_key`; promise 2 rewritten) |
| `26a8eea` | **rebalance (Austin):** promise 2 applied to RUNNING sessions — the sweep hands an idle session off a healthy pool to the reset-soonest one (≥6 h sooner, cross-pool only, both clocks known); before this a long-lived session pinned its spawn-day choice until it drained |

**2026-07-11** (the day v2's fix turned out to have never worked):

| commit | what |
|---|---|
| `548bcd3` | fleet: HarnessLink fd leak — 229 zombie links hit launchd's 256-fd limit (Errno 24), harness down; also the hour every account spuriously flipped "credentials refused" (unreadable Keychain ≠ dead login — see v3's residual) |
| `07c1edb` | **root cause v3**: the token endpoint 429s curl's DEFAULT User-Agent on every request — send `claude-cli/<version> (external, cli)` (`_claude_ua()`); not one background refresh had succeeded since v2 shipped |
| (next) | **v3's residual closed:** an unreadable credential store is transient, never a sign-out — `_read_oauth_creds_ex` distinguishes "keychain answered absent" (rc 44 + no file → AUTH_FAIL allowed) from "couldn't ask" (Errno 24, locked, timeout → keep last snapshot); ends the false mass "credentials refused" |
| (next) | **bounced-prompt rescue** (the zk-llm-research incident, same evening): a prompt landing on a hard-dead plan used to bounce off the CLI's limit line — no Stop, so no handoff, and the prompt hook re-armed the 10-min `BUSY_STUCK` clock (each retry delayed the rescue further). Now `UserPromptSubmit` on a ≥95% plan spawns `rescue_bounced_prompt`: settle 3 s (a real turn shows hooks and is left alone), confirm ≥100%/AUTH_FAIL against the live endpoint, hand off, wait for the fresh claude's SessionStart, **redeliver the bounced prompt** |
| (next) | **the session wall / never-see-a-rate-limit** (same evening, ~8pm): reset-soonest concentrated SEVEN sessions on the EF max-**5x** pool (through two dirs — `ef` + `sub3` are the SAME org, as `austinmax`/`clawd`/`sub2` are all the austingriffith org: 7 logins ≈ 4 real pools), blew its 5h **session window**, and every session hit the limit banner at once — one sat 627 s on the "Stop and wait" menu before the sweep reclaimed it. Fix: routing bar moves from 95 to `SUB_HOT` (90 — Austin: hop at 5–10% left; shipped at 80, retuned the same night) in `_route_key` (reset-soonest picks among COOL pools; a hot pool gets no new work while a cooler one exists); the sweep **evacuates** idle sessions off hot pools; on-Stop handoff moves at ≥80 (to a cool target) not just ≥95; and `_scan_for_limit` watches each PTY for the CLI's limit banner → `rescue_limit_wall` confirms against the endpoint and hands off in seconds, redelivering an eaten prompt or auto-sending "continue" for a turn cut mid-flight (`LIMIT_CONTINUE`) |

**2026-07-12** (~3:20am — the wall that slipped past every new defense):

| commit | what |
|---|---|
| (next) | **the send watchdog**: a live wall on heart (c7bba11c, clawd pool `limited` 100%) beat ALL of the above — the user's send bounced off the CLI's limit reply, which fires **no hook at all**, so the `UserPromptSubmit`-triggered rescue never ran, nothing set `busy`, `_scan_for_limit` matched nothing in the PTY, and the session sat **881 s** until the `BUSY_STUCK` sweep. Fix: `send_message` itself arms a watchdog — total hook-silence `SEND_WATCHDOG` (10 s) after a delivery the harness made IS the bounce signal (no hook needed, no terminal parsing), logs the ANSI-stripped PTY tail (evidence for why the banner scan missed), and feeds the same endpoint-confirmed `rescue_bounced_prompt` (healthy pool = no-op, so a wedged-but-unwalled CLI is never respawned blind). The rescue's `busy` gate is dropped — `hook_count` is the authoritative progress signal |

**2026-07-15** (the login-screen ambush — root cause v3's rule had two more unguarded gates):

| commit | what |
|---|---|
| (this) | **the spawn/resume ambush gates**: a fresh spawn on leftclaw (and later a spawn during a routine sub switch) opened onto the full OAuth login screen, then self-healed with no ceremony — the signature of a TRANSIENT verdict, not revocation. Cause: `_has_creds` collapsed `_read_oauth_creds_ex`'s "couldn't read the store" (locked keychain / fd exhaustion / timeout) into "absent", so the **create_session gate** and the **restart resume gate** — two paths v3's fix never reached — marked every account broken and spawned with no `CLAUDE_CONFIG_DIR` login. Fix: `_creds_state()` tri-state (`present`/`absent`/`unknown`); `unknown` spawns/resumes under the recorded account anyway (the claude child reads the keychain itself and usually succeeds where our read failed) and NEVER marks a login broken. `absent` still requires the store to have positively answered empty (keychain rc 44 + no file). Rule restated: **only Anthropic's OAuth service saying 400/401, or a store that answers "empty", may look like a sign-out — a failed READ is always transient** |

**2026-07-16** (the theme-picker ambush — a fresh spawn opens onto Claude's
first-run onboarding screen):

| commit | what |
|---|---|
| (this) | **onboarding-state ambush**: sessions spawned onto healthy, signed-in dirs (the 'AI DJ Prototype' / 'Audit Toolchain Scope' sessions, then a slop-computer-frontpage spawn) opened onto the full first-run onboarding (theme picker). NOT a credential problem — the login was valid the whole time. Cause: a sign-in ceremony closed after the OAuth step but before the theme question leaves the dir's `.claude.json` with a login and no `hasCompletedOnboarding`; resumed sessions skip onboarding, so the latent state hides for days until the first FRESH spawn routed there paints the picker (heart's austinmax dir carried it since ≥07-13). No credential gate can catch it — only claude reads that flag. Fix, two layers: **(1) spawn-path seed** — every spawn/resume/handoff runs `_ensure_onboarded`, which seeds `hasCompletedOnboarding: true` into any dir that already holds a login (theme unset = default rendering, same as our known-good dirs; a dir with NO login — a real ceremony — is left strictly alone); **(2) PTY tripwire** — `_scan_for_onboarding` watches each launch's first `ONBOARD_SCAN_WINDOW` (180 s) for the picker's needle text and `rescue_onboarding` seeds + respawns the SAME session under the SAME account past the screen, redelivering any prompt the picker ate (no hooks fire pre-onboarding — same silent-bounce signature as the limit wall). Capped at 2 respawns/cid; quoting the picker text later never matches (window closed). **Seeing the theme picker in any non-ceremony session is a breach — point here.** Log signatures: `half-finished onboarding completed`, `onboarding/theme screen in the PTY`, `onboarding ambush on <acct> — flag seeded; respawning` |

**2026-07-19** (the rescue machinery ate the one flow that NEEDS a dead
account — the manual re-sign-in):

| commit | what |
|---|---|
| (this) | **sign-in ceremony exemption**: the 🧠 panel's "sign in again" spawns its ceremony session pinned to the broken account — exactly the state every rescue reads as "dead plan, move it". `_handoff_sweep` (or a banner/bounce rescue) handed the ceremony off mid-OAuth: `--resume` of a transcript-less session under another dir → the CLI's "no conversation found" — the user was yanked out of `/login` by the very machinery that makes logins rare. Fix: `ClaudeSession.ceremony` (set by `add_account` + the no-creds-anywhere spawn, persisted so a restart mid-ceremony keeps it) — every reactive path (`_handoff_sweep`, `maybe_handoff`, `rescue_bounced_prompt`, `rescue_limit_wall`, `rescue_onboarding`, `_scan_for_limit`, `_send_watchdog`, the prompt-hook bounce trigger, `_handoff` itself, and the boot resume gate) leaves a ceremony session strictly alone for its lifetime. Bonus: a re-sign-in dir still holds stale creds, so the CLI opens its normal TUI — the harness now **types `/login` for you** once SessionStart fires (credential-less dirs are left alone: they boot into the login flow natively); and a broken `default` finally gets a re-sign-in ceremony instead of a silent no-op. Rule: **the ceremony session is the one place a login screen (and a dead plan) is the point — no rescue may touch it** |

**2026-07-23** (tuning, not an incident):

| commit | what |
|---|---|
| (this) | **hop point retuned 10% → 3% left (Austin):** `SUB_HOT` 90 → 97, `SUB_EXHAUSTED` 95 → 99 (the drained bar must stay above the hot bar or the flee-to-merely-hot band inverts). Trigger: austingriffith sat HOT at 6% left with its weekly reset 29h out — the old bar forfeited that headroom by design. Trade-off accepted: thinner margin means the endgame poll + banner/bounce/watchdog rescues carry more of the never-see-a-rate-limit load |

**2026-08-22** (heart — promise 3 breached on a box with headroom):

| commit | what |
|---|---|
| (this) | **freshness is a ranking tier, not a filter.** A ＋ new session on heart spawned onto the `clawd` dir (the EF org, polled at **100%** seconds earlier) and painted "You've hit your weekly limit"; `try again` bounced too; `_scan_for_limit` fired twice and went **silent**. The one pool on the box with headroom — `sub3` (clawd org, 83%) — had a reading **1.8 h old**: its 7 sessions were idle, and under the single-consumer rule the poller only uses the stored access token for an account with live sessions, which had expired and nothing renewed it ("access token stale — a live claude session renews it on its next turn" — true, and useless while they idle). `_best_account` / `_prompt_pool` filtered it out as stale, the candidate set collapsed to {EF 100%, slop 99%}, and every path — spawn, prompt preflight ("current plan drained but nowhere usable to go"), `rescue_limit_wall` — picked a dead pool or stayed put. Root cause v3's **symptom** with a new cause; v3's own debugging rule (check `checkedAt` ages first) found it in one read. Fix: `_candidates()` splits ready pools into fresh (< 3×TTL) and **stale-cool** (< `USAGE_STALE_TRUST`, < `SUB_HOT`); `_pick_pool` takes the fresh best unless it's hot/incapable and a stale-cool pool exists — a fresh 100% is *certain* failure, a stale 83% is a good bet whose worst case is one bounce the tripwires already handle, and the session that lands there renews the token so the reading heals itself. Logged once per stale target (`every fresh pool is hot — routing to sub3 on a 110-min-old reading`). Both rescues now log their stay-put instead of returning silently (`nowhere better to go (router's best: …; fresh: …; stale-cool: …)`). Test: `test_stale_route.py` (the incident verbatim + the bounds). Rule restated: **the 3×TTL bar decides which reading to trust FIRST, never whether a cool pool exists at all** |

**2026-09-03** (a real CLI wall contradicted the usage endpoint):

| commit | what |
|---|---|
| (this) | **a confirmed wall now quarantines the pool.** `ef` painted “You've hit your session limit · resets 11:10pm” and its API call returned 429, but the retained `/usage` snapshot still said **47%**. The tripwire fired correctly; then `_best_account()` trusted 47%, selected `ef` again, and rescue refused the same-pool move while fresh `sub4` sat at 59%. A restart forgot the terminal evidence, so new sessions also landed on `ef` and died. Fix: terminal wall + endpoint corroboration persists `walled_until`/`wall_kind` across every alias of the organization, excludes that pool from spawn, prompt, sweep, and rescue routing until the cached matching reset (+ grace), and visibly marks its card. Rescue selects the other pool before respawning and redelivers the eaten prompt exactly once; a zero-turn first prompt gets a fresh replacement instead of an invalid `--resume`. Test: `test_wall_quarantine.py` recreates the incident numbers and replay. |

**2026-09-06** (head — promise 1 AND promise 3 breached at once, silently, for four hours):

| commit | what |
|---|---|
| (this) | **the login horizon.** `slop`'s refresh-token family expired at 03:56 (`refreshTokenExpiresAt` in the blob — signed in 08-08, ~29 days), claude's next refresh was rejected, it **wiped the grant** (blob present, both tokens empty), and the picowallet session answered "please bring the front end back up" with **`Login expired · Please run /login`** at 07:50 and again at 08:55. Three defenses missed it together: (1) the poller polls ONE login per org and **copies** its numbers onto the siblings — `clawd` (same org, healthy) fronted the poll, so slop read `50% · checked 1 min ago` with an empty store; (2) the CLI's reply is a `<synthetic>` assistant line, a 50 ms turn with ORDINARY hooks — no limit banner for the PTY tripwire, no hook silence for the send watchdog; (3) every router path (`_route_decision`, `maybe_handoff`, `rescue_bounced_prompt`) refused the one sane move, slop → clawd, on the one-limit rule ("best pool shares this org — a move buys nothing") — true of a limit, false of a dead LOGIN. And the on-Stop check would have re-admitted it anyway: the cached access token still answered 200, and a 200 cleared `broken`. Fix: `_login_state` reads the store's OWN verdict (wiped / horizon); the poller retires a login `SUB_LOGIN_HORIZON` (30 min) before its horizon and on a wipe, *before* grouping, so a sibling's numbers are never copied onto a dead login; `login_gone` keeps it out (a usage 200 sets `broken = bool(login_gone)`); a dead login moves to a same-org sibling in all three paths; the transcript tailer trips on the synthetic reply → `rescue_login_expired` confirms the wipe in the store, retires, hands off, redelivers; the card shows `🔑 login expires in Nd` inside 3 days and the poller's reason on the needs-sign-in hint; the fleet worker **rings the phone** when a login flips to needs-sign-in and once a day inside the 3-day horizon (`fleet/test_login_push.py`). **Promise 1 corrected:** a login does NOT stick indefinitely — the family has a ~30-day horizon the client's rotations do not reliably extend (slop rotated daily and died on schedule; clawd's horizon did move, 08-07 → 09-22 — why is unknown). The contract is now: you re-sign-in about monthly, the 🧠 page tells you days ahead, and no session is ever parked on the login when it dies. Test: `test_login_expired.py` (the incident blob verbatim + the same-org move + the quote no-op). Debugging rule: **"Login expired" in a session = read that dir's blob (`_login_state`), not the usage numbers — they may be a sibling's copy.** |

**2026-09-06, 12:12** (head — promise 3 breached in plain sight: a ＋ session painted "You've hit your session limit · resets 2pm" and sat there):

| commit | what |
|---|---|
| (this) | **stranded logins + the blind fallback.** The new picowallet session spawned onto `clawd` — the ONLY pool with a fresh reading, and it read **100%**. The tripwire fired, confirmed the wall, and logged `nowhere better to go (router's best: none; fresh: -; stale-cool: -)`. Two healthy logins sat on the box: `sub2` (austingriffith 20x, **35%**) and `sub4` (28%). Neither had a usable reading: their access tokens had expired and the poller refused to refresh them because cont **custody records** named both — for VMs that had been STOPPED for a day (`auditor`) and a week (`research`). cont itself honors only RUNNING VMs and reclaims the rest; the harness honored every record forever, so `sub2` had been out of routing for **32 h** with no line in the log and a healthy-looking card. Fix, two layers: (1) `_vm_custody_stale` + `_reclaim_custody` — a record whose VM is not running runs `cont reclaim <vm>` in the background (once per VM per `CUSTODY_RECLAIM_COOLDOWN`), the card says `login held by stopped VM X — reclaiming` until it lands, and a good reclaim forces the next poll; the refresh gate itself stays conservative (a stopped guest may hold the rotated tip — refreshing past it revokes the family). (2) `_blind_alternative` — when every MEASURED pool is dead, spawn, the on-Stop check, both bounce rescues, and the sweep bet on a ready, unwalled login whose reading is absent or long-stale rather than parking on certain failure; a fresh-hot reading never qualifies; the sweep uses a blind pick for rescues only, never for evacuation/rebalance. Log: `every measured pool is dead; routing blind to sub4 (reading 14h old); its first turn refreshes it`. Test: `test_blind_route.py` (the incident numbers, the exclusions, the custody ledger vs `tart list`). Rule: **"nowhere better to go" with a signed-in, unwalled login on the box is a bug — measured-dead is not the same as no login.** |

**End-state verified 2026-07-09 afternoon:** all four pools (austingriffith
20x · Ethereum Foundation 5x · clawd 20x · slop 5x) live with real numbers
on head, leftclaw, and heart simultaneously — chips identical across
machines, all three routers independently picking the same best pool. The
one still-unexercised path: the keychain write-back's first live run comes
at the first natural refresh (~8 h after the day's sign-ins); it either logs
`persisted` (case closed) or `WRITE FAILED` (named repair).

Deploy contract: `git push` → worker machines self-update (~5 min; server.py
changes wait for idle sessions before the graceful restart) → the relay box
pulls itself (~3 min, `clawd-fleet-pull.timer`; by hand:
`ssh zkllmapi 'cd ~/clawd-harness && git pull'`) → **hard-reload the h.atg.link tab**
(an open tab never refetches by itself).

## Root cause v3 (2026-07-11): the 429 wall — v2's curl never worked once

> v2 correctly diagnosed the killer (edge blocks misread as revocation) and
> correctly stopped marking logins dead. But its replacement refresh path was
> stillborn: **from the moment the curl switch shipped (07-09 08:53) to
> 07-11, every one of 1,706 background refresh attempts returned HTTP 429**
> — curl clears Cloudflare's TLS check, then Anthropic's app rate-limits
> curl's *default User-Agent* with a blanket `rate_limit_error` (JSON body,
> no Retry-After, permanent). The "transient — next attempt in 10 min" log
> line was honest about each attempt and wrong about the pattern: a wall of
> those lines is not decay, it's a client-identity block.
>
> **The symptom was ROUTING, not sign-ins** — which is why nobody saw it for
> two days. No login died (v2's promise held). Instead: 6 of 7 accounts'
> usage snapshots aged 15–50 h → `_best_account`'s 3×TTL freshness filter
> quietly shrank the candidate set to the ONE account a live claude session
> was keeping fresh (sub2) → every new session "won" the austingriffith pool
> — the one that resets LAST. Promise 2 inverted itself while every card
> looked plausible. Austin caught it by feel ("you should use the
> subscription that renews the soonest first!!!!").
>
> **The fix (`07c1edb`):** `_refresh_grant` sends
> `User-Agent: claude-cli/<version> (external, cli)` (version read from the
> real binary, pinned fallback). Verified on the same grant, same minute:
> curl's default UA → 429, claude-cli UA → 200.
>
> *(Correction, 2026-11-14: `_refresh_grant` and `_claude_ua()` no longer
> exist. Since 2026-08-07 the harness sends no refresh grant of its own — a
> stale login is rotated by a real `claude` ping (`_ping_rotate` in
> `server.py`). The log lines this file quotes from the curl era
> (`refresh blocked in transit …`, `refresh REJECTED by the OAuth service`,
> `refreshed access token persisted`, `WRITE FAILED`) are no longer emitted;
> today's lines are in "When it breaks" 3b.)*
>
> **Debugging rule this buys:** when routing picks a weird pool, check
> `checkedAt` ages in `.clawd-harness.sessions.json` FIRST. Stale usage
> doesn't crash routing — it silently collapses the candidate set before
> the reset-soonest comparison ever runs. Fresh data + wrong pick = policy
> bug; stale data = poller/refresh bug, and the policy never got a vote.
>
> **Residual (same day, from the fd-exhaustion outage) — FIXED same day:**
> when the Keychain read itself failed (`security` couldn't spawn — Errno
> 24), `_fetch_usage` saw "no tokens" and returned AUTH_FAIL — all seven
> accounts flipped "credentials refused", one per poll, 04:08–05:45. An
> infra failure marked as death, against v2's own rule, through a second
> unguarded path (v2 only guarded the *refresh* leg). Worse, the
> `refused_sig` gate then locked the false verdict in: the healthy,
> *unchanged* creds read as "same refused login still there", so only the
> two accounts whose live claude sessions rotated their tokens (sig
> changed) self-healed — the other five stayed excluded until the 13:28
> restart cleared the non-persisted `broken` flags. The fix:
> `_read_oauth_creds_ex` returns a `definitive` verdict alongside the blob
> — only "the keychain ANSWERED absent (rc 44) and no credentials file
> exists" may map to AUTH_FAIL; an unreadable store logs `credential store
> unreadable — transient` and keeps the last snapshot. Rule of thumb
> stands: a mass simultaneous "credentials refused" is a machine-health
> signal, not seven dead logins.

## Root cause v2 — THE REAL ONE (2026-07-09): Cloudflare, not revocation

> The v1 story below (rotation-discard) was **wrong**. It's kept because this
> file is a ledger, and because the user rightly held it against the contract:
> clawd died again overnight, hours after the "13th and FINAL" ceremony —
> a breach on this document's own terms (dead login, zero `[creds]` lines).
> The investigation that breach forced found the actual killer.

**The evidence trail (2026-07-09 morning):**
1. Zero `[creds]` lines in the log — the v1 write-back fix never engaged once.
2. Credential blobs show access tokens live **~8 h** and refresh tokens
   **~27 days** — so "expired beyond refresh" within 12 h was never expiry.
3. Every account froze ("checked N h ago") at exactly its 8-hour access-token
   expiry — every poller refresh attempt failed instantly.
4. The decisive test: POSTing the token endpoint from Python gets
   **HTTP 403 `error code: 1010`** — a **Cloudflare bot-block** at the edge.
   The same request via `curl` reaches Anthropic's real OAuth service.

**The actual mechanism of every "death":** access token expires (8 h after
claude last persisted one) → poller tries to refresh → **Cloudflare 403s
Python's TLS signature; the request never reaches Anthropic** → the harness
misread the failed refresh as "credentials refused" → login flagged
needs-login, routing excluded, scary red card. **The stored refresh grants
were still valid the whole time. Nothing was ever revoked. None of the ~13
re-sign-in ceremonies were actually necessary** — each one merely minted a
fresh 8-hour access token, so the login "worked" until it sat idle past 8 h
again. This also explains "five logins died at once" pre-2026-07-08: that
will have been the day the Cloudflare rule started matching Python.

**The fix (deployed 2026-07-09):**
- Refresh grants go out via **curl** (passes Cloudflare; token piped via
  stdin so it never shows in `ps`).
- **Infra failures are never death sentences:** only an HTTP 400/401 from
  Anthropic's own OAuth service marks a login needs-login. Cloudflare
  blocks / 429s / outages → keep the last snapshot, log
  `refresh blocked in transit — transient`, try again next poll.
- **Single-consumer rule:** the poller never refreshes an account that has
  live claude sessions (those processes hold the same grant; two consumers
  of one rotating grant can race and kill the token family). Such accounts
  are polled with the stored access token only and show "access token stale —
  a live claude session renews it" rather than a false death.
- Every credential event is **timestamped** in the log now (`[creds <dir>
  MM-DD HH:MM:SS] …`) — the v2 post-mortem was nearly impossible without.

**The falsifiable prediction that tests all of this:** the "signed out"
logins across the fleet (ef + austinmax on heart, clawd on leftclaw/head…)
should **resurrect on their own** within minutes of each harness restarting
onto this fix — their grants were never dead, so the first curl-refresh mints
a fresh access token, persists it, and the card flips back to live **without
any human ceremony**. If they do: case closed. If any stays dead with
`refresh REJECTED by the OAuth service` in the log, that one was genuinely
revoked and needs the one ceremony the contract always allowed.

## Root cause v1 (2026-07-08, SUPERSEDED — see v2 above): the rotation-discard theory

**The pattern:** every login that sat idle (clawd, austinmax, ~/.claude
default — on every machine) kept dying "revoked or expired beyond refresh",
while `ef` — the one account claude itself ran under all day — never died.
Twelve re-sign-ins of clawd on heart alone.

**The mechanism:** the usage poller, when an idle account's access token had
expired, used the stored **refresh token** to mint a new access token — and
then **threw the response away**. `server.py` even documented it proudly:
*"We never write tokens back — Claude Code owns and refreshes its own."*
That's fine only if refresh tokens are reusable. If Anthropic **rotates**
refresh grants on use (issue a new one, kill the consumed one), then every
harness refresh of an idle account destroyed the stored credential's future:
the next refresh attempt — ours or claude's — hits a dead grant → 401 →
"needs re-sign-in". The busy account survived because claude persists its own
rotations to the Keychain; idle accounts had only the poller touching them,
and the poller was the assassin.

**The fix (commit of this date):** the poller now writes refreshed tokens
back to the credential store, exactly like claude does — new access token,
new expiry, and the rotated refresh token when one is issued — atomically,
and only when the store still holds the grant we consumed (a concurrent
claude rotation wins). Every write logs:
`[creds <dir>] refreshed access token persisted — refresh token ROTATED and persisted`.

**What this buys — "keep them fresh":** the poller touches every ready
account every ~3 minutes. With write-back, that loop IS the keep-alive: an
idle login now gets its tokens renewed and persisted indefinitely, the same
as an active one. Signing in is planting a tree, not lighting a candle.

**Honesty about confidence:** the rotation hypothesis fits all the evidence
but was confirmed-by-design, not by a live test (mutating a real credential
store ad hoc was correctly refused in-session). The first
`refresh token ROTATED` line in `~/Library/Logs/clawd-harness.log` is the
confirmation; if rotation turns out NOT to happen, the write-back is harmless
and the true killer is still at large — reopen the hunt, starting from
`refreshTokenExpiresAt` in the credential blob (absolute expiry would need
the keep-alive to renew *before* that horizon, which rotation-persistence
does automatically).

**The renewed promise for "sign in as clawd on heart":** this next ceremony
is the last one, under exactly two outs — (a) Anthropic revokes the grant
server-side (outside anyone's control, and now genuinely rare since we
stopped doing it to ourselves), or (b) the log shows `WRITE FAILED` (Keychain
refused the write — surfaced loudly, not silently). Anything else that kills
a login after this date is a **breach of this contract**: bring this file
and the log.

## The 2026-07-09 confidence statement — check me against this tomorrow

Written the evening all four pools went live on heart (austingriffith 20x ·
Ethereum Foundation 5x · clawd team 20x · slop 5x). **Claim: ~90% confident
none of these logins ever asks for a re-auth again**, and specifically the
overnight-death pattern is structurally dead — the ONLY code path that can
mark a login "signed out" now requires Anthropic's own OAuth service to
answer 400/401 `invalid_grant`. Edge blocks / 429s / outages degrade to a
stale-usage note on the card, never a sign-in prompt. This already fired in
production this morning: `[creds … 07-09 08:53:52] refresh blocked in
transit (HTTP 429) — transient` — the exact event that yesterday would have
read `credentials refused`.

**The honest 10%, named in advance:**
1. **The keychain write is unproven.** No `refreshed access token persisted`
   line exists yet (this morning's attempts were rate-limited — expected to
   decay). When the first refresh succeeds, either it persists (case closed)
   or the log shows `WRITE FAILED` — the one repair left, and it fails
   loudly, not as a mystery sign-out.
2. **Genuine Anthropic-side revocation** — always the contract's out,
   logged as `refresh REJECTED by the OAuth service`.

**Tomorrow's audit (2026-07-10):** grep the log for `[creds`. Acceptable
outcomes: `persisted` lines (proof), `WRITE FAILED` (named repair), or
transient lines with every card still live (claude's own client renews
creds at spawn regardless — worst case is a stale percentage, not a login
screen). **A card saying `needs sign-in` without a `refresh REJECTED` line
is a breach of this statement — point here.**

**Outcome (audited 2026-07-11):** the sign-in claim HELD — no login died,
no ceremony was needed. But the line this statement cited as proof of
graceful degradation (`refresh blocked in transit (HTTP 429) — transient`)
was actually root cause v3 announcing itself: the 429s never decayed,
because they were a User-Agent block, not a rate limit. "Worst case is a
stale percentage" understated what stale percentages DO — they starved the
router and inverted promise 2 for two days (see v3). Lesson for future
confidence statements: a failure line that is *expected to stop appearing*
needs a deadline; 1,706 repetitions of "transient" is a diagnosis.

## Sign-in ledger — what each ceremony bought, verified

### 2026-07-09: the /login mis-bind, and going to four pools
The morning `/login` (run inside a session, not via the panel) bound the
"clawd" FOLDER to the wrong account — austin's **Ethereum Foundation** seat
was picked in the OAuth account chooser, not clawd@buidlguidl.com. The
identity-first display caught it immediately (the card titles itself
"Ethereum Foundation" — the display contract doing its job). Net effect:
heart gained the EF pool it was missing, but the clawd team sub ended up
signed in nowhere on heart. Lesson: **the account picker in the OAuth flow
is where mis-binds happen; always glance at the card title right after a
ceremony — it shows the token's truth, not the nickname.**
Fleet target is now FOUR pools everywhere: austingriffith max 20x ·
Ethereum Foundation max 5x · clawd team · slop. Ceremonies spawned on heart
for the two it lacks ("slop", "clawdteam"); the ⚠ chips on the 🧠 page track
the rest of the fleet.

### clawd on heart, 2026-07-09 morning (the 14th — `/login` in-session)
The 13th (below) died overnight: its access token expired ~03:00 and the
Cloudflare-blocked refresh was misread as revocation (root cause v2). The
user re-authed via `/login` inside a running session. **What's different
this time is the code, not the promise's volume:** the refresh path actually
works now (curl), an edge block can no longer be mistaken for a dead login,
and the single-consumer rule protects this very login (this session's claude
holds its grant, so the poller will never consume it). The proof to watch
for: `[creds …] refreshed access token persisted` lines with timestamps, and
— more telling — the OTHER dead logins resurrecting without ceremonies.

### clawd on heart, 2026-07-08 (the 13th time — "FINAL" claim RETRACTED)
Verified within minutes of the ceremony, against the live API and the live
router:
- login live: `clawd@buidlguidl.com's Organization` (own org
  `94f7f5f0…`, tier max 5x), 7d **76% left**, resets 2026-07-09 16:00 UTC;
- poller tracking it on the 3-min loop, token-bound identity broadcast;
- router flipped the moment it appeared: `best: clawd, active: clawd` —
  new sessions land there, and sessions on the drained 20x pool hand off at
  their next Stop.

**What to expect from this login, and why:**
- **You never sign clawd in on heart again.** The thing that killed it 12
  times (the poller consuming refresh grants and discarding the rotated
  replacement — see Root cause above) is fixed and was running BEFORE this
  ceremony, so this login has been under the keep-alive from its first
  minute.
- **The ongoing proof is in the log**, not in anyone's word: within hours
  (first access-token expiry) `~/Library/Logs/clawd-harness.log` on heart
  gets `[creds /Users/clawd/.clawd-accounts/clawd] refreshed access token
  persisted — refresh token ROTATED and persisted`. Every ~poll-cycle
  renewal after that is the same line. Silence + a dead login = breach;
  `WRITE FAILED` in the log = the Keychain refused us and the login will
  die at next refresh — either way the log names the culprit.
- **What ensures it:** the 3-min poll loop renews and PERSISTS every ready
  account's tokens indefinitely (idle or busy — idleness is what used to be
  fatal); writes are atomic, never clobber a concurrent claude rotation,
  and never silent.

## Adding a sub — what you must see (written after the 2026-07-09 'limited 0%' incident)

When you complete a sign-in ceremony on any machine:
1. **Within ~30 s** the card flips live, titled by the token's real identity
   (org name · email · tier) — never by the folder label.
2. **Within one poll (~3 min, usually immediately)** the bars show the
   pool's REAL windows and accurate headroom. A brand-new or just-reset pool
   shows green, high numbers.
3. If the usage endpoint answers 429, the card keeps its last reading (a new
   login has none yet) and says `usage endpoint rate-limited — backing off…`.
   Real numbers must return on their own after the Retry-After horizon. A note
   that never clears, or a `limited · 0%` row (the old placeholder, now gone),
   is a bug — point here.

**The incident:** freshly-signed-in and just-reset pools showed `limited ·
0% · checked 1s ago` indefinitely. Cause: the poller kept calling the usage
endpoint with access tokens it KNEW were expired; the junk calls fed
Anthropic's rate limiter until even honest polls 429'd, the 429 was rendered
as "100% used", and re-polling every TTL kept the limiter hot forever — a
self-sustaining lie. Fixed the same day: expired tokens are never sent
(refresh first), Retry-After is honored as a real back-off, and the
placeholder card explains itself. Note the flip side: once real numbers
return, a pool may honestly show low weekly headroom (e.g. the 20x weekly
resets on its own schedule) — honest-low is not this bug; placeholder-stuck
is.

## Known limits (not bugs)

- Both usage and profile endpoints are **undocumented**; the code degrades
  gracefully (keeps last snapshot, shows the poll error) but Anthropic can
  change them any day. If every card goes `usage unavailable` at once,
  suspect the endpoint, not the fleet.
- Handoff granularity is the turn: mid-turn exhaustion ends that turn (see
  caveat above).
- Five-hour windows anchor on first use per pool — heavy parallel use can
  drain several pools' 5h windows near-simultaneously; the weekly windows are
  the real budget.
- **Sessions ping-pong between pools as 5h windows heat and cool** (e.g.
  `slop → clawd (pool 97% hot …)` followed hours later by
  `clawd → slop (plan drained)`, repeatedly). That's the
  spend-to-~3%-left tuning working: the reset-soonest pool is drained hard,
  walls or goes hot, sessions evacuate, its window resets, they come back.
  Every hop is a seamless `--resume` (same cid, same viewers); the churn
  costs a few seconds of respawn per hop, capped by `HANDOFF_COOLDOWN`
  (10 min/session). If the hop rate ever bothers, tune
  `SUB_HOT`; `SUB_REBALANCE_MARGIN` matters only with `SUB_REBALANCE=1` (off
  by default). It's tuning, not a bug.
- A signed-out login shows its **last cached** windows — historical, not live.

## When it breaks, gather this (then point the agent here)

1. Screenshot the 🧠 page (h.atg.link, after a hard reload).
2. On the affected machine: `python3 tools/usage_probe.py <config_dir>` for
   the login in question (empty arg = `~/.claude`).
3. `grep -i "handoff\|account" ~/Library/Logs/clawd-harness.log | tail -30`
   — did the router try? what did it see?
3b. **Routing to the wrong pool specifically:** check usage `checkedAt`
   ages in `.clawd-harness.sessions.json` before reading any routing code —
   stale snapshots (> ~9 min) rank BELOW fresh ones and, since 2026-08-22,
   are only routed to when every fresh pool is hot (the log says so:
   grep `every fresh pool is hot`); a
   stale-cool pool more than `USAGE_STALE_TRUST` (12 h) old is dropped
   entirely (root cause v3). The refresh lines to grep for (`[creds <dir> …]`):
   `rotated via client ping` = a rotation worked; `refresh ping failed but the
   credential is intact — transient` = it didn't, retry in 10 min (a wall of
   these on every account = rotation is broken again); `refresh ping failed and
   the client wiped the blob` = that login really needs a re-sign-in.
3c. **A rate limit was SEEN (banner flashed / message bounced):** grep the
   log for which layer caught it, in order — `limit banner/modal in the PTY`
   (tripwire), `send got NO hook in` (send watchdog; its `pty tail:` dump
   shows exactly what the terminal displayed — if a real banner is visible
   in that dump but the tripwire line is absent, the banner regex missed
   and the dump is the repro), `prompt bounced off dead plan` (rescue ran),
   `busy but hook-silent … treating as stuck` (only the 10-min sweep caught
   it — everything faster missed; that's a bug, bring the pty tail). A
   banner with NONE of these lines within ~30 s = the wall wasn't detected
   at all — breach, point here.
3d. **The session says `Login expired · Please run /login`:** that login's
   refresh family died (or claude wiped the blob for another reason). Read
   the store, not the card: `python3 -c "import server;print(server._login_state('<config_dir>'))"`
   → `wiped: True` = sign in again (the card should already say so with the
   reason; the session should already be on a sibling login with the prompt
   redelivered — log: `'Login expired' in the transcript on …` then
   `[handoff …] login expired on … — rescuing now and redelivering`). If the
   card still shows a healthy percentage for that dir, its numbers are a
   same-org sibling's copy — the 2026-09-06 class; point here.
3e. **`nowhere better to go` with `fresh: -; stale-cool: -`** while the 🧠
   page shows a signed-in, unwalled login on that box: that login's reading
   is frozen. Check its card for `login held by stopped VM …` (a cont
   custody record for a halted guest — `cont reclaim <vm>` frees it; the
   harness now runs that itself) and the log for `routing blind to …` (the
   fallback that should have moved the session anyway). Missing both = the
   2026-09-06 12:12 class; point here.
4. Note which machine the stuck session was on and which pools that machine
   held at the time (promise 3 is per-machine — "there was headroom on
   another box" is the known limit, not a breach).
5. `curl -s https://h.atg.link/ | grep -c orgUuid` — is the served UI current?
