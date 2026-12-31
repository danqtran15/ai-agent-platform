import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from backend.app.core.settings import PROJECT_ROOT
from backend.app.models.enums import AgentRole, SandboxMode


AGENT_CONFIG_ROOT = PROJECT_ROOT / "config" / "agents"


class AgentDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: AgentRole
    name: str = Field(min_length=1, max_length=200)
    instructions_file: str
    sandbox_mode: SandboxMode
    model: str | None = Field(default=None, max_length=100)
    enabled: bool = True


class AgentRegistry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1]
    common_instructions: str
    agents: list[AgentDefinition]


def read_instruction_file(
    root: Path,
    filename: str,
) -> str:
    root = root.resolve()
    path = (root / filename).resolve()

    if not path.is_relative_to(root):
        raise ValueError(
            f"Instruction file outside config directory: "
            f"{filename}"
        )

    if path.suffix != ".md":
        raise ValueError(
            f"Invalid instruction file: {filename}"
        )

    if not path.is_file():
        raise FileNotFoundError(path)

    content = path.read_text(encoding="utf-8").strip()

    if not content:
        raise ValueError(
            f"Empty instruction file: {filename}"
        )

    return content


def load_agent_registry(
    root: Path = AGENT_CONFIG_ROOT,
) -> AgentRegistry:
    path = root / "registry.json"

    registry = AgentRegistry.model_validate(
        json.loads(path.read_text(encoding="utf-8"))
    )

    roles = [agent.role for agent in registry.agents]

    if len(roles) != len(set(roles)):
        raise ValueError("Duplicate agent roles")

    if set(roles) != set(AgentRole):
        raise ValueError(
            "Registry must contain all five agent roles"
        )

    for agent in registry.agents:
        if agent.role in {
            AgentRole.PROJECT_MANAGER,
            AgentRole.REVIEWER,
        }:
            if agent.sandbox_mode != SandboxMode.READ_ONLY:
                raise ValueError(
                    f"{agent.role.value} must be read-only"
                )

    return registry


def load_agent_definitions(
    root: Path = AGENT_CONFIG_ROOT,
) -> list[dict]:
    registry = load_agent_registry(root)

    common = read_instruction_file(
        root,
        registry.common_instructions,
    )

    definitions = []

    for agent in registry.agents:
        instructions = read_instruction_file(
            root,
            agent.instructions_file,
        )

        definitions.append({
            "role": agent.role,
            "name": agent.name,
            "instructions": (
                common + "\n\n---\n\n" + instructions
            ),
            "sandbox_mode": agent.sandbox_mode,
            "model": agent.model,
            "enabled": agent.enabled,
        })

    return definitions
