#!/usr/bin/env python3
"""relay.py — the public rendezvous hub (this is what runs on AWS).

Workers (each machine running clawd) and mobile clients both **dial out** to
this one public box and hold a persistent WebSocket open. The relay never
connects back into anyone — it only routes:

    mobile  --toMachine-->  relay  --task-->   worker
    worker  --reply------>  relay  --machineMsg-->  mobile

That direction is the whole point: worker machines sit behind NAT/home routers
and can't accept inbound connections, but they can dial out and stay connected.

Protocol (all JSON text frames):
  worker→relay:
    (handshake via query: ?role=worker&machine=<id>&host=<name>&t=<token>)
    {type:"reply",  to:<mobileId>, msg:{...}}   # route a result to one mobile
    {type:"stats", projects:N, sessions:N, active:N, sys:{cpu,ram,disk,gpu}?}
        # build:{code,ttl,idle,started,chan:{n,next,last}}? — what the worker
        # PROCESS runs (hash of its code files + its resolved E2E TTLs) and its live
        # channel deadlines (when it next owes a passkey); passed through to the roster
        # and dumped to ROSTER_FILE so tools/shipcheck.py can compare to HEAD
        # plaintext aggregate counts (no titles/content) + best-effort system
        # stats (CPU/RAM/disk/GPU) — for the at-a-glance roster load
  mobile→relay:
    (handshake via query: ?role=mobile; &t=<token> too unless FLEET_PASSKEY_ONLY)
    {type:"list"}                               # ask for the machine roster
    {type:"ping", id:N}                         # app-level liveness probe (answered pre-auth)
    {type:"prefs", inactive:[<machineId>,…]}    # set the "switched off" machines (shared across devices)
    {type:"toMachine", machine:<id|"*">, msg:{...}}
  relay→mobile:
    {type:"prefs", inactive:[<machineId>,…]}    # ALWAYS sent before the first `machines` (see _send_prefs)
    {type:"machines", machines:[{id,host,kind,online,lastSeen,stats:{projects,sessions,active,sys?}|null}]}
        # sent on join/leave AND every PING_EVERY as a JS-visible heartbeat (authed mobiles only)
    {type:"machineMsg", machine:<id>, msg:{...}}
    {type:"pong", id:N}                         # answer to a mobile ping
    {type:"error", error:"..."}
  relay→worker:
    {type:"task", from:<mobileId>, msg:{...}}
    {type:"mobileGone", mobile:<mobileId>}      # a viewer left; tear down its harness link

Binary frames (WS opcode 0x2) carry raw PTY bytes for the harness-proxy worker,
length-prefixed with a routing id so no JSON envelope is needed (roadmap #2):
    worker→relay:  [1 byte L][mobileId ascii (L)][PTY bytes…]   → routed to that mobile
    relay→mobile:  [1 byte L][machineId ascii (L)][PTY bytes…]  ← tagged with the source

Auth: workers present the worker token in `?t=`; a mobile proves a passkey after
it connects (and with FLEET_PASSKEY_ONLY unset, a mobile token in `?t=` first).
An unset token falls back to a dev default with a loud warning. See
docs/fleet/DEPLOY.md → Auth.

Run:  python3 relay.py            # binds 0.0.0.0:8788
"""
import array
import base64
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import socket
import sys
import termios
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import TCPServer, ThreadingMixIn
from urllib.parse import parse_qs, urlparse

import fleet_ws
import docs_store
import projkey
import todo_store
import webauthn

HERE = Path(__file__).resolve().parent
BIND = os.environ.get("FLEET_BIND", "0.0.0.0")
PORT = int(os.environ.get("FLEET_PORT", "8788"))
PING_EVERY = 20.0  # keep NAT mappings warm
# A worker whose WS goes half-open (laptop sleeps, NAT drops the mapping) keeps
# kernel-buffered writes succeeding for a long time, so `dead` never flips on its
# own — it just stops answering our pings. If we haven't heard a pong (or any
# frame) in this long, presume it asleep/gone and drop it so the roster stops
# advertising it as online. ~3 missed pings; a live worker pongs every PING_EVERY.
STALE_AFTER = float(os.environ.get("FLEET_STALE_AFTER", str(3 * PING_EVERY)))

# Passkey-only mode: there is NO mobile URL token — the passkey is the sole user
# credential (verified at the relay edge as a doorman, and AUTHORITATIVELY by the
# machine's worker over the E2E channel). The worker token still gates machine
# registration. Implies REQUIRE_PASSKEY (otherwise mobiles would be unauthed).
PASSKEY_ONLY = os.environ.get("FLEET_PASSKEY_ONLY", "").lower() in ("1", "true", "yes")


def _base_token():
    env = os.environ.get("FLEET_TOKEN")
    if env:
        return env
    f = HERE / ".clawd-fleet.token"
    if f.exists():
        return f.read_text().strip()
    return ""


def _load_tokens():
    """The **worker** token authorizes a machine to register. The **mobile** token
    is unused in PASSKEY_ONLY mode (the passkey is the sole user credential);
    otherwise it gates the mobile URL. Both fall back to FLEET_TOKEN /
    .clawd-fleet.token; absent a needed one, a loud dev default."""
    base = _base_token()
    mobile = os.environ.get("FLEET_MOBILE_TOKEN") or base
    worker = os.environ.get("FLEET_WORKER_TOKEN") or base
    if (not mobile and not PASSKEY_ONLY) or not worker:
        print("[relay] ⚠ no token configured — using dev default. Set "
              "FLEET_WORKER_TOKEN (and FLEET_MOBILE_TOKEN unless FLEET_PASSKEY_ONLY) "
              "before exposing publicly.", flush=True)
        mobile = mobile or "dev"
        worker = worker or "dev"
    return mobile, worker


MOBILE_TOKEN, WORKER_TOKEN = _load_tokens()

# Cap upload bodies so an authed (or token-stolen) client can't OOM the shared
# box with one giant POST. Images are small; 25 MB is generous headroom.
MAX_UPLOAD = int(os.environ.get("FLEET_MAX_UPLOAD", str(25 * 1024 * 1024)))
# Upload bytes one passkey session may push per window (all machines). Generous
# for a human pasting screenshots; a hard stop for a leaked/abused session.
UPLOAD_QUOTA = int(os.environ.get("FLEET_UPLOAD_QUOTA", str(200 * 1024 * 1024)))
UPLOAD_QUOTA_WINDOW = float(os.environ.get("FLEET_UPLOAD_QUOTA_WINDOW", "600"))
# Largest WS message accepted FROM a mobile. Mobiles send small JSON only
# (E2E records of keystrokes/control frames, prefs, a push subscription);
# uploads go over HTTP POST. Workers/controller keep fleet_ws.MAX_MESSAGE.
MOBILE_MAX_MESSAGE = int(os.environ.get("FLEET_MOBILE_MAX_MESSAGE", str(1024 * 1024)))
# Sockets allowed to sit at the passkey gate at once (see add_mobile).
MAX_UNAUTH = int(os.environ.get("FLEET_MAX_UNAUTH", "64"))
UNAUTH_TTL = float(os.environ.get("FLEET_UNAUTH_TTL", "120"))   # absolute deadline; pongs cannot reserve login slots forever


def _token_ok(provided, expected):
    """Constant-time token check — no early-exit timing oracle. compare_digest
    rejects non-ASCII by raising, so guard the types."""
    try:
        return hmac.compare_digest(provided, expected)
    except (TypeError, ValueError):
        return False
# Optional worker allowlist: only these machine ids may register (comma-separated
# FLEET_WORKER_ALLOW). Empty = allow any machine that has the worker token.
WORKER_ALLOW = {m.strip() for m in os.environ.get("FLEET_WORKER_ALLOW", "").split(",") if m.strip()}

# Passkey: a mobile must prove a hardware-backed WebAuthn assertion (Touch ID /
# Face ID) — verified here via webauthn.py as the relay-edge doorman. The
# AUTHORITATIVE check is the per-machine E2E handshake on the worker; this gate is
# anti-abuse + keeps the roster non-public. Set FLEET_REQUIRE_PASSKEY=0 only for
# the routing smokes. (There is no web enrollment — the passkey public key is
# provisioned by an admin into .clawd-fleet.passkeys.json; see docs/fleet/DEPLOY.md.)
RP_ID = os.environ.get("FLEET_RP_ID", "h.atg.link")
ORIGIN = os.environ.get("FLEET_ORIGIN", "https://" + RP_ID)
# Native iOS wrapper (clawd-dictate/ios, target ClawdHarness): a WKWebView can
# only use a passkey for RP_ID when the app is tied to the domain — Associated
# Domains `webcredentials:<RP_ID>` in the app + this domain naming the app in
# /.well-known/apple-app-site-association. FLEET_AASA_APPS = comma-separated
# "<TEAMID>.<bundle id>" entries; unset → the route 404s (nothing to associate).
AASA_APPS = [a.strip() for a in os.environ.get("FLEET_AASA_APPS", "").split(",") if a.strip()]
REQUIRE_PASSKEY = (os.environ.get("FLEET_REQUIRE_PASSKEY", "1").lower() not in ("0", "false", "no")) or PASSKEY_ONLY
SESSION_TTL = int(os.environ.get("FLEET_SESSION_TTL", "604800"))  # passkey session validity (7 days)
# 7 days everywhere (this, FLEET_E2E_MAX_TTL, RESUME_TTL_MS + the pmt cookie in
# index.html): one passkey per machine per WEEK. Was 24h until 2026-09-05 — a
# daily ceremony per box was where the time went. fleet/test_passkey_ttl.py
# pins the four defaults together (the shortest one silently wins).
# The AI controller (PM brain) runs co-located on this box; we reverse-proxy
# /pm/* to it so the brain lives on the one public origin. It's a fleet-driving
# surface, so /pm is gated by the SAME passkey session token (a `pmt` cookie the
# browser sets after auth) — no weaker than the rest of the relay.
CONTROLLER_PORT = int(os.environ.get("CONTROLLER_CHAT_PORT", "8799") or 8799)
# The box-resident PM brain drives machines over a TRUSTED control path: it
# connects as role=controller (gated by FLEET_CONTROLLER_TOKEN, a strong secret)
# and the relay routes its toMachine frames to workers tagged from the reserved
# ident below. Workers that opt in (FLEET_CTL_ALLOW=1) bridge these plaintext to
# their local harness — server-to-server trust, separate from the phone's E2E.
# The "box = brain" trade the operator chose: a compromised box could drive
# machines, but the phone↔worker channel stays end-to-end encrypted regardless.
CTL_IDENT = "__ctl__"
CONTROLLER_TOKEN = os.environ.get("FLEET_CONTROLLER_TOKEN", "")
# Configurable so tests/dev never clobber a real worker's provisioned file.
PASSKEY_FILE = Path(os.environ.get("FLEET_PASSKEY_FILE") or (HERE / ".clawd-fleet.passkeys.json"))


def load_passkeys():
    try:
        return json.loads(PASSKEY_FILE.read_text())
    except Exception:
        return []


# ── Web Push (VAPID) brokering ──────────────────────────────────────────────
# The relay stays pure-stdlib: it NEVER signs or sends pushes (no crypto). It only
# (a) serves the fleet's VAPID *public* key so the phone can subscribe, and
# (b) stores the opaque subscription JSON the phone hands it and fans it out to
# the workers, which do the signing+sending (they already have `cryptography`).
# The .clawd-fleet.vapid.json file is the shared keypair (generate once, copy to
# the box + every worker); here we read only its "public" field.
VAPID_FILE = Path(os.environ.get("FLEET_VAPID_FILE") or (HERE / ".clawd-fleet.vapid.json"))
PUSH_SUBS_FILE = Path(os.environ.get("FLEET_PUSH_SUBS_FILE") or (HERE / ".clawd-fleet.push-subs.json"))
_push_lock = threading.Lock()


