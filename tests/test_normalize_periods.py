"""Calendar metadata maintenance must never reassign historical financial dates."""

import json
import sqlite3
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest
from filelock import FileLock
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import Base, Image, ProcessingJob, Student, Submission, User
from app.workers.normalize_periods import PeriodMigrationConflict, main, normalize_database, plan_rows, run


@pytest.fixture
def database_file(tmp_path):
    path = tmp_path / "periods.sqlite3"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        user = User(telegram_user_id=123, main_character="TokyoDance", active=True)
        session.add(user)
        session.flush()
        for index, status in enumerate(("rejected", "approved", "pending"), 1):
            moment = datetime(2026, 11, 19 + index, 12, 13, 14, 123456, tzinfo=UTC)
            submission = Submission(
                public_id=f"CRP-202611{19 + index:02}-{index:04}", draft_token=f"draft-{index}", user=user,
                main_character="TokyoDance", period_title="Ноябрь 2026", period_start=date(2026, 11, 18),
                status=status, created_at=moment,
                agent_result={"historical": status} if index < 3 else None,
                agent_run_id=f"run-{index}" if index < 3 else None,
                agent_processed_at=moment if index < 3 else None,
            )
            submission.students = [Student(nickname=f"Twink{index}", normalized_nickname=f"twink{index}",
                                           status=status, agent_result={"result": status}, agent_comment="History")]
            submission.images = [Image(telegram_file_id=f"file-{index}", telegram_file_unique_id=f"unique-{index}",
                                       local_path=f"data/submissions/{submission.public_id}/proof.jpg")]
            submission.job = ProcessingJob(status="done" if index < 3 else "pending",
                                           phase="complete" if index < 3 else "verification", attempts=index)
            session.add(submission)
        session.commit()
    engine.dispose()
    return path


def snapshot(path):
    with sqlite3.connect(path) as connection:
        connection.row_factory = sqlite3.Row
        tables = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {table: [dict(row) for row in connection.execute(f'SELECT * FROM "{table}"')]
                for table in tables}


def settings_for(path):
    return Settings(_env_file=None, data_dir=path.parent, database_url=f"sqlite+aiosqlite:///{path}",
                    timezone="Asia/Yekaterinburg")


def test_dry_run_reports_three_changes_without_touching_any_table(database_file):
    before = snapshot(database_file)
    report = normalize_database(database_file, ZoneInfo("Asia/Yekaterinburg"))
    assert report["completed"] and not report["applied"]
    assert len(report["changes"]) == 3 and report["conflicts"] == []
    assert {row["new_start"] for row in report["changes"]} == {"2026-11-01"}
    assert {row["status"] for row in report["changes"]} == {"rejected", "approved", "pending"}
    assert report["refresh_agent_context_for"] == ["CRP-20261122-0003"]
    assert snapshot(database_file) == before


def test_apply_changes_only_period_start_and_is_idempotent(database_file):
    expected = snapshot(database_file)
    for row in expected["krp_submissions"]:
        row["period_start"] = "2026-11-01"
    first = normalize_database(database_file, ZoneInfo("Asia/Yekaterinburg"), apply=True)
    assert first["completed"] and first["applied"]
    assert snapshot(database_file) == expected
    second = normalize_database(database_file, ZoneInfo("Asia/Yekaterinburg"), apply=True)
    assert second["completed"] and second["changes"] == [] and second["already_canonical"] == 3
    assert snapshot(database_file) == expected


