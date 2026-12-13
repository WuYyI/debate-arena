"""Mechanical gate checks for debate-arena (frozen interface, section 6).

``evaluate_gate`` is a pure decision function: it reads a ``Ledger`` and an
``AgentResponse`` and returns a ``GateResult``. It never mutates the ledger; the
orchestrator applies an accepted response only after this check passes.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from pydantic import BaseModel, Field

from debate_arena.models import (
    AgentResponse,
    ClaimOp,
    Ledger,
    Rebuttal,
    RebuttalResponse,
    RoundSpec,
    claim_by_id,
    rebuttal_by_id,
)

# ---------------------------------------------------------------------------
# what_would_change_my_mind heuristic (frozen keyword lists)
# ---------------------------------------------------------------------------

_MIN_WWCM_CHARS = 20

_EN_KEYWORDS: tuple[str, ...] = (
    "if", "when", "unless", "evidence", "data", "experiment", "study",
    "observ", "demonstrat", "proof", "counterexample", "falsif", "predict",
    "measure", "test", "show that",
)

_ZH_KEYWORDS: tuple[str, ...] = (
    "如果", "若", "除非", "证据", "数据", "实验", "研究", "观察", "证明",
    "反例", "可证伪", "预测", "测量", "假如", "若能", "发现", "显示",
)

_VACUOUS_PHRASES: tuple[str, ...] = (
    "if there were a stronger argument",
    "if someone had a better argument",
    "if the argument was stronger",
    "更强的论证", "更有力的论证", "更好的理由", "更强的理由",
    "如果有人说服我", "如果论证更强",
)


class GateResult(BaseModel):
    """Outcome of the mechanical gate check for a single agent response."""

    passed: bool
    failures: list[str] = Field(default_factory=list)
    details: dict[str, Any] = Field(default_factory=dict)


def open_claim_ids_for(ledger: Ledger, agent: str) -> set[str]:
    """IDs of peer claims still requiring review from ``agent``."""
    return {
        claim.id
        for claim in ledger.claims
        if claim.author != agent and claim.status in {"open", "contested"}
    }


def standing_rebuttals_for(ledger: Ledger, agent: str) -> list[Rebuttal]:
    """Unanswered rebuttals on ``agent``'s own non-withdrawn claims."""
    standing: list[Rebuttal] = []
    for claim in ledger.claims:
        if claim.author != agent or claim.status == "withdrawn":
            continue
        standing.extend(
            rebuttal
            for rebuttal in claim.rebuttals
            if not rebuttal.addressed and not rebuttal.conceded
        )
    return standing


def check_what_would_change(text: str) -> tuple[bool, str]:
    """Heuristically decide whether ``text`` names a concrete falsifier.

    Rules: stripped length >= 20 characters, at least one concrete English or
    Chinese keyword, and no vacuous template phrase. Returns ``(ok, reason)``;
    the reason explains a rejection and is ``"ok"`` on success.
    """
    stripped = (text or "").strip()
    if len(stripped) < _MIN_WWCM_CHARS:
        return False, (
            f"too short: {len(stripped)} characters (minimum {_MIN_WWCM_CHARS})"
        )

    folded = stripped.casefold()
    for phrase in _VACUOUS_PHRASES:
        if phrase.casefold() in folded:
            return False, f"vacuous template phrase: {phrase!r}"

    has_keyword = any(keyword in folded for keyword in _EN_KEYWORDS) or any(
        keyword in stripped for keyword in _ZH_KEYWORDS
    )
    if not has_keyword:
        return False, (
            "no concrete condition keyword (expected terms such as 'if', "
            "'evidence', 'experiment', or '如果', '证据', '实验')"
        )

    return True, "ok"


def _claim_op_problems(
    ledger: Ledger, agent: str, ops: list[ClaimOp]
) -> list[str]:
    """Human-readable problems for claim operations the ledger cannot apply."""
    problems: list[str] = []
    for op in ops:
        if op.op == "add":
            if not (op.text or "").strip() or op.confidence is None:
                problems.append("add: requires non-empty 'text' and 'confidence'")
            continue

        if not op.claim_id:
            problems.append(f"{op.op}: missing 'claim_id'")
            continue
        claim = claim_by_id(ledger, op.claim_id)
        if claim is None:
            problems.append(f"{op.op}: unknown claim id '{op.claim_id}'")
            continue
        if claim.author != agent:
            problems.append(
                f"{op.op}: claim '{op.claim_id}' is not authored by '{agent}'"
            )
            continue
        if op.op == "revise" and not (
            (op.text or "").strip() or op.confidence is not None
        ):
            problems.append(
                f"revise: claim '{op.claim_id}' needs non-empty 'text' or "
                "'confidence'"
            )
    return problems


