import io
import json
from datetime import timedelta

import pytest
from filelock import FileLock
from pydantic import ValidationError
from sqlalchemy import select
from test_verification import make_result, make_student
from test_verification import setup_worker as setup_worker

from app.config import Settings
from app.db.models import Notification, ProcessingJob, Submission, utcnow
from app.integrations.agents.schemas import VerificationContext
from app.integrations.sheets import QueueRecord, SheetsConfigurationError
from app.modules.dkp.verification import InvalidAgentResult
from app.workers import krp_agent
from app.workers.krp_verify import KRPWorker, run_worker


def judgment(prepared, **student_changes):
    context = VerificationContext.model_validate(prepared["context"])
    return make_result(context, students=[make_student(
        nickname=name, clan_screenshot_ids=[context.images[0].image_id],
        contribution_screenshot_ids=[context.images[1].image_id], **student_changes,
    ) for name in context.students])


async def prepare(worker, submission):
    return await krp_agent.execute_command("prepare", worker.repository, worker=worker,
                                          submission_id=submission.public_id)


async def apply(worker, submission, result):
    return await krp_agent.execute_command("apply", worker.repository, worker=worker,
                                          submission_id=submission.public_id, provided_result=result)


async def test_prepare_returns_fresh_context_images_and_schema_without_interchange_files(setup_worker):
    worker, submission, adapter, sheets, transport = setup_worker
    prepared = await prepare(worker, submission)
    assert prepared["completed"]
    assert prepared["context"]["submission_id"] == submission.public_id
    assert prepared["context"]["submission_dkp_roster"] == ["TokyoDance"]
    assert prepared["context"]["current_dkp_roster"] == ["TokyoDance"]
    assert prepared["context"]["submitted_at"] == submission.submitted_at.isoformat()
    assert prepared["context"]["nickname_comparison"] == "unicode_nfkc_casefold"
    assert len(prepared["context"]["images"]) == 2
    assert all(image["local_path"].startswith(str(worker.data_dir)) for image in prepared["context"]["images"])
    assert "students" in prepared["response_schema"]["required"]
    assert "no authority to approve" in prepared["instructions"]
    assert not (worker.data_dir / "agent").exists()
    assert adapter.calls == 0
    assert not sheets.rows and not transport.messages
    assert (await worker.repository.load_submission(submission.public_id)).job.attempts == 0


async def test_cli_accepts_case_variants_and_exports_original_cyrillic_student_once(setup_worker):
    worker, original, _adapter, sheets, transport = setup_worker
    await worker.repository.bind("123", "Hardman")
    submission, _, _ = await worker.repository.finalize(
        123, ["Твинхарда1"],
        [dict(telegram_file_id=f"hardman-f{i}", telegram_file_unique_id=f"hardman-u{i}") for i in (1, 2)],
        original.period_title, original.period_start, "hardman-case-draft",
        expected_main="hardman", canonical_main="HardMan", submitted_at=original.submitted_at,
    )
    sheets.period = type(sheets.period)(
        sheets.period.title, sheets.period.start, sheets.period.end, ("HARDMAN",),
    )
    prepared = await prepare(worker, submission)
    assert prepared["context"]["recipient_main"] == "HardMan"
    assert prepared["context"]["current_bound_main"] == "Hardman"
    assert prepared["context"]["students"] == ["Твинхарда1"]
    result = judgment(prepared, cycle_contribution=11000)
    result.recipient_main = "hArDmAn"
    result.students[0].nickname = "твинхарда1"

    first = await apply(worker, submission, result)
    assert first["completed"] and first["counts"]["processed"] == 1
    student = first["state"]["students"][0]
    assert student["nickname"] == student["verification"]["nickname"] == "Твинхарда1"
    assert student["verification"]["result"] == "pass"
    assert student["status"] == "pending"  # Judgment must not approve the ledger.
    queued = next(iter(sheets.rows.values()))
    assert queued.nickname == "Твинхарда1" and queued.recipient_main == "HardMan"
    assert queued.submitted_at == original.submitted_at

    result.recipient_main = "HARDMAN"
    result.students[0].nickname = "ТВИНХАРДА1"
    repeated = await apply(worker, submission, result)
    assert repeated["already_processed"] and repeated["counts"]["skipped"] == 1
    assert len(sheets.rows) == len(transport.messages) == 1
    assert (await worker.repository.load_submission(submission.public_id)).job.attempts == 1


