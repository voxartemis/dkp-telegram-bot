from __future__ import annotations

import re
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from typing import Any, Iterable
from uuid import uuid4

from sqlalchemy import select, text, update
from sqlalchemy.orm import selectinload

from app.db.database import Database
from app.db.models import Image, ProcessingJob, Student, Submission, User, utcnow
from app.modules.dkp.domain import normalize_nickname


class RepositoryError(Exception):
    pass


class UnknownUser(RepositoryError):
    pass


class NotBound(RepositoryError):
    pass


class BindingChanged(RepositoryError):
    pass


class InvalidSubmission(RepositoryError):
    pass


class DecisionConflict(RepositoryError):
    pass


def _eager_submission():
    return (
        selectinload(Submission.user), selectinload(Submission.students),
        selectinload(Submission.images), selectinload(Submission.job),
    )


class Repository:
    def __init__(self, database: Database):
        self.database = database

    @asynccontextmanager
    async def write_session(self):
        """Serialize SQLite read-check-write transactions across bot/worker processes."""
        async with self.database.sessions() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            try:
                yield session
                await session.commit()
            except BaseException:
                await session.rollback()
                raise

    async def observe_user(self, telegram_user_id: int, username: str | None) -> User:
        if telegram_user_id <= 0:
            raise ValueError("Telegram user_id must be positive")
        username = username.lstrip("@") if username else None
        key = username.casefold() if username else None
        async with self.write_session() as session:
            user = await session.scalar(select(User).where(User.telegram_user_id == telegram_user_id))
            # Telegram usernames can move to another ID. A newly observed owner wins;
            # a permanent character binding always stays with the original user_id.
            if key:
                await session.execute(
                    update(User).where(User.username_key == key, User.telegram_user_id != telegram_user_id)
                    .values(telegram_username=None, username_key=None, updated_at=utcnow())
                )
            if user is None:
                user = User(telegram_user_id=telegram_user_id, active=False)
                session.add(user)
            user.telegram_username = username
            user.username_key = key
            user.updated_at = utcnow()
            await session.flush()
            return user

    async def get_user(self, telegram_user_id: int) -> User | None:
        async with self.database.sessions() as session:
            return await session.scalar(select(User).where(User.telegram_user_id == telegram_user_id))

    @staticmethod
    async def _resolve_user(session, target: str, *, create_id: bool = False) -> User | None:
        target = str(target).strip()
        if target.isdecimal() and int(target) > 0:
            user_id = int(target)
            user = await session.scalar(select(User).where(User.telegram_user_id == user_id))
            if user is None and create_id:
                user = User(telegram_user_id=user_id, active=False)
                session.add(user)
                await session.flush()
            return user
        key = target.removeprefix("@").casefold()
        if not re.fullmatch(r"[a-z0-9_]{1,64}", key):
            raise UnknownUser("Укажите положительный Telegram user_id или @username.")
        user = await session.scalar(select(User).where(User.username_key == key))
        if user is None:
            raise UnknownUser("Username ещё неизвестен боту. Игрок должен отправить /start; либо укажите числовой Telegram ID.")
        return user

    async def bind(self, target: str, main_character: str) -> User:
        main_character = main_character.strip()
        if not main_character or len(main_character) > 128:
            raise ValueError("Укажите корректный ник основы (до 128 символов).")
        normalize_nickname(main_character)
        async with self.write_session() as session:
            user = await self._resolve_user(session, target, create_id=True)
            if user is None:
                raise UnknownUser("Пользователь не найден.")
            user.main_character = main_character
            user.active = True
            user.updated_at = utcnow()
            await session.flush()
            return user

    async def unbind(self, target: str) -> bool:
        async with self.write_session() as session:
            user = await self._resolve_user(session, target)
            if user is None or not user.active:
                return False
            user.active = False
            user.updated_at = utcnow()
            return True

    async def list_bindings(self) -> list[User]:
        async with self.database.sessions() as session:
            return list(await session.scalars(select(User).where(User.active.is_(True)).order_by(User.id)))

    async def reserved_nicknames(self, keys: Iterable[str]) -> set[str]:
        keys = list(set(keys))
        if not keys:
            return set()
        async with self.database.sessions() as session:
            return set(await session.scalars(select(Student.normalized_nickname).where(
                Student.normalized_nickname.in_(keys), Student.status.in_(("pending", "approved"))
            )))

    async def finalize(
        self,
        telegram_id: int,
        nicknames: list[str],
        images: list[dict[str, Any]],
        period_title: str,
        period_start: date,
        draft_token: str,
        expected_main: str | None = None,
        canonical_main: str | None = None,
        submitted_at: datetime | None = None,
    ) -> tuple[Submission | None, list[str], list[str]]:
        if not draft_token or len(draft_token) > 128:
            raise InvalidSubmission("Некорректный идентификатор черновика.")
        if submitted_at is not None and (
            not isinstance(submitted_at, datetime) or submitted_at.tzinfo is None or submitted_at.utcoffset() is None
        ):
            raise InvalidSubmission("Время подачи должно содержать часовой пояс.")
        async with self.write_session() as session:
            existing = await session.scalar(select(Submission).where(
                Submission.draft_token == draft_token
            ).options(*_eager_submission()))
            if existing is not None:
                if existing.user.telegram_user_id != telegram_id:
                    raise InvalidSubmission("Черновик принадлежит другому пользователю.")
                return existing, [student.nickname for student in existing.students], []

            unique: dict[str, str] = {}
            for nickname in nicknames:
                nickname = nickname.strip()
                if not nickname:
                    continue
                key = normalize_nickname(nickname)
                if len(nickname) > 128 or len(key) > 256:
                    raise InvalidSubmission("Слишком длинный ник ученика.")
                unique.setdefault(key, nickname)
            if not unique:
                return None, [], []

            user = await session.scalar(select(User).where(User.telegram_user_id == telegram_id))
            if user is None or not user.active or not user.main_character:
                raise NotBound("Ваша учетная запись ещё не привязана к персонажу. Обратитесь к КЛ.")
            if expected_main is not None and normalize_nickname(user.main_character) != normalize_nickname(expected_main):
                raise BindingChanged("Администратор изменил вашу основу. Начните заявку заново.")
            if canonical_main is not None and normalize_nickname(canonical_main) != normalize_nickname(user.main_character):
                raise BindingChanged("Основа из DKP-состава не совпадает с вашей привязкой. Начните заявку заново.")

            reserved = set(await session.scalars(select(Student.normalized_nickname).where(
                Student.normalized_nickname.in_(unique), Student.status.in_(("pending", "approved"))
            )))
            accepted = [nickname for key, nickname in unique.items() if key not in reserved]
            skipped = [nickname for key, nickname in unique.items() if key in reserved]
            if not accepted:
                return None, [], skipped

            unique_images: dict[str, dict[str, Any]] = {}
            for image in images:
                file_id = image.get("telegram_file_id")
                file_unique_id = image.get("telegram_file_unique_id")
                if not isinstance(file_id, str) or not file_id or not isinstance(file_unique_id, str) or not file_unique_id:
                    raise InvalidSubmission("Не удалось сохранить идентификаторы изображения.")
                unique_images.setdefault(file_unique_id, image)
            if len(unique_images) < 2:
                raise InvalidSubmission("Нужно минимум 2 разных изображения.")

            created_at = submitted_at.astimezone(UTC) if submitted_at is not None else utcnow()
            submission = Submission(
                public_id="TMP-" + uuid4().hex, draft_token=draft_token, user_id=user.id,
                main_character=canonical_main or user.main_character, period_title=period_title,
                period_start=period_start, created_at=created_at, status="pending",
            )
            session.add(submission)
            await session.flush()
            submission.public_id = f"CRP-{created_at:%Y%m%d}-{submission.id:04d}"
            for key, nickname in unique.items():
                if key not in reserved:
                    session.add(Student(submission_id=submission.id, nickname=nickname,
                                        normalized_nickname=key, status="pending"))
            for image in unique_images.values():
                session.add(Image(
                    submission_id=submission.id, telegram_file_id=image["telegram_file_id"],
                    telegram_file_unique_id=image["telegram_file_unique_id"],
                    local_path=image.get("local_path"), media_group_id=image.get("media_group_id"),
                ))
            session.add(ProcessingJob(submission_id=submission.id))
            await session.flush()
            loaded = await session.scalar(select(Submission).where(
                Submission.id == submission.id
            ).options(*_eager_submission()).execution_options(populate_existing=True))
            return loaded, accepted, skipped

    async def load_submission(self, public_id: str | int) -> Submission | None:
        async with self.database.sessions() as session:
            condition = Submission.id == public_id if isinstance(public_id, int) else Submission.public_id == public_id
            return await session.scalar(select(Submission).where(condition).options(*_eager_submission()))

    async def find_finalized_draft(self, telegram_id: int, draft_token: str) -> Submission | None:
        """Recover a committed Done after a lost Telegram success response."""
        async with self.database.sessions() as session:
            submission = await session.scalar(select(Submission).where(
                Submission.draft_token == draft_token
            ).options(*_eager_submission()))
            if submission is not None and submission.user.telegram_user_id != telegram_id:
                raise InvalidSubmission("Черновик принадлежит другому пользователю.")
            return submission

    async def list_pending(self, limit: int = 100) -> list[Submission]:
        async with self.database.sessions() as session:
            return list(await session.scalars(select(Submission).where(
                Submission.status.in_(("pending", "processing", "awaiting_review"))
            ).order_by(Submission.id).limit(limit).options(*_eager_submission())))

    async def sync_decisions(self, decisions: Iterable[Any]) -> int:
        """Mirror manual Sheet decisions; never turn an AI verdict into approval.

        Each item is a (public_id, nickname, Russian sheet status) tuple or a
        QueueRecord object with submission_id, nickname and status attributes.
        Contradictory approvals roll back the entire sync, leaving reservations safe.
        """
        changed = 0
        async with self.write_session() as session:
            affected: set[int] = set()
            for decision in decisions:
                if isinstance(decision, tuple):
                    public_id, nickname, sheet_status = decision
                else:
                    public_id, nickname, sheet_status = decision.submission_id, decision.nickname, decision.status
                status = {"Подтверждено": "approved", "Отклонено": "rejected"}.get(sheet_status)
                if status is None:
                    continue
                key = normalize_nickname(nickname)
                student = await session.scalar(select(Student).join(Submission).where(
                    Submission.public_id == public_id, Student.normalized_nickname == key
                ))
                if student is None or student.status == status:
                    continue
                if student.status == "approved":
                    raise DecisionConflict(f"Подтверждённый ученик изменён в таблице: {public_id}. Требуется ручная сверка.")
                if status == "approved":
                    other = await session.scalar(select(Student.id).where(
                        Student.normalized_nickname == key, Student.id != student.id,
                        Student.status.in_(("pending", "approved")),
                    ))
                    if other is not None:
                        raise DecisionConflict(f"Ник уже зарезервирован другой заявкой: {public_id}. Требуется ручная сверка.")
                student.status = status
                affected.add(student.submission_id)
                changed += 1
                await session.flush()
            for submission_id in affected:
                statuses = set(await session.scalars(select(Student.status).where(Student.submission_id == submission_id)))
                submission = await session.get(Submission, submission_id)
                if "pending" not in statuses:
                    submission.status = next(iter(statuses)) if len(statuses) == 1 else "mixed"
            return changed
