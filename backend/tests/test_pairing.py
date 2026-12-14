"""Real HTTP and WebSocket routes against a private, synthetic database."""
import secrets
import unittest
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.websockets import WebSocketDisconnect

from app.config import get_settings
from app.db import get_db
from app.main import prepare_schema
from app.models import Bed, Role, Room, User
from app.routes import beds, dashboard, gateway, nurses, rooms, ws
from app.security import make_access_token, make_device_token, make_ws_ticket
from app.ws_manager import WsHub


def bearer(token):
    return {"Authorization": "Bearer " + token}


class PairingTests(unittest.TestCase):
    def setUp(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.admin, self.n1, self.n2 = (uuid.uuid4() for _ in range(3))
        self.a, self.b, self.room = (uuid.uuid4() for _ in range(3))
        self.user = bearer(make_access_token(self.n1, "nurse"))
        self.auth = bearer(make_access_token(self.admin, "admin"))
        self.hello = {"token": make_device_token(uuid.uuid4(), "PI-A"), "key": secrets.token_urlsafe(32)}

        @asynccontextmanager
        async def lifespan(_):
            async with engine.begin() as conn:
                await conn.run_sync(prepare_schema)
            async with sessions() as db:
                for uid in [self.admin, self.n1, self.n2]:
                    db.add(User(id=uid, email=f"{uid}@example.org", password_hash="x",
                                role=Role.admin if uid == self.admin else Role.nurse))
                db.add(Room(id=self.room, name="Test", created_by=self.admin))
                for uid, label in [(self.a, "A"), (self.b, "B")]:
                    db.add(Bed(id=uid, room_id=self.room, label=label, join_code=f"TEST-{label}",
                               created_by=self.admin))
                await db.commit()
            yield
            await engine.dispose()

        async def test_db():
            async with sessions() as db:
                yield db

        app = FastAPI(lifespan=lifespan)
        app.dependency_overrides[get_db] = test_db
        hub = WsHub()
        for route in [beds, dashboard, gateway, nurses, rooms, ws]:
            app.include_router(route.router)
            if hasattr(route, "hub"):
                self.enterContext(patch.object(route, "hub", hub))
        self.enterContext(patch("app.serializers.hub", hub))
        self.enterContext(patch.object(ws, "SessionLocal", sessions))
        self.push = self.enterContext(patch.object(gateway, "fan_out", AsyncMock(return_value=0)))
        self.c = self.enterContext(TestClient(app))

    def inventory(self):
        r = self.c.get("/dashboard/devices", headers=self.auth)
        self.assertEqual(r.status_code, 200)
        return r.json()

    def test_instant_reminder_only_reaches_the_selected_bed(self):
        c = self.c
        bed = f"/beds/{self.a}"
        path = bed + "/reminders/now"
        payload = {"message": "  Your visitor is here!  "}
        self.assertEqual(c.post(path, json=payload).status_code, 401)
        self.assertEqual(c.post(path, headers=self.user, json=payload).status_code, 403)
        c.post("/beds/join", headers=self.user, json={"join_code": "TEST-A"}).raise_for_status()
        self.assertEqual(c.post(path, headers=self.user, json=payload).status_code, 409)
        device = c.post(bed + "/device", headers=self.auth, json={"serial_id": "PI-A"}).json()
        self.assertEqual(c.post(path, headers=self.user, json=payload).status_code, 503)
        with c.websocket_connect("/ws/pi") as pi, patch.object(beds.hub, "broadcast_bed") as broadcast:
            pi.send_json({**self.hello, "token": device["token"]})
            self.assertTrue(pi.receive_json()["token"])
            other = f"/beds/{self.b}/reminders/now"
            self.assertEqual(c.post(other, headers=self.user, json=payload).status_code, 403)
            self.assertEqual(c.post(path, headers=self.user, json=payload).status_code, 204)
            self.assertEqual(pi.receive_json(), {"kind": "REM", "message": "Your visitor is here!"})
            broadcast.assert_not_called()
            self.push.assert_not_called()
            self.assertEqual(c.get(bed + "/alerts", headers=self.user).json(), [])
            c.delete(bed + "/device", headers=self.auth).raise_for_status()
            self.assertEqual(pi.receive()["code"], 4010)
            self.assertEqual(c.post(path, headers=self.user, json=payload).status_code, 409)

    def test_display_rejects_invalid_lines_and_handles_unconfirmed_send(self):
        bed = f"/beds/{self.a}"
        path = bed + "/reminders/now"
        self.c.post(bed + "/device", headers=self.auth, json={"serial_id": "PI-A"}).raise_for_status()
        with patch.object(beds.hub, "send_to_gateway", side_effect=TimeoutError) as send:
            for msg in ["", "   ", "x" * 29, "Hello\nACK", "Hi\rREM:Again", "Hi\x00", "Hello 🔔"]:
                r = self.c.post(path, headers=self.auth, json={"message": msg})
                self.assertEqual(r.status_code, 422)
            send.assert_not_called()
            r = self.c.post(path, headers=self.auth, json={"message": "x" * 28})
            self.assertEqual(r.status_code, 504)
            send.assert_awaited_once()

    def test_discovery_pair_release_and_move(self):
        c = self.c
        with c.websocket_connect("/ws/pi") as pi:
            pi.send_json(self.hello)
            self.assertIsNone(pi.receive_json()["token"])
            one, = self.inventory()
            self.assertEqual(one["serial_id"], "PI-A")
            self.assertIsNone(one["bed_id"])
            self.assertTrue(one["connected"])
            self.assertNotIn("key", one)
            self.assertEqual(c.get("/dashboard/devices", headers=self.user).status_code, 403)
            path = f"/beds/{self.a}/gateways/{one['id']}"
            self.assertEqual(c.post(path, headers=self.user).status_code, 403)
            self.assertEqual(c.post("/gateway/events", json={"type": "WATER"},
                                    headers=bearer(self.hello["token"])).status_code, 401)
            result = c.post(path, headers=self.auth)
            self.assertEqual(result.status_code, 200)
            self.assertNotIn("token", result.text)
            self.assertEqual(pi.receive()["code"], 4010)
            self.assertEqual(c.post(path, headers=self.auth).status_code, 409)

        with c.websocket_connect("/ws/pi") as pi:
            pi.send_json({"key": self.hello["key"]})
            auth = bearer(pi.receive_json()["token"])
            one, = self.inventory()
            self.assertTrue(one["connected"])
            self.assertEqual(one["bed_id"], str(self.a))
            self.assertEqual(c.post(f"/beds/{self.a}/device", json={"serial_id": "OTHER"},
                                    headers=self.auth).status_code, 409)
            self.assertEqual(c.post(f"/beds/{self.a}/nurses", headers=self.auth,
                                    json={"add": [str(self.n1)]}).status_code, 200)
            r = c.post("/gateway/events", headers=auth, json={"type": "WATER"})
            self.assertEqual(r.status_code, 201)
            self.assertEqual(self.push.await_args.args[1], [self.n1])
            self.assertEqual(c.delete(f"/beds/{self.a}/device?device_id={uuid.uuid4()}",
                                      headers=self.auth).status_code, 409)
            self.assertEqual(c.delete(f"/beds/{self.a}/device", headers=self.auth).status_code, 204)
            self.assertEqual(pi.receive()["code"], 4010)
        self.assertEqual(len(c.get(f"/beds/{self.a}/alerts", headers=self.user).json()), 1)
        self.assertEqual(c.get("/dashboard/stats", headers=self.auth).json()["active_beds"], 0)
        self.assertIsNone(c.get(f"/beds/{self.a}", headers=self.user).json()["device"])
        with c.websocket_connect("/ws/pi") as pi:
            pi.send_json(self.hello)
            self.assertIsNone(pi.receive_json()["token"])
            available, = self.inventory()
            self.assertEqual(c.post(f"/beds/{self.b}/gateways/{available['id']}",
                                    headers=self.auth).status_code, 200)
        self.assertEqual(c.post("/gateway/events", headers=auth, json={"type": "HELP"}).status_code, 401)
        with c.websocket_connect("/ws/pi") as pi:
            pi.send_json(self.hello)
            new_auth = bearer(pi.receive_json()["token"])
            r = c.post("/gateway/events", headers=new_auth, json={"type": "HELP"})
            self.assertEqual(r.json()["bed_id"], str(self.b))
            self.assertEqual(self.push.await_args.args[1], [])
            self.assertEqual(c.delete(f"/rooms/{self.room}", headers=self.auth).status_code, 204)
            self.assertEqual(pi.receive()["code"], 4010)
        self.assertFalse(self.inventory())

    def test_enrollment_and_unavailable_devices(self):
        site = secrets.token_urlsafe(32)
        with patch.object(get_settings(), "GATEWAY_ENROLLMENT_KEY", site):
            hello = {"serial_id": "PI-B", "key": secrets.token_urlsafe(32), "enrollment_key": site}
            with self.c.websocket_connect("/ws/pi") as pi:
                pi.send_json(hello)
                self.assertIsNone(pi.receive_json()["token"])
                one, = self.inventory()
            for bad in [
                {**hello, "key": secrets.token_urlsafe(32)},
                {"key": secrets.token_urlsafe(32), "serial_id": "PI-Z"},
                {**self.hello, "token": make_access_token(self.admin, "admin")},
                {**self.hello, "key": "x"},
            ]:
                with self.c.websocket_connect("/ws/pi") as pi:
                    pi.send_json(bad)
                    with self.assertRaises(WebSocketDisconnect) as err:
                        pi.receive_json()
                    self.assertEqual(err.exception.code, 1008)
        self.assertFalse(self.inventory())
        self.assertEqual(self.c.post(f"/beds/{self.a}/gateways/{one['id']}", headers=self.auth).status_code, 409)

    def test_assignments_are_scoped_and_revoked(self):
        c = self.c
        path = f"/beds/{self.a}/nurses"
        add = {"add": [str(self.n1), str(self.n2)]}
        self.assertEqual(c.post(path, headers=self.user, json=add).status_code, 403)
        self.assertEqual(c.post(path, headers=self.auth, json={"add": [str(self.admin)]}).status_code, 422)
        for _ in range(2):
            r = c.post(path, headers=self.auth, json=add)
            self.assertEqual(len(r.json()["nurses"]), 2)
            self.assertEqual(c.post("/beds/join", headers=self.user, json={"join_code": "TEST-B"}).status_code, 200)
        self.assertEqual(len(c.get("/beds/me", headers=self.user).json()), 2)
        ticket = make_ws_ticket(self.n1)
        with c.websocket_connect(f"/ws/beds/{self.a}?token={ticket}") as first, \
                c.websocket_connect(f"/ws/beds/{self.b}?token={ticket}") as second:
            r = c.post(path, headers=self.auth, json={"remove": [str(self.n1)]})
            self.assertEqual([n["id"] for n in r.json()["nurses"]], [str(self.n2)])
            self.assertEqual(first.receive()["code"], 4403)
            self.assertEqual(c.get(f"/beds/{self.a}/alerts", headers=self.user).status_code, 403)
            self.assertEqual([b["id"] for b in c.get("/beds/me", headers=self.user).json()], [str(self.b)])
            c.portal.call(ws.hub.broadcast_bed, self.b, {"event": "still joined"})
            self.assertEqual(second.receive_json()["event"], "still joined")
        with self.assertRaises(WebSocketDisconnect):
            with c.websocket_connect(f"/ws/beds/{self.a}?token={ticket}"):
                self.fail("Removed nurse could still subscribe")
