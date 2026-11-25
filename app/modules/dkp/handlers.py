from uuid import uuid4

from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message

from app.modules.dkp.domain import MIN_CONTRIBUTION
from app.modules.dkp.info import EARNING_TEXT, RULES_TEXT
from app.modules.dkp.service import DKPOverview
from app.telegram.mentions import DKP_COMMAND_ALIASES, BotMentionCommand
from app.telegram.menu import cancel_menu, main_menu, main_menu_for, upload_menu
from app.telegram.transport import answer_in_context, text_chunks


class SubmissionForm(StatesGroup):
    nicknames = State()
    images = State()


def number(value) -> str:
    return f"{value:,.0f}".replace(",", " ")


def format_balance(overview: DKPOverview) -> str:
    record = overview.balance
    participation = "✅ участвует" if record is not None else "❌ не участвует"
    text = (f"{overview.main_character}\nПериод: {overview.period.title}\n"
            f"Участие: {participation}")
    if record is None:
        return text
    text += (f"\n\nКМы: {number(record.km)}\nУченики: {number(record.krp)}\n"
             f"Герой: {number(record.hero)}\nПрочее: {number(record.manual)}\n"
             f"Всего: {number(record.total)}")
    if record.payout is not None:
        text += f"\n\nПредварительная выплата по DKP в конце месяца: {number(record.payout)} аден"
    return text


def format_group_balance(overview: DKPOverview) -> str:
    record = overview.balance
    if record is None:
        return f"{overview.main_character}:\n\n❌ Не участвует в периоде «{overview.period.title}»."
    text = f"{overview.main_character}:\n\n{number(record.total)} DKP"
    if record.payout is not None:
        text += f" ({number(record.payout)} аден)"
    return text


def build_group_router(service) -> Router:
    router = Router(name="dkp_group_mentions")
    router.message.filter(F.chat.type.in_({"group", "supergroup"}))

    @router.message(BotMentionCommand(DKP_COMMAND_ALIASES))
    async def mentioned_balance(message: Message):
        overview = await service.overview(message.from_user.id)
        await answer_in_context(message, format_group_balance(overview))

    return router


async def skipped_message(message: Message, names: list[str]):
    for chunk in text_chunks("\n".join(f"{name} уже был заявлен ранее и пропущен." for name in names)):
        await message.answer(chunk)