@pytest.mark.parametrize("column,value,reason", [
    ("created_at", "2026-12-02 00:00:00.000000", "submitted_at_belongs_to_another_calendar_month"),
    ("created_at", "2026-11-30 19:00:00.000000", "submitted_at_belongs_to_another_calendar_month"),
    ("created_at", "2026-11-15 12:00:00.000000", "submitted_at_precedes_saved_period_start"),
    ("period_title", "Декабрь 2026", "period_title_and_start_month_disagree"),
    ("period_title", "Архив", "unrecognized_period_title"),
    ("period_start", "invalid", "invalid_period_metadata"),
    ("created_at", "2026-11-20", "invalid_period_metadata"),
])
def test_one_ambiguous_row_blocks_all_changes(database_file, column, value, reason):
    with sqlite3.connect(database_file) as connection:
        connection.execute(f'UPDATE krp_submissions SET "{column}"=? WHERE id=3', (value,))
    before = snapshot(database_file)
    report = normalize_database(database_file, ZoneInfo("Asia/Yekaterinburg"), apply=True)
    assert not report["completed"] and not report["applied"]
    assert report["conflicts"] == [{"submission_id": "CRP-20261122-0003", "reason": reason}]
    assert snapshot(database_file) == before


def test_local_timezone_and_leap_month_define_the_calendar_boundary():
    row = {"id": 1, "public_id": "CRP-test", "period_title": "Февраль 2024",
           "period_start": "2024-02-18", "created_at": "2024-02-29 18:59:59.999999", "status": "pending"}
    report = plan_rows([row], ZoneInfo("Asia/Yekaterinburg"))
    assert report["conflicts"] == [] and report["changes"][0]["new_start"] == "2024-02-01"
    row["created_at"] = "2024-02-29 19:00:00.000000"
    assert plan_rows([row], ZoneInfo("Asia/Yekaterinburg"))["conflicts"][0]["reason"] == (
        "submitted_at_belongs_to_another_calendar_month")


def test_queue_checkpoint_and_saved_results_are_preserved(database_file):
    with sqlite3.connect(database_file) as connection:
        connection.execute("UPDATE processing_jobs SET status='failed',phase='queue',last_error='NetworkError' "
                           "WHERE submission_id=3")
        connection.execute("UPDATE krp_submissions SET agent_result=? WHERE id=3", ('{"students":[]}',))
    expected = snapshot(database_file)
    for row in expected["krp_submissions"]:
        row["period_start"] = "2026-11-01"
    report = normalize_database(database_file, ZoneInfo("Asia/Yekaterinburg"), apply=True)
    assert report["changes"][2]["job_phase"] == "queue"
    assert snapshot(database_file) == expected


def test_shared_worker_lock_prevents_apply(database_file):
    before = snapshot(database_file)
    settings = settings_for(database_file)
    with FileLock(str(settings.data_dir / "krp-worker.lock")):
        report = run(settings, apply=True)
    assert report == {"completed": False, "applied": False, "busy": True}
    assert snapshot(database_file) == before
    assert run(settings)["completed"]


def test_missing_database_is_never_created(tmp_path):
    missing = tmp_path / "missing.sqlite3"
    with pytest.raises(PeriodMigrationConflict):
        run(settings_for(missing), apply=True)
    assert not missing.exists()


def test_other_migration_marker_blocks_normalization(database_file):
    before = snapshot(database_file)
    (database_file.parent / "submission-id-migration.pending.json").write_text("{}")
    with pytest.raises(PeriodMigrationConflict, match="must finish first"):
        run(settings_for(database_file), apply=True)
    assert snapshot(database_file) == before


def test_submission_triggers_require_manual_review(database_file):
    with sqlite3.connect(database_file) as connection:
        connection.execute("CREATE TRIGGER unexpected_effect AFTER UPDATE OF period_start ON krp_submissions "
                           "BEGIN UPDATE krp_submissions SET status='rejected' WHERE id=NEW.id; END")
    before = snapshot(database_file)
    with pytest.raises(PeriodMigrationConflict, match="triggers"):
        normalize_database(database_file, ZoneInfo("Asia/Yekaterinburg"), apply=True)
    assert snapshot(database_file) == before


def test_cli_defaults_to_read_only_dry_run(database_file, monkeypatch, capsys):
    before = snapshot(database_file)
    monkeypatch.setattr("app.workers.normalize_periods.get_settings", lambda: settings_for(database_file))
    monkeypatch.setattr("sys.argv", ["normalize_periods"])
    main()
    report = json.loads(capsys.readouterr().out)
    assert report["completed"] and not report["applied"]
    assert snapshot(database_file) == before
