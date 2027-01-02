import asyncio
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path, PurePosixPath
from uuid import UUID


CGROUP_ROOT = Path("/sys/fs/cgroup")
BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
SYSTEMCTL_TIMEOUT = 5
SERVICE_PROPERTIES = (
    "Id", "LoadState", "ActiveState", "Transient", "ControlGroup", "InvocationID",
    "ExitType", "KillMode", "Restart", "Delegate",
)
BOUNDARY_PROPERTIES = {
    "Transient": "yes", "ExitType": "cgroup", "KillMode": "control-group",
    "Restart": "no", "Delegate": "no",
}


class WorkerScopeError(RuntimeError):
    pass


@dataclass(frozen=True)
class WorkerScope:
    unit: str
    invocation_id: str
    control_group: str
    manager_group: str
    boot_id: str


def worker_scope_unit(claim_id: str) -> str:
    try:
        canonical = UUID(claim_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise WorkerScopeError("Invalid worker claim ID") from exc
    fingerprint = hashlib.sha256(canonical.bytes).hexdigest()[:32]
    return f"ai-agent-worker-{fingerprint}.service"


async def _systemctl_show(*arguments: str) -> dict[str, str]:
    runtime_dir = f"/run/user/{os.getuid()}"
    try:
        process = await asyncio.create_subprocess_exec(
            "/usr/bin/systemctl", "--user", "--no-pager", "show", *arguments,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            env={
                "XDG_RUNTIME_DIR": runtime_dir,
                "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime_dir}/bus",
                "LC_ALL": "C",
            },
        )
    except OSError as exc:
        raise WorkerScopeError("Cannot query the user service manager") from exc

    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout=SYSTEMCTL_TIMEOUT)
    except (TimeoutError, asyncio.CancelledError) as exc:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(process.communicate(), timeout=SYSTEMCTL_TIMEOUT)
        except TimeoutError:
            pass
        if isinstance(exc, TimeoutError):
            raise WorkerScopeError("User service manager query timed out") from exc
        raise

    if process.returncode != 0:
        raise WorkerScopeError("User service manager query failed")
    try:
        lines = output.decode().splitlines()
    except UnicodeDecodeError as exc:
        raise WorkerScopeError("User service manager returned invalid scope metadata") from exc
    fields = {}
    for line in lines:
        name, separator, value = line.partition("=")
        if not separator or not name or name in fields:
            raise WorkerScopeError("User service manager returned invalid scope metadata")
        fields[name] = value
    return fields


def _cgroup_path(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if not path.is_absolute() or str(path) != value or ".." in path.parts or len(path.parts) < 2:
        raise WorkerScopeError("Invalid worker control group path")
    return path


async def _manager_identity() -> tuple[str, str]:
    properties = await _systemctl_show("--property=ControlGroup")
    manager = _cgroup_path(properties.get("ControlGroup", ""))
    try:
        boot = str(UUID(BOOT_ID_PATH.read_text().strip()))
        (CGROUP_ROOT / "cgroup.controllers").stat()
        if not CGROUP_ROOT.joinpath(*manager.parts[1:]).is_dir():
            raise WorkerScopeError("The user manager control group is unavailable")
    except (OSError, ValueError) as exc:
        raise WorkerScopeError("Cannot verify the host and control group") from exc
    return str(manager), boot


def _attempt_cgroup(scope: WorkerScope) -> Path:
    path = _cgroup_path(scope.control_group)
    manager = _cgroup_path(scope.manager_group)
    if path.name != scope.unit or path == manager or not path.is_relative_to(manager):
        raise WorkerScopeError("Worker control group is outside its user service manager")
    return CGROUP_ROOT.joinpath(*path.parts[1:])


def _population(scope: WorkerScope) -> int | None:
    directory = _attempt_cgroup(scope)
    try:
        contents = (directory / "cgroup.events").read_text()
    except FileNotFoundError as exc:
        if directory.exists():
            raise WorkerScopeError("Worker control group has no population status") from exc
        return None
    except OSError as exc:
        raise WorkerScopeError("Cannot read worker control group population") from exc

    lines = [line.split() for line in contents.splitlines()]
    values = [fields[1:] for fields in lines if fields[:1] == ["populated"]]
    if values == [["0"]]:
        return 0
    if values == [["1"]]:
        return 1
    raise WorkerScopeError("Worker control group returned invalid population status")


async def _unit_properties(unit: str) -> dict[str, str]:
    properties = await _systemctl_show(f"--property={','.join(SERVICE_PROPERTIES)}", "--", unit)
    if properties.get("Id") != unit:
        raise WorkerScopeError("User service manager returned another unit")
    return properties


async def capture_worker_scope(claim_id: str) -> WorkerScope:
    unit = worker_scope_unit(claim_id)
    manager_group, boot_id = await _manager_identity()
    properties = await _unit_properties(unit)
    if (
        properties.get("LoadState") != "loaded"
        or properties.get("ActiveState") != "active"
        or any(properties.get(field) != value for field, value in BOUNDARY_PROPERTIES.items())
    ):
        raise WorkerScopeError("Worker service does not match the required process boundary")
    invocation = properties.get("InvocationID", "")
    try:
        identifier = UUID(invocation)
    except ValueError as exc:
        raise WorkerScopeError("Worker service invocation could not be identified") from exc
    if not identifier.int or identifier.hex != invocation:
        raise WorkerScopeError("Worker service invocation could not be identified")
    scope = WorkerScope(unit, invocation, properties.get("ControlGroup", ""), manager_group, boot_id)
    if _population(scope) != 1:
        raise WorkerScopeError("Worker service was not observed in its control group")
    return scope


async def verify_worker_scope_stopped(claim_id: str, scope: WorkerScope) -> bool:
    """Check a previously captured scope without stopping or starting processes."""
    if scope.unit != worker_scope_unit(claim_id):
        raise WorkerScopeError("Worker scope does not match the task claim")
    if await _manager_identity() != (scope.manager_group, scope.boot_id):
        raise WorkerScopeError("The worker service manager or host identity changed")

    properties = await _unit_properties(scope.unit)
    state = properties.get("ActiveState")
    if properties.get("LoadState") == "not-found":
        return state == "inactive" and not properties.get("ControlGroup") and _population(scope) is None
    if properties.get("LoadState") != "loaded":
        return False
    if properties.get("InvocationID") != scope.invocation_id:
        raise WorkerScopeError("Worker service invocation changed")
    if properties.get("ControlGroup") not in (scope.control_group, ""):
        raise WorkerScopeError("Worker service control group changed")
    if any(properties.get(field) != value for field, value in BOUNDARY_PROPERTIES.items()):
        raise WorkerScopeError("Worker service process boundary changed")
    return state in ("inactive", "failed") and _population(scope) in (None, 0)
