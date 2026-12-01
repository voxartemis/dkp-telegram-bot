import asyncio
from argparse import Namespace
from datetime import date, datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.db.database import Database
from app.db.models import Base, Notification, Student, utcnow
from app.db.repository import Repository
from app.integrations.agents.adapters import AgentResultPending, FileAgentAdapter
from app.integrations.agents.schemas import (
    EvidenceImage,
    ExistingStudent,
    StudentVerification,
    VerificationContext,
    VerificationResult,
)
from app.integrations.sheets import NoActivePeriod, Period, QueueRecord, SheetRules, SheetsConfigurationError
from app.modules.dkp.domain import normalize_nickname, parse_nicknames
from app.modules.dkp.verification import AgentVerificationService, InvalidAgentResult
from app.workers.krp_verify import KRPWorker, format_report, request_retry


def make_context(**updates):
    values = dict(
        submission_id="CRP-20261120-0042", telegram_user_id=123,
        telegram_username="player", recipient_main="TokyoDance",
        submitted_at="2026-11-20T12:00:00+00:00",
        submission_period="Ноябрь 2026", active_period="Ноябрь 2026",
        submission_period_start="2026-11-01", submission_period_end="2026-12-01",
        active_period_start="2026-11-01",
        current_dkp_roster=["TokyoDance", "OtherMain"], students=["Twink1"],
        images=[EvidenceImage(image_id=str(i), telegram_file_id=f"f{i}",
                              telegram_file_unique_id=f"u{i}", local_path=f"/{i}.png")
                for i in (1, 2)],
        existing_students=[],
    )
    values.update(updates)
    return VerificationContext(**values)


def make_student(**updates):
    values = dict(
        nickname="Twink1", found_in_clan_screenshot=True, clan_confirmed=True,
        found_in_contribution_screenshot=True, cycle_contribution=10000,
        total_contribution=None, contribution_valid=True,
        is_current_dkp_main=False, duplicate=False, result="pass", comment="Читаемые доказательства",
        clan_screenshot_ids=["1"], contribution_screenshot_ids=["2"],
    )
    values.update(updates)
    return StudentVerification(**values)


def make_result(context=None, **updates):
    context = context or make_context()
    values = dict(submission_id=context.submission_id, recipient_main=context.recipient_main,
                  recipient_eligible=True, students=[make_student()])
    values.update(updates)
    return VerificationResult(**values)


def test_normalization_keeps_original_spelling_and_rejects_hidden_controls():
    assert parse_nicknames(" Twink1, TWINK1, , Ｔwink２, Twink2, Ёж ") == ["Twink1", "Ｔwink２", "Ёж"]
    assert normalize_nickname("Straße") == normalize_nickname("STRASSE")
    assert normalize_nickname("A") != normalize_nickname("А")  # Latin/Cyrillic are distinct.
    with pytest.raises(ValueError):
        parse_nicknames("Twink\u200b1")


def hardman_context(**updates):
    values = dict(
        recipient_main="HardMan", current_bound_main="Hardman",
        submission_dkp_roster=["hardman"], current_dkp_roster=["HARDMAN"],
        students=["Твинхарда1"],
    )
    values.update(updates)
    return make_context(**values)


def hardman_result(context, **student_changes):
    values = {"nickname": "твинхарда1", "cycle_contribution": 11000}
    values.update(student_changes)
    return make_result(context, recipient_main="hArDmAn", students=[make_student(**values)])


def test_case_only_recipient_and_cyrillic_student_variants_pass_preserving_original_names():
    context = hardman_context()
    checked = AgentVerificationService.validate(context, hardman_result(context))
    assert checked.recipient_eligible
    assert checked.recipient_main == "HardMan"
    assert checked.students[0].nickname == "Твинхарда1"
    assert checked.students[0].result == "pass"
    assert checked.students[0].cycle_contribution == 11000


def test_context_declares_case_insensitive_identity_policy_and_rejects_incompatible_policy():
    context = hardman_context()
    assert context.model_dump(mode="json")["nickname_comparison"] == "unicode_nfkc_casefold"
    with pytest.raises(ValidationError):
        hardman_context(nickname_comparison="case_sensitive")


