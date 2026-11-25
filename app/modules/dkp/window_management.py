"""Private, owner-scoped window listing and confirmed removal."""

import hmac
import logging
import re
from secrets import token_hex

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.db.repository import RepositoryError
from app.integrations.sheets import SheetsError
from app.modules.dkp.domain import normalize_nickname
from app.modules.dkp.windows import WindowsForm, WindowsService
from app.telegram.menu import cancel_menu, main_menu_for

logger = logging.getLogger(__name__)

PAGE_SIZE = 8
_STALE = "Список устарел. Откройте «Мои окна» заново."
_BUSY = "У вас есть незавершённая заявка. Завершите её или нажмите «Отмена»."
_RETRY = "Не удалось завершить действие. Обновите список окон перед повторной попыткой."


async def answer_callback(query: CallbackQuery, text: str = "", *, alert: bool = False) -> None:
    try:
        await query.answer(text[:200], show_alert=alert)
    except TelegramAPIError as exc:
        logger.warning("Window callback answer failed: %s user_id=%s", type(exc).__name__, query.from_user.id)


def _matches_token(actual, expected: str) -> bool:
    return isinstance(actual, str) and actual.isascii() and hmac.compare_digest(actual, expected)


def _short_label(nickname: str) -> str:
    return nickname if len(nickname) <= 28 else nickname[:27] + "…"