def vapid_public_key():
    """The fleet VAPID public key (base64url uncompressed point) the phone
    subscribes with, or '' if push isn't provisioned on this box."""
    try:
        return json.loads(VAPID_FILE.read_text()).get("public", "")
    except Exception:
        return ""


def push_sub_ok(sub):
    """A subscription a worker can POST to. A malformed endpoint makes the
    worker's send raise, and every phone after it in the list goes unrung."""
    try:
        u = urlparse(sub["endpoint"])
        return u.scheme == "https" and bool(u.hostname)
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def load_push_subs():
    try:
        return [s for s in json.loads(PUSH_SUBS_FILE.read_text()) if push_sub_ok(s)]
    except Exception:
        return []


def save_push_subs(snapshot):
    # same stance as save_prefs: atomic + 0600 (a torn file loads as no alerts)
    with _push_lock:
        try:
            tmp = PUSH_SUBS_FILE.with_name(PUSH_SUBS_FILE.name + f".tmp{os.getpid()}")
            tmp.write_text(json.dumps(snapshot()))
            os.chmod(tmp, 0o600)
            os.replace(tmp, PUSH_SUBS_FILE)
        except OSError as e:
            print(f"[relay] push subscriptions SAVE FAILED ({e})", flush=True)


# ── fleet prefs (the "active machines" set) ─────────────────────────────────
# One shared blob of user preference, keyed to nothing: this relay has exactly
# one enrolled human. It exists so unchecking a machine on the phone also
# unchecks it on the desktop — the whole point of the feature is that the set of
# boxes you talk to (and therefore the number of passkeys you pay at dawn)
# follows you, instead of being re-tuned on every device.
#
# `inactive` is a DENY-list, not an allow-list: a machine nobody has ever heard
# of is ACTIVE. That way adding a box to the fleet needs no config to become
# usable, and an empty/missing file means "everything on" — exactly the
# behaviour that predates this feature.
PREFS_FILE = Path(os.environ.get("FLEET_PREFS_FILE") or (HERE / ".clawd-fleet.prefs.json"))
# The live roster, dumped on every change a browser or shipcheck would see, and
# at least every PING_EVERY (0600, atomic), so an operator on the
# relay box — tools/shipcheck.py over ssh — can see what each worker PROCESS is
# running without a passkey. Aggregate counts + build info only, never content.
ROSTER_FILE = Path(os.environ.get("FLEET_ROSTER_FILE") or (HERE / ".clawd-fleet.roster.json"))
_prefs_lock = threading.Lock()
_roster_lock = threading.Lock()   # _dump_roster runs from every worker thread + the ping loop
# ☑ per-iron to-do lists: item-level ops applied HERE (fleet/todo_store.py —
# the same module the direct-mode harness applies to its registry), snapshot
# broadcast to every authed mobile after each. Own file, own lock: a checkbox
# tap must never rewrite the irons blob (prefs is whole-field, last-writer-wins).
TODOS_FILE = Path(os.environ.get("FLEET_TODOS_FILE") or (HERE / ".clawd-fleet.todos.json"))
_todos_lock = threading.Lock()
# ☑ → todo.atg.link: the operator's life-list app (clawd-todo, same box, own
# server) shows every iron's list under its own 🔥 tab and can tick/add/remove
# there. It reaches the lists through /todo/bridge with THIS token — its own,
# not the worker token: it can touch iron to-do lists and nothing else. The
# token comes from FLEET_TODO_BRIDGE_TOKEN or is minted once into this 0600
# file, which clawd-todo reads (same box, same user) — no hand-copied secret.
TODO_BRIDGE_FILE = Path(os.environ.get("FLEET_TODO_BRIDGE_FILE") or (HERE / ".clawd-fleet.todo-bridge.token"))


# 🎙 voice notes: the phone app's own credential. It can add a note, read notes
# answer "which project?", and read or reply to a session a note started — nothing
# else on the relay. Provisioned by hand
# (it also goes into the app build), so no file = no route.
VOICE_TOKEN_FILE = Path(os.environ.get("FLEET_VOICE_TOKEN_FILE") or (HERE / ".clawd-fleet.voice.token"))
# (Not /voice/*: nginx on the box sends that prefix to the phone-call service.)
VOICE_ROUTES = {("POST", "/notes/add"), ("GET", "/notes/one"), ("GET", "/notes"), ("POST", "/notes/act"),
                ("GET", "/notes/session")}


def _voice_token():
    try:
        return VOICE_TOKEN_FILE.read_text().strip()
    except OSError:
        return ""


def _todo_bridge_token():
    env = os.environ.get("FLEET_TODO_BRIDGE_TOKEN")
    if env:
        return env
    try:
        tok = TODO_BRIDGE_FILE.read_text().strip()
        if tok:
            return tok
    except FileNotFoundError:
        pass
    except OSError as e:
        print(f"[relay] todo bridge token unreadable ({e}) — /todo/bridge disabled", flush=True)
        return ""
    tok = secrets.token_urlsafe(32)
    try:
        fd = os.open(TODO_BRIDGE_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(tok + "\n")
    except FileExistsError:
        return TODO_BRIDGE_FILE.read_text().strip()
    except OSError as e:
        print(f"[relay] can't mint todo bridge token ({e}) — /todo/bridge disabled", flush=True)
        return ""
    return tok
MAX_INACTIVE = 128       # a fleet is tens of boxes; this is a disk-abuse bound
MAX_MACHINE_ID = 64


def clean_inactive(ids):
    """Sanitize a client-supplied deny-list before it reaches disk. This is the
    one place a mobile writes persistent state on a shared production box, so
    it's bounded and typed rather than trusted. Non-list input is junk, not an
    empty list — a STRING here would iterate as 1-char machine ids."""
    if not isinstance(ids, list):
        return []
    out = []
    for x in ids[:MAX_INACTIVE]:
        if isinstance(x, str) and 0 < len(x) <= MAX_MACHINE_ID and x not in out:
            out.append(x)
    return out


# Irons: named groups of projects ("irons in the fire"), stored relay-side so
# the phone and the desktop see the same groups (same reason as `inactive`).
# The relay treats them as an opaque-ish blob: members are the projectKeys the
# fleet UI already routes on, so a gh repo groups once across machines. Same
# bounded-not-trusted stance as clean_inactive — titles and repo keys sit in
# plaintext on this shared box (like the roster), session content never does.
MAX_IRONS = 64
MAX_IRON_MEMBERS = 256


def clean_irons(irons):
    # The browser mirrors this function verbatim (index.html [irons-sanitizer]:
    # cleanIrons) and fingerprints its OWN list through it to recognize the
    # relay's echo as its ack — any divergence between the two copies turns
    # every edit into an echo-mismatch re-push loop. Change them TOGETHER;
    # fleet/test_irons_parity.py holds them byte-for-byte equal. (JS strings
    # index UTF-16 units, so the mirror slices code points via Array.from —
    # same unit Python's str slicing uses.)
    if not isinstance(irons, list):      # a string would iterate as characters
        return []
    out, seen = [], set()
    for e in irons[:MAX_IRONS]:
        if not isinstance(e, dict):
            continue
        iid, title = e.get("id"), e.get("title")
        if not (isinstance(iid, str) and 0 < len(iid) <= 64 and iid not in seen):
            continue
        if not (isinstance(title, str) and title.strip()):
            continue
        seen.add(iid)
        desc = e.get("desc") if isinstance(e.get("desc"), str) else ""
        tags = e.get("tags") if isinstance(e.get("tags"), list) else []
        keys = e.get("keys") if isinstance(e.get("keys"), list) else []
        created = e.get("created")
        if isinstance(created, bool) or not isinstance(created, (int, float)):
            created = 0
        out.append({"id": iid, "title": title.strip()[:80], "desc": desc[:400],
                    "tags": [t.strip()[:24] for t in tags[:8]
                             if isinstance(t, str) and t.strip()],
                    "keys": [k for k in keys[:MAX_IRON_MEMBERS]
                             if isinstance(k, str) and 0 < len(k) <= 512],
                    "created": created})
    return out


def load_prefs():
    try:
        raw = json.loads(PREFS_FILE.read_text())
        return {"inactive": clean_inactive(raw.get("inactive")),
                "irons": clean_irons(raw.get("irons"))}
    except FileNotFoundError:
        return {"inactive": [], "irons": []}
    except Exception as e:
        # A corrupt prefs file means every iron + the machines deny-list are
        # about to look empty — and the FIRST client write would persist that
        # loss. Loud, so a truncated file is evidence, not a mystery wipe.
        print(f"[relay] PREFS FILE UNREADABLE ({e}) — starting empty; "
              f"inspect {PREFS_FILE} before the next write pave it over",
              flush=True)
        return {"inactive": [], "irons": []}


def save_prefs(snapshot):
    # `snapshot` is a callable, run under the save lock (the todos + push saves
    # too): of two overlapping writes, the last one to disk has the newest state.
    # tmp + os.replace + 0600, same as the sessions file ten lines up: a crash
    # mid-write must never leave a truncated file (see load_prefs), and iron
    # titles/repo keys are user data on a shared box — no default-perm copies.
    with _prefs_lock:
        try:
            tmp = PREFS_FILE.with_name(PREFS_FILE.name + f".tmp{os.getpid()}")
            tmp.write_text(json.dumps(snapshot()))
            os.chmod(tmp, 0o600)
            os.replace(tmp, PREFS_FILE)
        except OSError as e:
            print(f"[relay] prefs SAVE FAILED ({e}) — irons/deny-list edits "
                  f"not persisted", flush=True)


def load_todos():
    try:
        return todo_store.clean_todos(json.loads(TODOS_FILE.read_text()))
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"[relay] TODOS FILE UNREADABLE ({e}) — starting empty; inspect "
              f"{TODOS_FILE} before the next write paves it over", flush=True)
        return {}


def save_todos(snapshot):
    with _todos_lock:
        try:
            tmp = TODOS_FILE.with_name(TODOS_FILE.name + f".tmp{os.getpid()}")
            tmp.write_text(json.dumps(snapshot()))
            os.chmod(tmp, 0o600)
            os.replace(tmp, TODOS_FILE)
        except OSError as e:
            print(f"[relay] todos SAVE FAILED ({e}) — to-do edits not persisted", flush=True)


# ── fleet skills library ─────────────────────────────────────────────────────
# The PRIVATE distribution channel for skills that must never ride the public
# repo (LAN device details, house automations). Canonical store: a gitignored
# directory on this box, one subdir per skill (SKILL.md + helper files). Nothing
# installs it on machines: the 📚 picker attaches a skill to a message, and
# `skillput` (share/bin) publishes from anywhere in the fleet. These HTTP
# endpoints are gated by the WORKER token — machines are the trust domain; the
# page reads the library over its own socket. Secrets still don't belong in
# skill BODIES (reference a per-box env file instead) — the store is private,
# but defense-in-depth is free. Deep doc: docs/fleet/SKILLS.md.
SKILLS_DIR = Path(os.environ.get("FLEET_SKILLS_DIR") or (HERE / ".clawd-fleet.skills"))
_skills_lock = threading.Lock()
SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
MAX_SKILL_FILES = 64
MAX_SKILL_BYTES = 4 * 1024 * 1024


