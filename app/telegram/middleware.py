import logging

from aiogram import BaseMiddleware
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message

from app.db.repository import RepositoryError
from app.integrations.sheets import SheetsError
from app.telegram.mentions import DKP_COMMAND_ALIASES, bot_has_mention_command
from app.telegram.menu import main_menu_for
from app.telegram.transport import answer_in_context

logger = logging.getLogger(__name__)


class PrivateUserMiddleware(BaseMiddleware):
    def __init__(self, repository, *, admin_ids=()):
        self.repository = repository
        self.admin_ids = frozenset(admin_ids)

    async def __call__(self, handler, event: Message, data):
        if not event.from_user or event.from_user.is_bot or event.sender_chat:
            return
        private = event.chat.type == "private"
        if not private and event.chat.type not in {"group", "supergroup"}:
            return
        try:
            if not private and not await bot_has_mention_command(event, data["bot"], DKP_COMMAND_ALIASES):
                words = (event.text or "").split(maxsplit=1)
                command = words[0] if words else ""
                if command == "/start" or command.startswith("/start@"):
                    me = await data["bot"].me()
                    if command == "/start" or command.casefold() == f"/start@{me.username}".casefold():
                        await answer_in_context(event, "Откройте BlackWood Bot в личных сообщениях.")
                return
            await self.repository.observe_user(event.from_user.id, event.from_user.username)
            return await handler(event, data)
        except (RepositoryError, ValueError) as exc:
            state = data.get("state")
            if private and (state is None or await state.get_state() is None):
                await event.answer(str(exc), parse_mode=None,
                                   reply_markup=await main_menu_for(self.repository, event.from_user.id,
                                                                    admin_ids=self.admin_ids))
            else:
                await answer_in_context(event, str(exc))
        except SheetsError:
            logger.warning("Sheets operation unavailable; user_id=%s", event.from_user.id)
            text = ("Не удалось проверить Google Sheet. Черновик сохранён; повторите действие позже. "
                    "Если ошибка сохраняется, сообщите КЛ." if private else
                    "Не удалось получить DKP из Google Sheet. Повторите запрос позже. "
                    "Если ошибка сохраняется, сообщите КЛ.")
            await answer_in_context(event, text)
        except TelegramAPIError as exc:
            logger.warning("Telegram operation failed: %s user_id=%s", type(exc).__name__, event.from_user.id)
        except Exception as exc:
            # Log type, not arbitrary external payloads / tokens.
            logger.error("Unhandled operation: %s user_id=%s", type(exc).__name__, event.from_user.id)
            text = ("Не удалось завершить действие. Черновик сохранён. Повторите попытку или /cancel." if private else
                    "Не удалось получить DKP. Повторите запрос позже.")
            await answer_in_context(event, text)
