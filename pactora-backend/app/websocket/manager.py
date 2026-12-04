"""
WebSocket Connection Manager — manages live meeting connections, heartbeats, and broadcasts.
"""
import asyncio
import json
import uuid
from datetime import datetime
from typing import Dict, Set
from fastapi import WebSocket
from app.utils.logger import get_logger

logger = get_logger(__name__)


class ConnectionManager:
    def __init__(self):
        # meeting_id -> set of websockets
        self.active_connections: Dict[str, Set[WebSocket]] = {}
        # websocket -> {user_id, meeting_id, last_sequence}
        self.connection_meta: Dict[WebSocket, dict] = {}

    async def connect(self, websocket: WebSocket, meeting_id: str, user_id: str, last_sequence: int = 0):
        if meeting_id not in self.active_connections:
            self.active_connections[meeting_id] = set()
        self.active_connections[meeting_id].add(websocket)
        self.connection_meta[websocket] = {
            "user_id": user_id,
            "meeting_id": meeting_id,
            "last_sequence": last_sequence,
            "connected_at": datetime.utcnow().isoformat(),
        }
        logger.info(f"WS connected: user={user_id} meeting={meeting_id} last_seq={last_sequence}")

    def disconnect(self, websocket: WebSocket):
        meta = self.connection_meta.pop(websocket, {})
        meeting_id = meta.get("meeting_id")
        if meeting_id and meeting_id in self.active_connections:
            self.active_connections[meeting_id].discard(websocket)
            if not self.active_connections[meeting_id]:
                del self.active_connections[meeting_id]
        logger.info(f"WS disconnected: user={meta.get('user_id')} meeting={meeting_id}")

    async def send_personal(self, websocket: WebSocket, data: dict):
        try:
            await websocket.send_text(json.dumps(data, default=str))
        except Exception as e:
            logger.error(f"WS send error: {e}")
            self.disconnect(websocket)

    async def broadcast_to_meeting(self, meeting_id: str, data: dict):
        connections = self.active_connections.get(meeting_id, set()).copy()
        dead = []
        for ws in connections:
            try:
                await ws.send_text(json.dumps(data, default=str))
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)

    def get_meeting_user_count(self, meeting_id: str) -> int:
        return len(self.active_connections.get(meeting_id, set()))

    def get_meeting_user_ids(self, meeting_id: str) -> list[str]:
        connections = self.active_connections.get(meeting_id, set()).copy()
        return list({
            self.connection_meta[ws]["user_id"]
            for ws in connections
            if ws in self.connection_meta and self.connection_meta[ws].get("user_id")
        })

    async def send_to_user_in_meeting(self, meeting_id: str, user_id: str, data: dict):
        connections = self.active_connections.get(meeting_id, set()).copy()
        dead = []
        payload = json.dumps(data, default=str)
        for ws in connections:
            meta = self.connection_meta.get(ws, {})
            if str(meta.get("user_id")) == str(user_id):
                try:
                    await ws.send_text(payload)
                except Exception:
                    dead.append(ws)
        for ws in dead:
            self.disconnect(ws)

    def get_meta(self, websocket: WebSocket) -> dict:
        return self.connection_meta.get(websocket, {})


manager = ConnectionManager()
