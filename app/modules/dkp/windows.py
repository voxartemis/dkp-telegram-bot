"""Register a player's windows in the existing clan roster, without DKP writes."""

import asyncio
from contextlib import suppress
from pathlib import Path

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message
from filelock import FileLock, Timeout

from app.modules.dkp.domain import normalize_nickname, parse_nicknames
from app.telegram.menu import ACTIONS, cancel_menu, main_menu_for
from app.telegram.transport import text_chunks


class WindowsForm(StatesGroup):
    nicknames = State()


class WindowsService:
    def __init__(self, dkp_service, data_dir: Path):
        self.dkp = dkp_service
        self.repository = dkp_service.repository
        self._lock = asyncio.Lock()
        self._file_lock = FileLock(str(Path(data_dir) / "windows-sheet.lock"))

    async def add(self, telegram_id: int, text: str, expected_main: str):
        try:
            nicknames = parse_nicknames(text)
        except ValueError as exc:
            raise ValueError(str(exc).replace("ник ученика", "ник окна")
                             .replace("50 учеников", "50 окон")) from None
        async with self._lock:
            user = await self.dkp.registered_user(telegram_id)
            if normalize_nickname(user.main_character) != normalize_nickname(expected_main):
                raise ValueError("Привязка изменилась. Отмените добавление окон и начните заново.")
            try:
                self._file_lock.acquire(timeout=0)
            except Timeout:
                raise ValueError("Список окон сейчас обновляется. Повторите отправку ников чуть позже.") from None
            try:
                # Do not release the interprocess lock while a cancelled HTTP
                # write may still be running in the transport's background thread.
                operation = asyncio.create_task(self.dkp.sheets.register_windows(user.main_character, nicknames))
                try:
                    return await asyncio.shield(operation)
                except asyncio.CancelledError:
                    with suppress(Exception):
                        await operation
                    raise
            finally:
                self._file_lock.release()


def format_windows_result(result) -> str:
    lines = []
    if result.added:
        lines.append("✅ Окна добавлены: " + ", ".join(result.added))
    if result.already_registered:
        lines.append("Уже были добавлены: " + ", ".join(result.already_registered))
    if result.conflicts:
        lines.append("⚠️ Не добавлены — уже указаны в таблице за другой основой или являются основой:")
        lines.extend(f"{nickname} → {owner}" for nickname, owner in result.conflicts.items())
        lines.append("Если привязка неверна, обратитесь к КЛ.")
    return "\n\n".join(lines) or "Новых окон для добавления нет."


def build_windows_router(service: WindowsService, *, admin_ids=()) -> Router:
    router = Router(name="dkp_windows")
    router.message.filter(F.chat.type == "private")
    reserved = {action.text for action in ACTIONS} | {"Посмотреть DKP", "Готово", "Отмена"}

    @router.message(F.text == "Добавить окна")
    async def begin(message: Message, state: FSMContext):
        user = await service.dkp.registered_user(message.from_user.id)
        if await state.get_state():
            await message.answer("У вас есть незавершённая заявка. Завершите её или нажмите «Отмена».")
            return
        await state.set_data({"main_character": user.main_character})
        await state.set_state(WindowsForm.nicknames)
        await message.answer(
            "Напишите ники своих окон через запятую. Можно добавить несколько сразу.\n"
            "Они будут сразу записаны в таблицу за вашей основой. Уже добавленные ники будут пропущены.",
            reply_markup=cancel_menu(),
        )

    @router.message(WindowsForm.nicknames, Command("cancel"))
    @router.message(WindowsForm.nicknames, F.text == "Отмена")
    async def cancel(message: Message, state: FSMContext):
        await state.clear()
        await message.answer("Добавление окон отменено.",
                             reply_markup=await main_menu_for(service.repository, message.from_user.id, admin_ids=admin_ids))

    @router.message(WindowsForm.nicknames, F.text, ~F.text.startswith("/"), ~F.text.in_(reserved))
    async def receive_nicknames(message: Message, state: FSMContext):
        data = await state.get_data()
        result = await service.add(message.from_user.id, message.text, data["main_character"])
        chunks = list(text_chunks(format_windows_result(result)))
        for index, chunk in enumerate(chunks):
            markup = (await main_menu_for(service.repository, message.from_user.id, admin_ids=admin_ids)
                      if index == len(chunks) - 1 else None)
            await message.answer(chunk, parse_mode=None, reply_markup=markup)
        # Retries after an undelivered response re-read the Sheet and skip
        # already present windows instead of adding them twice.
        await state.clear()

    @router.message(WindowsForm.nicknames, F.text == "Готово")
    @router.message(WindowsForm.nicknames, ~F.text)
    async def expect_nicknames(message: Message):
        await message.answer("Напишите ники окон текстом через запятую или нажмите «Отмена».",
                             reply_markup=cancel_menu())

    return router
