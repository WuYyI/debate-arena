"""Offline mock debater and built-in scripts for debate-arena.

Frozen interface (INTERFACES.md §12). ``MockDebater`` mirrors the external
behavior of :class:`~debate_arena.debater.opencode.OpenCodeDebater` without any
network/model call: it writes a script-produced JSON response to
``req.response_path``, emits a small raw JSONL event line, and validates through
:func:`debate_arena.debater.base.read_and_validate`, looping repair attempts up
to ``config.max_repair_retries``. It never fabricates a response: an exhausted
repair loop yields ``ok=False`` with ``response=None`` and the last errors.

Built-in scripts drive the orchestrator's integration scenarios (BUILD_PROMPT
§10): convergence, deadlock, invalid-once (repaired) and invalid-always
(aborted). Every script reads claim IDs, peer labels and statements from the
parsed ``ledger_view`` (assigned by the orchestrator), never hardcoding IDs.

# allow: SIZE_OK — frozen single-module mock contract; this task owns only this
# file, so the mock debater and its four built-in scripts must coexist here.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

from ..accounting import Usage
from ..config import Config
from ..models import RoundSpec
from .base import AgentCallResult, AskRequest, read_and_validate

__all__ = [
    "MockContext",
    "MockScript",
    "FunctionScript",
    "MockDebater",
    "convergent_script",
    "deadlock_script",
    "invalid_once_script",
    "invalid_always_script",
]

# Round key -> response ``round`` (mirrors opencode.py so the mock derives the
# same structural spec without importing the transport module).
_FIXED_ROUNDS: dict[str, str] = {
    "R-1": "framing",
    "R0": "blind",
    "R1a": "steelman",
    "R1b": "steelman_review",
    "R-final": "final",
    "R-endorse": "endorse",
}
_CROSS_RE = re.compile(r"^R(\d+)$")


def _response_round_name(round_key: str) -> str:
    """Map a round key to its ``ResponseRound`` literal value."""
    if round_key in _FIXED_ROUNDS:
        return _FIXED_ROUNDS[round_key]
    match = _CROSS_RE.match(round_key or "")
    if match is not None and int(match.group(1)) >= 2:
        return "cross_exam"
    raise ValueError(f"unknown round key: {round_key!r}")


# ---------------------------------------------------------------------------
# Script abstraction
# ---------------------------------------------------------------------------


@dataclass
class MockContext:
    """Everything a :class:`MockScript` may inspect when rendering a response."""

    call_count: int
    ledger_view: dict
    attempt: int
    repair_errors: list[str]


class MockScript(Protocol):
    """Produces a raw response dict for one attempt (``None`` means "no body")."""

    def render(self, req: AskRequest, ctx: MockContext) -> dict | None: ...


class FunctionScript:
    """Wrap a plain callable as a :class:`MockScript`.

    Accepted callable signatures are ``fn(req, ctx)`` and ``fn(ctx, req)``. The
    orientation is inferred from the parameter names; the canonical internal
    order is ``(req, ctx)``, which is also the fallback for ambiguous names.
    """

    def __init__(self, fn: Callable[..., dict | None]) -> None:
        self._fn = fn
        self._swap = _wants_ctx_first(fn)

    def render(self, req: AskRequest, ctx: MockContext) -> dict | None:
        if self._swap:
            return self._fn(ctx, req)
        return self._fn(req, ctx)


def _wants_ctx_first(fn: Callable[..., Any]) -> bool:
    try:
        names = [
            param.name
            for param in inspect.signature(fn).parameters.values()
            if param.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            )
        ]
    except (TypeError, ValueError):
        return False
    return len(names) >= 2 and names[0] == "ctx" and names[1] == "req"


# ---------------------------------------------------------------------------
# MockDebater
# ---------------------------------------------------------------------------


class MockDebater:
    """Scripted, offline ``Debater`` used by ``--mock`` and integration tests."""

    def __init__(
        self,
        *,
        name: str,
        script: MockScript,
        delay_s: float = 0.0,
        config: Config | None = None,
        spec_factory: Callable[[str], RoundSpec] | None = None,
    ) -> None:
        self.name = name
        self.script = script
        self.delay_s = delay_s
        self.config = config if config is not None else Config()
        self._spec_factory = spec_factory
        # Deterministic fake session, created on the first ``ask`` (mirrors
        # OpenCodeDebater, which learns its session id from the first call).
        self.session_id: str | None = None
        self._call_count = 0

    # -- helpers ------------------------------------------------------------

    def _make_spec(self, round_key: str) -> RoundSpec:
        if self._spec_factory is not None:
            return self._spec_factory(round_key)
        return RoundSpec(
            round_key=round_key,
            response_round=_response_round_name(round_key),  # type: ignore[arg-type]
            index=0,
            credence_required=False,
            max_initial_claims=self.config.claim_limits.initial,
            max_new_claims=self.config.claim_limits.per_round_new,
        )

    @staticmethod
    def _read_ledger_view(path: Path) -> dict:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _write_response(path: Path, payload: dict | None) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        path.write_text(text, encoding="utf-8")

    def _append_raw(self, path: Path | None, payload: dict | None) -> None:
        if path is None:
            return
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        event = {
            "type": "text",
            "sessionID": self.session_id,
            "part": {
                "text": "mock response written"
                if payload is not None
                else "mock response missing"
            },
        }
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")

    # -- public API ---------------------------------------------------------

    async def ask(self, req: AskRequest) -> AgentCallResult:
        started_at = datetime.now(timezone.utc).isoformat()
        started = time.monotonic()

        if self.session_id is None:
            self.session_id = f"ses_mock_{self.name}"

        ledger_view = self._read_ledger_view(req.ledger_view_path)
        spec = self._make_spec(req.round_key)
        total_attempts = 1 + self.config.max_repair_retries

        response = None
        errors: list[str] = []
        repair_errors = list(req.repair_errors)
        calls = 0

        for attempt in range(1, total_attempts + 1):
            if self.delay_s > 0:
                await asyncio.sleep(self.delay_s)
            self._call_count += 1
            calls += 1

            ctx = MockContext(
                call_count=self._call_count,
                ledger_view=ledger_view,
                attempt=attempt,
                repair_errors=list(repair_errors),
            )
            payload = self.script.render(req, ctx)
            self._write_response(req.response_path, payload)
            self._append_raw(req.raw_path, payload)

            response, errors = read_and_validate(req.response_path, spec)
            if response is not None and not errors:
                break
            repair_errors = list(errors)

        duration_s = time.monotonic() - started
        ok = response is not None and not errors
        error: str | None = None
        if not ok:
            detail = "; ".join(errors) or "empty mock response"
            error = f"mock response invalid after {calls} attempt(s): {detail}"

        return AgentCallResult(
            agent=req.agent,
            round_key=req.round_key,
            attempt=req.attempt,
            ok=ok,
            response=response,
            session_id=self.session_id,
            session_rebuilt=False,
            started_at=started_at,
            duration_s=duration_s,
            usage=Usage(calls=calls),
            error=error,
            raw_path=str(req.raw_path) if req.raw_path is not None else None,
        )


# ---------------------------------------------------------------------------
# Shared response builders (gate-friendly for the orchestrator)
# ---------------------------------------------------------------------------

# Passes gates.check_what_would_change: >=20 chars, concrete keyword, not a
# vacuous template phrase.
_WWCM = (
    "If a reproducible experiment or independent evidence produced a concrete "
    "counterexample to my central premise, I would lower my credence and revise "
    "my position."
)


def _position() -> dict:
    return {
        "statement": (
            "Under a careful reading of the central terms, the proposition is "
            "defensible."
        ),
        "premises": [
            "The central term admits a stable, non-question-begging reading.",
            "Practical consequences are relevant to the overall verdict.",
        ],
        "confidence": 0.7,
        "credence": 0.62,
        "bottom_line": (
            "On balance the proposition should be affirmed under the stated "
            "reading."
        ),
    }


def _base_response(
    req: AskRequest,
    round_name: str,
    *,
    reviewed_all: bool = False,
    sign_ready: bool = False,
) -> dict:
    """Common skeleton: agent, round, a stable position, and a gate block."""
    return {
        "agent": req.agent,
        "round": round_name,
        "position": _position(),
        "gate": {
            "unaddressed_rebuttals": [],
            "reviewed_all_open_claims": reviewed_all,
            "what_would_change_my_mind": _WWCM,
            "sign_ready": sign_ready,
        },
        "chair_note_response": "Understood; I will address the chair's note.",
    }


def _framing_payload() -> dict:
    return {
        "interpretations": [
            "Reading one: the proposition concerns a mind-independent fact about "
            "the world.",
            "Reading two: the proposition concerns what we are warranted in "
            "asserting in practice.",
        ],
        "definitions": [
            {
                "term": "central term",
                "definition": (
                    "The operative concept named by the proposition, read "
                    "neutrally."
                ),
            }
        ],
        "scope_notes": [
            "Scope is confined to the two readings above; empirical side issues "
            "are bracketed."
        ],
        "sub_questions": [
            "Which reading is most defensible?",
            "What evidence would decide between them?",
        ],
        "credence_applicable": True,
    }


def _initial_claims() -> list[dict]:
    return [
        {
            "text": (
                "The central term admits a coherent definition that does not beg "
                "the question."
            ),
            "confidence": 0.72,
            "evidence": ["reasoning: conceptual analysis of the central term"],
        },
        {
            "text": (
                "The main objections to the proposition rest on a premise that can "
                "be independently assessed."
            ),
            "confidence": 0.66,
            "evidence": ["reasoning: reconstruction of the leading objection"],
        },
        {
            "text": (
                "Under the stated reading, the practical consequences favor the "
                "proposition."
            ),
            "confidence": 0.61,
            "evidence": ["reasoning: consequence-based assessment"],
        },
    ]


def _peer_claims(ctx: MockContext) -> list[dict]:
    """Every peer-authored claim in the view (never hardcode IDs)."""
    claims = ctx.ledger_view.get("claims") or []
    return [
        claim
        for claim in claims
        if isinstance(claim, dict) and claim.get("id") and claim.get("author") != "You"
    ]


def _steelman_items(ctx: MockContext) -> list[dict]:
    positions = ctx.ledger_view.get("peer_positions") or {}
    items: list[dict] = []
    for label in ("Peer-1", "Peer-2"):
        position = positions.get(label) or {}
        statement = (position.get("statement") or "").strip()
        if not statement:
            statement = (
                "the proposition should be judged on its own merits rather than "
                "by its consequences"
            )
        items.append(
            {
                "target_peer": label,
                "restatement": f"The strongest version of {label}'s position: {statement}",
                "strongest_remaining_objection": (
                    "Even in this strongest form it relies on a premise that is "
                    "asserted rather than argued for."
                ),
            }
        )
    return items


def _steelman_review_items(ctx: MockContext) -> list[dict]:
    payload = ctx.ledger_view.get("steelman_review_payload") or {}
    about = "Peer-1"
    if isinstance(payload, dict):
        for key in ("about_me_from_peer", "from_peer", "peer", "target_peer"):
            value = payload.get(key)
            if value in ("Peer-1", "Peer-2"):
                about = value
                break
    return [
        {
            "about_me_from_peer": about,
            "accurate": True,
            "missing": "",
            "correction": "",
        }
    ]


def _reviews(ctx: MockContext, req: AskRequest, verdict: str) -> list[dict]:
    reviews: list[dict] = []
    for claim in _peer_claims(ctx):
        if verdict == "rebut":
            reason = (
                f"In {req.round_key} (call {ctx.call_count}) this claim overlooks "
                "a concrete counterexample and an unstated premise, so I rebut it."
            )
            evidence = [
                "reasoning: counterexample analysis",
                "reasoning: missing premise",
            ]
        else:
            reason = (
                f"In {req.round_key} this claim is compatible with my own position "
                "and its reasoning is acceptable, so I accept it."
            )
            evidence = ["reasoning: consistency with my accepted premises"]
        reviews.append(
            {
                "claim_id": claim["id"],
                "verdict": verdict,
                "reason": reason,
                "evidence": evidence,
            }
        )
    return reviews


def _rebuttal_responses(ctx: MockContext, req: AskRequest) -> list[dict]:
    responses: list[dict] = []
    for rebuttal in ctx.ledger_view.get("unaddressed_rebuttals_on_you") or []:
        rebuttal_id = rebuttal.get("id") if isinstance(rebuttal, dict) else None
        if not rebuttal_id:
            continue
        responses.append(
            {
                "rebuttal_id": rebuttal_id,
                "response": (
                    f"In {req.round_key} (call {ctx.call_count}) I do not concede: "
                    "the rebuttal misreads my claim, which still stands for the "
                    "reasons given."
                ),
                "concede": False,
            }
        )
    return responses


def _endorsements(ctx: MockContext, rating: str) -> list[dict]:
    statements = ctx.ledger_view.get("statements") or {}
    ids = [sid for sid in ("S1", "S2", "S3") if sid in statements]
    if len(ids) != 3:
        ids = ["S1", "S2", "S3"]
    reason = (
        "This statement rests on premises I do not accept."
        if rating == "reject"
        else "This statement captures the position I can endorse."
    )
    return [
        {"statement_id": sid, "rating": rating, "reason": reason} for sid in ids
    ]


# ---------------------------------------------------------------------------
# Built-in scripts
# ---------------------------------------------------------------------------


def convergent_script() -> MockScript:
    """Every round moves toward agreement: accept all peers, endorse all S#s."""

    def render(req: AskRequest, ctx: MockContext) -> dict | None:
        round_name = _response_round_name(req.round_key)
        resp = _base_response(
            req,
            round_name,
            reviewed_all=round_name == "cross_exam",
            sign_ready=round_name == "final",
        )
        if round_name == "framing":
            resp["framing"] = _framing_payload()
        elif round_name == "blind":
            resp["claims"] = _initial_claims()
            resp["interpretation_used"] = "i001"
        elif round_name == "steelman":
            resp["steelman"] = _steelman_items(ctx)
        elif round_name == "steelman_review":
            resp["steelman_review"] = _steelman_review_items(ctx)
        elif round_name == "cross_exam":
            resp["reviews"] = _reviews(ctx, req, "accept")
            resp["rebuttal_responses"] = _rebuttal_responses(ctx, req)
            resp["position_change"] = {
                "changed": False,
                "attribution": [],
                "explanation": "My position is stable.",
            }
        elif round_name == "final":
            resp["rebuttal_responses"] = _rebuttal_responses(ctx, req)
        elif round_name == "endorse":
            resp["endorsements"] = _endorsements(ctx, "endorse")
            resp["rebuttal_responses"] = _rebuttal_responses(ctx, req)
        return resp

    return FunctionScript(render)


