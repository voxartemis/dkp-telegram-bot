import copy
import json
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import select
from test_repository import repository as repository
from test_repository import submit
from test_sheets import FakeSheets

from app.db.models import Image, Notification, Student, Submission
from app.integrations.sheets import GoogleSheetsService, SheetsUnavailable
from app.workers.rename_submission_ids import MARKER, MigrationConflict, migrate, rewrite_json

OLD = "KRP-20261120-0001"
NEW = "CRP-20261120-0001"


@pytest.fixture
async def migration_data(repository, tmp_path):
    submission, _, _ = await submit(repository, "id-migration")
    folder = tmp_path / "submissions" / OLD
    folder.mkdir(parents=True)
    (folder / "one.image").write_bytes(b"evidence-unchanged")
    legacy = tmp_path / "agent/input" / (OLD + ".json")
    legacy.parent.mkdir(parents=True)
    legacy.write_text(json.dumps({"context": {"submission_id": OLD, "images": [
        {"local_path": str(folder / "one.image")}]}}), encoding="utf-8")
    async with repository.write_session() as session:
        saved = await session.get(Submission, submission.id)
        saved.public_id = OLD
        saved.agent_result = {"submission_id": OLD, "students": [{"nickname": "TwinkOne", "comment": OLD}]}
        image = await session.scalar(select(Image).where(Image.submission_id == saved.id))
        image.local_path = str(folder / "one.image")
        student = await session.scalar(select(Student).where(Student.submission_id == saved.id))
        student.agent_comment = f"Reviewed {OLD}"
        session.add(Notification(dedupe_key=f"krp:{OLD}:run:999:0", chat_id=999,
                                 text=f"Report {OLD}", status="sent"))
    transport = FakeSheets()
    row = transport.data["КРП Очередь"][1]
    row[0], row[1], row[2], row[3] = OLD, 46347, "TokyoDance", "TwinkOne"
    row[4], row[6], row[7], row[8] = 35800, f"{OLD}; received timestamp", "123", "Подтверждено"
    row[11] = f"Judgment for {OLD}"
    sheets = GoogleSheetsService("fake", transport=transport)
    database_file = Path(repository.database.engine.url.database)
    return database_file, tmp_path, sheets, transport


async def test_dry_run_writes_nothing_and_apply_preserves_financial_fields(migration_data):
    database_file, data_dir, sheets, transport = migration_data
    original = copy.deepcopy(transport.data["КРП Очередь"])
    preview = await migrate(database_file, data_dir, sheets)
    assert preview["mapping"] == {OLD: NEW}
    assert preview["sheet_rows"] == 1 and not preview["applied"]
    assert not transport.writes and not (data_dir / MARKER).exists()
    result = await migrate(database_file, data_dir, sheets, apply=True)
    assert result["completed"] and result["applied"]
    backup = Path(result["backup"])
    assert (backup / "blackwood.sqlite3").is_file()
    assert json.loads((backup / "queue-before.json").read_text(encoding="utf-8")) == original
    current = transport.data["КРП Очередь"]
    assert current[1][0] == NEW and current[1][6].startswith(NEW)
    for index in (1, 2, 3, 4, 5, 7, 8, 9, 10):
        assert current[1][index] == original[1][index]
    assert current[2:] == original[2:]
    assert all(change["range"].split("!")[1][0] in "AGL"
               for request in transport.writes for change in request["data"])
    with sqlite3.connect(database_file) as db:
        assert db.execute("SELECT public_id FROM krp_submissions").fetchone()[0] == NEW
        assert json.loads(db.execute("SELECT agent_result FROM krp_submissions").fetchone()[0])["submission_id"] == NEW
        assert NEW in db.execute("SELECT text FROM notifications").fetchone()[0]
        assert db.execute("SELECT status FROM notifications").fetchone()[0] == "sent"
        assert db.execute("SELECT status FROM krp_students").fetchone()[0] == "pending"
        assert NEW in db.execute("SELECT local_path FROM krp_images WHERE local_path IS NOT NULL").fetchone()[0]
    assert (data_dir / "submissions" / NEW / "one.image").read_bytes() == b"evidence-unchanged"
    assert not (data_dir / "submissions" / OLD).exists()
    context = json.loads((data_dir / "agent/input" / (NEW + ".json")).read_text(encoding="utf-8"))
    assert context["context"]["submission_id"] == NEW
    assert NEW in context["context"]["images"][0]["local_path"]
    count = len(transport.writes)
    repeated = await migrate(database_file, data_dir, sheets, apply=True)
    assert repeated["mapping"] == {} and not repeated["applied"]
    assert len(transport.writes) == count


