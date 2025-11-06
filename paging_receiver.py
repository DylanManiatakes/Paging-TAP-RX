#!/usr/bin/env python3
"""
Minimal Paging Receiver (WaveWare/COMP2/TAP-tolerant)

Goals:
- Behave like a simple paging receiver on TCP port (default 9000).
- Hardcode a capcode (default 1885) to accept when sender gives a blank ID.
- Do the classic modem-ish handshake: PG1\r\nID=\r\n, expect CR-terminated ID, then PASSWORD=, READY.
- Accept message formats:
  1) WaveWare tilde pairs:  <ID>~<Message>~ [<ID2>~<Message2>~...]
  2) COMP2 two-line:       <ID>\r\n<Message>\r\n
  3) TAP framed:           STX ... ETX <2 hex> [CR][LF]

Output:
- One-line TXT preview
- Newline-delimited JSON to stdout (and optional --outfile)

This script is intentionally small, robust, and logs raw RX/TX if requested.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from typing import Optional

STX = 0x02
ETX = 0x03
ACK = b"\x06"
NAK = b"\x15"
CRLF = b"\r\n"

import os
import tempfile

class JsonArrayStore:
    """Append events into a single JSON file as an array (not NDJSON).
    - Loads existing array on startup.
    - Uses an asyncio.Lock to serialize concurrent writes across connections.
    - Writes atomically by writing to a temp file then renaming.
    - Optional pretty printing for readability.
    """
    def __init__(self, path: Optional[str], pretty: bool = False):
        import asyncio as _asyncio
        self.path = path
        self.pretty = pretty
        self._cache = []
        self._lock = _asyncio.Lock()
        if not path:
            return
        try:
            if os.path.exists(path):
                with open(path, "rb") as f:
                    data = f.read().strip()
                    if data:
                        arr = json.loads(data.decode("utf-8", errors="replace"))
                        if isinstance(arr, list):
                            self._cache = arr
        except Exception:
            # If corrupt, start fresh but don't crash the receiver
            self._cache = []

    def _atomic_write(self, payload: bytes):
        d = os.path.dirname(self.path) or "."
        base = os.path.basename(self.path)
        fd, tmp = tempfile.mkstemp(prefix=base+".", dir=d)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(payload)
            os.replace(tmp, self.path)
        finally:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except Exception:
                pass

    async def append(self, obj: dict):
        if not self.path:
            return
        async with self._lock:
            self._cache.append(obj)
            try:
                if self.pretty:
                    payload = json.dumps(self._cache, ensure_ascii=False, indent=2).encode("utf-8")
                else:
                    payload = json.dumps(self._cache, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                self._atomic_write(payload)
            except Exception as e:
                sys.stderr.write(f"[WARN] Failed to write JSON file '{self.path}': {e}\n")

def now_iso():
    return datetime.now(timezone.utc).isoformat()

@dataclass
class Event:
    timestamp: str
    client: str
    proto: str
    id: Optional[str]
    message: str
    raw: str

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

class RawLog:
    def __init__(self, base: Optional[str], peername: str):
        self.f = None
        if base:
            ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            safe = peername.replace(":", "_")
            path = f"{base.rstrip('/')}/rx_{ts}_{safe}.log"
            try:
                self.f = open(path, "ab", buffering=0)
                self.write(b"# raw hexdump for "+peername.encode()+b"\n")
            except Exception:
                self.f = None
    def write(self, b: bytes, dir:str="RX:"):
        if not self.f:
            return
        try:
            hexs = " ".join(f"{x:02X}" for x in b)
            self.f.write(dir.encode()+b" "+b+b"\nHEX "+hexs.encode()+b"\n")
        except Exception:
            pass
    def close(self):
        try:
            if self.f:
                self.f.close()
        except Exception:
            pass

def dbg(enabled: bool, *args):
    if enabled:
        print("[DBG]", *args, file=sys.stderr)

def compute_tap_checksum(payload: bytes) -> int:
    return sum(payload) & 0xFF

async def readuntil(reader: asyncio.StreamReader, marker: bytes, timeout: float = 10.0) -> bytes:
    buf = bytearray()
    while True:
        b = await asyncio.wait_for(reader.read(1), timeout=timeout)
        if not b:
            raise asyncio.IncompleteReadError(bytes(buf), None)
        buf += b
        if buf.endswith(marker):
            return bytes(buf)

async def read_line(reader: asyncio.StreamReader, timeout: float = 10.0) -> bytes:
    # Accept CRLF/LF/CR line endings
    buf = bytearray()
    while True:
        b = await asyncio.wait_for(reader.read(1), timeout=timeout)
        if not b:
            raise asyncio.IncompleteReadError(bytes(buf), None)
        buf += b
        if b in (b"\r", b"\n"):
            # swallow paired LF after CR if present
            if b == b"\r":
                try:
                    nxt = await asyncio.wait_for(reader.read(1), timeout=0.02)
                    if nxt == b"\n":
                        buf += nxt
                    else:
                        if nxt:
                            buf += nxt
                except asyncio.TimeoutError:
                    pass
            return bytes(buf)

async def read_tap_block(reader: asyncio.StreamReader, timeout: float = 30.0) -> bytes:
    """Read a STX...ETX<cc><cc>[CR][LF] frame. Caller must have consumed STX."""
    async def rb():
        return await asyncio.wait_for(reader.read(1), timeout=timeout)
    buf = bytearray([STX])
    # payload until ETX
    while True:
        b = await rb()
        if not b:
            raise asyncio.IncompleteReadError(bytes(buf), None)
        buf += b
        if b == bytes([ETX]):
            break
    # checksum (2 ASCII hex)
    for _ in range(2):
        c = await rb()
        if not c:
            raise asyncio.IncompleteReadError(bytes(buf), None)
        buf += c
    # optional CR/LF
    try:
        nxt = await asyncio.wait_for(reader.read(1), timeout=0.05)
        if nxt in (b"\r", b"\n"):
            buf += nxt
            if nxt == b"\r":
                try:
                    nxt2 = await asyncio.wait_for(reader.read(1), timeout=0.02)
                    if nxt2 == b"\n":
                        buf += nxt2
                    else:
                        if nxt2:
                            buf += nxt2
                except asyncio.TimeoutError:
                    pass
        else:
            if nxt:
                buf += nxt
    except asyncio.TimeoutError:
        pass
    return bytes(buf)

async def handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, capcode: str, debug: bool, rawlog_dir: Optional[str], outfile_path: Optional[str], store: Optional[JsonArrayStore], no_handshake: bool):
    peer = writer.get_extra_info("peername")
    addr = f"{peer[0]}:{peer[1]}" if isinstance(peer, tuple) else str(peer)
    rlog = RawLog(rawlog_dir, addr) if rawlog_dir else None
    out = open(outfile_path, "a", buffering=1) if outfile_path else None
    dbg(debug, f"{addr} connected")

    def w(b: bytes):
        if rlog: rlog.write(b, "TX:")
        writer.write(b)

    try:
        # Handshake
        if not no_handshake:
            w(b"PG1"+CRLF); w(b"ID="+CRLF); await writer.drain()
            # Read ID (allow blank line → use capcode)
            try:
                line = await read_line(reader, timeout=8.0)
                if rlog: rlog.write(line, "RX:")
                ident = line.decode(errors="replace").strip() or capcode
            except Exception:
                ident = capcode
            # Ask for password (ignore content), then READY
            w(b"PASSWORD="+CRLF); await writer.drain()
            try:
                pw = await read_line(reader, timeout=4.0)
                if rlog and pw: rlog.write(pw, "RX:")
            except Exception:
                pass
            w(b"READY"+CRLF); await writer.drain()
            dbg(debug, f"{addr} READY (id {ident})")

        pending_pid: Optional[str] = None
        buf = bytearray()

        while True:
            b = await reader.read(1)
            if not b:
                break
            if rlog: rlog.write(b, "RX:")
            buf += b

            # If STX appears, parse a TAP frame right away
            if b == bytes([STX]):
                try:
                    frame = await read_tap_block(reader, timeout=30.0)
                    if rlog: rlog.write(frame[1:], "RX:")
                    # Parse TAP
                    try:
                        etx_i = frame.index(bytes([ETX]))
                        payload = frame[1:etx_i]
                        trailer = frame[etx_i+1:]
                        # strip CR/LF
                        if trailer.endswith(b"\r\n"):
                            trailer = trailer[:-2]
                        elif trailer.endswith(b"\r") or trailer.endswith(b"\n"):
                            trailer = trailer[:-1]
                        # checksum optional
                        msg_text = payload.decode("latin-1", errors="replace")
                        lines = [x for x in msg_text.replace("\r", "\n").split("\n") if x != ""]
                        pid = lines[0] if lines else None
                        text = "\n".join(lines[2:]) if len(lines) >= 3 else "\n".join(lines[1:]) if len(lines) >= 2 else msg_text
                        evt = Event(timestamp=now_iso(), client=addr, proto="tap", id=pid, message=text, raw=msg_text)
                        print(f"TXT {evt.timestamp} {addr} TAP: {pid or ''} {text}")
                        print(evt.to_json())
                        if out: out.write(evt.to_json()+"\n")
                        if store: await store.append(asdict(evt))
                        w(ACK+CRLF); await writer.drain()
                    except Exception as e:
                        sys.stderr.write(f"[WARN] TAP parse err {addr}: {e}\n")
                        w(NAK+CRLF); await writer.drain()
                except Exception as e:
                    sys.stderr.write(f"[WARN] TAP frame read err {addr}: {e}\n")
                    continue
                buf.clear()
                continue

            # If we see a newline or carriage return, treat current buffer as a complete line
            if b in (b"\r", b"\n"):
                line = bytes(buf).decode(errors="replace").strip()
                buf.clear()
                if not line:
                    continue

                # WaveWare tilde-pairs: ID~Message~... (we may get multiple pairs in one line)
                if "~" in line:
                    parts = [p for p in line.split("~") if p != ""]
                    i = 0
                    while i + 1 < len(parts):
                        pid = parts[i].strip(); msg = parts[i+1]
                        i += 2
                        # Allow A/B/C/D suffix
                        func = None
                        if pid and pid[-1:].upper() in ("A","B","C","D") and pid[:-1].isdigit():
                            func = pid[-1:].upper(); pid = pid[:-1]
                        # If a fixed capcode is required, ignore others
                        if capcode and pid != capcode:
                            continue
                        evt = Event(timestamp=now_iso(), client=addr, proto="comp2", id=pid, message=msg.strip(), raw=line)
                        print(f"TXT {evt.timestamp} {addr} COMP2: {pid} {func or ''} {evt.message}")
                        print(evt.to_json())
                        if out: out.write(evt.to_json()+"\n")
                        if store: await store.append(asdict(evt))
                    w(ACK+CRLF); await writer.drain()
                    continue

                # Classic two-line COMP2: first an ID line, then message
                def looks_like_id(s: str) -> bool:
                    if not s: return False
                    s = s.strip()
                    if len(s) > 11: return False
                    core = s[:-1] if s[-1:].upper() in ("A","B","C","D") else s
                    return core.isalnum()

                if pending_pid is None and looks_like_id(line):
                    pending_pid = line
                    w(ACK+CRLF); await writer.drain()
                    continue
                elif pending_pid is not None:
                    pid = pending_pid; pending_pid = None
                    func = None
                    if pid[-1:].upper() in ("A","B","C","D") and pid[:-1].isalnum():
                        func = pid[-1:].upper(); pid = pid[:-1]
                    if capcode and pid != capcode:
                        w(ACK+CRLF); await writer.drain()
                        continue
                    evt = Event(timestamp=now_iso(), client=addr, proto="comp2", id=pid, message=line, raw=pid+"\r"+line)
                    print(f"TXT {evt.timestamp} {addr} COMP2: {pid} {func or ''} {line}")
                    print(evt.to_json())
                    if out: out.write(evt.to_json()+"\n")
                    if store: await store.append(asdict(evt))
                    w(ACK+CRLF); await writer.drain()
                    continue

                # Unknown chatter, ignore (ACK to be polite)
                w(ACK+CRLF); await writer.drain()
                continue

        # End while
    except Exception as e:
        sys.stderr.write(f"[WARN] conn {addr}: {e}\n")
    finally:
        try:
            writer.close(); await writer.wait_closed()
        except Exception:
            pass
        if rlog: rlog.close()
        if out: out.close()

async def run_server(host: str, port: int, capcode: str, debug: bool, rawlog: Optional[str], outfile: Optional[str], jsonfile: Optional[str], json_pretty: bool, no_handshake: bool):
    store = JsonArrayStore(jsonfile, pretty=json_pretty) if jsonfile else None
    server = await asyncio.start_server(
        lambda r, w: handle_conn(r, w, capcode=capcode, debug=debug, rawlog_dir=rawlog, outfile_path=outfile, store=store, no_handshake=no_handshake),
        host, port
    )
    addrs = ", ".join(str(s.getsockname()) for s in (server.sockets or []))
    print(f"[INFO] Paging receiver listening on {addrs} (capcode {capcode})")
    async with server:
        await server.serve_forever()

def main():
    ap = argparse.ArgumentParser(description="Minimal Paging Receiver (WaveWare/COMP2/TAP)")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=9000)
    ap.add_argument("--capcode", default="1885", help="Default capcode or fallback ID if sender sends blank")
    ap.add_argument("--outfile", help="Append newline-delimited JSON here")
    ap.add_argument("--jsonfile", default="events.json", help="Write a valid JSON array of all events to this file (atomic updates) [default: events.json]")
    ap.add_argument("--json-pretty", action="store_true", default=True, help="Pretty-print the JSON array (indent=2) [default: on]")
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--rawlog", help="Directory for per-connection RX/TX hexdumps")
    ap.add_argument("--no-handshake", action="store_true", default=True, help="Do not send PG1/ID=/PASSWORD=/READY; sit silent [default: on]")
    args = ap.parse_args()

    try:
        asyncio.run(run_server(args.host, args.port, args.capcode, args.debug, args.rawlog, args.outfile, args.jsonfile, args.json_pretty, args.no_handshake))
    except KeyboardInterrupt:
        print("\n[INFO] Shutting down")

if __name__ == "__main__":
    main()