def deadlock_script() -> MockScript:
    """Rebut every peer every round with call-varying reasons; never converge."""

    def render(req: AskRequest, ctx: MockContext) -> dict | None:
        round_name = _response_round_name(req.round_key)
        resp = _base_response(
            req,
            round_name,
            reviewed_all=round_name == "cross_exam",
            sign_ready=round_name == "final",
        )
        if round_name == "framing":
            resp["framing"] = _framing_payload()
        elif round_name == "blind":
            resp["claims"] = _initial_claims()
            resp["interpretation_used"] = "i001"
        elif round_name == "steelman":
            resp["steelman"] = _steelman_items(ctx)
        elif round_name == "steelman_review":
            resp["steelman_review"] = _steelman_review_items(ctx)
        elif round_name == "cross_exam":
            resp["reviews"] = _reviews(ctx, req, "rebut")
            resp["rebuttal_responses"] = _rebuttal_responses(ctx, req)
            resp["position_change"] = {
                "changed": False,
                "attribution": [],
                "explanation": "No change; the disagreement persists.",
            }
            resp["crux_notes"] = [
                {
                    "type": "value",
                    "text": (
                        "Whether practical consequences outweigh the intrinsic "
                        "reading of the central term."
                    ),
                }
            ]
        elif round_name == "final":
            resp["rebuttal_responses"] = _rebuttal_responses(ctx, req)
        elif round_name == "endorse":
            resp["endorsements"] = _endorsements(ctx, "reject")
            resp["rebuttal_responses"] = _rebuttal_responses(ctx, req)
        return resp

    return FunctionScript(render)


_BROKEN: dict = {"broken": True}


def invalid_once_script() -> MockScript:
    """Write invalid JSON on the first attempt; converge on later attempts."""
    convergent = convergent_script()

    def render(req: AskRequest, ctx: MockContext) -> dict | None:
        if ctx.attempt == 1:
            return dict(_BROKEN)
        return convergent.render(req, ctx)

    return FunctionScript(render)


def invalid_always_script() -> MockScript:
    """Write invalid JSON on every attempt so the run must abort."""

    def render(req: AskRequest, ctx: MockContext) -> dict | None:
        return dict(_BROKEN)

    return FunctionScript(render)
