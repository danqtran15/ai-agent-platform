import asyncio
import json

from contextlib import asynccontextmanager

import pytest

from sqlalchemy import select, func

from backend.app.models import (
    AgentSession,
    ActivityLog,
    Approval,
    Project,
    ProjectPlanRecord,
    Task,
    TaskDependency,
    TaskRun,
)

from backend.app.models.enums import (
    AgentRole,
    ProjectStatus,
    SandboxMode,
)

from backend.app.orchestrator.planning_models import (
    PlanStatus,
    get_project_plan_schema,
)

from backend.app.orchestrator.planning_service import (
    generate_project_plan,
    PlanningServiceError,
)

from backend.app.orchestrator.planning_response import (
    PlanningResponseError,
)

from backend.app.orchestrator.plan_persistence import (
    PlanPersistenceError,
)

from backend.app.orchestrator.project_intake import (
    ProjectIntakeError,
)

from backend.tests.test_task_service import sessions

from backend.tests.test_plan_persistence import (
    prepare_context,
)

from backend.tests.test_project_intake import change_agent

from backend.tests.test_plan_validator import (
    make_plan,
    make_question,
)


pytestmark = pytest.mark.asyncio


async def ready_runner(context, prompt):
    return json.dumps(make_plan())


async def count_rows(session, model):
    return await session.scalar(
        select(func.count()).select_from(model)
    )


async def assert_no_execution(sessions, expected_plans=0, expected_approvals=0):
    async with sessions() as session:
        assert await count_rows(
            session, ProjectPlanRecord
        ) == expected_plans

        for model in (
            Task,
            TaskDependency,
            TaskRun,
            AgentSession,
        ):
            assert await count_rows(session, model) == 0
        assert await count_rows(session, Approval) == expected_approvals

        logs = await session.scalar(
            select(func.count())
            .select_from(ActivityLog)
            .where(
                ActivityLog.event_type == "plan.persisted"
            )
        )

        assert logs == expected_plans


async def test_successful_planning(sessions):
    context = await prepare_context(sessions)

    active_sessions = 0
    runner_calls = 0

    @asynccontextmanager
    async def tracked_factory():
        nonlocal active_sessions

        async with sessions() as session:
            active_sessions += 1

            try:
                yield session
            finally:
                active_sessions -= 1

    async def runner(actual_context, prompt):
        nonlocal runner_calls
        runner_calls += 1

        assert active_sessions == 0
        assert actual_context == context

        assert actual_context.project_manager.role == (
            AgentRole.PROJECT_MANAGER
        )

        assert actual_context.project_manager.sandbox_mode == (
            SandboxMode.READ_ONLY
        )

        assert context.requirements in prompt.user_prompt

        assert (
            prompt.output_schema
            == get_project_plan_schema()
        )

        return json.dumps(make_plan())

    result = await generate_project_plan(
        tracked_factory,
        context.project_id,
        runner=runner,
    )

    assert runner_calls == 1
    assert active_sessions == 0

    assert result.project_id == context.project_id
    assert result.version == 1
    assert result.status == PlanStatus.READY

    assert result.ready_for_delegation is True
    assert result.requires_user is False
    assert result.task_count == 4

    async with sessions() as session:
        record = await session.get(
            ProjectPlanRecord, result.plan_id
        )

        assert record is not None
        assert record.delegated_at is None

        assert record.content == (
            result.response.plan.model_dump(mode="json")
        )

        project = await session.get(
            Project, context.project_id
        )

        assert project.status == ProjectStatus.PLANNING

    await assert_no_execution(sessions, expected_plans=1)


async def test_clarification_response(sessions):
    context = await prepare_context(sessions)

    async def runner(context, prompt):
        data = make_plan()
        data["status"] = "needs_clarification"
        data["tasks"] = []
        data["clarifications"] = [make_question()]
        return json.dumps(data)

    result = await generate_project_plan(
        sessions,
        context.project_id,
        runner=runner,
    )

    assert result.status == PlanStatus.NEEDS_CLARIFICATION
    assert result.requires_user is True
    assert result.ready_for_delegation is False
    assert result.task_count == 0

    questions = result.response.clarification.questions

    assert len(questions) == 1
    assert questions[0].reference_id == "QUESTION-001"

    assert result.waiting_for_human
    assert result.clarification_progress.pending_count == 1
    await assert_no_execution(sessions, expected_plans=1, expected_approvals=1)


async def test_repeated_planning(sessions):
    context = await prepare_context(sessions)

    first = await generate_project_plan(
        sessions,
        context.project_id,
        runner=ready_runner,
    )

    second = await generate_project_plan(
        sessions,
        context.project_id,
        runner=ready_runner,
    )

    assert first.plan_id == second.plan_id
    assert first.version == second.version == 1

    await assert_no_execution(sessions, expected_plans=1)


async def test_concurrent_identical_planning(sessions):
    context = await prepare_context(sessions)

    async def generate():
        return await generate_project_plan(
            sessions,
            context.project_id,
            runner=ready_runner,
        )

    first, second = await asyncio.gather(
        generate(),
        generate(),
    )

    assert first.plan_id == second.plan_id

    await assert_no_execution(sessions, expected_plans=1)


