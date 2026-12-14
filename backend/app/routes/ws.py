import asyncio
import logging
import uuid

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.db import SessionLocal
from app.gateways import identify_gateway
from app.schemas import GatewayHello
from app.models import BedMembership, Device, Role, User
from app.security import decode_token, make_device_token
from app.ws_manager import hub

logger = logging.getLogger(__name__)
router = APIRouter(tags=["ws"])


@router.websocket("/ws/dashboard")
async def dashboard_ws(websocket: WebSocket) -> None:
    """One admin-only stream across all beds. Keep the ticket out of URL logs."""
    await websocket.accept()
    try:
        ticket = await asyncio.wait_for(websocket.receive_text(), timeout=8)
        payload = decode_token(ticket)
        if payload.get("typ") != "ws":
            raise ValueError
        user_id = uuid.UUID(str(payload.get("sub")))
    except WebSocketDisconnect:
        return
    except (ValueError, TimeoutError, KeyError):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    async with SessionLocal() as db:
        user = await db.scalar(select(User).where(User.id == user_id))
    version = payload.get("ver", 0)
    if not user or user.role != Role.admin or user.session_version != version:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    if not hub.track_user(user_id, version, websocket):
        await websocket.close(code=4401)
        return

    updates = hub.subscribe_dashboard()

    async def send_updates() -> None:
        await websocket.send_json({"event": "ready"})
        while True:
            try:
                event = await asyncio.wait_for(updates.get(), timeout=12)
            except TimeoutError:
                event = {"event": "heartbeat"}
            await asyncio.wait_for(websocket.send_json(event), timeout=5)

    # The client has no further messages to send. Notice a closed tab even
    # when no requests are coming in, and bound the lifetime of a slow sender.
    tasks = [asyncio.create_task(send_updates()), asyncio.create_task(websocket.receive())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except (WebSocketDisconnect, TimeoutError, OSError, RuntimeError):
        pass
    finally:
        hub.untrack_user(user_id, websocket)
        hub.unsubscribe_dashboard(updates)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@router.websocket("/ws/beds/{bed_id}")
async def bed_ws(websocket: WebSocket, bed_id: uuid.UUID) -> None:
    """Nurse app live feed for a bed. Auth via short-lived JWT in query string."""
    token = websocket.query_params.get("token")
    if not token:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="missing token")
        return
    try:
        payload = decode_token(token)
    except ValueError:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="invalid token")
        return
    if payload.get("typ") != "ws":
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="wrong token type")
        return
    user_id = uuid.UUID(payload["sub"])

    async with SessionLocal() as db:
        user = await db.scalar(select(User).where(User.id == user_id))
        allowed = bool(user and user.role == Role.admin)
        if not allowed:
            # Keep the membership until this socket is registered. A concurrent
            # removal will then see and close it before returning to the admin.
            allowed = bool(await db.scalar(select(BedMembership.id).where(
                BedMembership.bed_id == bed_id, BedMembership.user_id == user_id
            ).with_for_update(read=True)))
        version = payload.get("ver", 0)
        if not allowed or not user or user.session_version != version:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="not a bed member")
            return

        await websocket.accept()
        if not hub.track_user(user_id, version, websocket):
            await websocket.close(code=4401)
            return
        await hub.join_bed(bed_id, websocket, user_id)
    try:
        while True:
            await websocket.receive_text()  # we ignore inbound; keep-alive only
    except WebSocketDisconnect:
        pass
    finally:
        hub.untrack_user(user_id, websocket)
        await hub.leave_bed(bed_id, websocket, user_id)


@router.websocket("/ws/gateway")
async def gateway_ws(websocket: WebSocket) -> None:
    """Patient gateway holds this open to receive MSG/REM/EMERGENCY commands."""
    token = websocket.query_params.get("token")
    if not token:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="missing token")
        return
    try:
        payload = decode_token(token)
    except ValueError:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="invalid token")
        return
    if payload.get("typ") != "device":
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="not a device token")
        return
    device_id = uuid.UUID(payload["sub"])

    async with hub.pairing_lock:
        async with SessionLocal() as db:
            device = await db.get(Device, device_id)
        if not device or not device.serial_id or device.serial_id != payload.get("serial"):
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="unknown device")
            return
        await websocket.accept()
        await hub.connect_gateway(device_id, websocket)
    await _listen(websocket, device_id)


async def _listen(websocket: WebSocket, device_id: uuid.UUID) -> None:
    logger.info("gateway %s connected", device_id)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        await hub.disconnect_gateway(device_id, websocket)


@router.websocket("/ws/pi")
async def pi_ws(websocket: WebSocket) -> None:
    """An enrolled Pi stays discoverable without a bed or a device token."""
    await websocket.accept()
    try:
        raw = await asyncio.wait_for(websocket.receive_text(), timeout=8)
        if len(raw) > 4096:
            raise ValueError
        hello = GatewayHello.model_validate_json(raw)
        async with hub.pairing_lock:
            async with SessionLocal() as db:
                gateway = await identify_gateway(db, hello)
                device = await db.scalar(select(Device).where(Device.serial_id == gateway.serial_id))
            if device:
                token = make_device_token(device.id, gateway.serial_id)
                await websocket.send_json({"kind": "PAIRING", "token": token})
                await hub.connect_gateway(device.id, websocket)
            else:
                await hub.wait_for_bed(gateway.id, websocket)
    except (KeyError, ValueError, TimeoutError, IntegrityError):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    except WebSocketDisconnect:
        return

    if device:
        # Renew the event credential even if the socket survives for months.
        try:
            async with asyncio.timeout(12 * 60 * 60):
                await _listen(websocket, device.id)
        except TimeoutError:
            await websocket.close(code=4011)
        return
    try:
        await websocket.send_json({"kind": "PAIRING", "token": None})
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        hub.stop_waiting(gateway.id, websocket)