@pytest.mark.parametrize("field,value", [
    ("recipient", "HardMen"), ("recipient", "HаrdMan"),  # Cyrillic а differs from Latin a.
    ("student", "твинхарда2"), ("student", "твинхардо1"),
    ("student", "Tвинхарда1"),  # Latin T differs from Cyrillic Т.
])
def test_case_insensitive_identity_still_rejects_other_letters_digits_and_homoglyphs(field, value):
    context = hardman_context()
    result = hardman_result(context)
    if field == "recipient":
        result.recipient_main = value
    else:
        result.students[0].nickname = value
    with pytest.raises(InvalidAgentResult):
        AgentVerificationService.validate(context, result)


def test_uppercase_cyrillic_registry_entry_still_blocks_same_student():
    context = hardman_context(existing_students=[
        ExistingStudent(submission_id="earlier-submission", nickname="ТВИНХАРДА1", status="Подтверждено"),
    ])
    checked = AgentVerificationService.validate(context, hardman_result(context))
    assert checked.recipient_eligible
    assert checked.students[0].duplicate
    assert checked.students[0].result == "fail"
    assert checked.students[0].nickname == "Твинхарда1"


@pytest.mark.parametrize("context_changes,student_changes,expected", [
    ({"active_period": "Декабрь 2026", "active_period_start": "2026-12-01"}, {}, "review"),
    ({}, {"cycle_contribution": 8425, "total_contribution": 8425, "contribution_valid": False}, "fail"),
])
def test_case_only_names_do_not_relax_period_or_contribution_rules(context_changes, student_changes, expected):
    context = hardman_context(**context_changes)
    checked = AgentVerificationService.validate(context, hardman_result(context, **student_changes))
    assert checked.recipient_eligible
    assert checked.recipient_main == "HardMan"
    assert checked.students[0].nickname == "Твинхарда1"
    assert checked.students[0].result == expected
    assert context.submission_period == "Ноябрь 2026"
    assert context.submission_period_start == "2026-11-01"
    if expected == "review":
        assert "Смена периода" in checked.students[0].comment
    else:
        assert not checked.students[0].contribution_valid


@pytest.mark.parametrize("cycle,total,expected", [
    (10000, None, "pass"), (None, 10000, "pass"), (9999, 10000, "pass"),
    (10000, 8241, "pass"), (9999, 9999, "fail"), (10999, 10999, "pass"), (0, 0, "fail"),
    (None, None, "review"),
])
def test_contribution_exact_boundary_and_or_rule(cycle, total, expected):
    valid = max(cycle or 0, total or 0) >= 10000
    student = make_student(cycle_contribution=cycle, total_contribution=total,
                           contribution_valid=valid)
    result = AgentVerificationService.validate(make_context(), make_result(students=[student]))
    assert result.students[0].result == expected
    assert result.students[0].contribution_valid == valid


@pytest.mark.parametrize("changes,expected", [
    ({"clan_confirmed": False}, "review"), ({"found_in_clan_screenshot": False}, "review"),
    ({"found_in_contribution_screenshot": False}, "review"), ({"clan_screenshot_ids": []}, "review"),
    ({"contribution_screenshot_ids": []}, "review"),
])
def test_missing_evidence_never_passes(changes, expected):
    result = AgentVerificationService.validate(make_context(), make_result(students=[make_student(**changes)]))
    assert result.students[0].result == expected


def test_final_roster_and_duplicate_check_ignore_agent_claims():
    context = make_context(current_dkp_roster=["Twink1"], existing_students=[
        ExistingStudent(submission_id="older", nickname="TWINK1", status="Подтверждено")
    ])
    result = AgentVerificationService.validate(context, make_result(context))
    assert not result.recipient_eligible
    assert result.students[0].is_current_dkp_main
    assert result.students[0].duplicate
    assert result.students[0].result == "fail"