def format_window_list(main: str, windows: list[str], page: int, token: str):
    pages = max(1, (len(windows) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    start = page * PAGE_SIZE
    visible = windows[start:start + PAGE_SIZE]
    text = f"Мои окна — {main}\n\n"
    rows = []
    if visible:
        text += "\n".join(f"{index + 1}. {nickname}" for index, nickname in enumerate(visible, start))
        text += f"\n\nВсего: {len(windows)} · Страница {page + 1} из {pages}"
        text += "\nЧтобы удалить окно, нажмите кнопку с его ником."
        rows.extend([InlineKeyboardButton(text=f"🗑 {_short_label(nickname)}",
                                         callback_data=f"windows:ask:{token}:{index}")]
                    for index, nickname in enumerate(visible, start))
    else:
        text += "У вас пока нет добавленных окон."
    navigation = []
    if page:
        navigation.append(InlineKeyboardButton(text="← Назад", callback_data=f"windows:list:{page - 1}"))
    if page + 1 < pages:
        navigation.append(InlineKeyboardButton(text="Далее →", callback_data=f"windows:list:{page + 1}"))
    if navigation:
        rows.append(navigation)
    rows.append([InlineKeyboardButton(text="Добавить окна", callback_data="windows:add"),
                 InlineKeyboardButton(text="Обновить", callback_data=f"windows:list:{page}")])
    rows.append([InlineKeyboardButton(text="В меню", callback_data="windows:menu")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows), page


def build_window_management_router(service: WindowsService, *, admin_ids=()) -> Router:
    router = Router(name="dkp_window_management")
    router.message.filter(F.chat.type == "private")

    async def render(message: Message, state: FSMContext, telegram_id: int, page: int = 0, *, edit=False):
        user, result = await service.list_owned(telegram_id)
        token = token_hex(8)
        windows = list(result.windows)
        text, keyboard, page = format_window_list(user.main_character, windows, page, token)
        await state.update_data(_windows_view={
            "token": token, "main_character": user.main_character,
            "binding_token": service.binding_token(user), "revision": result.revision,
            "windows": windows, "page": page,
        }, _windows_remove=None)
        if edit:
            await message.edit_text(text, reply_markup=keyboard, parse_mode=None)
        else:
            await message.answer(text, reply_markup=keyboard, parse_mode=None)

    @router.message(F.text == "Мои окна")
    async def show(message: Message, state: FSMContext):
        if not message.from_user or message.from_user.is_bot or message.sender_chat:
            return
        # The common message middleware handles integration errors and registration.
        await render(message, state, message.from_user.id)

    @router.callback_query(F.data.startswith("windows:"))
    async def callback(query: CallbackQuery, state: FSMContext):
        if (query.from_user.is_bot or not isinstance(query.message, Message)
                or query.message.chat.type != "private" or query.message.chat.id != query.from_user.id):
            await answer_callback(query, "Откройте «Мои окна» в личном чате с ботом.", alert=True)
            return
        data = query.data or ""
        try:
            if data == "windows:add":
                user = await service.dkp.registered_user(query.from_user.id)
                if await state.get_state():
                    await answer_callback(query, _BUSY, alert=True)
                    return
                await state.set_data({"main_character": user.main_character})
                await state.set_state(WindowsForm.nicknames)
                await answer_callback(query)
                await query.message.answer(
                    "Напишите ники своих окон через запятую. Можно добавить несколько сразу.\n"
                    "Они будут сразу записаны в таблицу за вашей основой. Уже добавленные ники будут пропущены.",
                    reply_markup=cancel_menu(), parse_mode=None,
                )
                return
            if data == "windows:menu":
                await state.update_data(_windows_view=None, _windows_remove=None)
                await answer_callback(query)
                await query.message.edit_text("Список окон закрыт.", reply_markup=None, parse_mode=None)
                if not await state.get_state():
                    await query.message.answer(
                        "Выберите действие.", parse_mode=None,
                        reply_markup=await main_menu_for(service.repository, query.from_user.id, admin_ids=admin_ids),
                    )
                return
            if match := re.fullmatch(r"windows:list:(\d{1,6})", data):
                # Cancel/refresh withdraws the previous confirmation even when
                # the following Sheet read fails and the old buttons remain.
                await state.update_data(_windows_remove=None, _windows_view=None)
                await render(query.message, state, query.from_user.id, int(match[1]), edit=True)
                await answer_callback(query)
                return
            if match := re.fullmatch(r"windows:ask:([0-9a-f]{16}):(\d{1,6})", data):
                stored = (await state.get_data()).get("_windows_view")
                if not isinstance(stored, dict) or not _matches_token(stored.get("token"), match[1]):
                    await answer_callback(query, _STALE, alert=True)
                    return
                index = int(match[2])
                if index >= len(stored["windows"]):
                    await answer_callback(query, _STALE, alert=True)
                    return
                user = await service.dkp.registered_user(query.from_user.id)
                if (normalize_nickname(user.main_character) != normalize_nickname(stored["main_character"])
                        or not _matches_token(stored.get("binding_token"), service.binding_token(user))):
                    await answer_callback(query, _STALE, alert=True)
                    return
                nickname = stored["windows"][index]
                intent_token = token_hex(8)
                await state.update_data(_windows_remove={
                    "token": intent_token, "nickname": nickname, "main_character": stored["main_character"],
                    "binding_token": stored["binding_token"], "revision": stored["revision"], "page": stored["page"],
                })
                keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="Удалить", callback_data=f"windows:confirm:{intent_token}"),
                    InlineKeyboardButton(text="Отмена", callback_data=f"windows:list:{stored['page']}"),
                ]])
                await query.message.edit_text(f"Удалить окно {nickname}?", reply_markup=keyboard, parse_mode=None)
                await answer_callback(query)
                return
            if match := re.fullmatch(r"windows:confirm:([0-9a-f]{16})", data):
                stored = (await state.get_data()).get("_windows_remove")
                if not isinstance(stored, dict) or not _matches_token(stored.get("token"), match[1]):
                    await answer_callback(query, _STALE, alert=True)
                    return
                # Consume before the write. Event isolation serializes callbacks for
                # this user; even an ambiguous API failure requires a fresh list.
                await state.update_data(_windows_remove=None, _windows_view=None)
                removed = await service.remove_owned(
                    query.from_user.id, stored["nickname"], expected_main=stored["main_character"],
                    expected_binding_token=stored["binding_token"], expected_revision=stored["revision"],
                )
                await answer_callback(query, "Окно удалено." if removed else "Окно уже отсутствует в списке.")
                try:
                    await render(query.message, state, query.from_user.id, stored["page"], edit=True)
                except Exception as exc:
                    # Removal is committed even if the following read/edit failed.
                    logger.warning("Window list refresh after removal failed: %s user_id=%s",
                                   type(exc).__name__, query.from_user.id)
                    try:
                        await query.message.answer(
                            "Окно удалено или уже отсутствует. Не удалось обновить список — "
                            "откройте «Мои окна» заново.", parse_mode=None,
                        )
                    except TelegramAPIError:
                        pass
                return
            await answer_callback(query, _STALE, alert=True)
        except (RepositoryError, ValueError) as exc:
            await answer_callback(query, str(exc), alert=True)
        except SheetsError:
            logger.warning("Windows Sheets operation unavailable; user_id=%s", query.from_user.id)
            await answer_callback(query, "Google Sheet сейчас недоступна. Обновите список окон позже.", alert=True)
        except TelegramAPIError as exc:
            logger.warning("Windows Telegram operation failed: %s user_id=%s", type(exc).__name__, query.from_user.id)
            await answer_callback(query, _RETRY, alert=True)
        except Exception as exc:
            logger.error("Windows operation failed: %s user_id=%s", type(exc).__name__, query.from_user.id)
            await answer_callback(query, _RETRY, alert=True)

    return router
