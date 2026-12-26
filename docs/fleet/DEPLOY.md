# Deploy & operate clawd-fleet

No Vercel, no build step. The whole system is pure-Python stdlib + one static
`index.html`. Three moving parts:

```
 phone/browser ──wss──▶  h.atg.link  (AWS box: relay.py)  ◀──wss──  laptop: worker.py → harness :8787
 (fleet UI)              passkey gate, routes                      (the real Claude sessions)
```

## The one UI, two modes
`index.html` is **mode-aware** via `window.__FLEET__`:
- **harness** serves it at `localhost:8787` untouched → **direct mode** (talks to the
  local harness; no machines rung, no passkey).
- **relay** injects `window.__FLEET__=true` (`relay.py` `_serve_file`) → **fleet mode**
  (machines rung + passkey + `toMachine` wrapping).

It's **one file** now — `clawd-harness/index.html` at the repo root. The harness serves
it directly; the relay serves the same file (`_serve_file` reads it from one level up,
`fleet/../index.html`) and injects the flag. No copy to keep in sync.

### Changing the UI
Edit the one canonical file and push. **That's the whole deploy** — since
2026-08-07 the box pulls itself (see "self-update" below), and the relay serves
`index.html` fresh per request, so a UI change is live on `h.atg.link` within
~3 minutes with no ssh and no restart.
```bash
# 1. edit ~/clawd/clawd-harness/index.html   (harness live-reloads localhost:8787)
# 2. commit + push. done.
git push origin main
# impatient? force the box's pull instead of waiting for the timer:
ssh zkllmapi 'sudo systemctl start clawd-fleet-pull.service'
```
Verify the JS first: extract the `<script>` and `node --check` it.

### Self-update on the box
`clawd-fleet-pull.timer` (~3 min, jittered) runs `fleet/deploy/relay-pull.sh`
with the same guards as the harness's `auto_update_loop`: on main, clean
worktree, `--ff-only`. It exists because this box runs no harness and so was
the ONE box nothing updated — while also being the box that serves the UI. That
asymmetry silently stranded the fleet UI 8 commits behind on 2026-08-07.

What it restarts:

| changed | action |
|---|---|
| `index.html` / docs | nothing — served per request |
| a file `relay.py` imports (`relay`, `fleet_ws`, `docs_store`, `projkey`, `todo_store`, `webauthn`) | restarts `clawd-fleet-relay` (every phone and worker reconnects) |
| a file `worker.py` imports (`worker`, `e2e`, `fleet_ws`, `webauthn`, `webpush`, `sysstats`, `buildinfo`, `projkey`) | restarts the box's own `clawd-fleet-worker` |
| other `fleet/` files (tests, smokes, tools) | nothing |
| `controller/` | **warns only** — a restart kills a running PM turn, so do it by hand when quiet |

Watch it: `journalctl -u clawd-fleet-pull -f`. Disable:
`sudo systemctl disable --now clawd-fleet-pull.timer`.

## The box (relay backend)
- Host: `ssh zkllmapi` (Ubuntu). **Shared/production** — also runs
  conclave, mediamtx, etc. Touch nginx carefully; `nginx -t` before any reload.
- Relay: `wss://h.atg.link` → nginx → `127.0.0.1:8788`. Cert via certbot (auto-renew).
  Code at `~/clawd-harness` — a **git checkout** of `clawdbotatg/clawd-harness` (public,
  so it clones/pulls over HTTPS with no creds). Service: `clawd-fleet-relay` (systemd).
  Logs: `journalctl -u clawd-fleet-relay -f`. (The old flat `~/clawd-fleet/` scp dir is
  retained as `~/clawd-fleet.pre-git-backup` — safe to delete once you trust the checkout.)
