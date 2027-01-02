import asyncio

from dataclasses import replace

import pytest

from sqlalchemy import select, func

from backend.app.models import (
    Agent,
    Project,
    ProjectPlanRecord,
    ActivityLog,
    Task,
    Approval,
)

from backend.app.models.enums import AgentRole

from backend.app.orchestrator.planning_models import (
    ProjectPlan,
)

from backend.app.orchestrator.project_intake import (
    build_planning_context,
)

from backend.app.orchestrator.plan_validator import (
    PlanValidationError,
)

from backend.app.orchestrator.plan_persistence import (
    PlanPersistenceError,
    calculate_hash,
    calculate_context_hash,
    calculate_plan_hash,
    persist_project_plan,
    list_project_plans,
    get_project_plan,
    get_latest_project_plan,
)

from backend.tests.test_task_service import sessions

from backend.tests.test_project_intake import (
    prepare_project,
)

from backend.tests.test_plan_validator import (
    make_plan,
    make_question,
)


async def prepare_context(sessions):
    project_id = await prepare_project(sessions)

    async with sessions() as session:
        return await build_planning_context(
            session,
            project_id,
        )


def valid_plan():
    return ProjectPlan.model_validate(make_plan())


async def save_plan(sessions, context, plan=None):
    if plan is None:
        plan = valid_plan()

    async with sessions() as session:
        return await persist_project_plan(
            session,
            context,
            plan,
        )


def test_hash_is_deterministic():
    assert calculate_hash(
        {"a": 1, "b": 2}
    ) == calculate_hash(
        {"b": 2, "a": 1}
    )


def test_hash_changes_with_content():
    assert calculate_hash(
        {"a": 1}
    ) != calculate_hash(
        {"a": 2}
    )


@pytest.mark.asyncio
async def test_context_hash_is_deterministic(sessions):
    context = await prepare_context(sessions)

    reversed_context = replace(
        context,
        available_agents=tuple(
            reversed(context.available_agents)
        ),
    )

    assert (
        calculate_context_hash(context)
        == calculate_context_hash(reversed_context)
    )


@pytest.mark.asyncio
async def test_first_plan_persisted(sessions):
    context = await prepare_context(sessions)
    plan = valid_plan()

    record = await save_plan(
        sessions,
        context,
        plan,
    )

    assert record.version == 1
    assert record.status == "ready"
    assert record.project_id == context.project_id

    assert record.manager_agent_id == (
        context.project_manager.agent_id
    )

    assert record.content == plan.model_dump(
        mode="json"
    )

    assert record.content_hash == (
        calculate_plan_hash(plan)
    )

    assert record.context_hash == (
        calculate_context_hash(context)
    )

    async with sessions() as session:
        stored = await session.get(
            ProjectPlanRecord,
            record.id,
        )

        assert stored is not None


@pytest.mark.asyncio
async def test_duplicate_plan_is_idempotent(sessions):
    context = await prepare_context(sessions)

    first = await save_plan(sessions, context)
    second = await save_plan(sessions, context)

    assert first.id == second.id
    assert second.version == 1

    async with sessions() as session:
        records = await list_project_plans(
            session,
            context.project_id,
        )

        assert len(records) == 1


@pytest.mark.asyncio
async def test_revised_plan_creates_new_version(sessions):
    context = await prepare_context(sessions)

    first = await save_plan(sessions, context)

    data = make_plan()
    data["summary"] = "Revised project plan."

    second = await save_plan(
        sessions,
        context,
        ProjectPlan.model_validate(data),
    )

    assert first.id != second.id
    assert second.version == 2

    async with sessions() as session:
        records = await list_project_plans(
            session,
            context.project_id,
        )

        assert [item.version for item in records] == [2, 1]

        latest = await get_latest_project_plan(
            session,
            context.project_id,
        )

        assert latest.id == second.id


@pytest.mark.asyncio
async def test_stale_requirements_rejected(sessions):
    context = await prepare_context(sessions)

    async with sessions() as session:
        project = await session.get(
            Project,
            context.project_id,
        )

        project.requirements = "Changed requirements."

        await session.commit()

    with pytest.raises(
        PlanPersistenceError,
        match="context changed",
    ):
        await save_plan(sessions, context)

    async with sessions() as session:
        assert await list_project_plans(
            session,
            context.project_id,
        ) == []


@pytest.mark.asyncio
async def test_disabled_agent_rejects_stale_plan(sessions):
    context = await prepare_context(sessions)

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
        PlanPersistenceError,
        match="context changed",
    ):
        await save_plan(sessions, context)


@pytest.mark.asyncio
async def test_invalid_plan_not_persisted(sessions):
    context = await prepare_context(sessions)

    data = make_plan()
    data["tasks"][0]["dependencies"] = ["UNKNOWN"]

    plan = ProjectPlan.model_validate(data)

    with pytest.raises(PlanValidationError):
        await save_plan(
            sessions,
            context,
            plan,
        )

    async with sessions() as session:
        assert await list_project_plans(
            session,
            context.project_id,
        ) == []