async def test_lost_sheet_response_keeps_marker_and_resumes_without_duplicate_write(migration_data):
    database_file, data_dir, sheets, transport = migration_data
    transport.lose_write_response_once = True
    with pytest.raises(SheetsUnavailable):
        await migrate(database_file, data_dir, sheets, apply=True)
    assert (data_dir / MARKER).is_file()
    with sqlite3.connect(database_file) as db:
        assert db.execute("SELECT public_id FROM krp_submissions").fetchone()[0] == OLD
    assert transport.data["КРП Очередь"][1][0] == NEW
    resumed = await migrate(database_file, data_dir, sheets, apply=True)
    assert resumed["completed"] and len(transport.writes) == 1
    assert not (data_dir / MARKER).exists()


async def test_intervening_manual_edit_is_never_overwritten(migration_data):
    database_file, data_dir, sheets, transport = migration_data
    transport.lose_write_response_once = True
    with pytest.raises(SheetsUnavailable):
        await migrate(database_file, data_dir, sheets, apply=True)
    transport.data["КРП Очередь"][1][8] = "Отклонено"
    with pytest.raises(MigrationConflict):
        await migrate(database_file, data_dir, sheets, apply=True)
    assert transport.data["КРП Очередь"][1][8] == "Отклонено"
    assert (data_dir / MARKER).exists()


async def test_failure_after_database_commit_can_resume_without_losing_evidence(migration_data):
    database_file, data_dir, sheets, transport = migration_data
    original_snapshot = sheets._queue_snapshot
    calls = 0

    async def temporary_read_failure():
        nonlocal calls
        calls += 1
        if calls == 3:
            raise SheetsUnavailable("final verification unavailable")
        return await original_snapshot()

    sheets._queue_snapshot = temporary_read_failure
    with pytest.raises(SheetsUnavailable):
        await migrate(database_file, data_dir, sheets, apply=True)
    assert (data_dir / MARKER).exists()
    with sqlite3.connect(database_file) as db:
        assert db.execute("SELECT public_id FROM krp_submissions").fetchone()[0] == NEW
    assert (data_dir / "submissions" / NEW / "one.image").read_bytes() == b"evidence-unchanged"
    resumed = await migrate(database_file, data_dir, sheets, apply=True)
    assert resumed["completed"] and len(transport.writes) == 1
    assert not (data_dir / MARKER).exists()


async def test_conflicting_ledger_key_refuses_before_any_mutation(migration_data):
    database_file, data_dir, sheets, transport = migration_data
    transport.data["КРП Очередь"][2] = list(transport.data["КРП Очередь"][1])
    transport.data["КРП Очередь"][2][0] = NEW
    with pytest.raises(MigrationConflict):
        await migrate(database_file, data_dir, sheets, apply=True)
    assert not transport.writes and not (data_dir / MARKER).exists()


async def test_existing_target_folder_refuses_before_sheet_mutation(migration_data):
    database_file, data_dir, sheets, transport = migration_data
    (data_dir / "submissions" / NEW).mkdir()
    with pytest.raises(MigrationConflict):
        await migrate(database_file, data_dir, sheets, apply=True)
    assert not transport.writes


def test_json_rewrite_keeps_actual_character_names():
    payload = {"submission_id": OLD, "recipient_main": OLD,
               "students": [{"nickname": OLD, "comment": f"from {OLD}"}]}
    value = rewrite_json(payload, {OLD: NEW})
    assert value["submission_id"] == NEW
    assert value["recipient_main"] == OLD
    assert value["students"][0]["nickname"] == OLD
    assert value["students"][0]["comment"] == f"from {NEW}"