@pytest.mark.parametrize("submission_roster,current_roster,reason", [
    ([], ["TokyoDance"], "DKP периода подачи"),
    (["TokyoDance"], [], "текущем DKP-составе"),
])
def test_recipient_must_be_eligible_in_submission_and_current_rosters(
    submission_roster, current_roster, reason,
):
    context = make_context(submission_dkp_roster=submission_roster, current_dkp_roster=current_roster)
    result = AgentVerificationService.validate(context, make_result(context))
    assert not result.recipient_eligible
    assert result.students[0].result == "fail"
    assert reason in result.students[0].comment


def test_original_roster_does_not_replace_current_main_check():
    context = make_context(
        submission_dkp_roster=["TokyoDance"], current_dkp_roster=["TokyoDance", "Twink1"],
    )
    result = AgentVerificationService.validate(context, make_result(context))
    assert result.students[0].is_current_dkp_main
    assert result.students[0].result == "fail"
    assert "текущий список основ" in result.students[0].comment


def test_submission_main_is_rejected_without_misreporting_current_main_flag():
    context = make_context(
        submission_dkp_roster=["TokyoDance", "Twink1"], current_dkp_roster=["TokyoDance"],
    )
    result = AgentVerificationService.validate(context, make_result(context))
    assert not result.students[0].is_current_dkp_main
    assert result.students[0].result == "fail"
    assert "список основ DKP периода подачи" in result.students[0].comment


def test_rejected_and_current_submission_rows_do_not_block():
    context = make_context(existing_students=[
        ExistingStudent(submission_id="older", nickname="TWINK1", status="Отклонено"),
        ExistingStudent(submission_id="CRP-20261120-0042", nickname="Twink1", status="pending"),
    ])
    result = AgentVerificationService.validate(context, make_result(context))
    assert result.students[0].result == "pass"


@pytest.mark.parametrize("changes", [
    {"submission_id": "OTHER"}, {"recipient_main": "someone else"},
    {"students": []}, {"students": [make_student(), make_student()]},
    {"students": [make_student(nickname="Unrequested")]},
    {"students": [make_student(clan_screenshot_ids=["unrelated-image"])]},
])
def test_rejects_malformed_identity_or_evidence(changes):
    with pytest.raises(InvalidAgentResult):
        AgentVerificationService.validate(make_context(), make_result(**changes))


def test_strict_schema_does_not_coerce_ai_strings_into_booleans_or_numbers():
    for changes in ({"clan_confirmed": "false"}, {"cycle_contribution": "10000"},
                    {"cycle_contribution": -1}, {"result": "approved"}):
        with pytest.raises(ValidationError):
            make_student(**changes)


def test_cross_period_results_require_manual_review():
    context = make_context(active_period="Декабрь 2026", active_period_start="2026-12-01")
    checked = AgentVerificationService.validate(context, make_result(context))
    assert checked.students[0].result == "review"
    assert "дата подачи сохраняется" in checked.students[0].comment
    assert "закрыт" not in checked.students[0].comment
    assert "выплачен" not in checked.students[0].comment
    checked_twice = AgentVerificationService.validate(context, checked)
    assert checked_twice.students[0].comment == checked.students[0].comment


def test_confirmed_closed_period_is_explicitly_sent_to_review():
    context = make_context(submission_period_closed=True, active_period="Декабрь 2026",
                           active_period_start="2026-12-01", submitted_at="2026-11-30T18:59:59+00:00")
    checked = AgentVerificationService.validate(context, make_result(context))
    assert checked.students[0].result == "review"
    assert "Исходный период закрыт" in checked.students[0].comment
    assert "без переноса даты начисления" in checked.students[0].comment
    assert context.submission_period_start == "2026-11-01"
    assert context.submitted_at == "2026-11-30T18:59:59+00:00"


async def test_file_adapter_exports_real_context_and_never_fabricates_vision(tmp_path):
    adapter = FileAgentAdapter(tmp_path)
    context = make_context()
    with pytest.raises(AgentResultPending):
        await adapter.verify(context)
    request = tmp_path / "agent" / "input" / f"{context.submission_id}.json"
    assert "response_schema" in request.read_text(encoding="utf-8")
    output = tmp_path / "agent" / "output" / f"{context.submission_id}.json"
    output.write_text(make_result().model_dump_json(), encoding="utf-8")
    assert (await adapter.verify(context)).students[0].cycle_contribution == 10000


