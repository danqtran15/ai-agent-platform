import asyncio
import json

import pytest
from sqlalchemy import select

from backend.app.models import ActivityLog, Approval, Project, ProjectPlanRecord, TaskRun
from backend.app.models.enums import ApprovalStatus
from backend.app.orchestrator.clarification_response_service import record_clarification_response
from backend.app.orchestrator.plan_clarifications import ClarificationServiceError, list_plan_clarifications
from backend.app.orchestrator.plan_delegation import PlanDelegationError, delegate_project_plan
from backend.app.orchestrator.plan_persistence import PlanPersistenceError, persist_project_plan
from backend.app.orchestrator.plan_records import list_project_plans
from backend.app.orchestrator.planning_history import authorize_clarification_supersession
from backend.app.orchestrator.planning_models import PlanStatus
from backend.app.orchestrator.planning_service import PlanningServiceError, generate_project_plan
from backend.tests.test_clarification_service import clarification_plan, insert_legacy_plan, prepare_clarification
from backend.tests.test_plan_persistence import prepare_context, valid_plan
from backend.tests.test_planning_service import ready_runner
from backend.tests.test_task_service import sessions


pytestmark = pytest.mark.asyncio


async def clarification_runner(context, prompt):
    return clarification_plan().model_dump_json()


async def forbidden_runner(context, prompt):
    pytest.fail("Planning runner was called with unresolved clarifications")


def prompt_history(prompt):
    return json.loads(prompt.user_prompt.split("\n\n", 1)[1])["clarification_history"]


async def ask_questions(sessions, context):
    result = await generate_project_plan(sessions, context.project_id, runner=clarification_runner)
    async with sessions() as session:
        approvals = await list_plan_clarifications(session, context.project_id, result.plan_id)
    return result, approvals


async def answer(sessions, approval, text="Use the existing internal service."):
    async with sessions() as session:
        return await record_clarification_response(
            session, approval.project_id, approval.plan_id, approval.id,
            response=text, resolved_by="project-owner",
        )


async def delegate(sessions, result):
    async with sessions() as session:
        return await delegate_project_plan(session, result.project_id, result.plan_id)


async def test_waits_then_replans_from_exact_verified_decisions(sessions):
    context = await prepare_context(sessions)
    first, approvals = await ask_questions(sessions, context)
    assert first.waiting_for_human
    assert first.clarification_progress.pending_count == 2

    waiting = await generate_project_plan(sessions, context.project_id, runner=forbidden_runner)
    assert waiting.plan_id == first.plan_id
    assert waiting.response.plan == first.response.plan

    await answer(sessions, approvals[0], "Use the internal service.")
    waiting = await generate_project_plan(sessions, context.project_id, runner=forbidden_runner)
    assert waiting.plan_id == first.plan_id
    assert waiting.clarification_progress.answered_count == 1
    assert (await answer(sessions, approvals[1], "Keep external network access disabled.")).ready_to_replan

    async def runner(current_context, prompt):
        [round_] = prompt_history(prompt)
        assert round_["source"]["id"] == first.plan_id
        assert round_["source"]["version"] == 1
        assert [decision["approval_id"] for decision in round_["decisions"]] == [a.id for a in approvals]
        assert [decision["response"] for decision in round_["decisions"]] == [
            "Use the internal service.", "Keep external network access disabled.",
        ]
        original_questions = first.response.plan.clarifications
        assert [decision["options"] for decision in round_["decisions"]] == [
            question.options for question in original_questions
        ]
        assert all(decision["resolved_by"] == "project-owner" for decision in round_["decisions"])
        return await ready_runner(current_context, prompt)

    final = await generate_project_plan(sessions, context.project_id, runner=runner)
    assert final.ready_for_delegation and final.version == 2
    assert (await delegate(sessions, final)).task_count == 4
    async with sessions() as session:
        versions = await list_project_plans(session, context.project_id)
        assert [version.id for version in versions] == [final.plan_id, first.plan_id]
        assert versions[0].context_hash != versions[1].context_hash
        assert not (await session.scalars(select(TaskRun))).all()
        logs = (await session.scalars(select(ActivityLog).where(
            ActivityLog.event_type == "plan.persisted",
        ))).all()
        log = next(event for event in logs if event.details["plan_id"] == final.plan_id)
        [source] = log.details["clarification_sources"]
        assert source["id"] == first.plan_id
        assert source["approval_ids"] == [a.id for a in approvals]


