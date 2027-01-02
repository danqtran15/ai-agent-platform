import asyncio

import pytest

from sqlalchemy import select, func

from backend.app.models import (
    ActivityLog,
    Approval,
    Project,
)

from backend.app.models.enums import (
    ApprovalStatus,
    ApprovalType,
)

from backend.app.orchestrator.clarification_service import (
    ClarificationServiceError,
    list_plan_clarifications,
)

from backend.app.orchestrator.clarification_response_service import (
    record_clarification_response,
)

from backend.tests.test_task_service import sessions

from backend.tests.test_plan_persistence import (
    prepare_context,
    valid_plan,
)

from backend.tests.test_clarification_service import (
    prepare_clarification,
    insert_legacy_plan,
    persist,
    assert_no_execution,
)


pytestmark = pytest.mark.asyncio


async def prepare_questions(sessions):
    context, _, record = (
        await prepare_clarification(sessions)
    )

    result = await persist(
        sessions,
        context,
        record,
    )

    return context, record, result


async def answer(
    sessions,
    context,
    record,
    approval_id,
    response="Use the existing service.",
    resolved_by="test-user",
):
    async with sessions() as session:
        return await record_clarification_response(
            session,
            context.project_id,
            record.id,
            approval_id,
            response=response,
            resolved_by=resolved_by,
        )


async def answer_log_count(session):
    return await session.scalar(
        select(func.count())
        .select_from(ActivityLog)
        .where(
            ActivityLog.event_type
            == "clarification.answered"
        )
    )


async def assert_pending(
    sessions,
    context,
    record,
):
    async with sessions() as session:

        approvals = await list_plan_clarifications(
            session,
            context.project_id,
            record.id,
        )

        assert len(approvals) == 2

        for approval in approvals:
            assert approval.status == ApprovalStatus.PENDING
            assert approval.response is None
            assert approval.resolved_by is None
            assert approval.resolved_at is None

        assert await answer_log_count(session) == 0


async def test_partial_answer(sessions):
    context, record, questions = (
        await prepare_questions(sessions)
    )

    approval_id = questions.approval_ids[
        "QUESTION-001"
    ]

    result = await answer(
        sessions,
        context,
        record,
        approval_id,
    )

    assert result.recorded is True
    assert result.project_id == context.project_id
    assert result.plan_id == record.id
    assert result.approval_id == approval_id
    assert result.question_reference == "QUESTION-001"

    assert result.progress.question_count == 2
    assert result.progress.answered_count == 1
    assert result.progress.pending_count == 1
    assert result.progress.cancelled_count == 0
    assert result.ready_to_replan is False

    async with sessions() as session:

        approval = await session.get(
            Approval,
            approval_id,
        )

        assert approval.status == ApprovalStatus.ANSWERED
        assert approval.response == result.response
        assert approval.resolved_by == "test-user"
        assert approval.resolved_at is not None

        logs = (
            await session.scalars(
                select(ActivityLog).where(
                    ActivityLog.event_type
                    == "clarification.answered"
                )
            )
        ).all()

        assert len(logs) == 1
        assert logs[0].details["approval_id"] == approval_id
        assert logs[0].details["resolved_by"] == "test-user"
        assert logs[0].details["ready_to_replan"] is False

        assert "response" not in logs[0].details

    await assert_no_execution(sessions)


async def test_all_questions_answered(sessions):
    context, record, questions = (
        await prepare_questions(sessions)
    )

    for approval_id in questions.approval_ids.values():
        result = await answer(
            sessions,
            context,
            record,
            approval_id,
        )

    assert result.progress.question_count == 2
    assert result.progress.answered_count == 2
    assert result.progress.pending_count == 0
    assert result.progress.cancelled_count == 0
    assert result.ready_to_replan is True

    async with sessions() as session:
        assert await answer_log_count(session) == 2

    await assert_no_execution(sessions)


async def test_repeated_identical_answer(sessions):
    context, record, questions = (
        await prepare_questions(sessions)
    )

    approval_id = questions.approval_ids[
        "QUESTION-001"
    ]

    first = await answer(
        sessions,
        context,
        record,
        approval_id,
    )

    async with sessions() as session:
        approval = await session.get(
            Approval,
            approval_id,
        )
        original_timestamp = approval.resolved_at

    second = await answer(
        sessions,
        context,
        record,
        approval_id,
        response="  Use the existing service.  ",
    )

    assert first.recorded is True
    assert second.recorded is False
    assert first.response == second.response

    async with sessions() as session:
        approval = await session.get(
            Approval,
            approval_id,
        )

        assert approval.resolved_at == original_timestamp
        assert await answer_log_count(session) == 1


@pytest.mark.parametrize(
    "response,resolved_by",
    [
        ("Use a different service.", "test-user"),
        ("Use the existing service.", "another-user"),
    ],
)
async def test_conflicting_answer(
    sessions,
    response,
    resolved_by,
):
    context, record, questions = (
        await prepare_questions(sessions)
    )

    approval_id = questions.approval_ids[
        "QUESTION-001"
    ]

    await answer(
        sessions, context, record, approval_id
    )

    with pytest.raises(
        ClarificationServiceError,
        match="already has a recorded answer",
    ):
        await answer(
            sessions,
            context,
            record,
            approval_id,
            response=response,
            resolved_by=resolved_by,
        )

    async with sessions() as session:
        approval = await session.get(
            Approval,
            approval_id,
        )

        assert approval.response == (
            "Use the existing service."
        )

        assert approval.resolved_by == "test-user"
        assert await answer_log_count(session) == 1


