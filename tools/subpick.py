#!/usr/bin/env python3
"""Pick the best Claude subscription for a raw CLI session and launch under it.

The harness routes new sessions to the COOL pool (< SUB_HOT on its most
constrained window) whose WEEKLY window resets soonest (use-it-or-lose-it;
headroom is only the tie-break) — see _route_key in server.py and
docs/fleet/SUB-ROUTING.md. This script applies the SAME rule outside the
harness: it ranks every account dir under ~/.clawd-accounts and execs
`claude` with CLAUDE_CONFIG_DIR set to the winner, so a plain terminal
session lands on the right subscription with zero logging in/out.

  python3 tools/subpick.py             # table + launch claude on the winner
  python3 tools/subpick.py --pick      # print "name<TAB>config_dir", no launch
  python3 tools/subpick.py -- --resume # everything after -- goes to claude

Usage data comes from the harness's poller cache (.clawd-harness.sessions.json,
kept fresh while the harness runs) when it's recent, falling back to a live
probe per account (same mechanism as usage_probe.py). Zero third-party deps.
The live probe never refreshes a token (that rotates the login's grant, and
the new one would be thrown away): an expired access token just means "no
fresh reading" and the cached one stands.
"""
import datetime, json, os, select, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import usage_probe  # read_credentials / fetch_usage

REGISTRY = os.path.join(os.path.dirname(HERE), ".clawd-harness.sessions.json")
ACCOUNTS_DIR = os.path.expanduser("~/.clawd-accounts")
SUB_HOT = float(os.environ.get("SUB_HOT", "97"))   # same default as server.py
CACHE_MAX_AGE = 15 * 60  # trust the harness poller this long


def _parse_reset(s):
    if not s:
        return None
    try:
        return datetime.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _weekly_reset(windows):
    """Soonest weekly reset — mirrors server._weekly_reset: every weekly
    window's label starts '7d'; the 5h window is deliberately ignored."""
    soonest = None
    for w in windows or []:
        if not str(w.get("label", "")).startswith("7d"):
            continue
        t = _parse_reset(w.get("resets"))
        if t and (soonest is None or t < soonest):
            soonest = t
    return soonest


MODEL_FAMILIES = ("fable", "opus", "sonnet", "haiku")   # same list as server.py


def _model_family(model):
    m = str(model or "").lower()
    return next((f for f in MODEL_FAMILIES if f in m), None)


def session_family(claude_args):
    """The model family this session will run: --model, else the CLI default
    (~/.claude/settings.json). None = unknown, every window counts."""
    for i, a in enumerate(claude_args):
        if a == "--model" and i + 1 < len(claude_args):
            return _model_family(claude_args[i + 1])
        if a.startswith("--model="):
            return _model_family(a.split("=", 1)[1])
    try:
        with open(os.path.expanduser("~/.claude/settings.json")) as f:
            return _model_family(json.load(f).get("model"))
    except (OSError, ValueError, AttributeError):
        return None


def counted(windows, fam):
    """The windows that limit a session on `fam` — server._window_counts:
    plan-wide ones always, a model-scoped one ('7d fable') only for its model."""
    if fam is None:
        return windows
    return [w for w in windows if _model_family(f"{w.get('key', '')} {w.get('label', '')}")
            in (None, fam)] or windows


def _windows_from_live(usage):
    """Normalize the raw usage endpoint payload to the registry's
    [{label, used, resets}] shape (incl. model-scoped weekly limits)."""
    out = []
    for key, label in [("five_hour", "5h"), ("seven_day", "7d")]:
        w = usage.get(key)
        if isinstance(w, dict) and isinstance(w.get("utilization"), (int, float)):
            out.append({"label": label, "used": float(w["utilization"]),
                        "resets": w.get("resets_at")})
    for lim in usage.get("limits") or []:
        if not isinstance(lim, dict) or not isinstance(lim.get("percent"), (int, float)):
            continue
        model = (((lim.get("scope") or {}).get("model") or {}).get("display_name") or "")
        group = {"session": "5h", "weekly": "7d"}.get(lim.get("group"), lim.get("group") or "")
        out.append({"label": f"{group} {model}".strip().lower(),
                    "used": float(lim["percent"]), "resets": lim.get("resets_at")})
    return out


def _probe_live(config_dir):
    creds = usage_probe.read_credentials(config_dir)
    oauth = (creds or {}).get("claudeAiOauth") or {}
    access = oauth.get("accessToken")
    if not access:
        return None
    status, usage = usage_probe.fetch_usage(access)      # read-only: never refresh
    if status != 200 or not usage:
        return None
    return _windows_from_live(usage)


