import asyncio
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.types import Message, ReplyParameters


async def answer_in_context(message: Message, text: str) -> None:
    """Reply to group mentions in their original topic, without a private keyboard."""
    reply = None
    if message.chat.type in {"group", "supergroup"}:
        reply = ReplyParameters(message_id=message.message_id, allow_sending_without_reply=True)
    # aiogram's answer shortcut preserves message_thread_id for topic messages.
    await message.answer(text, parse_mode=None, reply_parameters=reply)


def text_chunks(text: str, limit: int = 3500) -> list[str]:
    chunks = []
    while len(text) > limit:
        split = text.rfind("\n", 0, limit)
        split = split if split > 0 else limit
        chunks.append(text[:split])
        text = text[split:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks


class TelegramTransport:
    def __init__(self, bot: Bot):
        self.bot = bot

    async def send_message(self, chat_id: int, text: str) -> None:
        for chunk in text_chunks(text):
            for attempt in range(3):
                try:
                    await self.bot.send_message(chat_id, chunk, parse_mode=None)
                    break
                except TelegramRetryAfter as exc:
                    if attempt == 2 or exc.retry_after > 60:
                        raise
                    await asyncio.sleep(exc.retry_after)
                except (TelegramNetworkError, TelegramServerError):
                    # Telegram offers no idempotency key. An ambiguous response can
                    # produce a duplicate report, but never duplicate ledger rows.
                    if attempt == 2:
                        raise
                    await asyncio.sleep(2 ** attempt)

    async def download_file(self, file_id: str, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix(destination.suffix + ".part")
        for attempt in range(3):
            try:
                await self.bot.download(file_id, destination=temporary, timeout=60)
                temporary.replace(destination)
                return
            except (TelegramNetworkError, TelegramServerError):
                if attempt == 2:
                    raise
                await asyncio.sleep(2 ** attempt)
            finally:
                temporary.unlink(missing_ok=True)
