import asyncio
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.codes import new_join_code
from app.db import get_db
from app.deps import current_admin, current_user
from app.models import Alert, Bed, BedMembership, Device, Gateway, Reminder, Role, Room, User
from app.schemas import (
    AlertOut,
    BedOut,
    DeviceCreateIn,
    DeviceTokenOut,
    DisplayReminderIn,
    JoinBedIn,
    NurseChanges,
)
from app.security import make_device_token
from app.serializers import build_bed_out
from app.ws_manager import hub

router = APIRouter(prefix="/beds", tags=["beds"])


async def _get_bed(db: AsyncSession, bed_id: uuid.UUID) -> Bed:
    bed = await db.scalar(select(Bed).where(Bed.id == bed_id))
    if not bed:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "bed not found")
    return bed


async def _ensure_can_view(db: AsyncSession, bed: Bed, user: User) -> None:
    if user.role == Role.admin:
        return
    member = await db.scalar(
        select(BedMembership.id).where(
            BedMembership.bed_id == bed.id, BedMembership.user_id == user.id
        )
    )
    if not member:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "not a member of this bed")


# ===== Nurse flows (static paths first so they aren't parsed as a bed_id) =====

@router.get("/me", response_model=list[BedOut])
async def my_beds(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(current_user),
) -> list[BedOut]:
    beds = list(
        await db.scalars(
            select(Bed)
            .join(BedMembership, BedMembership.bed_id == Bed.id)
            .where(BedMembership.user_id == user.id)
            .order_by(Bed.created_at)
        )
    )
    return [await build_bed_out(db, b) for b in beds]


@router.post("/join", response_model=BedOut)
async def join_bed(
    payload: JoinBedIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(current_user),
) -> BedOut:
    code = payload.join_code.strip().upper()
    bed = await db.scalar(select(Bed).where(Bed.join_code == code))
    if not bed:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "invalid join code")
    await _change_members(db, bed.id, NurseChanges(add={user.id}))
    return await build_bed_out(db, bed)


# ===== Bed detail / membership =====

@router.get("/{bed_id}", response_model=BedOut)
async def get_bed(
    bed_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(current_user),
) -> BedOut:
    bed = await _get_bed(db, bed_id)
    await _ensure_can_view(db, bed, user)
    return await build_bed_out(db, bed)


@router.delete("/{bed_id}/leave", status_code=status.HTTP_204_NO_CONTENT)
async def leave_bed(
    bed_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(current_user),
) -> None:
    await _change_members(db, bed_id, NurseChanges(remove={user.id}))


async def _change_members(db: AsyncSession, bed_id: uuid.UUID, changes: NurseChanges) -> Bed:
    bed = await db.scalar(select(Bed).where(Bed.id == bed_id).with_for_update())
    if not bed:
        raise HTTPException(404, "Bed not found.")
    if changes.add & changes.remove:
        raise HTTPException(422, "A nurse cannot be added and removed together.")
    if changes.add:
        nurses = set(await db.scalars(select(User.id).where(
            User.id.in_(changes.add), User.role == Role.nurse
        )))
        if nurses != changes.add:
            raise HTTPException(422, "Select existing nurse accounts only.")
        assigned = set(await db.scalars(select(BedMembership.user_id).where(
            BedMembership.bed_id == bed_id
        )))
        db.add_all(BedMembership(bed_id=bed_id, user_id=uid) for uid in nurses - assigned)
    if changes.remove:
        await db.execute(delete(BedMembership).where(
            BedMembership.bed_id == bed_id, BedMembership.user_id.in_(changes.remove)
        ))
    try:
        await db.commit()
    except IntegrityError as exc:
        raise HTTPException(409, "Assignments changed. Refresh and try again.") from exc
    for uid in changes.remove:
        await hub.remove_member(bed_id, uid)
    return bed


@router.post("/{bed_id}/nurses", response_model=BedOut)
async def assign_nurses(
    bed_id: uuid.UUID,
    changes: NurseChanges,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
) -> BedOut:
    # Apply just the edits. Preserve any concurrent joins from the nurse app.
    return await build_bed_out(db, await _change_members(db, bed_id, changes))


@router.get("/{bed_id}/alerts", response_model=list[AlertOut])
async def list_bed_alerts(
    bed_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(current_user),
    limit: int = Query(50, ge=1, le=200),
) -> list[AlertOut]:
    bed = await _get_bed(db, bed_id)
    await _ensure_can_view(db, bed, user)
    room_name = await db.scalar(select(Room.name).where(Room.id == bed.room_id))
    rows = (
        await db.execute(
            select(Alert, User.display_name, User.email)
            .outerjoin(User, User.id == Alert.acknowledged_by)
            .where(Alert.bed_id == bed_id)
            .order_by(Alert.created_at.desc())
            .limit(limit)
        )
    ).all()
    out: list[AlertOut] = []
    for alert, name, email in rows:
        item = AlertOut.model_validate(alert)
        item.bed_label = bed.label
        item.room_id = bed.room_id
        item.room_name = room_name
        if alert.acknowledged_by:
            item.acknowledged_by_name = (name or email or "").strip() or None
        out.append(item)
    return out


