"""Terminal rendering and the purely mechanical verdict builder.

No LLM, no network, no timestamps. Imports follow the frozen DAG
(``models`` + ``config``) plus stdlib, pydantic and rich; ``accounting.Usage``
is referenced for typing only so the module stays import-safe.

SIZE_OK: the FROZEN contract (INTERFACES section 13) requires ConsoleRenderer,
VerdictData, build_verdict, compute_endorsement_outcome and both verdict
renderers to live in this one module, and task ownership forbids splitting it
into new files. The bulk below is literal heading/composition tables, not
branching logic.
"""

from __future__ import annotations

import re
import statistics
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping

from pydantic import BaseModel, ConfigDict, Field
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from .config import Config
from .models import AgentResponse, Ledger

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .accounting import Usage

__all__ = [
    "ConsoleRenderer",
    "VerdictData",
    "build_verdict",
    "compute_endorsement_outcome",
    "render_verdict_json",
    "render_verdict_md",
]

# ---------------------------------------------------------------------------
# Deterministic helpers
# ---------------------------------------------------------------------------

_NUM_RE = re.compile(r"(\d+)")


def _id_key(value: str) -> tuple:
    """Natural, total ordering over ids like ``c001`` / ``C10`` / ``S2``."""
    return tuple(
        (1, int(part)) if part.isdigit() else (0, part)
        for part in _NUM_RE.split(str(value))
        if part != ""
    )


def _is_zh(language: str) -> bool:
    return str(language or "").strip().lower().startswith("zh")


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _agent_label(agent: str, config: Config, language: str) -> str:
    """Stable human label; index-based when personas are disabled."""
    names = [item.name for item in config.agents]
    zh = _is_zh(language)
    if agent in names and not config.personas:
        position = names.index(agent) + 1
        return f"辩手 {position}" if zh else f"Debater {position}"
    return f"辩手 {agent}" if zh else f"Debater {agent}"


_ADJUDICABILITY = {
    "zh": {
        "definition": "定义分歧：可通过明确争议术语的精确定义加以裁决。",
        "value": "价值分歧：本质上是价值或优先级的差异，单靠论证无法裁决。",
        "empirical": "经验分歧：可由证据、数据或实验加以裁决。",
        "logical": "逻辑分歧：可通过检验推理的有效性、一致性与反例加以裁决。",
    },
    "en": {
        "definition": "Definitional dispute: resolvable by fixing precise definitions of the contested terms.",
        "value": "Value dispute: fundamentally a difference in values or priorities; argument alone cannot settle it.",
        "empirical": "Empirical dispute: adjudicable by evidence, data, or experiment.",
        "logical": "Logical dispute: adjudicable by checking validity, consistency, and counterexamples.",
    },
}


def _adjudicability(crux_type: str, language: str) -> str:
    table = _ADJUDICABILITY["zh" if _is_zh(language) else "en"]
    return table.get(crux_type, table["logical"])


def _rebut_reviewers(claims: list[Any]) -> list[str]:
    reviewers = {
        _field(review, "reviewer")
        for claim in claims
        for review in _field(claim, "reviews", []) or []
        if _field(review, "verdict") == "rebut"
    }
    return sorted(reviewers, key=_id_key)


def _endorsement_drafts(resp: Any) -> list[Any]:
    return list(_field(resp, "endorsements", []) or []) if resp is not None else []


# ---------------------------------------------------------------------------
# Verdict schema (frozen by contract section 13)
# ---------------------------------------------------------------------------

class VerdictData(BaseModel):
    model_config = ConfigDict(extra="ignore")

    version: str = "1"
    topic: str
    language: str
    status: str
    majority: dict | None = None
    consensus: list[dict] = Field(default_factory=list)
    disagreements: list[dict] = Field(default_factory=list)
    stuck_claims: list[dict] = Field(default_factory=list)
    final_statements: list[dict] = Field(default_factory=list)
    endorsement_matrix: list[dict] = Field(default_factory=list)
    endorsement_counts: dict[str, int] = Field(default_factory=dict)
    credence: dict = Field(default_factory=dict)
    signatures: list[dict] = Field(default_factory=list)
    round_summary: list[dict] = Field(default_factory=list)
    ledger_index: dict = Field(default_factory=dict)
    meta: dict = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Endorsement tally
# ---------------------------------------------------------------------------

