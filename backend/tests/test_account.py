"""Account and session integration tests. Install requirements-test.txt first."""
import unittest
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.websockets import WebSocketDisconnect

from app.db import get_db
from app.main import prepare_schema
from app.models import FcmToken, Role, User
from app.routes import auth, fcm, ws
from app.security import _encode, hash_password, make_access_token, make_refresh_token
from app.ws_manager import WsHub


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


class AccountTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.password = "old test passphrase"
        cls.hashed = hash_password(cls.password)

    def setUp(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.uid = uuid.uuid4()
        self.other = uuid.uuid4()

        @asynccontextmanager
        async def lifespan(_):
            async with engine.begin() as conn:
                await conn.run_sync(prepare_schema)
                # Exercise the upgrade path as well as a fresh installation.
                await conn.execute(text("ALTER TABLE users DROP COLUMN session_version"))
                await conn.run_sync(prepare_schema)
                await conn.run_sync(prepare_schema)
            async with sessions() as db:
                for uid, email, role in (
                    (self.uid, "first@example.org", Role.admin),
                    (self.other, "other@example.org", Role.nurse),
                ):
                    db.add(User(id=uid, email=email, password_hash=self.hashed, role=role))
                    db.add(FcmToken(user_id=uid, token=str(uid)))
                await db.commit()
            yield
            await engine.dispose()

        async def test_db():
            async with sessions() as db:
                yield db

        async def push_owners():
            async with sessions() as db:
                return set(await db.scalars(select(FcmToken.user_id)))

        self.owners = push_owners
        app = FastAPI(lifespan=lifespan)
        app.dependency_overrides[get_db] = test_db
        app.include_router(auth.router)
        app.include_router(fcm.router)
        app.include_router(ws.router)
        hub = WsHub()
        self.enterContext(patch.object(ws, "SessionLocal", sessions))
        self.enterContext(patch.object(ws, "hub", hub))
        self.enterContext(patch.object(auth, "hub", hub))
        self.client = self.enterContext(TestClient(app))
        self.headers = bearer(make_access_token(self.uid, "admin"))

    def post(self, action, **data):
        return self.client.post("/auth/" + action, json=data, headers=self.headers)

    def test_profile_and_validation(self):
        legacy = _encode({"sub": str(self.uid), "typ": "access"}, timedelta(minutes=1))
        self.headers = bearer(legacy)
        self.assertEqual(self.post("profile", display_name="   ").status_code, 422)
        self.assertEqual(self.post("profile", display_name="A", role="nurse").status_code, 422)
        self.assertEqual(self.post("profile", display_name="  Care Team  ").json()["display_name"], "Care Team")
        self.assertEqual(self.post("email", email="first@example.org", current_password="wrong").status_code, 403)
        self.assertEqual(self.post("email", email="OTHER@example.org", current_password=self.password).status_code, 409)
        self.assertEqual(self.post("password", current_password="wrong", new_password="valid test passphrase").status_code, 403)
        self.assertEqual(self.client.get("/auth/me", headers=self.headers).json()["display_name"], "Care Team")

    def test_password_change_minimum_length(self):
        rejected = self.post("password", current_password=self.password, new_password="a" * 7)
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("at least 8 characters", rejected.json()["detail"])

        password = "a" * 8
        changed = self.post("password", current_password=self.password, new_password=password)
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(self.post("login", email="first@example.org", password=password).status_code, 200)

    def test_credentials_revoke_previous_logins(self):
        old = self.headers
        refresh = make_refresh_token(self.uid)
        email = self.post("email", email="Next@example.org", current_password=self.password).json()
        self.assertEqual(email["user"]["email"], "next@example.org")
        self.assertEqual(self.client.get("/auth/me", headers=old).status_code, 401)
        self.assertEqual(self.post("refresh", refresh_token=refresh).status_code, 401)
        self.assertEqual(self.post("login", email="first@example.org", password=self.password).status_code, 401)
        self.headers = bearer(email["tokens"]["access_token"])
        changed = self.post("password", current_password=self.password, new_password="new test passphrase").json()
        self.assertEqual(self.client.get("/auth/me", headers=self.headers).status_code, 401)
        self.assertEqual(self.post("refresh", refresh_token=email["tokens"]["refresh_token"]).status_code, 401)
        self.assertEqual(self.post("login", email="next@example.org", password=self.password).status_code, 401)
        self.assertEqual(self.post("login", email="next@example.org", password="new test passphrase").status_code, 200)
        self.headers = bearer(changed["tokens"]["access_token"])
        self.assertEqual(self.client.get("/auth/me", headers=self.headers).status_code, 200)
        self.assertEqual(self.post("refresh", refresh_token=changed["tokens"]["refresh_token"]).status_code, 200)

    def test_logout_all_disconnects_only_this_account(self):
        device = {"token": "test-device-id", "platform": "android"}
        self.assertEqual(self.client.post("/me/fcm-tokens", headers=self.headers, json=device).status_code, 204)
        ticket = self.post("ws-ticket").json()["token"]
        refresh = make_refresh_token(self.uid)
        with self.client.websocket_connect("/ws/dashboard") as dashboard, self.client.websocket_connect(
            f"/ws/beds/{uuid.uuid4()}?token={ticket}"
        ) as bed:
            dashboard.send_text(ticket)
            self.assertEqual(dashboard.receive_json(), {"event": "ready"})
            self.assertEqual(self.post("logout-all").status_code, 204)
            for socket in [dashboard, bed]:
                with self.assertRaises(WebSocketDisconnect) as closed:
                    socket.receive_json()
                self.assertEqual(closed.exception.code, 4401)
        with self.client.websocket_connect("/ws/dashboard") as dashboard:
            dashboard.send_text(ticket)
            with self.assertRaises(WebSocketDisconnect):
                dashboard.receive_json()
        self.assertEqual(self.client.get("/auth/me", headers=self.headers).status_code, 401)
        self.assertEqual(self.post("refresh", refresh_token=refresh).status_code, 401)
        self.assertEqual(self.client.post("/me/fcm-tokens", headers=self.headers, json=device).status_code, 401)
        self.assertEqual(self.client.portal.call(self.owners), {self.other})
        other = bearer(make_access_token(self.other, "nurse"))
        self.assertEqual(self.client.get("/auth/me", headers=other).status_code, 200)
