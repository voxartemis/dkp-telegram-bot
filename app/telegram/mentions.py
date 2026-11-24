"""Match explicit Telegram mentions of this bot, including UTF-16 entities."""

from aiogram import Bot
from aiogram.filters import Filter
from aiogram.types import Message


async def bot_is_mentioned(message: Message, bot: Bot) -> bool:
    text = message.text or message.caption or ""
    entities = message.entities if message.text else message.caption_entities
    for entity in entities or ():
        if entity.type == "text_mention" and entity.user and entity.user.id == bot.id:
            return True
        if entity.type == "mention":
            me = await bot.me()
            if me.username and entity.extract_from(text).casefold() == f"@{me.username}".casefold():
                return True
    return False


class BotMention(Filter):
    async def __call__(self, message: Message, bot: Bot) -> bool:
        return await bot_is_mentioned(message, bot)
