"""Run outside polling: python -m app.workers.krp_verify.

All worker instances sharing this SQLite database MUST share DATA_DIR. A process
file lock serializes remote queue writes; SQLite transactions persist checkpoints.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
import signal
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Literal
from uuid import uuid4

from filelock import FileLock, Timeout
from sqlalchemy import func, or_, select
from sqlalchemy.orm import selectinload

from app.config import Settings, get_settings
from app.db.database import Database
from app.db.models import Image, Notification, ProcessingJob, Student, Submission, utcnow
from app.db.repository import Repository
from app.integrations.agents.adapters import (
    AgentRequiredAdapter,
    AgentResultPending,
    FileAgentAdapter,
    HTTPAgentAdapter,
)
from app.integrations.agents.schemas import (
    EvidenceImage,
    ExistingStudent,
    VerificationContext,
    VerificationResult,
)
from app.integrations.sheets import GoogleSheetsService, QueueRow, SheetsConfigurationError, SheetsError
from app.logging_setup import configure_logging
from app.modules.dkp.domain import MIN_CONTRIBUTION, normalize_nickname
from app.modules.dkp.verification import AgentVerificationService

logger = logging.getLogger(__name__)


def split_report(text: str, limit: int = 3500) -> list[str]:
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current:
                chunks.append(current.rstrip())
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            chunks.append(current.rstrip())
            current = ""
        current += line
    if current:
        chunks.append(current.rstrip())
    return chunks


def format_report(result: VerificationResult, rate: Decimal | None, *, period_title: str = "не определён",
                  submitted_at=None, active_period_title: str | None = None,
                  previous_period_last_day: bool = False,
                  existing_rows: bool = False) -> str:
    passed = sum(student.result == "pass" for student in result.students)
    reviewed = sum(student.result == "review" for student in result.students)
    failed = sum(student.result == "fail" for student in result.students)
    lines = [
        f"{result.submission_id} — {result.recipient_main}",
        f"Период: {period_title}",
        f"Подано учеников: {len(result.students)}",
        f"PASS: {passed}  REVIEW: {reviewed}  FAIL: {failed}",
    ]
    if rate is not None:
        lines.append(f"Потенциальное DKP: {passed * rate:g}")
    lines.append("")
    if active_period_title and active_period_title != period_title:
        lines.append("⚠️ Требуется решение КЛ: заявка относится к другому периоду; проверьте его закрытие и выплату.")
        if previous_period_last_day:
            lines.append("⚠️ Есть заявки, поданные в последний день предыдущего периода и обработанные сегодня. Они сохранены в периоде подачи.")
        lines.append("")
    for student in result.students:
        icon = {"pass": "✅", "review": "⚠️", "fail": "❌"}[student.result]
        amounts = []
        if student.cycle_contribution is not None:
            amounts.append(f"за цикл {student.cycle_contribution:,}".replace(",", " "))
        if student.total_contribution is not None:
            amounts.append(f"всего {student.total_contribution:,}".replace(",", " "))
        amount = ", ".join(amounts) if amounts else "вклад не определён"
        if student.result == "pass":
            detail = f"BlackWood, {amount}, дублей нет"
        elif student.result == "fail" and not student.found_in_clan_screenshot:
            detail = "не найден в составе BlackWood"
        elif student.result == "fail" and student.duplicate:
            detail = "уже засчитан ранее" if "подтверждён" in student.comment.lower() or "approved" in student.comment.lower() else "дубль в очереди"
        elif student.result == "review" and student.found_in_clan_screenshot and not student.clan_confirmed:
            detail = "ник найден, но членство в BlackWood не подтверждено"
        elif student.result == "review" and student.found_in_contribution_screenshot and not amounts:
            detail = "ник найден, но значение вклада читается неоднозначно"
        else:
            detail = student.comment or amount
        lines.append(f"{icon} {student.nickname} — {detail}")
        if student.comment and student.comment != detail:
            lines.append(f"  {student.comment}")
    if existing_rows:
        lines.extend(["", "Повторная проверка: ранее созданные строки Google Sheet сохранены.",
                      "Сверьте этот отчёт с вкладом, комментариями и ручными решениями в таблице."])
    lines.extend(["", "Статус: ждёт ручной проверки.",
                  "Результат агента не начисляет DKP. Решение принимается вручную в Google Sheet."])
    return "\n".join(lines)


async def request_retry(database: Database, public_id: str, *, recover_processing: bool = False) -> bool:
    """Schedule an explicit rerun without changing financial/manual decisions."""
    repository = Repository(database)
    async with repository.write_session() as session:
        submission = await session.scalar(select(Submission).where(Submission.public_id == public_id))
        if submission is None:
            return False
        job = await session.scalar(select(ProcessingJob).where(ProcessingJob.submission_id == submission.id))
        if job is None or (job.status == "processing" and not recover_processing):
            return False
        job.status = "pending"
        job.phase = "verification"
        job.available_at = utcnow()
        job.last_error = None
        job.locked_until = None
        job.locked_by = None
        submission.agent_result = None
        return True


async def deliver_notifications(database: Database, transport,
                                stop_event: asyncio.Event | None = None) -> int:
    """Durable at-least-once delivery. Caller must hold the shared worker lock."""
    repository = Repository(database)
    async with database.sessions() as session:
        notifications = list(await session.scalars(select(Notification).where(
            Notification.kind == "admin_report",
            Notification.retryable.is_(True),
            Notification.status.in_(("pending", "failed")),
            Notification.available_at <= utcnow(),
        ).order_by(Notification.id)))
    delivered = 0
    for notification in notifications:
        if stop_event is not None and stop_event.is_set():
            break
        try:
            await transport.send_message(notification.chat_id, notification.text)
        except Exception as error:
            async with repository.write_session() as session:
                saved = await session.get(Notification, notification.id)
                saved.attempts += 1
                saved.status = "failed"
                saved.last_error = type(error).__name__
                saved.available_at = utcnow() + timedelta(seconds=min(3600, 30 * 2 ** min(saved.attempts, 7)))
            logger.warning("Administrator report delivery failed notification_id=%s error=%s",
                           notification.id, type(error).__name__)
        else:
            async with repository.write_session() as session:
                saved = await session.get(Notification, notification.id)
                saved.attempts += 1
                saved.status = "sent"
                saved.sent_at = utcnow()
                saved.last_error = None
            delivered += 1
    return delivered


class KRPWorker:
    def __init__(self, database, sheets, adapter, transport, *, data_dir: Path,
                 admin_ids: list[int], max_image_bytes: int = 20_000_000,
                 report_destination: Literal["agent", "telegram"] = "agent"):
        self.database = database
        self.repository = Repository(database)
        self.sheets = sheets
        self.adapter = adapter
        self.verification = AgentVerificationService(adapter)
        self.transport = transport
        self.data_dir = data_dir.resolve()
        self.admin_ids = admin_ids
        self.max_image_bytes = max_image_bytes
        if report_destination not in {"agent", "telegram"}:
            raise ValueError("Unknown report destination")
        self.report_destination = report_destination
        self.completed_reports: dict[str, str] = {}

    async def _images(self, submission: Submission) -> list[EvidenceImage]:
        result = []
        folder = self.data_dir / "submissions" / submission.public_id
        folder.mkdir(parents=True, exist_ok=True)
        for item in submission.images:
            path = Path(item.local_path).resolve() if item.local_path else folder / f"{item.id}.image"
            if not path.is_relative_to(self.data_dir):
                raise ValueError("Image path is outside DATA_DIR")
            if not path.is_file():
                temporary = path.with_suffix(path.suffix + ".part")
                try:
                    await self.transport.download_file(item.telegram_file_id, temporary)
                    if temporary.stat().st_size > self.max_image_bytes:
                        raise ValueError("Image exceeds MAX_IMAGE_BYTES")
                    temporary.replace(path)
                finally:
                    temporary.unlink(missing_ok=True)
            if path.stat().st_size > self.max_image_bytes:
                raise ValueError("Image exceeds MAX_IMAGE_BYTES")
            if item.local_path != str(path):
                async with self.repository.write_session() as session:
                    saved = await session.get(Image, item.id)
                    saved.local_path = str(path)
            result.append(EvidenceImage(
                image_id=str(item.id), telegram_file_id=item.telegram_file_id,
                telegram_file_unique_id=item.telegram_file_unique_id,
                local_path=str(path), media_group_id=item.media_group_id,
            ))
        return result

    async def build_context(self, submission: Submission) -> VerificationContext:
        active_period = await self.sheets.get_active_period()
        period = await self.sheets.get_period(submission.period_title)
        submitted_day = submission.submitted_at.astimezone(self.sheets.timezone).date()
        if period.start != submission.period_start or not period.start <= submitted_day < period.end:
            raise SheetsConfigurationError(
                "Дата подачи не согласуется с сохранённым DKP-периодом. "
                "Требуется ручной разбор; заявка не перенесена в другой период."
            )
        registry = await self.sheets.get_student_registry()
        current_user = await self.repository.get_user(submission.user.telegram_user_id)
        existing = [ExistingStudent(submission_id=item.submission_id,
                                    nickname=item.nickname, status=item.status) for item in registry]
        async with self.database.sessions() as session:
            records = await session.execute(select(Submission.public_id, Student.nickname, Student.status)
                                            .join(Student, Student.submission_id == Submission.id)
                                            .where(Student.status.in_(("pending", "approved"))))
            existing.extend(ExistingStudent(submission_id=public_id, nickname=nickname, status=status)
                            for public_id, nickname, status in records)
        return VerificationContext(
            submission_id=submission.public_id,
            telegram_user_id=submission.user.telegram_user_id,
            telegram_username=submission.user.telegram_username,
            telegram_binding_active=bool(current_user and current_user.active),
            current_bound_main=current_user.main_character if current_user else None,
            recipient_main=submission.main_character,
            submitted_at=submission.created_at.isoformat(),
            submission_period=submission.period_title,
            active_period=active_period.title,
            submission_period_start=submission.period_start.isoformat(),
            submission_period_end=period.end.isoformat(),
            active_period_start=active_period.start.isoformat(),
            # A different active period does not prove closure or payment.
            submission_period_closed=False,
            submission_dkp_roster=list(period.roster),
            current_dkp_roster=list(active_period.roster),
            students=[student.nickname for student in submission.students],
            images=await self._images(submission),
            existing_students=existing,
        )

    async def _claim(self, public_id: str) -> Submission | None:
        async with self.repository.write_session() as session:
            submission = await session.scalar(select(Submission).where(Submission.public_id == public_id))
            job = await session.scalar(select(ProcessingJob).where(ProcessingJob.submission_id == submission.id))
            if job.status == "done":
                return None
            job.status = "processing"
            job.attempts += 1
            job.locked_by = uuid4().hex
            job.locked_until = utcnow() + timedelta(hours=2)
            job.last_error = None
            if submission.status in {"pending", "processing", "awaiting_review"}:
                submission.status = "processing"
        return await self.repository.load_submission(public_id)

    async def _checkpoint(self, submission: Submission, result: VerificationResult) -> None:
        by_key = {normalize_nickname(item.nickname): item for item in result.students}
        async with self.repository.write_session() as session:
            saved = await session.get(Submission, submission.id)
            saved.agent_result = result.model_dump(mode="json")
            saved.agent_run_id = submission.job.locked_by
            saved.agent_processed_at = saved.agent_processed_at or utcnow()
            students = await session.scalars(select(Student).where(Student.submission_id == submission.id))
            for student in students:
                item = by_key[student.normalized_nickname]
                student.detected_cycle_contribution = item.cycle_contribution
                student.detected_total_contribution = item.total_contribution
                student.agent_result = item.model_dump(mode="json")
                student.agent_comment = item.comment
                # Deliberately leave pending/approved/rejected untouched.
            job = await session.get(ProcessingJob, submission.job.id)
            job.phase = "queue"

    async def _complete(self, submission: Submission, report: str) -> None:
        async with self.repository.write_session() as session:
            saved = await session.get(Submission, submission.id)
            statuses = set(await session.scalars(select(Student.status).where(Student.submission_id == saved.id)))
            saved.status = "awaiting_review" if "pending" in statuses else (
                next(iter(statuses)) if len(statuses) == 1 else "mixed")
            job = await session.get(ProcessingJob, submission.job.id)
            job.status = "done"
            job.phase = "complete"
            job.locked_until = None
            job.locked_by = None
            for chat_id in self.admin_ids if self.report_destination == "telegram" else ():
                for part, text in enumerate(split_report(report)):
                    key = f"krp:{submission.public_id}:{saved.agent_run_id}:{chat_id}:{part}"
                    exists = await session.scalar(select(Notification.id).where(Notification.dedupe_key == key))
                    if exists is None:
                        session.add(Notification(dedupe_key=key, chat_id=chat_id, text=text))
        self.completed_reports[submission.public_id] = report

    async def process(self, public_id: str, *, export_only: bool = False) -> str:
        submission = await self.repository.load_submission(public_id)
        if submission is None:
            raise ValueError("Unknown submission")
        if export_only:
            context = await self.build_context(submission)
            await FileAgentAdapter(self.data_dir).export(context)
            return "exported"
        submission = await self._claim(public_id)
        if submission is None:
            return "skipped"
        logger.info("Processing submission_id=%s", public_id)
        try:
            context = await self.build_context(submission)
            if submission.job.phase == "queue" and submission.agent_result:
                result = VerificationResult.model_validate(submission.agent_result)
            else:
                result = await self.adapter.verify(context)
            # The provider can be slow. Re-read both rosters and duplicate state
            # immediately before checkpoint/write, using the same period resolver.
            context = await self.build_context(submission)
            result = self.verification.validate(context, result)
            await self._checkpoint(submission, result)
            submission = await self.repository.load_submission(public_id)
            rules = await self.sheets.get_rules()
            if rules.krp_minimum != MIN_CONTRIBUTION:
                raise ValueError(f"Google Sheet contribution threshold must equal {MIN_CONTRIBUTION}")
            rows = []
            for student in result.students:
                values = [v for v in (student.cycle_contribution, student.total_contribution) if v is not None]
                who = f"{submission.user.telegram_user_id}"
                if submission.user.telegram_username:
                    who += f" (@{submission.user.telegram_username})"
                detected = []
                if student.cycle_contribution is not None:
                    detected.append(f"за цикл {student.cycle_contribution}")
                if student.total_contribution is not None:
                    detected.append(f"всего {student.total_contribution}")
                evidence_comment = f"Вклад: {', '.join(detected)}. " if detected else ""
                rows.append(QueueRow(
                    submission_id=public_id,
                    submitted_at=submission.created_at,
                    recipient_main=submission.main_character,
                    nickname=student.nickname,
                    contribution=max(values) if values else None,
                    submitted_by=who,
                    source=f"{public_id}; получено {submission.created_at.isoformat()}",
                    comment=f"[{student.result}] {evidence_comment}{student.comment}".strip(),
                    period_title=submission.period_title,
                ))
            await self.sheets.ensure_queue_rows(rows)
            existing_rows = any(
                item.submission_id == public_id and item.status in {"На проверке", "Подтверждено", "Отклонено"}
                for item in context.existing_students
            )
            await self._complete(submission, format_report(
                result, rules.krp_dkp, period_title=submission.period_title,
                submitted_at=submission.created_at,
                active_period_title=context.active_period,
                previous_period_last_day=(
                    context.submission_period != context.active_period and bool(context.submission_period_end)
                    and submission.created_at.astimezone(self.sheets.timezone).date().isoformat()
                    == (date.fromisoformat(context.submission_period_end) - timedelta(days=1)).isoformat()
                ),
                existing_rows=existing_rows,
            ))
            logger.info("Queued for manual review submission_id=%s", public_id)
            return "processed"
        except AgentResultPending:
            async with self.repository.write_session() as session:
                job = await session.get(ProcessingJob, submission.job.id)
                job.status = "pending"
                job.available_at = utcnow() + timedelta(minutes=5)
                job.locked_by = None
                job.locked_until = None
                saved = await session.get(Submission, submission.id)
                if saved.status == "processing":
                    saved.status = "pending"
            logger.info("Awaiting external agent result submission_id=%s", public_id)
            return "waiting"
        except Exception as error:
            async with self.repository.write_session() as session:
                job = await session.get(ProcessingJob, submission.job.id)
                job.status = "failed"
                job.last_error = str(error)[:1500] if isinstance(error, SheetsError) else type(error).__name__
                job.available_at = utcnow() + timedelta(seconds=min(3600, 30 * 2 ** min(job.attempts, 7)))
                job.locked_by = None
                job.locked_until = None
                saved = await session.get(Submission, submission.id)
                if saved.status == "processing":
                    saved.status = "pending"
                if isinstance(error, SheetsConfigurationError) and self.report_destination == "telegram":
                    # Configuration/period readiness needs a human action, not
                    # just another background retry. The sanitized diagnostic is
                    # stable, so repeated failures do not spam administrators.
                    diagnostic = str(error)[:500]
                    digest = hashlib.sha256(diagnostic.encode("utf-8")).hexdigest()[:24]
                    alert = (
                        f"⚠️ КРП {submission.public_id} — {submission.main_character}\n"
                        f"Исходный период: {submission.period_title}\n"
                        f"Дата подачи: {submission.submitted_at.isoformat()}\n\n"
                        f"{diagnostic}\n\n"
                        "Экспорт в очередь не завершён; требуется ручной разбор. Дата не перенесена."
                    )
                    for chat_id in self.admin_ids:
                        key = f"krp-error:{submission.public_id}:{type(error).__name__}:{digest}:{chat_id}"
                        exists = await session.scalar(select(Notification.id).where(Notification.dedupe_key == key))
                        if exists is None:
                            session.add(Notification(dedupe_key=key, chat_id=chat_id, text=alert))
            diagnostic = str(error) if isinstance(error, SheetsError) else type(error).__name__
            logger.error("Processing failed submission_id=%s error=%s", public_id, diagnostic)
            return "failed"

    async def _queue_daily_report(self, report_date: date | None = None) -> dict[str, int]:
        report_date = report_date or datetime.now(UTC).astimezone(self.sheets.timezone).date()
        day_start = datetime.combine(report_date, datetime.min.time(), tzinfo=self.sheets.timezone).astimezone(UTC)
        day_end = datetime.combine(report_date + timedelta(days=1), datetime.min.time(),
                                   tzinfo=self.sheets.timezone).astimezone(UTC)
        async with self.database.sessions() as session:
            # Agent application and reporting run as separate CLI commands.
            # Count persisted completions rather than this invocation's work.
            # agent_processed_at is the first checkpoint, while a later retry
            # can finish the job today; job.updated_at records that completion.
            completed_today = await session.scalar(
                select(func.count(Submission.id)).join(ProcessingJob).where(
                    ProcessingJob.status == "done", Submission.agent_processed_at.is_not(None),
                    ProcessingJob.updated_at >= day_start, ProcessingJob.updated_at < day_end,
                )
            )
            remaining_by_status = dict((await session.execute(
                select(ProcessingJob.status, func.count(ProcessingJob.id))
                .where(ProcessingJob.status.in_(("pending", "processing", "failed")))
                .group_by(ProcessingJob.status)
            )).all())
        remaining = sum(remaining_by_status.values())
        lines = [
            f"Ежедневная проверка КРП за {report_date:%d.%m.%Y}",
            f"Заявок завершено за день: {completed_today}",
            f"Незавершённых заявок в очереди: {remaining}",
        ]
        if remaining_by_status.get("failed"):
            lines.append(f"Из них ожидают повторной попытки после ошибки: {remaining_by_status['failed']}")
        if remaining == 0:
            lines.append("Необработанных заявок нет.")
        lines.extend(["", "Статус: решения и начисление остаются за КЛ."])
        async with self.repository.write_session() as session:
            for chat_id in self.admin_ids if self.report_destination == "telegram" else ():
                key = f"krp-daily:{report_date.isoformat()}:{chat_id}"
                exists = await session.scalar(select(Notification.id).where(Notification.dedupe_key == key))
                if exists is None:
                    session.add(Notification(dedupe_key=key, chat_id=chat_id, text="\n".join(lines)))
        return {"completed_today": completed_today, "outstanding": remaining}

    async def agent_report(self) -> dict:
        """Read SQLite for the agent's chat; no notifications, Google or mutation.

        Include earlier awaiting-review submissions even on a day with no new
        jobs. Potential DKP is omitted because the current rate is not in SQLite.
        """
        now = datetime.now(UTC)
        report_date = now.astimezone(self.sheets.timezone).date()
        day_start = datetime.combine(report_date, datetime.min.time(), tzinfo=self.sheets.timezone).astimezone(UTC)
        day_end = datetime.combine(report_date + timedelta(days=1), datetime.min.time(),
                                   tzinfo=self.sheets.timezone).astimezone(UTC)
        async with self.database.sessions() as session:
            submissions = list(await session.scalars(
                select(Submission).options(selectinload(Submission.job), selectinload(Submission.students))
                .order_by(Submission.id)
            ))
        completed_today = outstanding = awaiting_review = 0
        items = []
        verdicts = {"pass": 0, "review": 0, "fail": 0}
        for submission in submissions:
            job = submission.job
            completed = bool(job and job.status == "done" and submission.agent_processed_at
                             and day_start <= job.updated_at < day_end)
            unfinished = job is None or job.status != "done"
            manual = submission.status == "awaiting_review"
            completed_today += int(completed)
            outstanding += int(unfinished)
            awaiting_review += int(manual)
            if not (completed or unfinished or manual):
                continue
            students = [{"nickname": student.nickname, "status": student.status,
                         "verification": student.agent_result} for student in submission.students]
            for student in submission.students:
                verdict = (student.agent_result or {}).get("result")
                if verdict in verdicts:
                    verdicts[verdict] += 1
            report = self.stored_report(submission)
            items.append({
                "submission_id": submission.public_id, "recipient_main": submission.main_character,
                "submitted_at": submission.submitted_at.isoformat(), "submission_period": submission.period_title,
                "status": submission.status, "completed_today": completed,
                "job": {"status": job.status, "phase": job.phase, "attempts": job.attempts,
                        "last_error": job.last_error} if job else None,
                "students": students, "report_text": report,
            })
        lines = [f"Ежедневная проверка КРП за {report_date:%d.%m.%Y}",
                 f"Заявок завершено за день: {completed_today}",
                 f"Незавершённых заявок в очереди: {outstanding}",
                 f"Ждут ручного решения КЛ: {awaiting_review}"]
        if not outstanding:
            lines.append("Необработанных заявок нет.")
        lines.extend(["", "Статус: решения и начисление остаются за КЛ."])
        summary = "\n".join(lines)
        return {"destination": "agent", "report_date": report_date.isoformat(),
                "timezone": str(self.sheets.timezone), "generated_at": now.isoformat(),
                "counts": {"completed_today": completed_today, "outstanding": outstanding,
                           "awaiting_review": awaiting_review},
                "student_results_in_report": verdicts, "summary_text": summary,
                "submissions": items,
                "text": "\n\n".join([summary, *(item["report_text"] for item in items)])}

    def stored_report(self, submission: Submission) -> str:
        """Render saved evidence and distinguish verification from queue completion."""
        job = submission.job
        if (job and job.status == "done" and submission.status == "awaiting_review"
                and submission.public_id in self.completed_reports):
            return self.completed_reports[submission.public_id]
        header = (f"{submission.public_id} — {submission.main_character}\n"
                  f"Период подачи: {submission.period_title}\n"
                  f"Статус заявки: {submission.status}\n"
                  f"Обработка: {job.status if job else 'нет задания'}")
        if job and job.last_error:
            header += f"\nОшибка: {job.last_error}"
        if submission.agent_result:
            result = VerificationResult.model_validate(submission.agent_result)
            if not job or job.status != "done":
                header += "\nЗапись в Google Sheet не завершена; результат проверки сохранён."
                # Do not imply the queue is ready simply because vision is done.
                details = "\n".join(f"{s.nickname}: {s.result} — {s.comment}" for s in result.students)
                return header + "\n" + details
            report = format_report(result, None, period_title=submission.period_title)
            if submission.status != "awaiting_review":
                report = report.replace("Статус: ждёт ручной проверки.",
                                        "Статус: ручное решение уже принято в Google Sheet.")
            return header + "\n\n" + report
        return header + "\nПроверка агентом ещё не завершена."

    async def report_daily(self, *, stop_event: asyncio.Event | None = None) -> dict:
        """Queue/deliver the daily SQLite summary; never verify or query Sheets.

        Like run_once, callers must hold the shared worker file lock.
        """
        if stop_event is not None and stop_event.is_set():
            return {"stopped": 1}
        if self.report_destination == "agent":
            return await self.agent_report()
        report_date = datetime.now(UTC).astimezone(self.sheets.timezone).date()
        counts = await self._queue_daily_report(report_date)
        counts["notifications_sent"] = await deliver_notifications(self.database, self.transport, stop_event)
        # An already delivered report and a failed/backed-off send both yield
        # notifications_sent=0. Report actual outbox state so the external agent
        # cannot mistake a Telegram failure for confirmed delivery.
        keys = {f"krp-daily:{report_date.isoformat()}:{chat_id}" for chat_id in self.admin_ids}
        async with self.database.sessions() as session:
            sent = await session.scalar(select(func.count(Notification.id)).where(
                Notification.dedupe_key.in_(keys), Notification.status == "sent",
            ))
        counts["daily_reports_sent"] = sent
        counts["daily_reports_pending"] = len(keys) - sent
        return counts

    async def run_once(self, *, submission_id: str | None = None, export_only: bool = False,
                       maintenance_only: bool = False,
                       daily_report: bool = False,
                       stop_event: asyncio.Event | None = None) -> dict[str, int]:
        if stop_event is not None and stop_event.is_set():
            return {"stopped": 1}
        previously_sent = 0
        if not export_only and self.report_destination == "telegram":
            previously_sent = await deliver_notifications(self.database, self.transport, stop_event)
        if stop_event is not None and stop_event.is_set():
            return {"stopped": 1, "notifications_sent": previously_sent}
        await self.repository.sync_decisions(await self.sheets.get_queue_decisions())
        counts: dict[str, int] = {}
        if submission_id:
            targets = [submission_id]
        else:
            async with self.database.sessions() as session:
                query = select(Submission.public_id).join(ProcessingJob).where(
                    or_(ProcessingJob.status == "processing", (
                        ProcessingJob.status.in_(("pending", "failed"))
                        & (ProcessingJob.available_at <= utcnow())
                    ))
                ).order_by(Submission.id)
                if maintenance_only:
                    query = query.where(ProcessingJob.attempts > 0)
                if isinstance(self.adapter, AgentRequiredAdapter) and not export_only:
                    # Await agent input without repeatedly claiming vision jobs.
                    # Recovery of an already validated queue checkpoint remains
                    # safe and does not require another vision run.
                    query = query.where(ProcessingJob.phase == "queue")
                targets = list(await session.scalars(query))
        for public_id in targets:
            if stop_event is not None and stop_event.is_set():
                counts["stopped"] = 1
                break
            status = await self.process(public_id, export_only=export_only)
            counts[status] = counts.get(status, 0) + 1
        stopping = stop_event is not None and stop_event.is_set()
        if stopping:
            counts["stopped"] = 1
        if daily_report and not export_only and not stopping:
            counts.update(await self._queue_daily_report())
        if not export_only and not stopping and self.report_destination == "telegram":
            counts["notifications_sent"] = previously_sent + await deliver_notifications(
                self.database, self.transport, stop_event)
        elif previously_sent:
            counts["notifications_sent"] = previously_sent
        return counts


async def run_worker(settings: Settings, *, submission_id: str | None = None,
                     retry: bool = False, export_only: bool = False,
                     maintenance_only: bool = False,
                     daily_report: bool = False,
                     stop_event: asyncio.Event | None = None) -> dict[str, int]:
    from aiogram import Bot

    from app.telegram.transport import TelegramTransport

    settings.prepare_directories()
    lock = FileLock(str(settings.data_dir / "krp-worker.lock"))
    try:
        lock.acquire(timeout=0)
    except Timeout:
        logger.info("Another worker holds the lock")
        return {"busy": 1}
    database = None
    bot = None
    sheets = None
    try:
        if (settings.data_dir / "submission-id-migration.pending.json").exists():
            raise RuntimeError("Submission ID migration incomplete")
        database = Database(settings.database_url)
        bot = Bot(settings.require_telegram())
        sheets = GoogleSheetsService(
            settings.google_spreadsheet_id, settings.google_credentials_file,
            active_sheet=settings.dkp_active_sheet, timezone=settings.timezone,
        )
        if retry:
            if not submission_id:
                raise ValueError("--retry requires --submission")
            # Holding the global process lock proves no conforming worker remains
            # alive, so a processing checkpoint left by a crash can be recovered.
            if not await request_retry(database, submission_id, recover_processing=True):
                raise ValueError("Submission not found or currently processing")
            if settings.agent_provider == "files":
                previous = settings.data_dir / "agent" / "output" / f"{submission_id}.json"
                if previous.is_file():
                    previous.replace(previous.with_suffix(f".{uuid4().hex}.previous.json"))
        adapter = AgentRequiredAdapter()
        if settings.agent_provider == "files":
            adapter = FileAgentAdapter(settings.data_dir)
        elif settings.agent_provider == "http":
            if not settings.agent_endpoint:
                raise ValueError("AGENT_ENDPOINT is required for HTTP provider")
            adapter = HTTPAgentAdapter(
                settings.agent_endpoint,
                api_key=settings.agent_api_key.get_secret_value() if settings.agent_api_key else None,
                timeout=settings.agent_timeout_seconds,
            )
        worker = KRPWorker(database, sheets, adapter, TelegramTransport(bot),
                           data_dir=settings.data_dir, admin_ids=settings.telegram_admin_ids,
                           max_image_bytes=settings.max_image_bytes,
                           report_destination=settings.report_destination)
        return await worker.run_once(submission_id=submission_id, export_only=export_only,
                                     maintenance_only=maintenance_only, daily_report=daily_report,
                                     stop_event=stop_event)
    finally:
        if sheets is not None:
            await sheets.close()
        if bot is not None:
            await bot.session.close()
        if database is not None:
            await database.dispose()
        lock.release()


async def _run_cli(settings: Settings, args: argparse.Namespace) -> dict[str, int]:
    """SIGTERM requests a checkpointed stop, rather than killing an HTTP write."""
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed = []
    fallback = {}
    for name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, name)
        try:
            loop.add_signal_handler(sig, stop_event.set)
            installed.append(sig)
        except (NotImplementedError, RuntimeError):
            # Windows' ProactorEventLoop does not implement add_signal_handler.
            fallback[sig] = signal.getsignal(sig)
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop_event.set))
    try:
        return await run_worker(settings, submission_id=args.submission, retry=args.retry,
                                export_only=args.export_only, maintenance_only=args.maintenance_only,
                                daily_report=args.daily_report,
                                stop_event=stop_event)
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)
        for sig, handler in fallback.items():
            signal.signal(sig, handler)


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify KRP submissions and queue manual review")
    parser.add_argument("--submission", help="Public submission ID")
    parser.add_argument("--retry", action="store_true", help="Explicitly rerun this submission")
    parser.add_argument("--export-only", action="store_true", help="Export context/schema without verification or queue writes")
    parser.add_argument("--maintenance-only", action="store_true", help="Sync manual decisions/outbox and retry previously attempted jobs only")
    parser.add_argument("--daily-report", action="store_true", help="Send the daily admin summary after a scheduled batch")
    args = parser.parse_args()
    if args.retry and not args.submission:
        parser.error("--retry requires --submission")
    if args.retry and args.export_only:
        parser.error("--retry and --export-only are mutually exclusive")
    if args.maintenance_only and (args.submission or args.retry or args.export_only or args.daily_report):
        parser.error("--maintenance-only cannot be combined with --submission, --retry, --export-only or --daily-report")
    if args.daily_report and (args.submission or args.retry or args.export_only):
        parser.error("--daily-report is only for scheduled batch runs")
    settings = get_settings()
    configure_logging(settings.log_level)
    counts = asyncio.run(_run_cli(settings, args))
    logger.info("Worker finished: %s", counts)
    if counts.get("failed"):
        raise SystemExit(1)
    if counts.get("busy"):
        raise SystemExit(75)


if __name__ == "__main__":
    main()