class FakeTransport:
    def __init__(self):
        self.messages = []

    async def download_file(self, _file_id, destination):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"fake-image")

    async def send_message(self, chat_id, text):
        self.messages.append((chat_id, text))


class FakeSheets:
    def __init__(self):
        self.period = Period("Ноябрь 2026", date(2026, 11, 1), date(2026, 12, 1), ("TokyoDance",))
        self.periods = {self.period.title: self.period}
        self.timezone = ZoneInfo("Asia/Yekaterinburg")
        self.rows = {}
        self.fail_after_write = False

    async def get_active_period(self):
        return self.period

    async def get_period(self, title):
        return self.period if title == self.period.title else self.periods[title]

    async def get_period_at(self, when):
        local_day = when.astimezone(self.timezone).date()
        periods = {**self.periods, self.period.title: self.period}
        candidates = [period for period in periods.values() if period.start <= local_day < period.end]
        return max(candidates, key=lambda period: period.start)

    async def get_student_registry(self):
        return [QueueRecord(row.submission_id, row.nickname, "На проверке", row.recipient_main, i + 2)
                for i, row in enumerate(self.rows.values())]

    get_queue_decisions = get_student_registry

    async def get_rules(self):
        return SheetRules(10000, Decimal("10"), Decimal("400"))

    async def ensure_queue_rows(self, rows):
        for row in rows:
            self.rows.setdefault((row.submission_id, normalize_nickname(row.nickname)), row)
        if self.fail_after_write:
            self.fail_after_write = False
            raise TimeoutError("Simulated ambiguous successful Sheet write")


class FakeAdapter:
    def __init__(self):
        self.calls = 0

    async def verify(self, context):
        self.calls += 1
        return make_result(context, students=[make_student(
            nickname=name, clan_screenshot_ids=[context.images[0].image_id],
            contribution_screenshot_ids=[context.images[1].image_id],
        ) for name in context.students])


@pytest.fixture
async def setup_worker(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'test.sqlite3'}")
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    repository = Repository(database)
    await repository.bind("123", "TokyoDance")
    submission, _, _ = await repository.finalize(
        123, ["Twink1"], [dict(telegram_file_id=f"f{i}", telegram_file_unique_id=f"u{i}") for i in (1, 2)],
        "Ноябрь 2026", date(2026, 11, 1), "draft1", expected_main="TokyoDance",
        submitted_at=datetime(2026, 11, 20, 12, tzinfo=timezone.utc),
    )
    sheets = FakeSheets()
    adapter = FakeAdapter()
    transport = FakeTransport()
    worker = KRPWorker(database, sheets, adapter, transport, data_dir=tmp_path, admin_ids=[999], report_destination="telegram")
    yield worker, submission, adapter, sheets, transport
    await database.dispose()


async def test_worker_checkpoint_survives_ambiguous_sheet_write_without_recredit(setup_worker):
    worker, submission, adapter, sheets, transport = setup_worker
    sheets.fail_after_write = True
    assert await worker.process(submission.public_id) == "failed"
    assert len(sheets.rows) == 1
    checkpoint = await worker.repository.load_submission(submission.public_id)
    assert checkpoint.job.phase == "queue"
    assert checkpoint.agent_result is not None
    assert await worker.process(submission.public_id) == "processed"
    assert adapter.calls == 1
    assert len(sheets.rows) == 1
    assert await worker.process(submission.public_id) == "skipped"
    await worker.run_once(submission_id=submission.public_id)
    await worker.run_once(submission_id=submission.public_id)
    assert len(transport.messages) == 1
    loaded = await worker.repository.load_submission(submission.public_id)
    assert loaded.status == "awaiting_review"
    assert loaded.students[0].status == "pending"
    assert loaded.job.status == "done"
    assert next(iter(sheets.rows.values())).submitted_at == submission.created_at
    assert next(iter(sheets.rows.values())).period_title == submission.period_title


