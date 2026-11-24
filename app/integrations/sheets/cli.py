"""Explicit sheet diagnostics/maintenance; never called by normal bot handlers."""

import argparse
import asyncio
import json

from filelock import FileLock, Timeout

from app.config import Settings, get_settings

from .models import SheetsError
from .service import GoogleSheetsService


async def run_command(
    settings: Settings, command: str, *, apply: bool = False, period_title: str | None = None,
) -> dict:
    """Use the worker's same process lock even for preview diagnostics.

    Returns only messages deliberately authored by this integration. Never dump
    settings, credentials, request objects, or raw provider responses to stdout.
    """
    if command not in {"doctor", "repair"}:
        raise ValueError("Unknown sheets command")
    if command == "doctor" and apply:
        raise ValueError("--apply is supported only for repair")
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(settings.data_dir / "krp-worker.lock"))
    try:
        lock.acquire(timeout=0)
    except Timeout:
        return {"completed": False, "busy": True, "messages": [
            "Другой worker или maintenance-команда удерживает krp-worker.lock. Повторите позже.",
        ]}
    service = None
    try:
        service = GoogleSheetsService(
            settings.google_spreadsheet_id, settings.google_credentials_file,
            active_sheet=settings.dkp_active_sheet, timezone=settings.timezone,
        )
        if command == "doctor":
            messages = await service.doctor(period_title=period_title)
        else:
            messages = await service.repair_queue_formulas(apply=apply, period_title=period_title)
            if apply:
                messages += await service.doctor(period_title=period_title)
        return {
            "completed": True, "operation": command, "applied": command == "repair" and apply,
            "period_override": period_title, "messages": messages,
        }
    finally:
        try:
            if service is not None:
                await service.close()
        finally:
            lock.release()


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect or explicitly repair existing BlackWood Sheets formulas")
    parser.add_argument("command", choices=("doctor", "repair"))
    parser.add_argument("--apply", action="store_true", help="Apply recognized formula fixes; otherwise preview only")
    parser.add_argument("--period", help="Exact original period title, including for historical-submission maintenance")
    args = parser.parse_args()
    if args.command == "doctor" and args.apply:
        parser.error("--apply is supported only for repair")
    exit_code = 0
    try:
        result = asyncio.run(run_command(
            get_settings(), args.command, apply=args.apply, period_title=args.period,
        ))
        if result.get("busy"):
            exit_code = 3
    except SheetsError as error:
        result = {"completed": False, "error_type": type(error).__name__, "messages": [str(error)]}
        exit_code = 2
    except Exception as error:
        # Pydantic, credential parsers and HTTP exceptions may embed input
        # values. Only the class name is safe for an unexpected error.
        result = {"completed": False, "error_type": type(error).__name__, "messages": [
            "Команда не выполнена. Проверьте .env, credentials, путь DATA_DIR и доступ к Google Sheet.",
        ]}
        exit_code = 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if exit_code:
        raise SystemExit(exit_code)


if __name__ == "__main__":
    main()
