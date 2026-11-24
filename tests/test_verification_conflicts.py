"""Agent refusals need a deterministic cause; disputed judgments stay reviewable."""

import pytest
from sqlalchemy import select
from test_agent_cli import apply, judgment, prepare
from test_verification import make_context, make_result, make_student
from test_verification import setup_worker as setup_worker

from app.db.models import Notification
from app.integrations.agents.schemas import ExistingStudent, VerificationResult
from app.integrations.sheets import QueueRecord
from app.modules.dkp.verification import AgentVerificationService
from app.workers import krp_agent

SOURCE_CLAIM = "Агент утверждает: Twink1 уже подтверждён в другой заявке."


def assert_disputed_review(student, source=SOURCE_CLAIM):
    assert student.result == "review"
    assert not student.duplicate
    assert student.comment.startswith("REVIEW")
    assert "отказ агента" in student.comment.casefold()
    assert "не был подтверждён" in student.comment.casefold()
    assert "спорное, не установленный факт" in student.comment
    assert source in student.comment
    assert len(student.comment) <= 3000


@pytest.mark.parametrize("duplicate_claim", [False, True])
def test_unsubstantiated_agent_fail_becomes_review_not_pass(duplicate_claim):
    # duplicate=False reproduces an old checkpoint whose flag was corrected,
    # but whose unsupported fail verdict and original claim were persisted.
    context = make_context(existing_students=[
        ExistingStudent(submission_id="another", nickname="TwinkI", status="Подтверждено"),
    ])
    checked = AgentVerificationService.validate(context, make_result(context, students=[
        make_student(duplicate=duplicate_claim, result="fail", comment=SOURCE_CLAIM),
    ]))
    assert checked.recipient_eligible
    assert checked.students[0].contribution_valid
    assert_disputed_review(checked.students[0])


@pytest.mark.parametrize("submission_id,status", [
    ("CRP-20261120-0042", "pending"),
    ("CRP-20261120-0042", "approved"),
    ("CRP-20261120-0042", "На проверке"),
    ("CRP-20261120-0042", "Подтверждено"),
    ("another", "rejected"),
    ("another", "Отклонено"),
])
def test_nonblocking_registry_rows_cannot_validate_agent_duplicate_fail(submission_id, status):
    context = make_context(existing_students=[
        ExistingStudent(submission_id=submission_id, nickname="TWINK1", status=status),
    ])
    checked = AgentVerificationService.validate(context, make_result(context, students=[
        make_student(duplicate=True, result="fail", comment=SOURCE_CLAIM),
    ]))
    assert_disputed_review(checked.students[0])


@pytest.mark.parametrize("nickname,registered", [("Twink1", "ＴＷＩＮＫ１"), ("Straße", "STRASSE")])
@pytest.mark.parametrize("status", ["pending", "approved", "На проверке", "Подтверждено"])
def test_genuine_duplicate_uses_unicode_normalization_and_casefold(nickname, registered, status):
    context = make_context(students=[nickname], existing_students=[
        ExistingStudent(submission_id="another", nickname=registered, status=status),
    ])
    checked = AgentVerificationService.validate(context, make_result(context, students=[
        make_student(nickname=nickname, duplicate=False, result="pass"),
    ]))
    student = checked.students[0]
    assert student.nickname == nickname
    assert student.duplicate
    assert student.result == "fail"


@pytest.mark.parametrize("context_changes,student_changes", [
    ({"current_dkp_roster": []}, {}),
    ({"submission_dkp_roster": []}, {}),
    ({"current_dkp_roster": ["TokyoDance", "Twink1"]}, {}),
    ({"submission_dkp_roster": ["TokyoDance", "Twink1"]}, {}),
    ({}, {"cycle_contribution": 9999, "total_contribution": 9999}),
])
def test_real_hard_fail_wins_even_when_agent_duplicate_claim_is_wrong(context_changes, student_changes):
    context = make_context(**context_changes)
    checked = AgentVerificationService.validate(context, make_result(context, students=[
        make_student(duplicate=True, result="fail", comment=SOURCE_CLAIM, **student_changes),
    ]))
    assert not checked.students[0].duplicate
    assert checked.students[0].result == "fail"
    assert "FAIL" in checked.students[0].comment


@pytest.mark.parametrize("duplicate_claim", [False, True])
@pytest.mark.parametrize("long_comment", [False, True])
def test_disputed_checkpoint_revalidation_is_stable_and_warning_survives_max_comment(
    duplicate_claim, long_comment,
):
    source = SOURCE_CLAIM + " "
    comment = source.ljust(3000, "я") if long_comment else SOURCE_CLAIM
    context = make_context()
    checked = AgentVerificationService.validate(context, make_result(context, students=[
        make_student(duplicate=duplicate_claim, result="fail", comment=comment),
    ]))
    assert_disputed_review(checked.students[0])
    original = checked.model_dump(mode="json")
    for _ in range(3):
        restored = VerificationResult.model_validate_json(checked.model_dump_json())
        checked = AgentVerificationService.validate(context, restored)
        assert checked.model_dump(mode="json") == original


