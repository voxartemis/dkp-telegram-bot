"""Player window management through Telegram routing and persistent SQLite FSM."""

import hashlib
import json
from datetime import UTC, datetime

import pytest
from aiogram import Dispatcher
from aiogram.exceptions import TelegramNetworkError
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from test_registration_telegram import RegistrationSession
from test_telegram import Harness, SheetFixture, keyboard_texts

from app.db.models import Base
from app.integrations.sheets.models import SheetsUnavailable
from app.integrations.sheets.windows import WindowList, WindowRegistrationResult
from app.modules.dkp.domain import normalize_nickname
from app.modules.dkp.handlers import SubmissionForm, build_group_router, build_router
from app.modules.dkp.service import DKPService
from app.modules.dkp.window_management import build_window_management_router
from app.modules.dkp.windows import WindowsForm, WindowsService, build_windows_router
from app.telegram.middleware import PrivateUserMiddleware


class ManagementSheets(SheetFixture):
    def __init__(self):
        super().__init__()
        self.windows = {"TokyoDance": ["WindowOne", "WindowTwo"], "OtherMain": ["PrivateWindow"]}
        self.reads = []
        self.removals = []
        self.additions = []
        self.fail_read = False
        self.fail_remove = False

    async def get_windows(self, main):
        self.reads.append(main)
        if self.fail_read:
            raise SheetsUnavailable("simulated windows read failure")
        names = list(self.windows.get(main, []))
        revision = hashlib.sha256(json.dumps([main, names]).encode()).hexdigest()
        return WindowList(main, names, revision)

    async def remove_window(self, main, nickname, expected_revision):
        self.removals.append((main, nickname, expected_revision))
        if self.fail_remove:
            raise SheetsUnavailable("simulated windows write failure")
        current = await self.get_windows(main)
        if not any(normalize_nickname(name) == normalize_nickname(nickname) for name in current.windows):
            return False
        if expected_revision != current.revision:
            raise ValueError("Список окон изменился. Откройте «Мои окна» заново.")
        self.windows[main] = [name for name in current.windows
                              if normalize_nickname(name) != normalize_nickname(nickname)]
        return True

    async def register_windows(self, main, nicknames):
        self.additions.append((main, nicknames))
        result = WindowRegistrationResult([], [], {})
        for name in nicknames:
            owner = next((owner for owner, windows in self.windows.items()
                          if any(normalize_nickname(window) == normalize_nickname(name) for window in windows)), None)
            if owner == main:
                result.already_registered.append(name)
            elif owner:
                result.conflicts[name] = owner
            else:
                self.windows.setdefault(main, []).append(name)
                result.added.append(name)
        return result


class ManagementSession(RegistrationSession):
    fail_edit = False

    async def make_request(self, bot, method, timeout=None):
        if self.fail_edit and isinstance(method, EditMessageText):
            raise TelegramNetworkError(method=method, message="simulated edit failure")
        return await super().make_request(bot, method, timeout)


class ManagementHarness(Harness):
    def __init__(self, url, data_dir):
        super().__init__(url, sheets=ManagementSheets(), session=ManagementSession())
        storage = self.dispatcher.storage
        self.dispatcher = Dispatcher(storage=storage, events_isolation=SimpleEventIsolation())
        self.dispatcher.message.outer_middleware(PrivateUserMiddleware(self.repository))
        dkp = DKPService(self.repository, self.sheets)
        self.windows_service = WindowsService(dkp, data_dir)
        self.dispatcher.include_router(build_group_router(dkp))
        self.dispatcher.include_router(build_window_management_router(self.windows_service))
        self.dispatcher.include_router(build_windows_router(self.windows_service))
        self.dispatcher.include_router(build_router(dkp, self.settings))

    async def click(self, data, *, user_id=123, chat_type="private", chat_id=None, is_bot=False):
        self.update_id += 1
        callback = CallbackQuery(
            id=f"callback-{self.update_id}", chat_instance="windows-chat", data=data,
            from_user=User(id=user_id, is_bot=is_bot, first_name="Игрок"),
            message=Message(
                message_id=500, date=datetime.now(UTC),
                chat=Chat(id=chat_id if chat_id is not None else
                          (user_id if chat_type == "private" else -100123), type=chat_type),
                from_user=User(id=self.bot.id, is_bot=True, first_name="BlackWood"), text="Мои окна",
            ),
        )
        return await self.dispatcher.feed_update(self.bot, Update(update_id=self.update_id, callback_query=callback))

    @property
    def view(self):
        return next(method for method in reversed(self.session.sent)
                    if isinstance(method, (SendMessage, EditMessageText)))

    @property
    def alert(self):
        return next(method for method in reversed(self.session.sent) if isinstance(method, AnswerCallbackQuery))


