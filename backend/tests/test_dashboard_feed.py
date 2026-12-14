"""Run with python -m unittest discover -s tests from backend. No database required."""
import asyncio
import unittest
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.models import AlertType, Role
from app.routes import gateway, ws
from app.schemas import GatewayEventIn
from app.security import make_access_token, make_ws_ticket
from app.ws_manager import WsHub


class FeedTests(unittest.TestCase):
    def test_admin_ticket_required(self):
        app = FastAPI()
        app.include_router(ws.router)
        uid = uuid.uuid4()
        client = TestClient(app)
        with patch.object(ws, "SessionLocal") as session:
            db = session.return_value.__aenter__.return_value
            for role, ticket in (
                (Role.nurse, make_ws_ticket(uid)),
                (None, make_ws_ticket(uid)),
                (Role.admin, make_access_token(uid, "admin")),
            ):
                db.scalar.return_value = SimpleNamespace(role=role, session_version=0) if role else None
                with client.websocket_connect("/ws/dashboard") as socket:
                    socket.send_text(ticket)
                    with self.assertRaises(WebSocketDisconnect) as closed:
                        socket.receive_json()
                    self.assertEqual(closed.exception.code, 1008)
            db.scalar.return_value = SimpleNamespace(role=Role.admin, session_version=0)
            with client.websocket_connect("/ws/dashboard") as socket:
                socket.send_text(make_ws_ticket(uid))
                self.assertEqual(socket.receive_json(), {"event": "ready"})

    def test_slow_client_gets_resync(self):
        hub = WsHub()
        queue = hub.subscribe_dashboard()
        for i in range(queue.maxsize + 1):
            hub.publish_dashboard({"event": "test", "number": i})
        self.assertEqual(queue.get_nowait(), {"event": "resync"})
        hub.unsubscribe_dashboard(queue)
        hub.publish_dashboard({"event": "test"})
        self.assertTrue(queue.empty())


class OrderingTests(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_before_mobile_delivery(self):
        hub = WsHub()
        queue = hub.subscribe_dashboard()
        bed = SimpleNamespace(id=uuid.uuid4(), room_id=uuid.uuid4(), label="A")
        device = SimpleNamespace(id=uuid.uuid4(), bed_id=bed.id)
        db = MagicMock()
        db.scalar = AsyncMock(side_effect=[bed, "Test"])
        db.scalars = AsyncMock(return_value=[])
        db.commit = AsyncMock()
        db.refresh = AsyncMock(side_effect=lambda row: setattr(row, "created_at", datetime.now(timezone.utc)))
        release = asyncio.Event()

        async def slow_push(*_args, **_kwargs):
            await release.wait()
            return 0

        with patch.object(gateway, "hub", hub), patch.object(gateway, "fan_out", slow_push):
            task = asyncio.create_task(gateway.report_event(
                GatewayEventIn(type=AlertType.WATER), db, device, uuid.uuid4(), 1234,
            ))
            try:
                msg = await asyncio.wait_for(queue.get(), 1)
                db.commit.assert_awaited_once()
                self.assertFalse(task.done())
                self.assertEqual(msg["alert"]["room_name"], "Test")
                self.assertEqual(msg["alert"]["bed_label"], "A")
                self.assertEqual(msg["gateway_received_ms"], 1234)
            finally:
                release.set()
                row = await task
            self.assertEqual(str(row.id), msg["alert"]["id"])
