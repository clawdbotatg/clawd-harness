# clawd-harness

<p align="center"><img src="logo.png" width="240" alt="clawd-harness" /><BR><I>whisper the safe word</I></p>

A web **harness** for driving real, **interactive** Claude Code sessions from a
browser (desktop or phone) — read their output cleanly, type/dictate/paste-images
at them, and navigate their TUI menus — without parsing the terminal's "weird
text." Forked from [`clawd-console`](https://github.com/clawdbotatg/clawd-console),
which proved out the single-session mirror; the harness is where it grows up.

Pure Python stdlib server + a single HTML page. No build, no dependencies
(xterm.js loads from a CDN).

It runs **many sessions across many projects** (git repos under `projects/`),
on several subscription logins, and a fleet relay (`fleet/`) drives N machines
from one phone. Orientation for working on the code: [`CLAUDE.md`](CLAUDE.md).

## Why interactive (no `-p`)

The existing bridges (`clawd-tg-claude`, `clawd-web-claude`) drive `claude -p
--output-format stream-json`. Clean, but **as of 2026-06-15 `-p`/headless usage
draws from a separate metered Agent SDK credit pool** at full API rates. The
**interactive TUI** (`claude` with no `-p`) keeps drawing on your Max
subscription — so this runs the real interactive session and mirrors it.
(Since then `claude -p` has run on the subscription here: the TLDR and the PM
use it, see [`docs/TLDR-VOICE.md`](docs/TLDR-VOICE.md). The interactive session
stays because it is the real TUI, with its menus, resume and scrollback.)

The catch with interactive mode is the TUI emits spinner frames, ANSI colors, and
cursor moves. **We never parse that.** The channels are decoupled:

| | how | clean? |
|---|---|---|
| **write** | inject keystrokes into the PTY | n/a |
| **read (visual)** | stream raw PTY bytes → **xterm.js** renders them | yes — the emulator *interprets* the ANSI for us (same idea as `ttyd`/`gotty`) |
| **read (structured)** | tail the session **transcript JSONL** | yes — pure structured JSON, no ANSI |

Everything stays on the subscription because it's the same interactive `claude`
you'd run in a terminal.

## What you get

One view of a session, on desktop and phone:

- **Terminal** — a live, faithful xterm.js mirror of the session, token-by-token.
  Auto-scrolls to the bottom on new output.
  - A **key bar** (`esc ↑ ↓ ← → ⏎ ⇥ ⌃C`) sends raw escape sequences straight to
    the PTY, so you can drive TUI menus (e.g. `/model`) from the web UI — even on
    touch, where the terminal itself is read-only.

Around it:

- **📑 doc = wrap up** — a quick-chip on the composer. The session writes
  its handoff to a local `HANDOFF-<stamp>.md` (git-excluded, never committed),
  commits any real work, and then **closes itself**, landing in 🗃️ closed
  sessions with its TLDR (↩ brings it back). It can only do that while the
  chip armed it (two turns, cancel above the composer). A dirty worktree
  doesn't block the close — the uncommitted files are named in the TLDR.
  🔫 kill is the same exit for a session that did a bad job: an honest report,
  nothing committed.
