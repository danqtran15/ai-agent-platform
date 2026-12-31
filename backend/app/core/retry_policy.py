from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum

from backend.app.core.settings import settings
from backend.app.models.enums import TaskStatus


class FailureCategory(StrEnum):
    TRANSIENT = "transient"
    TIMEOUT = "timeout"
    INTERRUPTED = "interrupted"
    PERMANENT = "permanent"
    SECURITY = "security"
    PERMISSION = "permission"
    UNKNOWN = "unknown"


RETRYABLE_FAILURES = {
    FailureCategory.TRANSIENT,
    FailureCategory.TIMEOUT,
    FailureCategory.INTERRUPTED,
}


@dataclass(frozen=True)
class RetryDecision:
    should_retry: bool
    reason: str
    delay_seconds: int = 0
    retry_at: datetime | None = None


def calculate_retry_delay(
    attempt_count: int,
    base_delay: int | None = None,
    max_delay: int | None = None,
) -> int:
    if attempt_count < 1:
        raise ValueError(
            "Attempt count must be at least one"
        )

    if base_delay is None:
        base_delay = settings.retry_base_delay

    if max_delay is None:
        max_delay = settings.retry_max_delay

    if base_delay < 1 or max_delay < 1:
        raise ValueError(
            "Retry delays must be positive"
        )

    delay = min(base_delay, max_delay)

    for _ in range(attempt_count - 1):
        if delay >= max_delay:
            break

        delay = min(delay * 2, max_delay)

    return delay


def evaluate_retry(
    status: TaskStatus,
    attempt_count: int,
    max_retries: int,
    failure_category: FailureCategory,
    execution_stopped: bool,
    finished_at: datetime | None,
) -> RetryDecision:
    status = TaskStatus(status)
    failure_category = FailureCategory(
        failure_category
    )

    if attempt_count < 0 or max_retries < 0:
        raise ValueError(
            "Attempt and retry counts cannot be negative"
        )

    if status != TaskStatus.FAILED:
        return RetryDecision(
            False,
            "Only failed tasks qualify for automatic retry",
        )

    if not execution_stopped:
        return RetryDecision(
            False,
            "Previous execution has not been confirmed stopped",
        )

    if attempt_count < 1:
        return RetryDecision(
            False,
            "No previous execution attempt",
        )

    if attempt_count >= max_retries + 1:
        return RetryDecision(
            False,
            "Retry limit reached",
        )

    if failure_category not in RETRYABLE_FAILURES:
        return RetryDecision(
            False,
            f"Failure category is not retryable: "
            f"{failure_category.value}",
        )

    if finished_at is None:
        return RetryDecision(
            False,
            "Execution finish time is unavailable",
        )

    # SQLite can return UTC timestamps without
    # timezone information.
    if finished_at.tzinfo is None:
        finished_at = finished_at.replace(
            tzinfo=timezone.utc
        )
    else:
        finished_at = finished_at.astimezone(
            timezone.utc
        )

    delay = calculate_retry_delay(attempt_count)

    return RetryDecision(
        should_retry=True,
        reason="Retryable execution failure",
        delay_seconds=delay,
        retry_at=finished_at + timedelta(
            seconds=delay
        ),
    )
