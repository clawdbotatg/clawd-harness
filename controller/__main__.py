"""Controller entry point.

  python3 -m controller mcp        # MCP stdio server (for `claude -p` / any MCP client)
  python3 -m controller serve      # chat UI + PM brain on CHAT_PORT (default 8799)
  python3 -m controller world      # one-shot: print the world snapshot and exit
  python3 -m controller attention  # one-shot: print the attention queue and exit
  python3 -m controller tasks      # one-shot: print the task ledger and exit

All modes connect to the harness at CONTROLLER_HARNESS_WS (default the local
harness) as a WS client and share the ledger at CONTROLLER_LEDGER. The `serve`
brain is a minimal claude-p-agent (`claude -p` + the fleet MCP tools); see
controller/agent.py.
"""
import json
import os
import sys
import time

from . import config
from .events import Reactor
from .harness_client import HarnessClient
from .ledger import TaskLedger
from .mcp import MCPServer
from .verbs import Guard, Verbs
from .world import World


def build(connect_wait=4.0):
    """Wire ledger + reactor + harness client(s) + world + verbs. Returns
    (verbs, clients, guard, ledger, reactor). Single machine for now; the
    relay/multi-machine adapter adds more clients (each with on_hook=reactor.feed)
    to the same World + Reactor."""
    ledger = TaskLedger(config.LEDGER_PATH)
    reactor = Reactor(ledger)
    clients = {}
    irons_source = None          # fleet mode: irons live on the relay, not a machine
    if config.RELAY_URL:
        # Box mode: drive the whole fleet through the relay's trusted-control path.
        # `clients` IS the fleet's live machine map — World/Verbs see machines come
        # and go as the roster changes.
        from .relay_client import RelayFleet
        fleet = RelayFleet(config.RELAY_URL, config.RELAY_TOKEN, on_hook=reactor.feed).start()
        clients = fleet.machines
        irons_source = fleet.irons_state
        if connect_wait:
            end = time.time() + connect_wait
            while time.time() < end and not fleet.connected:
                time.sleep(0.05)
            # brief grace for the roster + first per-machine state to arrive
            time.sleep(min(1.5, max(0.0, end - time.time()) + 1.5))
    elif config.HARNESS_WS:
        # Laptop/direct mode: one local harness.
        client = HarnessClient(config.MACHINE_ID, config.HARNESS_WS,
                               config.harness_token(), on_hook=reactor.feed).start()
        clients = {config.MACHINE_ID: client}
        if connect_wait:
            end = time.time() + connect_wait
            while time.time() < end and not (client.connected and client.projects):
                time.sleep(0.05)
    guard = Guard(autonomy=config.AUTONOMY, rate_per_min=config.RATE_PER_MIN)
    world = World(clients, ledger)
    from .decisions import DecisionStore
    from .notes import NotesStore
    verbs = Verbs(world, ledger, clients, guard, notes=NotesStore(config.NOTES_PATH),
                  irons_source=irons_source,
                  decisions=DecisionStore(config.DECISIONS_PATH))
    return verbs, clients, guard, ledger, reactor


def _serve_alive(base, timeout=3, tries=3):
    """True if a controller serve process answers on its chat port. Asks for
    /api/turn (cheap; /api/state builds the whole world) and retries: a wrong
    "no" here means a second fleet connection."""
    import urllib.request
    for i in range(tries):
        if i:
            time.sleep(0.5)
        try:
            with urllib.request.urlopen(base + "/api/turn", timeout=timeout) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
    return False


def make_brain(guard, notes=None):
    """The one PM brain: a minimal claude-p-agent (`claude -p` + the fleet MCP
    tools, on your subscription). See controller/agent.py."""
    from .agent import AgentBrain
    return AgentBrain(guard, notes=notes)


