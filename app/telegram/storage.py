import json
from typing import Any

from aiogram.fsm.storage.base import BaseStorage, StateType, StorageKey
from sqlalchemy.dialects.sqlite import insert

from app.db.database import Database
from app.db.models import FSMRecord, utcnow


class SQLiteFSMStorage(BaseStorage):
    """Durable drafts; only finalized submissions reserve student nicknames."""

    def __init__(self, database: Database):
        self.database = database

    @staticmethod
    def _key(key: StorageKey) -> str:
        return json.dumps([key.bot_id, key.chat_id, key.user_id, key.thread_id, key.business_connection_id,
                           key.destiny], separators=(",", ":"))

    async def set_state(self, key: StorageKey, state: StateType = None) -> None:
        value = state.state if hasattr(state, "state") else state
        async with self.database.sessions.begin() as session:
            stmt = insert(FSMRecord).values(key=self._key(key), state=value, data={})
            await session.execute(stmt.on_conflict_do_update(index_elements=[FSMRecord.key],
                                                            set_={"state": value, "updated_at": utcnow()}))

    async def get_state(self, key: StorageKey) -> str | None:
        async with self.database.sessions() as session:
            record = await session.get(FSMRecord, self._key(key))
            return record.state if record else None

    async def set_data(self, key: StorageKey, data: dict[str, Any]) -> None:
        async with self.database.sessions.begin() as session:
            stmt = insert(FSMRecord).values(key=self._key(key), state=None, data=data)
            await session.execute(stmt.on_conflict_do_update(index_elements=[FSMRecord.key],
                                                            set_={"data": data, "updated_at": utcnow()}))

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        async with self.database.sessions() as session:
            record = await session.get(FSMRecord, self._key(key))
            return dict(record.data) if record else {}

    async def close(self) -> None:
        pass  # Database lifecycle belongs to the application.