def skill_desc(d):
    """`description:` line from SKILL.md frontmatter — best-effort, '' if odd."""
    try:
        txt = (d / "SKILL.md").read_text(errors="replace")
    except OSError:
        return ""
    lines = txt.splitlines()
    if not lines or lines[0].strip() != "---":
        return ""
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if line.startswith("description:"):
            return line.split(":", 1)[1].strip().strip('"').strip("'")
    return ""


def _skill_rev(d):
    """Content hash over the skill dir (the manifest's `rev`)."""
    h = hashlib.sha256()
    for f in sorted(d.rglob("*")):
        if f.is_file():
            h.update(str(f.relative_to(d)).encode() + b"\0")
            h.update(f.read_bytes() + b"\0")
    return h.hexdigest()[:16]


def _skill_files(d):
    return {str(f.relative_to(d)): f.read_bytes()
            for f in sorted(d.rglob("*")) if f.is_file()}


def skills_manifest():
    out = []
    with _skills_lock:
        try:
            entries = sorted(SKILLS_DIR.iterdir())
        except OSError:
            return out
        for d in entries:
            if d.is_dir() and SKILL_NAME_RE.match(d.name) and (d / "SKILL.md").is_file():
                out.append({"name": d.name, "rev": _skill_rev(d),
                            "description": skill_desc(d)})
    return out


def _ok_relpath(p):
    """Relative, shallow, no dot-segments/dotfiles — nothing a hostile relpath
    could use to write outside the skill dir on relay OR worker."""
    if not isinstance(p, str) or not p or "\\" in p or len(p) > 200:
        return False
    parts = p.split("/")
    if len(parts) > 4:
        return False
    return all(seg and seg not in (".", "..") and not seg.startswith(".")
               for seg in parts)


def skills_put(name, files):
    """Replace one skill wholesale. files: {relpath: bytes}. Returns '' or an
    error string. Whole-dir swap so a half-uploaded skill is never served."""
    if not SKILL_NAME_RE.match(name or ""):
        return "bad skill name (lowercase [a-z0-9._-], must start alnum)"
    if "SKILL.md" not in files:
        return "skill needs a SKILL.md at its root"
    if len(files) > MAX_SKILL_FILES:
        return f"too many files (max {MAX_SKILL_FILES})"
    if sum(len(b) for b in files.values()) > MAX_SKILL_BYTES:
        return f"skill too large (max {MAX_SKILL_BYTES} bytes)"
    for p in files:
        if not _ok_relpath(p):
            return f"bad file path: {p!r}"
    with _skills_lock:
        tmp = SKILLS_DIR / f".put-tmp{os.getpid()}"
        try:
            if tmp.exists():
                shutil.rmtree(tmp)
            for p, body in files.items():
                f = tmp / p
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(body)
            dst = SKILLS_DIR / name
            if dst.exists():
                shutil.rmtree(dst)
            os.replace(tmp, dst)
        except OSError as e:
            shutil.rmtree(tmp, ignore_errors=True)
            return f"store write failed: {e}"
    print(f"[relay] skill published: {name} ({len(files)} files)", flush=True)
    return ""


def skills_delete(name):
    """Remove a skill from the library — into `.trash/` (dot-dir, so it never
    lists), not gone: the ✕ in the picker lands here, and a fat-fingered tap
    on a hand-written skill must be recoverable by an admin on the box."""
    if not SKILL_NAME_RE.match(name or ""):
        return "bad skill name"
    with _skills_lock:
        d = SKILLS_DIR / name
        if not d.is_dir():
            return "no such skill"
        try:
            trash = SKILLS_DIR / ".trash"
            trash.mkdir(parents=True, exist_ok=True)
            # collision-proof: re-removing the same name in the same second
            # must not os.replace onto an existing (non-empty) trash dir
            dst, n = trash / f"{name}-{int(time.time())}", 0
            while dst.exists():
                n += 1
                dst = trash / f"{name}-{int(time.time())}-{n}"
            os.replace(d, dst)
        except OSError as e:
            return f"delete failed: {e}"
    print(f"[relay] skill removed (→ .trash): {name}", flush=True)
    return ""


def skills_lib():
    """The picker's payload: every skill with its SKILL.md BODY — tapping a
    skill pastes that text into a session, so the body rides the list."""
    out = []
    with _skills_lock:
        try:
            entries = sorted(SKILLS_DIR.iterdir())
        except OSError:
            return out
        for d in entries:
            f = d / "SKILL.md"
            if d.is_dir() and SKILL_NAME_RE.match(d.name) and f.is_file():
                try:
                    body = f.read_text(errors="replace")
                except OSError:
                    continue
                out.append({"name": d.name, "description": skill_desc(d),
                            "body": body})
    return out


# ── fleet doc store ──────────────────────────────────────────────────────────
# Credentials are provisioned per agent/machine outside the skill text.
DOCS_DIR = Path(os.environ.get("FLEET_DOCS_DIR") or (HERE / ".clawd-fleet.docs"))
MAX_DOC_BYTES = int(os.environ.get("FLEET_MAX_DOC_BYTES", str(4 * 1024 * 1024)))
DOCS = docs_store.Store(
    DOCS_DIR, max_bytes=MAX_DOC_BYTES,
    max_docs=int(os.environ.get("FLEET_MAX_DOCS", "2000")),
    max_total=int(os.environ.get("FLEET_DOCS_MAX_TOTAL_BYTES", str(256 * 1024 * 1024))),
    max_entries=int(os.environ.get("FLEET_DOCS_MAX_ENTRIES", "4000")),
    reserve_bytes=int(os.environ.get("FLEET_DOCS_RESERVE_BYTES", str(256 * 1024 * 1024))))
DOCS_CREDENTIALS = docs_store.Credentials(
    os.environ.get("FLEET_DOCS_CREDENTIALS_FILE") or (HERE / ".clawd-fleet.docs.credentials.json"))
DOCS_RATE = docs_store.RateLimit()
DOCS_GLOBAL_RATE = docs_store.RateLimit(rate=20, burst=60)
VOICE_RATE = docs_store.RateLimit(rate=4, burst=60)
DOCS_SLOTS = threading.BoundedSemaphore(8)


def find_passkey(cred_id):
    for c in load_passkeys():
        if c.get("id") == cred_id:
            return c
    return None


def stats_shown(st):
    """The part of a worker's stats the page paints (index.html paintMachines +
    renderSysStats), at about the precision it prints: the three counts, each
    load bar's whole percent, the GB figures to 0.1, the load average to 0.1.
    Two reports that agree here would draw the same card, so the second needs
    no fan-out. `build` and `harnessBuild` are not here: no browser reads them
    (tools/shipcheck.py does, from ROSTER_FILE — see stats_unshown).
    A report this can't read returns a fresh object, i.e. "changed"."""
    if st is None:
        return None
    try:
        out = [st.get("projects"), st.get("sessions"), st.get("active")]
        sys = st.get("sys")
        if sys is None:
            return out + [None]
        for name in ("cpu", "ram", "disk", "gpu"):
            m = sys.get(name)
            if not m or m.get("pct") is None:
                out.append(None)      # the page draws no row for it
                continue
            row = [round(m["pct"])]
            if name == "cpu":
                row += [round(m.get("load1") or 0, 1), m.get("cores")]
            else:
                row += [round((m.get(k) or 0) / 1073741824, 1) for k in ("used", "total", "free")]
            out.append(row)
        return out
    except Exception:
        return object()


def stats_unshown(st):
    """Everything in a worker's stats except the load sample: the build, the
    harness build and the channel deadlines — what shipcheck reads off disk."""
    return None if st is None else {k: v for k, v in st.items() if k != "sys"}


def new_challenge():
    return webauthn.b64u_encode(secrets.token_bytes(32))


# iOS drops the WebSocket while the Face ID sheet is up, so the assertion often
# comes back on a NEW connection — whose own challenge is a fresh one that the
# user never signed. Accepting any challenge WE minted in the last couple of
# minutes (single-use, popped on first try win-or-lose) lets that already-paid
# Face ID land instead of re-prompting. Freshness + single-use + our-issuance
# are all still enforced; the only thing relaxed is which TCP connection the
# answer arrives on — which was never a security property (the session token
# it mints is connection-independent anyway).
RECENT_CHALLENGES = {}  # challenge (b64u) -> expiry epoch
CHALLENGE_TTL = 120.0
_chal_lock = threading.Lock()


def remember_challenge(ch):
    now = time.time()
    with _chal_lock:
        RECENT_CHALLENGES[ch] = now + CHALLENGE_TTL
        for k in [k for k, v in RECENT_CHALLENGES.items() if v <= now]:
            RECENT_CHALLENGES.pop(k, None)
        # hard cap: an unauthed flooder can mint challenges at message rate; keep
        # the newest and let the oldest die early rather than grow unbounded
        if len(RECENT_CHALLENGES) > 4096:
            for k in sorted(RECENT_CHALLENGES, key=RECENT_CHALLENGES.get)[:len(RECENT_CHALLENGES) - 4096]:
                RECENT_CHALLENGES.pop(k, None)


def take_challenge(claimed):
    """True iff `claimed` is an unexpired challenge we issued; consumes it."""
    if not claimed:
        return False
    with _chal_lock:
        exp = RECENT_CHALLENGES.pop(claimed, None)
    return bool(exp and exp > time.time())


def assertion_challenge(client_data_json_b64u):
    """The challenge the authenticator actually signed, from clientDataJSON."""
    try:
        return json.loads(webauthn.b64u_decode(client_data_json_b64u)).get("challenge") or ""
    except Exception:
        return ""


# Sessions: a successful passkey assertion mints a bearer token good for
# SESSION_TTL, so reconnects within the window don't re-prompt Face ID.
# Persisted to disk (0600, gitignored) so a relay restart/deploy doesn't burn
# every phone's daily edge auth — before this, each `systemctl restart
# clawd-fleet-relay` invalidated all sessions and re-prompted a passkey.
SESSIONS_FILE = Path(os.environ.get("FLEET_SESSIONS_FILE") or (HERE / ".clawd-fleet.sessions.json"))
_sessions_lock = threading.Lock()


def _load_sessions():
    try:
        raw = json.loads(SESSIONS_FILE.read_text())
        now = time.time()
        return {k: float(v) for k, v in raw.items() if float(v) > now}
    except Exception:
        return {}


SESSIONS = _load_sessions()  # token -> expiry epoch


def _save_sessions_locked():
    """Write the session table (atomic, owner-only). Caller holds _sessions_lock."""
    try:
        tmp = SESSIONS_FILE.with_suffix(".json.tmp")
        # bearer tokens — CREATED owner-only (no umask window; shared box)
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(SESSIONS))
        os.chmod(tmp, 0o600)   # belt-and-braces if a stale tmp survived a crash
        os.replace(str(tmp), str(SESSIONS_FILE))
    except Exception:
        pass


def new_session(ttl):
    tok = secrets.token_urlsafe(32)
    exp = time.time() + ttl
    with _sessions_lock:
        SESSIONS[tok] = exp
        for k in [k for k, v in SESSIONS.items() if v < time.time()]:
            SESSIONS.pop(k, None)
        _save_sessions_locked()
    return tok, exp


def session_valid(tok):
    with _sessions_lock:
        exp = SESSIONS.get(tok)
    return exp if (exp and time.time() < exp) else None


