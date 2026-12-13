"""Unit tests for the mechanical gates (contract section 16 names)."""

from __future__ import annotations

from conftest import make_claim, make_ledger, make_position

from debate_arena.gates import (
    GateResult,
    check_what_would_change,
    evaluate_gate,
    open_claim_ids_for,
    repair_instruction,
    standing_rebuttals_for,
)
from debate_arena.models import (
    AgentResponse,
    ClaimOp,
    GateDeclaration,
    Position,
    PositionChange,
    Rebuttal,
    RebuttalResponse,
    ReviewDraft,
    RoundSpec,
)

VALID_WWCM_EN = (
    "If a controlled experiment produces data that contradicts the prediction, "
    "I will revise my position."
)
VALID_WWCM_ZH = "如果是量子随机性导致的，那么反例将改变我的立场。"


# ---------------------------------------------------------------------------
# Local builders (conftest is shared and owned by another wave)
# ---------------------------------------------------------------------------

def make_spec(
    *,
    response_round: str = "cross_exam",
    index: int = 4,
    credence_required: bool = False,
    max_new_claims: int = 2,
) -> RoundSpec:
    return RoundSpec(
        round_key=f"R{index}",
        response_round=response_round,
        index=index,
        credence_required=credence_required,
        max_new_claims=max_new_claims,
    )


def make_gate(
    *,
    unaddressed: list[str] | None = None,
    reviewed_all: bool = True,
    wwcm: str = VALID_WWCM_EN,
    sign_ready: bool = False,
) -> GateDeclaration:
    return GateDeclaration(
        unaddressed_rebuttals=list(unaddressed or []),
        reviewed_all_open_claims=reviewed_all,
        what_would_change_my_mind=wwcm,
        sign_ready=sign_ready,
    )


def make_response(
    *,
    agent: str = "A",
    response_round: str = "cross_exam",
    reviews: list[ReviewDraft] | None = None,
    rebuttal_responses: list[RebuttalResponse] | None = None,
    gate: GateDeclaration | None = None,
    position: Position | None = None,
    position_change: PositionChange | None = None,
    claim_ops: list[ClaimOp] | None = None,
    chair_note_response: str | None = None,
) -> AgentResponse:
    return AgentResponse(
        agent=agent,
        round=response_round,
        reviews=list(reviews or []),
        rebuttal_responses=list(rebuttal_responses or []),
        gate=gate,
        position=position,
        position_change=position_change,
        claim_ops=list(claim_ops or []),
        chair_note_response=chair_note_response,
    )


def answered(rebuttal_id: str = "r001") -> RebuttalResponse:
    return RebuttalResponse(
        rebuttal_id=rebuttal_id,
        response="The counterexample does not apply, as shown by the new data.",
    )


# ---------------------------------------------------------------------------
# Gate evaluation
# ---------------------------------------------------------------------------

def test_gate_clean_pass() -> None:
    ledger = make_ledger(
        claims=[
            make_claim("c001", "B", text="a peer claim"),
            make_claim("c002", "A", text="my own claim", confidence=0.6),
        ]
    )

    resp = make_response(
        reviews=[ReviewDraft(claim_id="c001", verdict="accept", reason="sound")],
        gate=make_gate(),
    )
    result = evaluate_gate("A", ledger, resp, make_spec())

    assert result.passed is True
    assert result.failures == []
    assert result.details == {}


def test_gate_fails_standing_rebuttal() -> None:
    own = make_claim(
        "c001",
        "A",
        status="open",
        rebuttals=[
            Rebuttal(
                id="r001",
                claim_id="c001",
                author="B",
                reason="a concrete counterexample",
            )
        ],
    )
    ledger = make_ledger(claims=[own])

    assert open_claim_ids_for(ledger, "A") == set()
    assert [item.id for item in standing_rebuttals_for(ledger, "A")] == ["r001"]

    unanswered = evaluate_gate("A", ledger, make_response(gate=make_gate()), make_spec())
    assert unanswered.passed is False
    assert "standing_rebuttals" in unanswered.failures
    assert unanswered.details["standing_ids"] == ["r001"]

    covered = make_response(
        rebuttal_responses=[answered("r001")],
        gate=make_gate(),
    )
    assert evaluate_gate("A", ledger, covered, make_spec()).passed is True

    # A self-declared unaddressed rebuttal fails the gate even when the
    # response mechanically covers it.
    declared = make_response(
        rebuttal_responses=[answered("r001")],
        gate=make_gate(unaddressed=["r001"]),
    )
    declared_result = evaluate_gate("A", ledger, declared, make_spec())
    assert "standing_rebuttals" in declared_result.failures
    assert declared_result.details["standing_ids"] == ["r001"]