async def test_worker_without_agent_keeps_pending_and_no_queue(setup_worker):
    worker, submission, _adapter, sheets, transport = setup_worker
    worker.adapter = FileAgentAdapter(worker.data_dir)
    worker.verification = AgentVerificationService(worker.adapter)
    assert await worker.process(submission.public_id) == "waiting"
    loaded = await worker.repository.load_submission(submission.public_id)
    assert loaded.job.status == "pending"
    assert loaded.students[0].status == "pending"
    assert not sheets.rows
    assert not transport.messages


async def test_worker_rechecks_roster_after_provider_returns(setup_worker):
    worker, submission, adapter, sheets, _transport = setup_worker
    original_verify = adapter.verify

    async def remove_recipient(context):
        result = await original_verify(context)
        sheets.period = Period("Ноябрь 2026", date(2026, 11, 1), date(2026, 12, 1), ())
        return result

    adapter.verify = remove_recipient
    assert await worker.process(submission.public_id) == "processed"
    loaded = await worker.repository.load_submission(submission.public_id)
    assert not loaded.agent_result["recipient_eligible"]
    assert loaded.students[0].agent_result["result"] == "fail"
    assert loaded.students[0].status == "pending"


async def test_worker_rechecks_current_roster_without_losing_submission_roster(setup_worker):
    worker, submission, adapter, sheets, _transport = setup_worker
    sheets.period = Period("Декабрь 2026", date(2026, 12, 1), date(2027, 1, 1), ("TokyoDance",))
    original_verify = adapter.verify

    async def change_current_roster(context):
        assert context.submission_dkp_roster == ["TokyoDance"]
        assert context.current_dkp_roster == ["TokyoDance"]
        assert not context.submission_period_closed  # Rollover is not proof of closure/payment.
        result = await original_verify(context)
        sheets.period = Period("Декабрь 2026", date(2026, 12, 1), date(2027, 1, 1), ("Twink1",))
        return result

    adapter.verify = change_current_roster
    assert await worker.process(submission.public_id) == "processed"
    loaded = await worker.repository.load_submission(submission.public_id)
    assert not loaded.agent_result["recipient_eligible"]
    assert loaded.students[0].agent_result["is_current_dkp_main"]
    assert loaded.students[0].agent_result["result"] == "fail"
    assert loaded.students[0].status == "pending"
    row = next(iter(sheets.rows.values()))
    assert row.period_title == submission.period_title
    assert row.submitted_at == submission.submitted_at


async def test_worker_rechecks_binding_and_keeps_original_recipient(setup_worker):
    worker, submission, adapter, sheets, _transport = setup_worker
    original_verify = adapter.verify

    async def change_binding(context):
        result = await original_verify(context)
        await worker.repository.bind("123", "ReplacementMain")
        return result

    adapter.verify = change_binding
    assert await worker.process(submission.public_id) == "processed"
    loaded = await worker.repository.load_submission(submission.public_id)
    assert loaded.students[0].agent_result["result"] == "review"
    assert "Привязка Telegram изменена" in loaded.students[0].agent_comment
    assert next(iter(sheets.rows.values())).recipient_main == "TokyoDance"


async def test_crash_after_queue_before_completion_resumes_without_provider_or_duplicates(setup_worker):
    worker, submission, adapter, sheets, transport = setup_worker
    original_complete = worker._complete

    async def crash_before_completion(_submission, _report):
        raise RuntimeError("crash after remote commit")

    worker._complete = crash_before_completion
    assert await worker.process(submission.public_id) == "failed"
    assert len(sheets.rows) == 1
    assert not transport.messages
    worker._complete = original_complete
    assert await worker.process(submission.public_id) == "processed"
    assert adapter.calls == 1
    assert len(sheets.rows) == 1


async def test_outbox_failure_does_not_repeat_verification_or_queue(setup_worker):
    worker, submission, adapter, sheets, transport = setup_worker
    original_send = transport.send_message

    async def temporary_failure(_chat_id, _text):
        raise TimeoutError("telegram unavailable")

    transport.send_message = temporary_failure
    counts = await worker.run_once(submission_id=submission.public_id)
    assert counts["processed"] == 1
    assert counts["notifications_sent"] == 0
    loaded = await worker.repository.load_submission(submission.public_id)
    assert loaded.job.status == "done"
    async with worker.repository.write_session() as session:
        report = await session.scalar(select(Notification))
        assert report.status == "failed"
        report.available_at = utcnow()
    transport.send_message = original_send
    counts = await worker.run_once(submission_id=submission.public_id)
    assert counts["notifications_sent"] == 1
    assert adapter.calls == 1
    assert len(sheets.rows) == 1