- **Ship relay/worker/controller changes** — commit + push, then pull + restart:
  `git push origin main` then
  `ssh zkllmapi 'cd ~/clawd-harness && git pull && sudo systemctl restart clawd-fleet-relay clawd-controller'`.
  (UI-only `index.html` changes need **no restart** — the relay serves it fresh per
  request. The **worker restarts itself** when its code changes on disk — see below —
  so it's out of the systemctl list; add `clawd-fleet-worker` back only to force it.)
  The box **mirrors the repo layout**: `relay.py`/`worker.py` under `~/clawd-harness/fleet/`,
  the shared UI at `~/clawd-harness/index.html` (`_serve_file` checks `HERE/` then
  `HERE.parent/`). The controller runs `python3 -m controller serve` with cwd
  `~/clawd-harness`. Gitignored runtime/secret files sit next to the code that reads them:
  `fleet.env` + `.clawd-fleet.{token,passkeys.json,machine}` in `fleet/`; `.env.controller`
  + `.clawd-controller.tasks.jsonl` at the repo root.
- `fleet.env` on the box (gitignored) holds: `FLEET_WORKER_TOKEN`,
  `FLEET_PASSKEY_ONLY=1` (or, without it, `FLEET_MOBILE_TOKEN` — see Auth below),
  `FLEET_WORKER_ALLOW`, `FLEET_RP_ID=h.atg.link`, `FLEET_ORIGIN=https://h.atg.link`,
  `FLEET_AASA_APPS=<TEAMID>.<bundle id>[,…]` (serves
  `/.well-known/apple-app-site-association` so the native iOS wrapper's web view
  may use the passkey — `clawd-dictate/ios/Harness`, `test_aasa.py`; unset → 404),
  `FLEET_REQUIRE_PASSKEY=1` (the default).

## The worker (each machine)
The laptop runs `worker.py` as a launchd agent `com.clawd.fleet-worker`
(`~/Library/LaunchAgents/`), pointing `FLEET_RELAY=wss://h.atg.link` and
`--harness ws://127.0.0.1:8787`. To add a machine: run `worker.py` there with the
worker token, and add its `--machine` id to `FLEET_WORKER_ALLOW` on the box.

**Workers self-restart on code updates.** The harness's auto-pull refreshes the
checkout, and the worker watches its own import surface (`worker.py`, `e2e.py`,
`fleet_ws.py`, `webauthn.py`, `webpush.py`, `sysstats.py`, `buildinfo.py`, `projkey.py`): on an mtime change it
waits for the pull to settle (~90s) and for no viewer to be attached (forced after
30 min; the PM's own link is not a viewer and never holds it), then `execv`s itself. Viewers re-attach with a silent E2E resume — no
passkey. This closed the gap where worker fixes shipped in git but every box kept
running stale code until someone bounced the daemon (the 2026-07 passkey storms
outlived their own fix that way). Opt out per box with `FLEET_SELF_RESTART=0`.

**Login pushes (worker.py, 2026-09-06).** Besides ringing when a session blocks
on you, the worker rings for a subscription LOGIN: the moment an account flips
`ready → needs-login` in the harness's `accounts` broadcast (a wiped/expired
refresh grant — the harness has already moved its sessions), and once a day
while a ready login's `loginExpiresAt` horizon is inside 3 days. Logins die
~30 days after each sign-in ceremony and only a human can redo one; the push
deep-links to the machine, sign in from the 🧠 page. A login already dead when
the worker boots is not re-pinged (a restart must never re-fire old alerts).

**Harness watchdog (worker.py, 2026-09-05).** The harness's own graceful restart
exits 0 and trusts launchd/systemd KeepAlive to respawn it. clawd-heart's launchd
once didn't: the box sat with no harness for 40 min and every viewer's terminal
was blank until a manual `launchctl kickstart`. The worker's standing stats link
is the one thing on the box that sees the harness gone, so after 90s of
continuous failure it plain-starts the service (`launchctl kickstart` without
`-k` on macOS, `systemctl --user start clawd-harness` on Linux — so there the
worker must be a **user** service too, see ADD-MACHINE.md step 6), retrying every
5 min while still down. Start only — a no-op on a live harness, never a kill.
Knobs: `FLEET_HARNESS_KICK=0` (off), `FLEET_HARNESS_KICK_AFTER`,
`FLEET_HARNESS_KICK_EVERY`, `FLEET_HARNESS_SERVICE` (label/unit override).
`fleet/test_harness_watchdog.py` guards it.
**A box whose worker predates this feature needs one last manual restart** to get
onto self-restarting code: `launchctl kickstart -k gui/$UID/com.clawd.fleet-worker`
(Mac) or `sudo systemctl restart clawd-fleet-worker` (the hub box).

## Auth — passkey-only, one trust story
**There is no user token.** Your passkey is the sole user credential
(`FLEET_PASSKEY_ONLY=1`). The worker token still gates *machine registration*
(`FLEET_WORKER_TOKEN`) — that's a machine-fleet secret, not your login.

`relay.py` implements two modes, chosen by the box's `fleet.env`:

| `FLEET_PASSKEY_ONLY` | mobile connects with | page URL |
|---|---|---|
| `1` (what this doc describes) | nothing; passkey after connect | `https://h.atg.link` |
| unset (the code default) | `FLEET_MOBILE_TOKEN` in `?t=`, then the passkey | `https://h.atg.link/?t=<MOBILE_TOKEN>` |

Either way the passkey gate is on unless `FLEET_REQUIRE_PASSKEY=0` (routing
smokes only), and the worker token is always required. Check which mode a
relay runs in its startup log: `auth: passkey-only (no mobile token)` or
`auth: mobile+worker tokens`.

1. **Relay edge gate (passkey doorman).** A mobile connects with no token; the
   relay requires a passkey assertion before it reveals the roster. Anti-abuse +
   keeps the roster non-public; **not** the security boundary.
2. **End-to-end channel (the real boundary).** When you open a machine, the
   mobile and that machine's **worker** run a passkey-bound authenticated key
   exchange (`fleet-e2e/1`, see **E2E-PROTOCOL.md**): the worker independently
   verifies a channel-bound passkey (require-UV) against its **laptop-local**
   passkeys file, and all traffic is AES-GCM end-to-end. The relay only routes
   ciphertext, so a compromised relay is reduced to denial-of-service. The worker
   session slides on activity (`FLEET_E2E_IDLE_TTL`, 10 min) with a hard ceiling
   (`FLEET_E2E_MAX_TTL`, 7 days).

One trust story: **the laptop is the authority.** It accepts only the passkey in
its own local file (it never trusts the relay for the pubkey). Box access alone
can't add a credential the worker will accept — you also need laptop file access.

### Provisioning the passkey (no web enrollment)
There is **no enrollment endpoint** — nothing network-reachable can add a
credential. The passkey public key is provisioned by an admin. A passkey is
rpId-bound to `h.atg.link`, so a brand-new credential must be **created at the
h.atg.link origin** (a deliberate act): temporarily restore a register endpoint
(it lives in git history), create via Face ID, then remove it again. In practice
you rarely need this — **iCloud Keychain syncs your existing passkey** to new
Apple devices automatically. After (re)provisioning, copy the *public* credential
to each worker (the file holds only public keys):
```bash
scp zkllmapi:~/clawd-harness/fleet/.clawd-fleet.passkeys.json ~/clawd/clawd-harness/fleet/
```
No restart needed: the relay and the workers read the file at every passkey check.
The worker prints its identity fingerprint + passkey count at startup; the
browser shows the worker fingerprint on first pin (verify it once).

**Security keys (YubiKey).** A FIDO2 key is enrolled the same way (create at the
h.atg.link origin, e.g. from Chromium on a Linux box). Add `"uv": false` to its
entry to make it **touch-only** (no PIN) — the worker then skips the
user-verification check for that credential only; platform passkeys keep UV.
Chromium on Linux needs `libfido2` for the key to show up. **Lost/stolen key:**
delete its entry from `.clawd-fleet.passkeys.json` on the relay and every worker
(`python3 -c "import json;p='.clawd-fleet.passkeys.json';c=json.load(open(p));json.dump([x for x in c if x['id']!='<ID>'],open(p,'w'))"`),
then, on each of them, stop the service, delete its saved sessions and start it:
```bash
# every worker — macOS
launchctl bootout gui/$(id -u)/com.clawd.fleet-worker
rm -f ~/clawd/clawd-harness/fleet/.fleet.e2e_resume.json
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.clawd.fleet-worker.plist
# every worker — Linux
systemctl --user stop clawd-fleet-worker
rm -f ~/clawd/clawd-harness/fleet/.fleet.e2e_resume.json
systemctl --user start clawd-fleet-worker
# the relay box
sudo systemctl stop clawd-fleet-relay
rm -f ~/clawd-harness/fleet/.clawd-fleet.sessions.json
sudo systemctl start clawd-fleet-relay
```
**Deleting the entry alone does not revoke it, and neither does a restart.** It
only stops new sign-ins. A browser that already used the key keeps its relay
session (which also opens the PM, uploads and the word list) and its resume
material on each machine for up to 7 days, and neither records which passkey
made it, so all of them have to go. Stop the service before deleting: a running
one can write the file back. Your own devices then need one passkey for the
relay and one per machine.

## Tests (from `fleet/`, no browser)
`for t in test_*.py; do python3 $t || echo "FAILED $t"; done` runs them all. The
main ones: `test_webauthn.py` · `test_relay_passkey.py` · `fleet_smoke.py`
· `fleet_proxy_smoke.py` · `test_e2e.py` · `test_e2e_mitm.py` · `test_e2e_interop.py` (needs `node`). They use
free ports and temp state files (`testenv.py`), so two checkouts can run them at once.