async def test_legacy_missing_questions_are_recovered_without_model_call(sessions):
    context, _, record = await prepare_clarification(sessions)
    waiting = await generate_project_plan(sessions, context.project_id, runner=forbidden_runner)
    assert waiting.plan_id == record.id
    assert waiting.clarification_progress.pending_count == 2
    async with sessions() as session:
        assert len(await list_plan_clarifications(session, context.project_id, record.id)) == 2


@pytest.mark.parametrize("cancelled", [False, True])
async def test_direct_persistence_and_legacy_delegation_cannot_bypass_decisions(sessions, cancelled):
    context = await prepare_context(sessions)
    first, approvals = await ask_questions(sessions, context)
    if cancelled:
        async with sessions() as session:
            approval = await session.get(Approval, approvals[0].id)
            approval.status = ApprovalStatus.CANCELLED
            await session.commit()
    waiting = await generate_project_plan(sessions, context.project_id, runner=forbidden_runner)
    assert waiting.plan_id == first.plan_id
    assert waiting.clarification_progress.cancelled_count == int(cancelled)

    async with sessions() as session:
        with pytest.raises(PlanPersistenceError, match="unresolved clarification"):
            await persist_project_plan(session, context, valid_plan())

    legacy_ready = await insert_legacy_plan(sessions, context, valid_plan(), version=2)
    async with sessions() as session:
        with pytest.raises(PlanDelegationError, match="unresolved clarification"):
            await delegate_project_plan(session, context.project_id, legacy_ready.id)


async def test_direct_replan_requires_captured_verified_state(sessions):
    context = await prepare_context(sessions)
    _, approvals = await ask_questions(sessions, context)
    for approval in approvals:
        await answer(sessions, approval)
    async with sessions() as session:
        with pytest.raises(PlanPersistenceError, match="requires a verified planning state"):
            await persist_project_plan(session, context, valid_plan())


async def test_slow_distinct_result_cannot_replace_newer_clarification(sessions):
    context = await prepare_context(sessions)
    started = asyncio.Event()
    resume = asyncio.Event()

    async def slow_runner(current_context, prompt):
        started.set()
        await resume.wait()
        return await ready_runner(current_context, prompt)

    slow = asyncio.create_task(generate_project_plan(sessions, context.project_id, runner=slow_runner))
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        first, _ = await ask_questions(sessions, context)
        resume.set()
        with pytest.raises(PlanPersistenceError, match="discard stale model result"):
            await slow
    finally:
        if not slow.done():
            slow.cancel()
            await asyncio.gather(slow, return_exceptions=True)

    async with sessions() as session:
        assert [record.id for record in await list_project_plans(session, context.project_id)] == [first.plan_id]


async def test_concurrent_identical_replans_share_the_successor(sessions):
    context = await prepare_context(sessions)
    first, approvals = await ask_questions(sessions, context)
    for approval in approvals:
        await answer(sessions, approval)
    barrier = asyncio.Barrier(2)

    async def runner(current_context, prompt):
        assert prompt_history(prompt)[0]["source"]["id"] == first.plan_id
        await asyncio.wait_for(barrier.wait(), timeout=10)
        return await ready_runner(current_context, prompt)

    results = await asyncio.gather(*(
        generate_project_plan(sessions, context.project_id, runner=runner) for _ in range(2)
    ))
    assert results[0] == results[1]
    assert results[0].version == 2


