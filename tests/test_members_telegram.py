"""Member controls through real Telegram routing and SQLite transactions."""

import pytest
from aiogram import Dispatcher
from aiogram.exceptions import TelegramNetworkError
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from test_registration_telegram import NoSheets, RegistrationHarness, RegistrationSession

from app.db.models import Base
from app.modules.dkp.handlers import SubmissionForm, build_router
from app.modules.dkp.service import DKPService
from app.registration.handlers import build_registration_router
from app.registration.members import MembersService, binding_token
from app.telegram.admin import build_admin_router
from app.telegram.members import build_members_router
from app.telegram.middleware import PrivateUserMiddleware


class MemberSession(RegistrationSession):
    fail_edit_once = False

    async def make_request(self, bot, method, timeout=None):
        if self.fail_edit_once and isinstance(method, EditMessageText):
            self.fail_edit_once = False
            raise TelegramNetworkError(method=method, message="simulated card edit failure")
        return await super().make_request(bot, method, timeout)


class MembersHarness(RegistrationHarness):
    def __init__(self, url):
        super().__init__(url)
        self.session = MemberSession()
        self.bot.session = self.session
        self.members = MembersService(self.repository, self.settings.telegram_admin_ids)
        storage = self.dispatcher.storage
        self.dispatcher = Dispatcher(storage=storage, events_isolation=SimpleEventIsolation())
        self.dispatcher.message.outer_middleware(
            PrivateUserMiddleware(self.repository, admin_ids=self.settings.telegram_admin_ids)
        )
        self.dispatcher.include_router(build_members_router(self.members))
        self.dispatcher.include_router(build_registration_router(self.service, self.settings))
        self.dispatcher.include_router(build_admin_router(self.repository, NoSheets(), self.settings))
        self.dispatcher.include_router(build_router(DKPService(self.repository, NoSheets()), self.settings))

    @property
    def view(self):
        return next(method for method in reversed(self.session.sent)
                    if isinstance(method, (SendMessage, EditMessageText)))

    @property
    def alert(self):
        return next(method for method in reversed(self.session.sent) if isinstance(method, AnswerCallbackQuery))


@pytest.fixture
async def members(tmp_path):
    value = MembersHarness(f"sqlite+aiosqlite:///{tmp_path / 'members.db'}")
    async with value.database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield value
    await value.close()


def button(view, text):
    return next(item.callback_data for row in view.reply_markup.inline_keyboard for item in row if item.text == text)


async def open_target(members):
    await members.repository.bind("123", "TokyoDance")
    await members.send("Участники", user_id=999)
    await members.click(button(members.view, "TokyoDance · 123"))
    return button(members.view, "Снять регистрацию")


async def test_list_card_confirmation_and_removal_require_no_typed_commands(members):
    ask = await open_target(members)
    assert "Участник: TokyoDance" in members.view.text
    assert "без username" in members.view.text
    assert "Telegram ID: 123" in members.view.text
    assert (await members.repository.get_user(123)).active
    await members.click(ask)
    assert "Снять регистрацию TokyoDance?" in members.view.text
    assert "История заявок и данные DKP сохранятся" in members.view.text
    confirm = button(members.view, "Да, снять")
    assert (await members.repository.get_user(123)).active
    await members.click(confirm)
    user = await members.repository.get_user(123)
    assert not user.active and user.main_character == "TokyoDance"
    assert "Регистрация: снята" in members.view.text
    assert members.alert.text == "Регистрация снята."
    assert {method.chat_id for method in members.session.sent if isinstance(method, SendMessage)} == {999}
    await members.click(confirm)
    assert members.alert.text == "Регистрация уже снята."


async def test_cancel_returns_to_card_without_removing(members):
    ask = await open_target(members)
    await members.click(ask)
    await members.click(button(members.view, "Отмена"))
    assert (await members.repository.get_user(123)).active
    assert "Регистрация: активна" in members.view.text
    assert button(members.view, "Снять регистрацию") == ask


async def test_list_is_paginated_and_does_not_include_inactive_users(members):
    for index in range(12):
        await members.repository.bind(str(1000 + index), f"Player{index:02}")
    await members.repository.bind("2000", "Inactive")
    await members.repository.unbind("2000")
    await members.send("Участники", user_id=999)
    first = members.view
    assert "Участники — 12" in first.text and "Страница 1 из 2" in first.text
    assert len(first.reply_markup.inline_keyboard) == 11
    await members.click(button(first, "Далее →"))
    second = members.view
    assert "Страница 2 из 2" in second.text
    assert len(second.reply_markup.inline_keyboard) == 3
    await members.click(button(second, "← Назад"))
    assert "Страница 1 из 2" in members.view.text
    assert all(len(item.callback_data.encode()) <= 64
               for method in members.session.sent if isinstance(method, (SendMessage, EditMessageText))
               for row in (method.reply_markup.inline_keyboard if method.reply_markup else []) for item in row)


