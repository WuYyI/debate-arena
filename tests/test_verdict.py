"""Tests for the mechanical verdict builder and markdown/JSON renderers."""

from __future__ import annotations

import json
from io import StringIO
from pathlib import Path

import pytest
from rich.console import Console

from conftest import base_config, make_claim, make_ledger, make_review
from debate_arena.config import Config
from debate_arena.models import (
    AgentResponse,
    Crux,
    EndorsementDraft,
    GateDeclaration,
    Position,
    RoundHistoryEntry,
)
from debate_arena.render import (
    ConsoleRenderer,
    build_verdict,
    compute_endorsement_outcome,
    render_verdict_json,
    render_verdict_md,
)

S_MAP = {"S1": "A", "S2": "B", "S3": "C"}


def _cfg(*, personas: bool = True, credence: str = "auto") -> Config:
    data = base_config()
    data["personas"] = personas
    data["credence"] = credence
    return Config.model_validate(data)


def _meta(fs_map: dict[str, str], *, run_id: str = "run-1", cross: int = 3, forced: str | None = None) -> dict:
    return {
        "run_id": run_id,
        "final_statement_map": dict(fs_map),
        "protocol": {"cross_rounds_effective": cross, "forced_reason": forced},
    }


def _final(
    agent: str,
    *,
    statement: str = "statement",
    bottom_line: str = "bottom line",
    confidence: float = 0.6,
    credence: float | None = None,
    wwcm: str = "if new evidence shows the opposite",
    sign_ready: bool = True,
    premises: list[str] | None = None,
) -> AgentResponse:
    return AgentResponse(
        agent=agent,
        round="final",
        position=Position(
            statement=statement,
            premises=list(premises or ["a premise"]),
            confidence=confidence,
            credence=credence,
            bottom_line=bottom_line,
        ),
        gate=GateDeclaration(what_would_change_my_mind=wwcm, sign_ready=sign_ready),
    )


def _endorse(agent: str, ratings: dict[str, str], reasons: dict[str, str] | None = None) -> AgentResponse:
    reasons = reasons or {}
    return AgentResponse(
        agent=agent,
        round="endorse",
        endorsements=[
            EndorsementDraft(statement_id=sid, rating=rating, reason=reasons.get(sid, ""))
            for sid, rating in ratings.items()
        ],
    )


def _minimal_finals(**kwargs) -> dict[str, AgentResponse]:
    return {
        "A": _final("A", statement="alpha", credence=kwargs.get("a"), **kwargs.get("fa", {})),
        "B": _final("B", statement="beta", credence=kwargs.get("b"), **kwargs.get("fb", {})),
        "C": _final("C", statement="gamma", credence=kwargs.get("c"), **kwargs.get("fc", {})),
    }


# ---------------------------------------------------------------------------
# Endorsement status
# ---------------------------------------------------------------------------

def test_status_converged() -> None:
    end = {
        "A": _endorse("A", {"S1": "acceptable", "S2": "acceptable", "S3": "acceptable"}),
        "B": _endorse("B", {"S1": "endorse", "S2": "acceptable", "S3": "reject"}),
        "C": _endorse("C", {"S1": "endorse", "S2": "reject", "S3": "reject"}),
    }
    assert compute_endorsement_outcome(S_MAP, end, False) == ("converged", "S1")

    data = build_verdict(make_ledger(language="en"), {}, end, _meta(S_MAP), _cfg())
    assert data.status == "converged"
    assert data.majority == {"statement_id": "S1", "text": "", "endorse_count": 2}
    assert data.endorsement_counts == {"S1": 2, "S2": 0, "S3": 0}


def test_status_majority() -> None:
    # A owns S1: its own "endorse" must not count, leaving exactly one.
    end = {
        "A": _endorse("A", {"S1": "endorse", "S2": "acceptable", "S3": "reject"}),
        "B": _endorse("B", {"S1": "endorse", "S2": "acceptable", "S3": "reject"}),
        "C": _endorse("C", {"S1": "acceptable", "S2": "reject", "S3": "reject"}),
    }
    assert compute_endorsement_outcome(S_MAP, end, False) == ("majority", "S1")

    data = build_verdict(make_ledger(language="en"), {}, end, _meta(S_MAP), _cfg())
    assert data.status == "majority"
    assert data.endorsement_counts["S1"] == 1
    assert data.majority["statement_id"] == "S1"


