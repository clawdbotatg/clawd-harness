#!/usr/bin/env python3
"""worker.py — the agent that runs on each fleet machine.

Dials OUT to the relay, registers a stable machine id, then waits for tasks and
streams results back. Reconnects with backoff if the link drops (laptop sleeps,
wifi blips, relay restarts) — that resilience is the whole reason workers dial
out instead of being dialed into.

Two task families share one relay link, disambiguated by the field the mobile
sends:

  • Prototype/diagnostic (msg.kind) — self-contained, no harness needed:
      {kind:"ping"}                 -> {kind:"pong", host, machine, ts}
      {kind:"exec", cmd:"<shell>"}  -> {kind:"output",…}… {kind:"exit",code}

  • Harness proxy (msg.type) — THE point of the fleet (roadmap #1+#2): the worker
    is "just another harness client". It opens one connection to the local
    harness (ws://127.0.0.1:8787) *per remote viewer* and pumps frames both ways:
      mobile → relay → worker → harness   (control: subscribe/new/send/input/…)
      harness → worker → relay → mobile   (JSON metadata, and binary PTY bytes)
    The worker never interprets the harness protocol — it forwards it verbatim,
    so the fleet drives the harness without modifying it. See
    ../clawd-harness/docs/WS-PROTOCOL.md for the contract.

⚠ `exec` runs arbitrary shell, gated only by the relay token (same trust model
as the harness's bypass-permissions claude). Fine on machines you own; not for
an open relay. It's kept as a diagnostic next to the real proxy path.

Run:  FLEET_RELAY=wss://h.atg.link FLEET_TOKEN=… python3 worker.py --machine my-laptop
      python3 worker.py --machine my-laptop --relay ws://127.0.0.1:8788
Env:  HARNESS_WS (default ws://127.0.0.1:8787), HARNESS_TOKEN (auto-discovered).
"""
import argparse
import base64
import hmac
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path
from urllib.parse import quote

import buildinfo
import fleet_ws
import projkey
import sysstats

HERE = Path(__file__).resolve().parent


def ts():
    """Log-line timestamp. The passkey-storm forensics died on an undatable log —
    every worker print carries this so the next incident can be correlated with
    the client's console breadcrumbs and the relay journal."""
    return time.strftime("%m-%d %H:%M:%S")

# How often to sample + push CPU/RAM/disk/GPU to the relay for the roster cards.
SYSSTATS_INTERVAL = float(os.environ.get("FLEET_SYSSTATS_INTERVAL", "10"))

# Relay-link read timeout. The relay pings every 20s and reaps a worker after
# ~60s of silence; we set our own recv timeout just above that so a half-open
# link (relay restart, NAT/Wi-Fi drop, sleep) breaks cleanly and reconnects
# instead of blocking forever in recv(). Must stay > the relay's ping interval.
RELAY_READ_TIMEOUT = float(os.environ.get("FLEET_RELAY_READ_TIMEOUT", "70"))

# Self-update: the box's checkout auto-pulls (the harness's auto_update_loop),
# but nothing restarted the worker process — so worker fixes shipped in git and
# then ran nowhere, with every box executing stale code until a human bounced
# the daemon (the 2026-07 passkey storms were fixed in-repo days before the
# stale workers stopped inflicting them). Watch our own import surface and exec
# a fresh copy when it changes on disk: wait for a lull (no attached viewer),
# force after RESTART_MAX_WAIT so a busy box still converges. Resume material
# is persisted, so viewers re-attach with a silent resume — no passkey owed.
# Opt out (e.g. while live-editing a worker) with FLEET_SELF_RESTART=0.
RESTART_POLL = 60.0
RESTART_SETTLE = 90.0     # change must sit still this long first (mid-pull guard)
RESTART_MAX_WAIT = 1800.0  # viewer-attached ceiling: restart anyway after 30 min
RESTART_WATCH = buildinfo.WATCH   # + buildinfo.py itself; one list, shared with shipcheck
SELF_RESTART = os.environ.get("FLEET_SELF_RESTART", "1") != "0"

# Harness watchdog. The harness's graceful self-restart exits 0 and trusts
# launchd/systemd KeepAlive to respawn it. On 2026-09-05 clawd-heart's launchd
# didn't: the box sat with no harness for 40 min, every viewer's terminal
# blank, until a manual `launchctl kickstart`. The worker keeps a standing
# stats link to the harness, so it is the one process on the box that KNOWS
# the harness is gone. After HARNESS_KICK_AFTER seconds of continuous failure
# it issues the platform's plain START (kickstart without -k / systemctl
# start): a no-op when the harness is actually running, never a kill — a kill
# mid-keystroke is the 08-09 incident. Re-tries every HARNESS_KICK_EVERY while
# still down. FLEET_HARNESS_KICK=0 opts a box out; FLEET_HARNESS_SERVICE
# overrides the launchd label / systemd unit.
HARNESS_KICK = os.environ.get("FLEET_HARNESS_KICK", "1") != "0"
HARNESS_KICK_AFTER = float(os.environ.get("FLEET_HARNESS_KICK_AFTER", "90"))
HARNESS_KICK_EVERY = float(os.environ.get("FLEET_HARNESS_KICK_EVERY", "300"))
HARNESS_SERVICE = os.environ.get("FLEET_HARNESS_SERVICE", "")


def harness_start_cmd(service="", platform=None):
    """The platform's plain-start command for the harness service, or None on a
    platform we don't know how to start it on. Start, never restart/kill."""
    platform = platform or sys.platform
    if platform == "darwin":
        return ["launchctl", "kickstart",
                f"gui/{os.getuid()}/{service or 'com.clawd.harness'}"]
    if platform.startswith("linux"):
        return ["systemctl", "--user", "start", service or "clawd-harness.service"]
    return None


def _read_env_file():
    """KEY=VALUE lines from fleet.env (gitignored) as a dict; {} if absent."""
    try:
        text = (HERE / "fleet.env").read_text()
    except OSError:
        return {}
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        if key:
            out[key] = val.strip().strip('"').strip("'")
    return out


def _load_env_file():
    """Load fleet.env into the env *before* the config below reads it — the same
    pattern as the harness's .clawd-harness.env. A launchd/systemd daemon doesn't
    inherit your shell env, so this is how the secret (FLEET_WORKER_TOKEN) plus
    FLEET_RELAY / HARNESS_WS / FLEET_MACHINE reach both a manual run and the
    daemon, keeping the token out of the plist. Real environment vars always win
    (setdefault) — see _reexec_if_stale_env for the one case where "real" wasn't."""
    for key, val in _read_env_file().items():
        os.environ.setdefault(key, val)


_CLEAN_MARK = "FLEET_CLEAN_REEXEC"


def _reexec_if_stale_env():
    """Heal the stale-exec bake-in ONCE, without an operator. A pre-2026-09-09
    worker's self-restart exec'd its child with its own os.environ — i.e. the
    fleet.env values of ITS first boot arrived here as real environment vars,
    which setdefault would let beat the file the operator has since edited
    (clawd-head and clawd-leftclaw were on the new code and still enforcing
    FLEET_E2E_MAX_TTL=86400 from a Sep-2 env). If any key fleet.env defines is
    already in our env with a DIFFERENT value, re-exec with those keys stripped so
    the file wins. A unit that EnvironmentFile=s the same fleet.env has equal
    values and is untouched; a shell override of a key the file does not define
    is untouched. One hop, ever (_CLEAN_MARK). (The passkey cadence itself is
    no longer configurable this way at all — see _pin_cadence.)"""
    if os.environ.get(_CLEAN_MARK) or os.environ.get("FLEET_SELF_RESTART", "1") == "0":
        return
    stale = {k: v for k, v in _read_env_file().items()
             if k in os.environ and os.environ[k] != v}
    if not stale:
        return
    print(f"{time.strftime('%m-%d %H:%M:%S')} [worker] env disagrees with fleet.env for "
          f"{', '.join(sorted(stale))} — stale exec bake-in; re-exec'ing clean so the file wins",
          flush=True)
    env = {k: v for k, v in os.environ.items() if k not in stale}
    env[_CLEAN_MARK] = "1"
    os.execve(sys.executable, [sys.executable] + sys.argv, env)


