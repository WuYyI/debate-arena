"""opencode CLI integration: invoke ``opencode run``, parse JSONL, validate output.

Frozen interface (INTERFACES.md §11). The heavy lifting lives in three pure
helpers (``build_argv``, ``parse_jsonl``, ``looks_like_session_lost``) plus the
``OpenCodeDebater`` retry/timeout/repair state machine.

No model call is ever fabricated: when every attempt fails the result carries
``ok=False``, ``response=None`` and an error string, and every raw artifact the
transport wrote remains on disk.

# allow: SIZE_OK — frozen single-module contract (base+transport+parser+debater)
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from ..accounting import Usage
from ..config import Config
from ..models import RoundSpec
from ..protocol import prompts
from .base import AgentCallResult, AskRequest, read_and_validate

# Round key -> ResponseRound Literal. Kept local (mirrors rounds.py) so importing
# this module never depends on the not-yet-built rounds module.
_ROUND_RESPONSE: dict[str, str] = {
    "R-1": "framing",
    "R0": "blind",
    "R1a": "steelman",
    "R1b": "steelman_review",
    "R-final": "final",
    "R-endorse": "endorse",
}
_CROSS_RE = re.compile(r"^R(\d+)$")

_SESSION_LOST_MARKERS = (
    "not found",
    "notfound",
    "not_found",
    "does not exist",
    "no longer exists",
    "expired",
    "unknown",
    "invalid",
    "could not find",
    "cannot find",
    "missing",
)


class TransportResult(BaseModel):
    """Raw result of one child-process invocation."""

    model_config = ConfigDict(extra="ignore")

    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    duration_s: float


class Transport(Protocol):
    async def run(
        self, argv: list[str], cwd: Path, timeout_s: float, raw_path: Path
    ) -> TransportResult: ...


class SubprocessTransport:
    """Runs ``argv`` with asyncio, streaming stdout straight into the raw log.

    stdout is redirected to the raw file at the OS level and stderr to a sibling
    temp file, so the transport never drains a pipe. This removes the
    ``StreamReader.readline`` 64 KiB line cap (a single large tool_use/text
    event line could otherwise raise and kill the drain task, leaving the child
    blocked on a full pipe) and never waits for a stdout EOF that an orphaned
    grandchild could hold open.

    Never uses a shell. On timeout the child is killed and ``timed_out`` is set;
    whatever was written to the raw file before the kill is preserved and
    returned. The stderr temp file is always deleted.
    """

    async def run(
        self, argv: list[str], cwd: Path, timeout_s: float, raw_path: Path
    ) -> TransportResult:
        start = time.monotonic()
        raw_path = Path(raw_path)
        raw_path.parent.mkdir(parents=True, exist_ok=True)

        stderr_fd, stderr_name = tempfile.mkstemp(
            dir=raw_path.parent,
            prefix=f".{raw_path.name}.",
            suffix=".stderr",
        )
        stderr_path = Path(stderr_name)

        try:
            with (
                raw_path.open("w", encoding="utf-8") as stdout_file,
                os.fdopen(stderr_fd, "w", encoding="utf-8") as stderr_file,
            ):
                try:
                    process = await asyncio.create_subprocess_exec(
                        *argv,
                        cwd=str(cwd),
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=stdout_file,
                        stderr=stderr_file,
                    )
                except FileNotFoundError as exc:
                    return TransportResult(
                        exit_code=None,
                        stdout="",
                        stderr=f"failed to launch {argv[0]!r}: {exc}",
                        timed_out=False,
                        duration_s=time.monotonic() - start,
                    )

                timed_out = False
                try:
                    await asyncio.wait_for(process.wait(), timeout=timeout_s)
                except asyncio.TimeoutError:
                    timed_out = True
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    await process.wait()
        finally:
            stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace")
            _unlink_silent(stderr_path)

        return TransportResult(
            exit_code=process.returncode,
            stdout=raw_path.read_text(encoding="utf-8", errors="replace"),
            stderr=stderr_text,
            timed_out=timed_out,
            duration_s=time.monotonic() - start,
        )


class ParsedStream(BaseModel):
    """Structured view of an opencode JSONL event stream."""

    model_config = ConfigDict(extra="ignore")

    session_id: str | None = None
    text: str = ""
    usage: Usage = Field(default_factory=Usage)
    errors: list[str] = Field(default_factory=list)
    event_types: dict[str, int] = Field(default_factory=dict)
    line_count: int = 0


def build_argv(
    *,
    model: str,
    workdir: Path,
    message: str,
    title: str,
    session_id: str | None = None,
    variant: str | None = None,
    pure: bool = False,
) -> list[str]:
    """Build the ``opencode run`` argv (message is always the final element)."""
    argv = [
        "opencode",
        "run",
        "--model",
        model,
        "--dir",
        str(workdir),
        "--format",
        "json",
        "--auto",
        "--title",
        title,
    ]
    if session_id:
        argv += ["--session", session_id]
    if variant:
        argv += ["--variant", variant]
    if pure:
        argv.append("--pure")
    argv.append(message)
    return argv


def _as_int(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value))
        except ValueError:
            return 0
    return 0


def _as_float(value: Any) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return 0.0
    return 0.0


def _extract_error(event: dict[str, Any]) -> str | None:
    error = event.get("error")
    if isinstance(error, str) and error.strip():
        return error.strip()
    if isinstance(error, dict):
        data = error.get("data")
        if isinstance(data, dict):
            message = data.get("message")
            if isinstance(message, str) and message.strip():
                return message.strip()
        for key in ("message", "name"):
            value = error.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    message = event.get("message")
    if isinstance(message, str) and message.strip():
        return message.strip()
    return None


def parse_jsonl(text: str) -> ParsedStream:
    """Parse an opencode ``--format json`` stream, skipping non-JSON lines.

    - ``sessionID``: first top-level value seen.
    - ``type == "text"``: concatenate ``part.text``.
    - ``type == "step_finish"``: sum ``part.tokens`` and ``part.cost`` into Usage
      (``usage.calls`` is left at 0; the caller owns process counting).
    - ``type == "error"``: collect ``error.data.message`` (or ``error.name``).
    """
    session_id: str | None = None
    text_parts: list[str] = []
    usage = Usage()
    errors: list[str] = []
    event_types: dict[str, int] = {}
    line_count = 0

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        line_count += 1
        try:
            event = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(event, dict):
            continue

        sid = event.get("sessionID")
        if isinstance(sid, str) and sid and session_id is None:
            session_id = sid

        event_type = event.get("type")
        if not isinstance(event_type, str):
            continue
        event_types[event_type] = event_types.get(event_type, 0) + 1

        part = event.get("part")
        if event_type == "text":
            if isinstance(part, dict):
                chunk = part.get("text")
                if isinstance(chunk, str):
                    text_parts.append(chunk)
        elif event_type == "step_finish":
            if isinstance(part, dict):
                _accumulate_tokens(usage, part.get("tokens"))
                usage.cost_usd += _as_float(part.get("cost"))
        elif event_type == "error":
            message = _extract_error(event)
            errors.append(message or "unknown error event")

    return ParsedStream(
        session_id=session_id,
        text="".join(text_parts),
        usage=usage,
        errors=errors,
        event_types=event_types,
        line_count=line_count,
    )


def _accumulate_tokens(usage: Usage, tokens: Any) -> None:
    if not isinstance(tokens, dict):
        return
    usage.input_tokens += _as_int(tokens.get("input"))
    usage.output_tokens += _as_int(tokens.get("output"))
    usage.reasoning_tokens += _as_int(tokens.get("reasoning"))
    cache = tokens.get("cache")
    if isinstance(cache, dict):
        usage.cache_read_tokens += _as_int(cache.get("read"))
        usage.cache_write_tokens += _as_int(cache.get("write"))


def looks_like_session_lost(errors: list[str], stderr: str) -> bool:
    """Heuristic: the stream/stderr blames a missing/expired/invalid session."""
    haystack = " ".join([*errors, stderr or ""]).lower()
    if "session" not in haystack:
        return False
    return any(marker in haystack for marker in _SESSION_LOST_MARKERS)


def _response_round_for(round_key: str) -> str:
    if round_key in _ROUND_RESPONSE:
        return _ROUND_RESPONSE[round_key]
    match = _CROSS_RE.match(round_key or "")
    if match is not None and int(match.group(1)) >= 2:
        return "cross_exam"
    raise ValueError(f"unknown round key: {round_key!r}")


def _spec_for(req: AskRequest, config: Config) -> RoundSpec:
    """Reconstruct the structural spec from the request + config.

    ``index`` and ``credence_required`` are intentionally not enforced at the
    debater layer: credence is a run-level gate the orchestrator applies (and
    repairs via ``req.repair_errors``), so the transport must not reject an
    otherwise well-formed response for it.
    """
    return RoundSpec(
        round_key=req.round_key,
        response_round=_response_round_for(req.round_key),  # type: ignore[arg-type]
        index=0,
        credence_required=False,
        max_initial_claims=config.claim_limits.initial,
        max_new_claims=config.claim_limits.per_round_new,
    )


def _unlink_silent(path: Path) -> None:
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass


class OpenCodeDebater:
    """A single debater backed by a persistent ``opencode`` session."""

    def __init__(
        self,
        *,
        name: str,
        model: str,
        workdir: Path,
        config: Config,
        session_id: str | None = None,
        variant: str | None = None,
        transport: Transport | None = None,
        pure: bool | None = None,
    ) -> None:
        self.name = name
        self.model = model
        self.workdir = Path(workdir)
        self.config = config
        self.session_id = session_id
        self.variant = variant
        self.transport: Transport = transport or SubprocessTransport()
        self.session_rebuilt = False
        if pure is None:
            pure = os.environ.get("DEBATE_OPENCODE_PURE") == "1"
        self.pure = bool(pure)

    async def ask(self, req: AskRequest) -> AgentCallResult:
        started_at = datetime.now(timezone.utc).isoformat()
        started = time.monotonic()

        usage_total = Usage()
        call_count = 0
        text_parts: list[str] = []
        stream_errors: list[str] = []
        response = None
        final_error: str | None = None

        spec = _spec_for(req, self.config)
        response_name = req.response_path.name
        briefing_name = req.briefing_path.name
        ledger_name = req.ledger_view_path.name
        round_key = req.round_key

        timeout_retried = False
        rebuild_used = False

        def _result(ok: bool, error: str | None) -> AgentCallResult:
            return AgentCallResult(
                agent=req.agent,
                round_key=req.round_key,
                attempt=req.attempt,
                ok=ok,
                response=response,
                session_id=self.session_id,
                session_rebuilt=self.session_rebuilt,
                started_at=started_at,
                duration_s=time.monotonic() - started,
                usage=usage_total,
                error=error,
                raw_path=str(req.raw_path),
                text_log="".join(text_parts),
            )

        def _with_stream(err: str) -> str:
            if not stream_errors:
                return err
            unique = list(dict.fromkeys(stream_errors))[:5]
            return f"{err} | stream errors: {'; '.join(unique)}"

        async def _call(message: str) -> tuple[TransportResult, bool]:
            nonlocal call_count, usage_total
            session_before = self.session_id
            argv = build_argv(
                model=self.model,
                workdir=self.workdir,
                message=message,
                title=f"debate-{self.name}",
                session_id=session_before,
                variant=self.variant,
                pure=self.pure,
            )
            _unlink_silent(req.response_path)
            result = await self.transport.run(
                argv, self.workdir, float(req.timeout_s), req.raw_path
            )
            parsed = parse_jsonl(result.stdout)
            call_usage = parsed.usage.model_copy()
            call_usage.calls = 1
            usage_total = usage_total.merged(call_usage)
            call_count += 1
            if parsed.session_id:
                self.session_id = parsed.session_id
            if parsed.text:
                text_parts.append(parsed.text)
            stream_errors.extend(parsed.errors)
            return result, session_before is not None

        async def _run_phase(message: str) -> str | None:
            """Run one logical message with timeout retry + one session rebuild."""
            nonlocal timeout_retried, rebuild_used
            while True:
                result, session_used = await _call(message)
                if result.timed_out:
                    if not timeout_retried:
                        timeout_retried = True
                        continue
                    return (
                        f"opencode timed out after {req.timeout_s}s (retried once)"
                    )
                if (
                    session_used
                    and not rebuild_used
                    and looks_like_session_lost(stream_errors, result.stderr)
                ):
                    self.session_id = None
                    self.session_rebuilt = True
                    rebuild_used = True
                    message = prompts.rebuild_instruction(
                        round_key, briefing_name, ledger_name, response_name
                    )
                    continue
                return None

        try:
            # 1. Delete any stale response up front (also re-done before every call).
            _unlink_silent(req.response_path)

            # 2. First message: gate-repair errors win even on attempt 1.
            if req.repair_errors:
                initial_message = prompts.repair_instruction(
                    round_key, response_name, req.repair_errors
                )
            else:
                initial_message = prompts.pointer_instruction(
                    round_key, briefing_name, ledger_name, response_name
                )

            phase_error = await _run_phase(initial_message)
            if phase_error is not None:
                final_error = _with_stream(phase_error)
                return _result(False, final_error)

            # 3. Validate; repair invalid responses up to max_repair_retries.
            response, errors = read_and_validate(req.response_path, spec)
            repairs = 0
            while response is None or errors:
                if repairs >= self.config.max_repair_retries:
                    detail = "; ".join(errors) or "response file missing or unreadable"
                    final_error = _with_stream(
                        f"response invalid after {repairs} repair attempt(s): {detail}"
                    )
                    return _result(False, final_error)
                repairs += 1
                repair_message = prompts.repair_instruction(
                    round_key,
                    response_name,
                    errors or ["the response file is missing or unreadable"],
                )
                phase_error = await _run_phase(repair_message)
                if phase_error is not None:
                    final_error = _with_stream(phase_error)
                    return _result(False, final_error)
                response, errors = read_and_validate(req.response_path, spec)

            return _result(True, None)
        except Exception as exc:  # boundary: transport/IO failures become results
            final_error = _with_stream(f"opencode call failed: {exc}")
            return _result(False, final_error)
