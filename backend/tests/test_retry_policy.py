from datetime import datetime, timedelta, timezone

import pytest

from backend.app.core.settings import settings
from backend.app.core.retry_policy import (
    FailureCategory,
    calculate_retry_delay,
    evaluate_retry,
)
from backend.app.models.enums import TaskStatus


FINISHED_AT = datetime(
    2026, 12, 31, 12, 0, 0,
    tzinfo=timezone.utc,
)


@pytest.fixture(autouse=True)
def retry_settings(monkeypatch):
    monkeypatch.setattr(
        settings, "retry_base_delay", 30
    )
    monkeypatch.setattr(
        settings, "retry_max_delay", 300
    )


def decision(**overrides):
    arguments = {
        "status": TaskStatus.FAILED,
        "attempt_count": 1,
        "max_retries": 2,
        "failure_category": FailureCategory.TRANSIENT,
        "execution_stopped": True,
        "finished_at": FINISHED_AT,
    }

    arguments.update(overrides)

    return evaluate_retry(**arguments)


@pytest.mark.parametrize(
    "attempt,expected",
    [
        (1, 30),
        (2, 60),
        (3, 120),
        (4, 240),
        (5, 300),
        (100, 300),
    ],
)
def test_exponential_backoff(attempt, expected):
    assert calculate_retry_delay(attempt) == expected


@pytest.mark.parametrize(
    "category",
    [
        FailureCategory.TRANSIENT,
        FailureCategory.TIMEOUT,
        FailureCategory.INTERRUPTED,
    ],
)
def test_retryable_failures(category):
    result = decision(failure_category=category)

    assert result.should_retry
    assert result.delay_seconds == 30
    assert result.retry_at == (
        FINISHED_AT + timedelta(seconds=30)
    )


@pytest.mark.parametrize(
    "category",
    [
        FailureCategory.PERMANENT,
        FailureCategory.SECURITY,
        FailureCategory.PERMISSION,
        FailureCategory.UNKNOWN,
    ],
)
def test_non_retryable_failures(category):
    result = decision(failure_category=category)

    assert not result.should_retry
    assert result.retry_at is None


@pytest.mark.parametrize(
    "status",
    [
        TaskStatus.PENDING,
        TaskStatus.QUEUED,
        TaskStatus.RUNNING,
        TaskStatus.BLOCKED,
        TaskStatus.REVIEW,
        TaskStatus.COMPLETED,
        TaskStatus.CANCELLED,
    ],
)
def test_non_failed_tasks(status):
    assert not decision(status=status).should_retry


def test_second_retry():
    result = decision(attempt_count=2)

    assert result.should_retry
    assert result.delay_seconds == 60


def test_retry_limit_reached():
    result = decision(attempt_count=3)

    assert not result.should_retry
    assert result.reason == "Retry limit reached"


def test_retries_disabled():
    assert not decision(max_retries=0).should_retry


def test_execution_still_running():
    result = decision(execution_stopped=False)

    assert not result.should_retry


def test_missing_finish_time():
    assert not decision(finished_at=None).should_retry


def test_no_previous_attempt():
    assert not decision(attempt_count=0).should_retry


def test_naive_utc_timestamp():
    result = decision(
        finished_at=FINISHED_AT.replace(tzinfo=None)
    )

    assert result.retry_at == (
        FINISHED_AT + timedelta(seconds=30)
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"attempt_count": -1},
        {"max_retries": -1},
    ],
)
def test_invalid_retry_counts(overrides):
    with pytest.raises(ValueError):
        decision(**overrides)


def test_invalid_attempt():
    with pytest.raises(ValueError):
        calculate_retry_delay(0)


def test_invalid_delay():
    with pytest.raises(ValueError):
        calculate_retry_delay(1, base_delay=0)