def _invalid_rebuttal_response_ids(
    ledger: Ledger, agent: str, responses: list[RebuttalResponse]
) -> list[str]:
    """IDs of rebuttal responses the ledger cannot apply."""
    invalid: list[str] = []
    for item in responses:
        rebuttal = rebuttal_by_id(ledger, item.rebuttal_id)
        if rebuttal is None:
            invalid.append(item.rebuttal_id)
            continue
        claim = claim_by_id(ledger, rebuttal.claim_id)
        if claim is None or claim.author != agent:
            invalid.append(item.rebuttal_id)
            continue
        if not item.concede and not (item.response or "").strip():
            invalid.append(item.rebuttal_id)
    return invalid


def evaluate_gate(
    agent: str,
    ledger: Ledger,
    resp: AgentResponse,
    spec: RoundSpec,
    target_claim_ids: set[str] | None = None,
    chair_note_round: int | None = None,
    step_index: int | None = None,
) -> GateResult:
    """Evaluate every frozen gate condition for one agent response.

    ``target_claim_ids`` is the pre-round snapshot of peer claims that must be
    reviewed; when omitted, the current ledger is used. ``chair_note_round`` and
    ``step_index`` compare the round a chair note was injected into with the
    current round index.
    """
    failures: list[str] = []
    details: dict[str, Any] = {}
    gate = resp.gate

    # 1. Standing rebuttals on the agent's own claims must be covered by this
    # response (coverage is judged before the orchestrator mutates the ledger).
    standing_ids = {rebuttal.id for rebuttal in standing_rebuttals_for(ledger, agent)}
    covered_ids = {item.rebuttal_id for item in resp.rebuttal_responses}
    uncovered_standing = standing_ids - covered_ids
    declared_unaddressed = set(gate.unaddressed_rebuttals) if gate is not None else set()
    if uncovered_standing or declared_unaddressed:
        failures.append("standing_rebuttals")
        details["standing_ids"] = sorted(uncovered_standing | declared_unaddressed)

    # 2. Review coverage, cross-exam rounds only.
    if spec.response_round == "cross_exam":
        target = (
            set(target_claim_ids)
            if target_claim_ids is not None
            else open_claim_ids_for(ledger, agent)
        )
        reviewed = {review.claim_id for review in resp.reviews}
        uncovered = target - reviewed
        declared_complete = gate is not None and gate.reviewed_all_open_claims is True
        if uncovered or not declared_complete:
            failures.append("review_coverage")
            details["uncovered_ids"] = sorted(uncovered)

    # 3. steelman_unverified is a post-R1 invariant: it never fails.

    # 4. What would change the agent's mind must be concrete.
    wwcm = gate.what_would_change_my_mind if gate is not None else ""
    ok, reason = check_what_would_change(wwcm)
    if not ok:
        failures.append("weak_what_would_change")
        details["wwcm_reason"] = reason

    # 5. Credence when the round requires it.
    if spec.credence_required and (
        resp.position is None or resp.position.credence is None
    ):
        failures.append("credence_missing")

    # 6. Every own non-withdrawn claim must carry a confidence. The model
    # requires a float, so this is defensive against hand-built ledgers.
    missing_confidence = [
        claim.id
        for claim in ledger.claims
        if claim.author == agent
        and claim.status != "withdrawn"
        and claim.confidence is None
    ]
    if missing_confidence:
        failures.append("claim_missing_confidence")
        details["missing_confidence_ids"] = sorted(missing_confidence)

    # 7. A changed position must be attributed to known claims or rebuttals.
    change = resp.position_change
    if change is not None and change.changed:
        known_claims = {claim.id for claim in ledger.claims}
        known_rebuttals = {
            rebuttal.id for claim in ledger.claims for rebuttal in claim.rebuttals
        }
        attribution = list(change.attribution)
        unknown = [
            item
            for item in attribution
            if item not in known_claims and item not in known_rebuttals
        ]
        if not attribution or unknown:
            failures.append("position_change_unattributed")
            details["attribution"] = attribution

    # 8. A chair note injected this round must be answered explicitly.
    if chair_note_round is not None and step_index == chair_note_round:
        if not (resp.chair_note_response or "").strip():
            failures.append("chair_note_unanswered")
            details["chair_note_round"] = chair_note_round

    # 9. Per-round new-claim cap.
    add_count = sum(1 for op in resp.claim_ops if op.op == "add")
    if add_count > spec.max_new_claims:
        failures.append("too_many_new_claims")
        details["new_claim_count"] = add_count
        details["max_new_claims"] = spec.max_new_claims

    # 10. A rebut verdict must carry a concrete reason (BUILD_PROMPT 3.2).
    missing_rebuttal_reason = [
        review.claim_id
        for review in resp.reviews
        if review.verdict == "rebut" and not (review.reason or "").strip()
    ]
    if missing_rebuttal_reason:
        failures.append("rebuttal_reason_missing")
        details["claim_ids"] = missing_rebuttal_reason

    # 11. Malformed claim_ops / rebuttal_responses must not be silently
    # dropped (INTERFACES apply_claim_ops / apply_rebuttal_responses).
    invalid_ops = _claim_op_problems(ledger, agent, resp.claim_ops)
    if invalid_ops:
        failures.append("invalid_claim_ops")
        details["ops"] = invalid_ops
    invalid_responses = _invalid_rebuttal_response_ids(
        ledger, agent, resp.rebuttal_responses
    )
    if invalid_responses:
        failures.append("invalid_rebuttal_responses")
        details["rebuttal_ids"] = invalid_responses

    return GateResult(passed=not failures, failures=failures, details=details)


