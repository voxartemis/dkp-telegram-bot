"""Windows registration uses the real dispatcher/FSM with a fake Sheet boundary."""

import asyncio

import pytest
from aiogram import Dispatcher
from aiogram.exceptions import TelegramNetworkError
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.methods import SendMessage
from filelock import FileLock
from test_telegram import Harness, RecordingSession, SheetFixture, keyboard_texts

from app.db.models import Base
from app.integrations.sheets.models import SheetsUnavailable
from app.integrations.sheets.windows import WindowRegistrationResult
from app.modules.dkp.domain import normalize_nickname
from app.modules.dkp.handlers import SubmissionForm, build_group_router, build_router
from app.modules.dkp.service import DKPService
from app.modules.dkp.windows import WindowsForm, WindowsService, build_windows_router
from app.telegram.middleware import PrivateUserMiddleware


class WindowsSheets(SheetFixture):
    def __init__(self):
        super().__init__()
        self.windows = {"existingwindow": "TokyoDance", "takenwindow": "OtherMain"}
        self.calls = []
        self.fail_once = False

    async def register_windows(self, main, nicknames):
        self.calls.append((main, nicknames))
        if self.fail_once:
            self.fail_once = False
            raise SheetsUnavailable("Temporary test failure")
        result = WindowRegistrationResult([], [], {})
        for nickname in nicknames:
            key = normalize_nickname(nickname)
            owner = self.windows.get(key)
            if owner == main:
                result.already_registered.append(nickname)
            elif owner:
                result.conflicts[nickname] = owner
            else:
                self.windows[key] = main
                result.added.append(nickname)
        return result


class WindowsSession(RecordingSession):
    fail_windows_once = False

    async def make_request(self, bot, method, timeout=None):
        if (self.fail_windows_once and isinstance(method, SendMessage)
                and method.text.startswith("✅ Окна добавлены:")):
            self.fail_windows_once = False
            raise TelegramNetworkError(method=method, message="simulated lost response")
        return await super().make_request(bot, method, timeout)


class WindowsHarness(Harness):
    def __init__(self, url, data_dir, sheets=None):
        super().__init__(url, sheets=sheets or WindowsSheets(), session=WindowsSession())
        storage = self.dispatcher.storage
        self.dispatcher = Dispatcher(storage=storage, events_isolation=SimpleEventIsolation())
        self.dispatcher.message.outer_middleware(PrivateUserMiddleware(self.repository))
        dkp = DKPService(self.repository, self.sheets)
        self.windows_service = WindowsService(dkp, data_dir)
        self.dispatcher.include_router(build_group_router(dkp))
        self.dispatcher.include_router(build_windows_router(self.windows_service))
        self.dispatcher.include_router(build_router(dkp, self.settings))


@pytest.fixture
async def windows(tmp_path):
    value = WindowsHarness(f"sqlite+aiosqlite:///{tmp_path / 'windows.db'}", tmp_path)
    async with value.database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield value
    await value.close()


async def begin(windows, main="TokyoDance"):
    await windows.repository.bind("123", main)
    await windows.send("Добавить окна")


async def test_windows_require_registration_before_start(windows):
    await windows.send("Добавить окна")
    assert "не зарегистрированы" in windows.session.texts[-1]
    assert keyboard_texts(windows.session.sent[-1]) == ["Регистрация"]
    assert await windows.state() is None
    assert windows.sheets.calls == []


async def test_multiple_windows_are_directly_registered_with_normalized_dedup(windows):
    await begin(windows)
    assert await windows.state() == WindowsForm.nicknames.state
    await windows.send(" NewWindow, newwindow, , ExistingWindow, TakenWindow ")
    assert windows.sheets.calls == [("TokyoDance", ["NewWindow", "ExistingWindow", "TakenWindow"])]
    assert windows.sheets.windows["newwindow"] == "TokyoDance"
    assert windows.sheets.windows["takenwindow"] == "OtherMain"
    response = windows.session.sent[-1]
    assert "Окна добавлены: NewWindow" in response.text
    assert "Уже были добавлены: ExistingWindow" in response.text
    assert "TakenWindow → OtherMain" in response.text
    assert response.parse_mode is None
    assert "Добавить окна" in keyboard_texts(response)
    assert await windows.state() is None
    assert windows.sheets.period_reads == 0


