from __future__ import annotations

import unicodedata
from datetime import timedelta
from typing import Iterable

from sqlalchemy import select, update
from sqlalchemy.orm import selectinload

from app.db.models import RegistrationNotification, RegistrationRequest, User, utcnow
from app.db.repository import Repository, RepositoryError
from app.modules.dkp.domain import normalize_nickname


class RegistrationError(RepositoryError):
    pass


class AlreadyBound(RegistrationError):
    pass


class RegistrationConflict(RegistrationError):
    pass


class RegistrationPermissionDenied(RegistrationError):
    pass


def validate_main(value: str) -> tuple[str, str]:
    if not isinstance(value, str) or any(unicodedata.category(char).startswith("C") for char in value):
        raise RegistrationError("Введите один ник основы без переносов строк и невидимых символов.")
    main = value.strip()
    try:
        key = normalize_nickname(main)
    except ValueError as exc:
        raise RegistrationError(str(exc)) from exc
    if len(main) > 128 or any(char.isspace() or char in ",;/" for char in key):
        raise RegistrationError("Введите один ник основы без пробелов и списка персонажей.")
    return main, key


class RegistrationService:
    def __init__(self, repository: Repository, admin_ids: Iterable[int]):
        self.repository = repository
        self.admin_ids = frozenset(admin_ids)

    async def get_request(self, request_id: int) -> RegistrationRequest | None:
        async with self.repository.database.sessions() as session:
            return await session.scalar(select(RegistrationRequest).where(
                RegistrationRequest.id == request_id,
            ).options(selectinload(RegistrationRequest.user)))

    async def get_pending_for_user(self, telegram_id: int) -> RegistrationRequest | None:
        async with self.repository.database.sessions() as session:
            return await session.scalar(select(RegistrationRequest).join(User).where(
                User.telegram_user_id == telegram_id, RegistrationRequest.status == "pending",
            ).options(selectinload(RegistrationRequest.user)))

    async def list_pending(self, limit: int = 100, after_id: int = 0) -> list[RegistrationRequest]:
        async with self.repository.database.sessions() as session:
            return list(await session.scalars(select(RegistrationRequest).where(
                RegistrationRequest.status == "pending", RegistrationRequest.id > after_id,
            ).options(selectinload(RegistrationRequest.user)).order_by(RegistrationRequest.id).limit(limit)))

    async def submit(self, telegram_id: int, display_name: str, main: str) -> tuple[RegistrationRequest, bool]:
        main, key = validate_main(main)
        if not self.admin_ids:
            raise RegistrationError("Администратор бота ещё не настроен. Обратитесь к КЛ.")
        async with self.repository.write_session() as session:
            user = await session.scalar(select(User).where(User.telegram_user_id == telegram_id))
            if user is None:
                raise RegistrationError("Сначала откройте личный чат с ботом и отправьте /start.")
            if user.active and user.main_character:
                raise AlreadyBound(f"Ваша основа уже привязана: {user.main_character}. Для изменения обратитесь к КЛ.")
            existing = await session.scalar(select(RegistrationRequest).where(
                RegistrationRequest.user_id == user.id, RegistrationRequest.status == "pending",
            ).options(selectinload(RegistrationRequest.user)))
            if existing:
                return existing, False
            request = RegistrationRequest(
                user=user, telegram_display_name=(display_name or str(telegram_id))[:256],
                requested_main=main, normalized_main=key, status="pending",
            )
            session.add(request)
            await session.flush()
            session.add_all(RegistrationNotification(
                request_id=request.id, chat_id=admin_id, kind="admin_request",
            ) for admin_id in self.admin_ids)
            return request, True

    @staticmethod
    async def _cancel_admin_notifications(session, request_id: int) -> None:
        await session.execute(update(RegistrationNotification).where(
            RegistrationNotification.request_id == request_id,
            RegistrationNotification.kind == "admin_request",
            RegistrationNotification.status == "pending",
        ).values(status="cancelled"))

    async def decide(self, request_id: int, admin_id: int, approve: bool) -> tuple[RegistrationRequest, bool]:
        if admin_id not in self.admin_ids:
            raise RegistrationPermissionDenied("Подтверждать регистрацию может только администратор.")
        if not isinstance(approve, bool):
            raise RegistrationError("Некорректное решение по регистрации.")
        async with self.repository.write_session() as session:
            request = await session.scalar(select(RegistrationRequest).where(
                RegistrationRequest.id == request_id,
            ).options(selectinload(RegistrationRequest.user)))
            if request is None:
                raise RegistrationError("Заявка на регистрацию не найдена.")
            if request.status != "pending":
                return request, False
            user = request.user
            if approve:
                if user.active and user.main_character:
                    raise RegistrationConflict(
                        f"У игрока уже есть привязка к {user.main_character}. "
                        "Она сохранена. Отклоните устаревшую заявку; для изменения используйте /bind."
                    )
                other_mains = await session.scalars(select(User.main_character).where(
                    User.active.is_(True), User.main_character.is_not(None), User.id != user.id,
                ))
                if any(normalize_nickname(main) == request.normalized_main for main in other_mains):
                    raise RegistrationConflict(
                        f"Основа {request.requested_main} уже привязана к другому Telegram-аккаунту. "
                        "Проверьте /bindings и исправьте привязку перед подтверждением."
                    )
                user.main_character = request.requested_main
                user.active = True
                user.updated_at = utcnow()
            request.status = "approved" if approve else "rejected"
            request.reviewed_at = utcnow()
            request.reviewed_by = admin_id
            await self._cancel_admin_notifications(session, request.id)
            session.add(RegistrationNotification(
                request_id=request.id, chat_id=user.telegram_user_id, kind="player_decision",
            ))
            return request, True

    async def cancel_pending(self, telegram_id: int) -> RegistrationRequest | None:
        async with self.repository.write_session() as session:
            request = await session.scalar(select(RegistrationRequest).join(User).where(
                User.telegram_user_id == telegram_id, RegistrationRequest.status == "pending",
            ).options(selectinload(RegistrationRequest.user)))
            if request is not None:
                request.status = "cancelled"
                request.reviewed_at = utcnow()
                await self._cancel_admin_notifications(session, request.id)
            return request

    async def due_notifications(self, limit: int = 50) -> list[RegistrationNotification]:
        async with self.repository.database.sessions() as session:
            return list(await session.scalars(select(RegistrationNotification).where(
                RegistrationNotification.status == "pending", RegistrationNotification.available_at <= utcnow(),
            ).options(selectinload(RegistrationNotification.request).selectinload(RegistrationRequest.user))
                .order_by(RegistrationNotification.id).limit(limit)))

    async def mark_sent(self, notification_id: int) -> None:
        async with self.repository.write_session() as session:
            await session.execute(update(RegistrationNotification).where(
                RegistrationNotification.id == notification_id, RegistrationNotification.status == "pending",
            ).values(status="sent", sent_at=utcnow(), last_error=None))

    async def notification_pending(self, notification_id: int) -> bool:
        """A previously fetched delivery batch can be retired by an admin action."""
        async with self.repository.database.sessions() as session:
            pending_id = await session.scalar(select(RegistrationNotification.id).where(
                RegistrationNotification.id == notification_id,
                RegistrationNotification.status == "pending",
            ))
            return pending_id is not None

    async def mark_failed(self, notification_id: int, error: str, retry_after: float = 60,
                          permanent: bool = False) -> None:
        async with self.repository.write_session() as session:
            await session.execute(update(RegistrationNotification).where(
                RegistrationNotification.id == notification_id, RegistrationNotification.status == "pending",
            ).values(
                status="failed" if permanent else "pending", attempts=RegistrationNotification.attempts + 1,
                available_at=utcnow() + timedelta(seconds=max(1, retry_after)), last_error=error[:1000],
            ))
