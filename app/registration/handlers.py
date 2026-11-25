"""Player identity requests and explicit administrator decisions in private chats."""

import logging
import re

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.db.repository import RepositoryError
from app.telegram.menu import cancel_menu, main_menu_for

logger = logging.getLogger(__name__)
PAGE_SIZE = 15


class RegistrationForm(StatesGroup):
    main = State()


def registration_card(request) -> str:
    user = request.user
    username = f"@{user.telegram_username}" if user.telegram_username else "не указан"
    status = {"pending": "Ждёт решения КЛ", "approved": "Подтверждена", "rejected": "Отклонена",
              "cancelled": "Отозвана"}[request.status]
    return (f"Регистрация #{request.id}\n\n"
            f"Игрок: {request.telegram_display_name}\n"
            f"Username: {username}\nTelegram ID: {user.telegram_user_id}\n"
            f"Основа: {request.requested_main}\n\nСтатус: {status}")


def decision_buttons(request_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Подтвердить", callback_data=f"reg:approve:{request_id}"),
        InlineKeyboardButton(text="Отклонить", callback_data=f"reg:reject:{request_id}"),
    ]])


async def show_pending(service, message: Message, after_id: int = 0):
    requests = await service.list_pending(limit=PAGE_SIZE + 1, after_id=after_id)
    if not requests:
        await message.answer("Новых заявок на регистрацию нет.")
        return
    lines, buttons = ["Заявки на регистрацию:"], []
    for request in requests[:PAGE_SIZE]:
        name = " ".join(request.telegram_display_name.split())[:60]
        lines.append(f"#{request.id} — {request.requested_main[:80]} — {name}")
        buttons.append([InlineKeyboardButton(text=f"Рассмотреть #{request.id}: {request.requested_main[:64]}",
                                             callback_data=f"reg:show:{request.id}")])
    if len(requests) > PAGE_SIZE:
        buttons.append([InlineKeyboardButton(text="Следующие заявки",
                                             callback_data=f"reg:list:{requests[PAGE_SIZE - 1].id}")])
    await message.answer("\n".join(lines), parse_mode=None,
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


def build_registration_router(service, settings) -> Router:
    router = Router(name="registration")
    router.message.filter(F.chat.type == "private")
    admins = set(settings.telegram_admin_ids)

    @router.message(Command("registrations"), F.from_user.id.in_(admins))
    async def registrations(message: Message):
        await show_pending(service, message)

    @router.message(Command("register"))
    @router.message(F.text == "Регистрация")
    async def begin(message: Message, state: FSMContext):
        current = await state.get_state()
        if current and current != RegistrationForm.main.state:
            await message.answer("У вас есть незавершённая заявка. Завершите её или нажмите «Отмена».")
            return
        user = await service.repository.get_user(message.from_user.id)
        if user and user.active and user.main_character:
            if current == RegistrationForm.main.state:
                await state.clear()
            await message.answer(f"Вы уже зарегистрированы. Ваша основа: {user.main_character}.\n"
                                 "Для смены основы обратитесь к КЛ.",
                                 reply_markup=await main_menu_for(service.repository, message.from_user.id, admin_ids=admins))
            return
        pending = await service.get_pending_for_user(message.from_user.id)
        if pending:
            if current == RegistrationForm.main.state:
                await state.clear()
            await message.answer(f"Заявка на регистрацию #{pending.id} уже ожидает решения КЛ.\n"
                                 f"Основа: {pending.requested_main}.",
                                 reply_markup=await main_menu_for(service.repository, message.from_user.id, admin_ids=admins))
            return
        await state.set_state(RegistrationForm.main)
        await message.answer("Напишите точный ник своей основы.\n"
                             "Заявка уйдёт КЛ на проверку. Привязка появится после его подтверждения.",
                             reply_markup=cancel_menu())

    @router.message(RegistrationForm.main, Command("cancel"))
    @router.message(RegistrationForm.main, F.text == "Отмена")
    async def cancel(message: Message, state: FSMContext):
        await state.clear()
        await message.answer("Регистрация отменена.",
                             reply_markup=await main_menu_for(service.repository, message.from_user.id, admin_ids=admins))

    @router.message(RegistrationForm.main, F.text, ~F.text.startswith("/"))
    async def receive_main(message: Message, state: FSMContext):
        if message.text in {"Внести учеников", "Мой DKP", "Посмотреть DKP", "Добавить окна", "Мои окна",
                            "Правила DKP", "Как получить DKP", "Участники", "Готово"}:
            await message.answer("Напишите ник своей основы или нажмите «Отмена».")
            return
        user = await service.repository.get_user(message.from_user.id)
        if user and user.active and user.main_character:
            await state.clear()
            await message.answer(f"Вы уже зарегистрированы. Ваша основа: {user.main_character}.",
                                 reply_markup=await main_menu_for(service.repository, message.from_user.id, admin_ids=admins))
            return
        request, _ = await service.submit(message.from_user.id, message.from_user.full_name, message.text)
        # Keep the draft through response delivery: retries return the same pending request.
        await message.answer(f"Заявка на регистрацию #{request.id} отправлена КЛ на проверку.\n"
                             f"Основа: {request.requested_main}.\nБот сообщит о решении.",
                             reply_markup=await main_menu_for(service.repository, message.from_user.id, admin_ids=admins))
        await state.clear()

    @router.message(RegistrationForm.main, ~F.text)
    async def need_text(message: Message):
        await message.answer("Пришлите ник основы текстом или нажмите «Отмена».")

    async def callback_answer(query: CallbackQuery, text: str, *, alert: bool = False):
        try:
            await query.answer(text[:200], show_alert=alert)
        except TelegramAPIError as exc:
            logger.warning("Registration callback answer failed: %s", type(exc).__name__)

    @router.callback_query(F.data.startswith("reg:"))
    async def decide(query: CallbackQuery):
        # Callback updates bypass message middleware. Never trust a forwarded card,
        # its chat, or a button's data as proof of administrator authorization.
        if (query.from_user.is_bot or query.from_user.id not in admins
                or not isinstance(query.message, Message) or query.message.chat.type != "private"
                or query.message.chat.id != query.from_user.id):
            await callback_answer(query, "Доступно только КЛ в личном чате с ботом.", alert=True)
            return
        match = re.fullmatch(r"reg:(approve|reject|list|show):([0-9]{1,12})", query.data or "")
        if not match:
            await callback_answer(query, "Некорректная кнопка.", alert=True)
            return
        action, request_id = match[1], int(match[2])
        if action in {"list", "show"}:
            try:
                if action == "list":
                    await show_pending(service, query.message, after_id=request_id)
                else:
                    request = await service.get_request(request_id)
                    if request is None:
                        await callback_answer(query, "Заявка на регистрацию не найдена.", alert=True)
                        return
                    await query.message.answer(registration_card(request), parse_mode=None,
                                               reply_markup=decision_buttons(request.id)
                                               if request.status == "pending" else None)
            except Exception as exc:
                logger.warning("Registration list failed: %s", type(exc).__name__)
                await callback_answer(query, "Не удалось открыть заявки. Повторите нажатие позже.", alert=True)
            else:
                await callback_answer(query, "Входящие регистрации")
            return
        try:
            request, changed = await service.decide(request_id, query.from_user.id, action == "approve")
        except (RepositoryError, ValueError) as exc:
            await callback_answer(query, str(exc), alert=True)
            return
        except Exception as exc:
            logger.error("Registration decision failed: request_id=%s error=%s", request_id, type(exc).__name__)
            await callback_answer(query, "Не удалось сохранить решение. Повторите нажатие.", alert=True)
            return
        result = "Регистрация подтверждена." if request.status == "approved" else "Регистрация отклонена."
        await callback_answer(query, result if changed else "По этой заявке решение уже принято.")
        try:
            await query.message.edit_text(registration_card(request), parse_mode=None, reply_markup=None)
        except TelegramAPIError as exc:
            # Durable decision and player notification already committed; an old
            # or inaccessible card must never cause a second binding operation.
            logger.warning("Registration card edit failed: request_id=%s error=%s", request_id, type(exc).__name__)

    return router
