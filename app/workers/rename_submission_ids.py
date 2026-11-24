"""Offline, resumable public-ID maintenance; never alters financial decisions.

Stop bot and scheduler before --apply and leave them stopped on failure. The
durable marker also makes normal worker entrypoints refuse partial migrations.
Only КРП Очередь input ID/source/comment cells are renamed; formulas are untouched.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from filelock import FileLock, Timeout
from sqlalchemy.engine import make_url

from app.config import get_settings
from app.integrations.sheets import GoogleSheetsService
from app.integrations.sheets.service import QUEUE_TITLE, sheet_range
from app.modules.dkp.domain import normalize_nickname

MARKER = "submission-id-migration.pending.json"
OLD_ID = re.compile(r"KRP-\d{8}-\d{4,}\Z")
TABLE_COLUMNS = {
    "krp_submissions": ("public_id", "agent_result"),
    "krp_students": ("agent_result", "agent_comment"),
    "krp_images": ("local_path",),
    "processing_jobs": ("last_error",),
    "notifications": ("dedupe_key", "text", "last_error"),
}


class MigrationConflict(RuntimeError):
    """Current state disagrees with the backed-up migration plan."""


def save_text(path: Path, text: str) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.chmod(0o600)
    temporary.replace(path)


def save_json(path: Path, data) -> None:
    save_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def replace_ids(value: str, mapping: dict[str, str]) -> str:
    if not mapping:
        return value
    pattern = r"(?<![A-Za-z0-9_-])(?:" + "|".join(map(re.escape, mapping)) + r")(?![A-Za-z0-9_-])"
    return re.sub(pattern, lambda match: mapping[match[0]], value)


def rewrite_json(value, mapping):
    # Identity fields such as a student's nickname are not public submission IDs.
    if isinstance(value, dict):
        return {
            key: replace_ids(item, mapping) if key in {"submission_id", "local_path", "comment", "source"}
            and isinstance(item, str) else rewrite_json(item, mapping)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [rewrite_json(item, mapping) for item in value]
    return value


def read_tables(database_file: Path) -> dict:
    with sqlite3.connect(database_file.as_uri() + "?mode=ro", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        return {table: [dict(row) for row in connection.execute(f'SELECT * FROM "{table}" ORDER BY id')]
                for table in TABLE_COLUMNS}


def inside(path: Path, root: Path) -> Path:
    if path.is_symlink() or not path.resolve().is_relative_to(root):
        raise MigrationConflict("Unsafe runtime path; inspect manually")
    return path


def make_plan(tables: dict, queue: list, data_dir: Path) -> dict:
    submissions = {row["public_id"]: row for row in tables["krp_submissions"]}
    old_ids = {name for name in submissions if OLD_ID.fullmatch(name)}
    old_ids.update(str(row[0]) for row in queue[1:] if row and OLD_ID.fullmatch(str(row[0])))
    mapping = {name: "CRP-" + name[4:] for name in sorted(old_ids)}
    for old, new in mapping.items():
        if old in submissions and new in submissions:
            raise MigrationConflict("Both old and new IDs already exist in SQLite")
        if old not in submissions and new not in submissions:
            raise MigrationConflict("Ledger submission has no SQLite owner")

    db_changes = []
    for table, columns in TABLE_COLUMNS.items():
        for before in tables[table]:
            after = dict(before)
            for column in columns:
                value = before[column]
                if value is None:
                    continue
                if column == "agent_result":
                    decoded = json.loads(value)
                    rewritten = rewrite_json(decoded, mapping)
                    if rewritten != decoded:
                        after[column] = json.dumps(rewritten, ensure_ascii=False)
                else:
                    after[column] = replace_ids(value, mapping)
            if before != after:
                db_changes.append({"table": table, "id": before["id"], "before": before, "after": after})

    rows, keys = [], set()
    for number, values in enumerate(queue[1:], 2):
        before = list(values) + [""] * (12 - len(values))
        after = list(before)
        public_id = str(before[0])
        canonical_id = mapping.get(public_id, public_id)
        if canonical_id in mapping.values():
            owner = submissions.get(public_id) or submissions.get(canonical_id)
            if owner is None:
                # A CRP ledger row might coexist with its old SQLite ID on retry.
                owner = submissions.get("KRP-" + canonical_id[4:])
            student_keys = {student["normalized_nickname"] for student in tables["krp_students"]
                            if student["submission_id"] == owner["id"]}
            if (normalize_nickname(str(before[2])) != normalize_nickname(owner["main_character"])
                    or normalize_nickname(str(before[3])) not in student_keys):
                raise MigrationConflict("Ledger row recipient/student disagrees with SQLite")
            key = canonical_id, normalize_nickname(str(before[3]))
            if key in keys:
                raise MigrationConflict("Renaming would merge duplicate ledger keys")
            keys.add(key)
            for column in (0, 6, 11):
                if isinstance(before[column], str):
                    if before[column].startswith("="):
                        raise MigrationConflict("Unexpected formula in an editable ID/reference cell")
                    after[column] = replace_ids(before[column], mapping)
            if before != after:
                rows.append({"number": number, "before": before, "after": after})

    files = []
    for old, new in mapping.items():
        for relative, kind in ((Path("submissions") / old, "directory"),
                               (Path("agent/input") / (old + ".json"), "json"),
                               (Path("agent/output") / (old + ".json"), "json")):
            source = inside(data_dir / relative, data_dir)
            target = inside(data_dir / str(relative).replace(old, new), data_dir)
            if source.exists() and target.exists():
                raise MigrationConflict("Both old and new runtime paths exist; do not merge automatically")
            if source.exists():
                entry = {"old": str(relative), "new": str(target.relative_to(data_dir)), "kind": kind}
                if kind == "json":
                    original = source.read_text(encoding="utf-8")
                    entry["before"] = original
                    entry["after"] = json.dumps(rewrite_json(json.loads(original), mapping),
                                                ensure_ascii=False, indent=2) + "\n"
                elif not source.is_dir():
                    raise MigrationConflict("Expected an image directory")
                files.append(entry)
    return {"version": 1, "mapping": mapping, "database_changes": db_changes,
            "queue_changes": rows, "file_changes": files}


def check_database(connection, plan, *, require_after=False):
    connection.row_factory = sqlite3.Row
    for item in plan["database_changes"]:
        row = connection.execute(f'SELECT * FROM "{item["table"]}" WHERE id=?', (item["id"],)).fetchone()
        current = dict(row) if row else None
        acceptable = (item["after"],) if require_after else (item["before"], item["after"])
        if current not in acceptable:
            raise MigrationConflict("SQLite changed since backup; inspect manually")


def pending_sheet_writes(queue, plan, *, require_after=False):
    writes = []
    for item in plan["queue_changes"]:
        number = item["number"]
        if number > len(queue):
            raise MigrationConflict("Ledger row disappeared")
        current = list(queue[number - 1])
        current += [""] * (12 - len(current))
        for column in range(12):
            before, after = item["before"][column], item["after"][column]
            if current[column] != after:
                if require_after or current[column] != before or before == after:
                    raise MigrationConflict("Ledger changed since backup; inspect manually")
                writes.append({"range": sheet_range(QUEUE_TITLE, f"{chr(65 + column)}{number}"),
                               "values": [[after]]})
    return writes


def check_files(plan, data_dir):
    for item in plan["file_changes"]:
        source = inside(data_dir / item["old"], data_dir)
        target = inside(data_dir / item["new"], data_dir)
        if source.exists() == target.exists():
            raise MigrationConflict("Runtime paths are missing or conflict")
        current = source if source.exists() else target
        if item["kind"] == "directory":
            if not current.is_dir():
                raise MigrationConflict("Expected an image directory")
        else:
            expected = (item["before"],) if source.exists() else (item["before"], item["after"])
            if not current.is_file() or current.read_text(encoding="utf-8") not in expected:
                raise MigrationConflict("Legacy context changed since backup")


async def migrate(database_file: Path, data_dir: Path, sheets, *, apply=False) -> dict:
    """Caller must hold krp-worker.lock and stop polling/scheduler during apply."""
    database_file, data_dir = database_file.resolve(), data_dir.resolve()
    if not database_file.is_file():
        raise MigrationConflict("Production SQLite database not found")
    marker = data_dir / MARKER
    queue = await sheets._queue_snapshot()
    if marker.exists():
        plan = json.loads(marker.read_text(encoding="utf-8"))
        if plan["database_file"] != str(database_file):
            raise MigrationConflict("Migration marker belongs to another database")
    else:
        tables = read_tables(database_file)
        plan = make_plan(tables, queue, data_dir)
    summary = {"mapping": plan["mapping"], "database_rows": len(plan["database_changes"]),
               "sheet_rows": len(plan["queue_changes"]), "runtime_paths": len(plan["file_changes"])}
    if not apply or not plan["mapping"]:
        return {"completed": True, "applied": False, **summary}

    if not marker.exists():
        backup = data_dir / "backups" / ("crp-id-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ"))
        backup.mkdir(parents=True, mode=0o700)
        with sqlite3.connect(database_file) as source, sqlite3.connect(backup / "blackwood.sqlite3") as copy:
            source.backup(copy)
        (backup / "blackwood.sqlite3").chmod(0o600)
        save_json(backup / "queue-before.json", queue)
        plan.update(database_file=str(database_file), backup=str(backup))
        save_json(backup / "plan.json", plan)
        save_json(marker, plan)

    with sqlite3.connect(database_file) as connection:
        check_database(connection, plan)
    check_files(plan, data_dir)
    writes = pending_sheet_writes(queue, plan)
    if writes:
        # No blind retry: a lost response leaves the marker; the next run reads
        # exactly these fixed cells and writes only still-old values.
        await sheets._batch_write(writes)
    pending_sheet_writes(await sheets._queue_snapshot(), plan, require_after=True)

    for item in plan["file_changes"]:
        source = inside(data_dir / item["old"], data_dir)
        target = inside(data_dir / item["new"], data_dir)
        if source.exists():
            if target.exists():
                raise MigrationConflict("Both runtime paths exist during resume")
            if item["kind"] == "json" and source.read_text(encoding="utf-8") != item["before"]:
                raise MigrationConflict("Legacy context changed since backup")
            source.rename(target)
        if not target.exists():
            raise MigrationConflict("Runtime evidence path disappeared")
        if item["kind"] == "json":
            if target.read_text(encoding="utf-8") not in (item["before"], item["after"]):
                raise MigrationConflict("Legacy context changed during resume")
            save_text(target, item["after"])

    with sqlite3.connect(database_file) as connection:
        connection.execute("BEGIN IMMEDIATE")
        check_database(connection, plan)
        for item in plan["database_changes"]:
            columns = [column for column in TABLE_COLUMNS[item["table"]]
                       if item["before"][column] != item["after"][column]]
            assignment = ", ".join(f'"{column}"=?' for column in columns)
            connection.execute(f'UPDATE "{item["table"]}" SET {assignment} WHERE id=?',
                               [item["after"][column] for column in columns] + [item["id"]])
        check_database(connection, plan, require_after=True)
    pending_sheet_writes(await sheets._queue_snapshot(), plan, require_after=True)
    save_json(Path(plan["backup"]) / "completed.json", {"completed": True, **summary})
    marker.unlink()
    return {"completed": True, "applied": True, "backup": plan["backup"], **summary}


async def run(apply: bool):
    settings = get_settings()
    database_name = make_url(settings.database_url).database
    if not database_name or not Path(database_name).is_file():
        raise MigrationConflict("Production SQLite database not found")
    lock = FileLock(str(settings.data_dir / "krp-worker.lock"))
    try:
        lock.acquire(timeout=0)
    except Timeout:
        return {"completed": False, "busy": True}
    sheets = None
    try:
        sheets = GoogleSheetsService(settings.google_spreadsheet_id, settings.google_credentials_file,
                                     active_sheet=settings.dkp_active_sheet, timezone=settings.timezone)
        return await migrate(Path(database_name), settings.data_dir, sheets, apply=apply)
    finally:
        if sheets is not None:
            await sheets.close()
        lock.release()


def main():
    parser = argparse.ArgumentParser(description="Rename public KRP IDs to CRP; stop bot/scheduler first")
    parser.add_argument("--apply", action="store_true", help="Back up, rename, verify; default is dry-run")
    args = parser.parse_args()
    try:
        result = asyncio.run(run(args.apply))
    except Exception as error:
        result = {"completed": False, "error_type": type(error).__name__,
                  "action": "Keep bot/scheduler stopped. Inspect migration marker and resume; never delete it blindly."}
    print(json.dumps(result, ensure_ascii=False))
    if not result["completed"]:
        raise SystemExit(75 if result.get("busy") else 1)


if __name__ == "__main__":
    main()
