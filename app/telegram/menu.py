from collections.abc import Collection
from dataclasses import dataclass

from aiogram.types import KeyboardButton, ReplyKeyboardMarkup


@dataclass(frozen=True)
class MenuAction:
    text: str
    module: str
    requires_binding: bool | None = True
    requires_admin: bool = False


# New modules register actions here; transport has no dependency on DKP models.
ACTIONS = (
    MenuAction("Регистрация", "registration", requires_binding=False),
    MenuAction("Мой DKP", "dkp"),
    MenuAction("Участники", "admin", requires_binding=None, requires_admin=True),
    MenuAction("Внести учеников", "dkp"),
    MenuAction("Добавить окна", "dkp"),
    MenuAction("Правила DKP", "dkp"),
    MenuAction("Как получить DKP", "dkp"),
)


def main_menu(*, is_bound: bool, is_admin: bool = False) -> ReplyKeyboardMarkup:
    buttons = [KeyboardButton(text=action.text) for action in ACTIONS
               if (action.requires_binding is None or action.requires_binding == is_bound)
               and (not action.requires_admin or is_admin)]
    first_row_size = 2 if is_admin else 1
    keyboard = [buttons[:first_row_size]] if buttons else []
    keyboard.extend(buttons[index:index + 2] for index in range(first_row_size, len(buttons), 2))
    return ReplyKeyboardMarkup(
        keyboard=keyboard,
        resize_keyboard=True, is_persistent=True, input_field_placeholder="Меню и кнопки — /start",
    )


async def main_menu_for(repository, telegram_id: int, *, admin_ids: Collection[int] = ()) -> ReplyKeyboardMarkup:
    """Menu access follows permanent identity, not monthly DKP eligibility."""
    user = await repository.get_user(telegram_id)
    return main_menu(is_bound=bool(user and user.active and user.main_character), is_admin=telegram_id in admin_ids)


def upload_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="Готово"), KeyboardButton(text="Отмена")]], resize_keyboard=True
    )


def cancel_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="Отмена")]], resize_keyboard=True)