async def test_changed_decisions_reject_persistence_and_delegation(sessions):
    context = await prepare_context(sessions)
    first, approvals = await ask_questions(sessions, context)
    for approval in approvals:
        await answer(sessions, approval)

    async def change_saved_response(response):
        # Simulate unexpected out-of-band database tampering.
        async with sessions() as session:
            approval = await session.get(Approval, approvals[0].id)
            approval.response = response
            await session.commit()

    async def runner(current_context, prompt):
        await change_saved_response("Changed during the model call.")
        return await ready_runner(current_context, prompt)

    with pytest.raises(PlanPersistenceError, match="discard stale model result"):
        await generate_project_plan(sessions, context.project_id, runner=runner)
    async with sessions() as session:
        assert [version.id for version in await list_project_plans(session, context.project_id)] == [first.plan_id]

    final = await generate_project_plan(sessions, context.project_id, runner=ready_runner)
    await change_saved_response("Changed before delegation.")
    with pytest.raises(PlanDelegationError, match="context changed"):
        await delegate(sessions, final)
    with pytest.raises(PlanningServiceError, match="clarification history changed"):
        await generate_project_plan(sessions, context.project_id, runner=forbidden_runner)


async def test_ready_plan_can_be_revised_for_new_requirements_with_verified_history(sessions):
    context = await prepare_context(sessions)
    first, approvals = await ask_questions(sessions, context)
    for approval in approvals:
        await answer(sessions, approval)
    ready = await generate_project_plan(sessions, context.project_id, runner=ready_runner)

    async with sessions() as session:
        project = await session.get(Project, context.project_id)
        project.requirements = "The owner added another acceptance criterion."
        await session.commit()

    async def runner(current_context, prompt):
        assert current_context.requirements == "The owner added another acceptance criterion."
        assert prompt_history(prompt)[0]["source"]["id"] == first.plan_id
        return await ready_runner(current_context, prompt)

    revised = await generate_project_plan(sessions, context.project_id, runner=runner)
    assert revised.version == 3 and revised.plan_id != ready.plan_id
    with pytest.raises(PlanDelegationError, match="Only the latest"):
        await delegate(sessions, ready)
    assert (await delegate(sessions, revised)).created


async def test_explicit_supersession_of_stale_plan_preserves_history(sessions):
    context = await prepare_context(sessions)
    first, approvals = await ask_questions(sessions, context)
    await answer(sessions, approvals[0], "This decision applies to the old requirements.")
    async with sessions() as session:
        project = await session.get(Project, context.project_id)
        project.requirements = "The project scope was changed by the owner."
        await session.commit()

    with pytest.raises(PlanningServiceError, match="authorize supersession"):
        await generate_project_plan(sessions, context.project_id, runner=forbidden_runner)

    other = await prepare_context(sessions)
    async with sessions() as session:
        with pytest.raises(ClarificationServiceError, match="latest clarification plan"):
            await authorize_clarification_supersession(
                session, other.project_id, first.plan_id, authorized_by="owner", reason="Scope changed",
            )

    async with sessions() as session:
        event_id = await authorize_clarification_supersession(
            session, context.project_id, first.plan_id, authorized_by="owner", reason="Scope changed",
        )
        assert await authorize_clarification_supersession(
            session, context.project_id, first.plan_id, authorized_by="owner", reason="Scope changed",
        ) == event_id

    with pytest.raises(ClarificationServiceError, match="authorized for supersession"):
        await answer(sessions, approvals[1])

    async def runner(current_context, prompt):
        [round_] = prompt_history(prompt)
        assert round_["source"]["id"] == first.plan_id
        assert round_["supersession_event_id"] == event_id
        assert round_["decisions"] == []
        return await ready_runner(current_context, prompt)

    final = await generate_project_plan(sessions, context.project_id, runner=runner)
    assert final.status == PlanStatus.READY and final.version == 2
    assert (await delegate(sessions, final)).created
    async with sessions() as session:
        old = await session.get(ProjectPlanRecord, first.plan_id)
        retained = await list_plan_clarifications(session, context.project_id, old.id)
        assert retained[0].response == "This decision applies to the old requirements."
        assert retained[1].status == ApprovalStatus.PENDING
