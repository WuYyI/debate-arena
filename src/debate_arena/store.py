"""Run-directory persistence and resume helpers for debate-arena.

Owns the frozen run layout (interface contract section 7): the run skeleton,
``meta.json``, ``ledger.json``, ``framing.json/md``, per-agent working files,
per-round archives, and every atomic write. Round-key -> suffix/dir-name
mapping helpers live here (not in ``protocol/rounds.py``) so later waves can
import them without an import cycle; ``rounds.py`` will re-export them.

Import DAG: models, config, accounting, and anonymize (when authored). No
protocol/rounds imports; this module is importable on its own.
"""

# allow: SIZE_OK - the frozen contract makes this the single run-persistence
# module; orchestrator/rounds/protocol all call into it and none may be split.

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .accounting import AccountingReport
from .config import Config, resolve_language
from .models import (
    AgentResponse,
    Framing,
    Ledger,
    RoundSpec,
    validate_round_requirements,
)

META_FILE = "meta.json"
LEDGER_FILE = "ledger.json"
FRAMING_JSON = "framing.json"
FRAMING_MD = "framing.md"
ACCOUNTING_FILE = "accounting.json"
VERDICT_MD = "verdict.md"
VERDICT_JSON = "verdict.json"

_SLUG_MAX = 40
_CROSS_ROUND_RE = re.compile(r"R([2-9]|[1-9][0-9]+)")

# ---------------------------------------------------------------------------
# Round-key mapping (frozen table, contract section 1)
# ---------------------------------------------------------------------------


def round_suffix(round_key: str) -> str:
    """``R-1`` -> ``r-1``, ``R1a`` -> ``r1a``, ``R2`` -> ``r2``, ``R-final`` -> ``rfinal``."""
    if round_key in ("R-1", "R0", "R1a", "R1b", "R-final", "R-endorse"):
        return {
            "R-1": "r-1",
            "R0": "r0",
            "R1a": "r1a",
            "R1b": "r1b",
            "R-final": "rfinal",
            "R-endorse": "rendorse",
        }[round_key]
    match = _CROSS_ROUND_RE.fullmatch(round_key)
    if match:
        return f"r{match.group(1)}"
    raise ValueError(f"unknown round key: {round_key!r}")


def round_dir_name(round_key: str) -> str:
    """Map a round key to its ``rounds/<...>/`` directory name."""
    if round_key in ("R-1", "R0", "R1a", "R1b", "R-final", "R-endorse"):
        return {
            "R-1": "R_minus1_framing",
            "R0": "R0_blind",
            "R1a": "R1a_steelman",
            "R1b": "R1b_steelman_review",
            "R-final": "R_final",
            "R-endorse": "R_endorse",
        }[round_key]
    match = _CROSS_ROUND_RE.fullmatch(round_key)
    if match:
        return f"R{match.group(1)}_cross_exam"
    raise ValueError(f"unknown round key: {round_key!r}")


def slugify(topic: str) -> str:
    """Lowercase ASCII alnum + hyphen collapse, max 40 chars, fallback ``topic``.

    Strict ASCII: every non ``[a-z0-9]`` character (including CJK) becomes a
    hyphen; runs collapse and the ends are trimmed. A topic with no usable
    ASCII becomes ``"topic"``.
    """
    chars = [
        char.lower() if char.isascii() and char.isalnum() else "-"
        for char in topic
    ]
    slug = re.sub(r"-+", "-", "".join(chars)).strip("-")
    slug = slug[:_SLUG_MAX].strip("-")
    return slug or "topic"


# ---------------------------------------------------------------------------
# Timestamps + atomic writes
# ---------------------------------------------------------------------------


