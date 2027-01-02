# Scheduler Architecture

## Purpose

The scheduler coordinates persistent task execution,
retry scheduling, worker capacity, and shutdown.

It does not make project planning decisions.

## Components

- claim_service: Atomic task reservation.
- queue_service: Task eligibility and priority.
- execution_service: Agent sessions and task runs.
- result_service: Confirmed execution finalization.
- retry_service: Persistent retry scheduling.
- retry_guard: Manual retry protection.
- recovery_service: Interrupted execution recovery.
- scheduler: Continuous polling and worker dispatch.

## Default configuration

- Automatic execution: disabled.
- Maximum concurrent agents: 2.
- Polling interval: 5 seconds.
- Graceful shutdown timeout: 30 seconds.
- Retry release batch size: 100.
- Initial retry delay: 30 seconds.
- Maximum retry delay: 300 seconds.

## Task execution lifecycle

1. An eligible task enters the persistent queue.
2. The scheduler releases any due retries.
3. The claim service atomically reserves a task and saves the scheduler's ownership of that attempt.
4. The scheduler dispatches a worker with the internal claim ID.
5. The worker registers an agent session.
6. The execution service checks the claim and creates one run for that attempt.
7. The worker performs the assigned task.
8. Execution termination must be confirmed.
9. The result service checks ownership and finalizes the execution.
10. Successful tasks enter review.
11. Eligible failures may receive scheduled retries.

## Safety invariants

- Never bypass atomic task claiming.
- Never exceed configured execution capacity.
- Never intentionally execute multiple assignments
  simultaneously for the same agent.
- Never finalize execution without confirmed termination.
- Never retry an execution whose termination is unknown.
- Never infer termination from elapsed time alone.
- Never automatically recover an unconfirmed execution.
- Never release a reservation solely because a worker
  crashed or a shutdown timeout elapsed.
- Never bypass workspace validation.
- Never enable automatic execution without authorization.

## Worker ownership

`worker_claims` stores the scheduler instance, project, task, assigned agent, and attempt number. The task reservation and claim record commit together. The database permits one claim per task attempt and restricts claim references to the same project. Claim IDs stay in the internal worker assignment. Audit events record the worker ID.

Run creation and finalization reject missing or stale claim IDs for scheduler-owned attempts. A task that has been scheduler-owned also requires ownership on future attempts. Existing runs without worker claims retain their compatibility path. Normal transitions, reassignments, and dependency updates use a fresh task read inside a write transaction, so stale task copies cannot change an active reservation.

Stopping automatic execution prevents new owned runs. An already running task can still be finalized by its owner after termination is confirmed. Recovery remains an explicit action and keeps historical claim records.

## Attempt workspaces

The scheduler prepares a private workspace at `.worker-attempts/<project-id>/<derived-name>` under the workspace root. The directory is unique to the claim and uses a derived name so the execution claim ID stays out of worker-visible paths. An owned session and run must use the verified workspace for their assignment. Legacy sessions use the canonical project workspace. The scheduler retains the reservation and skips the worker callback if workspace preparation fails or shutdown is requested during preparation.

## Shutdown behavior

Stopping the scheduler prevents new dispatches.

Existing workers receive a graceful completion period.

If workers remain active after the shutdown timeout,
their database reservations remain intact.

A shutdown timeout does not prove that a worker or
external process has terminated.

The Codex client closes App Server stdin first, then uses bounded waits around termination and forced termination of its direct child. If exit remains unconfirmed, the client keeps that process handle for a later cleanup attempt. A reconnect must finish cleanup of the earlier process first. An `AppServerExit` report covers the direct child.

The read-only worker scope verifier can observe an identified systemd service and check that its cgroup has emptied or been removed. The VM's user services failed the separate cgroup-write and control-socket hardening checks. Production finalization requires a verified runtime boundary and durable scope evidence tied to the task attempt. [Specialist containment design](specialist-containment.md)

## Failure handling

Worker exceptions are logged.

Unresolved execution reservations are retained for
investigation and confirmed recovery.

Transient scheduler cycle errors are logged, and
the scheduler attempts subsequent polling cycles.

## Verification

The scheduler has been tested using simulated workers
and isolated SQLite databases.

Tests cover task dispatch, concurrency, retries,
continuous polling, worker crashes, duplicate claims,
execution disabling, and graceful shutdown.

## Outstanding production requirements

- Independent subprocess and descendant termination verification.
- Real Codex worker integration.
- Materializing approved project sources in isolated attempt workspaces.
- Concurrent state-change protection.
- Authorized independent task review.
- Secret redaction and operational monitoring.
- Safe service startup and shutdown integration.

Simulated worker tests do not establish production
readiness for unattended AI execution.

Automatic execution must remain disabled until the
required safeguards are implemented and verified.