async def test_window_registration_does_not_require_monthly_participation(windows):
    windows.sheets.unavailable_once = True
    await begin(windows, main="NextMonthMain")
    await windows.send("FutureWindow")
    assert windows.sheets.windows["futurewindow"] == "NextMonthMain"
    assert windows.sheets.unavailable_once
    assert windows.sheets.period_reads == 0


@pytest.mark.parametrize("text", ["Отмена", "/cancel"])
async def test_cancel_windows_keeps_sheet_untouched(windows, text):
    await begin(windows)
    await windows.send(text)
    assert await windows.state() is None
    assert windows.sheets.calls == []
    assert "Добавление окон отменено" in windows.session.texts[-1]


async def test_existing_submission_is_not_replaced_by_windows_form(windows):
    await windows.start_upload("Student")
    data = await windows.data()
    await windows.send("Добавить окна")
    assert await windows.state() == SubmissionForm.images.state
    assert await windows.data() == data
    assert windows.sheets.calls == []


@pytest.mark.parametrize("label", ["Правила DKP", "Как получить DKP", "Мой DKP", "Посмотреть DKP"])
async def test_info_and_balance_labels_do_not_become_windows(windows, label):
    await begin(windows)
    data = await windows.data()
    await windows.send(label)
    assert await windows.state() == WindowsForm.nicknames.state
    assert await windows.data() == data
    assert windows.sheets.calls == []
    assert windows.session.sent[-1].reply_markup is None


@pytest.mark.parametrize("change", ["unbind", "rebind"])
async def test_binding_change_during_windows_form_prevents_write(windows, change):
    await begin(windows)
    if change == "unbind":
        await windows.repository.unbind("123")
    else:
        await windows.repository.bind("123", "OtherMain")
    await windows.send("NewWindow")
    assert windows.sheets.calls == []
    assert await windows.state() == WindowsForm.nicknames.state


async def test_sheet_failure_preserves_form_for_retry(windows):
    await begin(windows)
    windows.sheets.fail_once = True
    await windows.send("NewWindow")
    assert await windows.state() == WindowsForm.nicknames.state
    assert "Черновик сохранён" in windows.session.texts[-1]
    await windows.send("NewWindow")
    assert await windows.state() is None
    assert windows.sheets.windows["newwindow"] == "TokyoDance"


async def test_response_failure_keeps_form_and_retry_does_not_duplicate_windows(windows):
    await begin(windows)
    windows.session.fail_windows_once = True
    await windows.send("NewWindow")
    assert await windows.state() == WindowsForm.nicknames.state
    await windows.send("NewWindow")
    assert "Уже были добавлены: NewWindow" in windows.session.texts[-1]
    assert await windows.state() is None
    assert list(windows.sheets.windows).count("newwindow") == 1


async def test_validation_is_about_windows_and_keeps_form(windows):
    await begin(windows)
    await windows.send(" , , ")
    assert "ник окна" in windows.session.texts[-1]
    assert "учени" not in windows.session.texts[-1]
    assert await windows.state() == WindowsForm.nicknames.state
    assert windows.sheets.calls == []


async def test_busy_file_lock_preserves_form_without_writing(windows, tmp_path):
    await begin(windows)
    lock = FileLock(str(tmp_path / "windows-sheet.lock"))
    with lock:
        await windows.send("NewWindow")
    assert "сейчас обновляется" in windows.session.texts[-1]
    assert windows.sheets.calls == []
    assert await windows.state() == WindowsForm.nicknames.state
    await windows.send("NewWindow")
    assert await windows.state() is None


async def test_cancellation_holds_file_lock_until_pending_write_finishes(windows, tmp_path):
    await windows.repository.bind("123", "TokyoDance")
    started, finish = asyncio.Event(), asyncio.Event()

    async def delayed_write(main, nicknames):
        started.set()
        await finish.wait()
        return WindowRegistrationResult(nicknames, [], {})

    windows.sheets.register_windows = delayed_write
    task = asyncio.create_task(windows.windows_service.add(123, "NewWindow", "TokyoDance"))
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)
    lock = FileLock(str(tmp_path / "windows-sheet.lock"))
    assert windows.windows_service._file_lock.is_locked
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    with lock.acquire(timeout=0):
        assert lock.is_locked