@router.post("/{bed_id}/reminders/now", status_code=status.HTTP_204_NO_CONTENT)
async def send_display_reminder(
    bed_id: uuid.UUID,
    payload: DisplayReminderIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(current_user),
) -> None:
    """Send one popup to the paired gateway, without scheduling or nurse push."""
    # Keep the current pairing stable until the WebSocket write completes.
    async with hub.pairing_lock:
        bed = await _get_bed(db, bed_id)
        await _ensure_can_view(db, bed, user)
        device_id = await db.scalar(select(Device.id).where(
            Device.bed_id == bed.id, Device.serial_id.is_not(None)
        ))
        if device_id is None:
            raise HTTPException(409, "No display is paired with this bed.")
        try:
            sent = await asyncio.wait_for(
                hub.send_to_gateway(device_id, {"kind": "REM", "message": payload.message}),
                timeout=3,
            )
        except TimeoutError as exc:
            raise HTTPException(504, "Could not confirm the reminder was sent.") from exc
        if not sent:
            raise HTTPException(503, "The bedside device is offline.")


# ===== Admin: code + device management =====

@router.post("/{bed_id}/regenerate-code", response_model=BedOut)
async def regenerate_code(
    bed_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
) -> BedOut:
    bed = await _get_bed(db, bed_id)
    for _ in range(5):
        bed.join_code = new_join_code()
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            continue
        await db.refresh(bed)
        return await build_bed_out(db, bed)
    raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "could not allocate a join code")


@router.delete("/{bed_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_bed(
    bed_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
) -> None:
    async with hub.pairing_lock:
        bed = await _get_bed(db, bed_id)
        device_ids = list(await db.scalars(select(Device.id).where(Device.bed_id == bed_id)))
        await db.delete(bed)
        await db.commit()
        for device_id in device_ids:
            await hub.pairing_changed(device_id=device_id)


async def _new_pairing(db: AsyncSession, bed_id: uuid.UUID, serial: str, name: str) -> Device:
    bed = await db.scalar(select(Bed).where(Bed.id == bed_id).with_for_update())
    if not bed:
        raise HTTPException(404, "Bed not found.")
    if await db.scalar(select(Device.id).where(Device.bed_id == bed_id, Device.serial_id.is_not(None))):
        raise HTTPException(409, "This bed already has a device. Unpair it first.")
    device = Device(serial_id=serial, name=name, bed_id=bed_id)
    db.add(device)
    try:
        await db.commit()
    except IntegrityError as exc:
        raise HTTPException(409, "That device is already paired.") from exc
    return device


@router.post("/{bed_id}/gateways/{gateway_id}", response_model=BedOut)
async def connect_pi(
    bed_id: uuid.UUID,
    gateway_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
) -> BedOut:
    async with hub.pairing_lock:
        gateway = await db.get(Gateway, gateway_id)
        if not gateway or gateway_id not in hub.available_ids():
            raise HTTPException(409, "That Pi is offline or already paired. Choose an available Pi.")
        await _new_pairing(db, bed_id, gateway.serial_id, "Raspberry Pi")
        await hub.pairing_changed(gateway_id=gateway_id)
    return await build_bed_out(db, await _get_bed(db, bed_id))


@router.post("/{bed_id}/device", response_model=DeviceTokenOut, status_code=status.HTTP_201_CREATED)
async def pair_device(
    bed_id: uuid.UUID,
    payload: DeviceCreateIn,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
) -> DeviceTokenOut:
    """Compatibility for older, manually provisioned gateways."""
    async with hub.pairing_lock:
        if await db.scalar(select(Gateway.id).where(Gateway.serial_id == payload.serial_id)):
            raise HTTPException(409, "Select this Pi from available devices.")
        device = await _new_pairing(db, bed_id, payload.serial_id, payload.name or payload.serial_id)
    return DeviceTokenOut(
        device_id=device.id,
        serial_id=device.serial_id,
        token=make_device_token(device.id, device.serial_id),
    )


@router.delete("/{bed_id}/device", status_code=status.HTTP_204_NO_CONTENT)
async def unpair_device(
    bed_id: uuid.UUID,
    device_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
) -> None:
    async with hub.pairing_lock:
        await _get_bed(db, bed_id)
        device = await db.scalar(select(Device).where(
            Device.bed_id == bed_id, Device.serial_id.is_not(None)
        ).with_for_update())
        if device_id and (not device or device.id != device_id):
            raise HTTPException(409, "This pairing has changed. Refresh and try again.")
        if not device:
            return
        device.serial_id = None
        await db.execute(update(Reminder).where(Reminder.device_id == device.id).values(cancelled=True))
        await db.commit()
        await hub.pairing_changed(device_id=device.id)