def test_status_split() -> None:
    end = {
        "A": _endorse("A", {"S1": "acceptable", "S2": "acceptable", "S3": "acceptable"}),
        "B": _endorse("B", {"S1": "acceptable", "S2": "acceptable", "S3": "acceptable"}),
        "C": _endorse("C", {"S1": "reject", "S2": "acceptable", "S3": "acceptable"}),
    }
    assert compute_endorsement_outcome(S_MAP, end, False) == ("split", None)

    data = build_verdict(make_ledger(language="en"), {}, end, _meta(S_MAP), _cfg())
    assert data.status == "split"
    assert data.majority is None


def test_status_deadlocked() -> None:
    split_end = {
        "A": _endorse("A", {"S1": "acceptable", "S2": "acceptable", "S3": "acceptable"}),
        "B": _endorse("B", {"S1": "acceptable", "S2": "acceptable", "S3": "acceptable"}),
        "C": _endorse("C", {"S1": "acceptable", "S2": "acceptable", "S3": "acceptable"}),
    }
    assert compute_endorsement_outcome(S_MAP, split_end, True) == ("deadlocked", None)

    # A forced run that only reached a single endorsement is still deadlocked.
    one_end = {
        "A": _endorse("A", {"S1": "acceptable", "S2": "acceptable", "S3": "acceptable"}),
        "B": _endorse("B", {"S1": "endorse", "S2": "acceptable", "S3": "reject"}),
        "C": _endorse("C", {"S1": "acceptable", "S2": "reject", "S3": "reject"}),
    }
    assert compute_endorsement_outcome(S_MAP, one_end, True) == ("deadlocked", None)

    data = build_verdict(
        make_ledger(language="en"), {}, split_end, _meta(S_MAP),
        _cfg(), forced_reason="max_rounds",
    )
    assert data.status == "deadlocked"
    assert data.meta["forced_reason"] == "max_rounds"


# ---------------------------------------------------------------------------
# Assembly
# ---------------------------------------------------------------------------

def test_consensus_only_accepted() -> None:
    ledger = make_ledger(
        claims=[
            make_claim("c003", "A", status="accepted", text="three"),
            make_claim("c001", "B", status="open", text="one"),
            make_claim("c002", "C", status="accepted", text="two"),
            make_claim("c004", "A", status="withdrawn", text="four"),
            make_claim("c005", "B", status="contested", text="five"),
        ],
        language="en",
    )
    data = build_verdict(ledger, {}, {}, _meta({}), _cfg())
    assert [c["claim_id"] for c in data.consensus] == ["c002", "c003"]
    assert {c["text"] for c in data.consensus} == {"two", "three"}


def test_disagreements_include_cruxes_and_stuck() -> None:
    side = make_claim(
        "c001", "A", text="crux side claim",
        reviews=[make_review("C", "c001", verdict="rebut", reason="counterexample")],
    )
    stuck = make_claim(
        "c002", "B", status="stuck", text="stuck claim",
        reviews=[make_review("A", "c002", verdict="rebut", reason="missing premise")],
    )
    contested = make_claim("c003", "C", status="contested", text="contested claim")
    accepted = make_claim("c004", "A", status="accepted", text="agreed claim")
    ledger = make_ledger(claims=[side, stuck, contested, accepted], language="en")
    ledger.cruxes.append(
        Crux(id="C1", type="empirical", description="empirical crux", side_claims=["c001"])
    )

    data = build_verdict(ledger, {}, {}, _meta({}), _cfg())
    ids = [d["crux_id"] for d in data.disagreements]
    assert "C1" in ids
    assert "claim:c002" in ids          # stuck, no linked crux -> synthetic
    assert "claim:c003" in ids          # contested, no linked crux -> synthetic
    assert "claim:c001" not in ids      # already covered by crux C1

    crux = next(d for d in data.disagreements if d["crux_id"] == "C1")
    assert crux["type"] == "empirical"
    assert crux["supporters"] == ["Debater A"]
    assert crux["opponents"] == ["Debater C"]
    assert "Empirical" in crux["adjudicability"]

    synthetic = next(d for d in data.disagreements if d["crux_id"] == "claim:c002")
    assert synthetic["type"] == "logical"
    assert synthetic["description"] == "stuck claim"
    assert synthetic["opponents"] == ["Debater A"]

    assert [s["claim_id"] for s in data.stuck_claims] == ["c002"]
    assert data.stuck_claims[0]["author_label"] == "Debater B"