@pytest.fixture
async def windows(tmp_path):
    harness = ManagementHarness(f"sqlite+aiosqlite:///{tmp_path / 'windows.db'}", tmp_path)
    async with harness.database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield harness
    await harness.close()


def buttons(view):
    return [item for row in view.reply_markup.inline_keyboard for item in row]


def button(view, label):
    return next(item.callback_data for item in buttons(view) if label in item.text)


async def open_windows(windows, *, main="TokyoDance"):
    await windows.repository.bind("123", main)
    await windows.send("Мои окна")
    return windows.view


async def ask_delete(windows, nickname="WindowOne"):
    await open_windows(windows)
    await windows.click(button(windows.view, nickname))
    return button(windows.view, "Удалить")


async def test_list_reads_only_bound_owner_and_does_not_check_current_eligibility(windows):
    await open_windows(windows)
    assert "TokyoDance" in windows.view.text
    assert "WindowOne" in windows.view.text and "WindowTwo" in windows.view.text
    assert "PrivateWindow" not in windows.view.text
    assert windows.sheets.reads == ["TokyoDance"]
    assert windows.sheets.period_reads == 0
    assert windows.view.parse_mode is None
    assert await windows.state() is None


async def test_list_and_add_work_for_bound_owner_absent_from_current_period(windows):
    await open_windows(windows, main="FutureMain")
    assert "FutureMain" in windows.view.text
    await windows.click(button(windows.view, "Добавить окна"))
    assert await windows.state() == WindowsForm.nicknames.state
    await windows.send("NewWindow")
    assert windows.sheets.windows["FutureMain"] == ["NewWindow"]
    assert windows.sheets.period_reads == 0
    assert "Мои окна" in keyboard_texts(windows.view)


async def test_unregistered_player_gets_registration_only(windows):
    await windows.send("Мои окна")
    assert "не зарегистрированы" in windows.view.text
    assert keyboard_texts(windows.view) == ["Регистрация"]
    assert not windows.sheets.reads


@pytest.mark.parametrize("chat_type", ["group", "supergroup"])
async def test_menu_label_in_groups_does_not_expose_windows(windows, chat_type):
    await windows.repository.bind("123", "TokyoDance")
    await windows.send("Мои окна", chat_type=chat_type)
    assert windows.session.sent == []
    assert windows.sheets.reads == []


async def test_delete_one_then_last_retains_owner_and_other_players(windows):
    confirm = await ask_delete(windows)
    assert windows.sheets.windows["TokyoDance"] == ["WindowOne", "WindowTwo"]
    await windows.click(confirm)
    assert windows.sheets.windows["TokyoDance"] == ["WindowTwo"]
    await windows.click(button(windows.view, "WindowTwo"))
    await windows.click(button(windows.view, "Удалить"))
    assert windows.sheets.windows["TokyoDance"] == []
    assert windows.sheets.windows["OtherMain"] == ["PrivateWindow"]
    assert button(windows.view, "Добавить окна")
    assert len(windows.sheets.removals) == 2


async def test_cancel_does_not_write_and_invalidates_confirmation(windows):
    confirm = await ask_delete(windows)
    await windows.click(button(windows.view, "Отмена"))
    assert "WindowOne" in windows.view.text
    await windows.click(confirm)
    assert windows.sheets.windows["TokyoDance"] == ["WindowOne", "WindowTwo"]
    assert windows.sheets.removals == []