def compute_endorsement_outcome(
    final_statement_map: dict[str, str],
    endorsements: dict[str, AgentResponse],
    forced: bool,
) -> tuple[str, str | None]:
    """Count non-author ``endorse`` ratings per statement.

    ``>=2`` -> converged, ``==1`` -> majority, else split. A forced run that
    failed to converge is deadlocked. Never raises on partial data.
    """
    order = sorted((final_statement_map or {}).keys(), key=_id_key)
    counts = {sid: 0 for sid in order}
    for sid in order:
        author = final_statement_map.get(sid)
        for agent, resp in (endorsements or {}).items():
            if agent == author:
                continue
            for draft in _endorsement_drafts(resp):
                if _field(draft, "statement_id") == sid and _field(draft, "rating") == "endorse":
                    counts[sid] += 1
                    break
    for sid in order:
        if counts[sid] >= 2:
            return ("converged", sid)
    if forced:
        return ("deadlocked", None)
    for sid in order:
        if counts[sid] == 1:
            return ("majority", sid)
    return ("split", None)


# ---------------------------------------------------------------------------
# Mechanical verdict assembly
# ---------------------------------------------------------------------------

def _meta_value(meta: Any, key: str, default: Any = None) -> Any:
    return _field(meta, key, default)


def _protocol_value(meta: Any, key: str, default: Any = None) -> Any:
    return _field(_meta_value(meta, "protocol", {}) or {}, key, default)


def _consensus(claims_sorted: list[Any]) -> list[dict]:
    return [
        {"claim_id": claim.id, "text": claim.text, "confidence": claim.confidence}
        for claim in claims_sorted
        if claim.status == "accepted"
    ]


def _disagreements(
    ledger: Ledger, claims_sorted: list[Any], config: Config, language: str
) -> list[dict]:
    claims_by_id = {claim.id: claim for claim in ledger.claims}
    entries: list[dict] = []
    linked: set[str] = set()
    for crux in sorted(ledger.cruxes, key=lambda crux: _id_key(crux.id)):
        linked.update(crux.side_claims)
        sides = [claims_by_id[cid] for cid in crux.side_claims if cid in claims_by_id]
        supporters = sorted({claim.author for claim in sides}, key=_id_key)
        entries.append(
            {
                "crux_id": crux.id,
                "type": crux.type,
                "description": crux.description,
                "supporters": [_agent_label(a, config, language) for a in supporters],
                "opponents": [_agent_label(a, config, language) for a in _rebut_reviewers(sides)],
                "adjudicability": _adjudicability(crux.type, language),
            }
        )
    for claim in claims_sorted:
        if claim.status not in ("stuck", "contested") or claim.id in linked:
            continue
        entries.append(
            {
                "crux_id": f"claim:{claim.id}",
                "type": "logical",
                "description": claim.text,
                "supporters": [_agent_label(claim.author, config, language)],
                "opponents": [_agent_label(a, config, language) for a in _rebut_reviewers([claim])],
                "adjudicability": _adjudicability("logical", language),
            }
        )
    return entries


def _final_statements(
    statement_ids: list[str],
    fs_map: dict[str, str],
    final_responses: dict[str, AgentResponse],
    config: Config,
    language: str,
) -> tuple[list[dict], dict[str, str]]:
    statements: list[dict] = []
    texts: dict[str, str] = {}
    for sid in statement_ids:
        agent = fs_map[sid]
        resp = final_responses.get(agent)
        position = _field(resp, "position")
        gate = _field(resp, "gate")
        text = _field(position, "statement", "") if position else ""
        texts[sid] = text
        statements.append(
            {
                "agent_label": _agent_label(agent, config, language),
                "agent_internal": agent,
                "text": text,
                "bottom_line": _field(position, "bottom_line", "") if position else "",
                "premises": list(_field(position, "premises", []) or []) if position else [],
                "confidence": _field(position, "confidence") if position else None,
                "credence": _field(position, "credence") if position else None,
                "what_would_change_my_mind": _field(gate, "what_would_change_my_mind", "") if gate else "",
            }
        )
    return statements, texts


