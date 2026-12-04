"""Durable collaboration document state and live peer broadcast.

Two collaborators editing the same note must see each other's changes and must
not lose them across a reconnect or backend restart. The server stores the
ordered Yjs update log (``CollaborationDocumentStore``) and replays it to a
joining client, and fans out each live update to the document's other sockets
(``CollaborationRooms``). No CRDT engine runs server-side — Yjs merges the
replayed and live updates on the client.
"""
from __future__ import annotations

import asyncio
from typing import Any

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from hydra.database.models import CollaborationUpdate


class CollaborationDocumentStore:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def append_update(self, *, project_id: str, document_id: str, update_b64: str) -> CollaborationUpdate:
        last = (
            await self.session.exec(
                select(CollaborationUpdate.seq)
                .where(
                    CollaborationUpdate.project_id == project_id,
                    CollaborationUpdate.document_id == document_id,
                )
                .order_by(CollaborationUpdate.seq.desc())
            )
        ).first()
        row = CollaborationUpdate(
            project_id=project_id,
            document_id=document_id,
            seq=(last or 0) + 1,
            update_b64=update_b64,
        )
        self.session.add(row)
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def load_updates(self, *, project_id: str, document_id: str) -> list[str]:
        rows = (
            await self.session.exec(
                select(CollaborationUpdate)
                .where(
                    CollaborationUpdate.project_id == project_id,
                    CollaborationUpdate.document_id == document_id,
                )
                .order_by(CollaborationUpdate.seq.asc())
            )
        ).all()
        return [row.update_b64 for row in rows]


class CollaborationRooms:
    """In-process registry of live document sockets for peer broadcast."""

    def __init__(self) -> None:
        self._rooms: dict[tuple[str, str], set[Any]] = {}
        self._locks: dict[Any, asyncio.Lock] = {}
        self._pending: dict[Any, list[str]] = {}

    def _lock_for(self, member: Any) -> asyncio.Lock:
        lock = self._locks.get(member)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[member] = lock
        return lock

    def join(self, project_id: str, document_id: str, member: Any, *, buffering: bool = False) -> None:
        self._rooms.setdefault((project_id, document_id), set()).add(member)
        self._lock_for(member)
        if buffering:
            self._pending[member] = []

    def leave(self, project_id: str, document_id: str, member: Any) -> None:
        room = self._rooms.get((project_id, document_id))
        if room is not None:
            room.discard(member)
            if not room:
                self._rooms.pop((project_id, document_id), None)
        self._pending.pop(member, None)
        self._locks.pop(member, None)

    def peers(self, project_id: str, document_id: str, sender: Any) -> list[Any]:
        return [member for member in self._rooms.get((project_id, document_id), set()) if member is not sender]

    async def send_json(self, member: Any, payload: dict[str, Any]) -> None:
        async with self._lock_for(member):
            await member.send_json(payload)

    async def send_text(self, member: Any, message: str) -> None:
        async with self._lock_for(member):
            await member.send_text(message)

    async def flush_buffered(self, member: Any) -> None:
        """Deliver frames buffered during initial replay in serialized order."""
        while True:
            queued = self._pending.get(member)
            if not queued:
                self._pending.pop(member, None)
                return
            batch = list(queued)
            queued.clear()
            for message in batch:
                await self.send_text(member, message)

    async def broadcast(self, project_id: str, document_id: str, message: str, *, sender: Any) -> int:
        delivered = 0
        for member in self.peers(project_id, document_id, sender):
            pending = self._pending.get(member)
            if pending is not None:
                pending.append(message)
                delivered += 1
                continue
            try:
                await self.send_text(member, message)
                delivered += 1
            except Exception:
                # A dead peer is skipped; its own handler prunes it on disconnect.
                pass
        return delivered