def test_credence_table_median_range() -> None:
    ledger = make_ledger(credence=True, language="en")
    finals = {
        "A": _final("A", credence=0.2),
        "B": _final("B", credence=0.6),
        "C": _final("C", credence=None),
    }
    data = build_verdict(ledger, finals, {}, _meta(S_MAP), _cfg(credence="always"))

    credence = data.credence
    assert credence["enabled"] is True
    assert credence["values"] == {"A": 0.2, "B": 0.6}
    assert credence["median"] == pytest.approx(0.4)
    assert credence["range"] == [pytest.approx(0.2), pytest.approx(0.6)]
    assert len(credence["key_uncertainties"]) == 3
    assert credence["key_uncertainties"][0]["agent_label"] == "Debater A"
    assert credence["key_uncertainties"][0]["what_would_change_my_mind"]


def test_credence_table_in_markdown() -> None:
    ledger = make_ledger(credence=True, language="en")
    finals = {
        "A": _final("A", credence=0.5, wwcm="if the data refutes my premise"),
        "B": _final("B", credence=0.7, wwcm="if a counterexample holds up"),
        "C": _final("C", credence=0.6, wwcm="if a logical gap appears"),
    }
    data = build_verdict(ledger, finals, {}, _meta(S_MAP), _cfg(credence="always"))

    md = render_verdict_md(data)
    assert "## Credence" in md
    assert "| 辩手 / Debater | Credence |" in md
    for label, value in (("Debater A", "0.50"), ("Debater B", "0.70"), ("Debater C", "0.60")):
        assert f"| {label} | {value} |" in md
    assert "- 中位数 / Median: 0.60" in md
    assert "- 范围 / Range: [0.50, 0.70]" in md
    assert "- 关键不确定性 / Key uncertainties:" in md
    assert "- Debater A: if the data refutes my premise" in md
    assert "- Debater C: if a logical gap appears" in md

    payload = render_verdict_json(data)
    assert payload["credence"]["median"] == pytest.approx(0.6)


def test_signature_block() -> None:
    finals = {
        "A": _final("A", sign_ready=True),
        "B": _final("B", sign_ready=True),
        "C": _final("C", sign_ready=False),
    }
    data = build_verdict(make_ledger(language="en"), finals, {}, _meta(S_MAP), _cfg())
    assert data.signatures == [
        {"agent_internal": "A", "agent_label": "Debater A", "signed": True},
        {"agent_internal": "B", "agent_label": "Debater B", "signed": True},
        {"agent_internal": "C", "agent_label": "Debater C", "signed": False},
    ]

    md = render_verdict_md(data)
    assert "## Signatures" in md
    assert "signing is not agreement" in md
    assert "- Debater A: signed" in md
    assert "- Debater C: not signed" in md

    payload = render_verdict_json(data)
    assert [entry["signed"] for entry in payload["signatures"]] == [True, True, False]


def test_zh_and_en_headings() -> None:
    zh_ledger = make_ledger(topic="自由意志是否存在？", language="zh")
    zh_data = build_verdict(zh_ledger, {}, {}, _meta({}), _cfg())
    zh_md = render_verdict_md(zh_data)
    assert "# 辩题：自由意志是否存在？" in zh_md
    assert "## 裁决状态：" in zh_md
    assert "## 签字" in zh_md

    en_ledger = make_ledger(topic="Does free will exist?", language="en")
    en_data = build_verdict(en_ledger, {}, {}, _meta({}), _cfg())
    en_md = render_verdict_md(en_data)
    assert "# Topic: Does free will exist?" in en_md
    assert "## Verdict status:" in en_md
    assert "## Signatures" in en_md