# Snapshot the REAL environment (what launchd/systemd handed us) BEFORE fleet.env is
# layered in, so a self-restart (execve in update_watch_loop) gives the child that
# same env and the child re-reads fleet.env fresh. Without this, setdefault above
# meant a value fleet.env loaded at first boot rode along in os.environ across every
# execv forever: the 2026-09-05 24h→7d passkey cadence change (fleet.env + e2e.py)
# was a silent no-op on clawd-heart for four days — the worker "restarted to pick
# up new code" twice and kept FLEET_E2E_MAX_TTL=86400 both times (HISTORY 09-09).
_reexec_if_stale_env()
_BOOT_ENV = {k: v for k, v in os.environ.items() if k != _CLEAN_MARK}
_load_env_file()


def _pin_cadence():
    """The passkey cadence is ONE fleet-wide number, checked in (buildinfo.CADENCE,
    pinned to relay/e2e/index.html by test_passkey_ttl.py). It is NOT per-box
    config: on 2026-09-09 every box except this one still had an old
    `FLEET_E2E_MAX_TTL=86400` line in its gitignored fleet.env — a fifth,
    invisible copy of the number that beat the code default and kept Austin on
    daily Face IDs four days after the 7-day commit, with no ssh to fix it.
    Override attempts (file or env) are logged and ignored; e2e.py reads the env
    at import, so this runs BEFORE that import."""
    want = str(buildinfo.CADENCE)
    have = os.environ.get("FLEET_E2E_MAX_TTL")
    if have is not None and have != want:
        print(f"{time.strftime('%m-%d %H:%M:%S')} [worker] FLEET_E2E_MAX_TTL={have} in "
              f"fleet.env/env IGNORED — the passkey cadence is fleet-wide "
              f"(buildinfo.CADENCE={want}); delete that line", flush=True)
    os.environ["FLEET_E2E_MAX_TTL"] = want


_pin_cadence()


def _build_info():
    """What THIS process runs: hash of the watched code files as loaded from disk
    now, plus the E2E TTLs as resolved by this process (env + fleet.env + default).
    Reported to the relay in every stats frame; tools/shipcheck.py compares it to
    HEAD. Computed once — it describes the running process, not the disk later."""
    info = {"code": buildinfo.code_hash(lambda n: (HERE / n).read_bytes()),
            "started": int(time.time())}
    try:
        import e2e as _e2e
        info["ttl"], info["idle"] = _e2e.MAX_TTL, _e2e.IDLE_TTL
    except Exception:
        info["ttl"] = info["idle"] = None   # no cryptography → no E2E on this box
    return info


BUILD = _build_info()

# The `exec` shell handler is a diagnostic, not part of the product (the harness
# proxy is). It's the most direct RCE primitive, so it's OFF unless explicitly
# enabled — even a leaked mobile token then can't get a raw remote shell.
ALLOW_EXEC = os.environ.get("FLEET_ALLOW_EXEC", "").lower() in ("1", "true", "yes")

# (The 2026-08-30 skills sync — library → ~/.claude/skills on every box — was
# REMOVED the same day: the library is deliberately decoupled from machines.
# Skills are pasted into sessions by the 📚 picker, straight from the relay
# store; nothing installs anywhere. One-shot below cleans up what it wrote.)


def _skills_sync_cleanup(home=None):
    """Remove what the short-lived sync installed: the managed skills named in
    ~/.clawd-fleet.skills.json (files it tracked, nothing else) + the state
    file itself. No-op when the state file is absent (i.e. everywhere, soon)."""
    home = home or Path.home()
    state_file = home / ".clawd-fleet.skills.json"
    try:
        state = json.loads(state_file.read_text()).get("managed") or {}
    except Exception:
        return
    roots = [home / ".claude" / "skills"]
    try:
        for acc in sorted((home / ".clawd-accounts").iterdir()):
            sk = acc / "skills"
            if sk.is_dir() and not sk.is_symlink():
                roots.append(sk)
    except OSError:
        pass
    for name, meta in state.items():
        for root in roots:
            for p in (meta or {}).get("files") or []:
                try:
                    (root / name / p).unlink(missing_ok=True)
                except OSError:
                    pass
            d = root / name
            if d.is_dir():
                for sub in sorted((x for x in d.rglob("*") if x.is_dir()),
                                  reverse=True):
                    try:
                        sub.rmdir()
                    except OSError:
                        pass
                try:
                    d.rmdir()
                except OSError:
                    pass   # user files inside — leave it
    try:
        state_file.unlink(missing_ok=True)
        print(f"{ts()} [skills] cleaned up the retired skills sync "
              f"({', '.join(state)})", flush=True)
    except OSError:
        pass

# End-to-end channel (fleet-e2e/1). The worker independently verifies a
# channel-bound passkey and encrypts ALL harness traffic, so a compromised relay
# can neither drive this machine nor read its sessions. See docs/fleet/E2E-PROTOCOL.md.
# Needs pyca/cryptography (worker only); the box's diagnostic worker may lack it,
# so the import is optional — without it, E2E is unavailable (proxy refused if
# required, but ping/diagnostics still work).
E2E_REQUIRE = os.environ.get("FLEET_E2E_REQUIRE", "1").lower() not in ("0", "false", "no")
# Opt-in trusted control: when set, this worker accepts plaintext harness frames
# from the relay's reserved controller ident (the box-resident PM brain) even
# while E2E is required for mobiles. Server-to-server trust; off by default.
CTL_IDENT = "__ctl__"
CTL_ALLOW = os.environ.get("FLEET_CTL_ALLOW", "").lower() in ("1", "true", "yes")
RP_ID = os.environ.get("FLEET_RP_ID", "h.atg.link")
ORIGIN = os.environ.get("FLEET_ORIGIN", "https://" + RP_ID)
PASSKEYS_FILE = Path(os.environ.get("FLEET_PASSKEY_FILE") or (HERE / ".clawd-fleet.passkeys.json"))
WORKER_ID_FILE = HERE / ".fleet.worker_id.json"
# E2E resume material (resume_id -> {master, hard}) persisted to disk so a worker
# RESTART/crash doesn't wipe it — otherwise every reconnect after a restart forces a
# fresh full passkey, and when that churns the channel dies (can't render/send/close).
# Same on-disk-secret posture as WORKER_ID_FILE above; bounded by each entry's 7-day hard
# deadline. Gitignored.
RESUME_FILE = HERE / ".fleet.e2e_resume.json"
# Shared fleet VAPID keypair for Web Push notifications (same file the relay
# reads for the public half). This worker signs + sends the bodyless "a session
# needs you" tickle straight to the phone's push service. Guarded import: no
# cryptography → no push, worker otherwise unaffected.
VAPID_FILE = Path(os.environ.get("FLEET_VAPID_FILE") or (HERE / ".clawd-fleet.vapid.json"))
NOTIFY_THROTTLE = 8.0   # seconds; collapse a session's notification bursts
LOGIN_WARN_SECS = 3 * 86400   # ring once a day while a login's refresh horizon is this close
try:
    import webpush as webpushmod
    HAVE_WEBPUSH = webpushmod.HAVE_CRYPTO
except Exception:
    webpushmod = None
    HAVE_WEBPUSH = False
try:
    import e2e as e2emod
    import webauthn
    HAVE_E2E = True
except Exception as _e2e_err:        # cryptography missing → diagnostics-only worker
    e2emod = None
    HAVE_E2E = False


def _load_passkeys():
    try:
        return json.loads(PASSKEYS_FILE.read_text())
    except Exception:
        return []


def _save_passkeys(creds):
    tmp = str(PASSKEYS_FILE) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(creds, f)
    os.replace(tmp, PASSKEYS_FILE)


def make_passkey_verifier():
    """A WorkerHandshake verify callback: validates a channel-bound assertion
    against an enrolled credential, requires user-verification (biometric/PIN)
    unless the credential is enrolled with ``"uv": false`` (a touch-only security
    key — e.g. a PIN-less YubiKey; deleting its entry from the passkeys file revokes
    it), and enforces sign-count monotonicity. Returns truthy on success."""
    lock = threading.Lock()

    def verify(assertion, challenge_bytes):
        with lock:
            creds = _load_passkeys()
            cred = next((c for c in creds if c.get("id") == assertion.get("credentialId")), None)
            if not cred:
                return False
            pubkey = (int(cred["x"], 16), int(cred["y"], 16))
            ok, _reason = webauthn.verify_assertion(
                pubkey, assertion.get("clientDataJSON", ""),
                assertion.get("authenticatorData", ""), assertion.get("signature", ""),
                e2emod.b64u(challenge_bytes), RP_ID, ORIGIN,
                require_uv=bool(cred.get("uv", True)))
            if not ok:
                return False
            try:
                ad = e2emod.b64u_dec(assertion["authenticatorData"])
                new_count = int.from_bytes(ad[33:37], "big")
            except Exception:
                return False
            old = int(cred.get("sign_count", 0))
            if (new_count or old) and new_count <= old:   # 0/0 ok (Apple platform), else monotone
                return False
            cred["sign_count"] = new_count
            _save_passkeys(creds)
            return True

    return verify


