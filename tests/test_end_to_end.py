"""The complete MVP path, faking only Telegram, Google HTTP and vision I/O."""

from datetime import UTC, datetime

from test_sheets import FakeSheets, FixedDateTime
from test_telegram import Harness
from test_verification import FakeAdapter, FakeTransport

from app.db.models import Base
from app.integrations.sheets import GoogleSheetsService
from app.workers.krp_verify import KRPWorker


async def test_player_submission_worker_manual_approval_and_fresh_dkp(tmp_path, monkeypatch):
    monkeypatch.setattr("app.integrations.sheets.service.datetime", FixedDateTime)
    google = FakeSheets()
    monthly_row = google.data["Ноябрь 2026"][8]
    monthly_row[3] = 0  # Spreadsheet-calculated KRP before any manual approval.
    monthly_row[5] = False
    monthly_row[7] = 300
    sheets = GoogleSheetsService("spreadsheet", transport=google, timezone="Asia/Yekaterinburg")
    harness = Harness(f"sqlite+aiosqlite:///{tmp_path / 'end-to-end.db'}", sheets=sheets)
    async with harness.database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        # Telegram only resolves @username after first contact; identity belongs to
        # the Telegram ID and only the administrator assigns its main character.
        await harness.send("/start")
        await harness.send("/bind @player TokyoDance", user_id=999, username="clanleader")
        await harness.send("Внести учеников")
        await harness.send("Twink1, Twink2, Twink3")
        await harness.send(photo="clan", album="proof-album")
        await harness.send(photo="contribution-1", album="proof-album")
        await harness.send(photo="contribution-2")
        assert await harness.repository.list_pending() == []
        captured_at = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        await harness.send("Готово", at=captured_at)
        submission = (await harness.repository.list_pending())[0]
        assert len(submission.students) == 3
        assert len(submission.images) == 3
        assert not google.writes

        adapter, telegram = FakeAdapter(), FakeTransport()
        worker = KRPWorker(harness.database, sheets, adapter, telegram,
                           data_dir=tmp_path, admin_ids=[999], report_destination="telegram")
        counts = await worker.run_once(submission_id=submission.public_id)
        assert counts["processed"] == 1
        assert counts["notifications_sent"] == 1
        queue = [row for row in google.data["КРП Очередь"][1:] if row[0]]
        assert len(queue) == 3
        assert {row[0] for row in queue} == {submission.public_id}
        assert {row[3] for row in queue} == {"Twink1", "Twink2", "Twink3"}
        assert {row[8] for row in queue} == {"На проверке"}
        assert all(row[4] == 10000 for row in queue)
        assert all(row[5].startswith("=IF(") and row[10].startswith("=IF(") for row in queue)
        processed = await harness.repository.load_submission(submission.public_id)
        assert {student.status for student in processed.students} == {"pending"}
        assert {student.agent_result["result"] for student in processed.students} == {"pass"}
        assert processed.submitted_at == captured_at
        assert telegram.messages[0][0] == 999
        assert "Подано учеников: 3" in telegram.messages[0][1]
        assert "PASS: 3  REVIEW: 0  FAIL: 0" in telegram.messages[0][1]
        assert "Потенциальное DKP: 30" in telegram.messages[0][1]
        assert "ждёт ручной проверки" in telegram.messages[0][1]

        await harness.send("Мой DKP")
        assert "Ученики: 0" in harness.session.texts[-1]
        assert "Всего: 300" in harness.session.texts[-1]
        await worker.run_once(submission_id=submission.public_id)
        assert adapter.calls == 1
        assert len(telegram.messages) == 1
        assert len([row for row in google.data["КРП Очередь"][1:] if row[0]]) == 3

        # This block represents the clan leader's manual Sheet edit and Google's
        # external formula recalculation. The application never performs approval.
        for row in queue:
            row[8] = "Подтверждено"
        monthly_row[3] = 30
        monthly_row[7] = 330
        monthly_row[8] = 1_234_000_000
        await worker.run_once(maintenance_only=True)
        approved = await harness.repository.load_submission(submission.public_id)
        assert {student.status for student in approved.students} == {"approved"}
        assert approved.status == "approved"
        assert approved.submitted_at == captured_at
        await harness.send("Мой DKP")
        assert "Ученики: 30" in harness.session.texts[-1]
        assert "Всего: 330" in harness.session.texts[-1]
        assert "Предварительная выплата по DKP в конце месяца: 1 234 000 000 аден" in harness.session.texts[-1]
        assert "Предварительная сумма до закрытия месяца." not in harness.session.texts[-1]
    finally:
        await harness.close()
        await sheets.close()