def load_accounts():
    """[{name, config_dir, windows}] — harness cache first, live probe stale."""
    now = datetime.datetime.now().timestamp()
    cached = {}
    try:
        for a in json.load(open(REGISTRY)).get("accounts") or []:
            if a.get("ready"):
                cached[a["name"]] = a
    except (OSError, ValueError):
        pass

    roster = {}  # name -> config_dir
    for name, a in cached.items():
        roster[name] = a.get("config_dir") or os.path.join(ACCOUNTS_DIR, name)
    if not roster and os.path.isdir(ACCOUNTS_DIR):
        for name in sorted(os.listdir(ACCOUNTS_DIR)):
            d = os.path.join(ACCOUNTS_DIR, name)
            if os.path.isdir(d):
                roster[name] = d

    out = []
    for name, config_dir in roster.items():
        if not usage_probe.read_credentials(config_dir):
            continue  # token account (env-file token, no stored login) — harness-only
        u = (cached.get(name) or {}).get("usage") or {}
        windows = u.get("windows")
        if not windows or now - (u.get("checkedAt") or 0) > CACHE_MAX_AGE:
            live = _probe_live(config_dir)
            if live is not None:
                windows = live
        if windows:
            out.append({"name": name, "config_dir": config_dir, "windows": windows})
    return out


def route_key(a, fam=None):
    """The core of server._route_key: (hot?, no-reset?, weekly reset, pct).
    (The server also weighs capability and token accounts; this doesn't.)"""
    ws = counted(a["windows"], fam)
    pct = max((w.get("used") or 0.0) for w in ws)
    reset = _weekly_reset(ws)
    return (pct >= SUB_HOT, reset is None, reset or 0.0, pct)


def main():
    argv = sys.argv[1:]
    pick_only = "--pick" in argv
    claude_args = argv[argv.index("--") + 1:] if "--" in argv else []

    accounts = load_accounts()
    if not accounts:
        print("no accounts with usable usage data — is the harness registry "
              f"present at {REGISTRY}?", file=sys.stderr)
        return 1
    fam = session_family(claude_args)
    accounts.sort(key=lambda a: route_key(a, fam))

    print(f"subscription pick — {datetime.datetime.now().strftime('%a %H:%M')} "
          f"(hot bar: {SUB_HOT:.0f}%, model: {fam or 'unknown'})\n")
    for i, a in enumerate(accounts):
        pct = max(w.get("used") or 0.0 for w in counted(a["windows"], fam))
        hot = "HOT " if pct >= SUB_HOT else "cool"
        mark = "->" if i == 0 else "  "
        cells = []
        for w in a["windows"]:
            t = _parse_reset(w.get("resets"))
            when = (" ↻" + datetime.datetime.fromtimestamp(t).strftime("%a %H:%M")
                    if t else "")
            cells.append(f"{w.get('label', '?')} {w.get('used') or 0:.0f}%{when}")
        print(f"{mark} {a['name']:10s} {hot}  " + "   ".join(cells))

    best = accounts[0]
    if pick_only:
        print(f"\n{best['name']}\t{best['config_dir']}")
        return 0

    reset = _weekly_reset(counted(best["windows"], fam))
    when = (datetime.datetime.fromtimestamp(reset).strftime("%a %H:%M")
            if reset else "unknown")
    print(f"""
decision: {best['name']} — same rule as the harness router:
  1. cool pools only (every window that limits {fam or 'any model'} under {SUB_HOT:.0f}%): hot/walled pools sink
  2. of the cool, soonest WEEKLY reset wins ({best['name']} resets {when})
     — capacity still unspent when that window rolls over is forfeited,
     so the pool closest to its reset gets spent first (use-it-or-lose-it)
  3. headroom breaks ties""")

    if sys.stdin.isatty():
        print(f"\nlaunching claude on '{best['name']}' in 10s — "
              "Enter = now, Ctrl-C = don't")
        try:
            for left in range(10, 0, -1):
                print(f"\r  {left:2d}… ", end="", flush=True)
                if select.select([sys.stdin], [], [], 1)[0]:
                    sys.stdin.readline()
                    break
            print("\r        \r", end="")
        except KeyboardInterrupt:
            print("\nnot launching — CLAUDE_CONFIG_DIR to use it yourself:\n"
                  f"  CLAUDE_CONFIG_DIR={best['config_dir']} claude")
            return 0

    claude = usage_probe.subprocess.run(["/usr/bin/which", "claude"], capture_output=True,
                                        text=True).stdout.strip() or \
        os.path.expanduser("~/.local/bin/claude")
    env = dict(os.environ, CLAUDE_CONFIG_DIR=best["config_dir"])
    for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):   # either one would override the pick
        env.pop(k, None)
    print(f"\nlaunching claude on '{best['name']}' "
          f"(CLAUDE_CONFIG_DIR={best['config_dir']})\n")
    sys.stdout.flush()  # execve replaces the process; unflushed output is lost
    os.execve(claude, [claude] + claude_args, env)


if __name__ == "__main__":
    sys.exit(main())
