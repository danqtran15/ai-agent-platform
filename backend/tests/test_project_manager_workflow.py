import json

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.app.core.settings import settings
from backend.app.models import AgentSession, Task, TaskDependency, TaskRun
from backend.app.models.enums import TaskStatus
from backend.app.orchestrator.codex_planning_runner import run_codex_planning
from backend.app.orchestrator.plan_clarifications import list_plan_clarifications
from backend.app.orchestrator.plan_delegation import delegate_project_plan
from backend.app.orchestrator.plan_records import list_project_plans
from backend.app.orchestrator.planning_models import get_project_plan_schema
from backend.app.orchestrator.planning_service import PlanningServiceError, generate_project_plan
from backend.app.orchestrator.scheduler import Scheduler
from backend.app.services.queue_service import list_eligible_tasks
from backend.app.services.task_service import transition_task
from backend.tests.test_clarification_replanning import answer, forbidden_runner
from backend.tests.test_codex_planning_runner import complete_item, complete_turn, message, mock_client
from backend.tests.test_plan_persistence import prepare_context, valid_plan
from backend.tests.test_plan_validator import make_question
from backend.tests.test_queue_service import activate_project
from backend.tests.test_task_service import sessions


def clarifying_turn(question_text, *, second_question=False):
    plan = valid_plan().model_dump(mode="json")
    question = make_question()
    question["question"] = question_text
    plan.update(status="needs_clarification", tasks=[], clarifications=[question])
    if second_question:
        plan["clarifications"].append(dict(question, reference_id="QUESTION-002", question="Who may view reports?"))
    return json.dumps(plan)


def simulated_runner(response, prompts):
    async def runner(context, prompt):
        client = mock_client()

        async def request(method, params):
            if method == "thread/start":
                assert params["cwd"] == context.workspace_path
                assert params["sandbox"] == "read-only"
                assert params["approvalPolicy"] == "never"
                assert params["ephemeral"] is True
                return {
                    "cwd": context.workspace_path,
                    "sandbox": {"type": "readOnly", "networkAccess": False},
                    "approvalPolicy": "never",
                    "thread": {"id": "thread-001"},
                }

            assert method == "turn/start"
            assert params["outputSchema"] == get_project_plan_schema()
            assert params["approvalPolicy"] == "never"
            assert params["sandboxPolicy"] == {"type": "readOnly", "networkAccess": False}
            prompts.append(json.loads(params["input"][0]["text"].split("\n\n", 1)[1]))
            if response is None:
                complete_turn(client, status="failed")
            else:
                complete_item(client, message("final", response, "final_answer"))
                complete_turn(client)
            return {"turn": {"id": "turn-001"}}

        client.request.side_effect = request
        try:
            return await run_codex_planning(context, prompt, client_factory=lambda **kwargs: client)
        finally:
            client.disconnect.assert_awaited_once()

    return runner


@pytest.mark.asyncio
async def test_project_manager_recovers_through_multiple_rounds_and_delegates_without_execution(
    sessions,
    monkeypatch,
):
    monkeypatch.setattr(settings, "automatic_execution_enabled", False)
    context = await prepare_context(sessions)
    project_id = context.project_id
    prompts = []

    first = await generate_project_plan(sessions, project_id, runner=simulated_runner(
        clarifying_turn("Which service should store records?", second_question=True), prompts,
    ))
    assert first.waiting_for_human and first.version == 1
    assert "clarification_history" not in prompts[0]
    async with sessions() as session:
        first_approvals = await list_plan_clarifications(session, project_id, first.plan_id)
    await answer(sessions, first_approvals[0], "Use the private SQLite database.")

    # Dispose pooled connections and resume from the same database with a new session factory.
    engine = sessions.kw["bind"]
    await engine.dispose()
    resumed = async_sessionmaker(engine, expire_on_commit=False)
    waiting = await generate_project_plan(resumed, project_id, runner=forbidden_runner)
    assert waiting.plan_id == first.plan_id
    assert waiting.clarification_progress.answered_count == 1
    await answer(resumed, first_approvals[1], "Reports are owner-only.")

    with pytest.raises(PlanningServiceError, match="runner failed"):
        await generate_project_plan(resumed, project_id, runner=simulated_runner(None, prompts))
    async with resumed() as session:
        assert [plan.id for plan in await list_project_plans(session, project_id)] == [first.plan_id]
        assert not (await session.scalars(select(Task))).all()

    second = await generate_project_plan(resumed, project_id, runner=simulated_runner(
        clarifying_turn("How long should reports be retained?"), prompts,
    ))
    assert second.waiting_for_human and second.version == 2
    assert prompts[1] == prompts[2]
    assert prompts[2]["clarification_history"][0]["source"]["id"] == first.plan_id
    async with resumed() as session:
        [second_approval] = await list_plan_clarifications(session, project_id, second.plan_id)
        assert second_approval.plan_question_reference == first_approvals[0].plan_question_reference
        assert second_approval.id != first_approvals[0].id
    await answer(resumed, second_approval, "Retain the reports for one year.")

    final = await generate_project_plan(resumed, project_id, runner=simulated_runner(
        valid_plan().model_dump_json(), prompts,
    ))
    assert final.ready_for_delegation and final.version == 3
    rounds = prompts[3]["clarification_history"]
    assert [round_["source"]["id"] for round_ in rounds] == [first.plan_id, second.plan_id]
    assert [decision["approval_id"] for round_ in rounds for decision in round_["decisions"]] == [
        first_approvals[0].id, first_approvals[1].id, second_approval.id,
    ]

    async with resumed() as session:
        delegation = await delegate_project_plan(session, project_id, final.plan_id)
        duplicate = await delegate_project_plan(session, project_id, final.plan_id)
        assert delegation.created and not duplicate.created
        assert delegation.task_ids == duplicate.task_ids
        tasks = (await session.scalars(select(Task))).all()
        assert len(tasks) == final.task_count and all(task.plan_id == final.plan_id for task in tasks)
        dependencies = (await session.scalars(select(TaskDependency))).all()
        assert len(dependencies) == sum(len(task.dependencies) for task in final.response.plan.tasks)
        root_task = next(task for task in final.response.plan.tasks if not task.dependencies)
        await activate_project(session, project_id)
        root_id = delegation.task_ids[root_task.reference_id]
        await transition_task(session, project_id, root_id, TaskStatus.QUEUED)
        await session.commit()

    async with resumed() as session:
        assert [task.id for task in await list_eligible_tasks(session, project_id)] == [root_id]

    async def forbid_specialist(assignment):
        pytest.fail("The disabled scheduler dispatched a specialist")

    scheduler = Scheduler(forbid_specialist, session_factory=resumed)
    cycle = await scheduler.run_once()
    assert cycle.claimed_tasks == cycle.active_workers == 0
    async with resumed() as session:
        assert not (await session.scalars(select(TaskRun))).all()
        assert not (await session.scalars(select(AgentSession))).all()
        assert (await session.get(Task, root_id)).status == TaskStatus.QUEUED