async def test_maintenance_does_not_start_new_submissions(setup_worker):
    worker, submission, adapter, sheets, transport = setup_worker
    counts = await worker.run_once(maintenance_only=True)
    assert counts == {"notifications_sent": 0}
    assert adapter.calls == 0
    assert not sheets.rows
    assert not transport.messages
    loaded = await worker.repository.load_submission(submission.public_id)
    assert loaded.job.attempts == 0


async def test_maintenance_retries_due_attempted_job_only(setup_worker):
    worker, submission, adapter, sheets, _transport = setup_worker
    sheets.fail_after_write = True
    assert await worker.process(submission.public_id) == "failed"
    assert await worker.run_once(maintenance_only=True) == {"notifications_sent": 0}
    async with worker.repository.write_session() as session:
        loaded = await worker.repository.load_submission(submission.public_id)
        job = await session.get(type(loaded.job), loaded.job.id)
        job.available_at = utcnow()
    counts = await worker.run_once(maintenance_only=True)
    assert counts["processed"] == 1
    assert adapter.calls == 1  # The saved queue checkpoint, not another billable provider call.


async def test_graceful_stop_before_batch_does_not_claim_jobs(setup_worker):
    worker, submission, adapter, sheets, transport = setup_worker
    stop_event = asyncio.Event()
    stop_event.set()
    assert await worker.run_once(stop_event=stop_event) == {"stopped": 1}
    loaded = await worker.repository.load_submission(submission.public_id)
    assert loaded.job.attempts == 0
    assert adapter.calls == 0
    assert not sheets.rows
    assert not transport.messages


async def test_graceful_stop_finishes_current_then_leaves_next_job_and_outbox(setup_worker):
    worker, submission, adapter, sheets, transport = setup_worker
    next_submission, _, _ = await worker.repository.finalize(
        123, ["Twink2"], [dict(telegram_file_id=f"f{i}", telegram_file_unique_id=f"u{i}") for i in (1, 2)],
        "Ноябрь 2026", date(2026, 11, 1), "draft2", expected_main="TokyoDance",
        submitted_at=datetime(2026, 11, 20, 12, 1, tzinfo=timezone.utc),
    )
    stop_event = asyncio.Event()
    original_verify = adapter.verify

    async def signal_during_verification(context):
        stop_event.set()
        return await original_verify(context)

    adapter.verify = signal_during_verification
    counts = await worker.run_once(stop_event=stop_event)
    assert counts["processed"] == 1
    assert counts["stopped"] == 1
    assert len(sheets.rows) == 1
    assert not transport.messages  # Report is safely pending for next maintenance.
    loaded = await worker.repository.load_submission(submission.public_id)
    untouched = await worker.repository.load_submission(next_submission.public_id)
    assert loaded.job.status == "done"
    assert untouched.job.status == "pending"
    assert untouched.job.attempts == 0
    async with worker.database.sessions() as session:
        assert (await session.scalar(select(Notification))).status == "pending"


async def test_cli_signal_fallback_requests_stop_and_restores_handlers(monkeypatch):
    from app.workers import krp_verify

    installed = []
    loop = asyncio.get_running_loop()

    def unsupported(*_):
        raise NotImplementedError

    def register(sig, handler):
        installed.append((sig, handler))

    async def fake_run(_settings, **kwargs):
        installed[0][1](installed[0][0], None)
        await asyncio.sleep(0)
        assert kwargs["stop_event"].is_set()
        return {"stopped": 1}

    monkeypatch.setattr(loop, "add_signal_handler", unsupported)
    monkeypatch.setattr(krp_verify.signal, "getsignal", lambda _sig: "original")
    monkeypatch.setattr(krp_verify.signal, "signal", register)
    monkeypatch.setattr(krp_verify, "run_worker", fake_run)
    args = Namespace(submission=None, retry=False, export_only=False, maintenance_only=False, daily_report=False)
    assert await krp_verify._run_cli(None, args) == {"stopped": 1}
    assert [handler for _sig, handler in installed[-2:]] == ["original", "original"]