def test_gate_fails_unreviewed_open_claim() -> None:
    ledger = make_ledger(
        claims=[make_claim("c001", "B"), make_claim("c002", "C", status="contested")]
    )
    assert open_claim_ids_for(ledger, "A") == {"c001", "c002"}

    partial = make_response(
        reviews=[ReviewDraft(claim_id="c001", verdict="accept", reason="sound")],
        gate=make_gate(),
    )
    result = evaluate_gate("A", ledger, partial, make_spec())
    assert result.passed is False
    assert "review_coverage" in result.failures
    assert result.details["uncovered_ids"] == ["c002"]

    # Full coverage still fails when the agent does not declare it.
    undeclared = make_response(
        reviews=[
            ReviewDraft(claim_id="c001", verdict="accept", reason="sound"),
            ReviewDraft(claim_id="c002", verdict="hold", reason="needs more work"),
        ],
        gate=make_gate(reviewed_all=False),
    )
    undeclared_result = evaluate_gate("A", ledger, undeclared, make_spec())
    assert "review_coverage" in undeclared_result.failures
    assert undeclared_result.details["uncovered_ids"] == []


def test_gate_pass_with_snapshot_coverage() -> None:
    # c002 is created during the round and therefore missing from the
    # pre-round snapshot: the response must not be forced to review it.
    ledger = make_ledger(
        claims=[
            make_claim("c001", "B", created_round=1, updated_round=1),
            make_claim("c002", "B", created_round=4, updated_round=4),
        ]
    )
    resp = make_response(
        reviews=[ReviewDraft(claim_id="c001", verdict="accept", reason="sound")],
        gate=make_gate(),
    )

    snapshot_result = evaluate_gate(
        "A", ledger, resp, make_spec(), target_claim_ids={"c001"}
    )
    assert snapshot_result.passed is True

    # Without the snapshot the post-round ledger demands c002 as well.
    live_result = evaluate_gate("A", ledger, resp, make_spec())
    assert "review_coverage" in live_result.failures
    assert live_result.details["uncovered_ids"] == ["c002"]


def test_credence_required_when_enabled() -> None:
    ledger = make_ledger(claims=[make_claim("c001", "B")])
    spec = make_spec(response_round="final", credence_required=True)

    no_credence = make_response(
        response_round="final",
        position=make_position("my final position", confidence=0.7),
        gate=make_gate(sign_ready=True),
    )
    result = evaluate_gate("A", ledger, no_credence, spec)
    assert result.passed is False
    assert "credence_missing" in result.failures

    with_credence = make_response(
        response_round="final",
        position=make_position("my final position", confidence=0.7, credence=0.62),
        gate=make_gate(sign_ready=True),
    )
    assert evaluate_gate("A", ledger, with_credence, spec).passed is True

    # When credence is disabled, an absent credence is not a failure.
    relaxed = evaluate_gate(
        "A", ledger, no_credence, make_spec(response_round="final")
    )
    assert "credence_missing" not in relaxed.failures


def test_position_change_requires_attribution() -> None:
    own = make_claim(
        "c001",
        "A",
        rebuttals=[
            Rebuttal(
                id="r001",
                claim_id="c001",
                author="B",
                reason="already addressed challenge",
                addressed=True,
            )
        ],
    )
    peer = make_claim("c002", "B")
    ledger = make_ledger(claims=[own, peer])

    def evaluate_with(attribution: list[str]) -> GateResult:
        resp = make_response(
            reviews=[ReviewDraft(claim_id="c002", verdict="accept", reason="sound")],
            gate=make_gate(),
            position_change=PositionChange(
                changed=True, attribution=attribution, explanation="revised"
            ),
        )
        return evaluate_gate("A", ledger, resp, make_spec())

    missing = evaluate_with([])
    assert "position_change_unattributed" in missing.failures
    assert missing.details["attribution"] == []

    unknown = evaluate_with(["c999"])
    assert "position_change_unattributed" in unknown.failures
    assert unknown.details["attribution"] == ["c999"]

    assert evaluate_with(["c002"]).passed is True
    assert evaluate_with(["r001"]).passed is True

    unchanged = make_response(
        reviews=[ReviewDraft(claim_id="c002", verdict="accept", reason="sound")],
        gate=make_gate(),
        position_change=PositionChange(changed=False),
    )
    unchanged_result = evaluate_gate("A", ledger, unchanged, make_spec())
    assert "position_change_unattributed" not in unchanged_result.failures


