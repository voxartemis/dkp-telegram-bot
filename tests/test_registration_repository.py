from __future__ import annotations

import asyncio
import os
import sqlite3
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.db.database import Database
from app.db.models import Base, RegistrationNotification, RegistrationRequest, utcnow
from app.db.repository import Repository
from app.registration.service import (
    AlreadyBound,
    RegistrationConflict,
    RegistrationError,
    RegistrationPermissionDenied,
    RegistrationService,
)


@pytest.fixture
async def registration(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'registration.db'}")
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    repo = Repository(database)
    await repo.observe_user(123, None)
    yield RegistrationService(repo, [900, 901])
    await database.dispose()


async def count(service, model):
    async with service.repository.database.sessions() as session:
        return await session.scalar(select(func.count()).select_from(model))


async def test_submission_waits_for_admin_and_does_not_require_username(registration):
    request, created = await registration.submit(123, "Игрок без тега", "  TokyoDance  ")
    assert created and request.requested_main == "TokyoDance"
    assert request.normalized_main == "tokyodance"
    assert request.user.telegram_username is None
    assert request.telegram_display_name == "Игрок без тега"
    assert not (await registration.repository.get_user(123)).active
    assert request.created_at.tzinfo is not None
    notices = await registration.due_notifications()
    assert {notice.chat_id for notice in notices} == {900, 901}
    assert all(notice.kind == "admin_request" for notice in notices)
    assert all(notice.request.user.telegram_user_id == 123 for notice in notices)


async def test_parallel_submit_reserves_one_request_and_one_outbox_per_admin(registration):
    left, right = await asyncio.gather(
        registration.submit(123, "Player", "TokyoDance"),
        registration.submit(123, "Player", "DifferentMain"),
    )
    assert left[0].id == right[0].id
    assert sum(result[1] for result in [left, right]) == 1
    assert await count(registration, RegistrationRequest) == 1
    assert await count(registration, RegistrationNotification) == 2
    assert (await registration.get_pending_for_user(123)).id == left[0].id


async def test_pending_unique_index_protects_even_direct_writes(registration):
    request, _ = await registration.submit(123, "Player", "TokyoDance")
    with pytest.raises(IntegrityError):
        async with registration.repository.write_session() as session:
            session.add(RegistrationRequest(user_id=request.user_id, telegram_display_name="Player",
                                            requested_main="Second", normalized_main="second", status="pending"))


@pytest.mark.parametrize("invalid", ["", " ", "One,Two", "One;Two", "One Two", "One\nTwo", "One\t", "One\u200b", "/bind", "x" * 129])
async def test_invalid_nickname_never_creates_request_or_outbox(registration, invalid):
    with pytest.raises(RegistrationError):
        await registration.submit(123, "Player", invalid)
    assert await count(registration, RegistrationRequest) == 0
    assert await count(registration, RegistrationNotification) == 0


async def test_admin_approval_binds_atomically_and_repeated_clicks_are_idempotent(registration):
    request, _ = await registration.submit(123, "Player", "TokyoDance")
    left, right = await asyncio.gather(
        registration.decide(request.id, 900, True), registration.decide(request.id, 901, True),
    )
    assert sum(result[1] for result in [left, right]) == 1
    user = await registration.repository.get_user(123)
    assert user.active and user.main_character == "TokyoDance"
    repeated, changed = await registration.decide(request.id, 900, False)
    assert not changed and repeated.status == "approved"
    assert repeated.reviewed_by in {900, 901}
    assert repeated.reviewed_at.tzinfo is not None
    notices = await registration.due_notifications()
    assert len(notices) == 1 and notices[0].kind == "player_decision" and notices[0].chat_id == 123
    assert await count(registration, RegistrationNotification) == 3


async def test_non_admin_cannot_approve_or_reject(registration):
    request, _ = await registration.submit(123, "Player", "TokyoDance")
    for decision in (True, False):
        with pytest.raises(RegistrationPermissionDenied):
            await registration.decide(request.id, 123, decision)
    assert (await registration.get_request(request.id)).status == "pending"
    assert not (await registration.repository.get_user(123)).active


async def test_rejection_preserves_identity_and_allows_another_request(registration):
    request, _ = await registration.submit(123, "Player", "Typo")
    rejected, changed = await registration.decide(request.id, 900, False)
    assert changed and rejected.status == "rejected"
    assert not (await registration.repository.get_user(123)).active
    second, created = await registration.submit(123, "Player", "TokyoDance")
    assert created and second.id != request.id
    assert second.status == "pending"


async def test_cancellation_only_affects_callers_request_and_old_buttons_cannot_bind(registration):
    await registration.repository.observe_user(456, "other")
    first, _ = await registration.submit(123, "Player", "TokyoDance")
    second, _ = await registration.submit(456, "Other", "Another")
    assert (await registration.cancel_pending(123)).id == first.id
    assert await registration.cancel_pending(123) is None
    assert (await registration.get_request(second.id)).status == "pending"
    outdated, changed = await registration.decide(first.id, 900, True)
    assert not changed and outdated.status == "cancelled"
    assert not (await registration.repository.get_user(123)).active
    assert {notice.request_id for notice in await registration.due_notifications()} == {second.id}


