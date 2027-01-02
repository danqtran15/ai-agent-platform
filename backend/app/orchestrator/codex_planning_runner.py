from pathlib import Path

from backend.app.core.codex_client import (
    CodexClient,
    CodexError,
)

from backend.app.core.settings import settings

from backend.app.models.enums import (
    AgentRole,
    ProjectStatus,
    SandboxMode,
)

from backend.app.orchestrator.project_intake import (
    PlanningContext,
)

from backend.app.orchestrator.planning_prompt import (
    PlanningPrompt,
)

from backend.app.orchestrator.planning_models import (
    get_project_plan_schema,
)

from backend.app.services.workspace_service import (
    validate_project_workspace,
)


async def run_codex_planning(
    context: PlanningContext,
    prompt: PlanningPrompt,
    *,
    client_factory=CodexClient,
) -> str:
    """
    Execute one explicitly requested Project Manager
    planning turn.

    No task delegation, scheduler activation, database
    writes, or specialist execution occurs here.
    """

    if context.project_status != ProjectStatus.PLANNING:
        raise CodexError(
            "Project must be in planning status"
        )

    manager = context.project_manager

    if manager.role != AgentRole.PROJECT_MANAGER:
        raise CodexError(
            "Invalid Project Manager role"
        )

    if manager.sandbox_mode != SandboxMode.READ_ONLY:
        raise CodexError(
            "Project Manager requires read-only sandbox"
        )

    if prompt.output_schema != get_project_plan_schema():
        raise CodexError(
            "Unexpected Project Manager output schema"
        )

    workspace = validate_project_workspace(
        context.project_id,
        context.workspace_path,
    )

    params = {
        "cwd": str(workspace),
        "sandbox": "read-only",
        "approvalPolicy": "never",
        "ephemeral": True,
        "developerInstructions": (
            prompt.developer_instructions
        ),
    }

    if manager.model:
        params["model"] = manager.model

    async with client_factory(
        executable=settings.codex_executable,
        request_timeout=settings.codex_request_timeout,
    ) as client:

        result = await client.request(
            "thread/start",
            params,
        )

        # Verify the returned security configuration.

        if result.get("approvalPolicy") != "never":
            raise CodexError(
                "Codex approval policy verification failed"
            )

        sandbox = result.get("sandbox")

        if (
            not isinstance(sandbox, dict)
            or sandbox.get("type") != "readOnly"
            or sandbox.get("networkAccess", False) is not False
        ):
            raise CodexError(
                "Codex read-only sandbox verification failed"
            )

        actual_cwd = result.get("cwd")

        if (
            not isinstance(actual_cwd, str)
            or Path(actual_cwd).resolve() != workspace
        ):
            raise CodexError(
                "Codex workspace verification failed"
            )

        thread = result.get("thread", {})
        thread_id = thread.get("id")

        if not isinstance(thread_id, str) or not thread_id:
            raise CodexError(
                "Invalid Project Manager thread ID"
            )

        outcome = await client.run_task(
            thread_id,
            prompt.user_prompt,
            timeout=settings.codex_task_timeout,
            output_schema=prompt.output_schema,
            read_only=True,
        )

        if (
            outcome.get("status") != "completed"
            or outcome.get("error") is not None
        ):
            raise CodexError(
                "Project Manager turn did not complete"
            )

        response = outcome.get("response")

        if (
            not isinstance(response, str)
            or not response.strip()
        ):
            raise CodexError(
                "Project Manager returned an empty response"
            )

        return response