def test_all_gates_conjunction() -> None:
    own = make_claim(
        "c001",
        "A",
        status="contested",
        rebuttals=[
            Rebuttal(
                id="r001",
                claim_id="c001",
                author="B",
                reason="a standing counterexample",
            )
        ],
    )
    peer = make_claim("c002", "B", status="open")
    ledger = make_ledger(claims=[own, peer])
    before = ledger.model_dump()

    resp = make_response(
        # c002 is left unreviewed and the gate does not claim full coverage.
        reviews=[],
        rebuttal_responses=[],
        gate=make_gate(
            unaddressed=["r001"],
            reviewed_all=False,
            wwcm="I might change my mind at some later point.",
        ),
        position_change=PositionChange(changed=True, attribution=[]),
        claim_ops=[
            ClaimOp(op="add", text="new claim one", confidence=0.5),
            ClaimOp(op="add", text="new claim two", confidence=0.5),
            ClaimOp(op="add", text="new claim three", confidence=0.5),
        ],
        chair_note_response=None,
    )

    result = evaluate_gate(
        "A",
        ledger,
        resp,
        make_spec(credence_required=True, max_new_claims=2),
        chair_note_round=4,
        step_index=4,
    )

    expected = {
        "standing_rebuttals",
        "review_coverage",
        "weak_what_would_change",
        "credence_missing",
        "position_change_unattributed",
        "chair_note_unanswered",
        "too_many_new_claims",
    }
    assert result.passed is False
    assert expected <= set(result.failures)
    assert "steelman_unverified" not in result.failures
    assert result.details["standing_ids"] == ["r001"]
    assert result.details["uncovered_ids"] == ["c002"]
    assert result.details["attribution"] == []
    assert result.details["new_claim_count"] == 3
    assert result.details["max_new_claims"] == 2

    # Gate evaluation is a pure decision: the ledger must not be mutated.
    assert ledger.model_dump() == before

    instruction = repair_instruction(result.failures, result.details, "response_r2.json")
    for code in expected:
        assert code in instruction
    assert "r001" in instruction
    assert "c002" in instruction
    assert instruction.endswith("Rewrite response_r2.json now, full JSON only.")


# ---------------------------------------------------------------------------
# what_would_change_my_mind heuristic
# ---------------------------------------------------------------------------

def test_wwcm_too_short() -> None:
    ok, reason = check_what_would_change("Test data shows it.")
    assert ok is False
    assert "short" in reason.lower()

    # Exactly 20 stripped characters passes when a concrete keyword is present.
    boundary_ok, boundary_reason = check_what_would_change("Test data shows it..")
    assert boundary_ok is True, boundary_reason


def test_wwcm_vacuous() -> None:
    ok, reason = check_what_would_change(
        "If there were a stronger argument, I would change my mind about this."
    )
    assert ok is False
    assert "vacuous" in reason.lower()

    ok_zh, reason_zh = check_what_would_change(
        "如果论证更强，并且能提供全新的视角和证据，那么我会重新考虑自己的立场。"
    )
    assert ok_zh is False
    assert "vacuous" in reason_zh.lower()


def test_wwcm_valid_zh() -> None:
    ok, reason = check_what_would_change(VALID_WWCM_ZH)
    assert ok is True, reason

    # Exact sentence from the task's self-check.
    self_check_ok, _ = check_what_would_change(
        "如果是量子随机性导致的，那么反例将改变我的立场。"
    )
    assert self_check_ok is True


def test_wwcm_valid_en() -> None:
    ok, reason = check_what_would_change(
        "If a peer produces a counterexample that the theory cannot explain, "
        "I will revise my position."
    )
    assert ok is True, reason


# ---------------------------------------------------------------------------
# Rebuttal reasons (B6) and semantic op validation (B10)
# ---------------------------------------------------------------------------

def test_gate_rejects_empty_rebuttal_reason() -> None:
    ledger = make_ledger(
        claims=[make_claim("c001", "B"), make_claim("c002", "C")]
    )
    resp = make_response(
        reviews=[
            ReviewDraft(claim_id="c001", verdict="rebut", reason=""),
            ReviewDraft(claim_id="c002", verdict="rebut", reason="   "),
        ],
        gate=make_gate(),
    )

    result = evaluate_gate("A", ledger, resp, make_spec())

    assert result.passed is False
    assert "rebuttal_reason_missing" in result.failures
    assert result.details["claim_ids"] == ["c001", "c002"]