def _endorsement_tables(
    statement_ids: list[str],
    fs_map: dict[str, str],
    endorsement_responses: dict[str, AgentResponse],
    config: Config,
) -> tuple[list[dict], dict[str, int]]:
    agent_names = sorted(
        {item.name for item in config.agents}
        | set((endorsement_responses or {}).keys())
        | set(fs_map.values()),
        key=_id_key,
    )
    matrix: list[dict] = []
    counts: dict[str, int] = {}
    for sid in statement_ids:
        author = fs_map[sid]
        ratings: list[dict] = []
        tally = 0
        for agent in agent_names:
            draft = next(
                (e for e in _endorsement_drafts(endorsement_responses.get(agent))
                 if _field(e, "statement_id") == sid),
                None,
            )
            rating = _field(draft, "rating") if draft else None
            ratings.append(
                {
                    "agent_internal": agent,
                    "rating": rating,
                    "reason": _field(draft, "reason", "") if draft else "",
                }
            )
            if rating == "endorse" and agent != author:
                tally += 1
        counts[sid] = tally
        matrix.append({"statement_id": sid, "ratings": ratings})
    return matrix, counts


def _credence_block(
    statement_ids: list[str],
    fs_map: dict[str, str],
    final_responses: dict[str, AgentResponse],
    ledger: Ledger,
    config: Config,
    language: str,
) -> dict:
    values: dict[str, float] = {}
    uncertainties: list[dict] = []
    for sid in statement_ids:
        agent = fs_map[sid]
        resp = final_responses.get(agent)
        position = _field(resp, "position")
        gate = _field(resp, "gate")
        credence = _field(position, "credence") if position else None
        if credence is not None:
            values[agent] = float(credence)
        uncertainties.append(
            {
                "agent_label": _agent_label(agent, config, language),
                "what_would_change_my_mind": _field(gate, "what_would_change_my_mind", "") if gate else "",
            }
        )
    numbers = list(values.values())
    return {
        "enabled": bool(ledger.credence_enabled),
        "values": values,
        "median": float(statistics.median(numbers)) if numbers else None,
        "range": [min(numbers), max(numbers)] if numbers else None,
        "key_uncertainties": uncertainties,
    }


def _signatures_block(
    statement_ids: list[str],
    fs_map: dict[str, str],
    final_responses: dict[str, AgentResponse],
    config: Config,
    language: str,
) -> list[dict]:
    signatures = []
    for sid in statement_ids:
        agent = fs_map[sid]
        gate = _field(final_responses.get(agent), "gate")
        signatures.append(
            {
                "agent_internal": agent,
                "agent_label": _agent_label(agent, config, language),
                "signed": bool(gate is not None and _field(gate, "sign_ready") is True),
            }
        )
    return signatures


def build_verdict(
    ledger: Ledger,
    final_responses: dict[str, AgentResponse],
    endorsement_responses: dict[str, AgentResponse],
    meta: Any,
    config: Config,
    forced_reason: str | None = None,
) -> VerdictData:
    language = ledger.language
    claims_sorted = sorted(ledger.claims, key=lambda claim: _id_key(claim.id))
    fs_map = dict(_meta_value(meta, "final_statement_map", {}) or {})
    statement_ids = sorted(fs_map.keys(), key=_id_key)
    effective_forced = (
        forced_reason if forced_reason is not None
        else _protocol_value(meta, "forced_reason", None)
    )
    status, majority_sid = compute_endorsement_outcome(
        fs_map, endorsement_responses, effective_forced is not None
    )

    statements, texts = _final_statements(
        statement_ids, fs_map, final_responses, config, language
    )
    matrix, counts = _endorsement_tables(
        statement_ids, fs_map, endorsement_responses, config
    )
    majority = None
    if majority_sid is not None:
        majority = {
            "statement_id": majority_sid,
            "text": texts.get(majority_sid, ""),
            "endorse_count": counts.get(majority_sid, 0),
        }

    return VerdictData(
        topic=ledger.topic,
        language=language,
        status=status,
        majority=majority,
        consensus=_consensus(claims_sorted),
        disagreements=_disagreements(ledger, claims_sorted, config, language),
        stuck_claims=[
            {
                "claim_id": claim.id,
                "text": claim.text,
                "author_label": _agent_label(claim.author, config, language),
            }
            for claim in claims_sorted
            if claim.status == "stuck"
        ],
        final_statements=statements,
        endorsement_matrix=matrix,
        endorsement_counts=counts,
        credence=_credence_block(
            statement_ids, fs_map, final_responses, ledger, config, language
        ),
        signatures=_signatures_block(
            statement_ids, fs_map, final_responses, config, language
        ),
        round_summary=[
            {"round": entry.round, "summary": entry.summary, "ledger_hash": entry.ledger_hash}
            for entry in ledger.round_history
        ],
        ledger_index={
            "claims": {
                claim.id: {"status": claim.status, "author": claim.author, "text": claim.text}
                for claim in claims_sorted
            },
            "cruxes": {
                crux.id: {"type": crux.type, "description": crux.description}
                for crux in sorted(ledger.cruxes, key=lambda crux: _id_key(crux.id))
            },
        },
        meta={
            "run_id": _meta_value(meta, "run_id", None),
            "cross_exam_rounds": _protocol_value(
                meta, "cross_rounds_effective", config.rounds.cross_exam
            ),
            "forced_reason": effective_forced,
        },
    )