async def test_cancel_invalidates_confirmation_even_when_sheet_refresh_fails(windows):
    confirm = await ask_delete(windows)
    cancel = button(windows.view, "Отмена")
    windows.sheets.fail_read = True
    await windows.click(cancel)
    windows.sheets.fail_read = False
    await windows.click(confirm)
    assert windows.sheets.removals == []
    assert windows.sheets.windows["TokyoDance"] == ["WindowOne", "WindowTwo"]


async def test_confirmation_is_consumed_before_write_and_cannot_delete_readded_window(windows):
    confirm = await ask_delete(windows)
    await windows.click(confirm)
    await windows.click(confirm)
    windows.sheets.windows["TokyoDance"].append("WindowOne")
    await windows.click(confirm)
    assert windows.sheets.windows["TokyoDance"] == ["WindowTwo", "WindowOne"]
    assert len(windows.sheets.removals) == 1


async def test_failed_telegram_refresh_after_delete_does_not_repeat_mutation(windows):
    confirm = await ask_delete(windows)
    windows.session.fail_edit = True
    await windows.click(confirm)
    assert windows.sheets.windows["TokyoDance"] == ["WindowTwo"]
    assert "откройте «Мои окна» заново" in windows.view.text
    await windows.click(confirm)
    assert len(windows.sheets.removals) == 1


async def test_refresh_invalidates_old_delete_buttons(windows):
    await open_windows(windows)
    old_ask = button(windows.view, "WindowOne")
    await windows.click(button(windows.view, "Обновить"))
    await windows.click(old_ask)
    assert windows.alert.show_alert
    assert windows.sheets.removals == []
    assert not (await windows.data()).get("_windows_remove")


@pytest.mark.parametrize("data", [
    "windows:ask:bad:0", "windows:ask:" + "a" * 16 + ":-1",
    "windows:confirm:bad", "windows:list:-1", "windows:list:1000000", "windows:remove:WindowOne",
])
async def test_malformed_callbacks_do_not_mutate(windows, data):
    await open_windows(windows)
    await windows.click(data)
    assert windows.alert.show_alert
    assert windows.sheets.removals == []


@pytest.mark.parametrize("action", ["ask", "confirm", "list", "add"])
async def test_unbound_player_cannot_reuse_previously_shown_actions(windows, action):
    await open_windows(windows)
    data = {"ask": button(windows.view, "WindowOne"), "list": button(windows.view, "Обновить"),
            "add": button(windows.view, "Добавить окна")}
    if action == "confirm":
        await windows.click(data["ask"])
        data["confirm"] = button(windows.view, "Удалить")
    await windows.repository.unbind("123")
    await windows.click(data[action])
    assert windows.alert.show_alert
    assert windows.sheets.removals == []
    assert await windows.state() is None


@pytest.mark.parametrize("change", ["unbind", "rebind", "rebind_same_main"])
async def test_binding_changes_after_confirmation_prevent_deletion(windows, change):
    confirm = await ask_delete(windows)
    if change == "unbind":
        await windows.repository.unbind("123")
    else:
        await windows.repository.bind("123", "OtherMain" if change == "rebind" else "TokyoDance")
    await windows.click(confirm)
    assert windows.sheets.windows["TokyoDance"] == ["WindowOne", "WindowTwo"]
    assert windows.sheets.removals == []
    assert windows.alert.show_alert


@pytest.mark.parametrize("context", [
    {"user_id": 456}, {"user_id": 456, "chat_id": 123}, {"chat_type": "group"},
    {"chat_type": "supergroup"}, {"chat_id": 456}, {"is_bot": True},
])
async def test_foreign_group_or_bot_callback_cannot_remove(windows, context):
    confirm = await ask_delete(windows)
    await windows.repository.bind("456", "OtherMain")
    await windows.click(confirm, **context)
    assert windows.sheets.windows["TokyoDance"] == ["WindowOne", "WindowTwo"]
    assert windows.sheets.windows["OtherMain"] == ["PrivateWindow"]
    assert windows.sheets.removals == []
    assert windows.alert.show_alert


async def test_concurrent_sheet_edit_requires_new_confirmation(windows):
    confirm = await ask_delete(windows)
    windows.sheets.windows["TokyoDance"].append("AddedElsewhere")
    await windows.click(confirm)
    assert windows.sheets.windows["TokyoDance"] == ["WindowOne", "WindowTwo", "AddedElsewhere"]
    assert windows.alert.show_alert
    await windows.click(confirm)
    assert len(windows.sheets.removals) == 1


