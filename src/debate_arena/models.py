"""Pydantic data models and pure ledger state-machine for debate-arena.

This module is a leaf in the import DAG: it imports nothing internal. Every
public name here is frozen by the interface contract; do not redesign.
"""

from __future__ import annotations

import hashlib
import json
import types
from typing import Any, Literal, Union, get_args, get_origin

from pydantic import BaseModel, ConfigDict, Field, field_validator

# ---------------------------------------------------------------------------
# Literal aliases (frozen)
# ---------------------------------------------------------------------------

ClaimStatus = Literal["open", "accepted", "contested", "withdrawn", "stuck"]
Verdict = Literal["accept", "rebut", "hold"]
Rating = Literal["endorse", "acceptable", "reject"]
CruxType = Literal["definition", "value", "empirical", "logical"]
RunStatus = Literal["in_progress", "settled", "deadlocked", "aborted"]
ClaimOpType = Literal["revise", "withdraw", "add"]
ResponseRound = Literal[
    "framing", "blind", "steelman", "steelman_review", "cross_exam", "final", "endorse"
]

# Identifier-style fields get whitespace-stripped but never lowercased (agent
# letters such as "A"/"B"/"C" are case-sensitive).
_NAME_FIELDS = frozenset(
    {"agent", "reviewer", "author", "target_peer", "about_me_from_peer"}
)

_PEER_LABELS = frozenset({"Peer-1", "Peer-2"})


# ---------------------------------------------------------------------------
# Annotation introspection helpers (drives the generic coercion validators)
# ---------------------------------------------------------------------------

def _unwrap_optional(annotation: Any) -> Any:
    """Strip a single ``T | None`` / ``Optional[T]`` wrapper, if present."""
    origin = get_origin(annotation)
    if origin is Union or origin is types.UnionType:
        non_none = [arg for arg in get_args(annotation) if arg is not type(None)]
        if len(non_none) == 1:
            return non_none[0]
    return annotation


def _is_list_str(annotation: Any) -> bool:
    annotation = _unwrap_optional(annotation)
    if get_origin(annotation) is list:
        args = get_args(annotation)
        return len(args) == 1 and args[0] is str
    return False


def _is_any_list(annotation: Any) -> bool:
    return get_origin(_unwrap_optional(annotation)) is list


def _is_literal(annotation: Any) -> bool:
    return get_origin(_unwrap_optional(annotation)) is Literal


def _is_float(annotation: Any) -> bool:
    return _unwrap_optional(annotation) is float


# ---------------------------------------------------------------------------
# Base model with the contract's coercion + range rules
# ---------------------------------------------------------------------------

class _Base(BaseModel):
    model_config = ConfigDict(extra="ignore")

    @field_validator("*", mode="before")
    @classmethod
    def _coerce_input(cls, value: Any, info: Any) -> Any:
        annotation = cls.model_fields[info.field_name].annotation
        if value is None:
            # None -> [] for any list field; everything else keeps None.
            return [] if _is_any_list(annotation) else None
        if isinstance(value, str):
            if _is_list_str(annotation):
                return [value]
            stripped = value.strip()
            if info.field_name in _NAME_FIELDS:
                return stripped
            if _is_literal(annotation):
                return stripped.lower()
            return value
        return value

    @field_validator("*", mode="after")
    @classmethod
    def _validate_unit_interval(cls, value: Any, info: Any) -> Any:
        annotation = cls.model_fields[info.field_name].annotation
        if value is not None and _is_float(annotation):
            numeric = float(value)
            if not 0.0 <= numeric <= 1.0:
                raise ValueError(
                    f"{info.field_name} must be between 0.0 and 1.0 (got {numeric})"
                )
        return value


# ---------------------------------------------------------------------------
# Ledger data models
# ---------------------------------------------------------------------------

class Review(_Base):
    reviewer: str
    claim_id: str
    verdict: Verdict
    reason: str = ""
    evidence: list[str] = Field(default_factory=list)


class Rebuttal(_Base):
    id: str
    claim_id: str
    author: str
    reason: str
    evidence: list[str] = Field(default_factory=list)
    addressed: bool = False
    conceded: bool = False
    created_round: int = 0
    addressed_round: int | None = None


