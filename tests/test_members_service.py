"""Member revocation is authorized, transactional, and preserves clan history."""

import asyncio
import json

import pytest
from sqlalchemy import select
from test_repository import submit

from app.db.database import Database
from app.db.models import Base, FSMRecord, RegistrationNotification
from app.db.repository import Repository, RepositoryError, UnknownUser
from app.registration.members import MembersPermissionDenied, MembersService, binding_token
from app.registration.service import RegistrationService


@pytest.fixture
async def members(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'members.db'}")
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    repository = Repository(database)
    await repository.bind("123", "TokyoDance")
    yield MembersService(repository, [900, 901])
    await database.dispose()


@pytest.mark.parametrize("actor", [123, "900", 900.0])
async def test_admin_authority_is_checked_before_any_repository_access(actor):
    service = MembersService(None, [900])
    for operation in (service.list_members(actor), service.get_member(actor, 123),
                      service.remove(actor, 123, "a" * 16)):
        with pytest.raises(MembersPermissionDenied):
            await operation


async def test_sorted_pages_include_only_active_bound_users(members):
    repo = members.repository
    await repo.bind("456", "ｅｌｉｎｅ")
    await repo.bind("789", "Eline")
    await repo.bind("321", "Алиенара")
    await repo.bind("777", "Inactive")
    await repo.unbind("777")
    await repo.observe_user(888, "unregistered")
    first = await members.list_members(900, page_size=2)
    last = await members.list_members(901, page=99, page_size=2)
    assert (first.total, first.pages, first.page) == (4, 2, 0)
    assert [user.telegram_user_id for user in first.members] == [456, 789]
    assert last.page == 1
    assert [user.telegram_user_id for user in last.members] == [123, 321]


async def test_empty_list_and_invalid_page_parameters(members):
    await members.repository.unbind("123")
    page = await members.list_members(900, page=100)
    assert (page.members, page.total, page.page, page.pages) == ([], 0, 0, 1)
    for kwargs in ({"page": -1}, {"page_size": 0}, {"page_size": 51}, {"page": True}):
        with pytest.raises(RepositoryError):
            await members.list_members(900, **kwargs)


async def test_get_member_includes_inactive_history_but_not_missing_users(members):
    await members.repository.unbind("123")
    user = await members.get_member(900, 123)
    assert user.main_character == "TokyoDance" and not user.active
    assert await members.get_member(900, 456) is None
    with pytest.raises(RepositoryError):
        await members.get_member(900, -123)
    with pytest.raises(UnknownUser):
        await members.remove(900, 456, "a" * 16)


async def test_remove_preserves_identity_submissions_students_and_images(members):
    repo = members.repository
    await repo.observe_user(123, "player")
    await repo.bind("456", "OtherMain")
    submission, _, _ = await submit(repo, "historical")
    user = await members.get_member(900, 123)
    removed, changed = await members.remove(900, 123, binding_token(user))
    assert changed and not removed.active
    assert (removed.id, removed.main_character, removed.telegram_username) == (user.id, "TokyoDance", "player")
    assert (await repo.get_user(456)).active
    saved = await repo.load_submission(submission.public_id)
    assert saved.status == submission.status and saved.main_character == "TokyoDance"
    assert len(saved.images) == 2 and len(saved.students) == 1
    assert saved.students[0].nickname == "TwinkOne" and saved.students[0].status == "pending"
    assert saved.job.status == "pending"
    repeated, changed = await members.remove(901, 123, binding_token(user))
    assert not changed and repeated.id == removed.id


@pytest.mark.parametrize("change", ["other_main", "same_main", "observe"])
async def test_stale_confirmation_never_revokes_updated_identity(members, change):
    repo = members.repository
    user = await members.get_member(900, 123)
    token = binding_token(user)
    if change == "observe":
        await repo.observe_user(123, "newusername")
    else:
        await repo.unbind("123")
        await repo.bind("123", "OtherMain" if change == "other_main" else "TokyoDance")
    with pytest.raises(RepositoryError, match="Данные участника изменились"):
        await members.remove(900, 123, token)
    assert (await repo.get_user(123)).active


async def test_parallel_confirmation_changes_registration_once(members):
    token = binding_token(await members.get_member(900, 123))
    outcomes = await asyncio.gather(members.remove(900, 123, token), members.remove(901, 123, token))
    assert sum(changed for _, changed in outcomes) == 1
    assert not (await members.repository.get_user(123)).active


async def test_revocation_retires_pending_registration_and_notices_only_for_target(members):
    repo = members.repository
    registration = RegistrationService(repo, [900, 901])
    await repo.unbind("123")
    approved, _ = await registration.submit(123, "Игрок", "TokyoDance")
    await registration.decide(approved.id, 900, True)
    await repo.unbind("123")
    pending, _ = await registration.submit(123, "Игрок", "TokyoDance")
    await repo.bind("123", "TokyoDance")  # A manual bind can coexist with an older pending application.
    await repo.observe_user(456, "other")
    other, _ = await registration.submit(456, "Другой игрок", "OtherMain")
    await members.remove(900, 123, binding_token(await members.get_member(900, 123)))
    cancelled = await registration.get_request(pending.id)
    assert cancelled.status == "cancelled" and cancelled.reviewed_by == 900
    assert cancelled.reviewed_at is not None
    assert (await registration.get_request(approved.id)).status == "approved"
    assert (await registration.get_request(other.id)).status == "pending"
    async with repo.database.sessions() as session:
        pending_notices = list(await session.scalars(select(RegistrationNotification).where(
            RegistrationNotification.status == "pending",
        )))
    assert {notice.request_id for notice in pending_notices} == {other.id}
    _, changed = await registration.decide(pending.id, 901, True)
    assert not changed and not (await repo.get_user(123)).active
    fresh, created = await registration.submit(123, "Игрок", "TokyoDance")
    assert created and fresh.id != pending.id and fresh.status == "pending"


async def test_revocation_clears_only_target_unfinished_forms(members):
    repo = members.repository
    target_keys = [json.dumps([42, 123, 123, None, None, "default"]),
                   json.dumps([42, -123, 123, 17, None, "default"])]
    kept_keys = [json.dumps([42, 456, 456, None, None, "default"]), "malformed",
                 json.dumps({"user_id": 123}), json.dumps([42, 123, "123", None, None, "default"])]
    async with repo.write_session() as session:
        session.add_all(FSMRecord(key=key, state="SubmissionForm:images", data={"draft_token": "draft"})
                        for key in target_keys + kept_keys)
    await members.remove(900, 123, binding_token(await members.get_member(900, 123)))
    async with repo.database.sessions() as session:
        for key in target_keys:
            record = await session.get(FSMRecord, key)
            assert record.state is None and record.data == {}
        for key in kept_keys:
            record = await session.get(FSMRecord, key)
            assert record.state == "SubmissionForm:images" and record.data == {"draft_token": "draft"}
