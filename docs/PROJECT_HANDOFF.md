# AI Dev Command Center handoff

## Objective and architecture

Build a self-hosted development command center. A read-only Project Manager turns requirements into validated, versioned plans and coordinates Backend Developer, Frontend Developer, Tester, and Reviewer agents. The Python backend owns state transitions, permissions, delegation, audit history, retries, and recovery. Codex provides structured planning through its App Server. SQLAlchemy, aiosqlite, and Alembic manage persistent SQLite state. The React dashboard and private Tailscale deployment are future milestones.

Planning, clarification, and delegation live in `backend/app/orchestrator/`. Task state, claims, execution, and recovery live in `backend/app/services/`. Agent roles live in `config/agents/`. See [scheduler architecture](scheduler.md) for execution controls and known limits. The scheduler has simulated worker coverage. Live specialist workers and isolated workspaces are Phase 8 work.

## Development environment

- VS Code Remote SSH host `ai-dev-remote` connects to `ai-dev-server` as `danqtran15`. The repository is `/home/danqtran15/development/projects/ai-agent-platform` on `main`.
- Verified local tools include Python 3.12.3 in `.venv`, Codex CLI 0.180.0, Node.js 26.15.1, Git 2.43.0, and pytest 9.2.0.
- Keep `AUTOMATIC_EXECUTION_ENABLED=false`. The Project Manager and Reviewer require read-only sandboxes. Clarification answers are planning data. Execution permissions require the platform's separate authorization controls.
- The clarification response service takes responder identity from a trusted internal caller. Any future human-facing endpoint needs authenticated identity and project-scoped authorization.

## Progress tracker

| Phase | Status |
| --- | --- |
| 1–6 | Complete. These phases established infrastructure, core persistence and Codex connectivity, project and task management, execution controls, recovery, and the scheduler. |
| 7 · Project Manager and planning orchestration | Complete. All 11 milestones are verified. |
| 8 · Safe specialist execution | In progress. Worker ownership, claim-scoped workspace preparation, App Server direct-child shutdown, and systemd scope observation are verified. Source materialization, a hardened runtime boundary, and worker crash recovery remain open. |
| 9 · Multi-agent collaboration and quality control | Structured handoffs, stable task artifacts, controlled Git integration, independent review, and bounded corrective work. |
| 10 · Backend API and frontend command center | Authenticated, project-scoped controls and a responsive project dashboard. |
| 11 · Observability, operations, and administration | Usage and cost tracking, logs, health, notifications, permissions, and resource controls. |
| 12 · Deployment and production readiness | Private deployment, backup and restore drills, operational testing, and release verification. |

Overall progress is 7/12 phases (about 58%). Phase 7 is 11/11 milestones complete. These are milestone counts.

## Phase 7.10 checkpoints

Commit `b7c0a11` (commit 30) added the clarification schema. Commit `b7bc496` (commit 31) published the persistent clarification services and their tests. Local tracking and GitHub `main` were verified at `b7bc496` immediately after that push.

- `backend/app/orchestrator/clarification_service.py`
- `backend/app/orchestrator/clarification_response_service.py`
- `backend/tests/test_clarification_service.py`
- `backend/tests/test_clarification_response_service.py`

Commit `9320833` (commit 32) published clarification-aware replanning and the standing Git workflow. Its local and GitHub branch tips matched after publication.

The two services validate project and plan ownership, check the exact question mapping against the stored plan, serialize SQLite writes, and audit question creation and response recording. Identical responses are idempotent. Conflicting or cancelled responses are rejected. All-answered readiness comes from the verified approval rows. The 46 original service tests cover concurrent submissions, project isolation, history, and rollback.

Clarification-aware replanning saves a plan, its questions, and its audit events in one SQLite transaction. The Project Manager receives a waiting result without another model call when questions are unresolved. A legacy plan with no saved questions is repaired atomically during planning preflight. If the questions have been answered, the prompt receives the verified responses and their exact plan and approval provenance. The context hash binds earlier rounds and stays stable while the current plan's own questions are being answered. Persistence rechecks the captured state, and delegation rejects a stale plan or inconsistent history. Concurrent callers may begin model turns from the same state. Only a single distinct result can persist from that state, and identical concurrent results reuse the same successor.

For a legitimately stale or cancelled clarification plan, a trusted administrative caller can invoke `authorize_clarification_supersession` in `planning_history.py` with the latest plan's project and plan IDs, authenticated administrator identity, and the reason. The service audits the exact plan being superseded, freezes new answers for that plan, and preserves the original approval rows. A later planning request can use the authorization to begin a new version. This operation is internal. Any future endpoint must enforce administrator identity and project authorization before calling it.

