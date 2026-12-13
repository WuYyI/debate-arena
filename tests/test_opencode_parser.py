"""Offline tests for the opencode integration layer.

No real model calls: every scenario is driven by ``FakeTransport``, which
records argv and writes canned JSONL/response files into ``tmp_path``. Tests are
plain sync functions using ``asyncio.run`` (no pytest-asyncio dependency).
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any, Callable

from debate_arena.config import Config
from debate_arena.debater.base import AskRequest
from debate_arena.debater.opencode import (
    OpenCodeDebater,
    SubprocessTransport,
    TransportResult,
    build_argv,
    looks_like_session_lost,
    parse_jsonl,
)

Script = Callable[[int, list[str], Path, Path], TransportResult]


class FakeTransport:
    """Transport double: records argv, delegates each call to ``script``."""

    def __init__(self, script: Script) -> None:
        self._script = script
        self.calls: list[list[str]] = []

    async def run(
        self, argv: list[str], cwd: Path, timeout_s: float, raw_path: Path
    ) -> TransportResult:
        index = len(self.calls)
        recorded = list(argv)
        self.calls.append(recorded)
        raw_path = Path(raw_path)
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        return self._script(index, recorded, Path(cwd), raw_path)


def _jsonl(*events: dict[str, Any]) -> str:
    return "\n".join(json.dumps(event) for event in events) + "\n"


def _ok(stdout: str = "", stderr: str = "", exit_code: int | None = 0) -> TransportResult:
    return TransportResult(
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        timed_out=False,
        duration_s=0.0,
    )


def _timed_out() -> TransportResult:
    return TransportResult(
        exit_code=None, stdout="", stderr="", timed_out=True, duration_s=0.0
    )


def _valid_blind() -> dict[str, Any]:
    return {
        "agent": "A",
        "round": "blind",
    "interpretation_used": "i001",
        "position": {
            "statement": "A defensible position.",
            "premises": ["A stated premise."],
            "confidence": 0.6,
        },
        "claims": [
            {"text": "Claim one.", "confidence": 0.7, "evidence": ["reasoning: one"]},
            {"text": "Claim two.", "confidence": 0.6, "evidence": ["reasoning: two"]},
            {"text": "Claim three.", "confidence": 0.5, "evidence": ["reasoning: three"]},
        ],
        "gate": {
            "unaddressed_rebuttals": [],
            "reviewed_all_open_claims": True,
            "what_would_change_my_mind": "New empirical evidence would change my mind.",
            "sign_ready": False,
        },
    }


def _write_response(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


def _make_req(
    tmp_path: Path,
    *,
    round_key: str = "R0",
    suffix: str = "r0",
    repair_errors: list[str] | None = None,
) -> AskRequest:
    workdir = tmp_path / "agent_A"
    workdir.mkdir(parents=True, exist_ok=True)
    briefing = workdir / f"briefing_{suffix}.md"
    briefing.write_text("Read the briefing.", encoding="utf-8")
    ledger = workdir / f"ledger_view_{suffix}.json"
    ledger.write_text("{}", encoding="utf-8")
    return AskRequest(
        agent="A",
        round_key=round_key,
        round_name="blind",
        briefing_path=briefing,
        ledger_view_path=ledger,
        response_path=workdir / f"response_{suffix}.json",
        raw_path=workdir / f"raw_{suffix}.jsonl",
        repair_errors=list(repair_errors or []),
        timeout_s=5,
    )


def _make_debater(
    req: AskRequest,
    transport: FakeTransport,
    *,
    session_id: str | None = None,
    max_repair_retries: int = 2,
) -> OpenCodeDebater:
    config = Config(max_repair_retries=max_repair_retries)
    return OpenCodeDebater(
        name="A",
        model="opencode-go/deepseek-v4.1-flash",
        workdir=req.response_path.parent,
        config=config,
        session_id=session_id,
        transport=transport,
        pure=False,
    )


# ---------------------------------------------------------------------------
# argv construction
# ---------------------------------------------------------------------------

def test_build_argv_first_call() -> None:
    argv = build_argv(
        model="opencode-go/deepseek-v4.1-flash",
        workdir=Path("/tmp/w"),
        message="do it",
        title="debate-A",
    )
    assert argv == [
        "opencode",
        "run",
        "--model",
        "opencode-go/deepseek-v4.1-flash",
        "--dir",
        "/tmp/w",
        "--format",
        "json",
        "--auto",
        "--title",
        "debate-A",
        "do it",
    ]
    assert "--session" not in argv


def test_with_session() -> None:
    argv = build_argv(
        model="m",
        workdir=Path("/w"),
        message="msg",
        title="t",
        session_id="ses_123",
        variant="vmd",
        pure=True,
    )
    assert argv[11:] == [
        "--session",
        "ses_123",
        "--variant",
        "vmd",
        "--pure",
        "msg",
    ]
    assert argv[-1] == "msg"


# ---------------------------------------------------------------------------
# JSONL parsing
# ---------------------------------------------------------------------------

def test_parse_jsonl_session_id() -> None:
    parsed = parse_jsonl(_jsonl({"type": "step_start", "sessionID": "ses_abc"}))
    assert parsed.session_id == "ses_abc"


def test_parse_text_concatenation() -> None:
    parsed = parse_jsonl(
        _jsonl(
            {"type": "text", "sessionID": "s", "part": {"text": "Hello "}},
            {"type": "text", "sessionID": "s", "part": {"text": "world"}},
        )
    )
    assert parsed.text == "Hello world"
    assert parsed.event_types == {"text": 2}


def test_parse_usage_sums_multiple_step_finish() -> None:
    parsed = parse_jsonl(
        _jsonl(
            {
                "type": "step_finish",
                "sessionID": "s",
                "part": {
                    "tokens": {
                        "input": 10,
                        "output": 5,
                        "reasoning": 2,
                        "cache": {"read": 3, "write": 4},
                    },
                    "cost": 0.01,
                },
            },
            {
                "type": "step_finish",
                "sessionID": "s",
                "part": {
                    "tokens": {
                        "input": 1,
                        "output": 2,
                        "reasoning": 3,
                        "cache": {"read": 5, "write": 6},
                    },
                    "cost": 0.02,
                },
            },
        )
    )
    usage = parsed.usage
    assert usage.input_tokens == 11
    assert usage.output_tokens == 7
    assert usage.reasoning_tokens == 5
    assert usage.cache_read_tokens == 8
    assert usage.cache_write_tokens == 10
    assert abs(usage.cost_usd - 0.03) < 1e-9
    assert usage.calls == 0  # caller owns process counting


def test_parse_error_event() -> None:
    with_message = parse_jsonl(
        _jsonl(
            {
                "type": "error",
                "sessionID": "s",
                "error": {"name": "ProviderError", "data": {"message": "boom"}},
            }
        )
    )
    assert with_message.errors == ["boom"]

    with_name = parse_jsonl(
        _jsonl({"type": "error", "sessionID": "s", "error": {"name": "BoomError"}})
    )
    assert with_name.errors == ["BoomError"]


def test_parse_tolerates_garbage_lines() -> None:
    text = "\n".join(
        [
            "this is not json",
            json.dumps({"type": "text", "sessionID": "ses_x", "part": {"text": "hi"}}),
            "   ",
            "{definitely not json",
            json.dumps({"type": "text", "part": {"text": " there"}}),
        ]
    ) + "\n"
    parsed = parse_jsonl(text)
    assert parsed.session_id == "ses_x"
    assert parsed.text == "hi there"
    assert parsed.line_count == 4  # whitespace-only line skipped


def test_looks_like_session_lost() -> None:
    assert looks_like_session_lost(["session not found"], "")
    assert looks_like_session_lost([], "error: unknown session id")
    assert not looks_like_session_lost(["some other error"], "")
    assert not looks_like_session_lost([], "model overloaded")


# ---------------------------------------------------------------------------
# ask() retry / repair / rebuild semantics
# ---------------------------------------------------------------------------

def test_timeout_retry_once(tmp_path: Path) -> None:
    req = _make_req(tmp_path)

    def script(index: int, argv: list[str], cwd: Path, raw_path: Path) -> TransportResult:
        if index == 0:
            raw_path.write_text("", encoding="utf-8")
            return _timed_out()
        raw_path.write_text(
            _jsonl({"type": "text", "sessionID": "s", "part": {"text": "ok"}}),
            encoding="utf-8",
        )
        _write_response(req.response_path, _valid_blind())
        return _ok()

    transport = FakeTransport(script)
    result = asyncio.run(_make_debater(req, transport).ask(req))

    assert result.ok is True
    assert len(transport.calls) == 2
    assert result.usage.calls == 2

    # A second timeout in the same ask aborts without further calls.
    req2 = _make_req(tmp_path / "second")
    transport2 = FakeTransport(lambda i, a, c, r: _timed_out())
    result2 = asyncio.run(_make_debater(req2, transport2).ask(req2))
    assert result2.ok is False
    assert result2.response is None
    assert result2.error is not None
    assert len(transport2.calls) == 2


def test_repair_loop_max_two(tmp_path: Path) -> None:
    req = _make_req(tmp_path)

    def invalid_then_valid(
        index: int, argv: list[str], cwd: Path, raw_path: Path
    ) -> TransportResult:
        raw_path.write_text(
            _jsonl({"type": "text", "part": {"text": "gen"}}), encoding="utf-8"
        )
        if index == 0:
            req.response_path.write_text("{not valid json", encoding="utf-8")
        else:
            _write_response(req.response_path, _valid_blind())
        return _ok()

    transport = FakeTransport(invalid_then_valid)
    result = asyncio.run(_make_debater(req, transport).ask(req))

    assert result.ok is True
    assert result.response is not None
    assert len(transport.calls) == 2
    assert result.usage.calls == 2

    # Every call invalid -> 1 initial + max_repair_retries (2) calls, then fail.
    req_always = _make_req(tmp_path / "always")

    def always_invalid(
        index: int, argv: list[str], cwd: Path, raw_path: Path
    ) -> TransportResult:
        raw_path.write_text("", encoding="utf-8")
        req_always.response_path.write_text("{still not json", encoding="utf-8")
        return _ok()

    transport_always = FakeTransport(always_invalid)
    result_always = asyncio.run(_make_debater(req_always, transport_always).ask(req_always))

    assert result_always.ok is False
    assert result_always.response is None
    assert result_always.error is not None
    assert len(transport_always.calls) == 3


def test_stale_response_deleted(tmp_path: Path) -> None:
    req = _make_req(tmp_path)
    req.response_path.write_text('{"stale": true}', encoding="utf-8")

    def script(index: int, argv: list[str], cwd: Path, raw_path: Path) -> TransportResult:
        assert not req.response_path.exists(), "stale response survived into the call"
        raw_path.write_text("", encoding="utf-8")
        _write_response(req.response_path, _valid_blind())
        return _ok()

    result = asyncio.run(_make_debater(req, FakeTransport(script)).ask(req))

    assert result.ok is True
    written = json.loads(req.response_path.read_text(encoding="utf-8"))
    assert written.get("stale") is None
    assert written["round"] == "blind"


def test_session_lost_triggers_rebuild(tmp_path: Path) -> None:
    req = _make_req(tmp_path)

    def script(index: int, argv: list[str], cwd: Path, raw_path: Path) -> TransportResult:
        if index == 0:
            assert "--session" in argv and argv[argv.index("--session") + 1] == "ses_old"
            error_stream = _jsonl(
                {
                    "type": "error",
                    "sessionID": "ses_old",
                    "error": {"data": {"message": "session not found"}},
                }
            )
            raw_path.write_text(error_stream, encoding="utf-8")
            return _ok(stdout=error_stream, exit_code=1)
        assert "--session" not in argv, "rebuild call must not resume the lost session"
        raw_path.write_text("", encoding="utf-8")
        _write_response(req.response_path, _valid_blind())
        return _ok()

    transport = FakeTransport(script)
    result = asyncio.run(
        _make_debater(req, transport, session_id="ses_old").ask(req)
    )

    assert result.ok is True
    assert result.session_rebuilt is True
    assert len(transport.calls) == 2
    assert "--session" in transport.calls[0]
    assert "--session" not in transport.calls[1]


# ---------------------------------------------------------------------------
# SubprocessTransport: raw-file redirect (no pipe, no 64 KiB line cap)
# ---------------------------------------------------------------------------

def test_subprocess_transport_large_line(tmp_path: Path) -> None:
    """A single >200 KB event line must not kill the drain / hang the transport."""
    payload = "x" * 200000
    argv = [
        sys.executable,
        "-c",
        "print('{\"type\":\"text\",\"part\":{\"text\":\"' + 'x'*200000 + '\"}}')",
    ]
    raw_path = tmp_path / "raw_large.jsonl"

    start = time.monotonic()
    result = asyncio.run(SubprocessTransport().run(argv, tmp_path, 20, raw_path))
    elapsed = time.monotonic() - start

    assert result.timed_out is False
    assert result.exit_code == 0
    assert elapsed < 15
    assert len(result.stdout) > 200000
    assert payload in result.stdout
    raw_text = raw_path.read_text(encoding="utf-8")
    assert raw_text == result.stdout
    assert parse_jsonl(raw_text).text == payload
    assert not list(tmp_path.glob(f".{raw_path.name}.*"))


def test_subprocess_transport_orphan_holding_stdout_does_not_hang(
    tmp_path: Path,
) -> None:
    """A grandchild inheriting the stdout fd must not stall the transport."""
    code = (
        "import subprocess,sys; "
        "print('{\"type\":\"step_start\"}'); "
        "sys.stdout.flush(); "
        "subprocess.Popen([sys.executable,'-c','import time; time.sleep(2)'])"
    )
    argv = [sys.executable, "-c", code]
    raw_path = tmp_path / "raw_orphan.jsonl"

    start = time.monotonic()
    result = asyncio.run(SubprocessTransport().run(argv, tmp_path, 20, raw_path))
    elapsed = time.monotonic() - start

    assert result.timed_out is False
    assert elapsed < 5
    assert "step_start" in result.stdout
    assert not list(tmp_path.glob(f".{raw_path.name}.*"))