def test_gate_accepts_nonempty_rebuttal_reason() -> None:
    ledger = make_ledger(claims=[make_claim("c001", "B")])
    resp = make_response(
        reviews=[
            ReviewDraft(
                claim_id="c001",
                verdict="rebut",
                reason="The counterexample directly contradicts premise two.",
            )
        ],
        gate=make_gate(),
    )

    result = evaluate_gate("A", ledger, resp, make_spec())

    assert result.passed is True
    assert result.details == {}


def test_gate_rejects_invalid_claim_ops() -> None:
    ledger = make_ledger(
        claims=[make_claim("c001", "A"), make_claim("c002", "B")]
    )
    resp = make_response(
        agent="B",
        reviews=[ReviewDraft(claim_id="c001", verdict="accept", reason="sound")],
        gate=make_gate(),
        claim_ops=[
            ClaimOp(op="revise", claim_id="c001", text="foreign rewrite"),
            ClaimOp(op="revise", claim_id="c999", text="unknown target"),
            ClaimOp(op="add"),
        ],
    )

    result = evaluate_gate("B", ledger, resp, make_spec())

    assert result.passed is False
    assert "invalid_claim_ops" in result.failures
    problems = result.details["ops"]
    assert len(problems) == 3
    assert any("c001" in item and "not authored" in item for item in problems)
    assert any("c999" in item and "unknown" in item for item in problems)
    assert any(item.startswith("add:") for item in problems)


def test_gate_accepts_valid_claim_ops() -> None:
    ledger = make_ledger(
        claims=[make_claim("c001", "A"), make_claim("c002", "A")]
    )
    resp = make_response(
        claim_ops=[
            ClaimOp(op="revise", claim_id="c001", text="a revised claim"),
            ClaimOp(op="withdraw", claim_id="c002"),
            ClaimOp(op="add", text="a brand new claim", confidence=0.4),
        ],
        gate=make_gate(),
    )

    result = evaluate_gate("A", ledger, resp, make_spec())

    assert result.passed is True
    assert result.details == {}


def test_gate_rejects_foreign_rebuttal_response() -> None:
    ledger = make_ledger(
        claims=[
            make_claim(
                "c001",
                "A",
                rebuttals=[
                    Rebuttal(
                        id="r001",
                        claim_id="c001",
                        author="B",
                        reason="a concrete counterexample",
                    )
                ],
            ),
            make_claim(
                "c002",
                "B",
                rebuttals=[
                    Rebuttal(
                        id="r002",
                        claim_id="c002",
                        author="C",
                        reason="another counterexample",
                    )
                ],
            ),
        ]
    )
    resp = make_response(
        agent="B",
        reviews=[ReviewDraft(claim_id="c001", verdict="accept", reason="sound")],
        rebuttal_responses=[
            answered("r001"),
            answered("r999"),
            RebuttalResponse(rebuttal_id="r002", response="   "),
        ],
        gate=make_gate(),
    )

    result = evaluate_gate("B", ledger, resp, make_spec())

    assert result.passed is False
    assert "standing_rebuttals" not in result.failures
    assert "invalid_rebuttal_responses" in result.failures
    assert result.details["rebuttal_ids"] == ["r001", "r999", "r002"]


def test_gate_accepts_valid_rebuttal_response() -> None:
    ledger = make_ledger(
        claims=[
            make_claim(
                "c001",
                "A",
                rebuttals=[
                    Rebuttal(
                        id="r001",
                        claim_id="c001",
                        author="B",
                        reason="a concrete counterexample",
                    )
                ],
            )
        ]
    )

    answered_resp = make_response(
        rebuttal_responses=[answered("r001")],
        gate=make_gate(),
    )
    answered_result = evaluate_gate("A", ledger, answered_resp, make_spec())
    assert answered_result.passed is True
    assert answered_result.details == {}

    conceded_resp = make_response(
        rebuttal_responses=[
            RebuttalResponse(rebuttal_id="r001", response="", concede=True)
        ],
        gate=make_gate(),
    )
    conceded_result = evaluate_gate("A", ledger, conceded_resp, make_spec())
    assert conceded_result.passed is True
    assert "invalid_rebuttal_responses" not in conceded_result.failures