The user grants standing authorization to commit and push each implemented, thoroughly tested, verified checkpoint to `danqtran15/ai-agent-platform` on `main`. The configured fetch and push URL is `git@github.com:danqtran15/ai-agent-platform.git`. Set `SSH_AUTH_SOCK` to the user-provided SSH agent socket for GitHub pushes. Review the intended changes, stage only relevant files, and run `git diff --cached --check`. Verify the commit contents, passing tests, remote, and branch before a normal push. Stop and investigate any push failure or divergence. After a successful push, verify the GitHub branch tip, report the hash and test results, update the tracker, and continue independently. Commit documentation as part of appropriate checkpoints. The explicit authorization requirements for consequential actions are recorded in `AGENTS.md`.

Write a specific commit subject and include a body that records the reason for the change, what was done, and the actual verification results. Document consequential safeguards or compatibility effects when applicable. This format applies to documentation checkpoints as well as code changes.

## Phase 7.11 integration

The [Project Manager workflow test](../backend/tests/test_project_manager_workflow.py) exercises `generate_project_plan` through the production Codex planning runner and structured client using simulated App Server responses. It verifies the read-only sandbox, disabled network, and no-approval policy at thread and turn boundaries. It starts from project intake, persists two clarification rounds, resumes from SQLite after disposing pooled connections, recovers from a failed model turn, and delegates the final plan once. The scheduler leaves a genuinely eligible task queued while automatic execution is disabled. This scenario uses isolated test data and verifies that no specialist task run or agent session is created.

The integration test passed at its repository path. The Phase 7.11 full non-live regression passed **475 tests with 0 failures and 1 opt-in live planning test skipped in 593.68 seconds**. The integration test was included from an isolated copy with the same contents while the Phase 7.10 checkpoint was being published. Commit `d999dee` completed Phase 7.

## Phase 8 worker ownership

Commit `2d49199` published the worker ownership and task-state fencing checkpoint. GitHub `main` and both local references were verified at that commit after the push.

The scheduler reserves a task and persists its worker claim in one transaction. Run creation and finalization require the current claim for scheduler-owned tasks. Later attempts cannot reuse an earlier claim or use the legacy unowned reservation path. Task transitions, reassignments, and dependency changes refresh task state after acquiring the write transaction. This closes the race where a session holding a stale task could change it after another session had already dispatched it.

Alembic revision `c94d067ca4e1` adds `worker_claims` with a unique task-attempt pair and project-scoped foreign keys. Downgrade is blocked when claim records exist. An ignored, permission-restricted backup at `data/backups/platform_before_worker_claims_20270102T053935Z.db` was verified at revision `bcbad820ee70`. A copy with 21 records passed upgrade, schema comparison, empty downgrade, re-upgrade, rollback after an injected DDL failure, foreign-key and uniqueness checks, and compatibility with both existing and owned runs. The user authorized applying this revision to the actual platform database after verification.

The focused worker-ownership, task lifecycle, and dependency run passed all 37 tests. The full non-live regression passed **488 tests with 0 failures and 1 opt-in live planning test skipped**. An earlier scheduler test disabled execution when the worker callback began. It now disables execution after the run is committed so it verifies that finalization remains possible. Separate coverage verifies that disabling execution before run creation rejects the start.

## Phase 8 App Server shutdown

Commit `bbcec69` published the App Server shutdown checkpoint and recorded the authorized worker-claims migration. The local and GitHub branch tips matched after publication.

The Codex client bounds its wait at each shutdown step and returns an `AppServerExit` report after the direct child exits. If exit stays uncertain, it retains the original process handle and blocks reconnect until that process can be cleaned up. The result covers the client-owned App Server process. Safe specialist execution still requires independent descendant termination verification and an isolated workspace before a real worker is connected.

The focused shutdown, Codex planning, and Project Manager workflow run passed all 35 tests at their repository paths. The full non-live regression in an isolated tree with identical application and test files passed **493 tests with 0 failures and 1 opt-in live planning test skipped**. Local subprocess fixtures covered graceful and forced exit, and simulated failures covered unconfirmed exit, repeated cleanup, cancellation, and reconnect prevention.

## Phase 8 claim-scoped workspaces

Commit `6b0008d` published claim-scoped workspace preparation. GitHub `main` and the local branch were checked after the push.

The scheduler verifies the current assignment and prepares a private directory before dispatch. Paths are scoped to the project and an opaque name derived from the claim ID. Worker-visible paths and assignment representations omit the execution claim ID. Directory components are opened without following symbolic links and must belong to the service account with owner-only permissions. Sessions and runs recheck the workspace, active project and agent, and current claim. The scheduler retains a reservation when workspace preparation fails or shutdown interrupts dispatch. The attempt directory starts empty. Package and source materialization for real specialists remains a separate step.

