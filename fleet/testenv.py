"""Shared setup for the fleet tests: a child env that can't reach real state.

`env(tmp, port)` drops every inherited FLEET_* variable, points every state file
the relay (and worker, where it reads one from the env) uses into `tmp`, and
turns off the worker's self-restart and harness start. A new state file in
relay.py must be added here; test_deploy_files.py checks that.
"""
import os
import shutil
import socket
import time
from pathlib import Path

STATE = {
    "FLEET_PASSKEY_FILE": "passkeys.json",
    "FLEET_VAPID_FILE": "vapid.json",
    "FLEET_PUSH_SUBS_FILE": "push.json",
    "FLEET_PREFS_FILE": "prefs.json",
    "FLEET_ROSTER_FILE": "roster.json",
    "FLEET_TODOS_FILE": "todos.json",
    "FLEET_TODO_BRIDGE_FILE": "todo-bridge.token",
    "FLEET_VOICE_TOKEN_FILE": "voice.token",
    "FLEET_SESSIONS_FILE": "sessions.json",
    "FLEET_SKILLS_DIR": "skills",
    "FLEET_DOCS_DIR": "docs",
    "FLEET_DOCS_CREDENTIALS_FILE": "docs.credentials.json",
}


def free_port():
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        return str(so.getsockname()[1])


def env(tmp, port, **over):
    e = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_")}
    e.update({k: str(Path(tmp) / name) for k, name in STATE.items()})
    e.update({"FLEET_BIND": "127.0.0.1", "FLEET_PORT": str(port),
              "FLEET_WORKER_ALLOW": "",
              "FLEET_SELF_RESTART": "0", "FLEET_HARNESS_KICK": "0",
              "CONTROLLER_CHAT_PORT": "1"})   # never the box's real controller
    e.update(over)
    return e


def wait_up(proc, port, timeout=10.0):
    """Return once `proc` accepts on `port`; raise if it exits or never does."""
    end = time.time() + timeout
    while time.time() < end:
        if proc.poll() is not None:
            raise RuntimeError(f"relay exited with {proc.returncode} before listening on {port}")
        try:
            socket.create_connection(("127.0.0.1", int(port)), timeout=0.5).close()
            return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"nothing listening on {port} after {timeout}s")


def isolate_worker(workermod, tmp):
    """The worker reads these paths from no env var: point them at `tmp` before
    building a Worker, or it writes into the checkout."""
    workermod.PASSKEYS_FILE = Path(tmp) / "passkeys.json"
    workermod.WORKER_ID_FILE = Path(tmp) / "worker_id.json"
    workermod.RESUME_FILE = Path(tmp) / "resume.json"
    workermod.VAPID_FILE = Path(tmp) / "vapid.json"


def copy_code(tmp):
    """A copy of this folder's modules to run a real worker.py from: its identity
    file, fleet.env and harness token are all found relative to its own path."""
    d = Path(tmp) / "code" / "fleet"
    d.mkdir(parents=True)
    for f in Path(__file__).resolve().parent.glob("*.py"):
        shutil.copy(f, d)
    return str(d)
