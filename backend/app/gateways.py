"""Authenticate the Pi independently of any one bed assignment."""
import hashlib
import secrets
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import Device, Gateway
from app.schemas import GatewayHello
from app.security import decode_token


async def identify_gateway(db: AsyncSession, hello: GatewayHello) -> Gateway:
    digest = hashlib.sha256(hello.key.get_secret_value().encode()).hexdigest()
    known = await db.scalar(select(Gateway).where(Gateway.key_hash == digest))
    if known:
        return known

    # One-time migration. A signed device credential may identify a released
    # Pi for discovery, but cannot restore a bed assignment or claim a new one.
    if hello.token.get_secret_value():
        claims = decode_token(hello.token.get_secret_value())
        if claims.get("typ") != "device":
            raise ValueError
        serial = claims["serial"]
        previous_id = uuid.UUID(claims["sub"])
    else:
        expected = get_settings().GATEWAY_ENROLLMENT_KEY
        if len(expected) < 32 or not secrets.compare_digest(
            expected.encode(), hello.enrollment_key.get_secret_value().encode()
        ):
            raise ValueError
        serial = hello.serial_id.strip()
        previous_id = None

    if not isinstance(serial, str) or not 3 <= len(serial) <= 64:
        raise ValueError
    active = await db.scalar(select(Device.id).where(Device.serial_id == serial))
    if active and active != previous_id:
        raise ValueError
    if await db.scalar(select(Gateway.id).where(Gateway.serial_id == serial)):
        raise ValueError
    gateway = Gateway(serial_id=serial, key_hash=digest)
    db.add(gateway)
    await db.commit()
    return gateway