All 25 final focused workspace, ownership, and scheduler tests passed. A migrated-schema clone passed workspace allocation, agent-session binding, simulated finalization, and SQLite checks. The full non-live regression of the exact workspace files and the separate scope verifier passed **517 tests with 0 failures and 1 opt-in live planning test skipped**.

## Phase 8 process scope verification

The read-only scope verifier binds a previously observed systemd service to the worker claim, invocation ID, boot ID, and manager control group. It checks the active service policy and requires empty or removed cgroup state before confirming the observed scope stopped. A harmless local fixture confirmed the live-to-stopped transition for a detached descendant. All 14 focused tests passed, and the combined full non-live regression passed 517 tests with one opt-in live planning test skipped.

The separate hardening probe found that transient user services on the VM retained access to cgroup writes and the user systemd bus. Real specialist integration is blocked until these accesses are denied and independently verified. The approved design moves containment to system-managed units with dedicated unprivileged identities. The next host action requires separate authorization for a disposable system-managed probe. [Containment design and verification plan](specialist-containment.md)

## Database and verification

The platform database is `data/platform.db` at Alembic revision `c94d067ca4e1`. Immediately before applying the migration, the platform passed integrity and foreign-key checks and had no active executions. The verified pre-apply backup is `data/backups/platform_before_apply_worker_claims_20270102T142645Z.db`. The transactional upgrade preserved all 11 previous application tables and their zero records and added the empty `worker_claims` table. Post-upgrade checks found valid integrity, zero foreign-key violations, and no schema drift. The backend connection set `foreign_keys=ON`, `journal_mode=WAL`, `synchronous=FULL`, and `busy_timeout=5000`. The pre-clarification backup at `~/development/backups/database/platform_before_clarification_20270101_220818_764261.db` passed read-only integrity and foreign-key checks at revision `34b9cc2e82fa`.

After the platform migration, 15 selected worker, scheduler, and workflow tests passed. A clone of the migrated platform database also passed the disabled-claim check, simulated owned run creation and finalization, and SQLite integrity checks. Automatic execution was enabled solely inside the isolated smoke-test process. The platform setting remains disabled.

For future SQLite table rebuilds, use the transactional migration path in `migrations/env.py` with `alembic -x sqlite_batch=true upgrade REVISION`. Review check constraints explicitly and complete the isolated migration verification in `AGENTS.md` before requesting authorization for the platform database.

Run the complete non-live regression from the repository root.

```bash
.venv/bin/python -m pytest backend/tests --ignore=backend/tests/test_codex_client.py -q
```

In the Codex command sandbox, the default asyncio loop stalled at the first SQLite fixture. A process-local Unix socket-pair write returned `EPERM`, leaving the loop asleep after the aiosqlite worker queued its callback. In this Codex session, the installed `uvloop` 0.24.0 provided a working event loop for the same test selection without changing test code or the platform configuration.

```bash
RUN_LIVE_CODEX_PLANNING=0 .venv/bin/python - <<'PY'
import pytest
import uvloop

uvloop.install()
raise SystemExit(pytest.main([
    'backend/tests', '--ignore=backend/tests/test_codex_client.py',
    '-q', '-o', 'faulthandler_timeout=45',
]))
PY
```

The Phase 7.10 full non-live regression using `uvloop` returned **474 passed, 0 failed, and 1 skipped in 576.46 seconds**. The final focused run passed all 12 selected tests. An isolated copy of the migrated platform database also passed the workflow from clarification creation through decision recording, replanning, and delegation of four tasks with zero task runs. The platform database remained unchanged, and automatic execution remained disabled. The full regression skipped the opt-in live Project Manager planning test. Dependency and whitespace checks passed.

Commit 31 was verified with 463 passed and 1 skipped, including all 46 original clarification service tests. Earlier results were 417 passed and 1 skipped after the migration and 95 passed in the overlapping focused integration run. Live Project Manager planning passed a separate historical opt-in test. Specialist execution was outside that test's scope.

## Resume development

1. Verify the host and repository, inspect `git status --short --branch`, and read this checkpoint. Commit and publish verified checkpoints under the standing authorization, then verify synchronization.
2. Continue Phase 8 with the authorized containment design, approved source materialization, and durable runtime recovery. Obtain explicit authorization before creating the system-managed probe, installing host policy, or making a live Codex call. Preserve the automatic execution gate until the required safeguards are verified and the user authorizes enabling it.