def _as_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _iso(moment: datetime) -> str:
    return _as_utc(moment).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_text(path: Path, text: str) -> None:
    """Write UTF-8 text via a sibling temp file + ``os.replace`` (no leftovers)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def _atomic_write_json(path: Path, payload: Any) -> None:
    _atomic_write_text(
        path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    )


# ---------------------------------------------------------------------------
# Anonymization mapping (peer_map from anonymize.py once that wave lands)
# ---------------------------------------------------------------------------


def _fallback_peer_map(agents: list[str], viewer: str) -> dict[str, str]:
    others = [agent for agent in agents if agent != viewer]
    return {agent: f"Peer-{index}" for index, agent in enumerate(others, start=1)}


try:  # anonymize.py is authored in a parallel wave; fall back until it exists.
    from .anonymize import peer_map as _peer_map
except ModuleNotFoundError as exc:  # only swallow *our* missing module
    if exc.name not in {f"{__package__}.anonymize", "debate_arena.anonymize"}:
        raise
    _peer_map = _fallback_peer_map


# ---------------------------------------------------------------------------
# Run metadata
# ---------------------------------------------------------------------------


class RunMeta(BaseModel):
    """``meta.json`` payload (contract section 7, fields frozen)."""

    model_config = ConfigDict(extra="ignore")

    run_id: str
    topic: str
    language: str
    created_at: str
    updated_at: str
    status: str = "in_progress"
    config: dict[str, Any]
    cli_overrides: dict[str, Any] = Field(default_factory=dict)
    agents: list[dict[str, Any]] = Field(default_factory=list)
    sessions: dict[str, str | None] = Field(default_factory=dict)
    session_rebuilt: dict[str, bool] = Field(default_factory=dict)
    anonymization: dict[str, dict[str, str]] = Field(default_factory=dict)
    final_statement_map: dict[str, str] = Field(default_factory=dict)
    rounds: dict[str, dict[str, Any]] = Field(default_factory=dict)
    steelman: dict[str, Any] = Field(default_factory=dict)
    errors: list[str] = Field(default_factory=list)
    protocol: dict[str, Any] = Field(default_factory=dict)


def _round_state(meta: RunMeta, round_key: str) -> dict[str, Any]:
    state = meta.rounds.setdefault(
        round_key,
        {"done": False, "agents_done": [], "attempts": {}, "hashes": []},
    )
    state.setdefault("done", False)
    state.setdefault("agents_done", [])
    state.setdefault("attempts", {})
    state.setdefault("hashes", [])
    return state


def _framing_markdown(framing: Framing) -> str:
    """Mechanical internal markdown rendering (keeps internal proposer names)."""
    lines = ["# Framing", "", "## Question", "", framing.question, ""]

    lines += ["## Interpretations", ""]
    if framing.interpretations:
        for item in framing.interpretations:
            lines.append(
                f"- {item.id} — {item.text} (proposed by {item.proposed_by_agent})"
            )
    else:
        lines.append("- (none)")
    lines.append("")

    lines += ["## Definitions", ""]
    if framing.definitions:
        for item in framing.definitions:
            lines.append(
                f"- {item.id} — {item.term}: {item.definition} "
                f"(proposed by {item.proposed_by_agent})"
            )
    else:
        lines.append("- (none)")
    lines.append("")

    lines += ["## Scope notes", ""]
    lines += [f"- {note}" for note in framing.scope_notes] or ["- (none)"]
    lines.append("")

    lines += ["## Sub-questions", ""]
    lines += [f"- {question}" for question in framing.sub_questions] or ["- (none)"]
    lines.append("")

    lines += ["## Credence", "", f"enabled: {str(framing.credence_enabled).lower()}", ""]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# RunStore
# ---------------------------------------------------------------------------


class RunStore:
    """Filesystem half of a debate run: layout, atomic persistence, resume."""

    run_dir: Path
    meta: RunMeta

    def __init__(self, run_dir: Path) -> None:
        self.run_dir = Path(run_dir)
        meta_path = self.run_dir / META_FILE
        if not meta_path.exists():
            raise FileNotFoundError(f"run meta not found: {meta_path}")
        self.meta = RunMeta.model_validate_json(
            meta_path.read_text(encoding="utf-8")
        )

    # -- construction -----------------------------------------------------

    @classmethod
    def create(
        cls,
        base: Path,
        topic: str,
        config: Config,
        cli_overrides: dict,
        now: datetime | None = None,
    ) -> "RunStore":
        moment = now or datetime.now(timezone.utc)
        run_id = f"{_as_utc(moment).strftime('%Y%m%d-%H%M%S')}-{slugify(topic)}"
        run_dir = Path(base) / run_id
        run_dir.mkdir(parents=True, exist_ok=False)

        names = [agent.name for agent in config.agents]
        for name in names:
            (run_dir / "agents" / name).mkdir(parents=True, exist_ok=True)
        (run_dir / "rounds").mkdir(parents=True, exist_ok=True)

        timestamp = _iso(moment)
        meta = RunMeta(
            run_id=run_id,
            topic=topic,
            language=resolve_language(config, topic),
            created_at=timestamp,
            updated_at=timestamp,
            status="in_progress",
            config=config.model_dump(),
            cli_overrides=dict(cli_overrides or {}),
            agents=[
                {
                    "name": agent.name,
                    "model": agent.model,
                    "workdir": str(run_dir / "agents" / agent.name),
                }
                for agent in config.agents
            ],
            sessions={name: None for name in names},
            session_rebuilt={name: False for name in names},
            anonymization={name: dict(_peer_map(names, name)) for name in names},
        )
        _atomic_write_json(run_dir / META_FILE, meta.model_dump(mode="json"))
        return cls(run_dir)

    @classmethod
    def load(cls, run_dir: Path) -> "RunStore":
        return cls(run_dir)

    # -- meta -------------------------------------------------------------

    def save_meta(self) -> None:
        self.meta.updated_at = _iso(datetime.now(timezone.utc))
        _atomic_write_json(
            self.run_dir / META_FILE, self.meta.model_dump(mode="json")
        )

    def add_error(self, msg: str) -> None:
        self.meta.errors.append(msg)
        self.save_meta()

    # -- paths ------------------------------------------------------------

    def agent_workdir(self, agent: str) -> Path:
        return self.run_dir / "agents" / agent

    def round_dir(self, round_key: str) -> Path:
        return self.run_dir / "rounds" / round_dir_name(round_key)

    def file_suffix(self, round_key: str) -> str:
        return round_suffix(round_key)

    def briefing_path(self, agent: str, round_key: str) -> Path:
        return self.agent_workdir(agent) / f"briefing_{self.file_suffix(round_key)}.md"

    def ledger_view_path(self, agent: str, round_key: str) -> Path:
        return (
            self.agent_workdir(agent)
            / f"ledger_view_{self.file_suffix(round_key)}.json"
        )

    def response_path(self, agent: str, round_key: str) -> Path:
        return self.agent_workdir(agent) / f"response_{self.file_suffix(round_key)}.json"

    def raw_path(
        self,
        agent: str,
        round_key: str,
        attempt: int = 1,
        repair: bool = False,
    ) -> Path:
        suffix = self.file_suffix(round_key)
        if attempt > 1:
            tag = f"_attempt{attempt}"
        elif repair:
            tag = "_repair"
        else:
            tag = ""
        return self.agent_workdir(agent) / f"raw_{suffix}{tag}.jsonl"

    # -- agent inputs + responses ----------------------------------------

    def write_agent_inputs(
        self,
        agent: str,
        round_key: str,
        briefing_md: str,
        ledger_view: dict,
    ) -> tuple[Path, Path]:
        briefing = self.briefing_path(agent, round_key)
        ledger_view_path = self.ledger_view_path(agent, round_key)
        briefing.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(briefing, briefing_md)
        _atomic_write_json(ledger_view_path, ledger_view)
        return briefing, ledger_view_path

    def read_response_json(self, agent: str, round_key: str) -> dict | None:
        path = self.response_path(agent, round_key)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        return payload if isinstance(payload, dict) else None

    def has_valid_response(
        self, agent: str, round_key: str, spec: RoundSpec
    ) -> bool:
        """True only when the response parses, validates, and meets the round schema."""
        payload = self.read_response_json(agent, round_key)
        if payload is None:
            return False
        try:
            response = AgentResponse.model_validate(payload)
        except ValidationError:
            return False
        return not validate_round_requirements(response, spec)

    def archive_agent_round(self, agent: str, round_key: str) -> None:
        destination = self.round_dir(round_key) / agent
        sources = [
            self.briefing_path(agent, round_key),
            self.ledger_view_path(agent, round_key),
            self.response_path(agent, round_key),
            self.raw_path(agent, round_key),
        ]
        for source in sources:
            if not source.exists():
                continue
            destination.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination / source.name)

    # -- round bookkeeping ------------------------------------------------

    def mark_agent_done(self, round_key: str, agent: str) -> None:
        done = _round_state(self.meta, round_key)["agents_done"]
        if agent not in done:
            done.append(agent)
        self.save_meta()

    def mark_round_done(self, round_key: str, hash: str) -> None:
        state = _round_state(self.meta, round_key)
        state["done"] = True
        state["hashes"].append(hash)
        self.save_meta()

    def is_round_done(self, round_key: str) -> bool:
        return bool(self.meta.rounds.get(round_key, {}).get("done"))

    # -- ledger -----------------------------------------------------------

    def save_ledger(self, ledger: Ledger) -> None:
        _atomic_write_json(
            self.run_dir / LEDGER_FILE, ledger.model_dump(mode="json")
        )

    def load_ledger(self) -> Ledger | None:
        path = self.run_dir / LEDGER_FILE
        if not path.exists():
            return None
        return Ledger.model_validate_json(path.read_text(encoding="utf-8"))

    # -- framing ----------------------------------------------------------

    def save_framing(self, framing: Framing) -> None:
        _atomic_write_json(
            self.run_dir / FRAMING_JSON, framing.model_dump(mode="json")
        )
        _atomic_write_text(self.run_dir / FRAMING_MD, _framing_markdown(framing))

    def load_framing(self) -> Framing | None:
        path = self.run_dir / FRAMING_JSON
        if not path.exists():
            return None
        return Framing.model_validate_json(path.read_text(encoding="utf-8"))

    # -- accounting + verdict --------------------------------------------

    def save_accounting(self, report: AccountingReport) -> None:
        _atomic_write_json(
            self.run_dir / ACCOUNTING_FILE, report.model_dump(mode="json")
        )

    def save_verdict(self, md: str, data: dict) -> tuple[Path, Path]:
        md_path = self.run_dir / VERDICT_MD
        json_path = self.run_dir / VERDICT_JSON
        _atomic_write_text(md_path, md)
        _atomic_write_json(json_path, data)
        return md_path, json_path
