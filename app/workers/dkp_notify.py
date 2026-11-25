"""Observe ledger awards and deliver player notifications independently of vision."""

import argparse
import asyncio
import logging
import signal

from aiogram import Bot
from filelock import FileLock, Timeout

from app.config import Settings, get_settings
from app.db.database import Database
from app.integrations.sheets import GoogleSheetsService
from app.logging_setup import configure_logging

logger = logging.getLogger(__name__)


async def run_worker(settings: Settings, *, baseline_only: bool = False,
                     stop_event: asyncio.Event | None = None) -> dict:
    if not settings.dkp_notifications_enabled:
        return {"disabled": 1}
    settings.prepare_directories()
    lock = FileLock(str(settings.data_dir / "dkp-notifier.lock"))
    try:
        lock.acquire(timeout=0)
    except Timeout:
        return {"busy": 1}
    database = bot = sheets = None
    try:
        # Import after acquiring our own lock; never depend on the KRP worker lock.
        from app.modules.dkp.notifications import AwardNotifier

        database = Database(settings.database_url)
        sheets = GoogleSheetsService(
            settings.google_spreadsheet_id, settings.google_credentials_file,
            active_sheet=settings.dkp_active_sheet, timezone=settings.timezone,
        )
        bot = Bot(settings.require_telegram())
        notifier = AwardNotifier(database, sheets, bot)
        return await notifier.run_once(stop_event=stop_event, baseline_only=baseline_only)
    finally:
        try:
            if sheets is not None:
                await sheets.close()
        finally:
            try:
                if bot is not None:
                    await bot.session.close()
            finally:
                try:
                    if database is not None:
                        await database.dispose()
                finally:
                    lock.release()


async def _run_cli(settings: Settings, args: argparse.Namespace) -> dict:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed = []
    fallback = {}
    for name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, name)
        try:
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
        except (NotImplementedError, RuntimeError):
            fallback[sig] = signal.getsignal(sig)
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
    try:
        return await run_worker(settings, baseline_only=args.baseline_only, stop_event=stop)
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)
        for sig, handler in fallback.items():
            signal.signal(sig, handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-only", action="store_true",
                        help="Initialize a missing baseline without delivering notifications")
    args = parser.parse_args()
    settings = get_settings()
    configure_logging(settings.log_level)
    try:
        counts = asyncio.run(_run_cli(settings, args))
    except Exception as exc:
        logger.error("DKP notification worker failed: %s", type(exc).__name__)
        raise SystemExit(1) from None
    logger.info("DKP notification worker finished: %s", counts)
    if counts.get("busy"):
        raise SystemExit(75)
    if counts.get("failed") or counts.get("errors") or counts.get("delivery_errors"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
