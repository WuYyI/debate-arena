"""Unit tests for the frozen ledger state machine (contract section 16)."""

from __future__ import annotations

from conftest import AGENTS, make_claim, make_ledger, make_review

from debate_arena.models import (
    ClaimOp,
    Rebuttal,
    RebuttalResponse,
    ReviewDraft,
    RoundHistoryEntry,
    apply_claim_ops,
    apply_rebuttal_responses,
    apply_reviews,
    claim_by_id,
    compute_ledger_hash,
    next_claim_id,
    rebuttal_by_id,
    transition_claim_states,
)


def test_new_claim_open() -> None:
    ledger = make_ledger()

    # Exercise coercions too: uppercase op literal + numeric-string confidence.
    errors = apply_claim_ops(
        ledger,
        "A",
        [ClaimOp(op="ADD", text="first claim", confidence="0.5")],
        round_index=1,
        max_new=2,
    )

    assert errors == []
    assert len(ledger.claims) == 1
    claim = ledger.claims[0]
    assert claim.id == "c001"
    assert claim.author == "A"
    assert claim.text == "first claim"
    assert claim.status == "open"
    assert claim.created_round == 1
    assert claim.updated_round == 1
    assert claim.confidence == 0.5


def test_all_accept_makes_accepted() -> None:
    claim = make_claim("c001", "A")
    ledger = make_ledger(claims=[claim])

    apply_reviews(ledger, "B", [ReviewDraft(claim_id="c001", verdict="accept")], 2)
    apply_reviews(ledger, "C", [ReviewDraft(claim_id="c001", verdict="accept")], 2)
    transition_claim_states(ledger, 2, list(AGENTS))

    assert claim.status == "accepted"
    assert claim.contested_since_round is None


def test_hold_blocks_accepted() -> None:
    claim = make_claim("c001", "A")
    ledger = make_ledger(claims=[claim])

    apply_reviews(ledger, "B", [ReviewDraft(claim_id="c001", verdict="accept")], 2)
    apply_reviews(ledger, "C", [ReviewDraft(claim_id="c001", verdict="hold")], 2)
    transition_claim_states(ledger, 2, list(AGENTS))

    assert claim.status == "open"
    assert claim.status != "accepted"


def test_rebut_contests() -> None:
    claim = make_claim("c001", "A")
    ledger = make_ledger(claims=[claim])

    # Uppercase verdict + string evidence must coerce.
    created = apply_reviews(
        ledger,
        "B",
        [
            ReviewDraft(
                claim_id="c001",
                verdict="REBUT",
                reason="a concrete counterexample",
                evidence="counterexample",
            )
        ],
        2,
    )

    assert len(created) == 1
    assert created[0].id == "r001"
    assert created[0].evidence == ["counterexample"]

    transition_claim_states(ledger, 2, list(AGENTS))

    assert claim.status == "contested"
    assert claim.contested_since_round == 2


def test_unanswered_rebuttal_withdraws() -> None:
    claim = make_claim("c001", "A")
    ledger = make_ledger(claims=[claim])

    # Rebuttal created in round 2 (cross exam 1).
    apply_reviews(
        ledger,
        "B",
        [ReviewDraft(claim_id="c001", verdict="rebut", reason="counterexample")],
        2,
    )

    # Author never answers; by end of round 3 the rebuttal is overdue.
    transition_claim_states(ledger, 3, list(AGENTS))

    assert claim.status == "withdrawn"


def test_concede_withdraws() -> None:
    claim = make_claim("c001", "A")
    ledger = make_ledger(claims=[claim])

    apply_reviews(
        ledger,
        "B",
        [ReviewDraft(claim_id="c001", verdict="rebut", reason="counterexample")],
        2,
    )

    errors = apply_rebuttal_responses(
        ledger,
        "A",
        [RebuttalResponse(rebuttal_id="r001", response="you are right", concede=True)],
        3,
    )

    assert errors == []
    assert claim.status == "withdrawn"
    rebuttal = rebuttal_by_id(ledger, "r001")
    assert rebuttal is not None
    assert rebuttal.addressed is True
    assert rebuttal.conceded is True
    assert rebuttal.addressed_round == 3


