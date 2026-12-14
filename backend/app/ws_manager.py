import asyncio
import logging
import uuid
from collections import defaultdict
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect

logger = logging.getLogger(__name__)


class WsHub:
    """In-memory pub/sub: nurse clients subscribe to a bed key; we fan out JSON
    events. Patient gateways hold one socket per device for inbound commands.

    Also tracks nurse presence (which user_ids currently hold a live bed socket)
    and which devices have a live gateway socket — used for the dashboard's
    "online nurses" and "active/connected" indicators.

    Single-process only — fine for free-tier Render where the app runs as one
    worker. If we ever scale horizontally we'd swap this for Redis pub/sub.
    """

    def __init__(self) -> None:
        self._beds: dict[str, set[WebSocket]] = defaultdict(set)
        self._dashboards: set[asyncio.Queue[dict[str, Any]]] = set()
        self.pairing_lock = asyncio.Lock()
        self._waiting: dict[uuid.UUID, WebSocket] = {}
        self._gateways: dict[str, WebSocket] = {}  # device_id → ws
        self._user_sockets: dict[uuid.UUID, dict[WebSocket, int]] = defaultdict(dict)
        self._revoked_before: dict[uuid.UUID, int] = {}
        self._presence: dict[str, int] = defaultdict(int)  # user_id → open socket count
        self._lock = asyncio.Lock()

    def track_user(self, user_id: uuid.UUID, version: int, ws: WebSocket) -> bool:
        # A logout can commit between the database check and socket registration.
        if version < self._revoked_before.get(user_id, 0):
            return False
        self._user_sockets[user_id][ws] = version
        return True

    def untrack_user(self, user_id: uuid.UUID, ws: WebSocket) -> None:
        sockets = self._user_sockets.get(user_id)
        if sockets is not None:
            sockets.pop(ws, None)
            if not sockets:
                del self._user_sockets[user_id]

    async def revoke_user(self, user_id: uuid.UUID, version: int) -> None:
        self._revoked_before[user_id] = max(version, self._revoked_before.get(user_id, 0))
        stale = [ws for ws, v in self._user_sockets.get(user_id, {}).items() if v < version]

        async def close(ws: WebSocket) -> None:
            try:
                await asyncio.wait_for(ws.close(code=4401, reason="Session ended"), timeout=2)
            except (RuntimeError, WebSocketDisconnect, TimeoutError, OSError):
                pass

        await asyncio.gather(*(close(ws) for ws in stale))

    def subscribe_dashboard(self) -> asyncio.Queue[dict[str, Any]]:
        updates: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)
        self._dashboards.add(updates)
        return updates

    def unsubscribe_dashboard(self, updates: asyncio.Queue[dict[str, Any]]) -> None:
        self._dashboards.discard(updates)

    def publish_dashboard(self, event: dict[str, Any]) -> None:
        """Never let a slow browser hold up an alert or its nurse notifications."""
        for updates in self._dashboards:
            if updates.full():
                while not updates.empty():
                    updates.get_nowait()
                updates.put_nowait({"event": "resync"})
            else:
                updates.put_nowait(event)

    # ----- nurse bed feeds -----

    async def remove_member(self, bed_id: uuid.UUID, user_id: uuid.UUID) -> None:
        """Stop only this nurse's live feed for this specific bed."""
        sockets = self._beds.get(str(bed_id), set()).intersection(self._user_sockets.get(user_id, {}))
        for ws in sockets:
            await self.leave_bed(bed_id, ws, user_id)
            await self._close(ws, 4403)

    async def join_bed(self, bed_id: uuid.UUID, ws: WebSocket, user_id: uuid.UUID) -> None:
        async with self._lock:
            self._beds[str(bed_id)].add(ws)
            self._presence[str(user_id)] += 1

    async def leave_bed(self, bed_id: uuid.UUID, ws: WebSocket, user_id: uuid.UUID) -> None:
        async with self._lock:
            members = self._beds.get(str(bed_id), set())
            if ws not in members:
                return
            members.remove(ws)
            uid = str(user_id)
            if self._presence.get(uid):
                self._presence[uid] -= 1
                if self._presence[uid] <= 0:
                    del self._presence[uid]

    async def broadcast_bed(self, bed_id: uuid.UUID, event: dict[str, Any]) -> None:
        targets = list(self._beds.get(str(bed_id), set()))
        if not targets:
            return
        dead: list[WebSocket] = []
        for ws in targets:
            try:
                await ws.send_json(event)
            except Exception as e:  # noqa: BLE001
                logger.info("bed ws dropped: %s", e)
                dead.append(ws)
        for ws in dead:
            await self._close(ws, 1011)

    # ----- presence queries -----

    def is_user_online(self, user_id: uuid.UUID) -> bool:
        return self._presence.get(str(user_id), 0) > 0

    def online_user_ids(self) -> set[str]:
        return {uid for uid, n in self._presence.items() if n > 0}

    # ----- patient gateways -----

    @staticmethod
    async def _close(ws: WebSocket, code: int) -> None:
        try:
            await asyncio.wait_for(ws.close(code=code), timeout=2)
        except (RuntimeError, OSError, WebSocketDisconnect, TimeoutError):
            pass

    def available_ids(self) -> set[uuid.UUID]:
        return set(self._waiting)

    async def wait_for_bed(self, gateway_id: uuid.UUID, ws: WebSocket) -> None:
        previous = self._waiting.get(gateway_id)
        self._waiting[gateway_id] = ws
        if previous and previous is not ws:
            await self._close(previous, 4010)

    def stop_waiting(self, gateway_id: uuid.UUID, ws: WebSocket) -> None:
        if self._waiting.get(gateway_id) is ws:
            del self._waiting[gateway_id]

    async def pairing_changed(self, *, gateway_id: uuid.UUID | None = None,
                              device_id: uuid.UUID | None = None) -> None:
        # Reauthenticate on a fresh socket so commands cannot cross pairings.
        ws = self._waiting.pop(gateway_id, None) if gateway_id else self._gateways.pop(str(device_id), None)
        if ws:
            await self._close(ws, 4010)

    async def connect_gateway(self, device_id: uuid.UUID, ws: WebSocket) -> None:
        async with self._lock:
            # only one gateway connection per device — drop the old one
            existing = self._gateways.get(str(device_id))
            if existing and existing is not ws:
                try:
                    await existing.close()
                except Exception:  # noqa: BLE001
                    pass
            self._gateways[str(device_id)] = ws

    async def disconnect_gateway(self, device_id: uuid.UUID, ws: WebSocket) -> None:
        async with self._lock:
            current = self._gateways.get(str(device_id))
            if current is ws:
                del self._gateways[str(device_id)]

    def is_gateway_connected(self, device_id: uuid.UUID) -> bool:
        return str(device_id) in self._gateways

    def connected_device_ids(self) -> set[str]:
        return set(self._gateways.keys())

    async def send_to_gateway(self, device_id: uuid.UUID, event: dict[str, Any]) -> bool:
        ws = self._gateways.get(str(device_id))
        if not ws:
            return False
        try:
            await ws.send_json(event)
            return True
        except Exception as e:  # noqa: BLE001
            logger.info("gateway ws dropped: %s", e)
            async with self._lock:
                if self._gateways.get(str(device_id)) is ws:
                    del self._gateways[str(device_id)]
            return False


hub = WsHub()
