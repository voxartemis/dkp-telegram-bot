"""Administrator member management without deleting identity or DKP history."""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass
from typing import Iterable

from sqlalchemy import select, update

from app.db.models import FSMRecord, RegistrationNotification, RegistrationRequest, User, utcnow
from app.db.repository import Repository, RepositoryError, UnknownUser
from app.modules.dkp.domain import normalize_nickname


class MembersPermissionDenied(RepositoryError):
    pass


@dataclass(frozen=True)
class MemberPage:
    members: list[User]
    page: int
    total: int
    pages: int


def binding_token(user: User) -> str:
    """Reject a confirmation made before the displayed identity was updated."""
    value = json.dumps([user.id, user.main_character, user.active, user.updated_at.isoformat()],
                       ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


class MembersService:
    def __init__(self, repository: Repository, admin_ids: Iterable[int]):
        self.repository = repository
        self.admin_ids = frozenset(admin_ids)

    def _require_admin(self, admin_id: int) -> None:
        if type(admin_id) is not int or admin_id not in self.admin_ids:
            raise MembersPermissionDenied("Управлять участниками может только администратор.")

    @staticmethod
    def _require_user_id(telegram_id: int) -> None:
        if type(telegram_id) is not int or telegram_id <= 0:
            raise RepositoryError("Некорректный Telegram ID участника.")

    async def list_members(self, admin_id: int, page: int = 0, page_size: int = 10) -> MemberPage:
        self._require_admin(admin_id)
        if type(page) is not int or page < 0 or type(page_size) is not int or not 1 <= page_size <= 50:
            raise RepositoryError("Некорректная страница списка участников.")
        async with self.repository.database.sessions() as session:
            users = list(await session.scalars(select(User).where(
                User.active.is_(True), User.main_character.is_not(None), User.main_character != "",
            )))
        users.sort(key=lambda user: (normalize_nickname(user.main_character), user.telegram_user_id))
        total = len(users)
        pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, pages - 1)
        return MemberPage(users[page * page_size:(page + 1) * page_size], page, total, pages)

    async def get_member(self, admin_id: int, telegram_id: int) -> User | None:
        self._require_admin(admin_id)
        self._require_user_id(telegram_id)
        return await self.repository.get_user(telegram_id)

    async def remove(self, admin_id: int, telegram_id: int, expected_token: str) -> tuple[User, bool]:
        self._require_admin(admin_id)
        self._require_user_id(telegram_id)
        async with self.repository.write_session() as session:
            user = await session.scalar(select(User).where(User.telegram_user_id == telegram_id))
            if user is None:
                raise UnknownUser("Участник не найден.")
            if not user.active:
                return user, False
            if (not isinstance(expected_token, str) or not expected_token.isascii()
                    or not hmac.compare_digest(binding_token(user), expected_token)):
                raise RepositoryError("Данные участника изменились. Откройте карточку заново.")

            now = utcnow()
            user.active = False
            user.updated_at = now
            request_ids = select(RegistrationRequest.id).where(RegistrationRequest.user_id == user.id)
            await session.execute(update(RegistrationRequest).where(
                RegistrationRequest.user_id == user.id, RegistrationRequest.status == "pending",
            ).values(status="cancelled", reviewed_at=now, reviewed_by=admin_id))
            await session.execute(update(RegistrationNotification).where(
                RegistrationNotification.request_id.in_(request_ids), RegistrationNotification.status == "pending",
            ).values(status="cancelled"))

            # Revocation retires unfinished forms, not finalized submissions.
            # Storage keys include chat/topic dimensions, so inspect the user slot.
            for record in await session.scalars(select(FSMRecord)):
                try:
                    key = json.loads(record.key)
                except (TypeError, ValueError):
                    continue
                if (isinstance(key, list) and len(key) == 6
                        and type(key[2]) is int and key[2] == telegram_id):
                    record.state = None
                    record.data = {}
                    record.updated_at = now
            await session.flush()
            return user, True
