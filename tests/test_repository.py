from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.db.database import Database
from app.db.models import Base, Image, ProcessingJob, Student, Submission
from app.db.repository import (
    BindingChanged,
    DecisionConflict,
    InvalidSubmission,
    NotBound,
    Repository,
    UnknownUser,
)


@pytest.fixture
async def repository(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    repo = Repository(database)
    await repo.bind("123", "TokyoDance")
    yield repo
    await database.dispose()


def images():
    return [
        {"telegram_file_id": "file-1", "telegram_file_unique_id": "unique-1", "media_group_id": "album-1"},
        {"telegram_file_id": "file-2", "telegram_file_unique_id": "unique-2", "media_group_id": "album-1"},
    ]


async def submit(repo, token, names=None, **overrides):
    kwargs = dict(
        telegram_id=123, nicknames=names or ["TwinkOne"], images=images(),
        period_title="Ноябрь 2026", period_start=date(2026, 11, 1),
        draft_token=token, expected_main="TokyoDance",
    )
    kwargs.update(overrides)
    return await repo.finalize(**kwargs)


async def test_parallel_finalize_reserves_a_nickname_once(repository):
    left, right = await asyncio.gather(
        submit(repository, "left", ["Twink", "LeftOnly"]),
        submit(repository, "right", ["ＴＷＩＮＫ", "RightOnly"]),
    )
    assert sum(len(result[1]) for result in (left, right)) == 3
    assert sum(len(result[2]) for result in (left, right)) == 1
    async with repository.database.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Student)) == 3
        assert await session.scalar(select(func.count()).select_from(Submission)) == 2
        assert await session.scalar(select(func.count()).select_from(ProcessingJob)) == 2


async def test_partial_unique_index_is_final_race_barrier(repository):
    first, _, _ = await submit(repository, "one")
    second, _, _ = await submit(repository, "two", ["Different"])
    with pytest.raises(IntegrityError):
        async with repository.write_session() as session:
            session.add(Student(submission_id=second.id, nickname="TWINKONE",
                                normalized_nickname="twinkone", status="pending"))
    assert (await repository.load_submission(first.public_id)).students[0].status == "pending"


async def test_duplicate_finish_returns_existing_submission(repository):
    first, _, _ = await submit(repository, "same-draft")
    second, accepted, skipped = await submit(repository, "same-draft")
    assert second.id == first.id
    assert accepted == ["TwinkOne"]
    assert skipped == []
    async with repository.database.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Submission)) == 1
        assert await session.scalar(select(func.count()).select_from(Image)) == 2
    assert second.created_at.utcoffset().total_seconds() == 0


async def test_draft_recovery_checks_telegram_ownership(repository):
    submission, _, _ = await submit(repository, "private-draft")
    assert (await repository.find_finalized_draft(123, "private-draft")).id == submission.id
    assert await repository.find_finalized_draft(123, "unknown-draft") is None
    with pytest.raises(InvalidSubmission):
        await repository.find_finalized_draft(456, "private-draft")


async def test_rejected_student_can_be_resubmitted(repository):
    first, _, _ = await submit(repository, "first")
    assert await repository.sync_decisions([(first.public_id, "twinkone", "Отклонено")]) == 1
    second, accepted, _ = await submit(repository, "second", ["TwinkONE"])
    assert second.id != first.id
    assert accepted == ["TwinkONE"]
    assert (await repository.load_submission(first.public_id)).students[0].status == "rejected"
    assert (await repository.load_submission(second.public_id)).students[0].status == "pending"


async def test_ai_pass_does_not_approve_and_manual_approval_blocks_repeat(repository):
    first, _, _ = await submit(repository, "first")
    assert await repository.sync_decisions([(first.public_id, "TwinkOne", "pass")]) == 0
    assert (await repository.load_submission(first.public_id)).students[0].status == "pending"
    assert await repository.sync_decisions([(first.public_id, "TwinkOne", "Подтверждено")]) == 1
    second, accepted, skipped = await submit(repository, "second")
    assert second is None
    assert accepted == []
    assert skipped == ["TwinkOne"]


async def test_conflicting_manual_decision_keeps_reservations(repository):
    first, _, _ = await submit(repository, "first")
    await repository.sync_decisions([(first.public_id, "TwinkOne", "Отклонено")])
    second, _, _ = await submit(repository, "second")
    with pytest.raises(DecisionConflict):
        await repository.sync_decisions([(first.public_id, "TwinkOne", "Подтверждено")])
    assert (await repository.load_submission(first.public_id)).students[0].status == "rejected"
    assert (await repository.load_submission(second.public_id)).students[0].status == "pending"


async def test_observed_username_transfer_does_not_transfer_identity(repository):
    await repository.observe_user(123, "OldPlayer")
    await repository.observe_user(456, "oldplayer")
    old = await repository.get_user(123)
    new = await repository.get_user(456)
    assert old.main_character == "TokyoDance"
    assert old.active
    assert old.telegram_username is None
    assert new.main_character is None
    assert not new.active
    await repository.bind("@OLDPLAYER", "SecondMain")
    assert (await repository.get_user(456)).main_character == "SecondMain"
    assert (await repository.get_user(123)).main_character == "TokyoDance"


async def test_unknown_username_requires_first_contact(repository):
    with pytest.raises(UnknownUser):
        await repository.bind("@NeverSeen", "TokyoDance")
    user = await repository.bind("987", "AnotherMain")
    assert user.telegram_user_id == 987
    assert user.active


async def test_rebind_and_unbind_during_draft_are_checked(repository):
    await repository.bind("123", "NewMain")
    with pytest.raises(BindingChanged):
        await submit(repository, "changed")
    await repository.unbind("123")
    with pytest.raises(NotBound):
        await submit(repository, "unbound")
    assert await repository.list_pending() == []


async def test_two_distinct_images_are_required_and_failure_leaves_no_reservations(repository):
    same = images()[0]
    with pytest.raises(InvalidSubmission):
        await submit(repository, "missing-evidence", images=[same, same])
    assert await repository.reserved_nicknames(["twinkone"]) == set()
    assert await repository.list_pending() == []


async def test_submission_clock_is_explicit_utc_and_cannot_be_naive(repository):
    timestamp = datetime(2026, 11, 30, 23, 59, tzinfo=timezone(timedelta(hours=5)))
    submission, _, _ = await submit(repository, "captured-before-api", submitted_at=timestamp)
    assert submission.submitted_at == datetime(2026, 11, 30, 18, 59, tzinfo=UTC)
    assert submission.public_id.startswith("CRP-20261130-")
    with pytest.raises(InvalidSubmission):
        await submit(repository, "bad-clock", ["AnotherTwink"], submitted_at=datetime(2026, 11, 30, 23, 59))
    assert await repository.reserved_nicknames(["anothertwink"]) == set()


def test_migration_upgrade_check_and_downgrade(tmp_path):
    project = Path(__file__).resolve().parents[1]
    environment = dict(os.environ, DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path / 'migrated.db'}")
    for arguments in (("upgrade", "head"), ("upgrade", "head"), ("check",), ("downgrade", "base"), ("upgrade", "head")):
        result = subprocess.run(
            [sys.executable, "-m", "alembic", *arguments], cwd=project,
            env=environment, capture_output=True, text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
