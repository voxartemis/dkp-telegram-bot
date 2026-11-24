"""Read-only first-launch checks. Never print tokens, keys, URLs or message bodies."""

import argparse
import asyncio
import json
import sys

import httpx

from app.config import get_settings


class SetupError(RuntimeError):
    pass


async def telegram_check(settings):
    token = settings.telegram_bot_token.get_secret_value()
    if not token:
        raise SetupError("Сначала заполните TELEGRAM_BOT_TOKEN в .env.")
    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
        async def request(method, data=None):
            try:
                response = await client.post(f"https://api.telegram.org/bot{token}/{method}", json=data or {})
            except httpx.HTTPError:
                raise SetupError("Не удалось соединиться с Telegram API. Проверьте доступ к сети.") from None
            if response.status_code == 401:
                raise SetupError("Telegram отклонил токен. Проверьте его в BotFather и .env.")
            if response.status_code == 409:
                raise SetupError("У бота уже работает polling или webhook. Остановите прежний экземпляр.")
            if response.status_code != 200:
                raise SetupError(f"Telegram API вернул HTTP {response.status_code}.")
            try:
                payload = response.json()
                if payload.get("ok") is not True:
                    raise ValueError()
                return payload["result"]
            except (ValueError, KeyError):
                raise SetupError("Telegram API вернул некорректный ответ.") from None

        me = await request("getMe")
        print(f"Токен действителен. Бот: @{me['username']} (bot ID: {me['id']}).")
        webhook = await request("getWebhookInfo")
        if webhook.get("url"):
            raise SetupError("Для бота установлен webhook. Его нужно отключить перед polling; проверка ничего не меняет.")
        updates = await request("getUpdates", {"timeout": 0, "limit": 100})
        users = {}
        for update in updates:
            message = update.get("message", {})
            user = message.get("from", {})
            if message.get("chat", {}).get("type") == "private" and user and not user.get("is_bot"):
                users[user["id"]] = user.get("username")
        if not users:
            print("Личных сообщений пока нет. Откройте бота, отправьте /start и повторите проверку.")
            return
        print("Пользователи, написавшие боту (не назначены администраторами автоматически):")
        for user_id, username in sorted(users.items()):
            print(f"  Telegram user_id: {user_id}; username: {'@' + username if username else 'не задан'}")
        print("Укажите свой user_id в TELEGRAM_ADMIN_IDS. Несколько ID разделяются запятыми.")


def status_check(settings):
    print("TELEGRAM_BOT_TOKEN: " + ("заполнен" if settings.telegram_bot_token.get_secret_value() else "не заполнен"))
    print(f"TELEGRAM_ADMIN_IDS: указано {len(settings.telegram_admin_ids)}")
    path = settings.google_credentials_file
    if not path.is_file():
        print("GOOGLE_CREDENTIALS_FILE: JSON пока не найден")
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise SetupError("Не удалось прочитать Google credentials JSON.") from None
    if data.get("type") != "service_account" or not data.get("client_email") or not data.get("private_key"):
        raise SetupError("JSON не является ключом Google service account.")
    print("Google service account JSON найден.")
    print(f"Email для доступа к таблице: {data['client_email']}")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Безопасная проверка первой настройки BlackWood Bot")
    parser.add_argument("command", choices=("status", "telegram"))
    args = parser.parse_args()
    try:
        settings = get_settings()
        if args.command == "status":
            status_check(settings)
        else:
            asyncio.run(telegram_check(settings))
    except SetupError as error:
        print(str(error))
        raise SystemExit(1) from None
    except Exception as error:
        # Raw HTTP and Pydantic exceptions can contain credentials. Never print
        # exception text or traceback during credential setup.
        print(f"Проверка не завершена ({type(error).__name__}). Проверьте формат .env и доступ к файлам.")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
