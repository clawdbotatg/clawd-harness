"""Per-model routing (Austin, 12-20): a full Fable window walls Fable only.

An Opus session must route by the windows that limit Opus (5h, 7d — not
'7d fable'), so it spends the soonest-resetting pool with Opus room, even when
that pool's Fable is gone. A Fable session (or an unknown model) keeps the old
rule: every window counts and the Fable gate applies.

Run: python3 test_model_routing.py
"""
import datetime
import threading
import time
import types

import server

FAILS = []
NOW = time.time()


def check(label, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + label + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(label)


def iso(seconds):
    return datetime.datetime.fromtimestamp(
        NOW + seconds, datetime.timezone.utc).isoformat()


def acct(name, org, week, fable, week_reset):
    a = server.Account(name, config_dir=f"/tmp/{name}", ready=True, org=org)
    a.record_usage(max(week, fable), [
        {"key": "seven_day", "label": "7d", "used": week, "resets": iso(week_reset)},
        {"key": "weekly_scoped_fable", "label": "7d fable", "used": fable,
         "resets": iso(week_reset)},
    ], NOW)
    return a


# the 12-20 picture: three pools out of Fable but with Opus room, resetting
# in 2-4 days, and austingriffith (Fable left) resetting in 6
ef = acct("ethereum-foundation", "EF", 89, 100, 2 * 86400)
slop = acct("slop-buidlguidl", "SLOP", 56, 100, 2.3 * 86400)
cbg = acct("clawd-buidlguidl", "CBG", 55, 100, 4 * 86400)
ag = acct("austingriffith", "AG", 37, 61, 6 * 86400)

m = types.SimpleNamespace(accounts={a.name: a for a in (ef, slop, cbg, ag)},
                          sessions={}, lock=threading.RLock(),
                          _stale_route_noted="", _stranded_warned=False)
m.save_registry = lambda: None
for name in ("_route_key", "_routable_first", "_candidates", "_pick_pool",
             "_best_account", "_pool_key", "_prompt_pool", "_mark_pool_walled",
             "_blind_alternative"):
    setattr(m, name, getattr(server.SessionManager, name).__get__(m))

print("pct per model")
check("opus ignores the fable window", server._acct_pct(ef, "opus") == 89)
check("fable counts it", server._acct_pct(ef, "fable") == 100)
check("unknown model = old rule (every window)", server._acct_pct(ef, None) == 100)
odd = {"pct": 100.0, "windows": [{"label": "5h", "used": 20.0}]}
check("a pct the windows don't explain is kept",
      server._usage_pct(odd, "opus") == 100.0)

print("routing")
check("opus → the soonest reset with opus room (EF)",
      m._best_account("opus") == "ethereum-foundation", m._best_account("opus"))
check("fable → the only pool with fable left",
      m._best_account("fable") == "austingriffith", m._best_account("fable"))
check("unknown → old rule", m._best_account(None) == "austingriffith")
check("prompt-time ranking doesn't call a fable-full pool hot for opus",
      m._pool_key(ef, "opus")[1] is False and m._pool_key(ef, None)[1] is True)

print("fable gate only gates fable")
gone = acct("nofable", "NF", 10, 0, 86400)
gone.usage["windows"] = [w for w in gone.usage["windows"] if "fable" not in w["label"]]
gone.fable_seen = 0
check("plan without fable is unroutable for fable",
      not server._acct_routable(gone, "fable"))
check("…and routable for opus", server._acct_routable(gone, "opus"))

print("model-scoped wall")
m._mark_pool_walled(slop, "weekly")
check("a full fable window walls fable only", slop.wall_model == "fable", slop.wall_model)
check("opus still runs there", not server._acct_walled(slop, "opus"))
check("fable is walled", server._acct_walled(slop, "fable"))
check("unknown is walled", server._acct_walled(slop, None))
check("persisted", server.Account(**{k: v for k, v in slop.to_registry().items()
                                     }).wall_model == "fable")
hot = acct("hot", "HOT", 99, 40, 86400)
m.accounts["hot"] = hot
m._mark_pool_walled(hot, "weekly")
check("a full plan-wide window walls the whole pool", hot.wall_model == "")
check("…for opus too", server._acct_walled(hot, "opus"))
m._mark_pool_walled(slop, "session")
check("re-walling keeps the fable-only scope", slop.wall_model == "fable")

print("a wall the endpoint can't see yet (51% overall, fable 6%)")
lag = acct("lag", "LAG", 51, 6, 5 * 86400)
m.accounts["lag"] = lag
dialog = server._limit_wall("you'vereachedyourfable5limit.switchmodels?", True, "session")
check("the dialog names fable", dialog == (True, "weekly", "fable"), str(dialog))
m._mark_pool_walled(lag, dialog.kind, dialog.model)
check("fable is walled there, opus is not",
      server._acct_walled(lag, "fable") and not server._acct_walled(lag, "opus"))
spend = server._limit_wall("You've hit your org's monthly spend limit · your Fable limit resets 3am",
                           True, "session")
check("a spend cap names no model (whole pool)", spend.model == "", str(spend))
check("an opus limit is an opus wall",
      server._limit_wall("You've reached your Opus limit", True, "session").model == "opus")
check("a plain session limit is neither",
      server._limit_wall("You've hit your session limit", False, "session")
      == (False, "session", ""))

print("callers use the session's model")
m.sessions = {}
for n in ("login_cta", "_dead_pool_estimate", "_route_decision"):
    setattr(m, n, getattr(server.SessionManager, n).__get__(m))
for n in ("slop-buidlguidl", "hot", "lag"):
    m.accounts.pop(n)
out = acct("signedout", "OUT", 10, 10, 86400)
out.broken, out.login_gone = True, "expired"
m.accounts["signedout"] = out
opus = types.SimpleNamespace(cid="c", account="clawd-buidlguidl", model="claude-opus-5-6",
                             ceremony=False, eng=types.SimpleNamespace(routes_accounts=True))
cta = m.login_cta(opus)
check("no 'no headroom' nag for an opus session with room",
      not cta or "no working login" not in cta["reason"], str(cta))

print("session model")
check("transcript model wins",
      server._session_need(types.SimpleNamespace(model="claude-opus-5-5")) == "opus")
saved = server.SUB_SPAWN_MODEL
server.SUB_SPAWN_MODEL = "fable"
server._spawn_fam_cache["at"] = 0
check("no model yet → the spawn default",
      server._session_need(types.SimpleNamespace(model="")) == "fable")
server.SUB_SPAWN_MODEL = saved
server._spawn_fam_cache["at"] = 0

print()
if FAILS:
    print(f"FAILED: {len(FAILS)} — {FAILS}")
    raise SystemExit(1)
print("all model-routing tests passed")
