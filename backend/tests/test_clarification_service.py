import asyncio
import json

import pytest

from sqlalchemy import select, func

from backend.app.models import (
    Agent,
    AgentSession,
    ActivityLog,
    Approval,
    Project,
    ProjectPlanRecord,
    Task,
    TaskDependency,
    TaskRun,
)

from backend.app.models.common import utc_now

from backend.app.models.enums import (
    AgentRole,
    ApprovalStatus,
    ApprovalType,
    ProjectStatus,
)

from backend.app.orchestrator.clarification_service import (
    ClarificationServiceError,
    list_plan_clarifications,
    persist_plan_clarifications,
)

from backend.app.orchestrator.planning_models import (
    ProjectPlan,
)
from backend.app.orchestrator.plan_records import calculate_context_hash, calculate_plan_hash

from backend.tests.test_task_service import sessions

from backend.tests.test_plan_persistence import (
    prepare_context,
    save_plan,
    valid_plan,
)

from backend.tests.test_plan_validator import (
    make_plan,
    make_question,
)


pytestmark = pytest.mark.asyncio


def clarification_plan():
    data = make_plan()

    first = make_question()

    second = make_question()
    second["reference_id"] = "QUESTION-002"
    second["category"] = "security"
    second["question"] = (
        "Should external network access be permitted?"
    )

    data["status"] = "needs_clarification"
    data["tasks"] = []
    data["clarifications"] = [first, second]

    return ProjectPlan.model_validate(data)


async def prepare_clarification(sessions):
    context = await prepare_context(sessions)
    plan = clarification_plan()
    # Simulate a clarification plan stored before questions were written atomically.
    record = await insert_legacy_plan(sessions, context, plan, version=1)
    return context, plan, record


async def insert_legacy_plan(sessions, context, plan, *, version):
    record = ProjectPlanRecord(
        project_id=context.project_id,
        manager_agent_id=context.project_manager.agent_id,
        version=version,
        status=plan.status.value,
        schema_version=plan.schema_version,
        content=plan.model_dump(mode="json"),
        content_hash=calculate_plan_hash(plan),
        context_hash=calculate_context_hash(context),
    )
    async with sessions() as session:
        session.add(record)
        await session.commit()
    return record


async def persist(sessions, context, record):
    async with sessions() as session:
        return await persist_plan_clarifications(
            session,
            context.project_id,
            record.id,
        )


async def count_rows(session, model):
    return await session.scalar(
        select(func.count()).select_from(model)
    )


async def assert_no_execution(sessions):
    async with sessions() as session:

        for model in (
            Task,
            TaskDependency,
            TaskRun,
            AgentSession,
        ):
            assert await count_rows(
                session,
                model,
            ) == 0


async def assert_no_clarifications(sessions):
    async with sessions() as session:
        assert await count_rows(
            session,
            Approval,
        ) == 0

        logs = await session.scalar(
            select(func.count())
            .select_from(ActivityLog)
            .where(
                ActivityLog.event_type
                == "clarifications.created"
            )
        )

        assert logs == 0


async def test_successful_persistence(sessions):
    context, plan, record = (
        await prepare_clarification(sessions)
    )

    result = await persist(
        sessions,
        context,
        record,
    )

    assert result.created is True
    assert result.project_id == context.project_id
    assert result.plan_id == record.id
    assert result.question_count == 2

    expected = {
        item.reference_id: item
        for item in plan.clarifications
    }

    async with sessions() as session:
        approvals = await list_plan_clarifications(
            session,
            context.project_id,
            record.id,
        )

        assert len(approvals) == 2

        for approval in approvals:
            question = expected[
                approval.plan_question_reference
            ]

            assert approval.id == result.approval_ids[
                question.reference_id
            ]

            assert approval.project_id == context.project_id
            assert approval.plan_id == record.id
            assert approval.task_id is None

            assert approval.requested_by_agent_id == (
                context.project_manager.agent_id
            )

            assert approval.status == ApprovalStatus.PENDING
            assert approval.question == question.question

            assert approval.recommendation == (
                question.recommendation
            )

            assert approval.response is None
            assert approval.resolved_by is None
            assert approval.resolved_at is None

            metadata = json.loads(approval.context)

            assert metadata["plan_version"] == record.version
            assert metadata["plan_content_hash"] == (
                record.content_hash
            )

            assert metadata["plan_context_hash"] == (
                record.context_hash
            )

            assert metadata["reference_id"] == (
                question.reference_id
            )

            assert metadata["category"] == (
                question.category.value
            )

            assert metadata["reason"] == question.reason
            assert metadata["options"] == question.options

        assert approvals[0].approval_type == (
            ApprovalType.REQUIREMENT
        )

        assert approvals[1].approval_type == (
            ApprovalType.SECURITY
        )

        logs = (
            await session.scalars(
                select(ActivityLog).where(
                    ActivityLog.event_type
                    == "clarifications.created"
                )
            )
        ).all()

        assert len(logs) == 1
        assert logs[0].details["plan_id"] == record.id
        assert logs[0].details["question_count"] == 2

        stored = await session.get(
            ProjectPlanRecord,
            record.id,
        )

        assert stored.delegated_at is None
        assert stored.status == "needs_clarification"

        project = await session.get(
            Project,
            context.project_id,
        )

        assert project.status == ProjectStatus.PLANNING

    await assert_no_execution(sessions)


