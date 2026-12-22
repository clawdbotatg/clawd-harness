#!/usr/bin/env python3
"""test_e2e.py — the fleet-e2e/1 handshake + record layer, including a REAL
synthesized WebAuthn assertion verified through the worker's actual passkey
verifier (webauthn.py + sign-count + require-UV). Covers the happy path and the
failure modes an auditor cares about. Exits non-zero on any failure.
"""
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

import e2e
import worker as workermod

RP_ID = "h.atg.link"
ORIGIN = "https://h.atg.link"
FAILED = []
# Computed from the formulas in E2E-PROTOCOL §5 with another HKDF (pyca's), not
# with e2e.py. Changing these means changing the wire format: bump PROTO.
KAT = {
    "k_m2w": "39a04ddf 13646f64 22339899 8f492094 2ba5ac0b 3f29c06f df15d5aa a8f0f94c",
    "k_w2m": "512fd597 dc029bf7 9ca73b2b aee34d1d f16ce849 7444779b a319e541 24e5488e",
    "webauthn_challenge": "7ae03dd9 1c1f5a33 9562dff2 3576346f da0b7798 a6f18f1a 4b32b82c eff2001e",
}


def check(name, cond):
    print(("  ✓ " if cond else "  ✗ ") + name)
    if not cond:
        FAILED.append(name)