def test_contested_two_rounds_becomes_stuck() -> None:
    claim = make_claim("c001", "A")
    ledger = make_ledger(claims=[claim])

    # End of round 2: B rebuts -> contested, streak starts at 2.
    apply_reviews(
        ledger,
        "B",
        [ReviewDraft(claim_id="c001", verdict="rebut", reason="counterexample")],
        2,
    )
    transition_claim_states(ledger, 2, list(AGENTS))
    assert claim.status == "contested"
    assert claim.contested_since_round == 2

    # Author answers the round-2 rebuttal, but B files a fresh one in round 3.
    old = rebuttal_by_id(ledger, "r001")
    assert old is not None
    old.addressed = True
    old.addressed_round = 3
    apply_reviews(
        ledger,
        "B",
        [ReviewDraft(claim_id="c001", verdict="rebut", reason="still wrong")],
        3,
    )

    # A fresh standing rebuttal exists (not overdue) and the streak has held a
    # full round: round_index >= contested_since_round + 1.
    transition_claim_states(ledger, 3, list(AGENTS))

    assert claim.status == "stuck"


def test_stuck_is_stable_across_rounds() -> None:
    claim = make_claim("c001", "A")
    ledger = make_ledger(claims=[claim])

    apply_reviews(
        ledger,
        "B",
        [ReviewDraft(claim_id="c001", verdict="rebut", reason="counterexample")],
        2,
    )
    transition_claim_states(ledger, 2, list(AGENTS))
    assert claim.status == "contested"

    r001 = rebuttal_by_id(ledger, "r001")
    assert r001 is not None
    r001.addressed = True
    r001.addressed_round = 3
    apply_reviews(
        ledger,
        "B",
        [ReviewDraft(claim_id="c001", verdict="rebut", reason="still wrong")],
        3,
    )
    transition_claim_states(ledger, 3, list(AGENTS))
    assert claim.status == "stuck"
    stuck_updated = claim.updated_round

    # r002 answered, fresh r003 standing: stuck must not flip back to contested.
    r002 = rebuttal_by_id(ledger, "r002")
    assert r002 is not None
    r002.addressed = True
    r002.addressed_round = 4
    apply_reviews(
        ledger,
        "B",
        [ReviewDraft(claim_id="c001", verdict="rebut", reason="third")],
        4,
    )
    transition_claim_states(ledger, 4, list(AGENTS))
    assert claim.status == "stuck"
    assert claim.updated_round == stuck_updated

    # r003 answered and every non-author accepts: stuck is terminal, not accepted.
    r003 = rebuttal_by_id(ledger, "r003")
    assert r003 is not None
    r003.addressed = True
    r003.addressed_round = 5
    apply_reviews(ledger, "B", [ReviewDraft(claim_id="c001", verdict="accept")], 5)
    apply_reviews(ledger, "C", [ReviewDraft(claim_id="c001", verdict="accept")], 5)
    transition_claim_states(ledger, 5, list(AGENTS))
    assert claim.status == "stuck"
    assert claim.updated_round == stuck_updated


def test_status_change_resets_streak() -> None:
    claim = make_claim("c001", "A")
    ledger = make_ledger(claims=[claim])

    # Round 2: contested with a streak start.
    apply_reviews(
        ledger,
        "B",
        [ReviewDraft(claim_id="c001", verdict="rebut", reason="counterexample")],
        2,
    )
    transition_claim_states(ledger, 2, list(AGENTS))
    assert claim.status == "contested"
    assert claim.contested_since_round == 2

    # Author answers the rebuttal; not everyone accepts -> revert to open and
    # clear the streak so a future challenge starts from scratch.
    errors = apply_rebuttal_responses(
        ledger,
        "A",
        [RebuttalResponse(rebuttal_id="r001", response="addressed")],
        3,
    )
    assert errors == []
    transition_claim_states(ledger, 3, list(AGENTS))

    assert claim.status == "open"
    assert claim.contested_since_round is None