# ---------------------------------------------------------------------------
# Repair instructions
# ---------------------------------------------------------------------------

_FAILURE_TEMPLATES: dict[str, str] = {
    "standing_rebuttals": (
        "standing_rebuttals: answer or concede the standing rebuttals on your "
        "own claims (unanswered: {standing_ids}); respond via "
        "rebuttal_responses and leave gate.unaddressed_rebuttals empty."
    ),
    "review_coverage": (
        "review_coverage: give every target claim an accept/rebut/hold verdict "
        "with a concrete reason (missing: {uncovered_ids}); set "
        "gate.reviewed_all_open_claims to true."
    ),
    "steelman_unverified": (
        "steelman_unverified: the steelman for this response is not verified; "
        "supply the requested steelman verification."
    ),
    "weak_what_would_change": (
        "weak_what_would_change: gate.what_would_change_my_mind is not a "
        "concrete condition ({wwcm_reason}); name the specific evidence, "
        "experiment, measurement, or counterexample that would change your "
        "mind, at least 20 characters, without a vacuous template."
    ),
    "credence_missing": (
        "credence_missing: provide a numeric position.credence between 0.0 "
        "and 1.0."
    ),
    "claim_missing_confidence": (
        "claim_missing_confidence: every non-withdrawn claim you own needs a "
        "numeric confidence in [0, 1] (missing: {missing_confidence_ids})."
    ),
    "position_change_unattributed": (
        "position_change_unattributed: position_change.changed is true but "
        "attribution is missing or references unknown IDs ({attribution}); "
        "attribute the change to specific claim IDs (c###) or rebuttal IDs "
        "(r###)."
    ),
    "chair_note_unanswered": (
        "chair_note_unanswered: respond explicitly to the chair note in "
        "chair_note_response (chair note round: {chair_note_round})."
    ),
    "too_many_new_claims": (
        "too_many_new_claims: add operations are capped per round "
        "(submitted: {new_claim_count}, allowed: {max_new_claims})."
    ),
    "rebuttal_reason_missing": (
        "rebuttal_reason_missing: every review with verdict 'rebut' needs a "
        "concrete non-empty reason (missing: {claim_ids})."
    ),
    "invalid_claim_ops": (
        "invalid_claim_ops: fix or remove invalid claim operations ({ops})."
    ),
    "invalid_rebuttal_responses": (
        "invalid_rebuttal_responses: respond only to standing rebuttals on "
        "your own claims, with non-empty text unless conceding "
        "({rebuttal_ids})."
    ),
}


def _render_detail(value: Any) -> str:
    if isinstance(value, (list, tuple, set)):
        return ", ".join(str(item) for item in value) or "none"
    return str(value)


def repair_instruction(
    failures: list[str],
    details: dict[str, Any],
    response_name: str,
) -> str:
    """Build an English repair prompt naming every failure with concrete IDs.

    The returned text always ends with
    ``"Rewrite {response_name} now, full JSON only."``.
    """
    context = {
        key: _render_detail(value) for key, value in details.items()
    }
    format_context: defaultdict[str, str] = defaultdict(str, context)

    lines = [
        "Your response failed the mechanical gate checks. Fix every item below "
        "and keep all schema fields valid:"
    ]
    for code in failures:
        template = _FAILURE_TEMPLATES.get(code)
        if template is None:
            lines.append(f"- {code}: fix this mechanical gate failure.")
        else:
            lines.append(f"- {template.format_map(format_context)}")
    lines.append(f"Rewrite {response_name} now, full JSON only.")
    return "\n".join(lines)
