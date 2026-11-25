import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.methods import SendMessage
from filelock import FileLock, Timeout
from sqlalchemy import select

from app.db.database import Database
from app.db.models import Base, Notification, utcnow
from app.db.repository import Repository
from app.telegram.notifications import AdminNotificationSender


class Bot:
    def __init__(self):
        self.calls = []
        self.messages = []
        self.errors = []

    async def send_message(self, chat_id, text, *, parse_mode, request_timeout):
        assert parse_mode is None
        assert request_timeout == 20
        self.calls.append((chat_id, text))
        if self.errors:
            raise self.errors.pop(0)
        self.messages.append((chat_id, text))


@pytest.fixture
async def harness(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'notifications.sqlite3'}")
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    repository, bot = Repository(database), Bot()

    async def enqueue(key, *, kind="windows_added", chat_id=42):
        async with repository.write_session() as session:
            item = Notification(dedupe_key=key, kind=kind, chat_id=chat_id, text=f"Окна: {key}")
            session.add(item)
            await session.flush()
            return item.id

    async def item(notification_id):
        async with database.sessions() as session:
            return await session.get(Notification, notification_id)

    async def due_now():
        async with repository.write_session() as session:
            for message in await session.scalars(select(Notification)):
                message.available_at = utcnow() - timedelta(seconds=1)

    def sender():
        return AdminNotificationSender(repository, bot, [42], tmp_path)

    yield SimpleNamespace(database=database, repository=repository, bot=bot, sender=sender,
                          enqueue=enqueue, item=item, due_now=due_now, data_dir=tmp_path)
    await database.dispose()


async def test_pending_windows_survive_new_sender_and_do_not_consume_other_outboxes(harness):
    window = await harness.enqueue("TwinkOne")
    admin = await harness.enqueue("agent report", kind="admin_report")
    award = await harness.enqueue("student award", kind="dkp_award")
    assert await harness.sender().flush() == 1
    assert harness.bot.messages == [(42, "Окна: TwinkOne")]
    assert (await harness.item(window)).status == "sent"
    assert (await harness.item(window)).sent_at is not None
    assert (await harness.item(admin)).status == "pending"
    assert (await harness.item(award)).status == "pending"
    assert await harness.sender().flush() == 0
    assert len(harness.bot.calls) == 1


async def test_transient_error_retries_after_backoff_and_survives_restart(harness):
    notification_id = await harness.enqueue("retry")
    harness.bot.errors = [TelegramNetworkError(method=SendMessage(chat_id=42, text="x"), message="offline")]
    assert await harness.sender().flush() == 0
    item = await harness.item(notification_id)
    assert item.status == "failed" and item.retryable and item.attempts == 1
    assert item.last_error == "TelegramNetworkError"
    assert item.available_at > utcnow()
    assert await harness.sender().flush() == 0
    assert len(harness.bot.calls) == 1
    await harness.due_now()
    assert await harness.sender().flush() == 1
    item = await harness.item(notification_id)
    assert item.status == "sent" and item.attempts == 2 and item.last_error is None


@pytest.mark.parametrize("error_type", [TelegramForbiddenError, TelegramBadRequest])
async def test_permanent_telegram_error_stops_retrying(harness, error_type):
    notification_id = await harness.enqueue("blocked")
    harness.bot.errors = [error_type(method=SendMessage(chat_id=42, text="x"), message="blocked")]
    assert await harness.sender().flush() == 0
    item = await harness.item(notification_id)
    assert item.status == "failed" and not item.retryable
    await harness.due_now()
    assert await harness.sender().flush() == 0
    assert len(harness.bot.calls) == 1


async def test_removed_administrator_never_receives_queued_message(harness):
    notification_id = await harness.enqueue("retired admin", chat_id=24)
    assert await harness.sender().flush() == 0
    item = await harness.item(notification_id)
    assert item.status == "failed" and not item.retryable
    assert item.last_error == "AdministratorRemoved"
    assert not harness.bot.calls


async def test_rate_limit_persists_and_prevents_other_window_sends(harness):
    first = await harness.enqueue("first")
    second = await harness.enqueue("second")
    harness.bot.errors = [TelegramRetryAfter(method=SendMessage(chat_id=42, text="x"), message="slow", retry_after=120)]
    assert await harness.sender().flush() == 0
    assert (await harness.item(first)).last_error == "TelegramRetryAfter"
    assert (await harness.item(second)).status == "pending"
    assert await harness.sender().flush() == 0
    assert len(harness.bot.calls) == 1
    await harness.due_now()
    assert await harness.sender().flush() == 2
    assert harness.bot.messages == [(42, "Окна: first"), (42, "Окна: second")]


async def test_parallel_senders_do_not_deliver_same_message_twice(harness):
    notification_id = await harness.enqueue("single delivery")
    started, release = asyncio.Event(), asyncio.Event()
    original = harness.bot.send_message

    async def delayed(*args, **kwargs):
        started.set()
        await release.wait()
        await original(*args, **kwargs)

    harness.bot.send_message = delayed
    first = asyncio.create_task(harness.sender().flush())
    await started.wait()
    assert await harness.sender().flush() == 0
    release.set()
    assert await first == 1
    assert (await harness.item(notification_id)).status == "sent"
    assert len(harness.bot.calls) == 1


async def test_cancellation_keeps_lock_until_send_is_acknowledged_and_stops_batch(harness):
    first_id = await harness.enqueue("first")
    second_id = await harness.enqueue("second")
    started, release = asyncio.Event(), asyncio.Event()
    original = harness.bot.send_message

    async def delayed(*args, **kwargs):
        started.set()
        await release.wait()
        await original(*args, **kwargs)

    harness.bot.send_message = delayed
    task = asyncio.create_task(harness.sender().flush())
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)
    with pytest.raises(Timeout):
        with FileLock(harness.data_dir / "windows-notifications.lock", timeout=0):
            pass
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await harness.item(first_id)).status == "sent"
    assert (await harness.item(second_id)).status == "pending"
    assert len(harness.bot.calls) == 1
    with FileLock(harness.data_dir / "windows-notifications.lock", timeout=0):
        pass