async def test_apply_revalidates_current_state_and_preserves_manual_approval_on_repeat(setup_worker):
    worker, submission, _adapter, sheets, transport = setup_worker
    prepared = await prepare(worker, submission)
    result = judgment(prepared)
    first = await apply(worker, submission, result)
    assert first["completed"] and not first["already_processed"]
    assert first["counts"]["processed"] == 1
    assert first["state"]["students"][0]["status"] == "pending"
    assert first["state"]["students"][0]["verification"]["result"] == "pass"
    assert len(sheets.rows) == 1 and len(transport.messages) == 1
    assert not (worker.data_dir / "agent").exists()

    async def manual_decision():
        return [QueueRecord(submission.public_id, "Twink1", "Подтверждено", "TokyoDance", 2)]

    sheets.get_queue_decisions = manual_decision
    # A repeated apply is not an implicit --retry, even if its new judgment differs.
    changed_result = judgment(prepared, result="fail")
    repeated = await apply(worker, submission, changed_result)
    assert repeated["already_processed"]
    assert repeated["counts"]["skipped"] == 1
    assert repeated["state"]["students"][0]["status"] == "approved"
    assert repeated["state"]["students"][0]["verification"]["result"] == "pass"
    assert len(sheets.rows) == 1 and len(transport.messages) == 1
    assert (await worker.repository.load_submission(submission.public_id)).job.attempts == 1


async def test_apply_uses_fresh_eligibility_instead_of_prepared_snapshot(setup_worker):
    worker, submission, _adapter, sheets, _transport = setup_worker
    prepared = await prepare(worker, submission)
    sheets.period = type(sheets.period)(sheets.period.title, sheets.period.start, sheets.period.end, ())
    applied = await apply(worker, submission, judgment(prepared))
    assert applied["completed"]
    assert applied["state"]["students"][0]["verification"]["result"] == "fail"
    assert not (await worker.repository.load_submission(submission.public_id)).agent_result["recipient_eligible"]
    assert applied["state"]["students"][0]["status"] == "pending"
    assert next(iter(sheets.rows.values())).submitted_at == submission.submitted_at


async def test_apply_partial_screenshot_evidence_stays_review(setup_worker):
    worker, submission, _adapter, sheets, _transport = setup_worker
    prepared = await prepare(worker, submission)
    result = judgment(prepared, found_in_clan_screenshot=False, clan_confirmed=False, result="review")
    applied = await apply(worker, submission, result)
    assert applied["state"]["students"][0]["verification"]["result"] == "review"
    assert applied["state"]["students"][0]["status"] == "pending"
    assert next(iter(sheets.rows.values())).comment.startswith("[review]")


async def test_apply_command_parses_stdin_json_and_closes_live_resources(setup_worker, monkeypatch):
    worker, submission, _adapter, sheets, transport = setup_worker
    prepared = await prepare(worker, submission)
    settings = Settings(_env_file=None, data_dir=worker.data_dir,
                        database_url=str(worker.database.engine.url),
                        telegram_bot_token="123456:placeholder-for-test", telegram_admin_ids=[999],
                        report_destination="telegram")
    closed = []

    class Session:
        async def close(self):
            closed.append("telegram")

    class Bot:
        def __init__(self, _token):
            self.session = Session()

    async def close_sheets():
        closed.append("sheets")

    monkeypatch.setattr("aiogram.Bot", Bot)
    monkeypatch.setattr("app.telegram.transport.TelegramTransport", lambda _bot: transport)
    monkeypatch.setattr(krp_agent, "GoogleSheetsService", lambda *_args, **_kwargs: sheets)
    monkeypatch.setattr(sheets, "close", close_sheets, raising=False)
    applied = await krp_agent.run_command(settings, "apply", submission_id=submission.public_id,
                                          raw_result=judgment(prepared).model_dump_json())
    assert applied["completed"] and applied["counts"]["processed"] == 1
    assert set(closed) == {"telegram", "sheets"}
    assert len(sheets.rows) == len(transport.messages) == 1
    with FileLock(str(worker.data_dir / "krp-worker.lock"), timeout=0):
        pass


@pytest.mark.parametrize("change", ["submission", "recipient", "students", "image"])
async def test_apply_rejects_identity_or_evidence_before_claim_and_notification(setup_worker, change):
    worker, submission, _adapter, sheets, transport = setup_worker
    prepared = await prepare(worker, submission)
    result = judgment(prepared)
    if change == "submission":
        result.submission_id = "CRP-OTHER"
    elif change == "recipient":
        result.recipient_main = "OtherMain"
    elif change == "students":
        result.students.append(result.students[0].model_copy())
    else:
        result.students[0].clan_screenshot_ids = ["unrelated-image"]
    with pytest.raises(InvalidAgentResult):
        await apply(worker, submission, result)
    saved = await worker.repository.load_submission(submission.public_id)
    assert saved.job.attempts == 0 and saved.agent_result is None
    assert not sheets.rows and not transport.messages


