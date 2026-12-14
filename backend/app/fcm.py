import asyncio
import json
import logging
from typing import Iterable
from uuid import UUID

import firebase_admin
from firebase_admin import credentials, messaging
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import FcmToken

logger = logging.getLogger(__name__)
settings = get_settings()

_initialized = False


def _init() -> bool:
    global _initialized
    if _initialized:
        return True
    if not settings.FIREBASE_CREDS_JSON.strip():
        return False
    try:
        cred_data = json.loads(settings.FIREBASE_CREDS_JSON)
        cred = credentials.Certificate(cred_data)
        firebase_admin.initialize_app(cred)
        _initialized = True
        logger.info("firebase-admin initialized")
        return True
    except Exception as e:
        logger.error("firebase-admin init failed: %s", type(e).__name__)
        return False


async def fan_out(
    db: AsyncSession,
    user_ids: Iterable[UUID],
    *,
    title: str,
    body: str,
    data: dict[str, str],
) -> int:
    """Return how many pushes FCM accepted. Display on a phone is separate."""
    user_id_list = list(user_ids)
    if not user_id_list:
        return 0

    tokens = list(
        await db.scalars(select(FcmToken.token).where(FcmToken.user_id.in_(user_id_list)))
    )
    return await send_to_tokens(db, tokens, title=title, body=body, data=data)


async def send_to_tokens(
    db: AsyncSession,
    tokens: list[str],
    *,
    title: str,
    body: str,
    data: dict[str, str],
) -> int:
    if not tokens:
        return 0

    if not _init():
        logger.warning("FCM not configured, skipped %d tokens", len(tokens))
        return 0

    # Android can post visible alerts without starting a Flutter isolate.
    # Transport priority controls Doze delivery, separate from channel urgency.
    visible = data.get("kind") != "alert.ack" and bool(title or body)
    emergency = data.get("type") == "EMERGENCY" or data.get("emergency") == "1"
    android_notification = None
    if visible:
        android_notification = messaging.AndroidNotification(
            channel_id="pcs_emergency" if emergency else "pcs_alerts",
            priority="max" if emergency else "high",
            sound="default",
            visibility="private",
        )
    try:
        message = messaging.MulticastMessage(
            tokens=tokens,
            notification=messaging.Notification(title=title, body=body) if visible else None,
            data={**data, "title": title, "body": body} if visible else data,
            android=messaging.AndroidConfig(
                priority="high" if visible else "normal",
                notification=android_notification,
                ttl=60,
            ),
        )
        resp = await asyncio.to_thread(messaging.send_each_for_multicast, message)
    except Exception as exc:
        # A sender outage must not prevent WebSocket delivery of a committed alert.
        logger.error("FCM send failed: %s", type(exc).__name__)
        return 0

    stale: list[str] = []
    for idx, r in enumerate(resp.responses):
        if r.success:
            continue
        logger.warning("FCM rejected a push: %s", type(r.exception).__name__)
        if isinstance(r.exception, messaging.UnregisteredError) or getattr(r.exception, "code", "") in {
            "UNREGISTERED",
            "registration-token-not-registered",
        }:
            stale.append(tokens[idx])
    if stale:
        await db.execute(delete(FcmToken).where(FcmToken.token.in_(stale)))
        await db.commit()
        logger.info("purged %d stale FCM tokens", len(stale))

    return resp.success_count
