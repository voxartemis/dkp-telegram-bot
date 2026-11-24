"""Discoverable menu recovery without sending unsolicited messages on startup."""

import logging

from aiogram.exceptions import TelegramAPIError
from aiogram.types import BotCommand, MenuButtonCommands

logger = logging.getLogger(__name__)

START_HINT = "Нет кнопок? Отправьте /start, чтобы открыть меню."
BOT_DESCRIPTION = (
    "BlackWood Bot — клановый бот.\n\n"
    "Нажмите «Запустить» или отправьте /start.\n"
    "Для первого входа нажмите «Регистрация» и дождитесь подтверждения КЛ.\n\n"
    + START_HINT
)


async def configure_navigation(bot):
    # Registration remains available as a typed command and in the unbound
    # keyboard, but is not a global command-menu entry for already bound players.
    await bot.set_my_commands([
        BotCommand(command="start", description="Открыть меню / вернуть кнопки"),
        BotCommand(command="cancel", description="Отменить черновик"),
    ])
    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    # Preserve descriptions edited in BotFather; add the recovery hint once.
    # Presentation metadata failing must not prevent the bot from polling.
    try:
        description = (await bot.get_my_description()).description
        if not description:
            await bot.set_my_description(BOT_DESCRIPTION)
        elif "/start" not in description and len(description) + len(START_HINT) + 2 <= 512:
            await bot.set_my_description(f"{description}\n\n{START_HINT}")
    except TelegramAPIError as exc:
        logger.warning("Bot description setup failed: %s", type(exc).__name__)
    try:
        description = (await bot.get_my_short_description()).short_description
        suffix = "Меню и кнопки — /start."
        if not description:
            await bot.set_my_short_description(f"Клановый бот BlackWood. {suffix}")
        elif "/start" not in description:
            updated = f"{description.rstrip('. ')}. {suffix}"
            if len(updated) <= 120:
                await bot.set_my_short_description(updated)
    except TelegramAPIError as exc:
        logger.warning("Bot short description setup failed: %s", type(exc).__name__)