@pytest.mark.parametrize("source", [SOURCE_CLAIM, "FAIL — Ученик уже был подтверждён ранее"])
def test_new_proven_duplicate_precedes_previous_disputed_review_comment(source):
    context = make_context()
    previous = AgentVerificationService.validate(context, make_result(context, students=[
        make_student(duplicate=True, result="fail", comment=source),
    ]))
    assert_disputed_review(previous.students[0], source=source)
    changed = make_context(existing_students=[
        ExistingStudent(submission_id="later-approved", nickname="TWINK1", status="approved"),
    ])
    checked = AgentVerificationService.validate(changed, previous)
    assert checked.students[0].result == "fail"
    assert checked.students[0].duplicate
    assert checked.students[0].comment.startswith("FAIL")
    assert source in checked.students[0].comment
    restored = VerificationResult.model_validate_json(checked.model_dump_json())
    assert AgentVerificationService.validate(changed, restored).model_dump() == checked.model_dump()


@pytest.mark.parametrize("changes", [
    {"duplicate": True}, {"is_current_dkp_main": True}, {"contribution_valid": False},
])
def test_agent_pass_with_contradictory_flags_remains_review_after_flags_are_corrected(changes):
    context = make_context()
    checked = AgentVerificationService.validate(context, make_result(context, students=[
        make_student(result="pass", **changes),
    ]))
    assert checked.students[0].result == "review"
    assert not checked.students[0].duplicate
    assert not checked.students[0].is_current_dkp_main
    assert checked.students[0].contribution_valid
    assert AgentVerificationService.validate(context, checked).model_dump() == checked.model_dump()


async def assert_agent_review_is_durable(worker, submission, sheets, transport):
    saved = await worker.repository.load_submission(submission.public_id)
    assert saved.status == "awaiting_review"
    assert saved.job.status == "done"
    assert saved.students[0].status == "pending"
    assert saved.students[0].agent_result["result"] == "review"
    assert saved.students[0].agent_result["duplicate"] is False
    assert saved.submitted_at == submission.submitted_at
    assert len(sheets.rows) == 1
    row = next(iter(sheets.rows.values()))
    assert row.comment.startswith("[review]")
    assert SOURCE_CLAIM in row.comment
    assert row.submitted_at == submission.submitted_at
    assert row.period_title == submission.period_title
    report = await krp_agent.execute_command("report", worker.repository, worker=worker)
    assert report["destination"] == "agent"
    assert report["report"]["student_results_in_report"] == {"pass": 0, "review": 1, "fail": 0}
    assert "REVIEW: 1" in report["report"]["text"]
    assert "FAIL: 0" in report["report"]["text"]
    async with worker.database.sessions() as session:
        assert list(await session.scalars(select(Notification))) == []
    assert transport.messages == []


async def test_cli_false_duplicate_review_survives_ambiguous_queue_write_and_retry(setup_worker):
    worker, submission, _adapter, sheets, transport = setup_worker
    worker.report_destination = "agent"
    original_registry = sheets.get_student_registry

    async def registry_with_different_student():
        return [*await original_registry(),
                QueueRecord("another", "TwinkI", "Подтверждено", "TokyoDance", 50)]

    sheets.get_student_registry = registry_with_different_student
    prepared = await prepare(worker, submission)
    result = judgment(prepared, duplicate=True, result="fail", comment=SOURCE_CLAIM)
    sheets.fail_after_write = True
    first = await apply(worker, submission, result)
    assert not first["completed"]
    assert first["state"]["job"]["phase"] == "queue"
    assert first["state"]["students"][0]["verification"]["result"] == "review"
    first_comment = first["state"]["students"][0]["verification"]["comment"]
    # Recovery must use the persisted judgment, not replace it with a new pass.
    resumed = await apply(worker, submission, judgment(prepared))
    assert resumed["completed"] and resumed["resumed_checkpoint"]
    assert resumed["state"]["students"][0]["verification"]["comment"] == first_comment
    assert "PASS: 0" in resumed["report"] and "REVIEW: 1" in resumed["report"]
    await assert_agent_review_is_durable(worker, submission, sheets, transport)


async def test_cli_recovers_legacy_fail_checkpoint_with_already_corrected_duplicate_flag(setup_worker):
    worker, submission, _adapter, sheets, transport = setup_worker
    worker.report_destination = "agent"
    prepared = await prepare(worker, submission)
    legacy = judgment(prepared, duplicate=False, result="fail", comment=SOURCE_CLAIM)
    await worker._checkpoint(submission, legacy)
    resumed = await apply(worker, submission, judgment(prepared))
    assert resumed["completed"] and resumed["resumed_checkpoint"]
    assert resumed["state"]["students"][0]["verification"]["result"] == "review"
    assert "отказ агента" in resumed["report"].casefold()
    assert "не был подтверждён" in resumed["report"].casefold()
    await assert_agent_review_is_durable(worker, submission, sheets, transport)
