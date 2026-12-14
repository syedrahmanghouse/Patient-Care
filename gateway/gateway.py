"""Patient Gateway — bridges Arduino serial ↔ cloud backend.

Replaces the old test.py Telegram bot. Two concurrent loops:

1. Serial reader: parses button presses → POSTs to /api/v1/gateway/events
2. WebSocket client: holds /ws/gateway open to receive MSG/REM/EMERGENCY/ACK
   commands from the backend, then writes them to the Arduino over serial
   (and optionally speaks them locally).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import secrets
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import httpx
import serial
from serial.tools import list_ports
import websockets

from config import cfg
from speech import speak

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("gateway")

KNOWN_BUTTONS = {"WATER", "MEDICINE", "HELP", "BATHROOM"}
_LOCAL_SPEECH = {
    "WATER": "Patient needs water",
    "MEDICINE": "Patient needs medicine",
    "HELP": "Emergency help needed",
    "BATHROOM": "Patient needs the bathroom",
}


def _ws_url() -> str:
    """Credentials travel in the first frame, never the URL."""
    parsed = urlparse(cfg.backend_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return urlunparse((scheme, parsed.netloc, "/ws/pi", "", "", ""))


def gateway_key(path: Path) -> str:
    """Persist a private device identity separately from short-lived pairings."""
    if not path.exists():
        key = secrets.token_urlsafe(32)
        with open(path, "x", opener=lambda p, flags: os.open(p, flags, 0o600)) as handle:
            handle.write(key)
            handle.flush()
            os.fsync(handle.fileno())
    value = path.read_text().strip()
    if len(value) != 43:
        raise ValueError("Invalid gateway key file")
    return value


@dataclass
class Pairing:
    token: str = field(default="", repr=False)


@dataclass(frozen=True)
class Tap:
    kind: str
    token: str = field(default=cfg.device_token, repr=False)
    received_ms: int = field(default_factory=lambda: time.time_ns() // 1_000_000)
    started: float = field(default_factory=time.monotonic)
    key: str = field(default_factory=lambda: str(uuid.uuid4()))


async def report_event(client: httpx.AsyncClient, tap: Tap, attempts: int = 20) -> bool:
    """Retry a tap with the same ID so a lost reply cannot create another alert."""
    for attempt in range(1, attempts + 1):
        try:
            r = await client.post(
                "/api/v1/gateway/events",
                headers={
                    "Authorization": f"Bearer {tap.token}",
                    "Idempotency-Key": tap.key,
                    "X-Gateway-Received-Ms": str(tap.received_ms),
                },
                json={"type": tap.kind},
                timeout=httpx.Timeout(10, connect=5),
            )
            r.raise_for_status()
            alert = r.json()
            if not isinstance(alert, dict) or not alert.get("id"):
                raise ValueError("no alert ID")
            log.info("reported %s → %s in %.0f ms (attempt %d)", tap.kind, alert["id"],
                     1000 * (time.monotonic() - tap.started), attempt)
            return True
        except (httpx.HTTPError, ValueError) as exc:
            transient = isinstance(exc, httpx.TransportError) or (
                isinstance(exc, httpx.HTTPStatusError)
                and (exc.response.status_code >= 500 or exc.response.status_code in (408, 429))
            )
            if not transient or attempt == attempts:
                log.error("failed to report %s: %s", tap.kind, type(exc).__name__)
                return False
            delay = min(15, 2 ** (attempt - 1))
            log.warning("report %s failed (%s), retry in %ds", tap.kind, type(exc).__name__, delay)
            await asyncio.sleep(delay)
    return False


async def keep_warm(client: httpx.AsyncClient) -> None:
    """Keep TLS open across quiet periods, without blocking the USB reader."""
    first = True
    while True:
        try:
            response = await client.get("/health", timeout=5)
            response.raise_for_status()
            if first:
                log.info("backend health OK")
                first = False
        except httpx.HTTPError as exc:
            log.warning("backend health check failed: %s", type(exc).__name__)
        await asyncio.sleep(20)


def _write_serial(ser: serial.Serial, raw: str) -> None:
    try:
        ser.write(raw.encode("utf-8"))
    except Exception as e:  # noqa: BLE001
        log.warning("serial write failed: %s", e)


async def serial_lines(ser: serial.Serial):
    """Reassemble fragmented lines, dropping entire oversized frames."""
    pending = bytearray()
    overflow = False
    while True:
        for byte in ser.read(min(ser.in_waiting, 512)):
            if byte != 10:
                if len(pending) < 128:
                    pending.append(byte)
                else:
                    overflow = True
                continue
            line = "" if overflow else pending.decode("ascii", errors="replace").strip().upper()
            pending.clear()
            overflow = False
            if line:
                yield line
        await asyncio.sleep(0.005)


async def identify_menu(ser: serial.Serial) -> None:
    ser.write(b"INFO\n")
    async for line in serial_lines(ser):
        if line.startswith("PATIENT_MENU,TFT=") and ",CAL=" in line:
            log.info("[serial] %s", line)
            return


def uno_port(usb_serial: str) -> str:
    """Select the original Uno even when the Mega enumerates first."""
    matches = [
        port.device for port in list_ports.comports()
        if port.serial_number == usb_serial
        and port.vid in {0x2341, 0x2A03}
        and port.pid in {0x0001, 0x0043}
    ]
    if len(matches) != 1:
        raise serial.SerialException("Configured Arduino Uno is missing or ambiguous")
    return matches[0]


async def serial_loop(
    ser: serial.Serial, client: httpx.AsyncClient | None, menu: bool = False,
    pairing: Pairing | None = None,
) -> None:
    queue: asyncio.Queue[Tap] = asyncio.Queue(maxsize=200)

    async def read_buttons() -> None:
        async for line in serial_lines(ser):
            if line.startswith("PATIENT_MENU,") or line == "SYSTEM_STARTED":
                log.info("[serial] %s", line)
            if line not in KNOWN_BUTTONS:
                continue
            if client is None:
                log.info("demo tap %s (no alert)", line)
                if menu:
                    _write_serial(ser, f"DEMO:{line}\n")
                continue
            if pairing is not None and not pairing.token:
                log.warning("No bed assigned, tap not sent")
                if menu:
                    _write_serial(ser, f"UNCONFIRMED:{line}\n")
                continue
            # Capture the assignment at USB receipt. Retries must never follow
            # a reassigned Pi into another patient's bed.
            tap = Tap(line, token=pairing.token if pairing is not None else cfg.device_token)
            log.info("received %s over USB at %d ms", line, tap.received_ms)
            try:
                queue.put_nowait(tap)
            except asyncio.QueueFull:
                log.error("event queue full, could not enqueue %s", line)
                if menu:
                    _write_serial(ser, f"UNCONFIRMED:{line}\n")

    async def reporter_loop() -> None:
        assert client is not None
        while True:
            tap = await queue.get()
            try:
                # The optional interactive menu expects an immediate result.
                delivered = await report_event(client, tap, attempts=1 if menu else 20)
                if menu:
                    status = "SENT" if delivered else "UNCONFIRMED"
                    _write_serial(ser, f"{status}:{tap.kind}\n")
                await asyncio.to_thread(speak, _LOCAL_SPEECH[tap.kind])
            finally:
                queue.task_done()

    if client is None:
        await read_buttons()
    else:
        await asyncio.gather(read_buttons(), reporter_loop())


async def menu_heartbeat(ser: serial.Serial, connected: asyncio.Event, demo: bool) -> None:
    """The Uno shows a disconnected state if it stops hearing from us."""
    while True:
        state = "DEMO" if demo else ("ONLINE" if connected.is_set() else "OFFLINE")
        ser.write(f"{state}\n".encode("ascii"))
        await asyncio.sleep(3)


def _display_text(text: str) -> str:
    # The Uno uses newline-delimited commands and a 96-byte input buffer.
    message = " ".join(text.split()).encode("ascii", "replace").decode()
    return message if len(message) <= 90 else message[:87] + "..."


async def _handle_inbound(ser: serial.Serial, event: dict, menu: bool = False) -> None:
    kind = event.get("kind", "")
    if kind == "MSG":
        text = event.get("text", "")
        log.info("[backend → patient] MSG %r", text)
        _write_serial(ser, f"MSG:{_display_text(text) if menu else text}\n")
        await asyncio.to_thread(speak, text)
    elif kind == "REM":
        text = event.get("message", "")
        log.info("[backend → patient] REM %r", text)
        _write_serial(ser, f"REM:{_display_text(text) if menu else text}\n")
        await asyncio.to_thread(speak, text)
    elif kind == "EMERGENCY":
        log.warning("[backend → patient] EMERGENCY")
        _write_serial(ser, "EMERGENCY\n")
        await asyncio.to_thread(speak, "Emergency triggered")
    elif kind == "ACK":
        log.info("[backend → patient] ACK %s", event.get("alert_id"))
        _write_serial(ser, "ACK\n")
    else:
        log.info("[backend → patient] unknown event: %s", event)


async def ws_loop(
    ser: serial.Serial, connected: asyncio.Event, menu: bool, pairing: Pairing, key: str,
) -> None:
    """Stay online while waiting for an administrator to select a bed."""
    hello = json.dumps({
        "key": key, "token": cfg.device_token, "serial_id": cfg.gateway_serial,
        "enrollment_key": cfg.enrollment_key,
    })
    while True:
        try:
            async with websockets.connect(_ws_url(), ping_interval=20, ping_timeout=20) as ws:
                await ws.send(hello)
                state = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                if state.get("kind") != "PAIRING" or "token" not in state:
                    raise ValueError("Missing pairing state")
                pairing.token = state["token"] or ""
                if pairing.token:
                    connected.set()
                    log.info("WS connected, bed paired")
                else:
                    log.info("WS connected, available for pairing")
                while True:
                    raw = await ws.recv()
                    if pairing.token:
                        await _handle_inbound(ser, json.loads(raw), menu)
        except websockets.ConnectionClosed as exc:
            if exc.code == 4010:
                pairing.token = ""
                continue  # pairing changed, immediately fetch the new assignment
            if exc.code == 4011:
                continue  # renew an otherwise unchanged assignment
            if exc.code == 1008:
                pairing.token = ""
            log.warning("WS disconnected (code %d), retrying in 3s", exc.code)
        except Exception as exc:  # noqa: BLE001
            log.warning("WS disconnected (%s), retrying in 3s", type(exc).__name__)
        finally:
            connected.clear()
        await asyncio.sleep(3)


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--menu-port", default=cfg.menu_port, help="Exact USB path of the PatientMenu Uno")
    parser.add_argument("--uno-serial", default=cfg.uno_usb_serial,
                        help="USB serial number of the original Patient Care Uno")
    parser.add_argument("--demo", action="store_true", default=cfg.menu_demo,
                        help="Local menu test, no backend or speech")
    args = parser.parse_args()
    if args.menu_port and args.uno_serial:
        parser.error("choose either the new menu port or the original Uno serial number")
    if args.demo and not (args.menu_port or args.uno_serial):
        parser.error("--demo requires --menu-port or --uno-serial")
    if not args.demo:
        if not (cfg.device_token or (cfg.gateway_serial and cfg.enrollment_key)
                or Path(__file__).with_name(".gateway-key").exists()):
            log.error("This Pi needs a site enrollment configuration.")
            return 2
        url = urlparse(cfg.backend_url)
        if url.scheme != "https" and url.hostname not in {"localhost", "127.0.0.1", "::1"}:
            log.error("Use HTTPS for a remote backend.")
            return 2
    # Never fall back to the Mega when the requested Uno is unplugged.
    try:
        port = uno_port(args.uno_serial) if args.uno_serial else args.menu_port or cfg.serial_port
        baud = 9600 if args.menu_port or args.uno_serial else cfg.baud
        log.info("opening serial %s @ %d", port, baud)
        with serial.Serial(port, baud, timeout=0, write_timeout=2, exclusive=True) as ser:
            await asyncio.sleep(2)  # Uno resets on opening USB
            connected = asyncio.Event()
            if args.menu_port:
                try:
                    await asyncio.wait_for(identify_menu(ser), timeout=3)
                except asyncio.TimeoutError:
                    log.error("PatientMenu firmware did not identify itself on %s", port)
                    return 4
                log.info("PatientMenu Uno connected")
            if args.demo:
                if args.menu_port:
                    await asyncio.gather(serial_loop(ser, None, True), menu_heartbeat(ser, connected, True))
                else:
                    _write_serial(ser, "MSG:Demo only - no alerts\n")
                    await serial_loop(ser, None)
                return 0
            await run_backend(ser, connected, bool(args.menu_port))
    except (OSError, serial.SerialException) as e:
        log.error("serial connection failed: %s", e)
        return 3
    return 0


async def run_backend(ser: serial.Serial, connected: asyncio.Event, menu: bool) -> None:
    log.info("backend: %s", cfg.backend_url)

    limits = httpx.Limits(max_connections=4, max_keepalive_connections=2, keepalive_expiry=75)
    async with httpx.AsyncClient(base_url=cfg.backend_url, limits=limits) as client:
        key = gateway_key(Path(__file__).with_name(".gateway-key"))
        pairing = Pairing()
        tasks = [
            serial_loop(ser, client, menu, pairing),
            ws_loop(ser, connected, menu, pairing, key),
            keep_warm(client),
        ]
        if menu:
            tasks.append(menu_heartbeat(ser, connected, False))
        await asyncio.gather(*tasks)


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        log.info("bye")