@pytest.mark.asyncio
async def test_clarification_plan_persisted(sessions):
    context = await prepare_context(sessions)

    data = make_plan()
    data["status"] = "needs_clarification"
    data["tasks"] = []
    data["clarifications"] = [make_question()]

    record = await save_plan(
        sessions,
        context,
        ProjectPlan.model_validate(data),
    )

    assert record.status == "needs_clarification"
    assert len(record.content["clarifications"]) == 1

    async with sessions() as session:
        approval = (await session.scalars(select(Approval))).one()
        assert approval.plan_id == record.id
        assert approval.project_id == context.project_id
        assert approval.plan_question_reference == "QUESTION-001"


@pytest.mark.asyncio
async def test_clarification_write_failure_rolls_back_plan(sessions, monkeypatch):
    context = await prepare_context(sessions)
    data = make_plan()
    data.update(status="needs_clarification", tasks=[], clarifications=[make_question()])
    plan = ProjectPlan.model_validate(data)

    async with sessions() as session:
        original_flush = session.flush

        async def failing_flush(*args, **kwargs):
            await original_flush(*args, **kwargs)
            if await session.scalar(select(func.count()).select_from(Approval)):
                raise RuntimeError("Failed after writing the approval")

        monkeypatch.setattr(session, "flush", failing_flush)
        with pytest.raises(RuntimeError, match="Failed after writing the approval"):
            await persist_project_plan(session, context, plan)
        assert not session.in_transaction()

    async with sessions() as session:
        for model in (ProjectPlanRecord, Approval):
            assert await session.scalar(select(func.count()).select_from(model)) == 0
        assert await session.scalar(
            select(func.count()).select_from(ActivityLog).where(
                ActivityLog.event_type.in_(["clarifications.created", "plan.persisted"])
            )
        ) == 0

    record = await save_plan(sessions, context, plan)
    duplicate = await save_plan(sessions, context, plan)
    assert record.id == duplicate.id
    assert record.version == 1


@pytest.mark.asyncio
async def test_project_plan_isolation(sessions):
    first_context = await prepare_context(sessions)
    second_context = await prepare_context(sessions)

    first = await save_plan(
        sessions,
        first_context,
    )

    second = await save_plan(
        sessions,
        second_context,
    )

    assert first.id != second.id
    assert first.version == second.version == 1

    async with sessions() as session:
        result = await get_project_plan(
            session,
            second_context.project_id,
            first.id,
        )

        assert result is None

        result = await get_project_plan(
            session,
            first_context.project_id,
            first.id,
        )

        assert result.id == first.id


@pytest.mark.asyncio
async def test_plan_persistence_does_not_create_tasks(
    sessions,
):
    context = await prepare_context(sessions)

    await save_plan(sessions, context)

    async with sessions() as session:
        for model in (Task, Approval):
            count = await session.scalar(
                select(func.count()).select_from(model)
            )

            assert count == 0


@pytest.mark.asyncio
async def test_activity_logged_once(sessions):
    context = await prepare_context(sessions)

    record = await save_plan(sessions, context)
    await save_plan(sessions, context)

    async with sessions() as session:
        logs = (
            await session.scalars(
                select(ActivityLog).where(
                    ActivityLog.project_id
                    == context.project_id,
                    ActivityLog.event_type
                    == "plan.persisted",
                )
            )
        ).all()

        assert len(logs) == 1
        assert logs[0].details["plan_id"] == record.id


@pytest.mark.asyncio
async def test_existing_transaction_rejected(sessions):
    context = await prepare_context(sessions)

    async with sessions() as session:
        await session.get(
            Project,
            context.project_id,
        )

        with pytest.raises(
            PlanPersistenceError,
            match="fresh session",
        ):
            await persist_project_plan(
                session,
                context,
                valid_plan(),
            )


@pytest.mark.asyncio
async def test_concurrent_duplicate_plan(sessions):
    context = await prepare_context(sessions)

    first, second = await asyncio.gather(
        save_plan(sessions, context),
        save_plan(sessions, context),
    )

    assert first.id == second.id

    async with sessions() as session:
        records = await list_project_plans(
            session,
            context.project_id,
        )

        assert len(records) == 1


@pytest.mark.asyncio
async def test_concurrent_revisions(sessions):
    context = await prepare_context(sessions)

    data = make_plan()
    data["summary"] = "Alternative project plan."

    first, second = await asyncio.gather(
        save_plan(sessions, context),
        save_plan(
            sessions,
            context,
            ProjectPlan.model_validate(data),
        ),
    )

    assert first.id != second.id

    assert {
        first.version,
        second.version,
    } == {1, 2}


@pytest.mark.asyncio
async def test_transaction_rollback(sessions, monkeypatch):
    context = await prepare_context(sessions)

    async with sessions() as session:
        original_flush = session.flush
        calls = 0

        async def failing_flush(*args, **kwargs):
            nonlocal calls
            calls += 1

            if calls == 2:
                raise RuntimeError(
                    "Simulated activity log failure"
                )

            return await original_flush(*args, **kwargs)

        monkeypatch.setattr(
            session,
            "flush",
            failing_flush,
        )

        with pytest.raises(
            RuntimeError,
            match="Simulated",
        ):
            await persist_project_plan(
                session,
                context,
                valid_plan(),
            )

    async with sessions() as session:
        assert await list_project_plans(
            session,
            context.project_id,
        ) == []

        count = await session.scalar(
            select(func.count())
            .select_from(ActivityLog)
            .where(
                ActivityLog.event_type == "plan.persisted"
            )
        )

        assert count == 0
