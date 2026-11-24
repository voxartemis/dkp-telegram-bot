"""Normalize saved month metadata; never move submission or financial dates.

Stop bot/scheduler and back up SQLite before --apply. The default is a read-only
dry run. This command does not contact Sheets or rewrite agent evidence/results;
deploy it together with the calendar-month Sheet and resolver correction.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import unicodedata
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from filelock import FileLock, Timeout
from sqlalchemy.engine import make_url

from app.config import Settings, get_settings

MONTHS = {name: number for number, name in enumerate((
    "январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август",
    "сентябрь", "октябрь", "ноябрь", "декабрь",
), 1)}


class PeriodMigrationConflict(RuntimeError):
    pass


def calendar_start(title: str) -> date:
    value = unicodedata.normalize("NFKC", title).strip().casefold()
    match = re.fullmatch(r"([а-я]+)\s*([0-9]{4})", value)
    if match is None or match[1] not in MONTHS:
        raise ValueError("unrecognized_period_title")
    return date(int(match[2]), MONTHS[match[1]], 1)


def plan_rows(rows: list[dict], timezone: ZoneInfo, jobs: dict[int, dict] | None = None) -> dict:
    changes, conflicts, refresh = [], [], []
    unchanged = 0
    for row in rows:
        public_id = row["public_id"]
        try:
            expected = calendar_start(row["period_title"])
            previous = date.fromisoformat(row["period_start"])
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}:[0-9]{2}"
                                r"(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})?", row["created_at"]):
                raise ValueError("invalid_submission_timestamp")
            submitted = datetime.fromisoformat(row["created_at"])
            # UTCDateTime deliberately stores naive UTC in SQLite.
            if submitted.tzinfo is None:
                submitted = submitted.replace(tzinfo=UTC)
            local_day = submitted.astimezone(timezone).date()
        except (TypeError, ValueError, OverflowError) as error:
            reason = str(error) if str(error) == "unrecognized_period_title" else "invalid_period_metadata"
            conflicts.append({"submission_id": public_id, "reason": reason})
            continue
        if previous.replace(day=1) != expected:
            reason = "period_title_and_start_month_disagree"
        elif local_day.replace(day=1) != expected:
            reason = "submitted_at_belongs_to_another_calendar_month"
        elif local_day < previous:
            reason = "submitted_at_precedes_saved_period_start"
        else:
            reason = None
        if reason:
            conflicts.append({"submission_id": public_id, "reason": reason})
        elif previous == expected:
            unchanged += 1
        else:
            job = (jobs or {}).get(row["id"], {})
            changes.append({"id": row["id"], "submission_id": public_id,
                            "period_title": row["period_title"], "old_start": previous.isoformat(),
                            "new_start": expected.isoformat(), "submitted_at": row["created_at"],
                            "status": row["status"], "job_status": job.get("status"),
                            "job_phase": job.get("phase")})
            if job.get("status") != "done":
                refresh.append(public_id)
    return {"rows_examined": len(rows), "already_canonical": unchanged,
            "changes": changes, "conflicts": conflicts, "refresh_agent_context_for": refresh}


def normalize_database(database_file: Path, timezone: ZoneInfo, *, apply: bool = False) -> dict:
    """Caller holds krp-worker.lock. A conflicting row prevents every update."""
    database_file = database_file.resolve()
    if not database_file.is_file():
        raise PeriodMigrationConflict("SQLite database not found; no database was created")
    mode = "rw" if apply else "ro"
    connection = sqlite3.connect(database_file.as_uri() + f"?mode={mode}", uri=True, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' "
                              "AND tbl_name='krp_submissions' LIMIT 1").fetchone():
            raise PeriodMigrationConflict("Submission triggers require manual review before metadata migration")
        rows = [dict(row) for row in connection.execute("SELECT * FROM krp_submissions ORDER BY id")]
        jobs = {row["submission_id"]: dict(row) for row in connection.execute(
            "SELECT submission_id,status,phase FROM processing_jobs")}
        plan = plan_rows(rows, timezone, jobs)
        if plan["conflicts"]:
            connection.rollback()
            return {"completed": False, "applied": False, **plan}
        if apply:
            before = {row["id"]: row for row in rows}
            for change in plan["changes"]:
                cursor = connection.execute(
                    "UPDATE krp_submissions SET period_start=? WHERE id=? AND period_start=?",
                    (change["new_start"], change["id"], change["old_start"]),
                )
                if cursor.rowcount != 1:
                    raise PeriodMigrationConflict("Submission changed during metadata normalization")
                actual = dict(connection.execute("SELECT * FROM krp_submissions WHERE id=?",
                                                 (change["id"],)).fetchone())
                expected = {**before[change["id"]], "period_start": change["new_start"]}
                if actual != expected:
                    raise PeriodMigrationConflict("Unexpected submission field change; transaction rolled back")
            connection.commit()
        else:
            connection.rollback()
        return {"completed": True, "applied": apply, **plan}
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def run(settings: Settings, *, apply: bool = False) -> dict:
    name = make_url(settings.database_url).database
    if not name or name == ":memory:" or not Path(name).is_file():
        raise PeriodMigrationConflict("Existing SQLite database is required")
    if (settings.data_dir / "submission-id-migration.pending.json").exists():
        raise PeriodMigrationConflict("Submission ID migration must finish first")
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(settings.data_dir / "krp-worker.lock"))
    try:
        lock.acquire(timeout=0)
    except Timeout:
        return {"completed": False, "applied": False, "busy": True}
    try:
        return normalize_database(Path(name), ZoneInfo(settings.timezone), apply=apply)
    finally:
        lock.release()


def main() -> None:
    parser = argparse.ArgumentParser(description="Normalize saved DKP months; stop bot/scheduler and back up first")
    parser.add_argument("--apply", action="store_true", help="Commit period_start changes; default is dry-run")
    args = parser.parse_args()
    try:
        result = run(get_settings(), apply=args.apply)
    except Exception as error:
        result = {"completed": False, "applied": False, "error_type": type(error).__name__}
        if isinstance(error, PeriodMigrationConflict):
            result["reason"] = str(error)
    print(json.dumps(result, ensure_ascii=False))
    if not result["completed"]:
        raise SystemExit(75 if result.get("busy") else 1)


if __name__ == "__main__":
    main()