# A peer that stops READING fills its kernel send queue; the next write to it
# then parks the CALLING thread for up to the socket timeout (90 s). When that
# caller is a worker's reader thread routing the worker's reply to a mobile,
# the worker goes unread for as long as the write hangs — long enough for the
# staleness reaper to drop it. 2026-09-18: one browser tab stopped draining at
# 08:52 and sat there ten hours with 2.8 MB unread; every reply to it stalled
# sat's reader thread, the relay reaped sat "78 s silent", and every page on
# sat rebuilt its channel every 10 s all day (e2e-timeout, black tty). A peer
# this far behind is not reading: drop it before the write, never block on it.
SEND_BACKLOG_MAX = int(os.environ.get("FLEET_SEND_BACKLOG_MAX", str(1 << 20)))


def _outq_bytes(sock):
    """Bytes queued in the kernel for this socket that the peer hasn't taken
    yet (TIOCOUTQ). 0 when unknown — the check then never fires."""
    try:
        buf = array.array("i", [0])
        fcntl.ioctl(sock.fileno(), termios.TIOCOUTQ, buf)
        return max(0, buf[0])
    except Exception:
        return 0


class Conn:
    """One connected peer (worker or mobile). Owns a send lock for thread-safe
    fan-out from any thread."""
    _seq = 0
    _seq_lock = threading.Lock()

    def __init__(self, wfile, role, ident, host="", kind="machine", peer="", sock=None):
        self.wfile = wfile
        self.sock = sock     # the raw TCP socket, for close() — see below
        self.peer = peer     # "ip:port" of the raw TCP peer — disambiguates
                             # same-ident conns (__ctl__) in the logs
        self.lock = threading.Lock()
        self.role = role
        self.ident = ident
        self.host = host
        # Node type advertised by a worker at handshake ("machine" | "relay"),
        # folded into the roster as a display hint (relay = the hub box itself).
        self.kind = kind
        self.dead = False
        # Bytes of upload frames sent to this worker and not yet answered: a
        # backlog that size is the upload in flight, not a peer that stopped
        # reading. 2026-09-30: nine photos at once (~1 MB frame each) tripped
        # the 1 MB cap, dropped clawd-head's link, and every upload 502'd.
        self.bulk_credit = 0
        self.credit_lock = threading.Lock()
        self.last_seen = time.time()
        self.connected_at = time.monotonic()
        # Passkey second factor (mobiles). Workers are gated by their token at the
        # handshake; mobiles must additionally prove a WebAuthn assertion before any
        # frame is routed. mfa_ok flips true after a valid `auth` frame; auth_until
        # is when the passkey session lapses (epoch seconds). The single-use
        # challenge lives in RECENT_CHALLENGES, not on the connection.
        self.mfa_ok = True if role in ("worker", "controller") else not REQUIRE_PASSKEY
        self.auth_until = float("inf")
        # Plaintext aggregate counts a proxy worker reports for its harness
        # ({projects,sessions,active}) — three integers, no titles/content; shown
        # on the roster for an at-a-glance per-machine load. None until reported.
        self.stats = None

    def authed(self):
        """Passkey factor satisfied and not lapsed — the side-effect-free test
        for fan-outs (the per-frame check that re-challenges is _mobile_authed)."""
        return self.mfa_ok and time.time() < self.auth_until

    @classmethod
    def next_mobile_id(cls):
        with cls._seq_lock:
            cls._seq += 1
            return f"m{cls._seq}"

    def _backlogged(self):
        """True (and the conn is dropped) when the peer has stopped reading —
        more than SEND_BACKLOG_MAX bytes sit unsent in the kernel. Checked
        before every write so a dead reader can't park the writer's thread."""
        if self.sock is None:
            return False
        n = _outq_bytes(self.sock)
        if n <= SEND_BACKLOG_MAX + self.bulk_credit:
            return False
        print(f"[relay] {self.role} {self.ident} stopped reading "
              f"({n} bytes unsent), dropping", flush=True)
        self._mark_dead()
        return True

    def send_json(self, obj):
        self.send_text(json.dumps(obj))

    def send_text(self, text):
        if self.dead or self._backlogged():
            return
        try:
            fleet_ws.ws_send(self.wfile, self.lock, text, opcode=0x1)
        except Exception:
            self._mark_dead()

    def send_binary(self, data):
        """Forward a raw binary frame (PTY bytes) unchanged. Servers MUST NOT mask."""
        if self.dead or self._backlogged():
            return
        try:
            fleet_ws.ws_send(self.wfile, self.lock, data, opcode=0x2)
        except Exception:
            self._mark_dead()

    def ping(self):
        if self.dead or self._backlogged():
            return
        try:
            fleet_ws.ws_send(self.wfile, self.lock, b"", opcode=0x9)
        except Exception:
            self._mark_dead()

    def _mark_dead(self):
        """A send failed: this conn is done. Close the socket too, so the handler
        read thread unblocks (running the drop_* path) and the peer sees FIN
        instead of an ESTAB socket that has silently stopped carrying frames —
        a peer with no read timeout would otherwise starve on it forever (the
        controller did, freezing the PM's world for days)."""
        self.dead = True
        self.close()

    def close(self):
        """Tear down the underlying socket so a parked read thread unblocks and
        the peer notices it's been dropped (and a real worker reconnects). Used by
        the staleness reaper on a half-open connection that won't error on its own.

        shutdown() on the raw socket, not wfile.close(): the socket fd is shared
        by the handler's rfile/wfile makefile objects, so closing wfile alone
        leaves the TCP connection fully open (observed live: a superseded __ctl__
        conn stayed ESTAB, its peer reading it, through a wfile-only close)."""
        try:
            if self.sock is not None:
                self.sock.shutdown(socket.SHUT_RDWR)   # both ends unblock now
        except OSError:
            pass
        try:
            self.wfile.close()
        except Exception:
            pass


