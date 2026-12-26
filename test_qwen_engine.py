#!/usr/bin/env python3
"""🏠 The qwen engine: the claude CLI pointed at a local llama-server.

What must hold: the child talks to this box and nothing else (no subscription
token, no tee, no gateway), it never joins the subscription
router, and a private session is never handed to a cloud helper (namer, 🔍).
Spawns nothing and calls no model.

    python3 test_qwen_engine.py
"""
import json
import os
import sys
import tempfile
import types

import server

FAILED = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  — {detail}" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


def main():
    d = tempfile.mkdtemp()
    server.QWEN_STORE = os.path.join(d, "store")
    server._qwen.update(at=9e18, busy=False, data={"engine": "qwen", "model": "qwen4", "ctx": 131072})
    eng = server.ENGINES["qwen"]
    wd = os.path.join(d, "proj"); os.makedirs(wd)
    s = types.SimpleNamespace(resuming=False, session_id="", settings_path="/x/settings.json",
                              workdir=lambda: wd, cid="c1")

    check("outside the subscription router", eng.routes_accounts is False)
    check("private", eng.private is True and server.ENGINES["claude"].private is False)

    a = eng.argv(s)
    check("fresh spawn gets a session id", len(s.session_id) == 36 and "--session-id" in a, a)
    check("read mode: read-only tools", a[a.index("--tools") + 1] == "Read,Glob,Grep", a)
    check("read mode: never bypasses permissions", "bypassPermissions" not in a, a)
    w = server.ENGINES["qwen-write"]
    wa = w.argv(types.SimpleNamespace(resuming=False, session_id="", settings_path="/x"))
    check("write mode: every tool, no prompts",
          wa[wa.index("--tools") + 1] == "default" and "bypassPermissions" in wa, wa)
    check("write mode is private and unrouted too", w.private and not w.routes_accounts)
    ext = lambda: types.SimpleNamespace(resuming=False, session_id="", settings_path="/x",
                                        standing_rule=lambda: "RULE")
    wa = w.argv(ext())
    check("write mode in an external project carries the branch-and-PR rule",
          wa[wa.index("--append-system-prompt") + 1] == "RULE", wa)
    check("read mode does not (it cannot write)",
          "--append-system-prompt" not in eng.argv(ext()))
    check("no MCP servers", "--strict-mcp-config" in a, a)
    s.resuming = True
    check("resume reuses the id", eng.argv(s)[1:3] == ["--resume", s.session_id])

    env = {"ANTHROPIC_BASE_URL": "https://gateway.example", "ANTHROPIC_API_KEY": "k",
           "CLAUDE_CODE_OAUTH_TOKEN": "tok", "CLAUDE_CONFIG_DIR": "/some/account", "PATH": "/bin"}
    eng.env(s, env)
    check("base url is the local server", env["ANTHROPIC_BASE_URL"] == server.QWEN_URL, env)
    check("no subscription token rides along",
          "CLAUDE_CODE_OAUTH_TOKEN" not in env and "ANTHROPIC_API_KEY" not in env, env)
    check("own config dir", env["CLAUDE_CONFIG_DIR"] == server.QWEN_STORE)
    check("every model name is the local one",
          all(env[k] == server.QWEN_MODEL for k in ("ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL",
                                                    "CLAUDE_CODE_SUBAGENT_MODEL")))
    check("non-essential traffic off", env.get("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC") == "1")
    check("compact window is the server's context", env.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW") == "131072")
    check("alt screen pinned off", env.get("CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN") == "1")
    cfg = json.load(open(os.path.join(server.QWEN_STORE, ".claude.json")))
    check("store seeded: onboarding done", cfg.get("hasCompletedOnboarding") is True)
    check("store seeded: bypass warning accepted", cfg.get("bypassPermissionsModeAccepted") is True)
    check("store seeded: folder trusted",
          any(v.get("hasTrustDialogAccepted") for v in cfg.get("projects", {}).values()), cfg)
    check("transcripts live in the store",
          eng.transcript_globs(s)[0].startswith(server.QWEN_STORE + "/projects/"))

    # a private session never reaches the cloud namer
    called = []
    old = server.generate_name
    server.generate_name = lambda t: called.append(t) or ("x", "y", "z")
    try:
        mgr = types.SimpleNamespace(save_registry=lambda: None, broadcast_sessions=lambda: None)
        fake = types.SimpleNamespace(eng=eng, title="", first_prompt="what does  this app do", manager=mgr)
        server.ClaudeSession._regenerate_name(fake, seed_text="User: what does this app do")
        check("namer not called for a private session", not called)
        check("titled by its own first prompt", fake.title == "what does this app do", fake.title)
    finally:
        server.generate_name = old

    # The CLI's header, as 2.1.345 paints it, through the REAL pump in 5-byte
    # reads: the session's ring must hold "Local Qwen … no billing", not the
    # CLI's own words.
    import threading
    O, D = b"\x1b[38;2;215;119;87m", b"\x1b[38;2;153;153;153m"
    hdr = (O + " \u2590".encode() + b"\x1b[48;2;0;0;0m" + "\u259b\u2588\u2588\u2588\u259b\u2588".encode()
           + b"\x1b[12G\x1b[39m\x1b[49m\x1b[1mClaude\x1b[19GCode\x1b[24G\x1b[22m" + D + b"v2.1.345\x1b[39m\r\r\n"
           + O + "\u259d\u259c".encode() + b"\x1b[48;2;0;0;0m" + ("\u2588" * 5).encode() + b"\x1b[49m"
           + "\u2588\u2580".encode() + b"\x1b[12G" + D + b"qwen4\x1b[18G\xc2\xb7\x1b[20GAPI\x1b[24GUsage\x1b[30GBilling\x1b[39m\r\r\n"
           + O + " \u259d\u259d".encode() + b"\x1b[7G" + "\u259d\u259d".encode() + b"\x1b[12G" + D + b"~/proj\x1b[39m\r\r\n"
           + O + b"spinner in the same orange, untouched\r\n")
    for name, word in (("qwen", b"READ"), ("qwen-write", b"WRITE")):
        r, wfd = os.pipe()
        sent = []
        fs = types.SimpleNamespace(
            master_fd=r, eng=server.ENGINES[name], engine=name, cid="pumpcid0", account="",
            ring_lock=threading.Lock(), ring=bytearray(), _fd_lock=threading.Lock(),
            _to_subscribers_bytes=sent.append, _gate_deadline=0, _onboard_deadline=0,
            _started_evt=threading.Event(), alive=True,
            manager=types.SimpleNamespace(acct_last_exit={}, sessions={}, broadcast_all=lambda m: None,
                                          broadcast_sessions=lambda: None))
        th = threading.Thread(target=server.ClaudeSession._pump_pty, args=(fs,)); th.start()
        for i in range(0, len(hdr), 5):
            os.write(wfd, hdr[i:i + 5])
        os.close(wfd); th.join(10)
        out = bytes(fs.ring)
        check(f"{name}: pump swaps the header", b"Local Qwen" in out and b"no billing" in out and word in out, out[:200])
        check(f"{name}: none of the CLI's header words left",
              b"Claude" not in out and b"Billing" not in out and b"Usage" not in out, out)
        check(f"{name}: viewers get the same bytes as the ring", b"".join(sent) == out)
        check(f"{name}: other output passes through", out.endswith(O + b"spinner in the same orange, untouched\r\n"))
    check("claude and codex are never rewritten",
          server.ENGINES["claude"].rewrites == () and server.ENGINES["codex"].rewrites == ())
    a, h = server._rewrite_stream(server.ENGINES["qwen"].rewrites, b"", b"hello " + O)
    check("a cut-off run is held, the rest passes", a == b"hello " and h == O, (a, h))

    server._qwen.update(data=None)
    check("no server → no button", server.qwen_meta() is None)

    print("\n" + ("FAILED: " + ", ".join(FAILED) if FAILED else "all ok"))
    sys.exit(1 if FAILED else 0)


if __name__ == "__main__":
    main()
