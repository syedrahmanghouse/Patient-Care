import asyncio
import logging
import uuid

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Bed, BedMembership, Device, Role, User
from app.security import decode_token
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
            allowed = bool(
                await db.scalar(
                    select(BedMembership.id).where(
                        BedMembership.bed_id == bed_id, BedMembership.user_id == user_id
                    )
                )
            )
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

    async with SessionLocal() as db:
        device = await db.scalar(select(Device).where(Device.id == device_id))
    if not device:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="unknown device")
        return

    await websocket.accept()
    await hub.connect_gateway(device_id, websocket)
    logger.info("gateway %s connected", device_id)
    try:
        while True:
            # we ignore inbound on this socket; gateway reports events via REST.
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        await hub.disconnect_gateway(device_id, websocket)
        logger.info("gateway %s disconnected", device_id)