class FakePasskey:
    """A software ES256 authenticator — stands in for Face ID in tests."""

    def __init__(self):
        self.priv = ec.generate_private_key(ec.SECP256R1())
        n = self.priv.public_key().public_numbers()
        self.x, self.y = n.x, n.y
        self.cred_id = os.urandom(16)
        self.count = 0

    def record(self):
        return {"id": e2e.b64u(self.cred_id), "x": format(self.x, "064x"),
                "y": format(self.y, "064x"), "sign_count": 0}

    def assertion(self, challenge, uv=True, count=None, origin=ORIGIN, rp_id=RP_ID):
        self.count = (self.count + 1) if count is None else count
        client = json.dumps({"type": "webauthn.get", "challenge": e2e.b64u(challenge),
                             "origin": origin}, separators=(",", ":")).encode()
        flags = 0x01 | (0x04 if uv else 0)
        auth = hashlib.sha256(rp_id.encode()).digest() + bytes([flags]) + self.count.to_bytes(4, "big")
        sig = self.priv.sign(auth + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return {"credentialId": e2e.b64u(self.cred_id), "clientDataJSON": e2e.b64u(client),
                "authenticatorData": e2e.b64u(auth), "signature": e2e.b64u(sig)}


def make_worker_verifier(passkey):
    """The REAL worker verifier, pointed at a temp passkeys file with this cred."""
    f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    json.dump([passkey.record()], f)
    f.close()
    workermod.PASSKEYS_FILE = Path(f.name)
    return workermod.make_passkey_verifier()


def run_handshake(idp, pk, verify, mid="austin-laptop", seen=None,
                  assertion_for=None):
    """Drive a full handshake; assertion_for hooks the attacks."""
    seen = seen if seen is not None else set()
    W = e2e.WorkerHandshake(idp, mid, verify, seen)
    C = e2e.ClientHandshake(mid, e2e.pub_raw(idp.public_key()), lambda ch: None)
    hello = C.client_hello()
    sh = W.server_hello(hello)
    # client verifies worker sig + derives keys; we inject the assertion ourselves
    epk_w = e2e.b64u_dec(sh["epk_w"]); n_w = e2e.b64u_dec(sh["n_w"])
    ik_w = e2e.b64u_dec(sh["ik_w"]); sig = e2e.b64u_dec(sh["sig_w"])
    if not e2e.verify_raw(ik_w, sig, e2e.sha256(e2e.lp(
            e2e.PROTO, mid.encode(), C.epk_m, C.n_m, epk_w, n_w, ik_w))):
        raise e2e.E2EError("worker-sig")          # client aborts (tampered ServerHello)
    Z = e2e.ecdh(C.eph, epk_w)
    keys = e2e.key_schedule(Z, mid, C.epk_m, C.n_m, epk_w, n_w, ik_w)
    challenge = keys["webauthn_challenge"]
    assertion = (assertion_for or pk.assertion)(challenge)
    cf_m = e2e.hmac.new(keys["kc_m"], b"fleet-e2e/1 client-finished", e2e.hashlib.sha256).digest()
    done, wsess = W.finish({"assertion": assertion, "cf_m": e2e.b64u(cf_m)})
    expect = e2e.hmac.new(keys["kc_w"], b"fleet-e2e/1 server-finished", e2e.hashlib.sha256).digest()
    assert e2e.hmac.compare_digest(expect, e2e.b64u_dec(done["cf_w"]))
    return e2e.Session(keys, "mobile"), wsess


def main():
    idp = e2e.gen_ec()
    pk = FakePasskey()
    verify = make_worker_verifier(pk)

    print("happy path:")
    csess, wsess = run_handshake(idp, pk, verify)
    check("full handshake with a real WebAuthn assertion", csess.k_send == wsess.k_recv)
    rec = csess.seal(e2e.KIND_JSON, b'{"type":"input","data":"ls\\n"}')
    kind, pt = wsess.open(rec)
    check("worker decrypts an mobile control frame", kind == e2e.KIND_JSON and b"ls" in pt)
    back = wsess.seal(e2e.KIND_BIN, b"\x1b[2J terminal bytes")
    k2, pt2 = csess.open(back)
    check("mobile decrypts a worker PTY record", k2 == e2e.KIND_BIN and b"terminal" in pt2)

    print("record layer:")
    r = csess.seal(e2e.KIND_JSON, b"x")
    wsess.open(r)
    check("replayed record rejected", _raises(lambda: wsess.open(r)))
    a = csess.seal(e2e.KIND_JSON, b"a"); b = csess.seal(e2e.KIND_JSON, b"b")
    wsess.open(b)
    check("reordered (older seq) record rejected", _raises(lambda: wsess.open(a)))
    bad = bytearray(csess.seal(e2e.KIND_JSON, b"y")); bad[-1] ^= 1
    check("tampered ciphertext rejected", _raises(lambda: wsess.open(bytes(bad))))

    print("authentication failures:")
    check("wrong-challenge assertion rejected",
          _raises(lambda: run_handshake(idp, pk, verify,
                  assertion_for=lambda ch: pk.assertion(os.urandom(32))), "passkey"))
    check("assertion without user-verification (no biometric) rejected",
          _raises(lambda: run_handshake(idp, pk, verify,
                  assertion_for=lambda ch: pk.assertion(ch, uv=False)), "passkey"))
    check("non-incrementing sign-count (cloned authenticator) rejected",
          _raises(lambda: run_handshake(idp, pk, verify,
                  assertion_for=lambda ch: pk.assertion(ch, count=1)), "passkey"))   # count stuck at 1
    check("tampered ServerHello (worker sig) aborts the client",
          _raises(lambda: tampered_shello(idp, verify), "worker-sig"))
    check("wrong worker identity (pin mismatch) aborts the client",
          _raises(lambda: _pin_attack(pk, verify), "pin"))
    check("downgraded proto rejected by worker",
          _raises(lambda: _downgrade(idp, pk, verify), "proto"))

    print("curve / encoding validation:")
    check("off-curve public point rejected by load_pub",
          _raises(lambda: e2e.load_pub(b"\x04" + b"\x01" * 64)))
    check("point-at-infinity / wrong-length point rejected",
          _raises(lambda: e2e.load_pub(b"\x00")))
    check("ServerHello with an off-curve mobile ephemeral fails the handshake",
          _raises(lambda: e2e.WorkerHandshake(idp, "austin-laptop", verify, set()).server_hello(
              {"epk_m": e2e.b64u(b"\x04" + b"\x02" * 64), "n_m": e2e.b64u(os.urandom(32)),
               "proto": "fleet-e2e/1"})))

    print("session expiry:")
    csess2, wsess2 = run_handshake(idp, pk, verify)
    rec2 = csess2.seal(e2e.KIND_JSON, b"late")
    idle = wsess2.idle_deadline
    check("record past the idle TTL rejected",
          _raises(lambda: wsess2.open(rec2, now=idle + 1), "expired"))
    # active until the very end: only the hard limit can refuse this one
    hard = wsess2.established + e2e.MAX_TTL
    wsess2.idle_deadline = hard + e2e.IDLE_TTL
    check("record past the hard TTL rejected, however active the session",
          _raises(lambda: wsess2.open(rec2, now=hard + 1), "expired"))
    check("…and accepted just before it", wsess2.open(rec2, now=hard - 1)[1] == b"late")

    print("known-answer vector (E2E-PROTOCOL §9):")
    ks = e2e.key_schedule(bytes(range(32)), "austin-laptop", b"\x04" + b"\x11" * 64, b"\x22" * 32,
                          b"\x04" + b"\x33" * 64, b"\x44" * 32, b"\x04" + b"\x55" * 64)
    for name, want in KAT.items():
        check(name, ks[name] == bytes.fromhex(want))

    if FAILED:
        print("\nFAILURES:", FAILED)
        sys.exit(1)
    print("\nPASSED: fleet-e2e/1 handshake + records + passkey checks all hold")


def _raises(fn, why=None):
    """True iff fn raises; with `why`, only that E2EError counts, so another
    check failing first can't stand in for the one under test."""
    try:
        fn(); return False
    except Exception as e:
        return why is None or (isinstance(e, e2e.E2EError) and str(e) == why)


def fresh_point():
    """A valid P-256 public point. Random bytes are off the curve and fail in ECDH."""
    return e2e.pub_raw(e2e.gen_ec().public_key())


def tampered_shello(idp, verify, mid="austin-laptop"):
    """The relay swaps the worker's ephemeral for its own; the pinned client must
    refuse on the signature."""
    W = e2e.WorkerHandshake(idp, mid, verify, set())
    C = e2e.ClientHandshake(mid, e2e.pub_raw(idp.public_key()), lambda ch: None)
    C.client_auth(dict(W.server_hello(C.client_hello()), epk_w=e2e.b64u(fresh_point())))


def _pin_attack(pk, verify):
    # client pinned to idp1, but a different worker identity answers
    idp1, idp2 = e2e.gen_ec(), e2e.gen_ec()
    mid = "austin-laptop"
    W = e2e.WorkerHandshake(idp2, mid, verify, set())
    C = e2e.ClientHandshake(mid, e2e.pub_raw(idp1.public_key()), lambda ch: None)
    C.client_auth(W.server_hello(C.client_hello()))   # raises pin


def _downgrade(idp, pk, verify):
    mid = "austin-laptop"
    W = e2e.WorkerHandshake(idp, mid, verify, set())
    W.server_hello({"epk_m": e2e.b64u(fresh_point()),
                    "n_m": e2e.b64u(os.urandom(32)), "proto": "fleet-e2e/2"})  # raises proto


if __name__ == "__main__":
    main()
