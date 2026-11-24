import asyncio
import logging
import re
import sys

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from app.telegram.transport import text_chunks

logger = logging.getLogger(__name__)
_children: set[asyncio.Task] = set()


async def _wait_worker(process):
    code = await process.wait()
    logger.info("Manual worker exited: code=%s", code)


def build_admin_router(repository, sheets, settings) -> Router:
    router = Router(name="admin")
    router.message.filter(F.chat.type == "private", F.from_user.id.in_(set(settings.telegram_admin_ids)))

    @router.message(Command("bind"))
    async def bind(message: Message, command: CommandObject):
        args = (command.args or "").split(maxsplit=1)
        if len(args) != 2:
            await message.answer("Использование: /bind <telegram_id или @username> <основа>")
            return
        # Identity is independent of current monthly eligibility. Canonical Sheet
        # spelling is captured when the submission is finalized.
        main = args[1].strip()
        user = await repository.bind(args[0], main)
        await message.answer(f"Привязано: {user.telegram_user_id} → {user.main_character}")

    @router.message(Command("unbind"))
    async def unbind(message: Message, command: CommandObject):
        if not command.args:
            await message.answer("Использование: /unbind <telegram_id или @username>")
            return
        result = await repository.unbind(command.args.strip())
        await message.answer("Привязка отключена." if result else "Активная привязка не найдена.")

    @router.message(Command("bindings"))
    async def bindings(message: Message):
        users = await repository.list_bindings()
        text = "\n".join(f"{u.telegram_user_id} @{u.telegram_username or '—'} → {u.main_character}" for u in users)
        for chunk in text_chunks(text or "Активных привязок нет."):
            await message.answer(chunk)

    @router.message(Command("pending"))
    async def pending(message: Message):
        await repository.sync_decisions(await sheets.get_queue_decisions())
        submissions = await repository.list_pending(limit=100)
        text = "\n".join(f"{s.public_id} — {s.main_character}: {len(s.students)}, {s.status}" for s in submissions)
        for chunk in text_chunks(text or "Открытых заявок нет."):
            await message.answer(chunk)
        if len(submissions) == 100:
            await message.answer("Показаны первые 100 заявок. Конкретная заявка: /submission <ID>.")

    @router.message(Command("submission"))
    async def inspect_submission(message: Message, command: CommandObject):
        public_id = (command.args or "").strip()
        submission = await repository.load_submission(public_id)
        if not submission:
            await message.answer("Заявка не найдена. Использование: /submission CRP-YYYYMMDD-0001")
            return
        text = (f"{submission.public_id} — {submission.main_character}\n"
                f"Период подачи: {submission.period_title}\nСтатус: {submission.status}\n"
                f"Telegram ID: {submission.user.telegram_user_id}\n"
                f"Worker: {submission.job.status if submission.job else 'нет'}\n" +
                (f"Ошибка: {submission.job.last_error}\n" if submission.job and submission.job.last_error else "") +
                "\n".join(f"{s.nickname}: {s.status} — {s.agent_comment or 'ещё не проверен'}"
                          for s in submission.students))
        for chunk in text_chunks(text):
            await message.answer(chunk)
        for item in submission.images:
            try:
                await message.answer_photo(item.telegram_file_id, caption=submission.public_id)
            except Exception as exc:
                # Documents cannot always be resent through sendPhoto.
                from aiogram.exceptions import TelegramBadRequest
                if not isinstance(exc, TelegramBadRequest):
                    raise
                await message.answer_document(item.telegram_file_id, caption=submission.public_id)

    @router.message(Command("retry"))
    async def retry(message: Message, command: CommandObject):
        public_id = (command.args or "").strip()
        if not re.fullmatch(r"CRP-\d{8}-\d{4,}", public_id) or not await repository.load_submission(public_id):
            await message.answer("Использование: /retry <существующий ID заявки>")
            return
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "app.workers.krp_verify", "--submission", public_id, "--retry",
        )
        task = asyncio.create_task(_wait_worker(process))
        _children.add(task)
        task.add_done_callback(_children.discard)
        await message.answer(f"Отдельный worker запущен для {public_id}. Ручные решения в таблице сохраняются. "
                             "Результат проверки появится в отдельном чате агента; "
                             "если worker занят, повторите команду после его завершения.")

    return router