class Relay:
    def __init__(self):
        self.workers = {}   # machine_id -> Conn
        self.mobiles = {}   # mobile_id  -> Conn
        self.lock = threading.Lock()
        self.uploads = {}   # upload_id -> {"event":Event, "result":dict|None}
        self._upload_quota = {}   # session token -> (window_start, bytes) — upload_quota_ok
        self.upload_seq = 0
        self.push_subs = load_push_subs()   # phone Web Push subscriptions (opaque)
        self.prefs = load_prefs()           # {"inactive":[machineId,…]} — see load_prefs
        self.todos = load_todos()           # ☑ {ironId: [item,…]} — see todo_apply

    # ── image upload bridge (HTTP POST → worker over WS → harness → back) ─────
    def upload_quota_ok(self, key, nbytes):
        """Account `nbytes` against `key`'s rolling window; False once the
        window's total would pass UPLOAD_QUOTA (the bytes are not counted)."""
        now = time.time()
        with self.lock:
            start, used = self._upload_quota.get(key, (now, 0))
            if now - start > UPLOAD_QUOTA_WINDOW:
                start, used = now, 0
            if used + nbytes > UPLOAD_QUOTA:
                self._upload_quota[key] = (start, used)
                return False
            self._upload_quota[key] = (start, used + nbytes)
            # keep the table from growing with dead sessions
            if len(self._upload_quota) > 256:
                for k in [k for k, (st, _) in self._upload_quota.items()
                          if now - st > UPLOAD_QUOTA_WINDOW]:
                    self._upload_quota.pop(k, None)
        return True

    def new_upload(self):
        with self.lock:
            self.upload_seq += 1
            uid = f"u{self.upload_seq}"
            ev = threading.Event()
            self.uploads[uid] = {"event": ev, "result": None}
        return uid, ev

    def finish_upload(self, uid, result):
        with self.lock:
            slot = self.uploads.get(uid)
        if slot:
            slot["result"] = result
            slot["event"].set()

    def take_upload(self, uid):
        with self.lock:
            return self.uploads.pop(uid, None)

    # ── roster ──────────────────────────────────────────────────────────────
    def roster(self):
        with self.lock:
            return [{"id": w.ident, "host": w.host, "kind": w.kind,
                     "online": not w.dead,
                     "lastSeen": int(w.last_seen), "stats": w.stats}
                    for w in self.workers.values()]

    # What the save_* functions call for the current state (under their own lock).
    def _prefs_copy(self):
        with self.lock:
            return dict(self.prefs)

    def _push_copy(self):
        with self.lock:
            return list(self.push_subs)

    # ── prefs (active machines) ─────────────────────────────────────────────
    # Always delivered BEFORE the first roster: the page starts its per-machine
    # E2E handshakes (and therefore its passkey prompts) off the `machines`
    # frame, so a roster that arrives first would unlock boxes the user had
    # switched off — the exact prompt storm this feature exists to stop.
    def _prefs_msg(self):
        with self.lock:
            return {"type": "prefs",
                    "inactive": list(self.prefs.get("inactive") or []),
                    "irons": list(self.prefs.get("irons") or [])}

    def _send_prefs(self, conn):
        conn.send_json(self._prefs_msg())
        conn.send_json(self._todos_msg())   # ☑ right behind the irons it belongs to

    # ── ☑ per-iron to-do lists ───────────────────────────────────────────────
    def _todos_msg(self):
        with self.lock:
            return {"type": "todos", "todos": {k: [dict(i) for i in v]
                                               for k, v in self.todos.items()}}

    def broadcast_todos(self):
        msg = self._todos_msg()
        with self.lock:
            mobiles = list(self.mobiles.values())
        for m in mobiles:
            if m.authed():
                m.send_json(msg)

    def todo_apply(self, iron, op, text="", ref="", ids=None, key="", via=""):
        """One op on one iron's list (fleet/todo_store.apply_op), persisted and
        fanned out. The iron must exist in prefs — a list for a deleted iron
        is refused, not created."""
        with self.lock:
            known = {i["id"] for i in (self.prefs.get("irons") or [])}
            if iron not in known:
                return False, "no such iron", None
            changed, msg, item = todo_store.apply_op(self.todos, iron, op, text=text, ref=ref,
                                                     ids=ids, key=key, via=via)
        if changed:
            save_todos(lambda: self._todos_msg()["todos"])
            self.broadcast_todos()
        return changed, msg, item

    def todo_items(self, iron):
        with self.lock:
            return [dict(i) for i in self.todos.get(iron) or []]

    def _todos_prune(self):
        """Called under self.lock after an irons write: a deleted iron takes
        its list with it (the page can't show it and nothing can add to it)."""
        known = {i["id"] for i in (self.prefs.get("irons") or [])}
        gone = [k for k in self.todos if k not in known]
        for k in gone:
            self.todos.pop(k, None)
        return bool(gone)

    def broadcast_prefs(self):
        """Fan the set to every authed mobile so unchecking on the phone lands on
        the desktop too (this is why prefs live here and not in localStorage)."""
        msg = self._prefs_msg()
        with self.lock:
            mobiles = list(self.mobiles.values())
        for m in mobiles:
            if m.authed():
                m.send_json(msg)

    def broadcast_roster(self):
        # Authed mobiles only: a socket parked at the passkey gate must not see
        # machine ids/hosts/stats (it used to — the roster leaked pre-auth).
        # After authOk the roster is sent to that connection explicitly.
        msg = {"type": "machines", "machines": self.roster()}
        self._dump_roster(msg["machines"])
        with self.lock:
            mobiles = list(self.mobiles.values())
        for m in mobiles:
            if m.authed():
                m.send_json(msg)

    def _dump_roster(self, machines):
        """Best-effort write of the roster for shipcheck (see ROSTER_FILE).
        Under a lock: the tmp name is per-process, not per-thread, and two
        overlapping writes of different lengths left a torn file behind."""
        with _roster_lock:
            try:
                tmp = ROSTER_FILE.with_name(ROSTER_FILE.name + f".tmp{os.getpid()}")
                tmp.write_text(json.dumps({"ts": int(time.time()), "machines": machines,
                                           "expected": sorted(WORKER_ALLOW)}))
                os.chmod(tmp, 0o600)
                os.replace(tmp, ROSTER_FILE)
            except OSError:
                pass

    # ── worker lifecycle ────────────────────────────────────────────────────
    def add_worker(self, conn):
        with self.lock:
            old = self.workers.get(conn.ident)
            if old and old is not conn:
                old.dead = True  # a reconnect supersedes the stale connection
            else:
                old = None
            self.workers[conn.ident] = conn
            subs = list(self.push_subs)
        if old:
            # Close outside the lock (as add_mobile does): the old handler
            # thread otherwise parks on its dead socket for up to 90s.
            old.close()
        print(f"[relay] worker online: {conn.ident} ({conn.host}) [{conn.peer}]", flush=True)
        self.broadcast_roster()
        # Hand the worker the current push subscriptions so it can ring the phone
        # for its sessions (it caches them; new ones arrive via pushSub below).
        # Empty too: a worker that was away when alerts went off still holds
        # the old list.
        conn.send_json({"type": "pushSubs", "subs": subs})

    def drop_worker(self, conn):
        with self.lock:
            mine = self.workers.get(conn.ident) is conn
            if mine:
                del self.workers[conn.ident]
        if not mine:
            # A superseded connection finally exiting: its machine is ONLINE on
            # the newer one — don't log "offline" or pulse the roster for it.
            return
        print(f"[relay] worker offline: {conn.ident} [{conn.peer}]", flush=True)
        self.broadcast_roster()

    # ── mobile lifecycle ────────────────────────────────────────────────────
    def add_mobile(self, conn):
        # Cap sockets parked at the passkey gate. Real phones auth within a
        # second (stored session token) or after one Face ID; a pile of
        # never-authing sockets is abuse. Global, not per-IP: the whole fleet
        # and every phone share one home IP behind nginx.
        with self.lock:
            parked = sum(1 for m in self.mobiles.values()
                         if not m.dead and not m.authed())
            full = not conn.authed() and parked >= MAX_UNAUTH
            old = None
            if not full:
                old = self.mobiles.get(conn.ident)
                if old and old is not conn:
                    old.dead = True
                self.mobiles[conn.ident] = conn
        if full:
            conn.send_json({"type": "error", "error": "too many unauthenticated connections"})
            conn.dead = True
            conn.close()
            return
        if old and old is not conn:
            # Close outside the lock: unblocks the old handler thread (else it
            # parks forever — only fixed idents like __ctl__ ever collide; a
            # browser gets a fresh m<seq> per dial and never lands here).
            old.close()
        print(f"[relay] mobile online: {conn.ident} [{conn.peer}]", flush=True)
        if conn.mfa_ok:
            self._send_prefs(conn)
            conn.send_json({"type": "machines", "machines": self.roster()})
        else:
            conn.send_json(self._auth_challenge(conn))

    def _auth_challenge(self, conn, reason=None):
        """Mint a single-use passkey challenge for this connection and describe
        what the browser needs (rpId + enrolled credential ids)."""
        challenge = new_challenge()
        remember_challenge(challenge)   # survives a socket flap mid-Face-ID
        creds = load_passkeys()
        msg = {"type": "authRequired", "method": "passkey", "challenge": challenge,
               "rpId": RP_ID, "credentialIds": [c["id"] for c in creds], "enrolled": bool(creds)}
        if reason:
            msg["reason"] = reason
        return msg

    def _mobile_authed(self, conn):
        """True only if the passkey factor is satisfied and not expired. Expiry is
        re-checked on every frame ('checked at each step'); a lapse re-prompts."""
        if conn.mfa_ok and time.time() < conn.auth_until:
            return True
        if not conn.mfa_ok:
            return False
        # was authed but the passkey session lapsed
        conn.mfa_ok = not REQUIRE_PASSKEY
        conn.send_json(self._auth_challenge(conn, reason="expired"))
        return conn.mfa_ok

    def drop_mobile(self, conn):
        with self.lock:
            current = self.mobiles.get(conn.ident) is conn
            if current:
                del self.mobiles[conn.ident]
            workers = list(self.workers.values())
        print(f"[relay] mobile offline: {conn.ident} [{conn.peer}]", flush=True)
        # tell every worker so it can tear down any harness link it opened for
        # this viewer (the proxy worker keeps one harness connection per mobile).
        # Skip if this conn was superseded by a reconnect under the same ident
        # (__ctl__): the ident is live again, and mobileGone would tear down the
        # NEW connection's harness links out from under it.
        if not current:
            return
        gone = {"type": "mobileGone", "mobile": conn.ident}
        for w in workers:
            w.send_json(gone)

    # ── routing ───────────────────────────────────────────────────────────────
    def from_mobile(self, mobile, frame):
        t = frame.get("type")

        # ── passkey second factor ─────────────────────────────────────────────
        if t == "auth":
            # Fast path: a still-valid session from a prior passkey auth — skips
            # Face ID on reconnects within the 7-day window.
            sess = frame.get("session")
            if sess:
                exp = session_valid(sess)
                if exp:
                    mobile.mfa_ok = True
                    mobile.auth_until = exp
                    mobile.send_json({"type": "authOk"})
                    self._send_prefs(mobile)
                    mobile.send_json({"type": "machines", "machines": self.roster()})
                else:
                    mobile.send_json(self._auth_challenge(mobile, reason="expired"))
                return
            # Passkey assertion path. The signed challenge may belong to a PRIOR
            # connection (iOS kills the socket while the Face ID sheet is up and
            # the answer arrives on the reconnect), so accept any challenge we
            # issued within CHALLENGE_TTL — single-use, consumed win or lose.
            cred = find_passkey(frame.get("id") or "")
            claimed = assertion_challenge(frame.get("clientDataJSON") or "")
            if not cred or not take_challenge(claimed):
                mobile.send_json({"type": "error", "error": "auth: unknown credential"})
                # re-challenge so the client falls back to a normal prompt instead
                # of hanging unauthed (e.g. a replayed frame whose challenge aged out)
                mobile.send_json(self._auth_challenge(mobile, reason="retry"))
                return
            pubkey = (int(cred["x"], 16), int(cred["y"], 16))
            ok, reason = webauthn.verify_assertion(
                pubkey, frame.get("clientDataJSON") or "", frame.get("authenticatorData") or "",
                frame.get("signature") or "", claimed, RP_ID, ORIGIN)
            if ok:
                mobile.mfa_ok = True
                mobile.auth_until = time.time() + SESSION_TTL
                tok, exp = new_session(SESSION_TTL)
                print(f"[relay] mobile authed: {mobile.ident}", flush=True)
                mobile.send_json({"type": "authOk", "session": tok, "expires": int(exp * 1000)})
                self._send_prefs(mobile)
                mobile.send_json({"type": "machines", "machines": self.roster()})
            else:
                print(f"[relay] mobile auth rejected ({reason}): {mobile.ident}", flush=True)
                mobile.send_json({"type": "error", "error": f"auth: {reason}"})
                mobile.send_json(self._auth_challenge(mobile, reason="retry"))
            return

        # App-level liveness probe (browser JS can't observe WS protocol pings, so
        # the page sends its own). Answered pre-auth: a page parked at the passkey
        # gate needs to unmask a dead-but-OPEN socket too, and a pong leaks nothing.
        if t == "ping":
            mobile.send_json({"type": "pong", "id": frame.get("id")})
            return

        # Everything else requires a satisfied (and unexpired) wallet factor.
        if not self._mobile_authed(mobile):
            return

        if t == "list":
            self._send_prefs(mobile)
            mobile.send_json({"type": "machines", "machines": self.roster()})
            return
        if t == "prefs":
            # The user checked/unchecked a machine, or edited irons. Store the
            # whole field (last writer wins — it's one human on one account, not
            # a CRDT) and echo it to EVERY authed mobile including the sender:
            # the sender treats the echo as the ack. The echo means applied here,
            # not on disk: a failed save is only logged (save_prefs) and the
            # change is lost at the next relay restart. Only fields PRESENT in
            # the frame are overwritten — an irons-only write must not blow away
            # the machines deny-list (the client sends them separately).
            # A present-but-non-list field is a buggy client, not an empty
            # list: sanitizing it to [] would delete every iron (or re-enable
            # every machine) on every device. Ignore it, loudly.
            junk = [f for f in ("inactive", "irons")
                    if f in frame and not isinstance(frame.get(f), list)]
            if junk:
                print(f"[relay] prefs write IGNORED non-list field(s): "
                      f"{', '.join(junk)}", flush=True)
            parts = []
            with self.lock:
                if isinstance(frame.get("inactive"), list):
                    self.prefs["inactive"] = clean_inactive(frame.get("inactive"))
                    parts.append(f"{len(self.prefs['inactive'])} machine(s) switched off")
                pruned = False
                if isinstance(frame.get("irons"), list):
                    self.prefs["irons"] = clean_irons(frame.get("irons"))
                    parts.append(f"{len(self.prefs['irons'])} iron(s)")
                    pruned = self._todos_prune()
            save_prefs(self._prefs_copy)
            self.broadcast_prefs()
            if pruned:
                save_todos(lambda: self._todos_msg()["todos"])
                self.broadcast_todos()
            print(f"[relay] prefs: {'; '.join(parts) or 'no-op write'}", flush=True)
            return
        if t == "todo":
            # ☑ one op on one iron's to-do list from the page (fleet mode). The
            # snapshot broadcast is the ack — same stance as prefs: it means
            # applied, and a failed save is only logged. A refused op (unknown
            # iron, empty text, full list) gets an `error` frame.
            changed, msg, _ = self.todo_apply(
                str(frame.get("iron") or ""), str(frame.get("op") or ""),
                text=frame.get("text") or "", ref=str(frame.get("id") or ""),
                ids=frame.get("ids") if isinstance(frame.get("ids"), list) else None,
                key=str(frame.get("key") or ""), via="page")
            if not changed and frame.get("op") not in ("clear", "order"):
                mobile.send_json({"type": "error", "error": f"todo: {msg}"})
            return
        if t == "skillsLib":
            # 📚 picker (fleet mode): the library straight from the store — one
            # list, same on every device and machine. Bodies included: a tap
            # attaches the skill to the next message.
            mobile.send_json({"type": "skillsLib", "skills": skills_lib()})
            return
        if t == "skillsRm":
            # ✕ in the picker: remove from the library (→ .trash, recoverable
            # by an admin). Reply with the fresh list so the modal repaints.
            err = skills_delete(str(frame.get("name") or ""))
            if err:
                mobile.send_json({"type": "error", "error": f"skillsRm: {err}"})
            mobile.send_json({"type": "skillsLib", "skills": skills_lib()})
            return
        if t == "pushSubscribe":
            # The phone enabled notifications: store its (opaque) Web Push
            # subscription and fan it out to every worker so they can ring it.
            # Dedupe by endpoint so re-enabling / reconnecting doesn't pile up.
            sub = frame.get("subscription")
            if not push_sub_ok(sub):
                mobile.send_json({"type": "error", "error": "pushSubscribe: needs an https endpoint"})
                return
            ep = sub["endpoint"]
            with self.lock:
                self.push_subs = [s for s in self.push_subs if s.get("endpoint") != ep]
                self.push_subs.append(sub)
                workers = list(self.workers.values())
                total = len(self.push_subs)
            save_push_subs(self._push_copy)
            for w in workers:
                w.send_json({"type": "pushSub", "sub": sub})
            mobile.send_json({"type": "pushOk"})
            print(f"[relay] push subscription stored ({total} total)", flush=True)
            return
        if t == "pushUnsubscribe":
            ep = (frame.get("endpoint") or "")
            with self.lock:
                self.push_subs = [s for s in self.push_subs if s.get("endpoint") != ep]
                subs_snapshot = list(self.push_subs)
                workers = list(self.workers.values())
            save_push_subs(self._push_copy)
            # Tell the workers too: they each cache the list and do the actual
            # ringing, so "alerts off" used to keep ringing until a worker
            # happened to reconnect. `pushSubs` replaces their cache.
            for w in workers:
                w.send_json({"type": "pushSubs", "subs": subs_snapshot})
            return
        if t == "toMachine":
            target = frame.get("machine")
            msg = frame.get("msg") or {}
            task = {"type": "task", "from": mobile.ident, "msg": msg}
            with self.lock:
                if target == "*":
                    targets = list(self.workers.values())
                else:
                    w = self.workers.get(target)
                    targets = [w] if w else []
            if not targets:
                mobile.send_json({"type": "error",
                                  "error": f"no such machine: {target}"})
                return
            for w in targets:
                w.send_json(task)
            return

    def from_worker_binary(self, worker, data):
        """A length-prefixed binary frame from a proxy worker: route the PTY
        bytes to one mobile, re-tagged with the source machine id."""
        if not data:
            return
        n = data[0]
        mobile_id = data[1:1 + n].decode("ascii", "replace")
        payload = data[1 + n:]
        with self.lock:
            m = self.mobiles.get(mobile_id)
        if not m or not m.authed():
            return
        mid = worker.ident.encode("ascii", "replace")
        m.send_binary(bytes([len(mid)]) + mid + payload)

    def from_worker(self, worker, frame):
        t = frame.get("type")
        if t == "reply":
            to = frame.get("to")
            out = {"type": "machineMsg", "machine": worker.ident,
                   "msg": frame.get("msg") or {}}
            with self.lock:
                m = self.mobiles.get(to)
            if m and m.authed():
                m.send_json(out)
            return
        if t == "stats":             # plaintext aggregate counts + sys stats for the roster
            st = {"projects": int(frame.get("projects") or 0),
                  "sessions": int(frame.get("sessions") or 0),
                  "active": int(frame.get("active") or 0)}
            sys = frame.get("sys")   # {cpu,ram,disk,gpu} — best-effort, may be absent
            if isinstance(sys, dict):
                st["sys"] = sys
            build = frame.get("build")   # {code,ttl,idle,started} — see header
            if isinstance(build, dict):
                st["build"] = {k: build.get(k) for k in ("code", "ttl", "idle", "started", "chan")}
            st["harnessBuild"] = frame.get("harnessBuild")
            old, worker.stats = worker.stats, st
            # Every worker reports every ~10 s. Fan the roster out only when a
            # browser would paint something different; write the file only when
            # something shipcheck reads moved. Whatever is skipped here rides
            # the PING_EVERY heartbeat roster (ping_loop), which always does both.
            if stats_shown(old) != stats_shown(st):
                self.broadcast_roster()
            elif stats_unshown(old) != stats_unshown(st):
                self._dump_roster(self.roster())
            return
        if t == "uploadResult":      # answer to a pending HTTP /upload
            self.finish_upload(frame.get("id"), frame)
            return

    # ── keepalive ──────────────────────────────────────────────────────────
    def ping_loop(self):
        while True:
            time.sleep(PING_EVERY)
            # This one thread does every ping, reap and heartbeat: a bad tick
            # must not end it.
            try:
                self._ping_tick()
            except Exception as e:
                print(f"[relay] ping tick failed: {type(e).__name__}: {e}", flush=True)

    def _ping_tick(self):
        now = time.time()
        with self.lock:
            conns = list(self.workers.values()) + list(self.mobiles.values())
        stale = []
        for c in conns:
            if (c.role == "mobile" and not c.authed()
                    and time.monotonic() - c.connected_at > UNAUTH_TTL):
                c.dead = True
                c.close()
                continue
            c.ping()
            # A half-open worker keeps accepting our pings into the kernel
            # buffer but never pongs back. If it's gone silent past the
            # threshold, reap it here — its blocking read thread may stay
            # parked until TCP finally breaks (minutes), and until then the
            # roster would keep showing it online and route frames into a
            # black hole. Workers only (don't evict a backgrounded phone).
            if c.role == "worker" and not c.dead and (now - c.last_seen) > STALE_AFTER:
                c.dead = True
                stale.append(c)
        for w in stale:
            print(f"[relay] worker stale ({int(now - w.last_seen)}s silent), dropping: {w.ident}", flush=True)
            self.drop_worker(w)   # removes from roster + broadcasts the change
            w.close()             # unblock its read thread / force a reconnect
        # Heartbeat roster: WS protocol pings are invisible to browser JS, so a
        # fleet page idling on the projects rung otherwise hears NOTHING at the
        # app level and can't tell a quiet link from a dead one (a page can sit
        # on a stale roster for hours — the "machine vanished while it was up"
        # bug). A roster every PING_EVERY gives every authed mobile a JS-visible
        # pulse, and converges any missed join/leave broadcast within one tick.
        self.broadcast_roster()


