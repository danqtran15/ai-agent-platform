from backend.app.models.enums import TaskStatus


class TaskTransitionError(ValueError):
    pass


TERMINAL_STATUSES = frozenset({
    TaskStatus.COMPLETED,
    TaskStatus.CANCELLED,
})


ALLOWED_TRANSITIONS = {
    TaskStatus.PENDING: {
        TaskStatus.QUEUED,
        TaskStatus.BLOCKED,
        TaskStatus.CANCELLED,
    },
    TaskStatus.QUEUED: {
        TaskStatus.RUNNING,
        TaskStatus.BLOCKED,
        TaskStatus.CANCELLED,
    },
    TaskStatus.RUNNING: {
        TaskStatus.REVIEW,
        TaskStatus.BLOCKED,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    },
    TaskStatus.BLOCKED: {
        TaskStatus.QUEUED,
        TaskStatus.CANCELLED,
    },
    TaskStatus.REVIEW: {
        TaskStatus.COMPLETED,
        TaskStatus.FAILED,
        TaskStatus.BLOCKED,
        TaskStatus.CANCELLED,
    },
    TaskStatus.FAILED: {
        TaskStatus.QUEUED,
        TaskStatus.CANCELLED,
    },
    TaskStatus.COMPLETED: set(),
    TaskStatus.CANCELLED: set(),
}


def can_transition(
    current: TaskStatus,
    target: TaskStatus,
) -> bool:
    return target in ALLOWED_TRANSITIONS[current]


def validate_transition(
    current: TaskStatus,
    target: TaskStatus,
) -> None:
    if not can_transition(current, target):
        raise TaskTransitionError(
            f"Invalid task transition: "
            f"{current.value} -> {target.value}"
        )


def is_terminal(status: TaskStatus) -> bool:
    return status in TERMINAL_STATUSES