async def test_apply_resumes_existing_queue_checkpoint_without_replacing_judgment(setup_worker):
    worker, submission, _adapter, sheets, _transport = setup_worker
    prepared = await prepare(worker, submission)
    sheets.fail_after_write = True
    first = await apply(worker, submission, judgment(prepared))
    assert not first["completed"]
    assert first["state"]["job"]["phase"] == "queue"
    resumed = await apply(worker, submission, judgment(prepared, result="fail"))
    assert resumed["completed"] and resumed["resumed_checkpoint"]
    assert resumed["state"]["students"][0]["verification"]["result"] == "pass"
    assert len(sheets.rows) == 1


async def test_pending_lists_unfinished_jobs_even_when_backoff_is_not_due(setup_worker):
    worker, submission, adapter, sheets, transport = setup_worker
    async with worker.repository.write_session() as session:
        job = await session.get(ProcessingJob, submission.job.id)
        job.status = "failed"
        job.phase = "queue"
        job.attempts = 4
        job.available_at = utcnow() + timedelta(days=1)
    listed = await krp_agent.execute_command("pending", worker.repository)
    assert listed["submissions"][0]["job"] == {"status": "failed", "phase": "queue", "attempts": 4}
    assert listed["submissions"][0]["submission_id"] == submission.public_id
    assert adapter.calls == 0 and not sheets.rows and not transport.messages
    async with worker.repository.write_session() as session:
        job = await session.get(ProcessingJob, submission.job.id)
        job.status = "done"
    assert (await krp_agent.execute_command("pending", worker.repository))["submissions"] == []


async def test_report_only_sends_daily_summary_without_verification_or_google_calls(setup_worker):
    worker, submission, adapter, sheets, transport = setup_worker

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("report must not read Google or verify")

    sheets.get_queue_decisions = sheets.get_active_period = sheets.get_student_registry = forbidden
    adapter.verify = forbidden
    first = await krp_agent.execute_command("report", worker.repository, worker=worker)
    repeated = await krp_agent.execute_command("report", worker.repository, worker=worker)
    assert first["counts"]["notifications_sent"] == 1
    assert repeated["counts"]["notifications_sent"] == 0
    assert len(transport.messages) == 1
    assert first["counts"]["outstanding"] == 1
    assert (await worker.repository.load_submission(submission.public_id)).job.attempts == 0
    async with worker.database.sessions() as session:
        assert len(list(await session.scalars(select(Notification)))) == 1


async def test_cli_pending_uses_shared_lock_and_missing_database_is_explicit(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path,
                        database_url=f"sqlite+aiosqlite:///{tmp_path / 'missing.sqlite3'}")
    with FileLock(str(tmp_path / "krp-worker.lock"), timeout=0):
        assert (await krp_agent.run_command(settings, "pending"))["busy"]
    with pytest.raises(krp_agent.DatabaseNotFound):
        await krp_agent.run_command(settings, "pending")
    assert not (tmp_path / "missing.sqlite3").exists()
    with FileLock(str(tmp_path / "krp-worker.lock"), timeout=0):
        pass


async def test_apply_strict_json_validation_precedes_database_access(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path,
                        database_url=f"sqlite+aiosqlite:///{tmp_path / 'missing.sqlite3'}")
    payload = make_result().model_dump()
    payload["students"][0]["clan_confirmed"] = "true"
    with pytest.raises(ValidationError):
        await krp_agent.run_command(settings, "apply", submission_id=payload["submission_id"],
                                    raw_result=json.dumps(payload))
    assert not (tmp_path / "missing.sqlite3").exists()