def main(argv):
    mode = argv[0] if argv else "serve"

    if mode == "mcp":
        # MCP stdio server. Keep stdout clean for JSON-RPC; logs go to stderr.
        # When spawned by the PM brain (write_mcp_config sets the opt-in env),
        # proxy tools through the serve process's HTTP API instead of building
        # a second fleet connection: a second relay dial would collide on the
        # reserved __ctl__ ident and the two controller processes would
        # supersede each other's links all turn (the world-flap bug). The
        # opt-in gate keeps a hand-run/test `-m controller mcp` (which may
        # point at a different harness entirely) standalone.
        base = f"http://127.0.0.1:{config.CHAT_PORT}"
        if os.environ.get("CONTROLLER_MCP_PROXY") == "1" and _serve_alive(base):
            from .mcp import ProxyMCPServer
            print(f"[mcp] proxying tools to serve at {base}", file=sys.stderr, flush=True)
            ProxyMCPServer(base).serve_stdio()
            return 0
        print(f"[mcp] no serve at {base} — standalone fleet connection",
              file=sys.stderr, flush=True)
        verbs, clients, guard, ledger, reactor = build(connect_wait=3.0)
        MCPServer(verbs).serve_stdio()
        return 0

    if mode in ("world", "attention", "tasks"):
        verbs, clients, guard, ledger, reactor = build()
        out = {"world": verbs.get_world, "attention": verbs.get_attention,
               "tasks": verbs.list_tasks}[mode]()
        print(json.dumps(out, indent=2))
        return 0

    if mode == "serve":
        import threading
        from . import chat_server
        verbs, clients, guard, ledger, reactor = build()
        brain = make_brain(guard, notes=verbs.notes)
        from .threads import Threads
        threads = Threads(config.THREADS_PATH)
        # One lock serializes EVERY brain turn — operator chats (HTTP +
        # Telegram) and autopilot turns alike — so an event-driven turn can
        # never interleave with a conversation and repoint the memory key
        # mid-flight.
        turn_lock = threading.Lock()

        # a thin façade the chat server drives. One PM brain (a minimal claude-p-agent),
        # but multiple conversation threads (the chat analog of per-project sessions). A
        # thread's memory IS its key: before each (serialized) turn we point the brain at
        # `pm-<tid>`, and claude-p-agent's engine loads/resumes/saves that conversation's
        # session. The threads file keeps only the display transcript; the engine owns
        # the session. Clearing/resetting a thread forgets its engine memory.
        def _key(tid=None):
            return f"pm-{tid or threads.current}"

        # AI thread naming — same feature a session gets: an LLM title + running
        # tldr, refreshed at prompt 1 then every 3 (controller/naming.py). Fired
        # async after a turn's reply is recorded, so it never adds latency to the
        # turn; unconfigured gateway → no-op and first-prompt titles stand.
        # Operator threads only: the autopilot's thread keeps its fixed name.
        from . import naming

        def maybe_name_thread(tid):
            if not naming.configured() or (threads.get(tid) or {}).get("auto"):
                return
            msgs = threads.messages(tid)
            count = sum(1 for m in msgs if m.get("who") == "me")
            if not naming.name_at_prompt(count):
                return

            def _run():
                title, desc = naming.generate_thread_name(
                    naming.transcript_tail(msgs))
                if title or desc:
                    threads.set_name(tid, title=title, desc=desc)

            threading.Thread(target=_run, daemon=True,
                             name="pm-thread-naming").start()

        # Needs-you cards (controller/decisions.py). One operator turn:
        # the choices he made on earlier cards go in FRONT of his message (the
        # brain sees them, the recorded transcript doesn't), and any cards the
        # PM presents during the turn are attached to its reply by id.
        decisions = verbs.decisions
        from .decisions import turn_with_cards

        def run_turn(tid, text, run):
            verbs.settle_decisions()         # 📑 cards whose session has closed since
            return turn_with_cards(threads, decisions, tid, text, run)

        class Router:
            label = "router"

            def reset(self):                 # back-compat: clear the current thread
                k = _key()
                threads.clear()
                brain.forget_conversation(k)

            def chat(self, text):
                tid = threads.current
                brain.conversation_key = _key(tid)
                # run_turn records the user turn BEFORE the brain runs: a turn can
                # take minutes, and any transcript fetch in that window (view
                # re-entry, reload, another device) must already show the prompt —
                # not lose it until the reply lands.
                out = run_turn(tid, text, brain.chat)
                maybe_name_thread(tid)
                return out

            def chat_stream(self, text, emit):
                """Streaming variant — same bookkeeping as chat(), but the brain fires
                emit(kind, text) per event so a front-end (Telegram) shows live progress."""
                tid = threads.current
                brain.conversation_key = _key(tid)
                out = run_turn(tid, text, lambda t: brain.chat_stream(t, emit))
                if out.get("cards"):     # no cards in Telegram: send them as a list
                    emit("text", decisions.as_text(out["cards"]))
                maybe_name_thread(tid)
                return out

            # -- thread management (driven by the chat server endpoints) --------
            def list_threads(self):
                return threads.summary()

            def thread_messages(self, tid=None):
                verbs.settle_decisions()
                return {"messages": decisions.hydrate(threads.messages(tid))}

            def new_thread(self, title=None):
                threads.new(title=title)
                return threads.summary()

            def select_thread(self, tid):
                ok = threads.select(tid)
                return {"ok": ok, **threads.summary()}

            def clear_thread(self, tid=None):
                k = _key(tid)
                threads.clear(tid)
                brain.forget_conversation(k)
                return threads.summary()

            def archive_thread(self, tid=None):
                threads.archive(tid)
                return threads.summary()

        router = Router()
        debug_mcp = MCPServer(verbs)                 # tool runner for the debug page
        # the editable persona (debug page) is the PM brain's own private.md prompt
        prompt_brain = brain

        # Telegram front-end (optional) — same brain, on your phone.
        tg = None
        if config.TELEGRAM_TOKEN:
            from .telegram import TelegramBridge
            tg = TelegramBridge(config.TELEGRAM_TOKEN, config.TELEGRAM_ALLOW, router,
                                turn_lock=turn_lock,
                                state_path=config.TELEGRAM_STATE_PATH).start()

        # -- autopilot: reactor events → budgeted PM turns -------------------
        # Turns land in a dedicated "🤖 autopilot" thread so every decision it
        # makes unattended is reviewable in the normal chat UI.
        from .autopilot import Autopilot

        def run_pm(kind, prompt):
            with turn_lock:
                tid = threads.auto_thread("🤖 autopilot")
                brain.conversation_key = f"pm-auto-{time.strftime('%Y%m%d')}"
                threads.record("me", prompt, tid=tid)
                threads.persist()
                mark = decisions.mark()
                out = brain.chat(prompt)
                threads.record("bot", out.get("reply", ""), out.get("trace"), tid=tid,
                               cards=decisions.since(mark))
                threads.persist()
                return out.get("reply", "")

        autopilot = Autopilot(
            run_pm, verbs, ledger, guard,
            notify=(tg.notify if tg else None),
            enabled=config.AUTOPILOT, toggle_path=config.AUTOPILOT_PATH,
            cooldown_s=config.AUTOPILOT_COOLDOWN,
            verify_cooldown_s=config.AUTOPILOT_VERIFY_COOLDOWN,
            own_action_s=config.AUTOPILOT_OWN_ACTION_S,
            max_per_hour=config.AUTOPILOT_MAX_PER_HOUR,
            max_per_day=config.AUTOPILOT_MAX_PER_DAY,
            digest_window_s=config.DIGEST_WINDOW,
            pipeline_idle_s=config.PIPELINE_IDLE,
            pipeline_sweep_s=config.PIPELINE_SWEEP,
            escalations_path=config.ESCALATIONS_PATH).start()
        verbs.escalate_sink = autopilot.escalate
        reactor.on_event(autopilot.feed)
        print(f"[auto] autopilot {'ON' if autopilot.enabled else 'off'} "
              f"(budget {autopilot.max_per_hour}/h {autopilot.max_per_day}/d, "
              f"digest every {int(autopilot.digest_window_s)}s)", flush=True)

        # Optional scheduled sweep (CONTROLLER_SWEEP_EVERY seconds, 0 = off):
        # a deterministic verbs.sweep() — no LLM turn, so it's free — pushed to
        # Telegram as a compact digest, suppressed while nothing changed.
        if config.SWEEP_EVERY > 0:
            import hashlib
            import threading
            sweep_state = {"sig": None}

            def _sweep_loop():
                while True:
                    time.sleep(config.SWEEP_EVERY)
                    try:
                        bundle = verbs.sweep()
                        items = bundle.get("items", [])
                        sig = hashlib.sha1(json.dumps(
                            sorted([i["machine"], i["cid"], i["kind"]] for i in items)
                        ).encode()).hexdigest()
                        if sig == sweep_state["sig"]:
                            continue
                        sweep_state["sig"] = sig
                        if not items:
                            continue
                        lines = [f"🧹 sweep: {len(items)} item(s) need attention"]
                        for i in items[:8]:
                            lines.append(f"• [{i['sev']}] {i['title']} — "
                                         f"{i['summary']} {i.get('url', '')}".strip())
                        msg = "\n".join(lines)
                        print("[sweep] " + msg.replace("\n", " | "), flush=True)
                        if tg:
                            tg.notify(msg)
                    except Exception as e:
                        print(f"[sweep] error: {e}", flush=True)

            threading.Thread(target=_sweep_loop, daemon=True, name="sweep").start()

        # Higher-level reactions: a session crossing into `blocked` (a low-level
        # Claude Code hook) fires a controller event → push it to Telegram. The
        # full event feed is also exposed at /api/notifications for the UI.
        def on_event(e):
            if e["kind"] == "blocked":
                line = f"⏳ needs you — {e['machine']}/{e['cid'][:8]}: {e['summary']}"
                print("[reactor] " + line, flush=True)
                # The Telegram ping is the autopilot's to send or replace
                # (Autopilot._raw_ping): it goes out whenever no triage turn
                # runs for this block — off, paused, cooling down, out of
                # budget — and pinging here too would double-notify.
        reactor.on_event(on_event)

        # 🎙 the phone's one-button voice notes → a new session in the right project
        from .voicenotes import VoiceNotes
        voicenotes = VoiceNotes(verbs, notify=(tg.notify if tg else None))

        chat_server.serve_with_router(router, verbs, guard,
                                      lambda: brain.label, config.CHAT_PORT,
                                      reactor=reactor, mcp=debug_mcp,
                                      prompt_brain=prompt_brain,
                                      turn_lock=turn_lock, autopilot=autopilot,
                                      voicenotes=voicenotes)
        return 0

    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