async def test_repeated_persistence(sessions):
    context, _, record = (
        await prepare_clarification(sessions)
    )

    first = await persist(
        sessions, context, record
    )

    second = await persist(
        sessions, context, record
    )

    assert first.created is True
    assert second.created is False
    assert first.approval_ids == second.approval_ids

    async with sessions() as session:
        assert await count_rows(
            session,
            Approval,
        ) == 2

        logs = await session.scalar(
            select(func.count())
            .select_from(ActivityLog)
            .where(
                ActivityLog.event_type
                == "clarifications.created"
            )
        )

        assert logs == 1


async def test_existing_answer_preserved(sessions):
    context, _, record = (
        await prepare_clarification(sessions)
    )

    first = await persist(
        sessions, context, record
    )

    approval_id = first.approval_ids["QUESTION-001"]

    async with sessions() as session:

        approval = await session.get(
            Approval,
            approval_id,
        )

        # Simulate a previously recorded human answer.
        approval.status = ApprovalStatus.ANSWERED
        approval.response = "Use the existing service."
        approval.resolved_by = "test-user"
        approval.resolved_at = utc_now()

        await session.commit()

    second = await persist(
        sessions, context, record
    )

    assert second.created is False
    assert first.approval_ids == second.approval_ids

    async with sessions() as session:
        approval = await session.get(
            Approval,
            approval_id,
        )

        assert approval.status == ApprovalStatus.ANSWERED
        assert approval.response == "Use the existing service."
        assert approval.resolved_by == "test-user"
        assert approval.resolved_at is not None


async def test_concurrent_persistence(sessions):
    context, _, record = (
        await prepare_clarification(sessions)
    )

    first, second = await asyncio.gather(
        persist(sessions, context, record),
        persist(sessions, context, record),
    )

    assert first.approval_ids == second.approval_ids
    assert sum([first.created, second.created]) == 1

    async with sessions() as session:
        assert await count_rows(
            session,
            Approval,
        ) == 2

    await assert_no_execution(sessions)


async def test_missing_plan(sessions):
    context = await prepare_context(sessions)

    async with sessions() as session:
        with pytest.raises(
            ClarificationServiceError,
            match="does not exist",
        ):
            await persist_plan_clarifications(
                session,
                context.project_id,
                "missing-plan",
            )

    await assert_no_clarifications(sessions)


async def test_cross_project_persistence(sessions):
    _, _, record = (
        await prepare_clarification(sessions)
    )

    other = await prepare_context(sessions)

    with pytest.raises(
        ClarificationServiceError,
        match="does not exist",
    ):
        await persist(sessions, other, record)

    await assert_no_clarifications(sessions)


async def test_cross_project_listing(sessions):
    context, _, record = (
        await prepare_clarification(sessions)
    )

    await persist(sessions, context, record)

    other = await prepare_context(sessions)

    async with sessions() as session:
        with pytest.raises(
            ClarificationServiceError,
            match="does not exist",
        ):
            await list_plan_clarifications(
                session,
                other.project_id,
                record.id,
            )


async def test_ready_plan_rejected(sessions):
    context = await prepare_context(sessions)

    record = await save_plan(sessions, context)

    with pytest.raises(
        ClarificationServiceError,
        match="does not require clarification",
    ):
        await persist(sessions, context, record)

    await assert_no_clarifications(sessions)


async def test_outdated_plan_rejected(sessions):
    context, plan, record = (
        await prepare_clarification(sessions)
    )

    revised = plan.model_copy(
        update={"summary": "Revised clarification plan."}
    )

    await insert_legacy_plan(sessions, context, revised, version=2)

    with pytest.raises(
        ClarificationServiceError,
        match="latest project plan",
    ):
        await persist(sessions, context, record)

    await assert_no_clarifications(sessions)


async def test_changed_requirements(sessions):
    context, _, record = (
        await prepare_clarification(sessions)
    )

    async with sessions() as session:
        project = await session.get(
            Project,
            context.project_id,
        )

        project.requirements = "New project requirements."

        await session.commit()

    with pytest.raises(
        ClarificationServiceError,
        match="Planning context changed",
    ):
        await persist(sessions, context, record)

    await assert_no_clarifications(sessions)


