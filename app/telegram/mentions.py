"""Match commands immediately following an explicit mention of this bot."""

from collections.abc import Collection

from aiogram import Bot
from aiogram.filters import Filter
from aiogram.types import Message

DKP_COMMAND_ALIASES = frozenset({"dkp", "дкп"})


async def bot_has_mention_command(message: Message, bot: Bot, aliases: Collection[str]) -> bool:
    text = message.text or message.caption or ""
    entities = message.entities if message.text else message.caption_entities
    encoded = text.encode("utf-16-le")
    aliases = {alias.casefold() for alias in aliases}
    for entity in entities or ():
        if entity.type not in {"mention", "text_mention"}:
            continue
        # Telegram offsets use UTF-16 units, including emoji before the mention.
        tail = encoded[2 * (entity.offset + entity.length):].decode("utf-16-le")
        words = tail.split(maxsplit=1)
        if not tail or not tail[0].isspace() or not words or words[0].casefold() not in aliases:
            continue
        if entity.type == "text_mention" and entity.user and entity.user.id == bot.id:
            return True
        if entity.type == "mention":
            me = await bot.me()
            if me.username and entity.extract_from(text).casefold() == f"@{me.username}".casefold():
                return True
    return False


class BotMentionCommand(Filter):
    def __init__(self, aliases: Collection[str]):
        self.aliases = frozenset(aliases)

    async def __call__(self, message: Message, bot: Bot) -> bool:
        return await bot_has_mention_command(message, bot, self.aliases)
