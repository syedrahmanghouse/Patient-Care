import logging
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import current_device
from app.fcm import fan_out
from app.models import Alert, AlertType, Bed, BedMembership, Device, Room
from app.schemas import AlertOut, GatewayEventIn
from app.ws_manager import hub

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/gateway", tags=["gateway"])


_TITLES = {
    AlertType.WATER: "Patient needs water",
    AlertType.MEDICINE: "Patient needs medicine",
    AlertType.HELP: "Patient needs help",
    AlertType.BATHROOM: "Patient needs the bathroom",
    AlertType.EMERGENCY: "🚨 EMERGENCY",
}


@router.post("/events", response_model=AlertOut, status_code=status.HTTP_201_CREATED)
async def report_event(
    payload: GatewayEventIn,
    db: AsyncSession = Depends(get_db),
    device: Device = Depends(current_device),
    idempotency_key: uuid.UUID | None = Header(default=None),
    x_gateway_received_ms: int | None = Header(default=None, ge=0, le=9_999_999_999_999),
) -> Alert:
    bed = await db.scalar(select(Bed).where(Bed.id == device.bed_id))
    room_name = await db.scalar(select(Room.name).where(Room.id == bed.room_id)) if bed else None
    location = " · ".join(p for p in [room_name, bed.label if bed else None] if p) or (
        device.name or device.serial_id
    )

    # A retry after a lost HTTP response must not notify the bed twice.
    device_id = device.id
    alert_id = uuid.uuid5(device_id, str(idempotency_key)) if idempotency_key else uuid.uuid4()
    alert = Alert(id=alert_id, device_id=device_id, bed_id=device.bed_id, type=payload.type)
    db.add(alert)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        if not idempotency_key:
            raise
        previous = await db.get(Alert, alert_id)
        if previous is None or previous.device_id != device_id:
            raise
        if previous.type != payload.type:
            raise HTTPException(status.HTTP_409_CONFLICT, "event key reused for a different request")
        return previous
    await db.refresh(alert)

    # Push the committed row directly, before any potentially slow mobile push.
    row = AlertOut.model_validate(alert)
    if bed:
        row.room_id, row.room_name, row.bed_label = bed.room_id, room_name, bed.label
    hub.publish_dashboard({
        "event": "alert.new",
        "alert": row.model_dump(mode="json"),
        "gateway_received_ms": x_gateway_received_ms,
    })

    nurse_ids = list(
        await db.scalars(
            select(BedMembership.user_id).where(BedMembership.bed_id == device.bed_id)
        )
    )

    sent = await fan_out(
        db,
        nurse_ids,
        title=_TITLES.get(payload.type, payload.type.value),
        body=location,
        data={
            "kind": "alert.new",
            "alert_id": str(alert.id),
            "bed_id": str(device.bed_id),
            "device_id": str(device.id),
            "type": payload.type.value,
        },
        high_priority=payload.type == AlertType.EMERGENCY,
    )
    await hub.broadcast_bed(
        device.bed_id,
        {
            "event": "alert.new",
            "alert_id": str(alert.id),
            "device_id": str(device.id),
            "bed_id": str(device.bed_id),
            "location": location,
            "type": payload.type.value,
            "created_at": alert.created_at.isoformat(),
        },
    )
    logger.info(
        "alert %s type=%s bed=%s pushed_to=%d",
        alert.id,
        payload.type.value,
        device.bed_id,
        sent,
    )
    return alert
