"""Operator-only delivery check. Run in the backend with python -m app.push_check EMAIL."""

import argparse
import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import SessionLocal
from app.fcm import send_to_tokens
from app.models import FcmToken, Role, User


async def check_phone(db: AsyncSession, email: str) -> int:
    registrations = list(await db.scalars(
        select(FcmToken)
        .join(User, User.id == FcmToken.user_id)
        .where(User.role == Role.nurse, User.email == email.strip().lower())
        .limit(2)
    ))
    if len(registrations) != 1 or registrations[0].platform != "android":
        raise SystemExit("No push sent. Expected one nurse with exactly one Android phone.")
    return await send_to_tokens(
        db,
        [registrations[0].token],
        title="Patient Care · Test notification",
        body="Background delivery check only. No patient request or action needed.",
        data={"kind": "notification.test"},
    )


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("email")
    args = parser.parse_args()
    async with SessionLocal() as db:
        if await check_phone(db, args.email) != 1:
            raise SystemExit("FCM did not accept the test push.")
    print("FCM accepted one test push. Check the phone's notification tray.")


if __name__ == "__main__":
    asyncio.run(main())