class Claim(_Base):
    id: str
    author: str
    text: str
    confidence: float
    status: ClaimStatus = "open"
    created_round: int
    updated_round: int
    reviews: list[Review] = Field(default_factory=list)
    rebuttals: list[Rebuttal] = Field(default_factory=list)
    contested_since_round: int | None = None
    steelman_disputed: bool = False


class Position(_Base):
    statement: str
    premises: list[str] = Field(default_factory=list)
    confidence: float
    credence: float | None = None
    bottom_line: str = ""


class Definition(_Base):
    term: str
    definition: str


class FramingInterpretation(_Base):
    id: str
    text: str
    proposed_by_agent: str


class FramingDefinition(_Base):
    id: str
    term: str
    definition: str
    proposed_by_agent: str


class Framing(_Base):
    question: str
    interpretations: list[FramingInterpretation] = Field(default_factory=list)
    definitions: list[FramingDefinition] = Field(default_factory=list)
    scope_notes: list[str] = Field(default_factory=list)
    sub_questions: list[str] = Field(default_factory=list)
    credence_enabled: bool = False


class Crux(_Base):
    id: str
    type: CruxType
    description: str
    side_claims: list[str] = Field(default_factory=list)


class ChairNote(_Base):
    id: str
    round: int
    text: str


class RoundHistoryEntry(_Base):
    round: str
    timestamp: str
    summary: str
    ledger_hash: str


class Ledger(_Base):
    topic: str
    language: str
    credence_enabled: bool
    framing: Framing
    claims: list[Claim] = Field(default_factory=list)
    positions: dict[str, Position] = Field(default_factory=dict)
    cruxes: list[Crux] = Field(default_factory=list)
    round_history: list[RoundHistoryEntry] = Field(default_factory=list)
    chair_notes: list[ChairNote] = Field(default_factory=list)
    status: RunStatus = "in_progress"
    next_claim_num: int = 1
    next_rebuttal_num: int = 1
    next_crux_num: int = 1


# ---------------------------------------------------------------------------
# AgentResponse superset (all optional; per-round structural validation)
# ---------------------------------------------------------------------------

class ClaimDraft(_Base):
    text: str
    confidence: float
    evidence: list[str] = Field(default_factory=list)


class ReviewDraft(_Base):
    claim_id: str
    verdict: Verdict
    reason: str = ""
    evidence: list[str] = Field(default_factory=list)


class ClaimOp(_Base):
    op: ClaimOpType
    claim_id: str | None = None
    text: str | None = None
    confidence: float | None = None
    reason: str = ""


class RebuttalResponse(_Base):
    rebuttal_id: str
    response: str
    concede: bool = False


class PositionChange(_Base):
    changed: bool
    attribution: list[str] = Field(default_factory=list)
    explanation: str = ""


class CruxNote(_Base):
    type: CruxType
    text: str
    side_claims: list[str] = Field(default_factory=list)


class SteelmanDraft(_Base):
    target_peer: str
    restatement: str
    strongest_remaining_objection: str


class SteelmanReviewDraft(_Base):
    about_me_from_peer: str
    accurate: bool
    missing: str = ""
    correction: str = ""


class EndorsementDraft(_Base):
    statement_id: str
    rating: Rating
    reason: str = ""


class GateDeclaration(_Base):
    unaddressed_rebuttals: list[str] = Field(default_factory=list)
    reviewed_all_open_claims: bool = False
    what_would_change_my_mind: str = ""
    sign_ready: bool = False


class FramingDraft(_Base):
    interpretations: list[str]
    definitions: list[Definition]
    scope_notes: list[str] = Field(default_factory=list)
    sub_questions: list[str] = Field(default_factory=list)
    credence_applicable: bool


class AgentResponse(_Base):
    agent: str
    round: ResponseRound
    framing: FramingDraft | None = None
    position: Position | None = None
    claims: list[ClaimDraft] = Field(default_factory=list)
    reviews: list[ReviewDraft] = Field(default_factory=list)
    claim_ops: list[ClaimOp] = Field(default_factory=list)
    rebuttal_responses: list[RebuttalResponse] = Field(default_factory=list)
    position_change: PositionChange | None = None
    crux_notes: list[CruxNote] = Field(default_factory=list)
    steelman: list[SteelmanDraft] = Field(default_factory=list)
    steelman_review: list[SteelmanReviewDraft] = Field(default_factory=list)
    endorsements: list[EndorsementDraft] = Field(default_factory=list)
    gate: GateDeclaration | None = None
    chair_note_response: str | None = None
    interpretation_used: str | None = None
    notes: str = ""


