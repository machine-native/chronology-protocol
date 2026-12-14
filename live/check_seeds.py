#!/usr/bin/env python3
"""Independently check that every seed serves the same chain.

For each seed: v0.1 handshake, `getblocks` from the genesis locator, then compare
the advertised inventory against every other seed. Agreement is decided from the
block hashes themselves, not from any node's self-reporting.

A disagreement is not automatically a fault: seeds legitimately differ by a block
or two while a new block propagates. The output distinguishes "behind/ahead by N"
from "forked at height H", because only the latter is a problem.

Usage:
  python live/check_seeds.py                       # the default seed
  python live/check_seeds.py seed2.example:18026 seed3.example:18026
"""
from __future__ import annotations
import hashlib, socket, struct, sys, time

MAGIC = bytes.fromhex("f00ba726")
GENESIS = "00000000ad12f3ecd9b14e4276ac98936fb0d658f05dce95ad35d18fceee208a"
DEFAULT = ["bitcoin.bitcoin-lab.org:18026"]


def _msg(c, p):
    return MAGIC + c.encode().ljust(12, b"\x00") + struct.pack("<I", len(p)) + p


def _varint(n):
    return bytes([n]) if n < 0xFD else b"\xfd" + struct.pack("<H", n)


def _read(sock):
    hdr = b""
    while len(hdr) < 20:
        c = sock.recv(20 - len(hdr))
        if not c:
            return None, None
        hdr += c
    if hdr[:4] != MAGIC:
        return "BAD-MAGIC", hdr[:4]
    cmd = hdr[4:16].rstrip(b"\x00").decode(errors="replace")
    size = struct.unpack("<I", hdr[16:20])[0]
    body = b""
    while len(body) < size:
        c = sock.recv(min(65536, size - len(body)))
        if not c:
            break
        body += c
    return cmd, body


def inventory(host, port, timeout=20):
    """Return (list of block hashes from height 1, peer protocol version)."""
    ip = socket.gethostbyname(host)
    s = socket.create_connection((ip, port), timeout=timeout)
    s.settimeout(timeout)
    try:
        s.sendall(_msg("version", struct.pack("<i", 209) + struct.pack("<Q", 1)
                       + struct.pack("<q", int(time.time()))
                       + struct.pack("<Q", 1) + b"\x00" * 10 + b"\xff\xff"
                       + socket.inet_aton("0.0.0.0") + struct.pack(">H", port)))
        # A seed answers one getblocks with at most 2000 hashes. Asking once
        # from the genesis locator therefore reported "height 2000" for every
        # seed once the chain passed it, and agreement over the first 2000
        # blocks hid everything after (found 2026-12-14). Page instead: ask
        # again from the last hash received until the seed goes silent.
        # Silence before any page is a failure, never an empty chain.
        def getblocks_from(h):
            s.sendall(_msg("getblocks", struct.pack("<i", 209) + _varint(1)
                           + h + b"\x00" * 32))

        ver, inv, seen = None, [], set()
        deadline = time.time() + 180
        while time.time() < deadline:
            try:
                cmd, body = _read(s)
            except (TimeoutError, socket.timeout):
                if inv:
                    break                      # asked for more, got silence: tip
                raise RuntimeError("no inv within timeout")
            if cmd is None:
                if inv:
                    break
                raise RuntimeError("closed before inv")
            if cmd == "BAD-MAGIC":
                raise RuntimeError(f"wrong network magic {body.hex()}")
            if cmd == "version":
                ver = struct.unpack("<i", body[:4])[0]
                s.sendall(_msg("verack", b""))
                getblocks_from(bytes.fromhex(GENESIS)[::-1])
            elif cmd == "inv":
                n = body[0] if body[0] < 0xFD else struct.unpack("<H", body[1:3])[0]
                off = 1 if body[0] < 0xFD else 3
                page = [body[off + i*36 + 4: off + i*36 + 36]
                        for i in range(n)
                        if struct.unpack("<I", body[off + i*36: off + i*36 + 4])[0] == 2]
                new = [h for h in page if h not in seen]
                if not new:
                    break
                inv.extend(new)
                seen.update(new)
                getblocks_from(new[-1])
        if not inv:
            raise RuntimeError("no inv within timeout")
        # Silence ends the read only if the peer is still answering. A peer that
        # stalled mid-read is also silent, and counting that as the tip would
        # report a truncated chain as a shorter one. So ask for the last block:
        # if it arrives, the silence meant "nothing after this".
        s.sendall(_msg("getdata", _varint(1) + struct.pack("<I", 2) + inv[-1]))
        end = time.time() + timeout
        while time.time() < end:
            try:
                cmd, body = _read(s)
            except (TimeoutError, socket.timeout):
                break
            if cmd is None:
                break
            if cmd == "block" and hashlib.sha256(hashlib.sha256(body[:80]).digest()).digest() == inv[-1]:
                return [h[::-1].hex() for h in inv], ver
        raise RuntimeError(f"peer went silent after {len(inv)} blocks and did not "
                           "answer a getdata for the last one; height unknown "
                           f"(at least {len(inv)})")
    finally:
        s.close()


def main():
    targets = sys.argv[1:] or DEFAULT
    results = {}
    for t in targets:
        host, _, port = t.partition(":")
        port = int(port or 18026)
        try:
            inv, ver = inventory(host, port)
            results[t] = inv
            print(f"{t:<40} OK   height {len(inv):<6} tip {inv[-1][:24]}…  (proto {ver})")
        except Exception as e:
            results[t] = None
            print(f"{t:<40} FAIL {e}")

    live = {k: v for k, v in results.items() if v}
    if len(live) < 2:
        print("\n(only one reachable seed — nothing to cross-check)")
        return 0 if live else 1

    print()
    names = list(live)
    ok = True
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            a, b = live[names[i]], live[names[j]]
            common = min(len(a), len(b))
            fork = next((h + 1 for h in range(common) if a[h] != b[h]), None)
            if fork:
                print(f"FORK  {names[i]} vs {names[j]} diverge at height {fork}")
                ok = False
            else:
                d = len(a) - len(b)
                rel = "level" if d == 0 else (f"{names[i]} ahead by {d}" if d > 0
                                              else f"{names[j]} ahead by {-d}")
                print(f"AGREE {names[i]} vs {names[j]} — same chain, {rel}")
    print("\nall seeds agree" if ok else "\nDISAGREEMENT — investigate before trusting any tip")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
