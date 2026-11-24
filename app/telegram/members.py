"""Administrator-only member browsing and explicit registration removal."""

import logging
import re

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.db.repository import RepositoryError
from app.registration.members import binding_token
from app.telegram.menu import main_menu_for

logger = logging.getLogger(__name__)


def member_card(user) -> str:
    username = f"@{user.telegram_username}" if user.telegram_username else "без username"
    status = "активна" if user.active and user.main_character else "снята"
    return (f"Участник: {user.main_character or 'основа не указана'}\n"
            f"Telegram: {username}\nTelegram ID: {user.telegram_user_id}\nРегистрация: {status}")


def member_buttons(user, page: int) -> InlineKeyboardMarkup:
    rows = []
    if user.active and user.main_character:
        rows.append([InlineKeyboardButton(
            text="Снять регистрацию",
            callback_data=f"members:ask:{user.telegram_user_id}:{binding_token(user)}:{page}",
        )])
    rows.append([InlineKeyboardButton(text="К списку участников", callback_data=f"members:list:{page}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_members_router(service) -> Router:
    router = Router(name="members")
    admins = service.admin_ids

    async def render_list(message: Message, admin_id: int, page: int = 0, *, edit: bool = False):
        result = await service.list_members(admin_id, page=page)
        text = (f"Участники — {result.total}\n"
                f"Страница {result.page + 1} из {result.pages}\n\nВыберите участника.")
        rows = []
        for user in result.members:
            identity = f"@{user.telegram_username}" if user.telegram_username else str(user.telegram_user_id)
            label = f"{user.main_character[:40]} · {identity[:24]}"
            rows.append([InlineKeyboardButton(
                text=label, callback_data=f"members:show:{user.telegram_user_id}:{result.page}",
            )])
        navigation = []
        if result.page:
            navigation.append(InlineKeyboardButton(text="← Назад", callback_data=f"members:list:{result.page - 1}"))
        if result.page + 1 < result.pages:
            navigation.append(InlineKeyboardButton(text="Далее →", callback_data=f"members:list:{result.page + 1}"))
        if navigation:
            rows.append(navigation)
        if not result.members:
            text = "Зарегистрированных участников пока нет."
        markup = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
        if edit:
            await message.edit_text(text, parse_mode=None, reply_markup=markup)
        else:
            await message.answer(text, parse_mode=None, reply_markup=markup)

    async def answer_callback(query: CallbackQuery, text: str, *, alert: bool = False):
        try:
            await query.answer(text[:200], show_alert=alert)
        except TelegramAPIError as exc:
            logger.warning("Members callback answer failed: %s", type(exc).__name__)

    @router.message(F.chat.type == "private", F.text == "Участники")
    async def participants(message: Message):
        # Also consume an unauthorized typed label so a nickname FSM cannot
        # accidentally interpret this menu action as a character name.
        if message.from_user.is_bot or message.from_user.id not in admins:
            await message.answer("Раздел «Участники» доступен только администратору.", parse_mode=None)
            return
        await render_list(message, message.from_user.id)

    @router.callback_query(F.data.startswith("members:"))
    async def callback(query: CallbackQuery):
        if (query.from_user.is_bot or query.from_user.id not in admins
                or not isinstance(query.message, Message) or query.message.chat.type != "private"
                or query.message.chat.id != query.from_user.id):
            await answer_callback(query, "Доступно только администратору в личном чате с ботом.", alert=True)
            return
        data = query.data or ""
        listing = re.fullmatch(r"members:list:([0-9]{1,6})", data)
        showing = re.fullmatch(r"members:show:([1-9][0-9]{0,18}):([0-9]{1,6})", data)
        removal = re.fullmatch(r"members:(ask|confirm):([1-9][0-9]{0,18}):([0-9a-f]{16}):([0-9]{1,6})", data)
        if not any((listing, showing, removal)):
            await answer_callback(query, "Некорректная кнопка.", alert=True)
            return
        try:
            if listing:
                await render_list(query.message, query.from_user.id, int(listing[1]), edit=True)
                await answer_callback(query, "Участники")
                return
            telegram_id = int(showing[1] if showing else removal[2])
            page = int(showing[2] if showing else removal[4])
            if removal and removal[1] == "confirm":
                user, changed = await service.remove(query.from_user.id, telegram_id, removal[3])
                # The transaction is already committed. A failed card edit must
                # never trigger another mutation or undo the removal.
                await answer_callback(query, "Регистрация снята." if changed else "Регистрация уже снята.")
                try:
                    await query.message.edit_text(member_card(user), parse_mode=None,
                                                  reply_markup=member_buttons(user, page))
                    if changed and telegram_id == query.from_user.id:
                        await query.message.answer("Регистрация снята. Меню обновлено.", parse_mode=None,
                            reply_markup=await main_menu_for(service.repository, query.from_user.id,
                                                             admin_ids=admins))
                except TelegramAPIError as exc:
                    logger.warning("Removed member card update failed: %s", type(exc).__name__)
                return
            user = await service.get_member(query.from_user.id, telegram_id)
            if user is None:
                await answer_callback(query, "Участник не найден. Обновите список.", alert=True)
                return
            if removal and user.active and user.main_character:
                if binding_token(user) != removal[3]:
                    await answer_callback(query, "Данные участника изменились. Откройте карточку заново.", alert=True)
                    return
                text = (f"Снять регистрацию {user.main_character}?\n\n"
                        "Привязка к Telegram будет отключена. История заявок и данные DKP сохранятся.")
                markup = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="Да, снять", callback_data=data.replace("members:ask:", "members:confirm:", 1)),
                    InlineKeyboardButton(text="Отмена", callback_data=f"members:show:{telegram_id}:{page}"),
                ]])
            else:
                text, markup = member_card(user), member_buttons(user, page)
            await query.message.edit_text(text, parse_mode=None, reply_markup=markup)
            await answer_callback(query, "Подтверждение" if removal and user.active else "Карточка участника")
        except (RepositoryError, ValueError) as exc:
            await answer_callback(query, str(exc), alert=True)
        except TelegramAPIError as exc:
            logger.warning("Members view failed: %s", type(exc).__name__)
            await answer_callback(query, "Не удалось обновить сообщение. Откройте «Участники» заново.", alert=True)
        except Exception as exc:
            logger.error("Members operation failed: %s", type(exc).__name__)
            await answer_callback(query, "Не удалось выполнить действие. Повторите нажатие позже.", alert=True)

    return router
