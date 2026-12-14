import asyncio
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import current_admin, current_user
from app.models import FcmToken, Role, User
from app.ws_manager import hub
from app.schemas import (
    AccountSession,
    EmailUpdate,
    LoginIn,
    PasswordUpdate,
    ProfileUpdate,
    RefreshIn,
    RegisterIn,
    TokenPair,
    UserOut,
    WsTicket,
)
from app.security import (
    decode_token,
    hash_password,
    make_access_token,
    make_refresh_token,
    make_ws_ticket,
    verify_password,
)
from app.config import get_settings

router = APIRouter(prefix="/auth", tags=["auth"])
settings = get_settings()
MIN_PASSWORD_LENGTH = 8


def _tokens(user: User) -> TokenPair:
    return TokenPair(
        access_token=make_access_token(user.id, user.role.value, user.session_version),
        refresh_token=make_refresh_token(user.id, user.session_version),
    )


async def _require_password(user: User, password: str) -> None:
    if not password or not await asyncio.to_thread(verify_password, password, user.password_hash):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Current password is incorrect.")


async def _revoke_sessions(db: AsyncSession, user: User, **changes: str) -> User:
    # A concurrent refresh or credential edit must not resurrect a revoked login.
    try:
        updated = await db.scalar(
            update(User)
            .where(User.id == user.id, User.session_version == user.session_version)
            .values(session_version=User.session_version + 1, **changes)
            .returning(User)
            .execution_options(populate_existing=True)
        )
        if not updated:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session expired. Sign in again.")
        await db.execute(delete(FcmToken).where(FcmToken.user_id == updated.id))
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if "email" in changes:
            raise HTTPException(status.HTTP_409_CONFLICT, "That email is already in use.") from exc
        raise
    await hub.revoke_user(updated.id, updated.session_version)
    return updated


@router.post("/profile", response_model=UserOut)
async def update_profile(
    payload: ProfileUpdate,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> User:
    updated = await db.scalar(
        update(User)
        .where(User.id == user.id, User.session_version == user.session_version)
        .values(display_name=payload.display_name)
        .returning(User)
        .execution_options(populate_existing=True)
    )
    if not updated:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session expired. Sign in again.")
    await db.commit()
    return updated


@router.post("/email", response_model=AccountSession)
async def change_email(
    payload: EmailUpdate,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> AccountSession:
    await _require_password(user, payload.current_password.get_secret_value())
    email = payload.email.lower()
    if email == user.email.lower():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Enter a different email address.")
    updated = await _revoke_sessions(db, user, email=email)
    return AccountSession(user=UserOut.model_validate(updated), tokens=_tokens(updated))


@router.post("/password", response_model=AccountSession)
async def change_password(
    payload: PasswordUpdate,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> AccountSession:
    current = payload.current_password.get_secret_value()
    password = payload.new_password.get_secret_value()
    if (
        len(password) < MIN_PASSWORD_LENGTH
        or len(password.encode("utf-8")) > 72
        or not password.strip()
        or "\x00" in password
    ):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"Use at least {MIN_PASSWORD_LENGTH} characters and at most 72 UTF-8 bytes.",
        )
    await _require_password(user, current)
    if current == password:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Choose a different password.")
    encoded = await asyncio.to_thread(hash_password, password)
    updated = await _revoke_sessions(db, user, password_hash=encoded)
    return AccountSession(user=UserOut.model_validate(updated), tokens=_tokens(updated))


@router.post("/logout-all", status_code=status.HTTP_204_NO_CONTENT)
async def logout_all(
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    await _revoke_sessions(db, user)


@router.post("/register", response_model=UserOut, status_code=status.HTTP_201_CREATED)
async def register(
    payload: RegisterIn,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(current_admin),
) -> User:
    """Admin-only after the bootstrap admin is created. Use to provision nurses (and other admins)."""
    user = User(
        email=payload.email.lower(),
        password_hash=hash_password(payload.password),
        role=payload.role,
        display_name=payload.display_name,
    )
    db.add(user)
    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "email already in use") from e
    await db.refresh(user)
    return user


@router.post("/login", response_model=TokenPair)
async def login(payload: LoginIn, db: AsyncSession = Depends(get_db)) -> TokenPair:
    user = await db.scalar(select(User).where(User.email == payload.email.lower()))
    if not user or not await asyncio.to_thread(verify_password, payload.password, user.password_hash):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid credentials")
    return _tokens(user)


# Form-encoded token endpoint so the Swagger UI "Authorize" button works.
# Maps `username` → email; the Flutter app keeps using JSON `/login`.
@router.post("/token", response_model=TokenPair, include_in_schema=False)
async def token(
    form: OAuth2PasswordRequestForm = Depends(),
    db: AsyncSession = Depends(get_db),
) -> TokenPair:
    user = await db.scalar(select(User).where(User.email == form.username.lower()))
    if not user or not await asyncio.to_thread(verify_password, form.password, user.password_hash):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid credentials")
    return _tokens(user)


@router.post("/refresh", response_model=TokenPair)
async def refresh(payload: RefreshIn, db: AsyncSession = Depends(get_db)) -> TokenPair:
    try:
        data = decode_token(payload.refresh_token)
    except ValueError as e:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(e)) from e
    if data.get("typ") != "refresh":
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "not a refresh token")
    user = await db.scalar(select(User).where(User.id == uuid.UUID(data["sub"])))
    if not user or user.session_version != data.get("ver", 0):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session expired. Sign in again.")
    return _tokens(user)


@router.post("/ws-ticket", response_model=WsTicket)
async def ws_ticket(user: User = Depends(current_user)) -> WsTicket:
    return WsTicket(token=make_ws_ticket(user.id, user.session_version), expires_in=settings.WS_TICKET_TTL_SEC)


@router.get("/me", response_model=UserOut)
async def me(user: User = Depends(current_user)) -> User:
    return user


# Public, unauthed "is there any admin yet?" probe lets a client decide whether
# to show the bootstrap flow. Keeps the bootstrap path explicit rather than
# silently magicking the first user into an admin.
@router.get("/has-admin")
async def has_admin(db: AsyncSession = Depends(get_db)) -> dict[str, bool]:
    row = await db.scalar(select(User.id).where(User.role == Role.admin).limit(1))
    return {"has_admin": row is not None}
