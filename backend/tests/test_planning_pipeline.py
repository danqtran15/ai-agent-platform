import json
from dataclasses import replace

import pytest

from backend.app.models.enums import (
    AgentRole,
    ProjectStatus,
    SandboxMode,
)

from backend.app.orchestrator.project_intake import (
    AgentCapability,
    PlanningContext,
)

from backend.app.orchestrator.planning_prompt import (
    build_planning_prompt,
    PlanningPromptError,
    MAX_CONTEXT_CHARACTERS,
)

from backend.app.orchestrator.planning_response import (
    parse_planning_response,
    PlanningResponseError,
    MAX_RESPONSE_CHARACTERS,
)

from backend.tests.test_plan_validator import (
    make_plan,
    make_question,
)


def make_context():
    manager = AgentCapability(
        agent_id="internal-manager-id",
        name="Project Manager",
        role=AgentRole.PROJECT_MANAGER,
        instructions="Coordinate project development.",
        sandbox_mode=SandboxMode.READ_ONLY,
        model=None,
    )

    specialists = tuple(
        AgentCapability(
            agent_id=f"internal-{role.value}-id",
            name=role.value.title(),
            role=role,
            instructions=f"Perform {role.value} tasks.",
            sandbox_mode=(
                SandboxMode.READ_ONLY
                if role == AgentRole.REVIEWER
                else SandboxMode.WORKSPACE_WRITE
            ),
            model=None,
        )
        for role in (
            AgentRole.BACKEND,
            AgentRole.FRONTEND,
            AgentRole.TESTER,
            AgentRole.REVIEWER,
        )
    )

    return PlanningContext(
        project_id="internal-project-id",
        project_name="Expense Tracker",
        description="Household expense management.",
        requirements="Build an expense tracker.",
        project_status=ProjectStatus.PLANNING,
        workspace_path="/private/workspace/path",
        project_manager=manager,
        available_agents=specialists,
    )


def test_prompt_contains_requirements():
    context = make_context()
    prompt = build_planning_prompt(context)

    assert context.requirements in prompt.user_prompt
    assert context.project_name in prompt.user_prompt


def test_prompt_contains_specialist_roles():
    prompt = build_planning_prompt(make_context())

    for role in (
        "backend",
        "frontend",
        "tester",
        "reviewer",
    ):
        assert f'"role": "{role}"' in prompt.user_prompt


def test_prompt_contains_safety_rules():
    prompt = build_planning_prompt(make_context())

    assert "read-only planning agent" in (
        prompt.developer_instructions
    )

    assert "Do not bypass sandbox" in (
        prompt.developer_instructions
    )

    assert "destructive operations" in (
        prompt.developer_instructions
    )


def test_prompt_contains_decision_policy():
    prompt = build_planning_prompt(make_context())

    assert "autonomous_categories" in (
        prompt.developer_instructions
    )

    assert "user_review_categories" in (
        prompt.developer_instructions
    )


def test_prompt_contains_output_schema():
    prompt = build_planning_prompt(make_context())

    assert prompt.output_schema["type"] == "object"
    assert prompt.output_schema["additionalProperties"] is False
    assert "tasks" in prompt.output_schema["properties"]


def test_prompt_excludes_internal_metadata():
    context = make_context()
    prompt = build_planning_prompt(context)

    combined = (
        prompt.developer_instructions
        + prompt.user_prompt
    )

    assert context.project_id not in combined
    assert context.workspace_path not in combined
    assert context.project_manager.agent_id not in combined

    for agent in context.available_agents:
        assert agent.agent_id not in combined


def test_requirements_remain_in_user_prompt():
    context = replace(
        make_context(),
        requirements="UNTRUSTED_REQUIREMENT_MARKER",
    )

    prompt = build_planning_prompt(context)

    assert "UNTRUSTED_REQUIREMENT_MARKER" in (
        prompt.user_prompt
    )

    assert "UNTRUSTED_REQUIREMENT_MARKER" not in (
        prompt.developer_instructions
    )


def test_prompt_is_deterministic():
    context = make_context()

    reversed_context = replace(
        context,
        available_agents=tuple(
            reversed(context.available_agents)
        ),
    )

    assert (
        build_planning_prompt(context)
        == build_planning_prompt(reversed_context)
    )


def test_empty_requirements_rejected():
    context = replace(
        make_context(),
        requirements=" ",
    )

    with pytest.raises(PlanningPromptError):
        build_planning_prompt(context)


def test_active_project_rejected():
    context = replace(
        make_context(),
        project_status=ProjectStatus.ACTIVE,
    )

    with pytest.raises(PlanningPromptError):
        build_planning_prompt(context)