RELAY = Relay()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _q(self):
        return parse_qs(urlparse(self.path).query)

    def _serve_file(self, name, ctype):
        # The shared, mode-aware UI (index.html/favicon.png) lives either next to
        # relay.py (the flat box layout: ~/clawd-fleet/) or one level up (the
        # monorepo: clawd-harness/fleet/relay.py → clawd-harness/index.html).
        # Serve the first that exists so both layouts work.
        f = next((c for c in (HERE / name, HERE.parent / name) if c.exists()), None)
        if f is None:
            return self.send_error(404, "not found")
        body = f.read_bytes()
        # Mode flag for the shared, mode-aware UI: the harness serves index.html
        # untouched (direct mode); the relay injects this so the SAME page knows
        # to run in fleet mode (machines rung + passkey + toMachine wrapping).
        if name == "index.html":
            body = body.replace(b"<head>", b"<head><script>window.__FLEET__=true;</script>", 1)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_manifest(self):
        # PWA manifest for fleet mode. start_url is BARE (no ?t=) — fleet is
        # passkey-only (PASSKEY_ONLY), so the passkey is the sole credential and
        # there is no URL token to bake. The launched standalone window unlocks
        # with the passkey exactly like a browser tab does. (Direct mode bakes the
        # harness token instead — see server.py _serve_manifest.)
        man = {
            "name": "clawd-harness", "short_name": "clawd",
            "description": "Drive interactive Claude Code sessions from your phone.",
            "start_url": "/", "scope": "/", "display": "standalone",
            "orientation": "portrait-primary",
            "background_color": "#000000", "theme_color": "#000000",
            "icons": [
                {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
                {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
                {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png",
                 "purpose": "maskable"},
            ],
        }
        body = json.dumps(man).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/manifest+json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_aasa(self):
        # Apple fetches this (via its CDN, or directly for `?mode=developer`
        # builds) to let the native wrapper's web view use the fleet passkey.
        # Public by design: it names app ids, nothing secret. Must be plain
        # application/json with no redirect — nginx passes the path through.
        if not AASA_APPS:
            return self.send_error(404, "not found")
        body = json.dumps({"webcredentials": {"apps": AASA_APPS}}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    STT_WORDS_DOC = "stt-words.txt"
    STT_WORDS_MAX = 64 * 1024

    def _body_len(self):
        """Content-Length as an int, 0 if absent, None if it isn't a plain number."""
        raw = self.headers.get("Content-Length") or "0"
        return int(raw) if re.fullmatch(r"[0-9]{1,10}", raw) else None

    def _refuse_body(self):
        """Call before refusing a request whose body is still unread. Left on a
        kept-alive connection it would be parsed as the next request, so the
        connection ends here. A small body is read off first: closing on unread
        bytes resets the socket and can lose the reply."""
        self.close_connection = True
        n = self._body_len()
        if n and n <= 256 * 1024:
            self.rfile.read(n)

    def _mobile_http_ok(self, q):
        """The page's HTTP credential, same as /upload: the passkey session (`s=`)
        in PASSKEY_ONLY mode, else the mobile token (`t=`)."""
        if PASSKEY_ONLY:
            sess = q.get("s", [""])[0]
            return bool(sess and session_valid(sess))
        return _token_ok(q.get("t", [""])[0], MOBILE_TOKEN)

    def _todo_agent(self, q):
        """☑ a SESSION writing to (or reading) its iron's to-do list —
        `harness-todo` → its harness `/self/todo` → here, worker-token gated
        like /skills/put (fleet machines only; the page never calls this).
        The body names the project (name/repoUrl/kind/path + machine) because
        a session doesn't know its iron and the relay doesn't know projects:
        the key fold in fleet/projkey.py resolves it against the stored iron
        member keys. JSON reply: {ok, msg, iron:{id,title}?, list?}."""
        if not _token_ok(q.get("t", [""])[0], WORKER_TOKEN):
            self.close_connection = True
            return self.send_error(403, "denied")
        try:
            n = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > 64 * 1024:
            self.close_connection = True
            return self.send_error(413, "bad size")
        try:
            frame = json.loads(self.rfile.read(n).decode("utf-8"))
            assert isinstance(frame, dict)
        except Exception:
            return self._send_json({"ok": False, "msg": "bad request"}, 400)
        proj = frame.get("project") if isinstance(frame.get("project"), dict) else {}
        machine = str(frame.get("machine") or "")
        with RELAY.lock:
            irons = [dict(i) for i in (RELAY.prefs.get("irons") or [])]
        iron = projkey.iron_for_project(irons, machine, proj)
        if not iron:
            return self._send_json({"ok": False, "iron": None,
                                    "msg": f"{proj.get('name') or 'this project'} isn't in any iron — "
                                           "no iron to-do list to write to"})
        op = str(frame.get("op") or "list")
        if op == "list":
            items = RELAY.todo_items(iron["id"])
            return self._send_json({"ok": True, "iron": {"id": iron["id"], "title": iron["title"]},
                                    "msg": todo_store.render(items, all_=bool(frame.get("all"))),
                                    "list": items})
        if op == "order":
            return self._send_json({"ok": False, "msg": "order is the operator's, not an agent's"}, 403)
        key = projkey.project_key(machine, proj)
        changed, msg, item = RELAY.todo_apply(iron["id"], op, text=frame.get("text") or "",
                                              ref=str(frame.get("ref") or ""), key=key, via="agent")
        print(f"[relay] todo {op} on {iron['title']!r} by {machine or '?'}: {msg[:80]}", flush=True)
        return self._send_json({"ok": changed, "iron": {"id": iron["id"], "title": iron["title"]},
                                "msg": msg, "item": item})

    def _todo_bridge(self, method, q):
        """☑ todo.atg.link's window onto the iron lists (see TODO_BRIDGE_FILE).
        GET → {irons:[{id,title,items}]} in the operator's iron order, empty
        irons included (so an add can land on one). POST {iron, op, text?,
        ref?, ids?} → one todo_store op, applied + broadcast exactly like a
        page tap, via="todo". Bridge-token gated; no token → 404."""
        tok = _todo_bridge_token()
        if not tok:
            self.close_connection = True
            return self.send_error(404, "denied")
        if not _token_ok(q.get("t", [""])[0], tok):
            self.close_connection = True
            return self.send_error(403, "denied")
        if method == "GET":
            with RELAY.lock:
                irons = [dict(i) for i in (RELAY.prefs.get("irons") or [])]
                lists = {k: [dict(i) for i in v] for k, v in RELAY.todos.items()}
            return self._send_json({"irons": [{"id": i["id"], "title": i["title"],
                                               "items": lists.get(i["id"], [])}
                                              for i in irons]})
        try:
            n = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > 64 * 1024:
            self.close_connection = True
            return self.send_error(413, "bad size")
        try:
            frame = json.loads(self.rfile.read(n).decode("utf-8"))
            assert isinstance(frame, dict)
        except Exception:
            return self._send_json({"ok": False, "msg": "bad request"}, 400)
        ids = frame.get("ids") if isinstance(frame.get("ids"), list) else None
        changed, msg, item = RELAY.todo_apply(str(frame.get("iron") or ""), str(frame.get("op") or ""),
                                              text=frame.get("text") or "",
                                              ref=str(frame.get("ref") or ""), ids=ids, via="todo")
        return self._send_json({"ok": changed, "msg": msg, "item": item})

    def _stt_words(self, method, q):
        """🎤 the shared dictation word list — ONE file (`stt-words.txt` on the doc
        shelf) read and written by the harness page here, and read by
        clawd-dictate on the Mac / the phone keyboard with a fleet-docs credential.
        GET → text/plain (empty if none yet); POST → replace. Page-gated like
        /upload; the list is words, never a secret."""
        if not self._mobile_http_ok(q):
            self.close_connection = True
            return self.send_error(403, "denied")
        if method == "POST":
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,7}", lengths[0]):
                self.close_connection = True
                return self._send_json({"error": "one valid Content-Length required"}, 400)
            n = int(lengths[0])
            if n > self.STT_WORDS_MAX:
                self._refuse_body()
                return self._send_json({"error": "word list too large"}, 413)
            self.connection.settimeout(15)
            body = self.rfile.read(n)
            if len(body) != n:
                self.close_connection = True
                return self._send_json({"error": "incomplete request body"}, 400)
            try:
                body.decode("utf-8")
            except UnicodeDecodeError:
                return self._send_json({"error": "text only"}, 400)
            try:
                DOCS.put(self.STT_WORDS_DOC, body)
            except docs_store.DocError as e:
                return self._send_json({"error": str(e)}, e.status)
            return self._send_json({"ok": True, "size": n})
        try:
            body = DOCS.get(self.STT_WORDS_DOC)
        except docs_store.DocError:
            body = b""
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        return self.wfile.write(body)

    def _pm_session_ok(self):
        """The /pm surface is gated by the same passkey session as everything else:
        the browser stores the session token (issued on passkey success) in a
        `pmt` cookie scoped to /pm, so even the debug iframe's calls carry it.
        Returns True iff a valid, unexpired session token is present."""
        if not REQUIRE_PASSKEY:
            return True
        raw = self.headers.get("Cookie", "") or ""
        tok = ""
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "pmt":
                tok = v
                break
        return bool(tok) and session_valid(tok) is not None

    def _proxy_pm(self, method):
        """Reverse-proxy /pm/* → the co-located controller (CONTROLLER_PORT). Gated
        by the passkey session (see _pm_session_ok). 401 unauthed, 502 if down."""
        if not self._pm_session_ok():
            self._refuse_body()
            return self._send_json({"error": "unauthorized — unlock with your passkey first"}, 401)
        sub = self.path[len("/pm"):] or "/"
        return self._to_controller(method, sub, 300)

    def _voice(self, method, path):
        """🎙 /notes* → the controller's voice notes (controller/voicenotes.py).
        Bearer token, never in the URL."""
        tok = _voice_token()
        auth = self.headers.get("Authorization", "")
        if not tok or (method, path) not in VOICE_ROUTES:
            self._refuse_body()
            return self._send_json({"error": "not found"}, 404)
        if not _token_ok(auth, "Bearer " + tok):
            self._refuse_body()
            return self._send_json({"error": "denied"}, 403)
        if not VOICE_RATE.allow("voice"):
            self._refuse_body()
            return self._send_json({"error": "slow down"}, 429)
        query = self.path.partition("?")[2]
        return self._to_controller(method, "/api" + path + ("?" + query if query else ""), 60)

    def _to_controller(self, method, sub, timeout):
        import urllib.error
        import urllib.request
        url = f"http://127.0.0.1:{CONTROLLER_PORT}{sub}"
        headers, body = {}, None
        if method == "POST":
            n = self._body_len()
            if n is None or n > MAX_UPLOAD:
                self.close_connection = True
                return self._send_json({"error": "bad Content-Length" if n is None else "body too large"},
                                       400 if n is None else 413)
            body = self.rfile.read(n) if n else b""
            ct = self.headers.get("Content-Type")
            if ct:
                headers["Content-Type"] = ct
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data, ctype, code = r.read(), r.headers.get("Content-Type", "application/octet-stream"), r.status
        except urllib.error.HTTPError as e:
            data, ctype, code = e.read(), e.headers.get("Content-Type", "application/json"), e.code
        except Exception as e:
            data, ctype, code = json.dumps({"error": f"controller offline: {e}"}).encode(), "application/json", 502
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _docs_request(self, method, path, q):
        # No keep-alive/body ambiguity on this small HTTP surface. Auth before
        # reading bytes, with at most eight concurrent docs handlers fleet-wide.
        self.close_connection = True
        if not DOCS_SLOTS.acquire(blocking=False):
            return self._docs_response({"error": "doc store busy"}, 429)
        try:
            if not DOCS_GLOBAL_RATE.allow("all"):
                return self._docs_response({"error": "doc store rate limit"}, 429)
            auth = self.headers.get_all("Authorization", [])
            if len(auth) != 1 or not auth[0].startswith("Bearer ") or "t" in q:
                return self._docs_response({"error": "bearer credential required"}, 403)
            identity = DOCS_CREDENTIALS.authenticate(auth[0][7:])
            if identity is None:
                return self._docs_response({"error": "denied"}, 403)
            if not DOCS_RATE.allow(identity["id"]):
                return self._docs_response({"error": "agent rate limit"}, 429)
            routes = {("GET", "/docs/list"): "read", ("GET", "/docs/get"): "read",
                      ("POST", "/docs/put"): "write", ("POST", "/docs/rm"): "delete"}
            operation = routes.get((method, path))
            if operation is None:
                return self._docs_response({"error": "unsupported doc operation"}, 405)
            if not DOCS_CREDENTIALS.allowed(identity, operation):
                return self._docs_response({"error": "permission denied"}, 403)
            if path == "/docs/list":
                return self._docs_response({"docs": [d for d in DOCS.list()
                    if DOCS_CREDENTIALS.allowed(identity, "read", d["name"])]})
            names = q.get("name", [])
            if len(names) != 1:
                raise docs_store.DocError("exactly one doc name required")
            name = names[0]
            DOCS.validate(name)
            if not DOCS_CREDENTIALS.allowed(identity, operation, name):
                return self._docs_response({"error": "permission denied"}, 403)
            if method == "POST":
                lengths = self.headers.get_all("Content-Length", [])
                if self.headers.get_all("Transfer-Encoding"):
                    raise docs_store.DocError("transfer encoding is not supported")
                if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
                    raise docs_store.DocError("one valid Content-Length required")
                n = int(lengths[0])
                if n > MAX_DOC_BYTES:
                    raise docs_store.DocError("doc too large", 413)
                if path == "/docs/rm" and n:
                    raise docs_store.DocError("remove requires an empty body")
                self.connection.settimeout(15)
                body = self.rfile.read(n)
                if len(body) != n:
                    raise docs_store.DocError("incomplete request body")
            if path == "/docs/get":
                return self._docs_response(DOCS.get(name), name=name)
            if path == "/docs/put":
                DOCS.put(name, body)
                result = {"ok": True, "name": name, "size": len(body)}
            else:
                DOCS.delete(name)
                result = {"ok": True, "removed": name}
            print(f"[relay] docs {operation}: agent={identity['id']} name={name}", flush=True)
            return self._docs_response(result)
        except docs_store.DocError as e:
            return self._docs_response({"error": str(e)}, e.status)
        except TimeoutError:
            return self._docs_response({"error": "request body timed out"}, 408)
        except OSError:
            # Filesystem exception strings can reveal paths; keep them private.
            return self._docs_response({"error": "doc store unavailable"}, 503)
        finally:
            DOCS_SLOTS.release()

    def _docs_response(self, data, code=200, name=None):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/octet-stream" if name else "application/json")
        if name:
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
        self.send_header("Content-Security-Policy", "sandbox; default-src 'none'; frame-ancestors 'none'; base-uri 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(body)))
        if code == 429:
            self.send_header("Retry-After", "5")
        self.end_headers()
        self.wfile.write(body)

    # (No web enrollment: the passkey public key is provisioned by an admin into
    # .clawd-fleet.passkeys.json — see docs/fleet/DEPLOY.md. Verification only.)

    def do_GET(self):
        q = self._q()
        path = self.path.split("?")[0]
        # Serve the fleet mobile UI. The page then dials /ws as a mobile and
        # unlocks with the passkey.
        if path == "/" or path == "/index.html":
            return self._serve_file("index.html", "text/html; charset=utf-8")
        if path == "/favicon.png":
            return self._serve_file("favicon.png", "image/png")
        if path == "/logo-ui.png":
            return self._serve_file("logo-ui.png", "image/png")
        if path == "/manifest.webmanifest":
            return self._serve_manifest()
        if path == "/.well-known/apple-app-site-association":
            return self._serve_aasa()
        if path == "/sw.js":
            return self._serve_file("sw.js", "text/javascript; charset=utf-8")
        if path in ("/icon-180.png", "/icon-192.png", "/icon-512.png"):
            return self._serve_file(path.lstrip("/"), "image/png")
        if path == "/push/vapidPublicKey":
            # Public key — safe to serve unauthenticated; it's what the phone
            # subscribes with. Empty string if push isn't provisioned on this box.
            body = json.dumps({"key": vapid_public_key()}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return self.wfile.write(body)
        if path == "/pm" or path.startswith("/pm/"):
            return self._proxy_pm("GET")
        # Fleet skills library (worker-token gated; see the skills section up top).
        if path in ("/skills/manifest", "/skills/get", "/skills/lib"):
            if not _token_ok(q.get("t", [""])[0], WORKER_TOKEN):
                self.close_connection = True
                return self.send_error(403, "denied")
            if path == "/skills/manifest":
                return self._send_json({"skills": skills_manifest()})
            if path == "/skills/lib":
                # the picker payload (bodies included) — the direct-mode
                # harness proxies its 📚 through this
                return self._send_json({"skills": skills_lib()})
            name = q.get("name", [""])[0]
            if not SKILL_NAME_RE.match(name):
                return self._send_json({"error": "bad skill name"}, 400)
            with _skills_lock:
                d = SKILLS_DIR / name
                if not d.is_dir():
                    return self._send_json({"error": "no such skill"}, 404)
                files = _skill_files(d)
            return self._send_json({"name": name,
                                    "files": {p: base64.b64encode(b).decode()
                                              for p, b in files.items()}})
        if path.startswith("/docs/"):
            return self._docs_request("GET", path, q)
        if path == "/stt/words":
            return self._stt_words("GET", q)
        if path == "/notes" or path.startswith("/notes/"):
            return self._voice("GET", path)
        if path == "/todo/bridge":
            return self._todo_bridge("GET", q)
        if path != "/ws":
            return self.send_error(404, "not found")
        up = (self.headers.get("Upgrade", "").lower() == "websocket")
        if not up:
            return self.send_error(400, "expected websocket")
        role = q.get("role", ["mobile"])[0]
        # Closed set. Conn() treats every non-mobile role as pre-authed (workers
        # and the controller are token-gated above/below), so an arbitrary role
        # string used to land in the mobile path with the passkey gate already
        # satisfied (2026-09-09 review). Anything else is refused before upgrade.
        if role not in ("mobile", "worker", "controller"):
            self.close_connection = True
            return self.send_error(403, "bad role")
        # The trusted PM controller (box-resident): a strong shared token, then it
        # joins as a pre-authed mobile under the reserved ident so the existing
        # toMachine/machineMsg routing carries its (plaintext, trusted) control.
        if role == "controller":
            if not (CONTROLLER_TOKEN and _token_ok(q.get("t", [""])[0], CONTROLLER_TOKEN)):
                return self.send_error(403, "bad controller token")
            return self._serve_ws("controller", CTL_IDENT, "", "machine")
        # The worker token gates machine registration. The mobile's sole credential
        # is the passkey (PASSKEY_ONLY → no mobile token; the passkey gate runs after
        # connect, and the worker re-verifies authoritatively over the E2E channel).
        expected = WORKER_TOKEN if role == "worker" else MOBILE_TOKEN
        if (role == "worker" or not PASSKEY_ONLY) and not _token_ok(q.get("t", [""])[0], expected):
            return self.send_error(403, "bad token")
        if role == "worker":
            ident = q.get("machine", [""])[0]
            if not ident:
                return self.send_error(400, "worker needs ?machine=")
            if WORKER_ALLOW and ident not in WORKER_ALLOW:
                print(f"[relay] rejected worker not in allowlist: {ident}", flush=True)
                return self.send_error(403, "machine not allowed")
            host = q.get("host", [""])[0]
            kind = q.get("kind", ["machine"])[0] or "machine"
        else:
            ident = Conn.next_mobile_id()
            host = ""
            kind = "machine"
        self._serve_ws(role, ident, host, kind)

    def do_POST(self):
        # Image-upload bridge: the mobile POSTs image bytes here for a given
        # machine; we forward to that worker over its WS, which POSTs to its LOCAL
        # harness /upload and returns {path,name}. The path is local to the worker
        # machine — exactly where that session's claude will Read it.
        q = self._q()
        path = self.path.split("?")[0]
        if path.startswith("/pm/"):
            return self._proxy_pm("POST")
        if path == "/skills/put":
            # Publish (or delete) one skill in the fleet library. Worker-token
            # gated like the GETs — `skillput` runs on fleet machines only.
            if not _token_ok(q.get("t", [""])[0], WORKER_TOKEN):
                self.close_connection = True
                return self.send_error(403, "denied")
            try:
                n = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                n = 0
            if n > MAX_UPLOAD:
                self.close_connection = True
                return self.send_error(413, "skill too large")
            body = self.rfile.read(n) if n > 0 else b""
            try:
                frame = json.loads(body.decode("utf-8"))
                name = frame.get("name", "")
                if frame.get("delete"):
                    err = skills_delete(name)
                else:
                    files = {p: base64.b64decode(b64)
                             for p, b64 in (frame.get("files") or {}).items()}
                    err = skills_put(name, files)
            except Exception as e:
                err = f"bad request: {e}"
            if err:
                return self._send_json({"error": err}, 400)
            return self._send_json({"ok": True, "skills": skills_manifest()})
        if path.startswith("/docs/"):
            return self._docs_request("POST", path, q)
        if path == "/stt/words":
            return self._stt_words("POST", q)
        if path == "/notes" or path.startswith("/notes/"):
            return self._voice("POST", path)
        if path == "/todo/agent":
            return self._todo_agent(q)
        if path == "/todo/bridge":
            return self._todo_bridge("POST", q)
        if path != "/upload":
            self.close_connection = True
            return self.send_error(404, "denied")
        # Credential: the passkey session token (`s=`, what authOk handed the
        # page and it keeps for 7 days) in PASSKEY_ONLY mode, else the mobile
        # token. Until 2026-09-09 PASSKEY_ONLY checked nothing here — anyone
        # who knew a machine id could push bytes into its uploads dir.
        if PASSKEY_ONLY:
            sess = q.get("s", [""])[0]
            if not (sess and session_valid(sess)):
                self.close_connection = True
                return self.send_error(403, "denied")
            quota_key = sess
        else:
            if not _token_ok(q.get("t", [""])[0], MOBILE_TOKEN):
                self.close_connection = True
                return self.send_error(403, "denied")
            quota_key = "token"
        try:
            n = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            self.close_connection = True
            return self.send_error(400, "invalid content length")
        if n > MAX_UPLOAD:
            # Refuse oversized bodies up front; don't read them into memory.
            self.close_connection = True
            return self.send_error(413, "upload too large")
        # Charged only after the size check: an oversized request we were
        # always going to refuse used to burn the caller's upload window.
        if not RELAY.upload_quota_ok(quota_key, n):
            self.close_connection = True
            return self.send_error(429, "upload quota exceeded")
        body = self.rfile.read(n) if n > 0 else b""   # always drain to keep the stream aligned
        machine = q.get("machine", [""])[0]
        with RELAY.lock:
            w = RELAY.workers.get(machine)
        if not w:
            return self.send_error(502, "no such machine")
        if not body:
            return self.send_error(400, "empty body")
        ctype = self.headers.get("Content-Type", "application/octet-stream")
        uid, ev = RELAY.new_upload()
        frame = json.dumps({"type": "upload", "id": uid, "ctype": ctype,
                            "data": base64.b64encode(body).decode()})
        # Credit the frame against the backlog cap until the worker answers
        # (it read it) or the wait lapses (then a stalled worker trips as before).
        with w.credit_lock:
            w.bulk_credit += len(frame)
        try:
            w.send_text(frame)
            # send_text returns quietly on a dead/backlogged link — don't sit
            # out the full 35s for an answer that can't come.
            ok = False if w.dead else ev.wait(timeout=35)
        finally:
            with w.credit_lock:
                w.bulk_credit -= len(frame)
        slot = RELAY.take_upload(uid)
        result = slot["result"] if slot else None
        if not ok or not result or not result.get("ok"):
            err = (result or {}).get("error", "upload timed out")
            return self.send_error(502, f"upload failed: {err}")
        payload = json.dumps({"path": result.get("path"),
                              "name": result.get("name")}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _serve_ws(self, role, ident, host, kind="machine"):
        # Pings keep healthy links active. Bound blocked writes too, so a peer
        # that stops reading cannot stall the shared heartbeat indefinitely.
        self.connection.settimeout(90)
        key = self.headers.get("Sec-WebSocket-Key", "")
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", fleet_ws.server_accept_headers(key))
        self.end_headers()
        self.close_connection = True

        conn = Conn(self.wfile, role, ident, host, kind,
                    peer="%s:%s" % self.client_address[:2], sock=self.connection)
        # Mobiles only ever send small JSON; an oversize frame from one is
        # abuse and drops the socket (ws_read_message → None).
        max_len = fleet_ws.MAX_MESSAGE if role != "mobile" else MOBILE_MAX_MESSAGE
        if role == "worker":
            RELAY.add_worker(conn)
        else:
            RELAY.add_mobile(conn)
        budget_start, budget_used = time.monotonic(), 0
        try:
            while True:
                try:
                    msg = fleet_ws.ws_read_message(self.rfile, max_len=max_len)
                except Exception:
                    break
                if msg is None:
                    break
                if role == "mobile" and not conn.authed():
                    now = time.monotonic()
                    if now - budget_start >= 10:
                        budget_start, budget_used = now, 0
                    budget_used += 1
                    if budget_used > 30:
                        break
                kind, data = msg
                if kind == "close":
                    break
                if kind == "ping":
                    try:
                        fleet_ws.ws_send(self.wfile, conn.lock, data, opcode=0xA)
                    except Exception:
                        break
                    continue
                if kind == "pong":
                    conn.last_seen = time.time()
                    continue
                conn.last_seen = time.time()
                if kind == 0x2:  # binary PTY frame (only workers send these)
                    if role == "worker":
                        RELAY.from_worker_binary(conn, data)
                    continue
                try:
                    frame = json.loads(data.decode("utf-8"))
                except Exception:
                    continue
                if not isinstance(frame, dict):
                    continue
                # One malformed frame must not tear down the connection (and
                # with it every tunneled session this peer is carrying).
                try:
                    if role == "worker":
                        RELAY.from_worker(conn, frame)
                    else:
                        RELAY.from_mobile(conn, frame)
                except Exception as e:
                    print(f"[relay] {role} dispatch error on "
                          f"{frame.get('type')!r}: {type(e).__name__}: {e}",
                          flush=True)
        finally:
            conn.dead = True
            if role == "worker":
                RELAY.drop_worker(conn)
            else:
                RELAY.drop_mobile(conn)


class ThreadingHTTPServer(ThreadingMixIn, TCPServer):
    daemon_threads = True
    allow_reuse_address = True
    # Bound handler threads even before HTTP headers or a WS role arrive.
    _slots = threading.BoundedSemaphore(256)

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(15)
        return sock, address

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address):
        # A peer that vanished mid-response (worker socket flap, phone
        # backgrounded) makes http.server's final wfile.flush() raise. That's
        # routine churn, not an incident — the full-traceback default buried
        # the journal in noise (dozens/day) and hid real errors during the
        # 2026-07 passkey-storm forensics. Anything else still prints whole.
        exc = sys.exc_info()[1]
        if isinstance(exc, (ValueError, ConnectionError, TimeoutError)):
            print(f"[relay] dropped link to {client_address}: {exc}", flush=True)
            return
        super().handle_error(request, client_address)


def raise_fd_limit(target=10240):
    """systemd defaults the soft NOFILE limit to 1024 — the relay holds an fd per
    worker + per mobile and is the single point of failure for the whole fleet.
    Raise the soft limit up front; best-effort (never fatal)."""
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
    threading.Thread(target=RELAY.ping_loop, daemon=True).start()
    _todo_bridge_token()   # mint at boot: clawd-todo reads the file before any request
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    print(f"[relay] listening on ws://{BIND}:{PORT}/ws  (token required)", flush=True)
    # Never print the token: the relay runs on a shared box and its stdout lands
    # in the systemd journal, which is a leak. Show only that auth is configured.
    print(f"[relay]   worker url: ws://<host>:{PORT}/ws?role=worker&machine=<id>&t=<WORKER_TOKEN>", flush=True)
    print(f"[relay]   doc store: {DOCS_DIR} (per-agent bearer credentials)", flush=True)
    if PASSKEY_ONLY:
        print(f"[relay]   mobile url: ws://<host>:{PORT}/ws?role=mobile   (PASSKEY-ONLY — no token)", flush=True)
    else:
        print(f"[relay]   mobile url: ws://<host>:{PORT}/ws?role=mobile&t=<MOBILE_TOKEN>", flush=True)
    allow = ",".join(sorted(WORKER_ALLOW)) if WORKER_ALLOW else "any (set FLEET_WORKER_ALLOW to restrict)"
    print(f"[relay]   auth: {'passkey-only (no mobile token)' if PASSKEY_ONLY else 'mobile+worker tokens'}; worker allowlist: {allow}", flush=True)
    nkeys = len(load_passkeys())
    pk = f"required (rpId={RP_ID}, {nkeys} provisioned)" if REQUIRE_PASSKEY else "DISABLED (set FLEET_REQUIRE_PASSKEY=1 to require)"
    print(f"[relay]   passkey: {pk}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[relay] shutting down", flush=True)
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