async def test_concurrent_identical_answers(sessions):
    context, record, questions = (
        await prepare_questions(sessions)
    )

    approval_id = questions.approval_ids[
        "QUESTION-001"
    ]

    first, second = await asyncio.gather(
        answer(sessions, context, record, approval_id),
        answer(sessions, context, record, approval_id),
    )

    assert first.response == second.response
    assert sum([first.recorded, second.recorded]) == 1

    async with sessions() as session:
        assert await answer_log_count(session) == 1


async def test_concurrent_conflicting_answers(sessions):
    context, record, questions = (
        await prepare_questions(sessions)
    )

    approval_id = questions.approval_ids[
        "QUESTION-001"
    ]

    results = await asyncio.gather(
        answer(
            sessions,
            context,
            record,
            approval_id,
            response="Option A",
        ),
        answer(
            sessions,
            context,
            record,
            approval_id,
            response="Option B",
        ),
        return_exceptions=True,
    )

    errors = [
        item for item in results
        if isinstance(item, ClarificationServiceError)
    ]

    successes = [
        item for item in results
        if not isinstance(item, BaseException)
    ]

    assert len(errors) == 1
    assert len(successes) == 1
    assert successes[0].recorded is True

    assert "already has a recorded answer" in str(
        errors[0]
    )

    async with sessions() as session:
        approval = await session.get(
            Approval,
            approval_id,
        )

        assert approval.response == successes[0].response
        assert await answer_log_count(session) == 1


async def test_concurrent_different_questions(sessions):
    context, record, questions = (
        await prepare_questions(sessions)
    )

    results = await asyncio.gather(
        *[
            answer(
                sessions,
                context,
                record,
                approval_id,
            )
            for approval_id
            in questions.approval_ids.values()
        ]
    )

    assert all(item.recorded for item in results)

    assert sum(
        item.ready_to_replan
        for item in results
    ) == 1

    async with sessions() as session:
        assert await answer_log_count(session) == 2

    await assert_no_execution(sessions)


@pytest.mark.parametrize(
    "response,resolved_by,error",
    [
        ("", "user", "response cannot be empty"),
        ("   ", "user", "response cannot be empty"),
        (
            "x" * 10001,
            "user",
            "response exceeds maximum length",
        ),
        ("Yes", "", "identity cannot be empty"),
        (
            "Yes",
            "x" * 101,
            "identity exceeds maximum length",
        ),
        (None, "user", "response must be text"),
        ("Yes", None, "identity must be text"),
    ],
)
async def test_invalid_input(
    sessions,
    response,
    resolved_by,
    error,
):
    context, record, questions = (
        await prepare_questions(sessions)
    )

    with pytest.raises(
        ClarificationServiceError,
        match=error,
    ):
        await answer(
            sessions,
            context,
            record,
            questions.approval_ids["QUESTION-001"],
            response=response,
            resolved_by=resolved_by,
        )

    await assert_pending(
        sessions, context, record
    )


async def test_missing_approval(sessions):
    context, record, _ = (
        await prepare_questions(sessions)
    )

    with pytest.raises(
        ClarificationServiceError,
        match="does not exist for this project plan",
    ):
        await answer(
            sessions,
            context,
            record,
            "missing-approval",
        )

    await assert_pending(
        sessions, context, record
    )


async def test_cross_project_answer(sessions):
    context, record, questions = (
        await prepare_questions(sessions)
    )

    other = await prepare_context(sessions)

    with pytest.raises(
        ClarificationServiceError,
        match="Project plan does not exist",
    ):
        await answer(
            sessions,
            other,
            record,
            questions.approval_ids["QUESTION-001"],
        )

    await assert_pending(
        sessions, context, record
    )


async def test_outdated_plan_answer(sessions):
    context, record, questions = (
        await prepare_questions(sessions)
    )

    await insert_legacy_plan(sessions, context, valid_plan(), version=2)

    with pytest.raises(
        ClarificationServiceError,
        match="latest project plan",
    ):
        await answer(
            sessions,
            context,
            record,
            questions.approval_ids["QUESTION-001"],
        )

    await assert_pending(
        sessions, context, record
    )


async def test_changed_requirements(sessions):
    context, record, questions = (
        await prepare_questions(sessions)
    )

    async with sessions() as session:
        project = await session.get(
            Project,
            context.project_id,
        )

        project.requirements = "Updated requirements."

        await session.commit()

    with pytest.raises(
        ClarificationServiceError,
        match="Planning context changed",
    ):
        await answer(
            sessions,
            context,
            record,
            questions.approval_ids["QUESTION-001"],
        )

    await assert_pending(
        sessions, context, record
    )