async def test_username_is_shown_when_available_and_empty_list_is_useful(members):
    await members.send("Участники", user_id=999)
    assert "пока нет" in members.view.text
    await members.repository.observe_user(123, "player")
    await members.repository.bind("123", "TokyoDance")
    await members.send("Участники", user_id=999)
    await members.click(button(members.view, "TokyoDance · @player"))
    assert "Telegram: @player" in members.view.text


@pytest.mark.parametrize("chat_type,chat_id,user_id", [
    ("private", None, 123), ("group", None, 999), ("supergroup", None, 999), ("private", 888, 999),
])
async def test_unauthorized_or_forwarded_callbacks_cannot_remove(members, chat_type, chat_id, user_id):
    user = await members.repository.bind("123", "TokyoDance")
    data = f"members:confirm:123:{binding_token(user)}:0"
    await members.click(data, user_id=user_id, chat_type=chat_type, chat_id=chat_id)
    assert (await members.repository.get_user(123)).active
    assert members.alert.show_alert
    assert not any(isinstance(method, (SendMessage, EditMessageText)) for method in members.session.sent)


@pytest.mark.parametrize("data", [
    "members:list:-1", "members:list:1000000", "members:show:0:0", "members:confirm:123:bad:0",
    "members:confirm:123:" + "a" * 16 + ":0:extra", "members:delete:123:0",
])
async def test_malformed_callbacks_do_not_mutate(members, data):
    await members.repository.bind("123", "TokyoDance")
    await members.click(data)
    assert members.alert.text == "Некорректная кнопка."
    assert (await members.repository.get_user(123)).active


async def test_stale_confirmation_cannot_remove_new_binding(members):
    ask = await open_target(members)
    await members.click(ask)
    confirm = button(members.view, "Да, снять")
    await members.repository.bind("123", "OtherMain")
    await members.click(confirm)
    user = await members.repository.get_user(123)
    assert user.active and user.main_character == "OtherMain"
    assert members.alert.show_alert and "изменились" in members.alert.text
    await members.click(ask)
    assert members.alert.show_alert and "изменились" in members.alert.text


async def test_member_browsing_preserves_admin_draft_and_denies_typed_label_to_player(members):
    storage = members.dispatcher.storage
    await storage.set_state(members.key(999), SubmissionForm.nicknames)
    await storage.set_data(members.key(999), {"draft_token": "admin-draft"})
    await members.send("Участники", user_id=999)
    assert await storage.get_state(members.key(999)) == SubmissionForm.nicknames.state
    assert await storage.get_data(members.key(999)) == {"draft_token": "admin-draft"}
    await storage.set_state(members.key(123), SubmissionForm.nicknames)
    await storage.set_data(members.key(123), {"draft_token": "player-draft"})
    await members.send("Участники", user_id=123)
    assert "только администратору" in members.view.text
    assert await storage.get_state(members.key(123)) == SubmissionForm.nicknames.state
    assert await storage.get_data(members.key(123)) == {"draft_token": "player-draft"}


async def test_removal_clears_target_draft_and_restricts_next_start(members):
    ask = await open_target(members)
    storage = members.dispatcher.storage
    await storage.set_state(members.key(123), SubmissionForm.images)
    await storage.set_data(members.key(123), {"images": [{"telegram_file_id": "test"}]})
    await members.click(ask)
    await members.click(button(members.view, "Да, снять"))
    assert await storage.get_state(members.key(123)) is None
    assert await storage.get_data(members.key(123)) == {}
    await members.send("/start", user_id=123)
    assert [item.text for row in members.view.reply_markup.keyboard for item in row] == ["Регистрация"]


async def test_failed_card_edit_does_not_undo_removal_or_allow_second_mutation(members):
    ask = await open_target(members)
    await members.click(ask)
    confirm = button(members.view, "Да, снять")
    members.session.fail_edit_once = True
    await members.click(confirm)
    assert not (await members.repository.get_user(123)).active
    await members.click(confirm)
    assert members.alert.text == "Регистрация уже снята."


async def test_group_text_does_not_open_member_directory(members):
    await members.send("Участники", user_id=999, chat_type="supergroup")
    assert not members.session.sent


@pytest.mark.parametrize("user_id", [123, 999])
@pytest.mark.parametrize("bound", [False, True])
async def test_members_button_follows_admin_id_across_menu_refreshes(members, user_id, bound):
    if bound:
        await members.repository.bind(str(user_id), "TokyoDance")
    for text in ["/start", "Правила DKP" if bound else "Мой DKP"]:
        await members.send(text, user_id=user_id)
        labels = [item.text for row in members.view.reply_markup.keyboard for item in row]
        assert ("Участники" in labels) == (user_id == 999)
        if not bound and user_id == 123:
            assert labels == ["Регистрация"]
