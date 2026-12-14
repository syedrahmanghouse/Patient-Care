"""Run from the project root with .venv/bin/python -m unittest discover -s gateway."""
import asyncio
import json
import os
import pty
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import serial

import gateway


class MenuTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        os.set_blocking(master, False)
        self.master = master
        self.port = serial.Serial(os.ttyname(slave), 9600, timeout=0)
        self.addCleanup(self.port.close)
        speaker = patch.object(gateway, "speak")
        self.speak = speaker.start()
        self.addCleanup(speaker.stop)

    async def read_lines(self, count):
        data = bytearray()
        for _ in range(150):
            try:
                data.extend(os.read(self.master, 1024))
            except BlockingIOError:
                await asyncio.sleep(0.01)
            if data.count(b"\n") >= count:
                return data.splitlines()
        self.fail(f"missing serial response: {data!r}")

    async def test_fragmented_handshake(self):
        task = asyncio.create_task(gateway.identify_menu(self.port))
        self.assertEqual(await self.read_lines(1), [b"INFO"])
        os.write(self.master, b"SYSTEM_STARTED\r\nPATIENT_")
        await asyncio.sleep(0.08)
        os.write(self.master, b"MENU,TFT=0x9486,480x320,CAL=SETUP\r\n")
        await asyncio.wait_for(task, 1)

    def test_original_uno_never_falls_back_to_mega(self):
        mega = SimpleNamespace(device="/dev/ttyACM0", serial_number="M", vid=0x2341, pid=0x0042)
        uno = SimpleNamespace(device="/dev/ttyACM1", serial_number="U", vid=0x2341, pid=0x0043)
        with patch.object(gateway.list_ports, "comports", return_value=[mega, uno]):
            self.assertEqual(gateway.uno_port("U"), uno.device)
            with self.assertRaises(serial.SerialException):
                gateway.uno_port("M")
        with patch.object(gateway.list_ports, "comports", return_value=[mega]):
            with self.assertRaises(serial.SerialException):
                gateway.uno_port("U")

    async def test_original_menu_demo_does_not_interrupt_touches(self):
        task = asyncio.create_task(gateway.serial_loop(self.port, None))
        try:
            with self.assertLogs("gateway", level="INFO") as logs:
                os.write(self.master, b"WATER\nMEDICINE\nHELP\nBATHROOM\n")
                await asyncio.sleep(0.15)
            self.assertEqual(len(logs.output), 4)
            with self.assertRaises(BlockingIOError):
                os.read(self.master, 1024)
            self.speak.assert_not_called()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_demo_buttons_and_bad_frames(self):
        task = asyncio.create_task(gateway.serial_loop(self.port, None, menu=True))
        try:
            os.write(self.master, b"H\xffELP\n" + b" " * 140 + b"HELP\nWAT")
            await asyncio.sleep(0.08)
            os.write(self.master, b"ER\r\nmedicine\nHELP\nBATHROOM\n")
            self.assertEqual(await self.read_lines(4), [
                b"DEMO:WATER", b"DEMO:MEDICINE", b"DEMO:HELP", b"DEMO:BATHROOM"
            ])
            self.speak.assert_not_called()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_result_requires_alert_id(self):
        def fake_api(request):
            self.assertEqual(request.url.path, "/api/v1/gateway/events")
            kind = json.loads(request.content)["type"]
            if kind == "HELP":
                return httpx.Response(503)
            if kind == "WATER":
                return httpx.Response(201, json={"id": "example"})
            return httpx.Response(200, text="missing id")

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(fake_api), base_url="https://test.invalid"
        ) as client:
            task = asyncio.create_task(gateway.serial_loop(self.port, client, menu=True))
            try:
                os.write(self.master, b"WATER\nHELP\nMEDICINE\n")
                self.assertEqual(await self.read_lines(3), [
                    b"SENT:WATER", b"UNCONFIRMED:HELP", b"UNCONFIRMED:MEDICINE"
                ])
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_multiline_message_stays_one_command(self):
        await gateway._handle_inbound(self.port, {"kind": "MSG", "text": "Hello\r\nACK"}, menu=True)
        self.assertEqual(await self.read_lines(1), [b"MSG:Hello ACK"])
        self.assertLess(len(gateway._display_text("x" * 500)), 92)

    async def test_unpaired_taps_are_not_replayed_and_queued_taps_keep_their_bed(self):
        sent = []
        blocked = asyncio.Event()
        pairing = gateway.Pairing()

        async def server(request):
            sent.append(request.headers["Authorization"])
            await blocked.wait()
            return httpx.Response(201, json={"id": "test"})

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(server), base_url="https://test.invalid"
        ) as client:
            task = asyncio.create_task(gateway.serial_loop(self.port, client, True, pairing))
            try:
                os.write(self.master, b"HELP\n")
                self.assertEqual(await self.read_lines(1), [b"UNCONFIRMED:HELP"])
                self.assertFalse(sent)
                pairing.token = "first"
                os.write(self.master, b"WATER\nMEDICINE\n")
                await asyncio.sleep(0.08)
                self.assertEqual(sent, ["Bearer first"])
                pairing.token = "second"
                blocked.set()
                os.write(self.master, b"BATHROOM\n")
                await self.read_lines(3)
                self.assertEqual(sent, ["Bearer first", "Bearer first", "Bearer second"])
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_retry_keeps_one_event_key_and_timestamp(self):
        sent = []

        def fake_api(request):
            sent.append((request.headers["Idempotency-Key"], request.headers["X-Gateway-Received-Ms"]))
            if len(sent) == 1:
                raise httpx.ReadTimeout("simulated lost response")
            return httpx.Response(201, json={"id": "confirmed"})

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(fake_api), base_url="https://test.invalid"
        ) as client:
            tap = gateway.Tap("WATER")
            with patch.object(gateway.asyncio, "sleep"):
                self.assertTrue(await gateway.report_event(client, tap))
        self.assertEqual(sent, [(tap.key, str(tap.received_ms))] * 2)