async def test_sheet_configuration_failure_alerts_admin_once_and_preserves_pending(setup_worker):
    worker, submission, adapter, sheets, transport = setup_worker
    sheets.period = Period("Декабрь 2026", date(2026, 12, 1), date(2027, 1, 1), ("TokyoDance",))

    async def incompatible_original_period(_rows):
        raise SheetsConfigurationError("Формула F2 не покрывает состав периода «Ноябрь 2026».")

    sheets.ensure_queue_rows = incompatible_original_period
    first = await worker.run_once(submission_id=submission.public_id)
    second = await worker.run_once(submission_id=submission.public_id)
    assert first["failed"] == second["failed"] == 1
    assert first["notifications_sent"] == 1
    assert second["notifications_sent"] == 0
    assert len(transport.messages) == 1
    assert submission.public_id in transport.messages[0][1]
    assert "Исходный период: Ноябрь 2026" in transport.messages[0][1]
    assert submission.submitted_at.isoformat() in transport.messages[0][1]
    assert "Экспорт в очередь не завершён; требуется ручной разбор. Дата не перенесена." in transport.messages[0][1]
    assert not sheets.rows
    assert adapter.calls == 1  # Retry resumes the persisted verification checkpoint.
    saved = await worker.repository.load_submission(submission.public_id)
    assert saved.students[0].status == "pending"
    assert saved.submitted_at == submission.submitted_at
    assert saved.job.status == "failed"
    async with worker.database.sessions() as session:
        assert len(list(await session.scalars(select(Notification)))) == 1


async def test_worker_preserves_previous_month_date_and_marks_review(setup_worker):
    worker, submission, _adapter, sheets, _transport = setup_worker
    original_date = datetime(2026, 11, 30, 18, 59, 59, tzinfo=timezone.utc)
    async with worker.repository.write_session() as session:
        stored = await session.get(type(submission), submission.id)
        stored.created_at = original_date
    sheets.period = Period("Декабрь 2026", date(2026, 12, 1), date(2027, 1, 1), ("TokyoDance",))
    assert await worker.process(submission.public_id) == "processed"
    row = next(iter(sheets.rows.values()))
    assert row.submitted_at == original_date
    assert row.period_title == "Ноябрь 2026"
    assert row.comment.startswith("[review]")
    assert "Смена периода" in row.comment
    assert "последний день предыдущего периода" in worker.completed_reports[submission.public_id]
    assert "проверьте его закрытие и выплату" in worker.completed_reports[submission.public_id]
    saved = await worker.repository.load_submission(submission.public_id)
    assert saved.period_start == date(2026, 11, 1)
    assert saved.students[0].status == "pending"


async def test_worker_rechecks_calendar_month_after_slow_vision_without_moving_last_day_submission(setup_worker):
    worker, submission, adapter, sheets, _transport = setup_worker
    original_date = datetime(2026, 11, 30, 18, 59, 59, tzinfo=timezone.utc)
    async with worker.repository.write_session() as session:
        stored = await session.get(type(submission), submission.id)
        stored.created_at = original_date
    original_verify = adapter.verify

    async def cross_midnight(context):
        assert context.active_period == context.submission_period == "Ноябрь 2026"
        assert context.submission_period_start == "2026-11-01"
        assert context.submission_period_end == "2026-12-01"
        result = await original_verify(context)
        sheets.period = Period("Декабрь 2026", date(2026, 12, 1), date(2027, 1, 1), ("TokyoDance",))
        return result

    adapter.verify = cross_midnight
    assert await worker.process(submission.public_id) == "processed"
    row = next(iter(sheets.rows.values()))
    assert row.submitted_at == original_date
    assert row.period_title == "Ноябрь 2026"
    assert row.comment.startswith("[review]")
    assert "Смена периода" in row.comment
    saved = await worker.repository.load_submission(submission.public_id)
    assert saved.period_start == date(2026, 11, 1)
    assert saved.students[0].status == "pending"
    assert "последний день предыдущего периода" in worker.completed_reports[submission.public_id]


