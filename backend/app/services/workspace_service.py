from contextlib import ExitStack
from hashlib import sha256
import os
from pathlib import Path
import stat
from uuid import UUID

from backend.app.core.settings import settings


class WorkspaceError(Exception):
    pass


def _canonical_workspace_id(value: str, label: str) -> str:
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise WorkspaceError(f"Invalid {label} ID") from None


def get_workspace_root() -> Path:
    root = settings.workspace_root

    if root.is_symlink():
        raise WorkspaceError(
            "Workspace root cannot be a symbolic link"
        )

    root.mkdir(parents=True, exist_ok=True)

    return root.resolve()


def get_project_workspace(
    project_id: str,
) -> Path:
    canonical_id = _canonical_workspace_id(project_id, "project")
    root = get_workspace_root()
    candidate = root / canonical_id

    if candidate.is_symlink():
        raise WorkspaceError(
            "Symbolic link workspaces are not allowed"
        )

    workspace = candidate.resolve()

    if workspace.parent != root:
        raise WorkspaceError(
            "Workspace is outside the authorized root"
        )

    return workspace


def create_project_workspace(
    project_id: str,
) -> Path:
    workspace = get_project_workspace(project_id)

    workspace.mkdir(
        mode=0o700,
        parents=False,
        exist_ok=False,
    )

    return workspace


def validate_project_workspace(
    project_id: str,
    workspace_path: str | Path,
) -> Path:
    expected = get_project_workspace(project_id)
    supplied = Path(workspace_path)

    if supplied.is_symlink():
        raise WorkspaceError(
            "Symbolic link workspaces are not allowed"
        )

    actual = supplied.resolve()

    if actual != expected:
        raise WorkspaceError(
            "Workspace does not match project ID"
        )

    if not actual.is_dir():
        raise WorkspaceError(
            "Project workspace does not exist"
        )

    return actual


def _open_attempt_workspace(
    project_id: str,
    claim_id: str,
    *,
    create: bool,
    supplied_path: str | Path | None = None,
) -> Path:
    canonical_claim = _canonical_workspace_id(claim_id, "claim")
    fingerprint = sha256(b"workspace:" + UUID(canonical_claim).bytes).hexdigest()[:32]
    parts = (
        ".worker-attempts",
        _canonical_workspace_id(project_id, "project"),
        fingerprint,
    )
    root = get_workspace_root()
    workspace = root.joinpath(*parts)
    if not create and (supplied_path is None or Path(supplied_path) != workspace):
        raise WorkspaceError("Workspace does not match the worker claim")

    # Walk from the authorized root without following links at any level.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        with ExitStack() as descriptors:
            parent = os.open(root, flags)
            descriptors.callback(os.close, parent)
            for part in parts:
                if create:
                    try:
                        os.mkdir(part, mode=0o700, dir_fd=parent)
                    except FileExistsError:
                        pass
                parent = os.open(part, flags, dir_fd=parent)
                descriptors.callback(os.close, parent)
                entry = os.fstat(parent)
                if entry.st_uid != os.geteuid() or stat.S_IMODE(entry.st_mode) != 0o700:
                    raise WorkspaceError("Attempt workspace directories must be private and service-owned")

            if not os.path.samestat(entry, workspace.stat(follow_symlinks=False)):
                raise WorkspaceError("Attempt workspace changed while being opened")
    except OSError as exc:
        raise WorkspaceError("Attempt workspace could not be opened safely") from exc
    return workspace


def create_attempt_workspace(project_id: str, claim_id: str) -> Path:
    return _open_attempt_workspace(project_id, claim_id, create=True)


def validate_attempt_workspace(project_id: str, claim_id: str, workspace_path: str | Path) -> Path:
    return _open_attempt_workspace(project_id, claim_id, create=False, supplied_path=workspace_path)
