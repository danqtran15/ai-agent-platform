import asyncio
import json

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from backend.app.core.codex_client import (
    CodexClient,
    CodexError,
    select_structured_response,
)

from backend.app.core.settings import settings

from backend.app.models.enums import (
    AgentRole,
    ProjectStatus,
    SandboxMode,
)

from backend.app.orchestrator.planning_models import PlanStatus

from backend.app.orchestrator.planning_prompt import (
    build_planning_prompt,
)

from backend.app.orchestrator.planning_service import (
    generate_project_plan,
)

from backend.app.orchestrator.codex_planning_runner import (
    run_codex_planning,
)

from backend.tests.test_task_service import sessions

from backend.tests.test_plan_persistence import (
    prepare_context,
)

from backend.tests.test_plan_validator import make_plan

from backend.tests.test_planning_service import (
    assert_no_execution,
)


pytestmark = pytest.mark.asyncio


def message(item_id, text, phase=None):
    return {
        "type": "agentMessage",
        "id": item_id,
        "text": text,
        "phase": phase,
    }


def mock_client():
    client = CodexClient()

    client.connected = True

    client.request = AsyncMock(
        return_value={
            "turn": {"id": "turn-001"}
        }
    )

    client.disconnect = AsyncMock()
    client.cancel_task = AsyncMock()

    return client


def add_event(client, method, params):
    client.events.put_nowait({
        "method": method,
        "params": params,
    })


def complete_item(client, item, thread_id="thread-001"):
    add_event(
        client,
        "item/completed",
        {
            "threadId": thread_id,
            "turnId": "turn-001",
            "item": item,
        },
    )


def complete_turn(client, items=None, status="completed"):
    add_event(
        client,
        "turn/completed",
        {
            "threadId": "thread-001",
            "turn": {
                "id": "turn-001",
                "status": status,
                "error": None,
                "items": items or [],
            },
        },
    )


class FakePlanningClient:
    def __init__(self, context):
        self.entered = False
        self.exited = False
        self.requests = []
        self.turn_calls = []
        self.factory_options = {}

        self.thread_response = {
            "approvalPolicy": "never",
            "sandbox": {
                "type": "readOnly",
                "networkAccess": False,
            },
            "cwd": context.workspace_path,
            "thread": {
                "id": "planning-thread"
            },
        }

        self.outcome = {
            "status": "completed",
            "response": json.dumps(make_plan()),
            "error": None,
        }

    def factory(self, **kwargs):
        self.factory_options = kwargs
        return self

    async def __aenter__(self):
        self.entered = True
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.exited = True
        return False

    async def request(self, method, params):
        self.requests.append((method, params))
        return self.thread_response

    async def run_task(self, *args, **kwargs):
        self.turn_calls.append((args, kwargs))
        return self.outcome


async def test_structured_client_final_answer():
    client = mock_client()

    complete_item(
        client,
        message("commentary", "Planning...", "commentary"),
    )

    complete_item(
        client,
        message("unrelated", "Wrong thread", "final_answer"),
        thread_id="unrelated-thread",
    )

    complete_item(
        client,
        message("final", '{"ready": true}', "final_answer"),
    )

    complete_turn(client)

    schema = {"type": "object"}

    outcome = await client.run_task(
        "thread-001",
        "Generate a plan",
        output_schema=schema,
        read_only=True,
    )

    assert outcome["response"] == '{"ready": true}'

    method, params = client.request.await_args.args

    assert method == "turn/start"
    assert params["outputSchema"] == schema
    assert params["approvalPolicy"] == "never"

    assert params["sandboxPolicy"] == {
        "type": "readOnly",
        "networkAccess": False,
    }


async def test_structured_response_from_turn_payload():
    client = mock_client()

    complete_turn(
        client,
        items=[
            message(
                "final",
                '{"ready": true}',
                "final_answer",
            )
        ],
    )

    outcome = await client.run_task(
        "thread-001",
        "Generate a plan",
        output_schema={"type": "object"},
    )

    assert outcome["response"] == '{"ready": true}'


async def test_unstructured_client_compatibility():
    client = mock_client()
    received = []

    for delta in ("Hello ", "world"):
        add_event(
            client,
            "item/agentMessage/delta",
            {
                "threadId": "thread-001",
                "turnId": "turn-001",
                "delta": delta,
            },
        )

    complete_turn(client)

    outcome = await client.run_task(
        "thread-001",
        "Say hello",
        on_delta=received.append,
    )

    assert outcome["response"] == "Hello world"
    assert received == ["Hello ", "world"]

    _, params = client.request.await_args.args

    assert "outputSchema" not in params
    assert "sandboxPolicy" not in params
    assert "approvalPolicy" not in params


async def test_structured_client_failed_turn():
    client = mock_client()

    complete_turn(client, status="failed")

    outcome = await client.run_task(
        "thread-001",
        "Generate a plan",
        output_schema={"type": "object"},
    )

    assert outcome["status"] == "failed"
    assert outcome["response"] == ""


async def test_unknown_phase_compatibility():
    response = select_structured_response({
        "one": message("one", '{"ready": true}'),
    })

    assert response == '{"ready": true}'


