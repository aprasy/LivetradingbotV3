"""
web_app/ws_manager.py — Session-aware WebSocket connection manager.

Each authenticated session has its own set of WebSocket connections.
Broadcasts from a WebBotApp are routed only to that session's clients.
"""

import asyncio
from fastapi import WebSocket
from typing import Dict, Set


class ConnectionManager:
    def __init__(self):
        # session_id → set of active WebSocket connections
        self.active: Dict[str, Set[WebSocket]] = {}
        self._loop = None

    async def connect(self, ws: WebSocket, session_id: str):
        await ws.accept()
        self.active.setdefault(session_id, set()).add(ws)

    def disconnect(self, ws: WebSocket, session_id: str = None):
        if session_id:
            self.active.get(session_id, set()).discard(ws)
        else:
            for s in list(self.active.values()):
                s.discard(ws)

    async def broadcast_to_session(self, session_id: str, data: dict):
        """Send JSON to all WebSocket clients in a specific session."""
        dead = set()
        for ws in list(self.active.get(session_id, set())):
            try:
                await ws.send_json(data)
            except Exception:
                dead.add(ws)
        if dead:
            self.active.get(session_id, set()).difference_update(dead)

    def broadcast_sync_to_session(self, session_id: str, data: dict):
        """Thread-safe version of broadcast_to_session."""
        if self._loop and not self._loop.is_closed():
            asyncio.run_coroutine_threadsafe(
                self.broadcast_to_session(session_id, data), self._loop)

    async def broadcast(self, data: dict):
        """Broadcast to ALL sessions (used for system-level messages)."""
        for sid in list(self.active.keys()):
            await self.broadcast_to_session(sid, data)

    def broadcast_sync(self, data: dict):
        """Thread-safe broadcast to all sessions."""
        if self._loop and not self._loop.is_closed():
            asyncio.run_coroutine_threadsafe(self.broadcast(data), self._loop)


# Singleton imported everywhere
manager = ConnectionManager()