def test_verdict_json_schema_keys() -> None:
    data = build_verdict(make_ledger(language="en"), {}, {}, _meta({}), _cfg())
    payload = render_verdict_json(data)
    expected = {
        "version", "topic", "language", "status", "majority", "consensus",
        "disagreements", "stuck_claims", "final_statements", "endorsement_matrix",
        "endorsement_counts", "credence", "signatures", "round_summary",
        "ledger_index", "meta",
    }
    assert set(payload) == expected
    assert payload["version"] == "1"
    assert payload["majority"] is None
    assert set(payload["ledger_index"]) == {"claims", "cruxes"}
    assert set(payload["meta"]) == {"run_id", "cross_exam_rounds", "forced_reason"}


def test_verdict_deterministic() -> None:
    claims = [
        make_claim("c001", "A", status="accepted", text="shared ground"),
        make_claim(
            "c002", "B", status="stuck", text="stuck point",
            reviews=[make_review("A", "c002", verdict="rebut", reason="no")],
        ),
        make_claim("c003", "C", status="accepted", text="shared too"),
    ]
    ledger = make_ledger(claims=claims, language="zh", credence=True)
    ledger.cruxes.append(
        Crux(id="C1", type="value", description="价值冲突", side_claims=["c002"])
    )
    ledger.round_history.extend(
        [
            RoundHistoryEntry(round="R0", timestamp="2020-01-01T00:00:00Z", summary="blind answers", ledger_hash="h1"),
            RoundHistoryEntry(round="R2", timestamp="2020-01-01T00:10:00Z", summary="cross exam", ledger_hash="h2"),
        ]
    )
    finals = {
        "A": _final("A", statement="甲", credence=0.7),
        "B": _final("B", statement="乙", credence=0.5),
        "C": _final("C", statement="丙", credence=0.3),
    }
    end = {
        "A": _endorse("A", {"S1": "endorse", "S2": "acceptable", "S3": "acceptable"}),
        "B": _endorse("B", {"S1": "endorse", "S2": "acceptable", "S3": "reject"}),
        "C": _endorse("C", {"S1": "endorse", "S2": "reject", "S3": "reject"}),
    }

    first = build_verdict(ledger, finals, end, _meta(S_MAP, run_id="run-x"), _cfg())
    second = build_verdict(ledger, finals, end, _meta(S_MAP, run_id="run-x"), _cfg())
    md_first = render_verdict_md(first)
    md_second = render_verdict_md(second)
    assert md_first == md_second
    assert "2020-01-01" not in md_first  # timestamps never leak into the verdict

    json_first = json.dumps(render_verdict_json(first), sort_keys=True, ensure_ascii=False)
    json_second = json.dumps(render_verdict_json(second), sort_keys=True, ensure_ascii=False)
    assert json_first == json_second
    assert [entry["round"] for entry in first.round_summary] == ["R0", "R2"]


# ---------------------------------------------------------------------------
# Terminal renderer safety (non-TTY, empty ledger)
# ---------------------------------------------------------------------------

def test_console_renderer_safe_on_empty_ledger() -> None:
    buffer = StringIO()
    renderer = ConsoleRenderer(Console(file=buffer, force_terminal=False))
    empty = make_ledger(language="en")

    renderer.banner(run_dir=Path("runs/x"), topic="topic", language="en", agents=[{"name": "A"}])
    renderer.round_start("R0", "blind", 1, 5)
    renderer.agent_result("A", ok=True, duration_s=1.2, usage=None)
    renderer.agent_result("B", ok=False, duration_s=0.1, usage=None, attempt=2, error="boom")
    renderer.gate_failures("A", [])
    renderer.ledger_stats(empty)
    renderer.dry_run([{"round": "R0", "agents": 3}])
    summary = renderer.human_gate_summary(empty)
    renderer.summary({"status": "settled", "run_dir": "runs/x"})

    output = buffer.getvalue()
    assert "debate-arena" in output
    assert "gate failures" not in output
    assert "cruxes:" in summary and "open conflicts:" in summary
