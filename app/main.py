import asyncio

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import SimpleEventIsolation

from app.config import get_settings
from app.db.database import Database
from app.db.repository import Repository
from app.integrations.sheets import GoogleSheetsService
from app.logging_setup import configure_logging
from app.modules.dkp.handlers import build_group_router, build_router
from app.modules.dkp.service import DKPService
from app.modules.dkp.window_management import build_window_management_router
from app.modules.dkp.windows import WindowsService, build_windows_router
from app.registration.handlers import build_registration_router
from app.registration.members import MembersService
from app.registration.notifications import RegistrationNotifier
from app.registration.service import RegistrationService
from app.telegram.admin import build_admin_router
from app.telegram.members import build_members_router
from app.telegram.middleware import PrivateUserMiddleware
from app.telegram.navigation import configure_navigation
from app.telegram.notifications import AdminNotificationSender
from app.telegram.storage import SQLiteFSMStorage


async def main():
    settings = get_settings()
    settings.prepare_directories()
    if (settings.data_dir / "submission-id-migration.pending.json").exists():
        raise RuntimeError("Submission ID migration is incomplete; resume maintenance before starting the bot")
    configure_logging(settings.log_level)
    bot = Bot(settings.require_telegram())
    database = Database(settings.database_url)
    repository = Repository(database)
    sheets = GoogleSheetsService(settings.google_spreadsheet_id, settings.google_credentials_file,
                                 active_sheet=settings.dkp_active_sheet, timezone=settings.timezone)
    dispatcher = Dispatcher(storage=SQLiteFSMStorage(database), events_isolation=SimpleEventIsolation())
    dispatcher.message.outer_middleware(PrivateUserMiddleware(repository, admin_ids=settings.telegram_admin_ids))
    dkp = DKPService(repository, sheets)
    registration = RegistrationService(repository, settings.telegram_admin_ids)
    dispatcher.include_router(build_group_router(dkp))
    dispatcher.include_router(build_members_router(MembersService(repository, settings.telegram_admin_ids)))
    dispatcher.include_router(build_registration_router(registration, settings))
    dispatcher.include_router(build_admin_router(repository, sheets, settings))
    windows = WindowsService(dkp, settings.data_dir, admin_ids=settings.telegram_admin_ids)
    dispatcher.include_router(build_window_management_router(windows, admin_ids=settings.telegram_admin_ids))
    dispatcher.include_router(build_windows_router(windows, admin_ids=settings.telegram_admin_ids))
    dispatcher.include_router(build_router(dkp, settings))
    notifications = [
        asyncio.create_task(RegistrationNotifier(registration, bot).run()),
        asyncio.create_task(AdminNotificationSender(repository, bot, settings.telegram_admin_ids,
                                                     settings.data_dir).run()),
    ]
    try:
        await configure_navigation(bot)
        # Ordered processing preserves album message order and makes Done a barrier
        # after preceding images, without timers or an in-memory album accumulator.
        await dispatcher.start_polling(bot, allowed_updates=["message", "callback_query"], handle_as_tasks=False,
                                       close_bot_session=False)
    finally:
        for task in notifications:
            task.cancel()
        await asyncio.gather(*notifications, return_exceptions=True)
        await dispatcher.storage.close()
        await database.dispose()
        await bot.session.close()
        if hasattr(sheets, "close"):
            await sheets.close()


if __name__ == "__main__":
    asyncio.run(main())