def test_writable_manager_rejected():
    context = make_context()

    context = replace(
        context,
        project_manager=replace(
            context.project_manager,
            sandbox_mode=SandboxMode.WORKSPACE_WRITE,
        ),
    )

    with pytest.raises(PlanningPromptError):
        build_planning_prompt(context)


def test_invalid_manager_role_rejected():
    context = make_context()

    context = replace(
        context,
        project_manager=replace(
            context.project_manager,
            role=AgentRole.BACKEND,
        ),
    )

    with pytest.raises(PlanningPromptError):
        build_planning_prompt(context)


def test_missing_specialists_rejected():
    context = replace(
        make_context(),
        available_agents=(),
    )

    with pytest.raises(PlanningPromptError):
        build_planning_prompt(context)


def test_duplicate_specialists_rejected():
    context = make_context()

    context = replace(
        context,
        available_agents=(
            context.available_agents
            + (context.available_agents[0],)
        ),
    )

    with pytest.raises(PlanningPromptError):
        build_planning_prompt(context)


def test_writable_reviewer_rejected():
    context = make_context()

    context = replace(
        context,
        available_agents=tuple(
            replace(
                agent,
                sandbox_mode=SandboxMode.WORKSPACE_WRITE,
            )
            if agent.role == AgentRole.REVIEWER
            else agent
            for agent in context.available_agents
        ),
    )

    with pytest.raises(PlanningPromptError):
        build_planning_prompt(context)


def test_manager_cannot_be_specialist():
    context = make_context()

    context = replace(
        context,
        available_agents=(context.project_manager,),
    )

    with pytest.raises(PlanningPromptError):
        build_planning_prompt(context)


def test_oversized_context_rejected():
    context = replace(
        make_context(),
        requirements="x" * MAX_CONTEXT_CHARACTERS,
    )

    with pytest.raises(
        PlanningPromptError,
        match="size limit",
    ):
        build_planning_prompt(context)


def test_valid_ready_response():
    result = parse_planning_response(
        json.dumps(make_plan()),
        make_context(),
    )

    assert result.validation.valid
    assert result.clarification.ready_to_plan_tasks

    assert result.validation.execution_order == (
        "BACKEND",
        "FRONTEND",
        "TEST",
        "REVIEW",
    )


def test_valid_clarification_response():
    data = make_plan()

    data["status"] = "needs_clarification"
    data["tasks"] = []
    data["clarifications"] = [make_question()]

    result = parse_planning_response(
        json.dumps(data),
        make_context(),
    )

    assert result.validation.valid
    assert result.clarification.requires_user
    assert not result.clarification.ready_to_plan_tasks


@pytest.mark.parametrize(
    "response",
    [
        "",
        "   ",
        "This is not JSON.",
        "{invalid}",
        "```json\n{}\n```",
        "{}{}",
        "null",
        "[]",
        '{"status":"ready","status":"ready"}',
        '{"value":NaN}',
        '{"value":Infinity}',
    ],
)
def test_invalid_response_rejected(response):
    with pytest.raises(PlanningResponseError):
        parse_planning_response(
            response,
            make_context(),
        )


def test_non_text_response_rejected():
    with pytest.raises(PlanningResponseError):
        parse_planning_response(
            None,
            make_context(),
        )


def test_unknown_response_field_rejected():
    data = make_plan()
    data["unauthorized"] = True

    with pytest.raises(PlanningResponseError):
        parse_planning_response(
            json.dumps(data),
            make_context(),
        )


def test_circular_response_rejected():
    data = make_plan()

    data["tasks"][0]["dependencies"] = [
        "REVIEW"
    ]

    with pytest.raises(PlanningResponseError):
        parse_planning_response(
            json.dumps(data),
            make_context(),
        )


def test_unavailable_agent_response_rejected():
    context = make_context()

    context = replace(
        context,
        available_agents=tuple(
            agent
            for agent in context.available_agents
            if agent.role != AgentRole.FRONTEND
        ),
    )

    with pytest.raises(PlanningResponseError):
        parse_planning_response(
            json.dumps(make_plan()),
            context,
        )


def test_oversized_response_rejected():
    with pytest.raises(
        PlanningResponseError,
        match="size limit",
    ):
        parse_planning_response(
            "x" * (MAX_RESPONSE_CHARACTERS + 1),
            make_context(),
        )


def test_ready_response_with_questions_rejected():
    data = make_plan()
    data["clarifications"] = [make_question()]

    with pytest.raises(PlanningResponseError):
        parse_planning_response(
            json.dumps(data),
            make_context(),
        )