async def test_cancelled_question_rejected(sessions):
    context, record, questions = (
        await prepare_questions(sessions)
    )

    approval_id = questions.approval_ids[
        "QUESTION-001"
    ]

    async with sessions() as session:
        approval = await session.get(
            Approval,
            approval_id,
        )

        approval.status = ApprovalStatus.CANCELLED

        await session.commit()

    with pytest.raises(
        ClarificationServiceError,
        match="Cancelled clarification cannot be answered",
    ):
        await answer(
            sessions,
            context,
            record,
            approval_id,
        )


async def test_cancelled_question_blocks_readiness(sessions):
    context, record, questions = (
        await prepare_questions(sessions)
    )

    async with sessions() as session:

        approval = await session.get(
            Approval,
            questions.approval_ids["QUESTION-001"],
        )

        approval.status = ApprovalStatus.CANCELLED

        await session.commit()

    result = await answer(
        sessions,
        context,
        record,
        questions.approval_ids["QUESTION-002"],
    )

    assert result.progress.pending_count == 0
    assert result.progress.answered_count == 1
    assert result.progress.cancelled_count == 1
    assert result.ready_to_replan is False


async def test_questions_not_persisted(sessions):
    context, _, record = (
        await prepare_clarification(sessions)
    )

    with pytest.raises(
        ClarificationServiceError,
        match="mapping is inconsistent",
    ):
        await answer(
            sessions,
            context,
            record,
            "missing-approval",
        )


async def test_invalid_pending_resolution(sessions):
    context, record, questions = (
        await prepare_questions(sessions)
    )

    approval_id = questions.approval_ids[
        "QUESTION-001"
    ]

    async with sessions() as session:

        approval = await session.get(
            Approval,
            approval_id,
        )

        approval.response = "Unexpected stored response."

        await session.commit()

    with pytest.raises(
        ClarificationServiceError,
        match="Pending clarification has resolution data",
    ):
        await answer(
            sessions,
            context,
            record,
            approval_id,
        )


async def test_incomplete_answered_resolution(sessions):
    context, record, questions = (
        await prepare_questions(sessions)
    )

    approval_id = questions.approval_ids[
        "QUESTION-001"
    ]

    async with sessions() as session:

        approval = await session.get(
            Approval,
            approval_id,
        )

        approval.status = ApprovalStatus.ANSWERED

        await session.commit()

    with pytest.raises(
        ClarificationServiceError,
        match="incomplete resolution data",
    ):
        await answer(
            sessions,
            context,
            record,
            approval_id,
        )


async def test_tampered_question(sessions):
    context, record, questions = (
        await prepare_questions(sessions)
    )

    approval_id = questions.approval_ids[
        "QUESTION-001"
    ]

    async with sessions() as session:
        approval = await session.get(
            Approval,
            approval_id,
        )

        approval.question = "Tampered question."

        await session.commit()

    with pytest.raises(
        ClarificationServiceError,
        match="content is inconsistent",
    ):
        await answer(
            sessions,
            context,
            record,
            approval_id,
        )


async def test_ordinary_approval_rejected(sessions):
    context, record, _ = (
        await prepare_questions(sessions)
    )

    async with sessions() as session:
        approval = Approval(
            project_id=context.project_id,
            requested_by_agent_id=(
                context.project_manager.agent_id
            ),
            approval_type=ApprovalType.PERMISSION,
            status=ApprovalStatus.PENDING,
            title="Ordinary approval",
            question="Permission required.",
        )

        session.add(approval)
        await session.flush()

        approval_id = approval.id

        await session.commit()

    with pytest.raises(
        ClarificationServiceError,
        match="does not exist for this project plan",
    ):
        await answer(
            sessions,
            context,
            record,
            approval_id,
        )

    await assert_pending(
        sessions, context, record
    )


async def test_existing_transaction_rejected(sessions):
    context, record, questions = (
        await prepare_questions(sessions)
    )

    async with sessions() as session:

        await answer_log_count(session)

        assert session.in_transaction()

        with pytest.raises(
            ClarificationServiceError,
            match="fresh session",
        ):
            await record_clarification_response(
                session,
                context.project_id,
                record.id,
                questions.approval_ids["QUESTION-001"],
                response="Yes",
                resolved_by="test-user",
            )

        assert session.in_transaction()

        await session.rollback()

    await assert_pending(
        sessions, context, record
    )


async def test_response_transaction_rollback(
    sessions,
    monkeypatch,
):
    context, record, questions = (
        await prepare_questions(sessions)
    )

    async with sessions() as session:

        original_flush = session.flush

        async def failing_flush(*args, **kwargs):

            await original_flush(
                *args,
                **kwargs,
            )

            raise RuntimeError(
                "Intentional response failure"
            )

        monkeypatch.setattr(
            session,
            "flush",
            failing_flush,
        )

        with pytest.raises(
            RuntimeError,
            match="Intentional response failure",
        ):
            await record_clarification_response(
                session,
                context.project_id,
                record.id,
                questions.approval_ids["QUESTION-001"],
                response="Yes",
                resolved_by="test-user",
            )

        assert not session.in_transaction()

    await assert_pending(
        sessions, context, record
    )

    await assert_no_execution(sessions)
