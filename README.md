

# Paging‑TAP‑RX

A tiny, pragmatic **TCP paging receiver** that understands **WaveWare/COMP2** (tilde pairs and two‑line format) and tolerates **TAP** frames. Built to ingest paging outputs from systems like **Arial Nurse Call** and write structured JSON.

> Default behavior: no modem handshake, listen on port **9000**, accept **capcode 1885**, and write a pretty JSON array to `events.json`.

---

## Features
- ✅ WaveWare / COMP2 support
  - `ID~Message~[ID2~Message2~…]` (tilde pairs)
  - `ID\r\nMessage\r\n` (classic two‑line)
- ✅ TAP tolerance: `STX … ETX <2 hex> [CR][LF]`
- ✅ Simple ACK/NAK semantics (ACK for valid parses)
- ✅ Dual outputs
  - **Pretty JSON array** (`--jsonfile`, default: `events.json`)
  - **NDJSON** (one object per line via `--outfile`, optional)
- ✅ Raw per‑connection hexdumps (`--rawlog DIR`)
- ✅ Zero‑config defaults tailored for Arial paging outputs

---

## Quick start
```bash
python3 paging_receiver.py --host 0.0.0.0 --port 9000
```
Defaults:
- `--no-handshake` = **on** (sit silent; some gateways only transmit to a quiet receiver)
- `--jsonfile` = **events.json** (pretty printed)
- `--json-pretty` = **on**
- `--capcode` = **1885**

> You can still enable a modem‑style handshake (`PG1`, `ID=`, `PASSWORD=`, `READY`) by **turning off** `--no-handshake` (see below).

---

## Command‑line options
```
--host <ip>             Bind address (default: 0.0.0.0)
--port <int>            TCP port (default: 9000)
--capcode <str>         Capcode/ID to accept when sender provides blank (default: 1885)
--outfile <path>        Also append newline‑delimited JSON (NDJSON) to this file
--jsonfile <path>       Write/maintain a JSON **array** of all events (default: events.json)
--json-pretty           Pretty‑print the JSON array (default: on)
--rawlog <dir>          Write per‑connection RX/TX hexdumps into this directory
--debug                 Verbose logging to stderr
--no-handshake          Do **not** send PG1/ID=/PASSWORD=/READY (default: on)
```

### Overriding defaults
```bash
# Turn the handshake ON (handshake banners are useful for some senders)
python3 paging_receiver.py --no-handshake=false

# Change capcode and output files
python3 paging_receiver.py --capcode 5555 --jsonfile /var/log/paging/events.json --outfile /var/log/paging/events.ndjson
```

> Tip (macOS): if nothing arrives, check the firewall: **System Settings → Network → Firewall → Options** and allow your Python process.

---

## What the receiver accepts
### WaveWare / COMP2 — tilde pairs
```
1885~Room 101 Call Button~
```
### WaveWare / COMP2 — two‑line
```
1885\r\n
Room 101 Call Button\r\n
```
### TAP (tolerant)
```
STX  "1234567\r\nM\r\nRoom 101\r\nCall Button"  ETX  2‑digit checksum  [CR][LF]
```

> Function code suffixes (`A`/`B`/`C`/`D`) on IDs are tolerated (e.g., `1885A`). The stored `id` excludes the suffix.

---

## Output formats
### NDJSON (optional `--outfile`)
One JSON object per line — perfect for `tail -f` and log processors.

### JSON array (default `--jsonfile`)
A single pretty‑printed JSON array that accumulates all events. Writes are **atomic** to avoid corruption (temp‑file then rename). Multiple concurrent connections are serialized with an `asyncio.Lock`.

Example array item:
```json
{
  "timestamp": "2025-11-06T14:23:58.123456+00:00",
  "client": "10.10.10.84:59642",
  "proto": "comp2",
  "id": "1885",
  "message": "Room 101 Call Button",
  "raw": "1885~Room 101 Call Button~"
}
```

---

## Integrating with Arial Nurse Call
1. **Destination**: Direct Socket → host: *receiver IP*, port: **9000**.
2. **Protocol**: try **WaveWare** (COMP2) first; if silent, try **TAP**.
3. **Routing**: ensure your test rule sends to capcode **1885** (or change `--capcode`).
4. If the sender expects banners: run with `--no-handshake=false`.

### Quick verification without the app
```bash
# Print raw bytes from sender
nc -lk 9000 | hexdump -C
```
If you see data here but not in the app, share a snippet and open an issue.

---

## Systemd unit example (Linux)
`/etc/systemd/system/paging-tap-rx.service`
```ini
[Unit]
Description=Paging TAP RX
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/bin/python3 /opt/Paging-TAP-RX/paging_receiver.py \
  --host 0.0.0.0 --port 9000 \
  --capcode 1885 --jsonfile /var/log/paging/events.json --json-pretty --no-handshake \
  --outfile /var/log/paging/events.ndjson --rawlog /var/log/paging/raw
WorkingDirectory=/opt/Paging-TAP-RX
Restart=always
User=pagerx
Group=pagerx

[Install]
WantedBy=multi-user.target
```
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now paging-tap-rx
```

---

## Docker (optional)
```dockerfile
FROM python:3.12-slim
WORKDIR /app
COPY paging_receiver.py .
EXPOSE 9000/tcp
CMD ["python", "paging_receiver.py", "--host", "0.0.0.0", "--port", "9000", "--no-handshake", "--jsonfile", "/data/events.json", "--json-pretty"]
```
Run:
```bash
docker build -t paging-tap-rx .
docker run -d --name taprx -p 9000:9000 -v $(pwd)/data:/data paging-tap-rx
```

---

## Troubleshooting
- **Connects but no messages**
  - Confirm routing to the Direct Socket destination and the capcode.
  - Try `--no-handshake=false` if your sender waits for `READY`.
  - Switch protocol between **WaveWare (COMP2)** and **TAP** in the sender.
  - Use `nc -lk 9000 | hexdump -C` to confirm bytes leave the sender.
- **JSON file keeps one line**
  - That’s just minified JSON. Enable `--json-pretty` (default is on).
- **File loses entries**
  - Should be fixed; the server uses a single shared writer + atomic writes.

---

## Development
```bash
python -m venv .venv && source .venv/bin/activate
python -m pip install --upgrade pip
# No deps required; pure stdlib
python paging_receiver.py --debug --no-handshake --jsonfile events.json --json-pretty
```

### Test injectors
- **Tilde pair**: `printf '1885~Test Message~\r\n' | nc 127.0.0.1 9000`
- **Two‑line**: `printf '1885\r\nTest Message\r\n' | nc 127.0.0.1 9000`
- **TAP**:
```python
python - <<'PY'
import socket, time
STX, ETX = 0x02, 0x03
payload = b"1234567\r\nM\r\nRoom 101\r\nCall Button"
cc = sum(payload) & 0xFF
frame = bytes([STX]) + payload + bytes([ETX]) + f"{cc:02X}".encode() + b"\r\n"
s=socket.create_connection(("127.0.0.1",9000)); s.sendall(frame); time.sleep(0.2)
PY
```

---

## License
MIT. See `LICENSE` (or treat this as MIT if the file is absent).