@pytest.mark.parametrize("state", [SubmissionForm.nicknames, SubmissionForm.images, WindowsForm.nicknames])
async def test_browsing_and_deletion_preserve_active_draft_and_add_is_blocked(windows, state):
    await windows.repository.bind("123", "TokyoDance")
    draft = {"draft_token": "keep-me", "main_character": "TokyoDance", "nicknames": ["StudentOne"]}
    await windows.dispatcher.storage.set_state(windows.key(), state)
    await windows.dispatcher.storage.set_data(windows.key(), draft)
    await windows.send("Мои окна")
    await windows.click(button(windows.view, "Добавить окна"))
    assert await windows.state() == state.state
    data = await windows.data()
    assert all(data[key] == value for key, value in draft.items())
    await windows.click(button(windows.view, "WindowOne"))
    await windows.click(button(windows.view, "Удалить"))
    assert windows.sheets.windows["TokyoDance"] == ["WindowTwo"]
    assert await windows.state() == state.state
    data = await windows.data()
    assert all(data[key] == value for key, value in draft.items())


async def test_read_outage_preserves_draft(windows):
    await windows.repository.bind("123", "TokyoDance")
    await windows.dispatcher.storage.set_state(windows.key(), SubmissionForm.images)
    await windows.dispatcher.storage.set_data(windows.key(), {"draft_token": "keep-me"})
    windows.sheets.fail_read = True
    await windows.send("Мои окна")
    assert await windows.state() == SubmissionForm.images.state
    assert (await windows.data())["draft_token"] == "keep-me"
    assert windows.sheets.removals == []
    assert "позже" in windows.view.text or "недоступ" in windows.view.text


async def test_write_outage_preserves_draft_but_consumes_confirmation(windows):
    await windows.repository.bind("123", "TokyoDance")
    await windows.dispatcher.storage.set_state(windows.key(), SubmissionForm.images)
    await windows.dispatcher.storage.set_data(windows.key(), {"draft_token": "keep-me"})
    await windows.send("Мои окна")
    await windows.click(button(windows.view, "WindowOne"))
    confirm = button(windows.view, "Удалить")
    windows.sheets.fail_remove = True
    await windows.click(confirm)
    assert windows.alert.show_alert
    assert await windows.state() == SubmissionForm.images.state
    assert (await windows.data())["draft_token"] == "keep-me"
    windows.sheets.fail_remove = False
    await windows.click(confirm)
    assert len(windows.sheets.removals) == 1
    assert windows.sheets.windows["TokyoDance"] == ["WindowOne", "WindowTwo"]


async def test_pagination_refresh_and_unicode_use_short_callback_ids(windows):
    names = [f"Окно{index:02}🪟" for index in range(19)]
    windows.sheets.windows["TokyoDance"] = names.copy()
    await open_windows(windows)
    first = windows.view
    assert all(name in first.text for name in names[:8])
    assert all(name not in first.text for name in names[8:])
    await windows.click(button(first, "Далее"))
    second = windows.view
    assert all(name in second.text for name in names[8:16])
    await windows.click(button(second, "Далее"))
    assert all(name in windows.view.text for name in names[16:])
    await windows.click(button(windows.view, "Назад"))
    windows.sheets.windows["TokyoDance"].append("НовоеОкно")
    await windows.click(button(windows.view, "Обновить"))
    assert any(item.text.startswith("🗑") for item in buttons(windows.view))
    for view in (method for method in windows.session.sent if isinstance(method, (SendMessage, EditMessageText))):
        for item in buttons(view):
            assert len(item.callback_data.encode("utf-8")) <= 64
            assert not any(name in item.callback_data for name in names)


async def test_legacy_add_label_still_starts_add_form(windows):
    await windows.repository.bind("123", "TokyoDance")
    await windows.send("Добавить окна")
    assert await windows.state() == WindowsForm.nicknames.state
    await windows.send("LegacyWindow")
    assert windows.sheets.additions == [("TokyoDance", ["LegacyWindow"])]
    assert "Мои окна" in keyboard_texts(windows.view)