def test_cli_errors_do_not_print_input_secrets(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr("sys.argv", ["krp_agent", "apply", "CRP-1", "--stdin"])
    monkeypatch.setattr("sys.stdin", io.StringIO('{"private_input":"must-not-appear"}'))
    monkeypatch.setattr(krp_agent, "get_settings", lambda: Settings(_env_file=None, data_dir=tmp_path))
    with pytest.raises(SystemExit) as stopped:
        krp_agent.main()
    assert stopped.value.code == 1
    output = capsys.readouterr().out
    assert "must-not-appear" not in output
    assert json.loads(output) == {"completed": False, "operation": "apply", "error_type": "ValidationError"}


async def test_agent_reports_never_queue_or_deliver_telegram_even_old_outbox(setup_worker):
    previous, submission, adapter, sheets, transport = setup_worker
    worker = KRPWorker(previous.database, sheets, adapter, transport,
                       data_dir=previous.data_dir, admin_ids=[999])
    assert worker.report_destination == "agent"
    async with worker.repository.write_session() as session:
        session.add(Notification(dedupe_key="old-telegram-report", chat_id=999, text="Previously queued"))
    prepared = await prepare(worker, submission)
    applied = await apply(worker, submission, judgment(prepared))
    assert applied["completed"] and applied["report_destination"] == "agent"
    assert submission.public_id in applied["report"]
    assert "PASS: 1" in applied["report"]
    assert not transport.messages
    # Maintenance and repeated CLI report must not drain old Telegram messages.
    await worker.run_once(maintenance_only=True)
    report = await krp_agent.execute_command("report", worker.repository, worker=worker)
    repeated = await krp_agent.execute_command("report", worker.repository, worker=worker)
    assert report["destination"] == "agent" and report["completed"]
    assert report["counts"]["outstanding"] == 0
    assert report["counts"]["awaiting_review"] == 1
    assert report["report"]["student_results_in_report"] == {"pass": 1, "review": 0, "fail": 0}
    assert "Twink1" in report["report"]["text"]
    assert repeated["report"]["submissions"] == report["report"]["submissions"]
    async with worker.database.sessions() as session:
        rows = list(await session.scalars(select(Notification)))
        assert len(rows) == 1 and rows[0].status == "pending" and rows[0].attempts == 0
    assert not transport.messages


async def test_agent_report_keeps_previous_day_manual_review_and_exposes_export_errors(setup_worker):
    worker, submission, _adapter, sheets, transport = setup_worker
    worker.report_destination = "agent"
    prepared = await prepare(worker, submission)
    await apply(worker, submission, judgment(prepared))
    async with worker.repository.write_session() as session:
        job = await session.get(ProcessingJob, submission.job.id)
        job.updated_at = utcnow() - timedelta(days=2)
        saved = await session.get(Submission, submission.id)
        saved.agent_processed_at = utcnow() - timedelta(days=2)
    report = await worker.agent_report()
    assert report["counts"]["completed_today"] == 0
    assert report["counts"]["awaiting_review"] == 1
    assert report["submissions"][0]["submission_id"] == submission.public_id

    # A saved vision checkpoint is not a successful export.
    async with worker.repository.write_session() as session:
        job = await session.get(ProcessingJob, submission.job.id)
        job.status = "pending"
        job.phase = "queue"

    async def failed_export(_rows):
        raise SheetsConfigurationError("Test queue requires manual repair")

    sheets.ensure_queue_rows = failed_export
    applied = await apply(worker, submission, judgment(prepared))
    assert not applied["completed"]
    # Use a fresh worker as in the next process, without a stale in-memory report.
    new_worker = KRPWorker(worker.database, sheets, None, transport,
                           data_dir=worker.data_dir, admin_ids=[999])
    report = await new_worker.agent_report()
    assert report["submissions"][0]["job"]["last_error"] == "Test queue requires manual repair"
    assert "Запись в Google Sheet не завершена" in report["text"]
    assert "Статус: ждёт ручной проверки." not in report["text"]
    assert not transport.messages
    async with worker.database.sessions() as session:
        assert not list(await session.scalars(select(Notification)))


async def test_agent_report_cli_is_sqlite_only_without_telegram_credentials(setup_worker, monkeypatch):
    worker, submission, _adapter, _sheets, transport = setup_worker
    settings = Settings(_env_file=None, data_dir=worker.data_dir,
                        database_url=str(worker.database.engine.url))
    assert settings.report_destination == "agent"

    def forbidden(*_args, **_kwargs):
        raise AssertionError("Report must not create network clients")

    monkeypatch.setattr("aiogram.Bot", forbidden)
    monkeypatch.setattr(krp_agent, "GoogleSheetsService", forbidden)
    result = await krp_agent.run_command(settings, "report")
    assert result["completed"] and result["destination"] == "agent"
    assert result["counts"]["outstanding"] == 1
    assert result["report"]["submissions"][0]["submission_id"] == submission.public_id
    assert not transport.messages
    async with worker.database.sessions() as session:
        assert not list(await session.scalars(select(Notification)))
    assert (await worker.repository.load_submission(submission.public_id)).job.attempts == 0


async def test_id_migration_marker_blocks_cli_and_worker_before_database_or_network(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path,
                        database_url=f"sqlite+aiosqlite:///{tmp_path / 'missing.sqlite3'}")
    (tmp_path / "submission-id-migration.pending.json").write_text("{}")
    with pytest.raises(krp_agent.SubmissionIdMigrationPending):
        await krp_agent.run_command(settings, "pending")
    with pytest.raises(RuntimeError, match="migration incomplete"):
        await run_worker(settings)
    assert not (tmp_path / "missing.sqlite3").exists()
    with FileLock(str(tmp_path / "krp-worker.lock"), timeout=0):
        pass
