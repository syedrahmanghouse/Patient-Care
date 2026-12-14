"""Exercise the real Firebase serializer without network access or credentials."""
import json
import unittest
from unittest.mock import patch

from firebase_admin import messaging
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import fcm, push_check
from app.db import Base
from app.models import Alert, AlertType, FcmToken, Role, User


class PushTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.db = await self.enterAsyncContext(async_sessionmaker(engine, expire_on_commit=False)())
        self.nurse = User(email="nurse@example.org", password_hash="x", role=Role.nurse)
        admin = User(email="admin@example.org", password_hash="x", role=Role.admin)
        self.db.add_all([self.nurse, admin])
        await self.db.flush()
        self.db.add_all([
            FcmToken(user_id=self.nurse.id, token="nurse-phone"),
            FcmToken(user_id=admin.id, token="admin-phone"),
        ])
        await self.db.commit()
        self.enterContext(patch.object(fcm, "_init", return_value=True))
        self.send = self.enterContext(patch.object(messaging, "send_each_for_multicast"))
        self.send.return_value = messaging.BatchResponse([
            messaging.SendResponse({"name": "projects/example/messages/1"}, None),
        ])

    def payload(self):
        msg = self.send.call_args.args[0]
        self.assertEqual(msg.tokens, ["nurse-phone"])
        return json.loads(str(messaging.Message(
            token=msg.tokens[0], android=msg.android, data=msg.data, notification=msg.notification,
        )))

    async def push(self, data, title="Example", body="Location"):
        return await fcm.fan_out(
            self.db, [self.nurse.id], title=title, body=body, data=data,
        )

    async def test_all_patient_requests_have_an_os_notification_and_high_transport_priority(self):
        for kind in AlertType:
            with self.subTest(kind=kind):
                data = {"kind": "alert.new", "type": kind.value, "alert_id": "id"}
                self.assertEqual(await self.push(data), 1)
                msg = self.payload()
                self.assertEqual(msg["notification"], {"title": "Example", "body": "Location"})
                self.assertEqual(msg["data"]["alert_id"], "id")
                self.assertEqual(msg["android"]["priority"], "high")
                self.assertEqual(msg["android"]["ttl"], "60s")
                channel = "pcs_emergency" if kind == AlertType.EMERGENCY else "pcs_alerts"
                self.assertEqual(msg["android"]["notification"]["channel_id"], channel)
                self.assertEqual(msg["android"]["notification"]["sound"], "default")

    async def test_reminder_is_visible_but_ack_is_data_only(self):
        await self.push({"kind": "reminder.fire"})
        self.assertEqual(self.payload()["android"]["priority"], "high")
        self.assertIn("notification", self.payload())
        ack = {"kind": "alert.ack", "alert_id": "id"}
        await self.push(ack, "", "")
        msg = self.payload()
        self.assertEqual(msg["data"], ack)
        self.assertNotIn("notification", msg)
        self.assertNotIn("notification", msg["android"])
        self.assertEqual(msg["android"]["priority"], "normal")

    async def test_sender_outage_does_not_raise_or_log_sensitive_content(self):
        self.send.side_effect = ValueError("nurse-phone")
        with self.assertLogs(fcm.logger, level="ERROR") as logs:
            self.assertEqual(await self.push({"kind": "alert.new"}), 0)
        self.assertNotIn("nurse-phone", str(logs.output))
        self.assertNotIn("Location", str(logs.output))

    async def test_only_permanently_unregistered_phones_are_removed(self):
        for error in [ValueError("transient"), messaging.UnregisteredError("expired")]:
            self.send.return_value = messaging.BatchResponse([messaging.SendResponse(None, error)])
            self.assertEqual(await self.push({"kind": "alert.new"}), 0)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(list(await self.db.scalars(select(FcmToken.token))), ["admin-phone"])

    async def test_operator_check_sends_one_labelled_push_without_creating_an_alert(self):
        self.assertEqual(await push_check.check_phone(self.db, self.nurse.email), 1)
        self.send.assert_called_once()
        self.assertIn("Test notification", self.payload()["notification"]["title"])
        self.assertEqual(self.payload()["data"]["kind"], "notification.test")
        self.assertIsNone(await self.db.scalar(select(Alert)))

    async def test_operator_check_refuses_ambiguous_and_non_nurse_targets(self):
        self.db.add(FcmToken(user_id=self.nurse.id, token="second-phone"))
        await self.db.commit()
        for email in [self.nurse.email, "admin@example.org", "missing@example.org"]:
            with self.assertRaises(SystemExit):
                await push_check.check_phone(self.db, email)
        self.send.assert_not_called()
