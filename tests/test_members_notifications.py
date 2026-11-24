"""A fetched registration delivery must not outlive revocation or a rebind."""

import pytest
from sqlalchemy import select

from app.db.database import Database
from app.db.models import Base, RegistrationNotification
from app.db.repository import Repository
from app.registration.members import MembersService, binding_token
from app.registration.notifications import RegistrationNotifier
from app.registration.service import RegistrationService
from app.telegram.menu import main_menu_for


class RecordingBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text, kwargs))


@pytest.fixture
async def notifications(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'member-notifications.db'}")
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    repository = Repository(database)
    yield RegistrationService(repository, [900]), MembersService(repository, [900]), RecordingBot()
    await database.dispose()


async def approve(service, telegram_id=123):
    await service.repository.observe_user(telegram_id, None)
    request, _ = await service.submit(telegram_id, "Игрок", "TokyoDance")
    await service.decide(request.id, 900, True)
    return request


async def test_revoke_after_due_batch_was_fetched_skips_cached_approval(notifications, monkeypatch):
    service, members, bot = notifications
    request = await approve(service)
    due = service.due_notifications

    async def fetched_then_revoked(limit=50):
        batch = await due(limit)
        assert len(batch) == 1
        user = await members.get_member(900, 123)
        await members.remove(900, 123, binding_token(user))
        return batch

    monkeypatch.setattr(service, "due_notifications", fetched_then_revoked)
    await RegistrationNotifier(service, bot).flush()
    assert bot.sent == []
    assert (await service.get_request(request.id)).status == "approved"


async def test_revoke_after_request_read_is_rechecked_immediately_before_delivery(notifications, monkeypatch):
    service, members, bot = notifications
    await approve(service)

    async def menu_after_revocation(repository, telegram_id, **kwargs):
        user = await members.get_member(900, telegram_id)
        await members.remove(900, telegram_id, binding_token(user))
        return await main_menu_for(repository, telegram_id, **kwargs)

    monkeypatch.setattr("app.registration.notifications.main_menu_for", menu_after_revocation)
    await RegistrationNotifier(service, bot).flush()
    assert bot.sent == []
    assert not (await service.repository.get_user(123)).active


@pytest.mark.parametrize("change", ["unbind", "different_main"])
async def test_legacy_unbind_or_rebind_does_not_deliver_old_approval(notifications, change):
    service, _, bot = notifications
    request = await approve(service)
    if change == "unbind":
        await service.repository.unbind("123")
    else:
        await service.repository.bind("123", "DifferentMain")
    await RegistrationNotifier(service, bot).flush()
    assert bot.sent == []
    assert await service.due_notifications() == []
    assert (await service.get_request(request.id)).status == "approved"


@pytest.mark.parametrize("telegram_id", [123, 900])
async def test_valid_approval_still_uses_current_role_menu(notifications, telegram_id):
    service, _, bot = notifications
    await approve(service, telegram_id)
    await RegistrationNotifier(service, bot).flush()
    assert len(bot.sent) == 1
    chat_id, text, kwargs = bot.sent[0]
    assert chat_id == telegram_id and "Регистрация подтверждена" in text
    labels = [button.text for row in kwargs["reply_markup"].keyboard for button in row]
    assert "Мой DKP" in labels and "Регистрация" not in labels
    assert ("Участники" in labels) == (telegram_id == 900)
    assert await service.due_notifications() == []


async def test_pending_lookup_observes_fresh_delivery_status(notifications):
    service, members, _ = notifications
    await approve(service)
    item = (await service.due_notifications())[0]
    assert await service.notification_pending(item.id)
    await members.remove(900, 123, binding_token(await members.get_member(900, 123)))
    assert not await service.notification_pending(item.id)
    async with service.repository.database.sessions() as session:
        status = await session.scalar(select(RegistrationNotification.status).where(
            RegistrationNotification.id == item.id,
        ))
    assert status == "cancelled"
    assert not await service.notification_pending(999999)
