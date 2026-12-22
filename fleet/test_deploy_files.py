#!/usr/bin/env python3
"""test_deploy_files.py — the files a fresh box is set up from.

  1. deploy/fleet.env.example loads as written: no comment ends up inside a
     value, and its allowlist admits the worker unit it ships with;
  2. deploy/relay-pull.sh, run on a throwaway repo with a fake `sudo`: restarts
     what a pull changed (also on a very long file list), and retries a restart
     that failed on the next run, once it has nothing to pull;
  3. testenv.py redirects every state file relay.py reads from the env.
Exits non-zero on any failure.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import testenv

HERE = Path(__file__).resolve().parent
DEPLOY = HERE / "deploy"
TMP = Path(tempfile.mkdtemp(prefix="clawd-fleet-deploy-"))
FAILED = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILED.append(name)


# 1. the env example, commented-out settings included (people uncomment them)
vals = dict(re.findall(r"^(?:# )?([A-Z][A-Z_]+)=(.*)$", (DEPLOY / "fleet.env.example").read_text(), re.M))
check("env example: values carry no comment", all(not re.search(r"\s|#", v) for v in vals.values()), str(vals))
check("env example: the port is a number", vals.get("FLEET_PORT", "").isdigit())
machine = re.search(r"--machine (\S+)", (DEPLOY / "clawd-fleet-worker.service").read_text()).group(1)
check("env example: allowlist admits the shipped worker unit", machine in vals["FLEET_WORKER_ALLOW"].split(","), machine)

# 2. relay-pull.sh
origin, box, bindir, log = TMP / "origin", TMP / "box", TMP / "bin", TMP / "sudo.log"
genv = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
        "PATH": f"{bindir}:{os.environ['PATH']}", "CLAWD_REPO": str(box)}


def git(*a, cwd=origin):
    subprocess.run(["git", *a], cwd=cwd, env=genv, check=True, capture_output=True)


def push(*files):
    for f in files:
        p = origin / f
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text((p.read_text() if p.exists() else "") + "x\n")
    git("add", "-A")
    git("commit", "-qm", "c")


def pull(fail=""):
    """Run the script; return the services it tried to restart."""
    log.write_text("")
    r = subprocess.run(["bash", str(DEPLOY / "relay-pull.sh")], env={**genv, "SUDO_FAIL": fail},
                       capture_output=True, text=True, timeout=60)
    if r.returncode:
        print(r.stdout + r.stderr)
    return [ln.split()[-1] for ln in log.read_text().splitlines()]


bindir.mkdir()
(bindir / "sudo").write_text(f'#!/bin/sh\necho "$*" >> "{log}"\n[ "$SUDO_FAIL" != "$3" ]\n')
(bindir / "sudo").chmod(0o755)
origin.mkdir()
git("init", "-q", "-b", "main")
push("README.md")
git("clone", "-q", str(origin), str(box), cwd=TMP)

RELAY, WORKER = "clawd-fleet-relay", "clawd-fleet-worker"
check("pull: nothing new → no restart", pull() == [])
push("index.html", "fleet/test_x.py")
check("pull: UI + tests → no restart", pull() == [])
push("fleet/relay.py")
check("pull: relay.py → relay only", pull() == [RELAY])
push("fleet/fleet_ws.py")
check("pull: a shared module → both; the relay's restart fails here", pull(fail=RELAY) == [RELAY, WORKER])
check("pull: the failed one is retried with nothing to pull", pull() == [RELAY])
check("pull: …once", pull() == [])
push("fleet/relay.py", *[f"zz/{'n' * 60}{i:05d}.txt" for i in range(4000)])
check("pull: relay.py ahead of 4000 other files still restarts the relay", pull() == [RELAY])

# 3. testenv covers relay.py
used = set(re.findall(r'"(FLEET_\w+_(?:FILE|DIR))"', (HERE / "relay.py").read_text()))
check("testenv redirects every relay state path", used <= set(testenv.STATE), str(used - set(testenv.STATE)))

shutil.rmtree(TMP, ignore_errors=True)
if FAILED:
    print(f"\n{len(FAILED)} failed: {FAILED}")
    sys.exit(1)
print("\nall passed")