def default_machine_id():
    # stable per-host id, persisted so reconnects keep the same identity
    f = HERE / ".clawd-fleet.machine"
    if f.exists():
        v = f.read_text().strip()
        if v:
            return v
    v = socket.gethostname().split(".")[0] or "worker"
    try:
        f.write_text(v)
    except OSError:
        pass
    return v


def default_harness_token():
    env = os.environ.get("HARNESS_TOKEN")
    if env:
        return env
    # the harness writes its token next to its own server.py; try the usual spots
    candidates = [
        HERE.parent / ".clawd-harness.token",            # monorepo: clawd-harness/fleet/worker.py
        HERE.parent.parent / ".clawd-harness.token",     # legacy: clawd-harness/projects/clawd-fleet
        Path.home() / "clawd-harness" / ".clawd-harness.token",
        HERE / ".clawd-harness.token",
    ]
    for c in candidates:
        try:
            if c.exists():
                v = c.read_text().strip()
                if v:
                    return v
        except OSError:
            pass
    return ""


class HarnessLink:
    """One client connection to the local harness, dedicated to a single remote
    viewer (mobile). Per-viewer because the harness subscribes a connection to at
    most one session at a time, so two phones watching two sessions need two
    connections (see WS-PROTOCOL.md). Forwards harness→relay; close() tears down."""

    def __init__(self, worker, mobile_id):
        self.worker = worker
        self.mobile_id = mobile_id
        self.sock = None
        self.rfile = None
        self.wfile = None
        self.lock = threading.Lock()
        self.dead = False

    def connect(self):
        url = (f"{self.worker.harness_ws}/ws?t={quote(self.worker.harness_token)}")
        self.sock, self.rfile, self.wfile = fleet_ws.client_connect(url)
        threading.Thread(target=self._reader, args=(self.rfile,), daemon=True).start()

    def _reader(self, rfile):
        try:
            while True:
                msg = fleet_ws.ws_read_message(rfile)
                if msg is None:
                    break
                kind, data = msg
                if kind == "close":
                    break
                if kind == "ping":
                    fleet_ws.ws_send(self.wfile, self.lock, data, opcode=0xA, mask=True)
                    continue
                if kind == "pong":
                    continue
                # The trusted controller (box brain) rides a plaintext path — no
                # E2E session — so its harness frames go back via `reply`, not the
                # encrypting `reply_enc`. It also doesn't render PTY, so skip binary.
                trusted = (self.mobile_id == CTL_IDENT)
                if kind == 0x2:  # binary PTY bytes → relay (sealed, tagged with this mobile)
                    if not trusted:
                        self.worker.send_pty_enc(self.mobile_id, data)
                    continue
                # text/JSON harness frame → wrap and route to the viewer verbatim
                try:
                    frame = json.loads(data.decode("utf-8"))
                except Exception:
                    continue
                if trusted:
                    self.worker.reply(self.mobile_id, frame)
                else:
                    self.worker.reply_enc(self.mobile_id, frame)
        finally:
            self.dead = True
            err = {"type": "error", "error": "harness link closed"}
            if self.mobile_id == CTL_IDENT:
                self.worker.reply(self.mobile_id, err)
            else:
                self.worker.reply_enc(self.mobile_id, err)
            self.close()

    def send_text(self, frame):
        if self.dead or not self.wfile:
            return
        try:
            fleet_ws.ws_send(self.wfile, self.lock, json.dumps(frame),
                             opcode=0x1, mask=True)  # clients MUST mask
        except Exception:
            self.close()   # a write on a mid-close link must not kill the caller

    def close(self):
        self.dead = True
        # shutdown() first: sock.close() alone does NOT release the fd while the
        # makefile() rfile/wfile still reference it (CPython defers the real close),
        # and the blocked reader thread would keep this harness connection alive
        # forever. That zombie-per-viewer leak once starved the harness of fds
        # (Errno 24 at launchd's 256 soft limit) and took the machine off the fleet.
        try:
            if self.sock:
                self.sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        for f in (self.rfile, self.wfile, self.sock):
            try:
                if f:
                    f.close()
            except Exception:
                pass


