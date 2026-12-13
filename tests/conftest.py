"""Shared, dependency-light builders for the debate-arena test suite.

Intentionally imports only ``debate_arena.models`` (never ``config``), because
``config.py`` is authored in parallel. Later test waves use ``from conftest
import ...`` (pytest inserts the tests/ rootdir onto ``sys.path``).
"""

from __future__ import annotations

from debate_arena.models import (
    Claim,
    Framing,
    FramingDefinition,
    FramingInterpretation,
    Ledger,
    Position,
    Rebuttal,
    Review,
)

AGENTS: tuple[str, str, str] = ("A", "B", "C")


def _next_numeric(ids: list[str], prefix: str, start: int) -> int:
    numbers = [
        int(identifier[len(prefix):])
        for identifier in ids
        if identifier.startswith(prefix) and identifier[len(prefix):].isdigit()
    ]
    return max(numbers) + 1 if numbers else start


def make_framing(
    question: str = "Q?",
    *,
    interpretations: list[str] | None = None,
    definitions: list[tuple[str, str]] | None = None,
    scope_notes: list[str] | None = None,
    sub_questions: list[str] | None = None,
    credence_enabled: bool = False,
) -> Framing:
    """Build a Framing; interpretations/definitions default to a small sample."""
    if interpretations is None:
        interpretations = ["interpretation one", "interpretation two"]
    if definitions is None:
        definitions = [("term", "its definition")]

    return Framing(
        question=question,
        interpretations=[
            FramingInterpretation(
                id=f"i{idx:03d}",
                text=text,
                proposed_by_agent=AGENTS[(idx - 1) % len(AGENTS)],
            )
            for idx, text in enumerate(interpretations, start=1)
        ],
        definitions=[
            FramingDefinition(
                id=f"D{idx}",
                term=term,
                definition=definition,
                proposed_by_agent=AGENTS[(idx - 1) % len(AGENTS)],
            )
            for idx, (term, definition) in enumerate(definitions, start=1)
        ],
        scope_notes=list(scope_notes or []),
        sub_questions=list(sub_questions or []),
        credence_enabled=credence_enabled,
    )


def make_position(
    statement: str = "a position",
    *,
    premises: list[str] | None = None,
    confidence: float = 0.5,
    credence: float | None = None,
    bottom_line: str = "",
) -> Position:
    return Position(
        statement=statement,
        premises=list(premises or []),
        confidence=confidence,
        credence=credence,
        bottom_line=bottom_line,
    )


def make_review(
    reviewer: str,
    claim_id: str,
    verdict: str = "accept",
    *,
    reason: str = "",
    evidence: list[str] | None = None,
) -> Review:
    return Review(
        reviewer=reviewer,
        claim_id=claim_id,
        verdict=verdict,
        reason=reason,
        evidence=list(evidence or []),
    )


def make_claim(
    claim_id: str = "c001",
    author: str = "A",
    *,
    text: str = "a claim",
    confidence: float = 0.5,
    status: str = "open",
    created_round: int = 1,
    updated_round: int = 1,
    reviews: list[Review] | None = None,
    rebuttals: list[Rebuttal] | None = None,
) -> Claim:
    return Claim(
        id=claim_id,
        author=author,
        text=text,
        confidence=confidence,
        status=status,
        created_round=created_round,
        updated_round=updated_round,
        reviews=list(reviews or []),
        rebuttals=list(rebuttals or []),
    )


def make_ledger(
    topic: str = "T",
    agents: tuple[str, ...] = AGENTS,
    credence: bool = False,
    *,
    language: str = "en",
    claims: list[Claim] | None = None,
    positions: dict[str, Position] | None = None,
    framing: Framing | None = None,
) -> Ledger:
    """Build a Ledger with empty (or supplied) claims and positions.

    ``agents`` is accepted for signature parity with later waves; the Ledger
    schema itself does not store agent names (they live in meta/config).
    """
    claims = list(claims or [])
    positions = dict(positions or {})

    claim_ids = [claim.id for claim in claims]
    rebuttal_ids = [
        rebuttal.id for claim in claims for rebuttal in claim.rebuttals
    ]

    return Ledger(
        topic=topic,
        language=language,
        credence_enabled=credence,
        framing=framing or make_framing(topic, credence_enabled=credence),
        claims=claims,
        positions=positions,
        next_claim_num=_next_numeric(claim_ids, "c", 1),
        next_rebuttal_num=_next_numeric(rebuttal_ids, "r", 1),
    )


def base_config() -> dict:
    """A Config-shaped dict mirroring the spec defaults (no config.py import)."""
    return {
        "language": "en",
        "personas": True,
        "credence": "auto",
        "human_gate": "after_steelman",
        "rounds": {
            "cross_exam": 3,
            "max_steelman_retries": 2,
            "max_total_rounds": 12,
        },
        "claim_limits": {
            "initial": 8,
            "per_round_new": 2,
            "max_words": 120,
        },
        "agents": [
            {
                "name": "A",
                "model": "opencode-go/deepseek-v4.1-flash",
                "persona": "analytical philosopher",
                "variant": None,
            },
            {
                "name": "B",
                "model": "opencode-go/glm-5.3-flash",
                "persona": "consequence-driven pragmatist",
                "variant": None,
            },
            {
                "name": "C",
                "model": "opencode-go/qwen3.8-flash",
                "persona": "skeptic and counterexample generator",
                "variant": None,
            },
        ],
        "timeout_s": 600,
        "max_repair_retries": 2,
        "out_dir": "runs",
    }