async def test_changed_agent(sessions):
    context, _, record = (
        await prepare_clarification(sessions)
    )

    async with sessions() as session:
        agent = await session.scalar(
            select(Agent).where(
                Agent.project_id == context.project_id,
                Agent.role == AgentRole.FRONTEND,
            )
        )

        agent.enabled = False

        await session.commit()

    with pytest.raises(
        ClarificationServiceError,
        match="Planning context changed",
    ):
        await persist(sessions, context, record)

    await assert_no_clarifications(sessions)


async def test_invalid_project_status(sessions):
    context, _, record = (
        await prepare_clarification(sessions)
    )

    async with sessions() as session:
        project = await session.get(
            Project,
            context.project_id,
        )

        project.status = ProjectStatus.ACTIVE

        await session.commit()

    with pytest.raises(
        ClarificationServiceError,
        match="planning context is invalid",
    ):
        await persist(sessions, context, record)

    await assert_no_clarifications(sessions)


async def test_tampered_plan(sessions):
    context, _, record = (
        await prepare_clarification(sessions)
    )

    async with sessions() as session:
        stored = await session.get(
            ProjectPlanRecord,
            record.id,
        )

        stored.content = {
            **stored.content,
            "summary": "Tampered project plan.",
        }

        await session.commit()

    with pytest.raises(
        ClarificationServiceError,
        match="integrity check failed",
    ):
        await persist(sessions, context, record)

    await assert_no_clarifications(sessions)


async def test_inconsistent_mapping(sessions):
    context, _, record = (
        await prepare_clarification(sessions)
    )

    result = await persist(
        sessions, context, record
    )

    async with sessions() as session:
        approval = await session.get(
            Approval,
            result.approval_ids["QUESTION-001"],
        )

        await session.delete(approval)
        await session.commit()

    with pytest.raises(
        ClarificationServiceError,
        match="mapping is inconsistent",
    ):
        await persist(sessions, context, record)

    async with sessions() as session:
        assert await count_rows(
            session,
            Approval,
        ) == 1


async def test_tampered_clarification(sessions):
    context, _, record = (
        await prepare_clarification(sessions)
    )

    result = await persist(
        sessions, context, record
    )

    async with sessions() as session:
        approval = await session.get(
            Approval,
            result.approval_ids["QUESTION-001"],
        )

        approval.question = "Modified question."

        await session.commit()

    with pytest.raises(
        ClarificationServiceError,
        match="content is inconsistent",
    ):
        await persist(sessions, context, record)


async def test_existing_transaction_rejected(sessions):
    context, _, record = (
        await prepare_clarification(sessions)
    )

    async with sessions() as session:

        await count_rows(session, Approval)

        assert session.in_transaction()

        with pytest.raises(
            ClarificationServiceError,
            match="fresh session",
        ):
            await persist_plan_clarifications(
                session,
                context.project_id,
                record.id,
            )

        assert session.in_transaction()

        await session.rollback()

    await assert_no_clarifications(sessions)


async def test_transaction_rollback(
    sessions,
    monkeypatch,
):
    context, _, record = (
        await prepare_clarification(sessions)
    )

    async with sessions() as session:

        original_flush = session.flush
        calls = 0

        async def failing_flush(*args, **kwargs):
            nonlocal calls

            calls += 1

            if calls == 2:
                raise RuntimeError(
                    "Intentional clarification failure"
                )

            return await original_flush(
                *args,
                **kwargs,
            )

        monkeypatch.setattr(
            session,
            "flush",
            failing_flush,
        )

        with pytest.raises(
            RuntimeError,
            match="Intentional clarification failure",
        ):
            await persist_plan_clarifications(
                session,
                context.project_id,
                record.id,
            )

        assert not session.in_transaction()

    assert calls == 2

    await assert_no_clarifications(sessions)
    await assert_no_execution(sessions)


async def test_historical_question_access(sessions):
    context, _, record = (
        await prepare_clarification(sessions)
    )

    result = await persist(
        sessions, context, record
    )

    # Exercise historical access for data previously permitted by the old service.
    newer = await insert_legacy_plan(sessions, context, valid_plan(), version=2)

    assert newer.version > record.version

    async with sessions() as session:
        previous = await list_plan_clarifications(
            session,
            context.project_id,
            record.id,
        )

        assert {
            item.id for item in previous
        } == set(result.approval_ids.values())

        current = await list_plan_clarifications(
            session,
            context.project_id,
            newer.id,
        )

        assert current == []

    with pytest.raises(
        ClarificationServiceError,
        match="latest project plan",
    ):
        await persist(sessions, context, record)

    await assert_no_execution(sessions)