# ---------------------------------------------------------------------------
# Markdown rendering (pure string assembly from label tables)
# ---------------------------------------------------------------------------

_LABELS = {
    "zh": {
        "title": "# 辩题：{topic}", "status": "## 裁决状态：{status}",
        "majority": "## 主流立场", "majority_line": "- {sid}: {text}（支持数：{count}）",
        "consensus": "## 共识（全体接受的论断）", "consensus_item": "- [{claim_id}] {text}",
        "none": "（无）", "disagreements": "## 核心分歧",
        "dis_line": "{crux_id} [{type}] {description}",
        "dis_support": "  - 支撑方：{value}", "dis_oppose": "  - 反对方：{value}",
        "dis_adjudicate": "  - 可裁决性：{value}",
        "final": "## 各辩手最终陈述", "fs_head": "### {label}",
        "fs_statement": "- 最终立场：{value}", "fs_bottom": "- 底线：{value}",
        "fs_premises": "- 前提：{value}",
        "fs_conf": "- 置信度 / credence：{confidence} / {credence}",
        "fs_wwcm": "- 什么会改变我的想法：{value}",
        "credence": "## Credence（主观概率）",
        "credence_head": "| 辩手 / Debater | Credence |", "credence_sep": "|---|---|",
        "credence_median": "- 中位数 / Median: {value}",
        "credence_range": "- 范围 / Range: [{low}, {high}]",
        "credence_unc": "- 关键不确定性 / Key uncertainties:",
        "matrix": "## 背书矩阵", "matrix_head": "| 立场 | 评分 |\n|---|---|",
        "process": "## 过程摘要", "rounds_line": "- 轮次：{value}",
        "round_item": "  - {round}: {summary}", "unresolved": "- 未解决冲突：",
        "stuck_item": "  - [{claim_id}] {text}（{label}）",
        "signatures": "## 签字",
        "sign_intro": "本裁决书由以下辩手确认忠实呈现各方立场与分歧（签字确认，不代表认同结论）：",
        "sign_item": "- {label}：{mark}", "signed": "已签署", "unsigned": "未签署", "sep": "、",
    },
    "en": {
        "title": "# Topic: {topic}", "status": "## Verdict status: {status}",
        "majority": "## Majority position", "majority_line": "- {sid}: {text} (endorsements: {count})",
        "consensus": "## Consensus (claims accepted by all)", "consensus_item": "- [{claim_id}] {text}",
        "none": "(none)", "disagreements": "## Core disagreements",
        "dis_line": "{crux_id} [{type}] {description}",
        "dis_support": "  - Supporters: {value}", "dis_oppose": "  - Opponents: {value}",
        "dis_adjudicate": "  - Adjudicability: {value}",
        "final": "## Final statements", "fs_head": "### {label}",
        "fs_statement": "- Final position: {value}", "fs_bottom": "- Bottom line: {value}",
        "fs_premises": "- Premises: {value}",
        "fs_conf": "- Confidence / credence: {confidence} / {credence}",
        "fs_wwcm": "- What would change my mind: {value}",
        "credence": "## Credence",
        "credence_head": "| 辩手 / Debater | Credence |", "credence_sep": "|---|---|",
        "credence_median": "- 中位数 / Median: {value}",
        "credence_range": "- 范围 / Range: [{low}, {high}]",
        "credence_unc": "- 关键不确定性 / Key uncertainties:",
        "matrix": "## Endorsement matrix", "matrix_head": "| statement | ratings |\n|---|---|",
        "process": "## Process summary", "rounds_line": "- Rounds: {value}",
        "round_item": "  - {round}: {summary}", "unresolved": "- Unresolved conflicts: ",
        "stuck_item": "  - [{claim_id}] {text} ({label})",
        "signatures": "## Signatures",
        "sign_intro": "This verdict is confirmed by the debaters below as faithfully representing all positions and disagreements (signing is not agreement):",
        "sign_item": "- {label}: {mark}", "signed": "signed", "unsigned": "not signed", "sep": ", ",
    },
}


def _num(value: Any) -> str:
    if value is None:
        return "-"
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return str(value)