class Worker:
    def __init__(self, relay, token, machine, host, harness_ws, harness_token,
                 kind="machine"):
        self.relay = relay.rstrip("/")
        self.token = token
        self.machine = machine
        self.host = host
        # Node type advertised to the relay for the roster. "machine" = a normal
        # drivable harness host; "relay" = the hub box itself (shown as infra, not
        # opened). Purely a display hint — it doesn't change wire behavior.
        self.kind = kind
        self.harness_ws = harness_ws.rstrip("/")
        self.harness_token = harness_token
        self.wfile = None
        self.wlock = threading.Lock()
        self.links = {}            # mobile_id -> HarnessLink
        self.links_lock = threading.Lock()
        self._harness_down_since = None   # monotonic; set by the first failed stats poll
        self._harness_kicked_at = 0.0
        # Latest plaintext aggregate counts {projects,sessions,active} read from
        # the local harness and reported to the relay for the roster. None until
        # the first poll succeeds. Just three integers — never titles or content.
        self.stats = None
        self.harness_build = None
        # Web Push: subscriptions handed down by the relay (the phone's, opaque)
        # and per-session notify state for "needs you" detection + throttling.
        self.push_subs = []
        self._notify = {}          # cid -> {"last": ts, "waiting": bool}
        self._acct_notify = {}     # account name -> {"status": last seen, "warned": ts}
        self._sessions_meta = {}   # cid -> {"pid":..,"title":..} for deep-link payloads
        self._projects_meta = {}   # pid -> {"name":..,"repoUrl":..} → unified projectKey
        self.vapid = webpushmod.VapidKeys.load(str(VAPID_FILE)) if HAVE_WEBPUSH else None
        # Latest system stats {cpu,ram,disk,gpu} sampled locally (sysstats.collect).
        # None until the first sample; pushed to the relay on a steady timer since
        # — unlike the counts — these change every tick.
        self.sys = None
        # E2E state (per remote viewer)
        self.e2e_sessions = {}     # mobile_id -> e2e.Session (open channel)
        self.e2e_hs = {}           # mobile_id -> e2e.WorkerHandshake (in progress)
        self.e2e_seen = set()      # used challenges — cross-handshake replay defense
        self.e2e_resume = self._load_e2e_resume()   # resume_id -> {master, hard}; survives restart (disk)
        # Completed-handshake replies, keyed by the (single-use) WebAuthn challenge.
        # iOS drops the socket while the Face ID sheet is up, so our e2e.done can be
        # sent to a mobile id that no longer exists; the client re-sends its
        # ClientAuth from its NEW id and we answer from this cache instead of
        # failing with "no handshake" and burning a second Face ID.
        self.e2e_done_cache = {}   # challenge (b64u) -> {done, sess, exp}
        self.e2e_lock = threading.Lock()
        self.identity = None
        self.passkey_verify = None
        if HAVE_E2E:
            try:
                self.identity = e2emod.load_or_create_identity(str(WORKER_ID_FILE))
                self.passkey_verify = make_passkey_verifier()
                fp = e2emod.fingerprint(e2emod.pub_raw(self.identity.public_key()))
                n = len(_load_passkeys())
                print(f"{ts()} [worker {machine}] E2E identity {fp} · {n} passkey(s) enrolled", flush=True)
                if n == 0 and E2E_REQUIRE:
                    print(f"{ts()} [worker {machine}] ⚠ no passkeys enrolled — the harness "
                          f"proxy will refuse every viewer until one is propagated "
                          f"(see docs/fleet/DEPLOY.md)", flush=True)
            except Exception as e:
                print(f"{ts()} [worker {machine}] E2E init failed: {e}", flush=True)
                self.identity = None
        # Fail-closed startup banners: make a missing/disabled E2E impossible to miss.
        if not E2E_REQUIRE:
            print(f"{ts()} [worker {machine}] ⚠⚠ FLEET_E2E_REQUIRE=0 — end-to-end encryption "
                  f"is OFF; the relay can read and inject harness traffic. Use only "
                  f"for local transport smokes, NEVER in production.", flush=True)
        elif not (HAVE_E2E and self.identity):
            print(f"{ts()} [worker {machine}] ⚠ E2E required but unavailable "
                  f"({'cryptography missing' if not HAVE_E2E else 'identity init failed'}) "
                  f"— the harness proxy is disabled (diagnostics still work).", flush=True)
        if self.vapid and self.vapid.can_send:
            print(f"{ts()} [worker {machine}] Web Push enabled (VAPID loaded) — will ring "
                  f"the phone when a session needs you", flush=True)
        else:
            why = "no cryptography" if not HAVE_WEBPUSH else f"no/invalid {VAPID_FILE.name}"
            print(f"{ts()} [worker {machine}] Web Push off ({why}) — notifications disabled",
                  flush=True)

    # ── Web Push: ring the phone when a session needs the user ───────────────
    def cache_push_subs(self, subs, replace=False):
        """Merge subscriptions pushed down by the relay (dedupe by endpoint)."""
        by_ep = {} if replace else {s.get("endpoint"): s for s in self.push_subs}
        for s in subs:
            if s.get("endpoint"):
                by_ep[s["endpoint"]] = s
        self.push_subs = list(by_ep.values())

    def maybe_notify(self, frame):
        """Inspect a broadcast harness `hook` frame and ring the phone ONLY when the
        session blocks on the user (waiting=true — a permission prompt, plan
        approval, or an AskUserQuestion). Deliberately NOT on routine turn-completion
        (Stop), which floods the session you're actively chatting in. Fires once per
        block (the false→true transition); per-session throttle collapses bursts:
        a block inside NOTIFY_THROTTLE of the last alert rings late, when the
        throttle ends, if the session is still blocked then — never dropped."""
        if not self.push_subs or not (self.vapid and self.vapid.can_send):
            return
        cid = frame.get("cid")
        waiting = bool(frame.get("waiting"))
        st = self._notify.setdefault(cid, {"last": 0.0, "waiting": False})
        fire = waiting and not st["waiting"]    # only the moment it becomes blocked
        st["waiting"] = waiting
        if not fire:
            return
        now = time.time()
        wait = NOTIFY_THROTTLE - (now - st["last"])
        if wait > 0:
            if not st.get("late"):       # one late alert per session at a time
                st["late"] = True
                t = threading.Timer(wait, self._notify_late, args=(cid,))
                t.daemon = True
                t.start()
            return
        st["last"] = now
        payload = self._push_payload(cid)
        threading.Thread(target=self._send_push_all, args=(payload,), daemon=True).start()

    def _notify_late(self, cid):
        """The throttle ended for an alert maybe_notify held back: send it now,
        unless the session stopped waiting in the meantime."""
        try:
            st = self._notify.get(cid)
            if not st:
                return
            st["late"] = False
            if not st["waiting"]:
                return
            st["last"] = time.time()
            self._send_push_all(self._push_payload(cid))
        except Exception as e:
            print(f"{ts()} [worker {self.machine}] late notify failed: {e}", flush=True)

    def maybe_notify_accounts(self, frame):
        """Ring the phone when a subscription LOGIN needs a hand (2026-09-06:
        a refresh-token family dies ~30 days after each sign-in; the harness
        moves the sessions off it by itself, but the login stays dead until
        a human signs in again — and nobody reads the 🧠 page in time).
        Two pings, both from the harness's own `accounts` broadcast:
          * the moment a login flips ready → needs-login (once per flip;
            a login already dead when this worker boots is NOT re-pinged —
            the daily warning below covers the run-up, and a worker restart
            must never re-fire every old alert);
          * once a day while a ready login's refresh horizon
            (`loginExpiresAt`) is inside LOGIN_WARN_SECS."""
        if not self.push_subs or not (self.vapid and self.vapid.can_send):
            return
        now = time.time()
        for a in frame.get("accounts") or []:
            name = a.get("name")
            if not name:
                continue
            st = self._acct_notify.setdefault(name, {"status": None, "warned": 0.0})
            status = a.get("status")
            prev, st["status"] = st["status"], status
            who = a.get("orgName") or a.get("email") or name
            title = body = None
            if status == "needs-login":
                if prev is not None and prev != "needs-login":
                    title = f"sign in again: {who}"
                    body = ((a.get("error") or "this login stopped working")
                            + " — its sessions were moved; open 🧠 to sign in")
            elif status == "ready":
                exp = a.get("loginExpiresAt")
                left = (exp - now) if isinstance(exp, (int, float)) else None
                if left is not None and 0 < left < LOGIN_WARN_SECS \
                        and now - st["warned"] > 86400:
                    st["warned"] = now
                    days = int(left // 86400)
                    when = f"{days} day{'s' if days != 1 else ''}" if days \
                        else f"{int(left // 3600)} h"
                    title = f"login expires in {when}: {who}"
                    body = "sign in again from the 🧠 page before it dies"
            if not title:
                continue
            m = quote(self.machine, safe="")
            payload = json.dumps({"title": f"{self.machine} · {title}", "body": body,
                                  "url": f"/#/m/{m}",
                                  "tag": f"{self.machine}:login:{name}"}).encode("utf-8")
            threading.Thread(target=self._send_push_all, args=(payload,),
                             daemon=True).start()

    @staticmethod
    def _norm_repo(url):
        """index.html normRepo(), via the shared fleet/projkey.py (one copy for
        the worker's push deep links and the relay's iron resolution)."""
        return projkey.norm_repo(url)

    def _project_key(self, pid):
        """The unified projectKey the fleet UI routes on: local (private
        folder) projects are machine-qualified `local:<machine>:<path>`, else
        normalized repo, else name:<name> (mirror of index.html projectKey())."""
        return projkey.project_key(self.machine, self._projects_meta.get(pid) or {})

    def _push_payload(self, cid):
        """Build the encrypted-push body: a friendly title + a deep link to the
        session so tapping the notification jumps straight to it. The fleet UI
        routes on `#/p/<urlencoded projectKey>/s/<cid>` and resolves the machine
        from the cid itself, so that's the form we emit (NOT a machine-prefixed
        path — parseHash doesn't understand those)."""
        meta = self._sessions_meta.get(cid) or {}
        title = meta.get("title") or "a session"
        pid = meta.get("pid")
        key = self._project_key(pid) if pid else ""
        # Body = what it's actually waiting on. blocked_on may not be written yet at
        # the instant it blocks (LLM lag) → fall back to the live digest, then a
        # generic line; the in-app needs-you bar shows the precise ask a moment later.
        body = ((meta.get("blocked_on") or "").strip()
                or (meta.get("digest") or "").strip() or "needs you")
        # Machine-prefixed so the deep link lands on THIS host even when the same
        # project exists on several machines (parseHash understands #/m/<machine>/…).
        m = quote(self.machine, safe="")
        url = f"/#/m/{m}/p/{quote(key, safe='')}/s/{cid}" if key else f"/#/m/{m}"
        # tag = the session, so repeated pings from the SAME session collapse into
        # one banner but DIFFERENT sessions show side by side (a shared tag made a
        # second session's notif overwrite the first).
        return json.dumps({"title": f"{self.machine} · {title}", "body": body,
                           "url": url, "tag": f"{self.machine}:{cid}"}).encode("utf-8")

    def _send_push_all(self, payload=None):
        """Send the (encrypted, deep-linking) push to every subscription; prune any
        the push service reports permanently gone (404/410). A crypto hiccup inside
        send() degrades to a bodyless tickle rather than dropping the alert."""
        dead = []
        for sub in list(self.push_subs):
            code = self.vapid.send(sub, payload)
            if code in (404, 410):
                dead.append(sub.get("endpoint"))
        if dead:
            self.push_subs = [s for s in self.push_subs
                              if s.get("endpoint") not in dead]

    # ── outbound frames to the relay ─────────────────────────────────────────
    def reply(self, to, msg):
        if not self.wfile:
            return
        try:
            fleet_ws.ws_send(self.wfile, self.wlock,
                             json.dumps({"type": "reply", "to": to, "msg": msg}),
                             opcode=0x1, mask=True)  # clients MUST mask
        except Exception:
            pass

    def send_relay(self, obj):
        """Send a top-level JSON frame to the relay (not wrapped for a mobile)."""
        if not self.wfile:
            return
        try:
            fleet_ws.ws_send(self.wfile, self.wlock, json.dumps(obj),
                             opcode=0x1, mask=True)
        except Exception:
            pass

    def report_stats(self):
        """Push the latest aggregate counts + system stats to the relay (no-op
        until something's been sampled, or if the relay link is down — the next
        poll change, the sysstats tick, or the reconnect re-send in serve_once,
        will catch it up). Always sends a *combined* snapshot (counts default to
        zeros if not yet polled) so the relay can overwrite wholesale."""
        # A relay-kind node has no harness and never polls, but it still has a
        # BUILD to report (shipcheck's fleet leg lists it as "no build" otherwise);
        # the UI draws no stats line for a relay card, so zeros are harmless.
        if self.stats is None and self.sys is None and self.kind != "relay":
            return
        payload = dict(self.stats or {"projects": 0, "sessions": 0, "active": 0},
                       type="stats")
        if self.sys is not None:
            payload["sys"] = self.sys
        payload["build"] = dict(BUILD, chan=self._chan_summary())   # what this process runs + when it next prompts
        payload["harnessBuild"] = self.harness_build
        self.send_relay(payload)

    def _chan_summary(self):
        """{n, next, last}: live resume entries (one per viewer-channel) and the
        earliest / latest hard deadline — i.e. when this box next owes a passkey
        and when the newest channel lapses. Timestamps only, never material.
        Lets shipcheck's fleet table answer "when will it prompt me again" per
        box instead of guessing (Austin, 09-10: "I'm still doing passkeys now and
        then" — the day-old 24h channels lapsing one by one)."""
        with self.e2e_lock:
            hards = [int(e["hard"]) for e in self.e2e_resume.values() if e["hard"] > time.time()]
        return {"n": len(hards), "next": min(hards) if hards else None, "last": max(hards) if hards else None}

    def sysstats_loop(self):
        """Sample CPU/RAM/disk/GPU on a steady timer and push to the relay. Separate
        from stats_loop (which only fires on a count *change*) because these metrics
        move every tick — the roster wants a live read, not an edge-triggered one."""
        while True:
            try:
                self.sys = sysstats.collect()
                self.report_stats()
            except Exception as e:
                print(f"{ts()} [worker {self.machine}] sysstats error: {e}", flush=True)
            time.sleep(SYSSTATS_INTERVAL)

    def harness_http(self):
        base = self.harness_ws
        if base.startswith("wss://"):
            return "https://" + base[len("wss://"):]
        if base.startswith("ws://"):
            return "http://" + base[len("ws://"):]
        return base

    def handle_upload(self, frame):
        # An image bytes blob (base64) the relay forwarded on a mobile's behalf.
        # POST it to the LOCAL harness /upload (same as a browser would) and send
        # the resulting {path,name} back; the path is local to this machine, which
        # is exactly where this session's claude will Read it.
        #
        # Gate: the upload bridge rides plaintext through the relay (it's an HTTP
        # POST, not an E2E record), so a malicious relay could otherwise write
        # arbitrary bytes to this machine's uploads dir at will (disk-fill DoS).
        # On an E2E-required worker, only honor it while at least one viewer holds
        # a live E2E session — i.e. a real, passkey-authenticated human is present.
        # (Residual: the bytes themselves still transit the relay un-E2E'd; routing
        # uploads through the channel is the proper fix — see E2E-PROTOCOL §6.)
        if E2E_REQUIRE:
            with self.e2e_lock:
                live = any(not s.expired() for s in self.e2e_sessions.values())
            if not live:
                return self.send_relay({"type": "uploadResult", "id": frame.get("id"),
                                        "ok": False, "error": "no authenticated session"})
        threading.Thread(target=self._do_upload, args=(frame,), daemon=True).start()

    def _do_upload(self, frame):
        uid = frame.get("id")
        out = {"type": "uploadResult", "id": uid, "ok": False}
        try:
            raw = base64.b64decode(frame.get("data") or "")
            ctype = frame.get("ctype") or "application/octet-stream"
            url = f"{self.harness_http()}/upload?t={quote(self.harness_token)}"
            req = urllib.request.Request(url, data=raw, method="POST",
                                         headers={"Content-Type": ctype})
            with urllib.request.urlopen(req, timeout=30) as r:
                j = json.loads(r.read().decode("utf-8"))
            out.update(ok=True, path=j.get("path"), name=j.get("name"))
        except Exception as e:
            out["error"] = str(e)
        self.send_relay(out)

    def send_pty(self, mobile_id, payload):
        """Binary PTY bytes to the relay, length-prefixed with the target mobile."""
        if not self.wfile:
            return
        mid = mobile_id.encode("ascii", "replace")
        try:
            fleet_ws.ws_send(self.wfile, self.wlock,
                             bytes([len(mid)]) + mid + payload,
                             opcode=0x2, mask=True)
        except Exception:
            pass

    # ── E2E channel (per remote viewer) ──────────────────────────────────────
    def _load_e2e_resume(self):
        """Load persisted resume material on boot, dropping anything past its 7-day hard
        deadline. Lets a worker restart/crash resume silently instead of re-prompting."""
        try:
            raw = json.loads(RESUME_FILE.read_text())
        except Exception:
            return {}
        now = time.time()
        out = {}
        for rid, ent in (raw or {}).items():
            try:
                hard = float(ent["hard"])
                if hard > now:
                    out[rid] = {"master": bytes.fromhex(ent["master"]), "hard": hard}
            except Exception:
                continue
        if out:
            print(f"{ts()} [worker {self.machine}] loaded {len(out)} persisted e2e resume entr"
                  f"{'y' if len(out)==1 else 'ies'}", flush=True)
        return out

    def _persist_resume(self):
        """Write resume material to disk (atomic). Snapshots under the lock, writes
        outside it — callers may hold e2e_lock (threading.Lock is not re-entrant)."""
        with self.e2e_lock:
            now = time.time()
            data = {rid: {"master": ent["master"].hex(), "hard": ent["hard"]}
                    for rid, ent in self.e2e_resume.items() if ent["hard"] > now}
        try:
            tmp = RESUME_FILE.with_suffix(".json.tmp")
            # key material — CREATED owner-only (no umask window), like the identity file
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(json.dumps(data))
            os.chmod(tmp, 0o600)   # belt-and-braces if a stale tmp survived a crash
            os.replace(str(tmp), str(RESUME_FILE))
        except Exception as e:
            print(f"{ts()} [worker {self.machine}] e2e resume save failed: {e}", flush=True)

    @staticmethod
    def _assertion_challenge(msg):
        """The b64u challenge the authenticator actually signed, from the
        ClientAuth's clientDataJSON. '' if absent/malformed."""
        try:
            cdj = json.loads(e2emod.b64u_dec(msg["assertion"]["clientDataJSON"]))
            return cdj.get("challenge") or ""
        except Exception:
            return ""

    def _e2e_hello(self, frm, msg):
        if not (HAVE_E2E and self.identity):
            return self.reply(frm, {"t": "e2e.err", "error": "e2e unavailable"})
        try:
            hs = e2emod.WorkerHandshake(self.identity, self.machine,
                                        self.passkey_verify, self.e2e_seen)
            sh = hs.server_hello(msg)
        except Exception as e:
            print(f"{ts()} [worker {self.machine}] E2E hello failed for {frm}: {e}", flush=True)
            return self.reply(frm, {"t": "e2e.err", "error": "hello"})
        hs.created = time.time()
        hs.origin_frm = frm   # routing origin, for the flap log line only — never identity
        with self.e2e_lock:
            # prune handshakes abandoned mid-flight (their mobile flapped away / gave up)
            now = time.time()
            stale = [k for k, h in self.e2e_hs.items()
                     if now - getattr(h, "created", 0) > 300]
            for k in stale:
                self.e2e_hs.pop(k, None)
            if any(getattr(h, "origin_frm", None) == frm for h in self.e2e_hs.values()):
                # Overlapping attempts from one client (the confirm-livelock's seed).
                # Harmless now — challenge keying below lets BOTH complete — but worth
                # a line: the client is retrying while an attempt is still in flight.
                print(f"{ts()} [worker {self.machine}] E2E overlap: {frm} started a second "
                      f"handshake while one is in flight (both kept)", flush=True)
            # Keyed by the channel-bound WebAuthn challenge, NOT the mobile id: a
            # ClientAuth then always completes the exact handshake its assertion is
            # signed over. Keying by mobile id was the confirm-livelock — a second
            # same-id hello silently clobbered the first, so every paid passkey landed
            # on the wrong instance and died on `confirm` (11× in a row, 2026-07-04).
            # Bounded: pruned at 5 min above, hard-capped here (evict oldest).
            if len(self.e2e_hs) >= 64:
                oldest = min(self.e2e_hs, key=lambda k: getattr(self.e2e_hs[k], "created", 0))
                self.e2e_hs.pop(oldest, None)
            self.e2e_hs[e2emod.b64u(hs.keys["webauthn_challenge"])] = hs
        self.reply(frm, dict(sh, t="e2e.shello"))

    def _e2e_auth(self, frm, msg):
        chal = self._assertion_challenge(msg)
        cached = None
        with self.e2e_lock:
            # The store is keyed by the channel-bound WebAuthn challenge, so this
            # lookup IS the identity check: the assertion is signed over exactly one
            # handshake's transcript and completes exactly that one. Which mobile id
            # carries it is irrelevant (relay routing, never a security property) —
            # this is what makes both the iOS mid-Face-ID socket flap (new id, old
            # handshake) and overlapping same-id attempts (the confirm livelock)
            # non-events: every paid passkey lands on the handshake it belongs to.
            hs = self.e2e_hs.pop(chal, None) if chal else None
            if hs is None and chal:
                # Duplicate ClientAuth: we already finished this handshake but our
                # e2e.done went to a mobile id that died mid-flap. Only the EXACT
                # original frame re-triggers: the challenge alone is public (the
                # relay routed the original clientDataJSON in plaintext), so we
                # also require the frame's cf_m to match byte-for-byte before any
                # state is touched — a fabricated challenge-only frame is refused.
                ent = self.e2e_done_cache.get(chal)
                if (ent and ent["exp"] > time.time()
                        and hmac.compare_digest(ent.get("cf_m") or "", msg.get("cf_m") or "")):
                    self.e2e_sessions[frm] = ent["sess"]
                    cached = ent["done"]
        if hs is None:
            if cached is not None:
                print(f"{ts()} [worker {self.machine}] E2E done re-sent to {frm} "
                      f"(reply to the pre-flap id was lost)", flush=True)
                return self.reply(frm, dict(cached, t="e2e.done"))
            # `for` names the attempt this error belongs to (the signed challenge)
            # so the client can drop a replaced attempt's zombie error instead of
            # letting it kill the live channel's silent resume (a paid passkey).
            return self.reply(frm, {"t": "e2e.err", "error": "no handshake", "for": chal})
        if getattr(hs, "origin_frm", frm) != frm:
            print(f"{ts()} [worker {self.machine}] E2E auth from {frm} completes "
                  f"handshake started as {hs.origin_frm} (socket flap mid-passkey)", flush=True)
        try:
            done, sess = hs.finish(msg)
        except Exception as e:
            # Challenge keying means a found handshake always matches its assertion's
            # transcript — a failure here is a bad passkey/replay/forgery, not the old
            # crossed-instance `confirm` (that one is structurally gone).
            print(f"{ts()} [worker {self.machine}] E2E auth failed for {frm}: {e}", flush=True)
            return self.reply(frm, {"t": "e2e.err", "error": "auth", "for": chal})
        with self.e2e_lock:
            self.e2e_sessions[frm] = sess
            self.e2e_resume[e2emod.b64u(hs.keys["resume_id"])] = {
                "master": hs.keys["resume_master"], "hard": sess.hard_deadline}
            if chal:
                now = time.time()
                self.e2e_done_cache[chal] = {"done": done, "sess": sess,
                                             "cf_m": msg.get("cf_m") or "", "exp": now + 180}
                for k in [k for k, v in self.e2e_done_cache.items() if v["exp"] <= now]:
                    self.e2e_done_cache.pop(k, None)
        self._persist_resume()   # survive a worker restart → silent resume, no fresh passkey
        print(f"{ts()} [worker {self.machine}] E2E channel open for {frm}", flush=True)
        self.reply(frm, dict(done, t="e2e.done"))

    def _e2e_resume(self, frm, msg):
        if not (HAVE_E2E and self.identity):
            return self.reply(frm, {"t": "e2e.err", "error": "e2e unavailable"})
        with self.e2e_lock:
            ent = self.e2e_resume.get(msg.get("id", ""))
            if ent and time.time() > ent["hard"]:
                self.e2e_resume.pop(msg.get("id", ""), None)
                ent = None
        if not ent:
            return self.reply(frm, {"t": "e2e.err", "error": "resume", "for": msg.get("id", "")})
        rn = os.urandom(32)
        sess = e2emod.Session(e2emod.resume_keys(ent["master"], rn), "worker")
        sess.hard_deadline = ent["hard"]   # resume never extends the hard ceiling
        with self.e2e_lock:
            self.e2e_sessions[frm] = sess
        print(f"{ts()} [worker {self.machine}] E2E channel resumed for {frm}", flush=True)
        self.reply(frm, {"t": "e2e.resumed", "rn": e2emod.b64u(rn),
                         "cf": e2emod.b64u(e2emod.resume_confirm(ent["master"], rn))})

    def _e2e_rec(self, frm, msg):
        sess = self.e2e_sessions.get(frm)
        if sess is None:
            return self.reply(frm, {"t": "e2e.err", "error": "no session"})
        try:
            # `msg.get("r") or ""` (not `.get("r","")`): a JSON-null value yields
            # None, which would crash b64u_dec(len(None)) and — if it escaped —
            # tear down the whole relay link. Coerce to "" so a bad record simply
            # fails the length check below as an E2EError we already drop.
            kind, payload = sess.open(e2emod.b64u_dec(msg.get("r") or ""))
        except e2emod.E2EError:
            if sess.expired():
                with self.e2e_lock:
                    self.e2e_sessions.pop(frm, None)
                self.drop_mobile(frm)
                self.reply(frm, {"t": "e2e.err", "error": self._expiry_word(sess)})
            return                                  # drop bad/replayed frame silently
        except Exception:
            return                                  # malformed record → drop, keep link up
        if kind == e2emod.KIND_JSON:
            try:
                frame = json.loads(payload.decode("utf-8"))
            except Exception:
                return
            link = self._link_for(frm)
            if link is not None:
                link.send_text(frame)

    @staticmethod
    def _expiry_word(sess):
        """An IDLE lapse is not a passkey event — resume stays valid until the hard
        deadline — so say "no session" (the page rebuilds silently off its stored
        material). Only a HARD lapse says "expired". Pages before 2026-09-24 burned
        their resume material on any "expired", which on a 10-min idle box cost a
        Face ID per pocketing (clawd-omen, Austin: "five times tonight")."""
        return "expired" if time.time() > sess.hard_deadline else "no session"

    def _expire(self, to):
        with self.e2e_lock:
            sess = self.e2e_sessions.pop(to, None)
        self.reply(to, {"t": "e2e.err", "error": self._expiry_word(sess) if sess else "expired"})
        self.drop_mobile(to)

    def reply_enc(self, to, frame):
        """A harness JSON frame back to the mobile, sealed with its channel."""
        sess = self.e2e_sessions.get(to)
        if sess is None:
            return None if E2E_REQUIRE else self.reply(to, frame)
        if sess.expired():
            return self._expire(to)
        try:
            rec = sess.seal(e2emod.KIND_JSON, json.dumps(frame).encode("utf-8"))
        except Exception:
            return
        self.reply(to, {"t": "e2e.rec", "r": e2emod.b64u(rec)})

    def send_pty_enc(self, to, payload):
        """Binary PTY bytes back to the mobile, sealed with its channel."""
        sess = self.e2e_sessions.get(to)
        if sess is None:
            return None if E2E_REQUIRE else self.send_pty(to, payload)
        if sess.expired():
            return self._expire(to)
        try:
            rec = sess.seal(e2emod.KIND_BIN, payload)
        except Exception:
            return
        self.send_pty(to, rec)

    # ── task handling ────────────────────────────────────────────────────────
    def handle_task(self, frm, msg):
        # E2E channel frames (handshake + encrypted records) come first.
        t = msg.get("t")
        if t == "e2e.hello":
            return self._e2e_hello(frm, msg)
        if t == "e2e.auth":
            return self._e2e_auth(frm, msg)
        if t == "e2e.resume":
            return self._e2e_resume(frm, msg)
        if t == "e2e.rec":
            return self._e2e_rec(frm, msg)
        # Harness-proxy path: a harness control frame (has a `type`). When E2E is
        # required, plaintext proxy frames are refused — everything must arrive
        # through the secure channel (decrypted in _e2e_rec). Fail closed.
        if "type" in msg:
            trusted = CTL_ALLOW and frm == CTL_IDENT      # the box-resident PM brain
            if E2E_REQUIRE and not trusted:
                self.reply(frm, {"t": "e2e.err", "error": "secure channel required"})
                return
            link = self._link_for(frm)
            if link is not None:
                link.send_text(msg)
            return
        # Prototype/diagnostic path (has a `kind`).
        kind = msg.get("kind")
        if kind == "ping":
            self.reply(frm, {"kind": "pong", "host": self.host,
                             "machine": self.machine, "ts": int(time.time())})
            return
        if kind == "exec":
            # exec is a raw, non-E2E RCE primitive reachable from any frame the
            # relay can forge — so it must NOT exist on a production (E2E-required)
            # worker, regardless of ALLOW_EXEC. Otherwise a compromised relay would
            # be one env-flag from a remote shell, breaking "relay compromise = DoS
            # only". It survives only for the local non-E2E diagnostic smokes.
            if E2E_REQUIRE:
                self.reply(frm, {"kind": "exit", "code": -1,
                                 "error": "exec refused (E2E-required worker)"})
                return
            if not ALLOW_EXEC:
                self.reply(frm, {"kind": "exit", "code": -1,
                                 "error": "exec disabled (set FLEET_ALLOW_EXEC=1)"})
                return
            cmd = (msg.get("cmd") or "").strip()
            if not cmd:
                self.reply(frm, {"kind": "exit", "code": -1, "error": "empty cmd"})
                return
            # run in a thread so one long task doesn't block the read loop
            threading.Thread(target=self._run, args=(frm, cmd), daemon=True).start()
            return
        self.reply(frm, {"kind": "error", "error": f"unknown kind: {kind}"})

    def _link_for(self, mobile_id):
        """Return this viewer's harness connection, opening it on first use.
        Returns None (and notifies the mobile) if the harness can't be reached."""
        with self.links_lock:
            link = self.links.get(mobile_id)
            if link and not link.dead:
                return link
            link = HarnessLink(self, mobile_id)
            try:
                link.connect()
            except Exception as e:
                err = {"type": "error", "error": f"no local harness: {e}"}
            else:
                self.links[mobile_id] = link
                return link
        # Sent like HarnessLink's own errors: sealed for a viewer (the page
        # drops plaintext on an open channel), plain for the PM. Outside
        # links_lock — reply_enc can expire the channel, and that takes the lock.
        if mobile_id == CTL_IDENT:
            self.reply(mobile_id, err)
        else:
            self.reply_enc(mobile_id, err)
        return None

    def drop_mobile(self, mobile_id):
        with self.links_lock:
            link = self.links.pop(mobile_id, None)
        with self.e2e_lock:
            self.e2e_sessions.pop(mobile_id, None)
            self.e2e_hs.pop(mobile_id, None)
        if link:
            link.close()

    def _drop_all_links(self):
        with self.links_lock:
            links = list(self.links.values())
            self.links.clear()
        for link in links:
            link.close()

    def _run(self, frm, cmd):
        try:
            proc = subprocess.Popen(cmd, shell=True, cwd=str(HERE),
                                    stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, bufsize=1)
        except Exception as e:
            self.reply(frm, {"kind": "exit", "code": -1, "error": str(e)})
            return
        for line in proc.stdout:
            self.reply(frm, {"kind": "output", "stream": "stdout", "data": line})
        proc.wait()
        self.reply(frm, {"kind": "exit", "code": proc.returncode})

    # ── roster stats (plaintext aggregate counts) ────────────────────────────
    def stats_loop(self):
        """Keep one standing harness connection open purely to count projects /
        sessions / active sessions, and report the three integers to the relay
        whenever they change. This is the ONLY harness path that isn't E2E — by
        design, because the relay folds these counts into the public roster. It
        carries no titles, prompts, or PTY bytes; just the load numbers so the
        machine list can show 'N projects · N sessions · N active' at a glance.
        Auto-reconnects with backoff if the harness is down or drops."""
        backoff = 1.0
        while True:
            try:
                self._poll_stats_once()
                backoff = 1.0
            except Exception as e:
                print(f"{ts()} [worker {self.machine}] stats link error: {e}", flush=True)
                self._harness_watchdog(e)
            finally:
                self.harness_build = None
            time.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    def _harness_watchdog(self, err, now=None, run=subprocess.run):
        """One failed stats poll. Starts the down-clock on the first failure;
        once the harness has been unreachable for HARNESS_KICK_AFTER, plain-start
        its service (see HARNESS_KICK). Returns True iff a start was issued."""
        if not HARNESS_KICK or self.kind == "relay":
            return False
        now = time.monotonic() if now is None else now
        if self._harness_down_since is None:
            self._harness_down_since = now
            return False
        down = now - self._harness_down_since
        if down < HARNESS_KICK_AFTER or now - self._harness_kicked_at < HARNESS_KICK_EVERY:
            return False
        cmd = harness_start_cmd(HARNESS_SERVICE)
        if not cmd:
            return False
        self._harness_kicked_at = now
        print(f"{ts()} [worker {self.machine}] harness unreachable for {int(down)}s "
              f"({err}) — starting its service: {' '.join(cmd)}", flush=True)
        try:
            r = run(cmd, capture_output=True, text=True, timeout=20)
            if r.returncode:
                print(f"{ts()} [worker {self.machine}] harness start rc={r.returncode}: "
                      f"{(r.stderr or r.stdout or '').strip()[:200]}", flush=True)
        except Exception as e:
            print(f"{ts()} [worker {self.machine}] harness start failed: {e}", flush=True)
        return True

    def _harness_watchdog_ok(self):
        """The harness answered: stop the down-clock."""
        self._harness_down_since = None

    def _poll_stats_once(self):
        self.harness_build = None
        url = f"{self.harness_ws}/ws?t={quote(self.harness_token)}"
        sock, rfile, wfile = fleet_ws.client_connect(url)
        self._harness_watchdog_ok()
        lock = threading.Lock()
        nproj = nsess = None
        nactive = 0
        try:
            while True:
                msg = fleet_ws.ws_read_message(rfile)
                if msg is None:
                    break
                kind, data = msg
                if kind == "close":
                    break
                if kind == "ping":
                    fleet_ws.ws_send(wfile, lock, data, opcode=0xA, mask=True)
                    continue
                if kind == "pong" or kind == 0x2:    # ignore keepalives + PTY bytes
                    continue
                try:
                    frame = json.loads(data.decode("utf-8"))
                except Exception:
                    continue
                t = frame.get("type")
                if t == "hook":
                    # Broadcast to every harness client (server.py) → this standing
                    # link sees Stop/Notification for ALL sessions even with no
                    # viewer attached, which is exactly when the phone needs a ping.
                    self.maybe_notify(frame)
                    continue
                if t == "accounts":
                    self.maybe_notify_accounts(frame)
                    continue
                if t == "projects":
                    if "build" in frame:
                        self.harness_build = frame["build"]
                    projs = frame.get("projects") or []
                    nproj = len(projs)
                    # cache pid → name/repoUrl so a notification can build the
                    # unified projectKey the UI routes on (see _project_key).
                    self._projects_meta = {p.get("pid"): {"name": p.get("name"),
                                                          "repoUrl": p.get("repoUrl"),
                                                          "kind": p.get("kind"),
                                                          "path": p.get("path")}
                                           for p in projs if p.get("pid")}
                elif t == "sessions":
                    sess = frame.get("sessions") or []
                    nsess = len(sess)
                    nactive = sum(1 for s in sess if s.get("busy"))
                    # cache cid → project/title so a notification can name the
                    # session and deep-link to it (see _push_payload).
                    self._sessions_meta = {s.get("cid"): {"pid": s.get("pid"),
                                                          "title": s.get("title"),
                                                          "blocked_on": s.get("blocked_on"),
                                                          "digest": s.get("digest")}
                                           for s in sess if s.get("cid")}
                else:
                    continue
                if nproj is None or nsess is None:
                    continue
                new = {"projects": nproj, "sessions": nsess, "active": nactive}
                if new != self.stats:
                    self.stats = new
                    self.report_stats()
        finally:
            try:
                sock.close()
            except Exception:
                pass

    # ── connection loop ──────────────────────────────────────────────────────
    def url(self):
        return (f"{self.relay}/ws?role=worker&machine={quote(self.machine)}"
                f"&host={quote(self.host)}&kind={quote(self.kind)}&t={quote(self.token)}")

    def serve_once(self):
        sock, rfile, wfile = fleet_ws.client_connect(self.url())
        self.wfile = wfile
        # Guard against a HALF-OPEN relay link. The relay pings every 20s and
        # reaps us after ~60s silent; but client_connect leaves the socket in
        # blocking mode, so if the link dies without a FIN/RST reaching us
        # (relay restart, NAT/Wi-Fi drop, laptop sleep) recv() blocks forever —
        # we never error, never reach the reconnect loop in run(), and sit as a
        # zombie the relay has already dropped (observed: a worker silently gone
        # for ~2 days). A read timeout a hair above the relay's own staleness
        # window turns that into a clean break → reconnect. On a healthy link the
        # 20s pings mean we're never idle long enough for it to fire.
        sock.settimeout(RELAY_READ_TIMEOUT)
        print(f"{ts()} [worker {self.machine}] connected to {self.relay}", flush=True)
        self.report_stats()   # seed the fresh roster entry with our last counts
        try:
            while True:
                try:
                    msg = fleet_ws.ws_read_message(rfile)
                except (socket.timeout, TimeoutError):
                    # No frame (not even a relay ping) for RELAY_READ_TIMEOUT →
                    # the link is half-open. Bail so run() reconnects.
                    print(f"{ts()} [worker {self.machine}] relay link silent "
                          f"{RELAY_READ_TIMEOUT:.0f}s — reconnecting", flush=True)
                    break
                if msg is None:
                    break
                kind, data = msg
                if kind == "close":
                    break
                if kind == "ping":
                    fleet_ws.ws_send(wfile, self.wlock, data, opcode=0xA, mask=True)
                    continue
                if kind == "pong":
                    continue
                try:
                    frame = json.loads(data.decode("utf-8"))
                except Exception:
                    continue
                t = frame.get("type")
                # A single malformed frame (or a handler bug) must NEVER tear down
                # the relay link — that drops the machine off the roster for every
                # viewer until we reconnect. Contain it: log, drop the frame, keep
                # the link alive. (This is the fix for a `b64u_dec(None)` /
                # unexpected-exception crash-loop that flapped machines offline.)
                try:
                    if t == "task":
                        self.handle_task(frame.get("from"), frame.get("msg") or {})
                    elif t == "mobileGone":
                        self.drop_mobile(frame.get("mobile"))
                    elif t == "upload":
                        self.handle_upload(frame)
                    elif t == "pushSubs":          # full set on (re)connect
                        self.cache_push_subs(frame.get("subs") or [], replace=True)
                    elif t == "pushSub":           # one new subscription
                        self.cache_push_subs([frame.get("sub") or {}])
                except Exception as e:
                    print(f"{ts()} [worker {self.machine}] frame handler error "
                          f"(type={t!r}, dropped): {e}", flush=True)
                    traceback.print_exc()
        finally:
            # Close under wlock so we never yank the fd out from under a background
            # writer (sysstats / notify / E2E reply) mid-ws_send — a concurrent
            # write+close on the shared TLS socket corrupts the stream
            # (`ssl.SSLError: BAD_LENGTH`) and takes the link down. Nulling wfile
            # first means any writer that wakes after us no-ops instead of touching
            # a dead socket.
            with self.wlock:
                self.wfile = None
                # Close the buffered writer FIRST (marks it closed even if the
                # final flush fails) — otherwise bytes stranded by a failed
                # ws_send get re-flushed at gc onto the dead TLS socket
                # ("Exception ignored … SSL: BAD_LENGTH" noise in the log).
                try:
                    wfile.close()
                except Exception:
                    pass
                try:
                    sock.close()
                except Exception:
                    pass
            self._drop_all_links()

    def _watch_mtimes(self):
        m = {}
        for name in RESTART_WATCH:
            try:
                m[name] = (HERE / name).stat().st_mtime
            except OSError:
                pass   # mid-pull rename or an optional module — next tick sees it
        return m

    def update_watch_loop(self):
        """Exec a fresh copy of ourselves when the code on disk changes (git pull).
        Settle first (a pull touches several files over a moment), then wait for a
        lull — no mobile holding a harness link through us (the PM's link
        doesn't count) — before restarting;
        after RESTART_MAX_WAIT restart anyway. execve keeps the same pid contract
        with launchd/systemd, and viewers silently resume off persisted material."""
        baseline = self._watch_mtimes()
        last, stable_since, changed_at = baseline, None, None
        while True:
            time.sleep(RESTART_POLL)
            cur = self._watch_mtimes()
            if cur == baseline:
                last, stable_since, changed_at = cur, None, None
                continue
            now = time.monotonic()
            if changed_at is None:
                changed_at = now
                print(f"{ts()} [worker {self.machine}] code changed on disk — "
                      f"will restart at the next lull", flush=True)
            if cur != last:
                last, stable_since = cur, now
                continue
            if stable_since is None:
                stable_since = now
            if now - stable_since < RESTART_SETTLE:
                continue
            with self.links_lock:
                # the PM's standing link is not a person watching: don't wait on it
                busy = any(k != CTL_IDENT for k in self.links)
            if busy and now - changed_at < RESTART_MAX_WAIT:
                continue
            print(f"{ts()} [worker {self.machine}] restarting to pick up new code"
                  + (" (viewer attached — max wait hit)" if busy else ""), flush=True)
            # _BOOT_ENV, not os.environ: fleet.env must be re-read by the child
            os.execve(sys.executable, [sys.executable] + sys.argv, _BOOT_ENV)

    def run(self):
        # A relay node has no harness behind it, so there are no stats to poll —
        # skip the loop (it would just spam "Connection refused" forever).
        if self.kind != "relay":
            threading.Thread(target=self.stats_loop, daemon=True).start()
            threading.Thread(target=self.sysstats_loop, daemon=True).start()
            threading.Thread(target=_skills_sync_cleanup, daemon=True).start()
        if SELF_RESTART:
            threading.Thread(target=self.update_watch_loop, daemon=True).start()
        backoff = 1.0
        while True:
            up0 = time.monotonic()
            try:
                self.serve_once()
            except Exception as e:
                print(f"{ts()} [worker {self.machine}] link error: {e}", flush=True)
                traceback.print_exc()
            # Backoff exists to pace RAPID connect failures (relay down, bad
            # token). A link that stayed up a while was healthy — its death is
            # a fresh incident, so reconnect immediately. Without this, a link
            # error after an hour online still paid the full accumulated 30s
            # ("machine offline" on every phone) because backoff only reset on
            # a clean EOF, and real link deaths are almost never clean.
            if time.monotonic() - up0 > 60.0:
                backoff = 1.0
            print(f"{ts()} [worker {self.machine}] reconnecting in {backoff:.0f}s…", flush=True)
            time.sleep(backoff)
            backoff = min(backoff * 2, 30.0)


def raise_fd_limit(target=10240):
    """launchd/systemd default the soft NOFILE limit to 256/1024 — one fd per
    remote viewer link (plus files, PTYs) hits that fast, and fd exhaustion here
    or in the harness takes the machine off the fleet. Raise the soft limit up
    front; best-effort (never fatal)."""
    try:
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        want = target if hard == resource.RLIM_INFINITY else min(target, hard)
        if soft < want:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    except Exception:
        pass


def main():
    raise_fd_limit()
    ap = argparse.ArgumentParser()
    ap.add_argument("--relay", default=os.environ.get("FLEET_RELAY", "ws://127.0.0.1:8788"))
    ap.add_argument("--token", default=(os.environ.get("FLEET_WORKER_TOKEN")
                                        or os.environ.get("FLEET_TOKEN") or "dev"))
    ap.add_argument("--machine", default=os.environ.get("FLEET_MACHINE", default_machine_id()))
    ap.add_argument("--host", default=socket.gethostname())
    ap.add_argument("--harness", default=os.environ.get("HARNESS_WS", "ws://127.0.0.1:8787"),
                    help="local harness WebSocket base URL")
    ap.add_argument("--harness-token", default=default_harness_token(),
                    help="harness token (default: auto-discovered or $HARNESS_TOKEN)")
    ap.add_argument("--kind", default=os.environ.get("FLEET_KIND", "machine"),
                    help="node type for the roster: 'machine' (drivable harness host) "
                         "or 'relay' (the hub box itself, shown as infra)")
    args = ap.parse_args()
    Worker(args.relay, args.token, args.machine, args.host,
           args.harness, args.harness_token, args.kind).run()


if __name__ == "__main__":
    main()