def build_router(service, settings) -> Router:
    router = Router(name="dkp")
    router.message.filter(F.chat.type == "private")
    admin_ids = frozenset(settings.telegram_admin_ids)

    @router.message(Command("cancel"))
    @router.message(F.text == "Отмена")
    async def cancel(message: Message, state: FSMContext):
        await state.clear()
        await message.answer("Черновик отменён.",
                             reply_markup=await main_menu_for(service.repository, message.from_user.id, admin_ids=admin_ids))

    @router.message(Command("start"))
    async def start(message: Message, state: FSMContext):
        if await state.get_state():
            await message.answer("У вас есть незавершённая заявка. Продолжите её или нажмите «Отмена».",
                                 reply_markup=upload_menu() if await state.get_state() == SubmissionForm.images.state
                                 else cancel_menu())
        else:
            main = await service.bound_main(message.from_user.id)
            identity = (f"Ваша основа: {main}" if main else
                        "Ваша учетная запись ещё не привязана к персонажу. Нажмите «Регистрация».")
            await message.answer(f"BlackWood Bot\n{identity}\nВыберите действие.",
                                 reply_markup=main_menu(is_bound=bool(main),
                                                        is_admin=message.from_user.id in admin_ids))

    @router.message(F.text.in_({"Мой DKP", "Посмотреть DKP"}))
    async def balance(message: Message, state: FSMContext):
        overview = await service.overview(message.from_user.id)
        # A quick balance lookup must not replace the controls of an open draft.
        markup = None if await state.get_state() else await main_menu_for(service.repository, message.from_user.id, admin_ids=admin_ids)
        await message.answer(format_balance(overview), reply_markup=markup)

    @router.message(F.text.in_({"Правила DKP", "Как получить DKP"}))
    async def information(message: Message, state: FSMContext):
        await service.registered_user(message.from_user.id)
        markup = None if await state.get_state() else await main_menu_for(service.repository, message.from_user.id, admin_ids=admin_ids)
        text = RULES_TEXT if message.text == "Правила DKP" else EARNING_TEXT
        await message.answer(text, parse_mode="HTML", reply_markup=markup)

    @router.message(F.text == "Внести учеников")
    async def begin(message: Message, state: FSMContext):
        if await state.get_state():
            await message.answer("Черновик уже открыт. Продолжите его или нажмите «Отмена».")
            return
        user, _, _ = await service.eligible_user(message.from_user.id)
        await state.set_data({"draft_token": uuid4().hex, "main_character": user.main_character, "images": []})
        await state.set_state(SubmissionForm.nicknames)
        await message.answer("Напишите ники учеников через запятую.", reply_markup=cancel_menu())

    @router.message(SubmissionForm.nicknames, F.text, ~F.text.startswith("/"))
    async def nicknames(message: Message, state: FSMContext):
        await service.eligible_user(message.from_user.id)
        accepted, skipped = await service.filter_nicknames(message.text)
        await skipped_message(message, skipped)
        if not accepted:
            await message.answer("Новых учеников нет. Введите другие ники или нажмите «Отмена».")
            return
        await state.update_data(nicknames=accepted)
        await state.set_state(SubmissionForm.images)
        await message.answer(
            "Теперь пришлите подтверждающие скриншоты для всех заявленных учеников.\n\n"
            "Каждый ученик должен быть виден на двух типах скриншотов:\n\n"
            "1. <b>Состав клана</b> — видны ник ученика и название клана <b>BlackWood</b>.\n"
            "2. <b>Вклад КРП</b> — видны ник этого же ученика и его вклад: "
            f"<b>за цикл ≥ {number(MIN_CONTRIBUTION)} или всего ≥ {number(MIN_CONTRIBUTION)} КРП</b>.\n\n"
            "На одном скриншоте может быть несколько учеников. Если все не помещаются, "
            "добавьте дополнительные скриншоты состава и вклада.\n\n"
            "Отправляйте изображения в любом порядке: по одному, альбомами или несколькими сообщениями. "
            "Главное — подтвердить <b>и членство в клане, и вклад каждого заявленного ученика</b>.\n\n"
            "Нужно минимум 2 разных изображения. Когда загрузите все скриншоты, нажмите <b>«Готово»</b>. "
            "Для отмены заявки нажмите <b>«Отмена»</b>.",
            reply_markup=upload_menu(), parse_mode="HTML",
        )

    @router.message(SubmissionForm.images, F.text == "Готово")
    async def finish(message: Message, state: FSMContext):
        data = await state.get_data()
        if len(data.get("images", [])) < 2:
            await message.answer("Нужно минимум 2 разных изображения. Добавьте скриншоты, затем нажмите «Готово».")
            return
        submission, _, skipped = await service.finalize(message.from_user.id, data, submitted_at=message.date)
        # Keep the draft until the success response is delivered. Retried Done is
        # idempotent through the unique draft_token even after a crash here.
        if submission:
            await message.answer(f"Заявка {submission.public_id} принята. Заявка будет рассмотрена в течение суток.",
                                 reply_markup=await main_menu_for(service.repository, message.from_user.id, admin_ids=admin_ids))
        else:
            await message.answer("Все ученики уже заявлены. Новая заявка не создана.",
                                 reply_markup=await main_menu_for(service.repository, message.from_user.id, admin_ids=admin_ids))
        await state.clear()
        await skipped_message(message, skipped)

    @router.message(SubmissionForm.images, F.photo | F.document)
    async def image(message: Message, state: FSMContext):
        if message.photo:
            file = message.photo[-1]
        elif message.document and message.document.mime_type in {"image/jpeg", "image/png", "image/webp"}:
            file = message.document
        else:
            await message.answer("Пришлите фотографию или файл JPEG, PNG, WebP.")
            return
        if file.file_size and file.file_size > settings.max_image_bytes:
            await message.answer("Изображение слишком большое. Отправьте его как фотографию или уменьшите до 20 МБ.")
            return
        data = await state.get_data()
        images = data.get("images", [])
        if any(item["telegram_file_unique_id"] == file.file_unique_id for item in images):
            await message.answer("Это изображение уже добавлено.")
            return
        if len(images) >= settings.max_images_per_submission:
            await message.answer(f"В заявке уже {settings.max_images_per_submission} изображений. Нажмите «Готово».")
            return
        images.append({"telegram_file_id": file.file_id, "telegram_file_unique_id": file.file_unique_id,
                       "media_group_id": message.media_group_id, "local_path": None})
        await state.update_data(images=images)
        await message.answer(f"Изображений: {len(images)}. Когда загрузка закончена, нажмите «Готово».",
                             reply_markup=upload_menu())

    @router.message(SubmissionForm.images)
    async def expect_images(message: Message):
        await message.answer("Пришлите изображения, нажмите «Готово» или «Отмена».", reply_markup=upload_menu())

    @router.message(SubmissionForm.nicknames)
    async def expect_nicknames(message: Message):
        await message.answer("Напишите ники учеников текстом через запятую или нажмите «Отмена».")

    @router.message(StateFilter(None), F.text, ~F.text.startswith("/"))
    async def restore_menu(message: Message):
        await message.answer("Чтобы открыть меню или вернуть кнопки, отправьте /start.",
                             reply_markup=await main_menu_for(service.repository, message.from_user.id, admin_ids=admin_ids))

    return router
