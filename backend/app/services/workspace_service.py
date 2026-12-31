from pathlib import Path
from uuid import UUID

from backend.app.core.settings import settings


class WorkspaceError(Exception):
    pass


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
    try:
        canonical_id = str(UUID(project_id))
    except (ValueError, TypeError, AttributeError):
        raise WorkspaceError(
            "Invalid project ID"
        ) from None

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
