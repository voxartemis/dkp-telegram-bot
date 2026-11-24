from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.db.database import Database
from app.db.models import Base, Notification, ProcessingJob, Submission, utcnow
from app.db.repository import Repository
from app.integrations.agents.adapters import AgentRequiredAdapter, AgentResultPending
from app.integrations.agents.schemas import VerificationContext
from app.workers import krp_verify
from app.workers.krp_verify import KRPWorker


class QueueSheets:
    timezone = ZoneInfo("Asia/Yekaterinburg")

    async def get_queue_decisions(self):
        return []


class ReportTransport:
    def __init__(self):
        self.messages = []
        self.fail = False

    async def send_message(self, chat_id, text):
        if self.fail:
            raise ConnectionError("Temporary Telegram failure")
        self.messages.append((chat_id, text))


@pytest.fixture
async def daily_worker(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'daily.sqlite3'}")
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    transport = ReportTransport()
    worker = KRPWorker(database, QueueSheets(), None, transport, data_dir=tmp_path, admin_ids=[999], report_destination="telegram")
    yield worker, transport
    await database.dispose()


async def test_daily_empty_report_is_durable_and_deduplicated_by_local_date(daily_worker, monkeypatch):
    worker, transport = daily_worker

    class ReportClock(datetime):
        current = datetime(2026, 11, 20, 21, 30, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(krp_verify, "datetime", ReportClock)
    assert (await worker.run_once(daily_report=True))["notifications_sent"] == 1
    assert (await worker.run_once(daily_report=True))["notifications_sent"] == 0
    assert len(transport.messages) == 1
    assert "21.11.2026" in transport.messages[0][1]
    assert "Необработанных заявок нет." in transport.messages[0][1]
    async with worker.database.sessions() as session:
        notifications = list(await session.scalars(select(Notification)))
        assert len(notifications) == 1
        assert notifications[0].dedupe_key == "krp-daily:2026-11-21:999"
        assert notifications[0].status == "sent"

    ReportClock.current += timedelta(days=1)
    await worker.run_once(daily_report=True)
    assert len(transport.messages) == 2
    assert "22.11.2026" in transport.messages[1][1]


@pytest.mark.parametrize("status", ["pending", "failed"])
async def test_daily_report_counts_not_yet_due_jobs(daily_worker, monkeypatch, status):
    worker, transport = daily_worker
    repository = Repository(worker.database)
    await repository.bind("123", "TokyoDance")
    submission, _, _ = await repository.finalize(
        123, ["FutureTwink"],
        [dict(telegram_file_id=f"f{i}", telegram_file_unique_id=f"u{i}") for i in (1, 2)],
        "Ноябрь 2026", date(2026, 11, 1), "future-draft", expected_main="TokyoDance",
    )
    async with repository.write_session() as session:
        job = await session.scalar(select(ProcessingJob).where(ProcessingJob.submission_id == submission.id))
        job.status = status
        job.attempts = 1
        job.available_at = utcnow() + timedelta(minutes=5)

    async def must_not_process(*args, **kwargs):
        raise AssertionError("A future job must not be taken early")

    monkeypatch.setattr(worker, "process", must_not_process)
    await worker.run_once(daily_report=True)
    assert len(transport.messages) == 1
    text = transport.messages[0][1]
    assert "Незавершённых заявок в очереди: 1" in text
    assert "Необработанных заявок нет." not in text
    if status == "failed":
        assert "после ошибки: 1" in text
    loaded = await repository.load_submission(submission.public_id)
    assert loaded.students[0].status == "pending"
    assert loaded.job.status == status


async def test_failed_daily_delivery_is_retried_by_maintenance_without_new_report(daily_worker):
    worker, transport = daily_worker
    transport.fail = True
    assert (await worker.run_once(daily_report=True))["notifications_sent"] == 0
    async with worker.repository.write_session() as session:
        notification = await session.scalar(select(Notification))
        assert notification.status == "failed"
        notification.available_at = utcnow() - timedelta(seconds=1)
    transport.fail = False
    assert (await worker.run_once(maintenance_only=True))["notifications_sent"] == 1
    assert (await worker.run_once(daily_report=True))["notifications_sent"] == 0
    assert len(transport.messages) == 1
    async with worker.database.sessions() as session:
        notifications = list(await session.scalars(select(Notification)))
        assert len(notifications) == 1
        assert notifications[0].attempts == 2
        assert notifications[0].status == "sent"


async def test_report_delivery_state_distinguishes_failure_backoff_and_already_sent(daily_worker):
    worker, transport = daily_worker
    transport.fail = True
    failed = await worker.report_daily()
    assert failed["notifications_sent"] == 0
    assert failed["daily_reports_sent"] == 0
    assert failed["daily_reports_pending"] == 1
    async with worker.database.sessions() as session:
        notification = await session.scalar(select(Notification))
        retry_at = notification.available_at
        assert notification.attempts == 1

    # A new report invocation must retain the existing retry deadline, not
    # create another notification or bypass delivery backoff.
    transport.fail = False
    waiting = await worker.report_daily()
    assert waiting["notifications_sent"] == 0
    assert waiting["daily_reports_pending"] == 1
    async with worker.repository.write_session() as session:
        notifications = list(await session.scalars(select(Notification)))
        assert len(notifications) == 1
        assert notifications[0].attempts == 1
        assert notifications[0].available_at == retry_at
        notifications[0].available_at = utcnow() - timedelta(seconds=1)

    assert (await worker.run_once(maintenance_only=True))["notifications_sent"] == 1
    already_sent = await worker.report_daily()
    assert already_sent["notifications_sent"] == 0
    assert already_sent["daily_reports_sent"] == 1
    assert already_sent["daily_reports_pending"] == 0
    assert len(transport.messages) == 1


async def test_agent_required_adapter_waits_without_creating_file_exchange(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    context = VerificationContext(
        submission_id="CRP-20261121-0001", telegram_user_id=123, telegram_username=None,
        recipient_main="TokyoDance", submitted_at="2026-11-21T07:00:00+00:00",
        submission_period="Ноябрь 2026", active_period="Ноябрь 2026",
        current_dkp_roster=["TokyoDance"], students=["Twink"], images=[], existing_students=[],
    )
    with pytest.raises(AgentResultPending, match="prepare/apply"):
        await AgentRequiredAdapter().verify(context)
    assert not list(tmp_path.iterdir())


async def test_agent_maintenance_skips_vision_jobs_but_recovers_queue_checkpoints(daily_worker, monkeypatch):
    worker, transport = daily_worker
    worker.adapter = AgentRequiredAdapter()
    await worker.repository.bind("123", "TokyoDance")
    created = []
    for number, phase in enumerate(("verification", "queue")):
        submission, _, _ = await worker.repository.finalize(
            123, [f"Twink{number}"],
            [dict(telegram_file_id=f"f{i}", telegram_file_unique_id=f"u{i}") for i in (1, 2)],
            "Ноябрь 2026", date(2026, 11, 1), f"draft{number}", expected_main="TokyoDance",
        )
        async with worker.repository.write_session() as session:
            job = await session.scalar(select(ProcessingJob).where(ProcessingJob.submission_id == submission.id))
            job.phase = phase
            job.attempts = 1
        created.append(submission.public_id)
    calls = []

    async def process(public_id, **kwargs):
        calls.append(public_id)
        return "processed"

    monkeypatch.setattr(worker, "process", process)
    assert (await worker.run_once(maintenance_only=True))["processed"] == 1
    assert calls == [created[1]]
    assert not transport.messages
    waiting = await worker.repository.load_submission(created[0])
    assert waiting.job.attempts == 1
    assert waiting.students[0].status == "pending"
    assert not (worker.data_dir / "agent").exists()


async def test_report_only_counts_completed_today_after_separate_apply(daily_worker, monkeypatch):
    worker, transport = daily_worker

    class ReportClock(datetime):
        @classmethod
        def now(cls, tz=None):
            value = datetime(2026, 11, 20, 21, 30, tzinfo=UTC)  # Nov 21 in Yekaterinburg.
            return value.astimezone(tz) if tz else value.replace(tzinfo=None)

    monkeypatch.setattr(krp_verify, "datetime", ReportClock)
    await worker.repository.bind("123", "TokyoDance")
    for number, (completed_at, status) in enumerate((
        (datetime(2026, 11, 20, 20, 0, tzinfo=UTC), "done"),
        (datetime(2026, 11, 20, 18, 59, tzinfo=UTC), "done"),  # Previous local day.
        (datetime(2026, 11, 21, 20, 0, tzinfo=UTC), "done"),  # Next local day.
        (datetime(2026, 11, 20, 20, 0, tzinfo=UTC), "pending"),
    )):
        submission, _, _ = await worker.repository.finalize(
            123, [f"CompletedTwink{number}"],
            [dict(telegram_file_id=f"f{i}", telegram_file_unique_id=f"u{i}") for i in (1, 2)],
            "Ноябрь 2026", date(2026, 11, 1), f"completed-draft{number}", expected_main="TokyoDance",
        )
        async with worker.repository.write_session() as session:
            saved = await session.get(Submission, submission.id)
            saved.agent_processed_at = datetime(2026, 11, 19, 10, 0, tzinfo=UTC)
            job = await session.scalar(select(ProcessingJob).where(ProcessingJob.submission_id == submission.id))
            job.status = status
            job.updated_at = completed_at

    async def must_not_query_or_process(*args, **kwargs):
        raise AssertionError("Report-only must not query Sheets or invoke verification")

    monkeypatch.setattr(worker.sheets, "get_queue_decisions", must_not_query_or_process)
    monkeypatch.setattr(worker, "process", must_not_query_or_process)
    summary = await worker.report_daily()
    assert summary == {"completed_today": 1, "outstanding": 1, "notifications_sent": 1,
                       "daily_reports_sent": 1, "daily_reports_pending": 0}
    assert "Заявок завершено за день: 1" in transport.messages[0][1]
    assert "Незавершённых заявок в очереди: 1" in transport.messages[0][1]
    assert "Необработанных заявок нет." not in transport.messages[0][1]
    assert (await worker.report_daily())["notifications_sent"] == 0
    assert len(transport.messages) == 1