async def test_already_bound_player_cannot_replace_own_identity(registration):
    await registration.repository.bind("123", "Original")
    with pytest.raises(AlreadyBound):
        await registration.submit(123, "Player", "Different")
    assert (await registration.repository.get_user(123)).main_character == "Original"
    assert await count(registration, RegistrationRequest) == 0


async def test_stale_request_never_overwrites_manual_binding(registration):
    request, _ = await registration.submit(123, "Player", "Requested")
    await registration.repository.bind("123", "AdminSelected")
    with pytest.raises(RegistrationConflict):
        await registration.decide(request.id, 900, True)
    assert (await registration.repository.get_user(123)).main_character == "AdminSelected"
    assert (await registration.get_request(request.id)).status == "pending"
    await registration.decide(request.id, 900, False)
    assert (await registration.repository.get_user(123)).main_character == "AdminSelected"


async def test_normalized_main_cannot_be_approved_for_two_people(registration):
    await registration.repository.observe_user(456, None)
    first, _ = await registration.submit(123, "Player", "TokyoDance")
    second, _ = await registration.submit(456, "Other", "ＴｏｋｙｏＤａｎｃｅ")
    results = await asyncio.gather(
        registration.decide(first.id, 900, True), registration.decide(second.id, 900, True),
        return_exceptions=True,
    )
    assert sum(isinstance(result, RegistrationConflict) for result in results) == 1
    assert len(await registration.repository.list_bindings()) == 1


async def test_manual_binding_duplicate_detected_at_approval(registration):
    request, _ = await registration.submit(123, "Player", "TokyoDance")
    await registration.repository.bind("456", "TOKYODANCE")
    with pytest.raises(RegistrationConflict):
        await registration.decide(request.id, 900, True)
    assert not (await registration.repository.get_user(123)).active


async def test_notifications_survive_restart_and_backoff_does_not_drop_request(registration):
    request, _ = await registration.submit(123, "Player", "TokyoDance")
    notice = (await registration.due_notifications())[0]
    await registration.mark_failed(notice.id, "Network error", retry_after=60)
    restarted = RegistrationService(registration.repository, [900, 901])
    assert (await restarted.get_request(request.id)).status == "pending"
    due = await restarted.due_notifications()
    assert notice.id not in {item.id for item in due}
    async with registration.repository.write_session() as session:
        stored = await session.get(RegistrationNotification, notice.id)
        assert stored.attempts == 1 and stored.last_error == "Network error"
        stored.available_at = utcnow() - timedelta(seconds=1)
    assert notice.id in {item.id for item in await restarted.due_notifications()}
    await registration.mark_sent(notice.id)
    await registration.mark_failed(notice.id, "Late failure")
    async with registration.repository.database.sessions() as session:
        stored = await session.get(RegistrationNotification, notice.id)
        assert stored.status == "sent" and stored.sent_at is not None


async def test_pending_pagination_and_known_users_required(registration):
    first, _ = await registration.submit(123, "Player", "TokyoDance")
    await registration.repository.observe_user(456, None)
    second, _ = await registration.submit(456, "Other", "Another")
    assert [item.id for item in await registration.list_pending(limit=1)] == [first.id]
    assert [item.id for item in await registration.list_pending(limit=1, after_id=first.id)] == [second.id]
    with pytest.raises(RegistrationError):
        await registration.submit(999, "Unknown", "Third")
    with pytest.raises(RegistrationError):
        await RegistrationService(registration.repository, []).submit(123, "Player", "Another")


def test_migration_preserves_existing_binding_and_can_upgrade_from_old_database(tmp_path):
    project = Path(__file__).resolve().parents[1]
    database = tmp_path / "migration.db"
    env = dict(os.environ, DATABASE_URL=f"sqlite+aiosqlite:///{database}", DATA_DIR=str(tmp_path))
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "0001"], cwd=project, env=env,
                   check=True, capture_output=True)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO users (telegram_user_id, main_character, active, created_at, updated_at) "
            "VALUES (382892902, 'TokyoDance', 1, '2026-11-20', '2026-11-20')"
        )
        before = connection.execute("SELECT * FROM users").fetchall()
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=project, env=env,
                   check=True, capture_output=True)
    subprocess.run([sys.executable, "-m", "alembic", "check"], cwd=project, env=env,
                   check=True, capture_output=True)
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT * FROM users").fetchall() == before
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("0003_award_notifications",)
        assert connection.execute("SELECT COUNT(*) FROM registration_requests").fetchone() == (0,)
        assert connection.execute("SELECT COUNT(*) FROM registration_notifications").fetchone() == (0,)