@pytest.mark.parametrize(
    "messages",
    [
        {},
        {
            "one": message("one", "A", "final_answer"),
            "two": message("two", "B", "final_answer"),
        },
        {
            "one": message("one", "A"),
            "two": message("two", "B"),
        },
        {
            "one": message("one", "", "final_answer"),
        },
        {
            "one": message("one", "Planning...", "commentary"),
        },
    ],
)
async def test_reject_ambiguous_responses(messages):
    with pytest.raises(CodexError):
        select_structured_response(messages)


async def test_client_cleanup_after_invalid_response():
    client = mock_client()

    complete_turn(client)

    with pytest.raises(
        CodexError,
        match="missing or ambiguous",
    ):
        await client.run_task(
            "thread-001",
            "Generate a plan",
            output_schema={"type": "object"},
        )

    client.cancel_task.assert_awaited_once()
    client.disconnect.assert_awaited_once()

    assert client._task_running is False


async def test_complete_mocked_planning_workflow(sessions):
    context = await prepare_context(sessions)
    client = FakePlanningClient(context)

    async def runner(actual_context, prompt):
        return await run_codex_planning(
            actual_context,
            prompt,
            client_factory=client.factory,
        )

    result = await generate_project_plan(
        sessions,
        context.project_id,
        runner=runner,
    )

    assert result.status == PlanStatus.READY
    assert result.task_count == 4

    assert client.entered is True
    assert client.exited is True

    assert len(client.requests) == 1
    assert len(client.turn_calls) == 1

    method, params = client.requests[0]

    assert method == "thread/start"
    assert params["sandbox"] == "read-only"
    assert params["approvalPolicy"] == "never"
    assert params["ephemeral"] is True
    assert params["cwd"] == context.workspace_path

    assert params["developerInstructions"]

    args, kwargs = client.turn_calls[0]

    assert args[0] == "planning-thread"
    assert kwargs["read_only"] is True
    assert kwargs["output_schema"]
    assert kwargs["timeout"] == settings.codex_task_timeout

    await assert_no_execution(
        sessions,
        expected_plans=1,
    )


async def test_configured_model(sessions):
    context = await prepare_context(sessions)

    context = replace(
        context,
        project_manager=replace(
            context.project_manager,
            model="configured-test-model",
        ),
    )

    client = FakePlanningClient(context)

    await run_codex_planning(
        context,
        build_planning_prompt(context),
        client_factory=client.factory,
    )

    _, params = client.requests[0]

    assert params["model"] == "configured-test-model"


@pytest.mark.parametrize(
    "field,value",
    [
        ("approvalPolicy", "on-request"),
        ("sandbox", {"type": "workspaceWrite"}),
        ("sandbox", {
            "type": "readOnly",
            "networkAccess": True,
        }),
        ("sandbox", None),
        ("cwd", "/unexpected/workspace"),
        ("thread", {}),
    ],
)
async def test_invalid_thread_configuration(
    sessions, field, value
):
    context = await prepare_context(sessions)
    client = FakePlanningClient(context)

    client.thread_response[field] = value

    with pytest.raises(CodexError):
        await run_codex_planning(
            context,
            build_planning_prompt(context),
            client_factory=client.factory,
        )

    assert client.entered is True
    assert client.exited is True
    assert client.turn_calls == []


@pytest.mark.parametrize(
    "invalid_configuration",
    [
        "role",
        "sandbox",
        "project_status",
        "schema",
    ],
)
async def test_invalid_planning_context(
    sessions, invalid_configuration
):
    context = await prepare_context(sessions)

    prompt = build_planning_prompt(context)

    if invalid_configuration == "role":
        context = replace(
            context,
            project_manager=replace(
                context.project_manager,
                role=AgentRole.BACKEND,
            ),
        )

    elif invalid_configuration == "sandbox":
        context = replace(
            context,
            project_manager=replace(
                context.project_manager,
                sandbox_mode=SandboxMode.WORKSPACE_WRITE,
            ),
        )

    elif invalid_configuration == "project_status":
        context = replace(
            context,
            project_status=ProjectStatus.ACTIVE,
        )

    elif invalid_configuration == "schema":
        prompt = replace(
            prompt,
            output_schema={"type": "string"},
        )

    def forbidden_factory(**kwargs):
        pytest.fail("Codex client must not be created")

    with pytest.raises(CodexError):
        await run_codex_planning(
            context,
            prompt,
            client_factory=forbidden_factory,
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "failed"},
        {"status": "interrupted"},
        {"error": {"message": "Simulated failure"}},
        {"response": ""},
        {"response": None},
    ],
)
async def test_invalid_turn_outcomes(sessions, changes):
    context = await prepare_context(sessions)
    client = FakePlanningClient(context)

    client.outcome.update(changes)

    with pytest.raises(CodexError):
        await run_codex_planning(
            context,
            build_planning_prompt(context),
            client_factory=client.factory,
        )

    assert client.entered is True
    assert client.exited is True


async def test_adapter_cancellation_cleanup(sessions):
    context = await prepare_context(sessions)
    client = FakePlanningClient(context)

    started = asyncio.Event()
    stopped = asyncio.Event()

    async def waiting_turn(*args, **kwargs):
        started.set()

        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    client.run_task = waiting_turn

    task = asyncio.create_task(
        run_codex_planning(
            context,
            build_planning_prompt(context),
            client_factory=client.factory,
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
    assert client.exited is True