def render_verdict_md(data: VerdictData) -> str:
    L = _LABELS["zh" if _is_zh(data.language) else "en"]
    sep = L["sep"]
    out = [L["title"].format(topic=data.topic), "", L["status"].format(status=data.status), ""]

    if data.majority:
        out += [
            L["majority"],
            L["majority_line"].format(
                sid=data.majority.get("statement_id"),
                text=data.majority.get("text", ""),
                count=data.majority.get("endorse_count", 0),
            ),
            "",
        ]

    out.append(L["consensus"])
    items = [
        L["consensus_item"].format(claim_id=c["claim_id"], text=c["text"])
        for c in data.consensus
    ]
    out += items or [f"- {L['none']}"]
    out.append("")

    out.append(L["disagreements"])
    if data.disagreements:
        for d in data.disagreements:
            out.append(
                L["dis_line"].format(
                    crux_id=d.get("crux_id", ""), type=d.get("type", ""),
                    description=d.get("description", ""),
                )
            )
            out.append(L["dis_support"].format(value=sep.join(d.get("supporters", [])) or L["none"]))
            out.append(L["dis_oppose"].format(value=sep.join(d.get("opponents", [])) or L["none"]))
            out.append(L["dis_adjudicate"].format(value=d.get("adjudicability", "")))
    else:
        out.append(f"- {L['none']}")
    out.append("")

    out.append(L["final"])
    if data.final_statements:
        for fs in data.final_statements:
            out.append(L["fs_head"].format(label=fs["agent_label"]))
            out.append(L["fs_statement"].format(value=fs.get("text", "")))
            out.append(L["fs_bottom"].format(value=fs.get("bottom_line", "")))
            if fs.get("premises"):
                out.append(L["fs_premises"].format(value=sep.join(fs["premises"])))
            out.append(
                L["fs_conf"].format(
                    confidence=_num(fs.get("confidence")),
                    credence=_num(fs.get("credence")),
                )
            )
            out.append(L["fs_wwcm"].format(value=fs.get("what_would_change_my_mind", "")))
    else:
        out.append(f"- {L['none']}")
    out.append("")

    credence = data.credence or {}
    if credence.get("enabled") is True:
        labels = {fs.get("agent_internal"): fs.get("agent_label") for fs in data.final_statements}
        rows = sorted(
            (
                (labels.get(agent, agent) or agent, agent, value)
                for agent, value in (credence.get("values") or {}).items()
            ),
            key=lambda row: (row[0], row[1]),
        )
        out += [L["credence"], L["credence_head"], L["credence_sep"]]
        out += [f"| {label} | {_num(value)} |" for label, _agent, value in rows]
        out.append("")
        out.append(L["credence_median"].format(value=_num(credence.get("median"))))
        rng = credence.get("range")
        low, high = (rng[0], rng[1]) if rng else (None, None)
        out.append(L["credence_range"].format(low=_num(low), high=_num(high)))
        out.append(L["credence_unc"])
        uncertainties = credence.get("key_uncertainties") or []
        if uncertainties:
            out += [
                f"- {u.get('agent_label', '')}: {u.get('what_would_change_my_mind', '')}"
                for u in uncertainties
            ]
        else:
            out.append(f"- {L['none']}")
        out.append("")

    out += [L["matrix"], L["matrix_head"]]
    for entry in data.endorsement_matrix:
        cells = []
        for rating in entry.get("ratings", []):
            cell = f"{rating.get('agent_internal')}: {rating.get('rating') or '-'}"
            if rating.get("reason"):
                cell += f" ({rating['reason']})"
            cells.append(cell)
        out.append(f"| {entry['statement_id']} | {sep.join(cells) or L['none']} |")
    out.append("")

    out.append(L["process"])
    rounds = " → ".join(x["round"] for x in data.round_summary) or L["none"]
    out.append(L["rounds_line"].format(value=rounds))
    out += [L["round_item"].format(round=x["round"], summary=x["summary"]) for x in data.round_summary]
    if data.stuck_claims:
        out.append(L["unresolved"])
        out += [
            L["stuck_item"].format(claim_id=c["claim_id"], text=c["text"], label=c["author_label"])
            for c in data.stuck_claims
        ]
    else:
        out.append(L["unresolved"] + L["none"])
    out.append("")

    out += [L["signatures"], L["sign_intro"]]
    out += [
        L["sign_item"].format(
            label=sig["agent_label"],
            mark=L["signed"] if sig.get("signed") else L["unsigned"],
        )
        for sig in data.signatures
    ]
    out.append("")
    return "\n".join(out)


