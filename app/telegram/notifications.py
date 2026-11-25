"""Deliver queued window additions to configured administrators."""

import asyncio
import logging
from contextlib import suppress
from datetime import timedelta
from pathlib import Path

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from filelock import FileLock, Timeout
from sqlalchemy import select

from app.db.models import Notification, utcnow

logger = logging.getLogger(__name__)
WINDOWS_NOTIFICATION_KIND = "windows_added"


class AdminNotificationSender:
    def __init__(self, repository, bot, admin_ids, data_dir):
        self.repository = repository
        self.database = repository.database
        self.bot = bot
        self.admin_ids = set(admin_ids)
        self._lock = asyncio.Lock()
        self._file_lock = FileLock(str(Path(data_dir) / "windows-notifications.lock"))

    async def _failed(self, notification_id, error, *, permanent=False, retry_after=None):
        async with self.repository.write_session() as session:
            saved = await session.get(Notification, notification_id)
            saved.status = "failed"
            saved.attempts += 1
            saved.last_error = error
            saved.retryable = not permanent
            delay = retry_after if retry_after is not None else min(3600, 15 * 2 ** min(saved.attempts, 8))
            saved.available_at = utcnow() + timedelta(seconds=max(1, delay))
        logger.warning("Window notification delivery failed notification_id=%s error=%s", notification_id, error)

    async def _deliver_one(self, notification_id):
        async with self.database.sessions() as session:
            item = await session.get(Notification, notification_id)
            if (item is None or item.kind != WINDOWS_NOTIFICATION_KIND or not item.retryable
                    or item.status not in {"pending", "failed"} or item.available_at > utcnow()):
                return False, False
        if item.chat_id not in self.admin_ids:
            await self._failed(item.id, "AdministratorRemoved", permanent=True)
            return False, False
        try:
            await self.bot.send_message(item.chat_id, item.text, parse_mode=None, request_timeout=20)
        except TelegramRetryAfter as exc:
            await self._failed(item.id, type(exc).__name__, retry_after=exc.retry_after)
            return False, True
        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            await self._failed(item.id, type(exc).__name__, permanent=True)
            return False, False
        except Exception as exc:
            await self._failed(item.id, type(exc).__name__)
            return False, False
        async with self.repository.write_session() as session:
            saved = await session.get(Notification, item.id)
            saved.status, saved.sent_at, saved.last_error = "sent", utcnow(), None
            saved.attempts += 1
        # Telegram has no sendMessage idempotency key. An ambiguous lost response
        # may repeat a delivered message; retries never alter the Sheet.
        return True, False

    async def flush(self):
        async with self._lock:
            try:
                self._file_lock.acquire(timeout=0)
            except Timeout:
                return 0
            try:
                async with self.database.sessions() as session:
                    limited = await session.scalar(select(Notification.id).where(
                        Notification.kind == WINDOWS_NOTIFICATION_KIND,
                        Notification.status == "failed", Notification.retryable.is_(True),
                        Notification.last_error == "TelegramRetryAfter", Notification.available_at > utcnow(),
                    ).limit(1))
                    if limited:
                        return 0
                    ids = list(await session.scalars(select(Notification.id).where(
                        Notification.kind == WINDOWS_NOTIFICATION_KIND, Notification.retryable.is_(True),
                        Notification.status.in_(("pending", "failed")), Notification.available_at <= utcnow(),
                    ).order_by(Notification.id).limit(20)))
                sent = 0
                for notification_id in ids:
                    operation = asyncio.create_task(self._deliver_one(notification_id))
                    try:
                        delivered, rate_limited = await asyncio.shield(operation)
                    except asyncio.CancelledError:
                        # Keep the process lock until the in-flight send and its
                        # durable acknowledgement finish, then stop this batch.
                        with suppress(Exception):
                            await operation
                        raise
                    sent += int(delivered)
                    if rate_limited:
                        break
                return sent
            finally:
                self._file_lock.release()

    async def run(self):
        while True:
            try:
                await self.flush()
            except Exception as exc:
                logger.error("Window notification loop failed error=%s", type(exc).__name__)
            await asyncio.sleep(5)