- **⑂ fork** — on the composer strip. A new tab in the same
  project that continues the current conversation (everything claude knows so
  far) under its own id, while the original keeps running. One context, two
  directions. Claude only (codex can't), and there must be a conversation to
  fork.
- **Message box** — type or dictate; Enter sends. Mobile dictation/paste/image
  handling is native because it's a real `<textarea>`.
- **Image paste/drop** — uploads to the workdir; the path is folded into your
  message and claude `Read`s it (vision works by file path).
- **Status pill** — `working…` / `idle · ready`, driven by Stop/tool hooks.

## Run

```bash
python3 server.py
# open http://127.0.0.1:8787
```

Requires the `claude` CLI authenticated with a Claude subscription (OAuth, not an
API key). Python 3, stdlib only.

The server binds **`127.0.0.1` by default** and needs **no token** there: only
local processes can reach it, and remote access goes through the fleet relay's
passkey/E2E stack. Set `BIND=0.0.0.0` to expose it on your LAN and a **token**
(persisted in `.clawd-harness.token`, or set via `CONSOLE_TOKEN`) gates the
WebSocket and `/hook`; the startup log prints the tokenized URL. The token is
then the only thing gating command execution and sessions run with
bypass-permissions — **don't do that beyond a trusted network.**

Env knobs: `PORT` (8787), `BIND` (127.0.0.1), `WORKDIR` (cwd — where claude runs),
`CLAUDE_BIN`, `COLS`/`ROWS` (120×34), `SEND_SETTLE` (1.5), `CONSOLE_TOKEN`.

Less common ones, all read by `server.py` (feature docs cover the rest):

| var | default | what |
|---|---|---|
| `API_TEE_TIMEOUT` | `600` | s, timeout on the upstream API connection |
| `AUTO_PULL_INTERVAL` | `300` | s between self-update pulls (plus jitter) |
| `AUTO_TLDR` | `1` | 0 = no automatic TLDR request after a long reply |
| `AUTO_TLDR_DELAY` | `3` | s to wait before sending it |
| `AUTO_TLDR_JUDGE` | `1` | 0 = skip the cheap model that can veto it |
| `AUTO_TLDR_JUDGE_MAX` | `800` | chars; longer replies skip the judge |
| `AUTO_TLDR_LONG` | `900` | chars; a one-paragraph reply this long gets one |
| `AUTO_TLDR_MIN` | `350` | chars; shorter replies never get one |
| `AUTO_TLDR_TEXT` | "TLDR, use simple plain english…" | the text it sends |
| `BOOT_SEND_WAIT` | `25` | s a send waits for a just-woken session's TUI |
| `BOOT_STAGGER_S` | `1.5` | s between session starts at boot |
| `BOUNCE_COOLDOWN` | `60` | s between bounce rescues of one session |
| `BOUNCE_SETTLE` | `3` | s without a hook before a prompt counts as bounced |
| `CODEX_BIN` | `codex` | codex command |
| `CUSTODY_RECLAIM_TIMEOUT` | `420` | s allowed for one `cont reclaim` |
| `DEEPGRAM_MODEL` | `nova-3` | dictation model |
| `EMOJI_MIN_FILES` | `3` | tracked files a repo needs before it gets a badge… |
| `EMOJI_MIN_README` | `120` | …or README length that also qualifies |
| `EMOJI_REFRESH_S` | `604800` | s between badge refreshes (7 d) |
| `EMOJI_REROLL_S` | `600` | s between collision re-rolls per project |
| `EMOJI_RETRY_S` | `1800` | s before retrying a failed or too-new project |
| `EMOJI_SCAN_EVERY` | `60` | s between badge sweeps |
| `ERROR_LINGER` | `45` | s a failed clone/create stays on screen |
| `EXTERNAL_SYNC` | `1` | 0 = don't sync an external fork at spawn |
| `EXTERNAL_SYNC_TIMEOUT` | `25` | s allowed for that sync |
| `FABLE_PROBE_MODEL` | `claude-fable-5-2` | model for a token account's Fable probe |
| `LOCAL_SCAN_EVERY` | `5` | s between "is the local folder there" checks |
| `PILOT_CTX` | `7000` | transcript chars the autopilot reads |
| `PILOT_DELAY` | `4` | s after a Stop before the autopilot acts |
| `PROBE_MODEL` | `claude-haiku-4-5-20251001` | model for token usage probes |
| `PROJECTS_DIR` | `projects/` | where project repos live |
| `QWEN_MODEL` | `qwen4` | local model name |
| `QWEN_STORE` | `~/.clawd-qwen` | config dir for local-model sessions |
| `QWEN_TOOLS` | `Read,Glob,Grep` | tools a read-only qwen session gets |
| `RESUME_GATE` | `1` | 0 = don't answer the CLI's resume menu |
| `RESUME_GATE_WINDOW` | `120` | s after a resume to watch for that menu |
| `RING_MAX` | `262144` | bytes of terminal replay kept per session |
| `SEED_CHARS` | `12000` | max chars of transcript text seeded as scrollback |
| `SUB_REFRESH_EXIT_GRACE` | `900` | s after a session exits before its login may be refreshed |
| `SUB_ROUTE_SETTLE` | `2` | s to let a moved session's TUI paint before typing |
| `SUB_ROUTE_WAIT` | `25` | s to wait for a moved session to be ready |
| `USAGE_RL_TRUST` | `1800` | s a 429ing pool's last reading still counts |
| `VM_CUSTODY_DIR` | `~/.config/cont/vm-accounts` | records of logins lent to VMs |
| `WALL_RESET_GRACE` | `60` | s added after a limit's reset time |
| `WALL_SESSION_FALLBACK` | `18000` | s a session wall lasts when the reset is unknown (5 h) |
| `WALL_WEEKLY_FALLBACK` | `604800` | s a weekly wall lasts when the reset is unknown (7 d) |
| `WRAP_GRACE_S` | `20` | s before an accepted self-close happens without a Stop |

### Phone / LAN

With `BIND=0.0.0.0`, open `http://<lan-ip>:<port>/?t=<token>` on a phone on the
same network (the default localhost bind doesn't reach the LAN — the fleet
relay is the supported remote path).

### Run as a daemon (survives closing the terminal)

```bash
./daemon.sh install [WORKDIR]      # launchd LaunchAgent: RunAtLoad + KeepAlive
./daemon.sh status | logs | restart | uninstall
```

Projects and sessions are saved in `.clawd-harness.sessions.json`; on every
(re)start the server re-attaches each session with `--resume`, so conversations
survive crashes (KeepAlive resurrects it), closing the terminal (it's detached),
and reboot (RunAtLoad). A turn that was mid-flight when killed is lost; context
up to the last saved step is restored.

## Architecture

```
Browser (index.html)                         server.py (stdlib)
┌───────────────────────────┐                ┌──────────────────────────────────┐
│ terminal view (xterm.js) ◄─┼── WS binary ───┤ PTY master ◄─► claude (no -p,     │
│ key bar ───────────────────┼── WS json ────►│              --session-id <uuid>) │
│ prompt delivery check ◄────┼── WS json ─────┤ tail <uuid>.jsonl → slim events   │
│ message box / image paste ─┼── WS / POST ──►│ /upload → file in workdir         │
└───────────────────────────┘                │ hooks → POST /hook → turn signal  │
                                              │ serve index.html, /config         │
                                              └──────────────────────────────────┘
```

One WebSocket carries everything: **binary** frames are raw PTY bytes (→ xterm),
**text** frames are JSON (control in, structured/hook events out).

### Files

- **`server.py`** — one `SessionManager`, N projects, N sessions. Each session
  is an interactive `claude` in a PTY (`pty.openpty` + `subprocess.Popen`),
  bridged to N browser clients over a hand-rolled WebSocket; the server tails
  each transcript JSONL into slim structured events, serves the page, handles
  `/hook` and `/upload`, and injects the hooks config via `claude --settings`.
- **`index.html`** — the whole UI, one page with hash routing: projects,
  sessions, xterm terminal, key bar, composer.
- **`daemon.sh`** — launchd install/uninstall/status/logs/restart.
- **`fleet/`** — relay + per-machine worker: N harnesses from one phone
  (`fleet/CLAUDE.md`, `docs/fleet/`).
- **`controller/`** — the PM, an AI layer that drives sessions as a WebSocket
  client (`docs/CONTROLLER.md`).
- **`tools/`** — UI probes and `checkall.sh`.

### Hooks → turn-boundary signal

The interactive transcript has no "turn done" marker, so the server injects a
hooks config at launch via `claude --settings <generated-file>` (self-contained;
never touches `~/.claude`). Each hook `curl`s its stdin JSON to `/hook`, which
updates state and broadcasts a `hook` WS event. Verified firing order on
v2.1.177: `SessionStart → UserPromptSubmit → PreToolUse → PostToolUse → Stop →
SessionEnd`. **Stop** carries `last_assistant_message` and drives the working→idle
pill; **UserPromptSubmit** carries the prompt; **Pre/PostToolUse** carry tool name
+ response.

## Two non-obvious things this figured out

Both were dead ends until found; both are baked into `server.py`:

1. **Scrub nested-claude env vars.** If the server runs from *inside* another
   Claude Code session, the child inherits `CLAUDECODE`,
   `CLAUDE_CODE_SESSION_ID`, `CLAUDE_CODE_CHILD_SESSION`, etc. and goes into an
   embedded mode that **doesn't write a normal transcript** (and changes input
   handling). `SCRUB_ENV` strips them — and `ANTHROPIC_API_KEY`, so it uses the
   subscription.
2. **Settle before Enter.** Claude's TUI treats a fast `text`+`\r` burst as a
   multi-line *paste*, so the `\r` becomes a newline, not a submit. A ~1.5s pause
   (`SEND_SETTLE`) makes the `\r` register as a discrete Enter. Sub-0.6s fails.

## Verify

```bash
tools/checkall.sh > /tmp/c.log    # every test and UI probe; read the FAIL lines
```

Or open the page, send a message, and watch it land. Run `/status` in the
terminal to confirm it's on the subscription.

### Watch the UI run headlessly — `tools/uiprobe.mjs`

For **visual / DOM** changes (textarea sizing, layout, repaint bugs) you want to see
the running app, not reason about it. `tools/uiprobe.mjs` drives a **local headless
Chromium** against the live server and reports the real DOM + a screenshot:

```bash
cd tools && npm i                 # one-time (playwright browsers are already cached)
node uiprobe.mjs                  # snapshot + screenshot the projects rung
node uiprobe.mjs --hash '#/p/self/s/<cid>/tty' --box   # deep-link a session; assert the
                                  # composer grows on fill and shrinks back on clear
```

`--box` prints `{resting, tall, cleared}` and exit-codes pass/fail (clears the box
rather than sending, so no real message reaches a live session). Note: this is a
**local** browser on purpose — the editor's remote automation browser can't reach
`127.0.0.1`, but a process launched on this machine can.

## Notes / gotchas

- **Stale-cache on `127.0.0.1`** — if a different app previously ran on this port,
  Chrome may serve its cached page. Hard-refresh once (Cmd+Shift+R) or use the LAN
  URL. clawd-harness sends `Cache-Control: no-store` so it never goes stale itself.
- **Runtime/secret files are gitignored** — `.clawd-harness.token`,
  `.clawd-harness.sessions.json`, `.clawd-harness.hooks.*.json` (embed the
  token), `.clawd-harness.env`, and `.clawd-harness-uploads/` (pasted images).