async def test_missing_new_month_stops_worker_without_extending_previous_period(setup_worker):
    worker, submission, adapter, sheets, _transport = setup_worker
    original_date = datetime(2026, 11, 30, 18, 59, 59, tzinfo=timezone.utc)
    async with worker.repository.write_session() as session:
        stored = await session.get(type(submission), submission.id)
        stored.created_at = original_date

    async def no_current_period():
        raise NoActivePeriod("Нет действующего месячного DKP-листа.")

    sheets.get_active_period = no_current_period
    assert await worker.process(submission.public_id) == "failed"
    assert adapter.calls == 0
    assert not sheets.rows
    saved = await worker.repository.load_submission(submission.public_id)
    assert saved.period_title == "Ноябрь 2026"
    assert saved.period_start == date(2026, 11, 1)
    assert saved.submitted_at == original_date
    assert saved.job.status == "failed"
    assert saved.students[0].status == "pending"


@pytest.mark.parametrize("mismatch", ["changed_period_start", "submitted_at_end_boundary"])
async def test_inconsistent_submission_period_requires_manual_review_without_moving_date(setup_worker, mismatch):
    worker, submission, adapter, sheets, transport = setup_worker
    expected_period_start = submission.period_start
    if mismatch == "changed_period_start":
        # A legacy saved start must be reconciled explicitly; the worker cannot
        # silently rewrite a submission when the Sheet has calendar boundaries.
        expected_period_start = date(2026, 11, 18)
        async with worker.repository.write_session() as session:
            stored = await session.get(type(submission), submission.id)
            stored.period_start = expected_period_start
        expected_date = submission.submitted_at
    else:
        # 19:00 UTC is midnight on the exclusive end date in Asia/Yekaterinburg.
        expected_date = datetime(2026, 11, 30, 19, 0, tzinfo=timezone.utc)
        async with worker.repository.write_session() as session:
            stored = await session.get(type(submission), submission.id)
            stored.created_at = expected_date
    first = await worker.run_once(submission_id=submission.public_id)
    repeated = await worker.run_once(submission_id=submission.public_id)
    assert first["failed"] == repeated["failed"] == 1
    assert first["notifications_sent"] == 1
    assert repeated["notifications_sent"] == 0
    assert adapter.calls == 0
    assert not sheets.rows
    saved = await worker.repository.load_submission(submission.public_id)
    assert saved.submitted_at == expected_date
    assert saved.period_title == submission.period_title
    assert saved.period_start == expected_period_start
    assert saved.students[0].status == "pending"
    assert saved.job.status == "failed"
    assert len(transport.messages) == 1
    assert "Дата подачи не согласуется с сохранённым DKP-периодом" in transport.messages[0][1]
    assert "заявка не перенесена в другой период" in transport.messages[0][1]


async def test_manual_sheet_decision_is_the_only_approval_path(setup_worker):
    worker, submission, _adapter, _sheets, _transport = setup_worker
    assert await worker.process(submission.public_id) == "processed"
    await worker.repository.sync_decisions([(submission.public_id, "Twink1", "Подтверждено")])
    loaded = await worker.repository.load_submission(submission.public_id)
    assert loaded.students[0].status == "approved"
    assert await request_retry(worker.database, submission.public_id)
    assert await worker.process(submission.public_id) == "processed"
    loaded = await worker.repository.load_submission(submission.public_id)
    assert loaded.students[0].status == "approved"
    async with worker.database.sessions() as session:
        assert len(list(await session.scalars(select(Student)))) == 1
        assert len(list(await session.scalars(select(Notification)))) == 2


def test_report_uses_sheet_rate_and_is_explicitly_preliminary():
    report = format_report(make_result(), Decimal("10"))
    assert "Потенциальное DKP: 10" in report
    assert "ждёт ручной проверки" in report