# ---------------------------------------------------------------------------
# RoundSpec + structural validation
# ---------------------------------------------------------------------------

class RoundSpec(_Base):
    round_key: str
    response_round: ResponseRound
    index: int
    credence_required: bool = False
    max_initial_claims: int = 8
    max_new_claims: int = 2


def validate_round_requirements(resp: AgentResponse, spec: RoundSpec) -> list[str]:
    """Return [] if structurally valid, else human-readable English errors.

    Structural only: this never inspects ledger state.
    """
    errors: list[str] = []

    if resp.round != spec.response_round:
        errors.append(
            f"response round '{resp.round}' does not match expected "
            f"'{spec.response_round}'"
        )

    round_ = spec.response_round

    if round_ == "framing":
        if resp.framing is None:
            errors.append("framing response must include a 'framing' object")
        else:
            count = len(resp.framing.interpretations)
            if not 2 <= count <= 3:
                errors.append(
                    f"framing must provide 2-3 interpretations (got {count})"
                )
            if not resp.framing.definitions:
                errors.append("framing must include at least one definition")

    elif round_ == "blind":
        if resp.position is None:
            errors.append("blind response must include a 'position'")
        count = len(resp.claims)
        if count < 3:
            errors.append(
                f"blind response must include 3-{spec.max_initial_claims} "
                f"claims (got {count})"
            )
        elif count > spec.max_initial_claims:
            errors.append(
                f"blind response must include 3-{spec.max_initial_claims} "
                f"claims (got {count})"
            )
        for i, claim in enumerate(resp.claims, start=1):
            if not claim.text.strip():
                errors.append(f"claim #{i} text must be non-empty")
        if resp.gate is None:
            errors.append("blind response must include a 'gate' declaration")
        elif not resp.gate.what_would_change_my_mind.strip():
            errors.append(
                "blind response gate must include a non-empty "
                "what_would_change_my_mind"
            )
        if not (resp.interpretation_used or "").strip():
            errors.append(
                "blind response must declare a non-empty interpretation_used"
            )

    elif round_ == "steelman":
        if len(resp.steelman) != 2:
            errors.append(
                f"steelman response must include exactly 2 steelman items "
                f"(got {len(resp.steelman)})"
            )
        for i, item in enumerate(resp.steelman, start=1):
            if item.target_peer not in _PEER_LABELS:
                errors.append(
                    f"steelman item #{i} target_peer must be 'Peer-1' or "
                    f"'Peer-2' (got '{item.target_peer}')"
                )
            if not item.restatement.strip():
                errors.append(f"steelman item #{i} restatement must be non-empty")
            if not item.strongest_remaining_objection.strip():
                errors.append(
                    f"steelman item #{i} strongest_remaining_objection must be "
                    "non-empty"
                )

    elif round_ == "steelman_review":
        if len(resp.steelman_review) != 1:
            errors.append(
                "steelman_review response must include exactly 1 steelman_review "
                f"item (got {len(resp.steelman_review)})"
            )

    elif round_ == "cross_exam":
        if resp.gate is None:
            errors.append("cross_exam response must include a 'gate' declaration")
        add_count = sum(1 for op in resp.claim_ops if op.op == "add")
        if add_count > spec.max_new_claims:
            errors.append(
                f"too many new claims: {add_count} exceeds the per-round limit "
                f"of {spec.max_new_claims}"
            )
        if (
            resp.position_change is not None
            and resp.position_change.changed
            and not resp.position_change.attribution
        ):
            errors.append(
                "position change requires attribution to specific claim or "
                "rebuttal IDs"
            )

    elif round_ == "final":
        if resp.position is None:
            errors.append("final response must include a 'position'")
        elif not resp.position.bottom_line.strip():
            errors.append("final position must include a non-empty bottom_line")
        if resp.gate is None:
            errors.append("final response must include a 'gate' declaration")
        elif resp.gate.sign_ready is not True:
            errors.append("final gate must set sign_ready to true")

    elif round_ == "endorse":
        if len(resp.endorsements) != 3:
            errors.append(
                f"endorse response must include exactly 3 endorsements "
                f"(got {len(resp.endorsements)})"
            )
        statement_ids = [item.statement_id for item in resp.endorsements]
        if sorted(statement_ids) != ["S1", "S2", "S3"]:
            errors.append(
                "endorsements must cover exactly the statement IDs S1, S2, S3"
            )

    else:
        # Unreachable for the frozen ResponseRound Literal; surfaced rather
        # than silently skipped if a future round value is ever added.
        errors.append(f"unsupported response round '{round_}'")

    if spec.credence_required:
        if resp.position is None or resp.position.credence is None:
            errors.append(
                "credence is required for this round but no numeric credence "
                "was provided"
            )

    return errors


