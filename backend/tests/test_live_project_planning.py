import os

from pathlib import Path

import pytest

from backend.app.core.settings import settings

from backend.app.models import ProjectPlanRecord

from backend.app.models.enums import ProjectStatus

from backend.app.orchestrator.planning_models import (
    PlanStatus,
)

from backend.app.orchestrator.project_intake import (
    build_planning_context,
)

from backend.app.orchestrator.planning_service import (
    generate_project_plan,
)

from backend.app.orchestrator.codex_planning_runner import (
    run_codex_planning,
)

from backend.tests.test_task_service import sessions

from backend.tests.test_project_intake import (
    prepare_project,
)

from backend.tests.test_planning_service import (
    assert_no_execution,
)


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.environ.get("RUN_LIVE_CODEX_PLANNING") != "1",
    reason="Live Codex planning requires explicit opt-in",
)
async def test_live_project_manager_planning(
    sessions,
    tmp_path,
):
    assert settings.automatic_execution_enabled is False

    requirements = """
    Build a small household expense tracking application.

    Requirements:
    - Allow users to record an expense with a date,
      amount, category, and description.
    - Store expenses locally using SQLite.
    - Show a list of recorded expenses.
    - Show total spending by category and month.
    - Provide a simple browser-based interface.
    - Include automated tests and independent review.
    - Use FastAPI for the backend and React for the frontend.
    - Use local development only.
    - No authentication is required for this prototype.
    - No paid services or external API integrations.
    - No cloud deployment or infrastructure changes.

    Produce a development plan only.
    Do not implement the application.
    """.strip()

    project_id = await prepare_project(
        sessions,
        requirements=requirements,
    )

    async with sessions() as session:
        database_path = Path(
            session.get_bind().url.database
        ).resolve()

        assert database_path == (
            tmp_path / "test.db"
        ).resolve()

        assert database_path != Path(
            "data/platform.db"
        ).resolve()

        context = await build_planning_context(
            session,
            project_id,
        )

    workspace = Path(context.workspace_path).resolve()

    assert workspace.is_relative_to(tmp_path.resolve())
    assert context.project_status == ProjectStatus.PLANNING
    assert not list(workspace.iterdir())

    print("\n=== LIVE PROJECT MANAGER TEST ===")
    print("Project:", context.project_name)
    print("Sandbox:", context.project_manager.sandbox_mode.value)
    print("Temporary database:", database_path)
    print("Temporary workspace:", workspace)

    print("\nRequesting one structured plan from Codex...")

    result = await generate_project_plan(
        sessions,
        project_id,
        runner=run_codex_planning,
        timeout=300,
    )

    plan = result.response.plan

    print("\n=== PLANNING RESULT ===")
    print("Plan ID:", result.plan_id)
    print("Version:", result.version)
    print("Status:", result.status.value)
    print("Summary:", plan.summary)
    print("Architecture:", plan.architecture)
    print("Task count:", result.task_count)
    print("Requires user:", result.requires_user)

    print("\n=== PLANNED TASKS ===")

    for task in plan.tasks:
        print(f"\n{task.reference_id}: {task.title}")
        print("  Agent:", task.assigned_role.value)
        print("  Priority:", task.priority.value)
        print("  Dependencies:", task.dependencies)

        print("  Acceptance criteria:")

        for criterion in task.acceptance_criteria:
            print("   -", criterion)

    print("\n=== CLARIFICATION QUESTIONS ===")

    for question in plan.clarifications:
        print(question.question)
        print("Reason:", question.reason)

    print("\n=== VALIDATED EXECUTION ORDER ===")
    print(result.response.validation.execution_order)

    assert result.status in {
        PlanStatus.READY,
        PlanStatus.NEEDS_CLARIFICATION,
    }

    assert result.response.validation.valid is True

    if result.status == PlanStatus.READY:
        assert result.task_count > 0
        assert result.ready_for_delegation is True
        assert result.requires_user is False

    else:
        assert result.task_count == 0
        assert result.requires_user is True

    async with sessions() as session:
        record = await session.get(
            ProjectPlanRecord,
            result.plan_id,
        )

        assert record is not None
        assert record.delegated_at is None

    assert not list(workspace.iterdir())

    await assert_no_execution(
        sessions,
        expected_plans=1,
    )

    assert settings.automatic_execution_enabled is False

    print("\n=== SAFETY VERIFICATION ===")
    print("Temporary database used: PASSED")
    print("Workspace unchanged: PASSED")
    print("Plan validation: PASSED")
    print("Plan persistence: PASSED")
    print("No task delegation: PASSED")
    print("No specialist execution: PASSED")
    print("Automatic execution disabled: PASSED")
