"""Debater abstraction shared by every backend (opencode, mock).

Frozen interface (INTERFACES.md §10): the orchestrator only ever talks to a
``Debater`` through ``ask`` and reads a validated ``AgentCallResult`` back.
This module imports nothing internal beyond ``models`` and ``accounting`` and is
safe to import at any point in the DAG.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..accounting import Usage
from ..models import AgentResponse, RoundSpec, validate_round_requirements


@dataclass
class AskRequest:
    """One agent turn in one round. Paths point inside the agent's workdir."""

    agent: str
    round_key: str
    round_name: str
    briefing_path: Path
    ledger_view_path: Path
    response_path: Path
    raw_path: Path
    attempt: int = 1
    repair_errors: list[str] = field(default_factory=list)
    timeout_s: int = 600


class AgentCallResult(BaseModel):
    """Outcome of one ``AskRequest`` (including all of its internal retries)."""

    model_config = ConfigDict(extra="ignore")

    agent: str
    round_key: str
    attempt: int
    ok: bool
    response: AgentResponse | None = None
    session_id: str | None = None
    session_rebuilt: bool = False
    started_at: str
    duration_s: float
    usage: Usage = Field(default_factory=Usage)
    error: str | None = None
    raw_path: str | None = None
    text_log: str = ""


class Debater(Protocol):
    """Structural protocol implemented by ``OpenCodeDebater`` and ``MockDebater``."""

    name: str
    session_id: str | None

    async def ask(self, req: AskRequest) -> AgentCallResult: ...


def read_and_validate(
    response_path: Path, spec: RoundSpec
) -> tuple[AgentResponse | None, list[str]]:
    """Read, schema-validate, then structurally validate a response file.

    Never raises for a missing file, unreadable file, bad JSON, or a schema
    mismatch: every failure is returned as an error string alongside ``None``.
    A response that parses as ``AgentResponse`` is returned even when the
    per-round structural checks fail, so callers can inspect it.
    """
    path = Path(response_path)
    if not path.exists():
        return None, [f"response file not found: {path.name}"]

    try:
        raw_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return None, [f"could not read response file {path.name}: {exc}"]

    try:
        data = json.loads(raw_text)
    except (json.JSONDecodeError, ValueError) as exc:
        return None, [f"response file {path.name} is not valid JSON: {exc}"]

    if not isinstance(data, dict):
        return None, [f"response file {path.name} must contain a JSON object"]

    try:
        response = AgentResponse.model_validate(data)
    except ValidationError as exc:
        errors = [_format_pydantic_error(error) for error in exc.errors()]
        return None, errors or [f"response file {path.name} failed schema validation"]

    return response, validate_round_requirements(response, spec)


def _format_pydantic_error(error: dict) -> str:
    location = ".".join(str(part) for part in error.get("loc", ())) or "<root>"
    return f"{location}: {error.get('msg', 'invalid value')}"
