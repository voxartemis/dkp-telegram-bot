import os
import sqlite3
import subprocess
import sys
from pathlib import Path


def test_award_migration_preserves_existing_admin_outbox_and_can_roll_back(tmp_path):
    project = Path(__file__).resolve().parents[1]
    database = tmp_path / "existing.sqlite3"
    environment = dict(os.environ, DATABASE_URL=f"sqlite+aiosqlite:///{database}")

    def migrate(*arguments):
        result = subprocess.run(
            [sys.executable, "-m", "alembic", *arguments], cwd=project,
            env=environment, capture_output=True, text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    migrate("upgrade", "0002")
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO notifications (dedupe_key,chat_id,text,status,attempts,available_at,created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ("old-report", 123, "Existing admin report", "pending", 2,
             "2026-11-25 10:00:00", "2026-11-24 10:00:00"),
        )
        before = connection.execute("SELECT * FROM notifications").fetchone()

    migrate("upgrade", "head")
    migrate("check")
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT kind,retryable FROM notifications").fetchone() == ("admin_report", 1)
        assert connection.execute("SELECT * FROM notifications").fetchone()[:-2] == before
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"award_items", "award_events", "award_sync_state"} <= tables
        assert connection.execute("SELECT count(*) FROM award_events").fetchone() == (0,)

    migrate("downgrade", "0002")
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT * FROM notifications").fetchone() == before
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"award_items", "award_events", "award_sync_state"}.isdisjoint(tables)
