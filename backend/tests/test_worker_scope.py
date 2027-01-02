import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from backend.app.services import worker_scope as service


pytestmark = pytest.mark.asyncio


@pytest.fixture
def worker(tmp_path, monkeypatch):
    root = tmp_path / "cgroup"
    manager = "/user.slice/user-1000.slice/user@1000.service"
    claim_id = str(uuid4())
    unit = service.worker_scope_unit(claim_id)
    group = f"{manager}/app.slice/{unit}"
    directory = root / group.lstrip("/")
    directory.mkdir(parents=True)
    events = directory / "cgroup.events"
    events.write_text("populated 1\nfrozen 0\n")
    (root / "cgroup.controllers").touch()
    boot_path = tmp_path / "boot_id"
    boot_path.write_text(str(uuid4()))
    status = {
        "Id": unit, "InvocationID": uuid4().hex, "ControlGroup": group,
        "LoadState": "loaded", "ActiveState": "active", "Transient": "yes",
        "ExitType": "cgroup", "KillMode": "control-group", "Restart": "no", "Delegate": "no",
    }

    async def show(*arguments):
        if arguments == ("--property=ControlGroup",):
            return {"ControlGroup": manager}
        assert arguments[-2:] == ("--", unit)
        return status.copy()

    monkeypatch.setattr(service, "_systemctl_show", show)
    monkeypatch.setattr(service, "CGROUP_ROOT", root)
    monkeypatch.setattr(service, "BOOT_ID_PATH", boot_path)
    return SimpleNamespace(
        claim=claim_id, unit=unit, group=group, events=events, directory=directory,
        boot_path=boot_path, status=status, manager=manager,
    )


async def test_exited_service_requires_an_empty_control_group(worker):
    scope = await service.capture_worker_scope(worker.claim)
    assert scope.control_group == worker.group
    assert scope.invocation_id == worker.status["InvocationID"]
    assert scope.unit == worker.unit
    assert worker.claim.replace("-", "") not in scope.unit

    assert not await service.verify_worker_scope_stopped(worker.claim, scope)
    worker.status["ActiveState"] = "failed"
    assert not await service.verify_worker_scope_stopped(worker.claim, scope)
    worker.events.write_text("populated 0\nfrozen 0\n")
    assert await service.verify_worker_scope_stopped(worker.claim, scope)


async def test_removed_unit_requires_the_previously_captured_group_to_be_gone(worker):
    scope = await service.capture_worker_scope(worker.claim)
    worker.status.update(LoadState="not-found", ActiveState="inactive", ControlGroup="")
    worker.events.write_text("populated 0\n")
    assert not await service.verify_worker_scope_stopped(worker.claim, scope)
    worker.events.unlink()
    worker.directory.rmdir()
    assert await service.verify_worker_scope_stopped(worker.claim, scope)


@pytest.mark.parametrize("field,bad_value", [
    ("Transient", "no"), ("KillMode", "process"), ("Delegate", "yes"),
    ("Restart", "always"), ("InvocationID", "0" * 32),
])
async def test_scope_capture_requires_the_expected_service_boundary(worker, field, bad_value):
    worker.status[field] = bad_value
    with pytest.raises(service.WorkerScopeError):
        await service.capture_worker_scope(worker.claim)


async def test_scope_capture_rejects_a_group_outside_the_user_manager(worker):
    worker.status["ControlGroup"] = f"/system.slice/{worker.unit}"
    with pytest.raises(service.WorkerScopeError, match="outside its user service manager"):
        await service.capture_worker_scope(worker.claim)


async def test_scope_capture_requires_live_population(worker):
    worker.events.write_text("populated 0\n")
    with pytest.raises(service.WorkerScopeError, match="not observed"):
        await service.capture_worker_scope(worker.claim)


async def test_stale_scope_and_boot_id_cannot_confirm_termination(worker):
    scope = await service.capture_worker_scope(worker.claim)
    worker.status["ActiveState"] = "inactive"
    worker.events.write_text("populated 0\n")
    with pytest.raises(service.WorkerScopeError, match="does not match the task claim"):
        await service.verify_worker_scope_stopped(str(uuid4()), scope)

    old_invocation = worker.status["InvocationID"]
    worker.status["InvocationID"] = uuid4().hex
    with pytest.raises(service.WorkerScopeError, match="invocation changed"):
        await service.verify_worker_scope_stopped(worker.claim, scope)
    worker.status["InvocationID"] = old_invocation
    worker.boot_path.write_text(str(uuid4()))
    with pytest.raises(service.WorkerScopeError, match="host identity changed"):
        await service.verify_worker_scope_stopped(worker.claim, scope)


async def test_invalid_population_keeps_termination_unconfirmed(worker):
    scope = await service.capture_worker_scope(worker.claim)
    worker.status["ActiveState"] = "inactive"
    worker.events.write_text("populated 1\npopulated 0\n")
    with pytest.raises(service.WorkerScopeError, match="invalid population status"):
        await service.verify_worker_scope_stopped(worker.claim, scope)
    worker.events.unlink()
    with pytest.raises(service.WorkerScopeError, match="no population status"):
        await service.verify_worker_scope_stopped(worker.claim, scope)


async def test_a_changed_control_group_cannot_confirm_termination(worker):
    scope = await service.capture_worker_scope(worker.claim)
    worker.status["ActiveState"] = "inactive"
    worker.status["ControlGroup"] = f"{worker.manager}/other.slice/{worker.unit}"
    with pytest.raises(service.WorkerScopeError, match="control group changed"):
        await service.verify_worker_scope_stopped(worker.claim, scope)
    worker.status["ControlGroup"] = worker.group
    forged = replace(scope, control_group=f"{worker.manager}/app.slice/../{worker.unit}")
    worker.status["ControlGroup"] = forged.control_group
    with pytest.raises(service.WorkerScopeError, match="Invalid worker control group path"):
        await service.verify_worker_scope_stopped(worker.claim, forged)


async def test_a_changed_boundary_cannot_confirm_termination(worker):
    scope = await service.capture_worker_scope(worker.claim)
    worker.status.update(ActiveState="inactive", Restart="always")
    worker.events.write_text("populated 0\n")
    with pytest.raises(service.WorkerScopeError, match="process boundary changed"):
        await service.verify_worker_scope_stopped(worker.claim, scope)


async def test_manager_timeout_reaps_only_the_query_process(monkeypatch):
    process = SimpleNamespace(
        communicate=AsyncMock(side_effect=[TimeoutError, (b"", b"")]),
        returncode=None,
        kill=Mock(),
    )
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(service.WorkerScopeError, match="query timed out"):
        await service._systemctl_show("--property=ControlGroup")
    process.kill.assert_called_once_with()
    assert spawn.await_args.args[:4] == ("/usr/bin/systemctl", "--user", "--no-pager", "show")
    assert process.communicate.await_count == 2
