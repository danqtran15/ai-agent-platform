import asyncio

from copy import deepcopy

import pytest

from sqlalchemy import select, func

from backend.app.models import (
    Agent,
    AgentSession,
    ActivityLog,
    Project,
    ProjectPlanRecord,
    Task,
    TaskDependency,
    TaskRun,
)

from backend.app.models.enums import (
    AgentRole,
    ProjectStatus,
    TaskStatus,
)

from backend.app.orchestrator import plan_delegation

from backend.app.orchestrator.plan_delegation import (
    PlanDelegationError,
    delegate_project_plan,
)

from backend.app.orchestrator.planning_models import (
    ProjectPlan,
)

from backend.app.orchestrator.plan_persistence import (
    calculate_hash,
)

from backend.tests.test_task_service import sessions

from backend.tests.test_plan_persistence import (
    prepare_context,
    save_plan,
)

from backend.tests.test_project_intake import change_agent

from backend.tests.test_plan_validator import (
    make_plan,
    make_question,
)


pytestmark = pytest.mark.asyncio


async def prepare_plan(sessions, data=None):
    context = await prepare_context(sessions)

    plan = ProjectPlan.model_validate(
        data if data is not None else make_plan()
    )

    record = await save_plan(sessions, context, plan)

    return context, plan, record


async def delegate(sessions, context, record):
    async with sessions() as session:
        return await delegate_project_plan(
            session,
            context.project_id,
            record.id,
        )


async def count_rows(session, model):
    return await session.scalar(
        select(func.count()).select_from(model)
    )


async def assert_undelegated(sessions, record):
    async with sessions() as session:
        stored = await session.get(
            ProjectPlanRecord, record.id
        )

        assert stored.delegated_at is None

        assert await count_rows(session, Task) == 0
        assert await count_rows(session, TaskDependency) == 0
        assert await count_rows(session, TaskRun) == 0
        assert await count_rows(session, AgentSession) == 0

        logs = await session.scalar(
            select(func.count())
            .select_from(ActivityLog)
            .where(
                ActivityLog.event_type.in_(
                    ["task.created", "plan.delegated"]
                )
            )
        )

        assert logs == 0


async def test_successful_delegation(sessions):
    data = make_plan()

    data["tasks"][1]["dependencies"] = []
    data["tasks"][2]["dependencies"] = [
        "BACKEND", "FRONTEND"
    ]

    context, plan, record = await prepare_plan(
        sessions, data
    )

    result = await delegate(sessions, context, record)

    assert result.created is True
    assert result.project_id == context.project_id
    assert result.plan_id == record.id
    assert result.task_count == len(plan.tasks)

    expected_agents = {
        agent.role: agent.agent_id
        for agent in context.available_agents
    }

    async with sessions() as session:
        tasks = (
            await session.scalars(
                select(Task).where(
                    Task.plan_id == record.id
                )
            )
        ).all()

        assert len(tasks) == len(plan.tasks)

        by_reference = {
            task.plan_task_reference: task
            for task in tasks
        }

        for planned in plan.tasks:
            task = by_reference[planned.reference_id]

            assert task.id == result.task_ids[
                planned.reference_id
            ]

            assert task.project_id == context.project_id
            assert task.plan_id == record.id

            assert task.title == planned.title
            assert task.description == planned.description
            assert task.instructions == planned.instructions

            assert task.acceptance_criteria == "\n".join(
                planned.acceptance_criteria
            )

            assert task.priority == planned.priority

            assert task.assigned_agent_id == (
                expected_agents[planned.assigned_role]
            )

            assert task.status == TaskStatus.PENDING
            assert task.attempt_count == 0
            assert task.max_retries == 2

        dependencies = (
            await session.scalars(
                select(TaskDependency)
            )
        ).all()

        actual_edges = {
            (
                item.task_id,
                item.depends_on_task_id,
            )
            for item in dependencies
        }

        expected_edges = {
            (
                result.task_ids[planned.reference_id],
                result.task_ids[dependency],
            )
            for planned in plan.tasks
            for dependency in planned.dependencies
        }

        assert actual_edges == expected_edges

        stored = await session.get(
            ProjectPlanRecord, record.id
        )
        assert stored.delegated_at is not None

        project = await session.get(
            Project, context.project_id
        )
        assert project.status == ProjectStatus.PLANNING

        assert await count_rows(session, TaskRun) == 0
        assert await count_rows(session, AgentSession) == 0

        logs = (
            await session.scalars(
                select(ActivityLog).where(
                    ActivityLog.event_type == "plan.delegated"
                )
            )
        ).all()

        assert len(logs) == 1
        assert logs[0].details["plan_id"] == record.id
        assert logs[0].details["task_count"] == 4
        assert logs[0].details["dependency_count"] == 3