def render_verdict_json(data: VerdictData) -> dict:
    return data.model_dump(mode="json")


# ---------------------------------------------------------------------------
# Console renderer (non-TTY safe; compact status lines only)
# ---------------------------------------------------------------------------

def _usage_fields(usage: Any) -> tuple[int, int, float]:
    if usage is None:
        return (0, 0, 0.0)
    return (
        int(_field(usage, "input_tokens", 0) or 0),
        int(_field(usage, "output_tokens", 0) or 0),
        float(_field(usage, "cost_usd", 0.0) or 0.0),
    )


class ConsoleRenderer:
    def __init__(self, console: Console | None = None, verbose: bool = False) -> None:
        self.console = console if console is not None else Console()
        self.verbose = verbose

    def banner(self, *, run_dir: Path, topic: str, language: str, agents: list[dict]) -> None:
        self.console.rule("[bold]debate-arena[/bold]")
        self.console.print(f"[bold]{escape(str(topic))}[/bold]")
        names = ", ".join(str(_field(agent, "name", agent)) for agent in agents)
        self.console.print(f"language={escape(str(language))}  agents={len(agents)} ({escape(names)})")
        self.console.print(f"run_dir={escape(str(run_dir))}")

    def round_start(self, round_key: str, display: str, index: int, total: int) -> None:
        self.console.print(
            f"[bold cyan]▶ {escape(round_key)}[/bold cyan] {escape(display)} "
            f"[dim]({index}/{total})[/dim]"
        )

    def agent_result(
        self, agent: str, ok: bool, duration_s: float, usage: Usage,
        attempt: int = 1, error: str | None = None,
    ) -> None:
        in_tokens, out_tokens, cost = _usage_fields(usage)
        mark = "[green]✓[/green]" if ok else "[red]✗[/red]"
        extra = f" attempt={attempt}" if attempt > 1 else ""
        line = (
            f"  {mark} {escape(str(agent))}{extra} {duration_s:.1f}s "
            f"tokens={in_tokens}/{out_tokens} cost=${cost:.4f}"
        )
        if error:
            line += f" [red]{escape(str(error))}[/red]"
        self.console.print(line)

    def gate_failures(self, agent: str, failures: list[str]) -> None:
        if not failures:
            return
        joined = escape(", ".join(failures))
        self.console.print(f"[yellow]⚠ gate failures for {escape(str(agent))}: {joined}[/yellow]")

    def ledger_stats(self, ledger: Ledger) -> None:
        counts: dict[str, int] = {}
        claims = getattr(ledger, "claims", []) or []
        for claim in claims:
            counts[claim.status] = counts.get(claim.status, 0) + 1
        parts = "  ".join(f"{key}={counts[key]}" for key in sorted(counts))
        cruxes = len(getattr(ledger, "cruxes", []) or [])
        self.console.print(f"[dim]ledger: claims={len(claims)} {parts} cruxes={cruxes}[/dim]")

    def dry_run(self, rows: list[dict]) -> None:
        table = Table(title="dry run plan")
        columns = ("round", "agents", "calls", "briefing_bytes", "ledger_view_bytes", "note")
        for column in columns:
            table.add_column(column)
        for row in rows or []:
            table.add_row(*(str(_field(row, column, "")) for column in columns))
        self.console.print(table)

    def human_gate_summary(self, ledger: Ledger) -> str:
        lines = [f"topic: {getattr(ledger, 'topic', '')}", "cruxes:"]
        cruxes = getattr(ledger, "cruxes", []) or []
        lines += [f"- {crux.id} [{crux.type}] {crux.description}" for crux in cruxes] or ["- (none)"]
        conflicts = [
            claim for claim in (getattr(ledger, "claims", []) or [])
            if claim.status in ("stuck", "contested")
        ]
        lines.append("open conflicts:")
        lines += [f"- {c.id} ({c.status}) {c.text}" for c in conflicts] or ["- (none)"]
        return "\n".join(lines)

    def summary(self, result: dict) -> None:
        self.console.rule("[bold]summary[/bold]")
        self.console.print(
            f"status={escape(str(_field(result, 'status', 'unknown')))}  "
            f"run_dir={escape(str(_field(result, 'run_dir', '')))}"
        )
        for key in ("verdict_md_path", "verdict_json_path", "ledger_path", "accounting_path"):
            path = _field(result, key, None)
            if path:
                self.console.print(f"  {key}: {escape(str(path))}")