# ---------------------------------------------------------------------------
# Ledger lookup + id assignment
# ---------------------------------------------------------------------------

def claim_by_id(ledger: Ledger, cid: str) -> Claim | None:
    for claim in ledger.claims:
        if claim.id == cid:
            return claim
    return None


def rebuttal_by_id(ledger: Ledger, rid: str) -> Rebuttal | None:
    for claim in ledger.claims:
        for rebuttal in claim.rebuttals:
            if rebuttal.id == rid:
                return rebuttal
    return None


def next_claim_id(ledger: Ledger) -> str:
    cid = f"c{ledger.next_claim_num:03d}"
    ledger.next_claim_num += 1
    return cid


def next_rebuttal_id(ledger: Ledger) -> str:
    rid = f"r{ledger.next_rebuttal_num:03d}"
    ledger.next_rebuttal_num += 1
    return rid


def next_crux_id(ledger: Ledger) -> str:
    cid = f"C{ledger.next_crux_num}"
    ledger.next_crux_num += 1
    return cid


# ---------------------------------------------------------------------------
# Ledger mutation functions (pure, in-memory)
# ---------------------------------------------------------------------------

def apply_reviews(
    ledger: Ledger,
    agent: str,
    reviews: list[ReviewDraft],
    round_index: int,
) -> list[Rebuttal]:
    """Record a reviewer's verdicts; create rebuttals for ``rebut`` verdicts.

    Only claims authored by someone other than ``agent`` are affected. The
    latest review by a given reviewer for a claim wins. A new Rebuttal is
    created for each ``rebut`` verdict unless the same author already has an
    unaddressed, unconceded rebuttal on the same claim created this round.
    """
    created: list[Rebuttal] = []
    for draft in reviews:
        claim = claim_by_id(ledger, draft.claim_id)
        if claim is None or claim.author == agent:
            continue

        review = Review(
            reviewer=agent,
            claim_id=draft.claim_id,
            verdict=draft.verdict,
            reason=draft.reason,
            evidence=list(draft.evidence),
        )
        replaced = False
        for idx, existing in enumerate(claim.reviews):
            if existing.reviewer == agent and existing.claim_id == draft.claim_id:
                claim.reviews[idx] = review
                replaced = True
                break
        if not replaced:
            claim.reviews.append(review)

        if draft.verdict == "rebut":
            duplicate = any(
                rebuttal.author == agent
                and rebuttal.claim_id == draft.claim_id
                and not rebuttal.addressed
                and not rebuttal.conceded
                and rebuttal.created_round == round_index
                for rebuttal in claim.rebuttals
            )
            if not duplicate:
                rebuttal = Rebuttal(
                    id=next_rebuttal_id(ledger),
                    claim_id=draft.claim_id,
                    author=agent,
                    reason=draft.reason,
                    evidence=list(draft.evidence),
                    created_round=round_index,
                )
                claim.rebuttals.append(rebuttal)
                created.append(rebuttal)
    return created