async def test_repeated_delegation(sessions):
    context, _, record = await prepare_plan(sessions)

    first = await delegate(sessions, context, record)
    second = await delegate(sessions, context, record)

    assert first.created is True
    assert second.created is False
    assert first.task_ids == second.task_ids

    async with sessions() as session:
        assert await count_rows(session, Task) == 4
        assert await count_rows(session, TaskDependency) == 3

        logs = await session.scalar(
            select(func.count())
            .select_from(ActivityLog)
            .where(
                ActivityLog.event_type == "plan.delegated"
            )
        )

        assert logs == 1


async def test_concurrent_delegation(sessions):
    context, _, record = await prepare_plan(sessions)

    first, second = await asyncio.gather(
        delegate(sessions, context, record),
        delegate(sessions, context, record),
    )

    assert first.task_ids == second.task_ids
    assert sum([first.created, second.created]) == 1

    async with sessions() as session:
        assert await count_rows(session, Task) == 4
        assert await count_rows(session, TaskDependency) == 3


async def test_missing_plan(sessions):
    context = await prepare_context(sessions)

    async with sessions() as session:
        with pytest.raises(
            PlanDelegationError,
            match="does not exist",
        ):
            await delegate_project_plan(
                session,
                context.project_id,
                "missing-plan",
            )


async def test_cross_project_delegation(sessions):
    context, _, record = await prepare_plan(sessions)
    other = await prepare_context(sessions)

    with pytest.raises(
        PlanDelegationError,
        match="does not exist",
    ):
        await delegate(sessions, other, record)

    await assert_undelegated(sessions, record)


async def test_outdated_plan(sessions):
    context, _, record = await prepare_plan(sessions)

    data = make_plan()
    data["summary"] = "Updated expense tracker plan."

    await save_plan(
        sessions,
        context,
        ProjectPlan.model_validate(data),
    )

    with pytest.raises(
        PlanDelegationError,
        match="latest project plan",
    ):
        await delegate(sessions, context, record)

    await assert_undelegated(sessions, record)


async def test_clarification_plan(sessions):
    data = make_plan()
    data["status"] = "needs_clarification"
    data["tasks"] = []
    data["clarifications"] = [make_question()]

    context, _, record = await prepare_plan(
        sessions, data
    )

    with pytest.raises(
        PlanDelegationError,
        match="Only ready plans",
    ):
        await delegate(sessions, context, record)

    await assert_undelegated(sessions, record)


async def test_disabled_agent(sessions):
    context, _, record = await prepare_plan(sessions)

    await change_agent(
        sessions,
        context.project_id,
        AgentRole.FRONTEND,
        enabled=False,
    )

    with pytest.raises(
        PlanDelegationError,
        match="context changed",
    ):
        await delegate(sessions, context, record)

    await assert_undelegated(sessions, record)


async def test_changed_requirements(sessions):
    context, _, record = await prepare_plan(sessions)

    async with sessions() as session:
        project = await session.get(
            Project, context.project_id
        )

        project.requirements = "New requirements."

        await session.commit()

    with pytest.raises(
        PlanDelegationError,
        match="context changed",
    ):
        await delegate(sessions, context, record)

    await assert_undelegated(sessions, record)


