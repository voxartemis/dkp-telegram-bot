"""Registration through the real aiogram router and persistent SQLite storage."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.methods import AnswerCallbackQuery, GetMe, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, Update, User

from app.db.database import Database
from app.db.models import Base
from app.db.repository import Repository
from app.modules.dkp.handlers import SubmissionForm, build_router
from app.modules.dkp.service import DKPService
from app.registration.handlers import RegistrationForm, build_registration_router
from app.registration.notifications import RegistrationNotifier
from app.registration.service import RegistrationService
from app.telegram.admin import build_admin_router
from app.telegram.middleware import PrivateUserMiddleware
from app.telegram.storage import SQLiteFSMStorage


class RegistrationSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.sent = []
        self.fail_chat_once = None
        self.retry_after_once = None
        self.message_attempts = []

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, GetMe):
            return User(id=123456789, is_bot=True, first_name="BlackWood", username="blackwood_clan_bot")
        if isinstance(method, SendMessage):
            self.message_attempts.append(method)
            if self.retry_after_once is not None:
                retry_after, self.retry_after_once = self.retry_after_once, None
                raise TelegramRetryAfter(method=method, message="simulated rate limit", retry_after=retry_after)
        if isinstance(method, SendMessage) and method.chat_id == self.fail_chat_once:
            self.fail_chat_once = None
            raise TelegramNetworkError(method=method, message="simulated interrupted Telegram response")
        self.sent.append(method)
        if isinstance(method, AnswerCallbackQuery):
            return True
        return Message(message_id=len(self.sent), date=datetime.now(UTC),
                       chat=Chat(id=int(method.chat_id), type="private"), text=getattr(method, "text", None))

    async def stream_content(self, *args, **kwargs):
        raise AssertionError("Registration must not download files")
        yield b""  # pragma: no cover

    @property
    def texts(self):
        return [method.text for method in self.sent if isinstance(method, SendMessage)]


class NoSheets:
    async def get_active_period(self):
        raise AssertionError("Registration is independent of current DKP eligibility")


def keyboard_texts(method):
    return [button.text for row in method.reply_markup.keyboard for button in row]


class RegistrationHarness:
    def __init__(self, url):
        self.url = url
        self.database = Database(url)
        self.repository = Repository(self.database)
        self.settings = SimpleNamespace(telegram_admin_ids=[999], report_destination="agent", max_image_bytes=20_000_000,
                                        max_images_per_submission=50)
        self.service = RegistrationService(self.repository, self.settings.telegram_admin_ids)
        self.session = RegistrationSession()
        self.bot = Bot("123456789:" + "A" * 35, session=self.session)
        self.dispatcher = Dispatcher(storage=SQLiteFSMStorage(self.database),
                                     events_isolation=SimpleEventIsolation())
        self.dispatcher.message.outer_middleware(PrivateUserMiddleware(self.repository))
        self.dispatcher.include_router(build_registration_router(self.service, self.settings))
        self.dispatcher.include_router(build_admin_router(self.repository, NoSheets(), self.settings))
        self.dispatcher.include_router(build_router(DKPService(self.repository, NoSheets()), self.settings))
        self.update_id = 0

    async def send(self, text, *, user_id=123, username=None, chat_type="private"):
        self.update_id += 1
        entities = ([MessageEntity(type="bot_command", offset=0, length=len(text.split()[0]))]
                    if text.startswith("/") else None)
        message = Message(
            message_id=self.update_id, date=datetime.now(UTC),
            chat=Chat(id=user_id if chat_type == "private" else -100123, type=chat_type),
            from_user=User(id=user_id, is_bot=False, first_name="Игрок", last_name="Без тега", username=username),
            text=text, entities=entities,
        )
        return await self.dispatcher.feed_update(self.bot, Update(update_id=self.update_id, message=message))

    async def click(self, data, *, user_id=999, chat_type="private", chat_id=None):
        self.update_id += 1
        callback = CallbackQuery(
            id=f"callback-{self.update_id}", chat_instance="registration-chat", data=data,
            from_user=User(id=user_id, is_bot=False, first_name="КЛ"),
            message=Message(
                message_id=500, date=datetime.now(UTC),
                chat=Chat(id=chat_id or (user_id if chat_type == "private" else -100123), type=chat_type),
                from_user=User(id=self.bot.id, is_bot=True, first_name="BlackWood"), text="Заявка на регистрацию",
            ),
        )
        return await self.dispatcher.feed_update(self.bot, Update(update_id=self.update_id, callback_query=callback))

    def key(self, user_id=123):
        return StorageKey(bot_id=self.bot.id, chat_id=user_id, user_id=user_id)

    async def state(self):
        return await self.dispatcher.storage.get_state(self.key())

    async def request(self, main="TokyoDance"):
        await self.send("Регистрация")
        await self.send(main)
        return await self.service.get_pending_for_user(123)

    async def close(self):
        await self.dispatcher.storage.close()
        await self.database.dispose()
        await self.bot.session.close()


@pytest.fixture
async def registration(tmp_path):
    value = RegistrationHarness(f"sqlite+aiosqlite:///{tmp_path / 'registration-telegram.db'}")
    async with value.database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield value
    await value.close()


async def test_username_is_not_required_and_submission_does_not_bind(registration):
    await registration.send("/start")
    assert keyboard_texts(registration.session.sent[-1]) == ["Регистрация"]
    request = await registration.request("  TokyoDance  ")
    assert keyboard_texts(registration.session.sent[-1]) == ["Регистрация"]
    assert request.requested_main == "TokyoDance"
    user = await registration.repository.get_user(123)
    assert user.telegram_username is None
    assert not user.active and user.main_character is None
    assert await registration.state() is None


async def test_admin_approval_is_required_and_callback_replays_cannot_change_it(registration):
    request = await registration.request()
    await registration.click(f"reg:approve:{request.id}", user_id=123)
    assert not (await registration.repository.get_user(123)).active
    await registration.click(f"reg:approve:{request.id}", user_id=999)
    user = await registration.repository.get_user(123)
    assert user.active and user.main_character == "TokyoDance"
    await registration.click(f"reg:approve:{request.id}", user_id=999)
    await registration.click(f"reg:reject:{request.id}", user_id=999)
    user = await registration.repository.get_user(123)
    assert user.active and user.main_character == "TokyoDance"


async def test_rejection_allows_corrected_application(registration):
    first = await registration.request("MistypedMain")
    await registration.click(f"reg:reject:{first.id}")
    assert not (await registration.repository.get_user(123)).active
    second = await registration.request("TokyoDance")
    assert second.id != first.id
    assert second.requested_main == "TokyoDance"
    await registration.click(f"reg:approve:{second.id}")
    assert (await registration.repository.get_user(123)).main_character == "TokyoDance"


async def test_one_pending_request_cannot_be_changed_by_reentering_registration(registration):
    first = await registration.request()
    await registration.send("Регистрация")
    assert keyboard_texts(registration.session.sent[-1]) == ["Регистрация"]
    await registration.send("AnotherMain")
    second = await registration.service.get_pending_for_user(123)
    assert second.id == first.id
    assert second.requested_main == "TokyoDance"
    assert await registration.state() is None


@pytest.mark.parametrize("command", ["/register", "Регистрация"])
async def test_bound_player_cannot_change_main_through_registration(registration, command):
    await registration.repository.bind("123", "TokyoDance")
    await registration.send(command)
    assert keyboard_texts(registration.session.sent[-1]) == ["Мой DKP", "Внести учеников", "Мои окна", "Правила DKP", "Как получить DKP"]
    await registration.send("AnotherMain")
    assert (await registration.repository.get_user(123)).main_character == "TokyoDance"
    assert await registration.service.get_pending_for_user(123) is None
    assert await registration.state() is None


@pytest.mark.parametrize("cancel", ["Отмена", "/cancel"])
@pytest.mark.parametrize("bound_during_draft", [False, True])
async def test_cancel_discards_only_unsubmitted_registration(registration, cancel, bound_during_draft):
    await registration.send("Регистрация")
    assert await registration.state() == RegistrationForm.main.state
    if bound_during_draft:
        await registration.repository.bind("123", "TokyoDance")
    await registration.send(cancel)
    assert await registration.state() is None
    assert await registration.service.get_pending_for_user(123) is None
    assert (await registration.repository.get_user(123)).active == bound_during_draft
    expected = ["Мой DKP", "Внести учеников", "Мои окна", "Правила DKP", "Как получить DKP"] if bound_during_draft else ["Регистрация"]
    assert keyboard_texts(registration.session.sent[-1]) == expected


@pytest.mark.parametrize("invalid", ["Main, Other", "One\nTwo", "Name\u200b"])
async def test_bad_nick_keeps_draft_for_correction(registration, invalid):
    await registration.send("Регистрация")
    await registration.send(invalid)
    assert await registration.state() == RegistrationForm.main.state
    assert await registration.service.get_pending_for_user(123) is None
    await registration.send("TokyoDance")
    assert (await registration.service.get_pending_for_user(123)).requested_main == "TokyoDance"


@pytest.mark.parametrize("button", ["Правила DKP", "Как получить DKP", "Мои окна", "Добавить окна"])
async def test_info_button_text_cannot_be_submitted_as_main_during_registration(registration, button):
    await registration.send("Регистрация")
    await registration.send(button)
    assert await registration.state() == RegistrationForm.main.state
    assert await registration.service.get_pending_for_user(123) is None
    assert not (await registration.repository.get_user(123)).active
    assert "ник" in registration.session.texts[-1]
    assert registration.session.sent[-1].parse_mode != "HTML"
    await registration.send("TokyoDance")
    assert (await registration.service.get_pending_for_user(123)).requested_main == "TokyoDance"


async def test_registration_draft_survives_dispatcher_restart(registration):
    await registration.send("Регистрация")
    replacement = RegistrationHarness(registration.url)
    try:
        assert await replacement.state() == RegistrationForm.main.state
        await replacement.send("TokyoDance")
        assert (await replacement.service.get_pending_for_user(123)).requested_main == "TokyoDance"
        assert await replacement.state() is None
    finally:
        await replacement.close()


async def test_registration_does_not_overwrite_existing_student_upload(registration):
    await registration.repository.bind("123", "TokyoDance")
    data = {"draft_token": "existing-crp", "nicknames": ["Twink"], "images": [{"telegram_file_id": "file"}]}
    await registration.dispatcher.storage.set_state(registration.key(), SubmissionForm.images)
    await registration.dispatcher.storage.set_data(registration.key(), data)
    await registration.send("Регистрация")
    assert await registration.state() == SubmissionForm.images.state
    assert await registration.dispatcher.storage.get_data(registration.key()) == data
    assert await registration.service.get_pending_for_user(123) is None


async def test_stale_approval_does_not_overwrite_manual_binding(registration):
    request = await registration.request()
    await registration.send("/bind 123 CorrectedMain", user_id=999)
    await registration.click(f"reg:approve:{request.id}")
    assert (await registration.repository.get_user(123)).main_character == "CorrectedMain"


async def test_admin_buttons_in_group_cannot_bind(registration):
    request = await registration.request()
    await registration.click(f"reg:approve:{request.id}", chat_type="supergroup")
    assert not (await registration.repository.get_user(123)).active


async def test_pending_directory_is_private_and_admin_only(registration):
    request = await registration.request()
    initial = len(registration.session.sent)
    await registration.send("/registrations", user_id=321)
    assert len(registration.session.sent) == initial
    await registration.send("/registrations", user_id=999, chat_type="supergroup")
    assert len(registration.session.sent) == initial
    await registration.click(f"reg:show:{request.id}", user_id=321)
    assert not any(isinstance(method, SendMessage) for method in registration.session.sent[initial:])
    await registration.send("/registrations", user_id=999)
    pages = [method for method in registration.session.sent[initial:] if isinstance(method, SendMessage)]
    assert len(pages) == 1
    assert "TokyoDance" in pages[0].text
    assert pages[0].reply_markup.inline_keyboard[0][0].callback_data == f"reg:show:{request.id}"
    await registration.click(f"reg:show:{request.id}")
    cards = [method for method in registration.session.sent[initial:]
             if isinstance(method, SendMessage) and method.text.startswith("Регистрация #")]
    assert len(cards) == 1
    assert "Telegram ID: 123" in cards[0].text
    assert any(button.callback_data == f"reg:approve:{request.id}"
               for method in cards if method.reply_markup
               for row in method.reply_markup.inline_keyboard for button in row)


async def test_interrupted_submission_reply_keeps_single_durable_request(registration):
    await registration.send("Регистрация")
    registration.session.fail_chat_once = 123
    await registration.send("TokyoDance")
    request = await registration.service.get_pending_for_user(123)
    assert request is not None
    await registration.send("Регистрация")
    assert (await registration.service.get_pending_for_user(123)).id == request.id
    assert len(await registration.service.list_pending()) == 1
    assert len(await registration.service.due_notifications()) == 1


@pytest.mark.parametrize("data", ["reg:approve:not-an-id", "reg:approve:999999", "reg:hack:1"])
async def test_invalid_or_missing_request_callback_cannot_bind(registration, data):
    request = await registration.request()
    await registration.click(data)
    assert (await registration.service.get_pending_for_user(123)).id == request.id
    assert not (await registration.repository.get_user(123)).active


async def test_registration_notifications_survive_restart_and_do_not_depend_on_agent_reports(registration):
    request = await registration.request()
    replacement = RegistrationHarness(registration.url)
    try:
        notifier = RegistrationNotifier(replacement.service, replacement.bot)
        await notifier.flush()
        cards = [method for method in replacement.session.sent if isinstance(method, SendMessage)]
        assert len(cards) == 1
        assert cards[0].chat_id == 999
        assert "Игрок Без тега" in cards[0].text
        assert "Telegram ID: 123" in cards[0].text
        assert "TokyoDance" in cards[0].text
        assert cards[0].reply_markup.inline_keyboard[0][0].callback_data == f"reg:approve:{request.id}"
        # Lost network responses can duplicate an admin card; both buttons still
        # identify one durable request and result in one player notification.
        await replacement.click(f"reg:approve:{request.id}")
        await replacement.click(f"reg:approve:{request.id}")
        await notifier.flush()
        notices = [method for method in replacement.session.sent
                   if isinstance(method, SendMessage) and method.chat_id == 123]
        assert len(notices) == 1
        assert "подтверждена" in notices[0].text and "TokyoDance" in notices[0].text
        assert keyboard_texts(notices[0]) == ["Мой DKP", "Внести учеников", "Мои окна", "Правила DKP", "Как получить DKP"]
        sent = len(replacement.session.sent)
        await notifier.flush()
        assert len(replacement.session.sent) == sent
    finally:
        await replacement.close()


async def test_transient_delivery_failure_retries_without_losing_request_or_reverting_approval(registration, monkeypatch):
    request = await registration.request()
    notifier = RegistrationNotifier(registration.service, registration.bot)
    registration.session.fail_chat_once = 999
    await notifier.flush()
    assert (await registration.service.get_pending_for_user(123)).id == request.id
    # Backoff keeps the same failed notification off the next immediate poll.
    assert await registration.service.due_notifications() == []
    future = datetime.now(UTC) + timedelta(minutes=2)
    monkeypatch.setattr("app.registration.service.utcnow", lambda: future)
    await notifier.flush()
    assert any(isinstance(method, SendMessage) and method.chat_id == 999 for method in registration.session.sent)
    await registration.click(f"reg:approve:{request.id}")
    registration.session.fail_chat_once = 123
    await notifier.flush()
    assert (await registration.repository.get_user(123)).main_character == "TokyoDance"
    assert (await registration.service.get_request(request.id)).status == "approved"
    assert await registration.service.due_notifications() == []
    future += timedelta(minutes=2)
    await notifier.flush()
    assert any(isinstance(method, SendMessage) and method.chat_id == 123 and "подтверждена" in method.text
               for method in registration.session.sent)


async def test_rejection_notification_explains_resubmission(registration):
    request = await registration.request()
    await registration.click(f"reg:reject:{request.id}")
    await RegistrationNotifier(registration.service, registration.bot).flush()
    notices = [method for method in registration.session.sent
               if isinstance(method, SendMessage) and method.chat_id == 123 and "отклонена" in method.text]
    assert len(notices) == 1
    assert "Регистрация" in notices[0].text
    assert keyboard_texts(notices[0]) == ["Регистрация"]
    assert not (await registration.repository.get_user(123)).active


@pytest.mark.parametrize("approve", [False, True])
async def test_delayed_decision_notification_menu_uses_current_binding(registration, approve):
    request = await registration.request()
    await registration.click(f"reg:{'approve' if approve else 'reject'}:{request.id}")
    # A notification can be delivered after a later manual binding decision.
    if approve:
        await registration.repository.unbind("123")
    else:
        await registration.repository.bind("123", "CorrectedMain")
    first = len(registration.session.sent)
    await RegistrationNotifier(registration.service, registration.bot).flush()
    notices = [method for method in registration.session.sent[first:]
               if isinstance(method, SendMessage) and method.chat_id == 123]
    if approve:
        assert notices == []
        return
    assert len(notices) == 1
    expected = ["Мой DKP", "Внести учеников", "Мои окна", "Правила DKP", "Как получить DKP"]
    assert keyboard_texts(notices[0]) == expected


async def test_pending_directory_paginates_without_losing_requests(registration):
    for number in range(17):
        user_id = 200 + number
        await registration.repository.observe_user(user_id, None)
        await registration.service.submit(user_id, f"Игрок {number}", f"Main{number}")
    await registration.send("/registrations", user_id=999)
    pages = [method for method in registration.session.sent if isinstance(method, SendMessage)]
    assert len(pages) == 1
    first_buttons = [button.callback_data for row in pages[0].reply_markup.inline_keyboard for button in row]
    first_ids = [data for data in first_buttons if data.startswith("reg:show:")]
    assert len(first_ids) == 15
    pagination = next(data for data in first_buttons if data.startswith("reg:list:"))
    await registration.click(pagination)
    pages = [method for method in registration.session.sent if isinstance(method, SendMessage)]
    assert len(pages) == 2
    second_buttons = [button.callback_data for row in pages[1].reply_markup.inline_keyboard for button in row]
    assert len(second_buttons) == 2
    assert all(data.startswith("reg:show:") for data in second_buttons)
    assert len(set(first_ids + second_buttons)) == 17
    await registration.click(second_buttons[0])
    cards = [method for method in registration.session.sent
             if isinstance(method, SendMessage) and method.text.startswith("Регистрация #")]
    assert len(cards) == 1
    request_id = second_buttons[0].rsplit(":", 1)[1]
    assert cards[0].reply_markup.inline_keyboard[0][0].callback_data == f"reg:approve:{request_id}"


async def test_rate_limit_pauses_all_registration_delivery_until_retry_after(registration, monkeypatch):
    await registration.request()
    await registration.repository.observe_user(456, None)
    await registration.service.submit(456, "Второй игрок", "OtherMain")
    notifier = RegistrationNotifier(registration.service, registration.bot)
    monotonic_now = 100.0
    wall_now = datetime.now(UTC)
    # Replace only the notifier's time reference, leaving asyncio's clock intact.
    monkeypatch.setattr("app.registration.notifications.time", SimpleNamespace(monotonic=lambda: monotonic_now))
    monkeypatch.setattr("app.registration.service.utcnow", lambda: wall_now + timedelta(seconds=monotonic_now - 100))
    registration.session.retry_after_once = 30
    attempts_before = len(registration.session.message_attempts)
    await notifier.flush()
    assert len(registration.session.message_attempts) == attempts_before + 1
    await notifier.flush()
    assert len(registration.session.message_attempts) == attempts_before + 1
    monotonic_now += 29
    await notifier.flush()
    assert len(registration.session.message_attempts) == attempts_before + 1
    monotonic_now += 1
    await notifier.flush()
    assert len(registration.session.message_attempts) == attempts_before + 3
    assert await registration.service.due_notifications() == []
    delivered_cards = [method for method in registration.session.sent
                       if isinstance(method, SendMessage) and method.chat_id == 999]
    assert len(delivered_cards) == 2


async def test_removed_admin_does_not_receive_queued_registration(registration):
    request = await registration.request()
    replacement_service = RegistrationService(registration.repository, [888])
    await RegistrationNotifier(replacement_service, registration.bot).flush()
    assert not any(isinstance(method, SendMessage) and method.chat_id == 999 for method in registration.session.sent)
    assert (await replacement_service.get_pending_for_user(123)).id == request.id