def test_claim_ids_opaque_sequential() -> None:
    ledger = make_ledger()

    ids = [next_claim_id(ledger) for _ in range(3)]

    assert ids == ["c001", "c002", "c003"]
    assert ledger.next_claim_num == 4
    for identifier in ids:
        assert identifier.startswith("c")
        for agent in AGENTS:
            assert agent not in identifier


def test_claim_ops_limits() -> None:
    ledger = make_ledger()

    # add is capped at max_new; extras are reported but not applied.
    errors = apply_claim_ops(
        ledger,
        "A",
        [
            ClaimOp(op="add", text="t1", confidence=0.4),
            ClaimOp(op="add", text="t2", confidence=0.5),
            ClaimOp(op="add", text="t3", confidence=0.6),
        ],
        round_index=1,
        max_new=2,
    )
    assert len(ledger.claims) == 2
    assert [claim.id for claim in ledger.claims] == ["c001", "c002"]
    assert errors  # too many adds reported

    claim = claim_by_id(ledger, "c001")
    assert claim is not None
    apply_reviews(ledger, "B", [make_review("B", "c001", "hold")], 1)
    assert len(claim.reviews) == 1

    # revise clears reviews and resets to open.
    errors = apply_claim_ops(
        ledger,
        "A",
        [ClaimOp(op="revise", claim_id="c001", text="revised", confidence=0.9)],
        round_index=2,
        max_new=2,
    )
    assert errors == []
    assert claim.text == "revised"
    assert claim.confidence == 0.9
    assert claim.status == "open"
    assert claim.reviews == []

    # cannot revise someone else's claim.
    errors = apply_claim_ops(
        ledger,
        "B",
        [ClaimOp(op="revise", claim_id="c001", text="hijack")],
        round_index=2,
        max_new=2,
    )
    assert errors
    assert claim.text == "revised"

    # withdraw sets withdrawn.
    errors = apply_claim_ops(
        ledger,
        "A",
        [ClaimOp(op="withdraw", claim_id="c002")],
        round_index=2,
        max_new=2,
    )
    assert errors == []
    withdrawn = claim_by_id(ledger, "c002")
    assert withdrawn is not None
    assert withdrawn.status == "withdrawn"


def test_hash_stable_across_timestamps() -> None:
    ledger = make_ledger(claims=[make_claim("c001", "A", text="stable")])

    first = compute_ledger_hash(ledger)
    ledger.round_history.append(
        RoundHistoryEntry(
            round="R0",
            timestamp="2020-01-01T00:00:00Z",
            summary="first",
            ledger_hash=first,
        )
    )
    second = compute_ledger_hash(ledger)
    ledger.round_history.append(
        RoundHistoryEntry(
            round="R2",
            timestamp="2026-12-13T12:00:00Z",
            summary="later",
            ledger_hash=first,
        )
    )
    third = compute_ledger_hash(ledger)

    assert first == second == third


def test_hash_changes_on_claim_text() -> None:
    claim = make_claim("c001", "A", text="original text")
    ledger = make_ledger(claims=[claim])

    before = compute_ledger_hash(ledger)
    claim.text = "changed text"
    after = compute_ledger_hash(ledger)

    assert before != after


def test_hash_ignores_round_history() -> None:
    ledger = make_ledger(claims=[make_claim("c001", "A", text="stable")])
    base = compute_ledger_hash(ledger)

    ledger.round_history.extend(
        [
            RoundHistoryEntry(
                round="R-1",
                timestamp="2021-01-01T00:00:00Z",
                summary="a",
                ledger_hash="deadbeef",
            ),
            RoundHistoryEntry(
                round="R1a",
                timestamp="2022-02-02T00:00:00Z",
                summary="b",
                ledger_hash="cafebabe",
            ),
        ]
    )

    assert compute_ledger_hash(ledger) == base
