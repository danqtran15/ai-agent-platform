from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


PROJECT_ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application
    app_name: str = "AI Dev Command Center"
    app_env: Literal[
        "development", "testing", "production"
    ] = "development"

    app_host: str = "127.0.0.1"
    app_port: int = Field(default=8000, ge=1, le=65535)

    # Database
    database_url: str = (
        f"sqlite+aiosqlite:///{PROJECT_ROOT / 'data/platform.db'}"
    )

    # Codex
    codex_executable: str = "codex"

    codex_request_timeout: int = Field(
        default=60, ge=1
    )

    codex_task_timeout: int = Field(
        default=600, ge=1
    )

    codex_max_concurrent_agents: int = Field(
        default=2, ge=1, le=10
    )

    codex_sandbox_mode: Literal[
        "read-only", "workspace-write"
    ] = "workspace-write"

    codex_approval_policy: Literal["never"] = "never"

    # Platform directories
    workspace_root: Path = PROJECT_ROOT / "workspaces"
    data_root: Path = PROJECT_ROOT / "data"
    log_root: Path = PROJECT_ROOT / "logs"

    # Safety controls
    retry_base_delay: int = Field(default=30, ge=1)
    retry_max_delay: int = Field(default=300, ge=1)

    scheduler_poll_interval: float = Field(
        default=5.0,
        ge=0.1,
        le=300.0,
    )

    scheduler_shutdown_timeout: int = Field(
        default=30,
        ge=1,
        le=600,
    )

    scheduler_retry_batch_size: int = Field(
        default=100,
        ge=1,
        le=1000,
    )

    automatic_execution_enabled: bool = False

    # Logging
    log_level: Literal[
        "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"
    ] = "INFO"


settings = Settings()
