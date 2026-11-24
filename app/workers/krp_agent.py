"""Deterministic commands for an external agent with SSH and screenshot access.

The agent supplies its judgment over stdin. This module performs no vision calls,
never invents a result and never approves DKP. All commands share the worker lock.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from filelock import FileLock, Timeout
from sqlalchemy import or_, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import selectinload

from app.config import Settings, get_settings
from app.db.database import Database
from app.db.models import ProcessingJob, Submission
from app.db.repository import Repository
from app.integrations.agents.adapters import VERIFICATION_INSTRUCTIONS
from app.integrations.agents.schemas import VerificationResult
from app.integrations.sheets import GoogleSheetsService
from app.logging_setup import configure_logging
from app.modules.dkp.domain import normalize_nickname
from app.modules.dkp.verification import AgentVerificationService, InvalidAgentResult
from app.workers.krp_verify import KRPWorker

MAX_RESULT_CHARACTERS = 2_000_000


class DatabaseNotFound(RuntimeError):
    pass


class SubmissionNotFound(ValueError):
    pass


class MissingProcessingJob(ValueError):
    pass


class SubmissionIdMigrationPending(RuntimeError):
    pass


class ProvidedResultAdapter:
    """Return only the agent-supplied structured judgment; no external I/O."""

    def __init__(self, result: VerificationResult | None = None):
        self.result = result

    async def verify(self, _context):
        if self.result is None:
            raise InvalidAgentResult("Для apply требуется структурированный результат агента.")
        return self.result


def _identity_matches(submission: Submission, result: VerificationResult) -> None:
    """Reject unrelated input before claiming a job or delivering an outbox."""
    if result.submission_id != submission.public_id:
        raise InvalidAgentResult("Ответ относится к другой заявке.")
    if normalize_nickname(result.recipient_main) != normalize_nickname(submission.main_character):
        raise InvalidAgentResult("Получатель не совпадает с заявкой.")
    expected = Counter(student.normalized_nickname for student in submission.students)
    actual = Counter(normalize_nickname(student.nickname) for student in result.students)
    if expected != actual or any(count != 1 for count in actual.values()):
        raise InvalidAgentResult("Ответ должен содержать каждого заявленного ученика ровно один раз.")
    images = {str(image.id) for image in submission.images}
    for student in result.students:
        if not set(student.clan_screenshot_ids + student.contribution_screenshot_ids) <= images:
            raise InvalidAgentResult("В ответе есть ссылка на изображение вне заявки.")


def _state(submission: Submission) -> dict:
    return {
        "submission_id": submission.public_id,
        "recipient_main": submission.main_character,
        "submitted_at": submission.submitted_at.isoformat(),
        "submission_period": submission.period_title,
        "status": submission.status,
        "job": {"status": submission.job.status, "phase": submission.job.phase,
                "attempts": submission.job.attempts} if submission.job else None,
        "students": [
            {"nickname": student.nickname, "status": student.status, "verification": student.agent_result}
            for student in submission.students
        ],
    }


async def execute_command(command: str, repository: Repository, *, worker: KRPWorker | None = None,
                          submission_id: str | None = None,
                          provided_result: VerificationResult | None = None) -> dict:
    """Business orchestration; caller owns the shared process lock and resources."""
    if command == "pending":
        async with repository.database.sessions() as session:
            submissions = list(await session.scalars(
                select(Submission).outerjoin(ProcessingJob).where(
                    or_(ProcessingJob.id.is_(None), ProcessingJob.status != "done"),
                ).options(selectinload(Submission.job), selectinload(Submission.students))
                .order_by(Submission.id)
            ))
        return {"completed": True, "operation": command,
                "submissions": [_state(submission) for submission in submissions]}
    if worker is None:
        raise ValueError("Worker required")
    if command == "report":
        counts = await worker.report_daily()
        if worker.report_destination == "agent" and not counts.get("stopped"):
            return {"completed": True, "operation": command, "report": counts,
                    "destination": "agent", "counts": counts["counts"]}
        return {"completed": not bool(counts.get("stopped") or counts.get("daily_reports_pending")),
                "operation": command, "counts": counts}
    if command not in {"prepare", "apply"}:
        raise ValueError("Unknown operation")
    submission = await repository.load_submission(submission_id or "")
    if submission is None:
        raise SubmissionNotFound()
    if submission.job is None:
        raise MissingProcessingJob()
    if command == "prepare":
        context = await worker.build_context(submission)
        return {"completed": True, "operation": command, "state": _state(submission),
                "instructions": VERIFICATION_INSTRUCTIONS,
                "response_schema": VerificationResult.model_json_schema(),
                "context": context.model_dump(mode="json")}
    if provided_result is None:
        raise InvalidAgentResult("Missing result")
    _identity_matches(submission, provided_result)
    already_processed = submission.job.status == "done"
    resumed_checkpoint = submission.job.phase == "queue" and submission.agent_result is not None
    adapter = ProvidedResultAdapter(provided_result)
    worker.adapter = adapter
    worker.verification = AgentVerificationService(adapter)
    counts = await worker.run_once(submission_id=submission.public_id)
    saved = await repository.load_submission(submission.public_id)
    return {"completed": not bool(counts.get("failed") or counts.get("stopped")),
            "operation": command, "already_processed": already_processed,
            "resumed_checkpoint": resumed_checkpoint, "counts": counts,
            "state": _state(saved), "report": worker.stored_report(saved),
            "report_destination": worker.report_destination}


async def run_command(settings: Settings, command: str, *, submission_id: str | None = None,
                      raw_result: str | None = None) -> dict:
    provided_result = None
    if command == "apply":
        if raw_result is None or len(raw_result) > MAX_RESULT_CHARACTERS:
            raise InvalidAgentResult("Invalid result size")
        provided_result = VerificationResult.model_validate_json(raw_result)
        if provided_result.submission_id != submission_id:
            raise InvalidAgentResult("Ответ относится к другой заявке.")
    settings.prepare_directories()
    lock = FileLock(str(settings.data_dir / "krp-worker.lock"))
    try:
        lock.acquire(timeout=0)
    except Timeout:
        return {"completed": False, "operation": command, "busy": True}
    database = None
    bot = None
    sheets = None
    try:
        if (settings.data_dir / "submission-id-migration.pending.json").exists():
            raise SubmissionIdMigrationPending()
        database_file = make_url(settings.database_url).database
        if not database_file or database_file == ":memory:" or not Path(database_file).is_file():
            raise DatabaseNotFound()
        database = Database(settings.database_url)
        repository = Repository(database)
        worker = None
        if command != "pending":
            from aiogram import Bot

            from app.telegram.transport import TelegramTransport

            transport = None
            if command != "report" or settings.report_destination == "telegram":
                bot = Bot(settings.require_telegram())
                transport = TelegramTransport(bot)
            if command == "report":
                # A daily report should work even when Google is unavailable.
                calendar = SimpleNamespace(timezone=ZoneInfo(settings.timezone))
            else:
                sheets = GoogleSheetsService(
                    settings.google_spreadsheet_id, settings.google_credentials_file,
                    active_sheet=settings.dkp_active_sheet, timezone=settings.timezone,
                )
                calendar = sheets
            worker = KRPWorker(database, calendar, ProvidedResultAdapter(provided_result),
                               transport, data_dir=settings.data_dir,
                               admin_ids=settings.telegram_admin_ids,
                               max_image_bytes=settings.max_image_bytes,
                               report_destination=settings.report_destination)
        return await execute_command(command, repository, worker=worker,
                                     submission_id=submission_id, provided_result=provided_result)
    finally:
        if sheets is not None:
            await sheets.close()
        if bot is not None:
            await bot.session.close()
        if database is not None:
            await database.dispose()
        lock.release()


def main() -> None:
    parser = argparse.ArgumentParser(description="Prepare/apply external-agent KRP judgments without result files")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("pending", help="List unfinished processing jobs without evaluating screenshots")
    prepare = subparsers.add_parser("prepare", help="Print fresh context, image paths and result schema")
    prepare.add_argument("submission_id")
    apply = subparsers.add_parser("apply", help="Validate an agent judgment and queue manual review")
    apply.add_argument("submission_id")
    apply.add_argument("--stdin", action="store_true", required=True, help="Read VerificationResult JSON from stdin")
    subparsers.add_parser("report", help="Return the agent chat summary and saved judgments without verifying jobs")
    args = parser.parse_args()
    try:
        raw_result = sys.stdin.read(MAX_RESULT_CHARACTERS + 1) if args.command == "apply" else None
        settings = get_settings()
        configure_logging(settings.log_level)
        result = asyncio.run(run_command(settings, args.command,
                                        submission_id=getattr(args, "submission_id", None),
                                        raw_result=raw_result))
    except Exception as error:
        # Validation, auth and HTTP errors can include input values or credentials.
        result = {"completed": False, "operation": args.command, "error_type": type(error).__name__}
    print(json.dumps(result, ensure_ascii=False))
    if result.get("busy"):
        raise SystemExit(75)
    if not result["completed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