async def test_requirements_change_during_planning(sessions):
    context = await prepare_context(sessions)

    async def runner(context, prompt):
        async with sessions() as session:
            project = await session.get(
                Project, context.project_id
            )

            project.requirements = "Changed requirements."

            await session.commit()

        return json.dumps(make_plan())

    with pytest.raises(
        PlanPersistenceError,
        match="context changed",
    ):
        await generate_project_plan(
            sessions,
            context.project_id,
            runner=runner,
        )

    await assert_no_execution(sessions)


async def test_agent_changes_during_planning(sessions):
    context = await prepare_context(sessions)

    async def runner(context, prompt):
        await change_agent(
            sessions,
            context.project_id,
            AgentRole.FRONTEND,
            enabled=False,
        )

        return json.dumps(make_plan())

    with pytest.raises(
        PlanPersistenceError,
        match="context changed",
    ):
        await generate_project_plan(
            sessions,
            context.project_id,
            runner=runner,
        )

    await assert_no_execution(sessions)


async def test_invalid_project_status(sessions):
    context = await prepare_context(sessions)

    async with sessions() as session:
        project = await session.get(
            Project, context.project_id
        )

        project.status = ProjectStatus.ACTIVE
        await session.commit()

    async def forbidden_runner(context, prompt):
        raise AssertionError("Runner must not be called")

    with pytest.raises(ProjectIntakeError):
        await generate_project_plan(
            sessions,
            context.project_id,
            runner=forbidden_runner,
        )

    await assert_no_execution(sessions)


async def test_missing_project(sessions):
    async def forbidden_runner(context, prompt):
        raise AssertionError("Runner must not be called")

    with pytest.raises(ProjectIntakeError):
        await generate_project_plan(
            sessions,
            "missing-project",
            runner=forbidden_runner,
        )

    await assert_no_execution(sessions)


@pytest.mark.parametrize(
    "response",
    [
        "",
        "This is not JSON.",
        '{"schema_version": "1.0"}',
        '{"status": "ready", "status": "ready"}',
        {"unexpected": "non-text response"},
    ],
)
async def test_invalid_model_response(sessions, response):
    context = await prepare_context(sessions)

    async def runner(context, prompt):
        return response

    with pytest.raises(PlanningResponseError):
        await generate_project_plan(
            sessions,
            context.project_id,
            runner=runner,
        )

    await assert_no_execution(sessions)


async def test_circular_dependencies(sessions):
    context = await prepare_context(sessions)

    async def runner(context, prompt):
        data = make_plan()

        data["tasks"][0]["dependencies"] = ["REVIEW"]

        return json.dumps(data)

    with pytest.raises(PlanningResponseError):
        await generate_project_plan(
            sessions,
            context.project_id,
            runner=runner,
        )

    await assert_no_execution(sessions)


async def test_planning_timeout(sessions):
    context = await prepare_context(sessions)

    stopped = asyncio.Event()

    async def runner(context, prompt):
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    with pytest.raises(
        PlanningServiceError,
        match="timed out",
    ):
        await generate_project_plan(
            sessions,
            context.project_id,
            runner=runner,
            timeout=0.05,
        )

    assert stopped.is_set()

    await assert_no_execution(sessions)


async def test_runner_failure(sessions):
    context = await prepare_context(sessions)

    async def runner(context, prompt):
        raise RuntimeError("Simulated model failure")

    with pytest.raises(
        PlanningServiceError,
        match="runner failed",
    ):
        await generate_project_plan(
            sessions,
            context.project_id,
            runner=runner,
        )

    await assert_no_execution(sessions)


async def test_planning_cancellation(sessions):
    context = await prepare_context(sessions)

    started = asyncio.Event()
    stopped = asyncio.Event()

    async def runner(context, prompt):
        started.set()

        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    task = asyncio.create_task(
        generate_project_plan(
            sessions,
            context.project_id,
            runner=runner,
        )
    )

    await asyncio.wait_for(
        started.wait(),
        timeout=5,
    )

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert stopped.is_set()

    await assert_no_execution(sessions)


@pytest.mark.parametrize(
    "timeout",
    [0, -1, float("inf"), float("nan")],
)
async def test_invalid_timeout(sessions, timeout):
    context = await prepare_context(sessions)

    async def forbidden_runner(context, prompt):
        raise AssertionError("Runner must not be called")

    with pytest.raises(
        PlanningServiceError,
        match="positive and finite",
    ):
        await generate_project_plan(
            sessions,
            context.project_id,
            runner=forbidden_runner,
            timeout=timeout,
        )

    await assert_no_execution(sessions)


async def test_failed_revision_preserves_existing_plan(sessions):
    context = await prepare_context(sessions)

    first = await generate_project_plan(
        sessions,
        context.project_id,
        runner=ready_runner,
    )

    async def invalid_runner(context, prompt):
        return "Invalid response"

    with pytest.raises(PlanningResponseError):
        await generate_project_plan(
            sessions,
            context.project_id,
            runner=invalid_runner,
        )

    async with sessions() as session:
        stored = await session.get(
            ProjectPlanRecord,
            first.plan_id,
        )

        assert stored is not None
        assert stored.version == 1
        assert stored.delegated_at is None

    await assert_no_execution(sessions, expected_plans=1)