@pytest.mark.parametrize(
    "status",
    [
        ProjectStatus.ACTIVE,
        ProjectStatus.PAUSED,
        ProjectStatus.COMPLETED,
    ],
)
async def test_invalid_project_status(sessions, status):
    context, _, record = await prepare_plan(sessions)

    async with sessions() as session:
        project = await session.get(
            Project, context.project_id
        )

        project.status = status
        await session.commit()

    with pytest.raises(
        PlanDelegationError,
        match="planning status",
    ):
        await delegate(sessions, context, record)

    await assert_undelegated(sessions, record)


async def test_tampered_plan(sessions):
    context, _, record = await prepare_plan(sessions)

    async with sessions() as session:
        stored = await session.get(
            ProjectPlanRecord, record.id
        )

        content = deepcopy(stored.content)
        content["summary"] = "Tampered plan."
        stored.content = content

        await session.commit()

    with pytest.raises(
        PlanDelegationError,
        match="integrity check failed",
    ):
        await delegate(sessions, context, record)

    await assert_undelegated(sessions, record)


async def test_invalid_dependency_graph(sessions):
    context, _, record = await prepare_plan(sessions)

    async with sessions() as session:
        stored = await session.get(
            ProjectPlanRecord, record.id
        )

        content = deepcopy(stored.content)

        content["tasks"][0]["dependencies"] = [
            "REVIEW"
        ]

        stored.content = content
        stored.content_hash = calculate_hash(content)

        await session.commit()

    with pytest.raises(
        PlanDelegationError,
        match="Stored project plan is invalid",
    ):
        await delegate(sessions, context, record)

    await assert_undelegated(sessions, record)


async def test_second_plan_rejected(sessions):
    context, _, record = await prepare_plan(sessions)

    await delegate(sessions, context, record)

    data = make_plan()
    data["summary"] = "Second project plan."

    second = await save_plan(
        sessions,
        context,
        ProjectPlan.model_validate(data),
    )

    with pytest.raises(
        PlanDelegationError,
        match="different plan",
    ):
        await delegate(sessions, context, second)

    async with sessions() as session:
        assert await count_rows(session, Task) == 4

        stored = await session.get(
            ProjectPlanRecord, second.id
        )

        assert stored.delegated_at is None


async def test_transaction_rollback(
    sessions, monkeypatch
):
    context, _, record = await prepare_plan(sessions)

    original = plan_delegation.add_dependency

    calls = 0

    async def failing_dependency(*args, **kwargs):
        nonlocal calls

        calls += 1

        if calls == 2:
            raise RuntimeError(
                "Simulated dependency failure"
            )

        return await original(*args, **kwargs)

    monkeypatch.setattr(
        plan_delegation,
        "add_dependency",
        failing_dependency,
    )

    with pytest.raises(
        RuntimeError,
        match="Simulated dependency failure",
    ):
        await delegate(sessions, context, record)

    assert calls == 2

    await assert_undelegated(sessions, record)


async def test_existing_transaction_rejected(sessions):
    context, _, record = await prepare_plan(sessions)

    async with sessions() as session:

        await session.get(
            Project, context.project_id
        )

        with pytest.raises(
            PlanDelegationError,
            match="fresh session",
        ):
            await delegate_project_plan(
                session,
                context.project_id,
                record.id,
            )

    await assert_undelegated(sessions, record)


async def test_inconsistent_existing_mapping(sessions):
    context, _, record = await prepare_plan(sessions)

    result = await delegate(sessions, context, record)

    async with sessions() as session:
        task = await session.get(
            Task, result.task_ids["BACKEND"]
        )

        task.plan_id = None
        task.plan_task_reference = None

        await session.commit()

    with pytest.raises(
        PlanDelegationError,
        match="mapping is inconsistent",
    ):
        await delegate(sessions, context, record)

    async with sessions() as session:
        assert await count_rows(session, Task) == 4


async def test_undelegated_plan_with_linked_tasks(sessions):
    context, _, record = await prepare_plan(sessions)

    await delegate(sessions, context, record)

    async with sessions() as session:
        stored = await session.get(
            ProjectPlanRecord, record.id
        )

        stored.delegated_at = None

        await session.commit()

    with pytest.raises(
        PlanDelegationError,
        match="already contains linked tasks",
    ):
        await delegate(sessions, context, record)

    async with sessions() as session:
        assert await count_rows(session, Task) == 4
