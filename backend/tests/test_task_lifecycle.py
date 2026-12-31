import pytest

from backend.app.core.task_lifecycle import (
    can_transition,
    validate_transition,
    is_terminal,
    TaskTransitionError,
)
from backend.app.models.enums import TaskStatus


@pytest.mark.parametrize(
    "current,target",
    [
        (TaskStatus.PENDING, TaskStatus.QUEUED),
        (TaskStatus.QUEUED, TaskStatus.RUNNING),
        (TaskStatus.RUNNING, TaskStatus.REVIEW),
        (TaskStatus.REVIEW, TaskStatus.COMPLETED),
        (TaskStatus.RUNNING, TaskStatus.BLOCKED),
        (TaskStatus.BLOCKED, TaskStatus.QUEUED),
        (TaskStatus.RUNNING, TaskStatus.FAILED),
        (TaskStatus.FAILED, TaskStatus.QUEUED),
        (TaskStatus.PENDING, TaskStatus.CANCELLED),
    ],
)
def test_valid_transition(current, target):
    assert can_transition(current, target)
    validate_transition(current, target)


@pytest.mark.parametrize(
    "current,target",
    [
        (TaskStatus.PENDING, TaskStatus.COMPLETED),
        (TaskStatus.PENDING, TaskStatus.RUNNING),
        (TaskStatus.QUEUED, TaskStatus.COMPLETED),
        (TaskStatus.RUNNING, TaskStatus.COMPLETED),
        (TaskStatus.COMPLETED, TaskStatus.QUEUED),
        (TaskStatus.CANCELLED, TaskStatus.RUNNING),
        (TaskStatus.FAILED, TaskStatus.COMPLETED),
    ],
)
def test_invalid_transition(current, target):
    assert not can_transition(current, target)

    with pytest.raises(TaskTransitionError):
        validate_transition(current, target)


def test_terminal_statuses():
    assert is_terminal(TaskStatus.COMPLETED)
    assert is_terminal(TaskStatus.CANCELLED)
    assert not is_terminal(TaskStatus.FAILED)
    assert not is_terminal(TaskStatus.RUNNING)