def apply_rebuttal_responses(
    ledger: Ledger,
    agent: str,
    responses: list[RebuttalResponse],
    round_index: int,
) -> list[str]:
    """Mark rebuttals on ``agent``'s own claims as addressed (and maybe conceded).

    Returns human-readable error strings for unknown rebuttal ids or rebuttals
    that are not on a claim authored by ``agent``.
    """
    errors: list[str] = []
    for response in responses:
        rebuttal = rebuttal_by_id(ledger, response.rebuttal_id)
        if rebuttal is None:
            errors.append(f"unknown rebuttal id '{response.rebuttal_id}'")
            continue
        claim = claim_by_id(ledger, rebuttal.claim_id)
        if claim is None:
            errors.append(
                f"rebuttal '{response.rebuttal_id}' references unknown claim "
                f"'{rebuttal.claim_id}'"
            )
            continue
        if claim.author != agent:
            errors.append(
                f"rebuttal '{response.rebuttal_id}' is not on a claim authored "
                f"by '{agent}'"
            )
            continue

        rebuttal.addressed = True
        rebuttal.addressed_round = round_index
        if response.concede:
            rebuttal.conceded = True
            claim.status = "withdrawn"
            claim.updated_round = round_index
    return errors


def apply_claim_ops(
    ledger: Ledger,
    agent: str,
    ops: list[ClaimOp],
    round_index: int,
    max_new: int,
) -> list[str]:
    """Apply revise/withdraw/add operations for ``agent``.

    - revise: own claim only; set provided text/confidence, clear reviews, reset
      to ``open``.
    - withdraw: own claim only; set ``withdrawn``.
    - add: create a fresh claim; capped at ``max_new`` per round.

    Returns human-readable error strings.
    """
    errors: list[str] = []
    adds = 0
    for op in ops:
        if op.op == "add":
            if adds >= max_new:
                errors.append(
                    f"too many new claims: at most {max_new} add operations "
                    "per round are allowed"
                )
                continue
            if not op.text or op.confidence is None:
                errors.append(
                    "add operation requires both 'text' and 'confidence'"
                )
                continue
            claim = Claim(
                id=next_claim_id(ledger),
                author=agent,
                text=op.text,
                confidence=op.confidence,
                status="open",
                created_round=round_index,
                updated_round=round_index,
            )
            ledger.claims.append(claim)
            adds += 1

        elif op.op == "revise":
            claim = _owned_claim(ledger, op, agent, errors)
            if claim is None:
                continue
            if op.text is not None:
                claim.text = op.text
            if op.confidence is not None:
                claim.confidence = op.confidence
            claim.reviews.clear()
            claim.status = "open"
            claim.contested_since_round = None
            claim.updated_round = round_index

        elif op.op == "withdraw":
            claim = _owned_claim(ledger, op, agent, errors)
            if claim is None:
                continue
            claim.status = "withdrawn"
            claim.updated_round = round_index

    return errors


def _owned_claim(
    ledger: Ledger,
    op: ClaimOp,
    agent: str,
    errors: list[str],
) -> Claim | None:
    """Resolve an op's target claim, appending an error string on failure."""
    if not op.claim_id:
        errors.append(f"{op.op} operation requires a 'claim_id'")
        return None
    claim = claim_by_id(ledger, op.claim_id)
    if claim is None:
        errors.append(f"unknown claim id '{op.claim_id}'")
        return None
    if claim.author != agent:
        errors.append(
            f"claim '{op.claim_id}' is not authored by '{agent}'"
        )
        return None
    return claim


def apply_position(ledger: Ledger, agent: str, position: Position) -> None:
    ledger.positions[agent] = position


def apply_crux_notes(
    ledger: Ledger,
    agent: str,
    notes: list[CruxNote],
    round_index: int,
) -> None:
    """Dedupe crux notes by casefold-stripped text; merge side claims uniquely."""
    for note in notes:
        key = note.text.strip().casefold()
        if not key:
            continue
        side_claims = [side for side in note.side_claims if side]

        existing: Crux | None = None
        for crux in ledger.cruxes:
            if crux.description.strip().casefold() == key:
                existing = crux
                break

        if existing is not None:
            for side in side_claims:
                if side not in existing.side_claims:
                    existing.side_claims.append(side)
        else:
            ledger.cruxes.append(
                Crux(
                    id=next_crux_id(ledger),
                    type=note.type,
                    description=note.text,
                    side_claims=list(dict.fromkeys(side_claims)),
                )
            )


def transition_claim_states(
    ledger: Ledger,
    round_index: int,
    agents: list[str],
) -> None:
    """Advance each non-withdrawn claim through the frozen state machine.

    Order per claim: overdue-rebuttal withdrawal, then contested/stuck, then
    accepted, then contested->open revert.
    """
    for claim in ledger.claims:
        if claim.status == "withdrawn":
            continue

        standing = [
            rebuttal
            for rebuttal in claim.rebuttals
            if not rebuttal.addressed and not rebuttal.conceded
        ]
        overdue = [
            rebuttal
            for rebuttal in standing
            if rebuttal.created_round < round_index
        ]

        if overdue:
            claim.status = "withdrawn"
            claim.updated_round = round_index
            continue

        # BUILD_PROMPT §3.1: stuck is terminal until an explicit revise reopens it.
        if claim.status == "stuck":
            continue

        if standing:
            if claim.status != "contested":
                claim.status = "contested"
                claim.contested_since_round = round_index
                claim.updated_round = round_index
            elif (
                claim.contested_since_round is not None
                and round_index >= claim.contested_since_round + 1
            ):
                claim.status = "stuck"
                claim.updated_round = round_index
            continue

        required = {agent for agent in agents if agent != claim.author}
        accept_reviewers = {
            review.reviewer
            for review in claim.reviews
            if review.verdict == "accept"
        }
        if required <= accept_reviewers:
            if claim.status != "accepted":
                claim.status = "accepted"
                claim.updated_round = round_index
            claim.contested_since_round = None
        elif claim.status == "contested":
            claim.status = "open"
            claim.contested_since_round = None
            claim.updated_round = round_index


# ---------------------------------------------------------------------------
# Canonical ledger hash
# ---------------------------------------------------------------------------

def _framing_payload(framing: Framing) -> dict[str, Any]:
    return {
        "question": framing.question,
        "interpretations": [
            {"id": item.id, "text": item.text}
            for item in framing.interpretations
        ],
        "definitions": [
            {"id": item.id, "term": item.term, "definition": item.definition}
            for item in framing.definitions
        ],
        "scope_notes": list(framing.scope_notes),
        "sub_questions": list(framing.sub_questions),
    }


def _claim_payload(claim: Claim) -> dict[str, Any]:
    return {
        "id": claim.id,
        "author": claim.author,
        "text": claim.text,
        "confidence": claim.confidence,
        "status": claim.status,
        "reviews": [
            {
                "reviewer": review.reviewer,
                "claim_id": review.claim_id,
                "verdict": review.verdict,
                "reason": review.reason,
                "evidence": list(review.evidence),
            }
            for review in sorted(claim.reviews, key=lambda review: review.reviewer)
        ],
        "rebuttals": [
            {
                "id": rebuttal.id,
                "claim_id": rebuttal.claim_id,
                "author": rebuttal.author,
                "reason": rebuttal.reason,
                "evidence": list(rebuttal.evidence),
                "addressed": rebuttal.addressed,
                "conceded": rebuttal.conceded,
            }
            for rebuttal in sorted(claim.rebuttals, key=lambda rebuttal: rebuttal.id)
        ],
    }


def _position_payload(position: Position) -> dict[str, Any]:
    return {
        "statement": position.statement,
        "premises": list(position.premises),
        "confidence": position.confidence,
        "credence": position.credence,
        "bottom_line": position.bottom_line,
    }


def _crux_payload(crux: Crux) -> dict[str, Any]:
    return {
        "id": crux.id,
        "type": crux.type,
        "description": crux.description,
        "side_claims": list(crux.side_claims),
    }


def compute_ledger_hash(ledger: Ledger) -> str:
    """Return sha256 hex of canonical JSON over the hash-relevant fields.

    Excluded on purpose: timestamps, round_history, chair_notes, next_* counters,
    updated_round, created_round, addressed_round, contested_since_round,
    steelman_disputed.
    """
    payload: dict[str, Any] = {
        "topic": ledger.topic,
        "language": ledger.language,
        "credence_enabled": ledger.credence_enabled,
        "framing": _framing_payload(ledger.framing),
        "claims": [
            _claim_payload(claim)
            for claim in sorted(ledger.claims, key=lambda claim: claim.id)
        ],
        "positions": {
            agent: _position_payload(position)
            for agent, position in ledger.positions.items()
        },
        "cruxes": [
            _crux_payload(crux)
            for crux in sorted(ledger.cruxes, key=lambda crux: crux.id)
        ],
    }
    canonical = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
