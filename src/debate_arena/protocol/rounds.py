"""Round planning and per-round briefing / ledger-view material.

This module has two responsibilities:

* **Round plan** — the frozen mapping from a round key (``R-1``, ``R0``,
  ``R1a``, ``R1b``, ``R2``..``R{n+1}``, ``R-final``, ``R-endorse``) to its
  response kind, round index, run-directory name and display label.
  ``round_dir_name`` / ``round_suffix`` are imported from :mod:`store` and
  re-exported here (they are not duplicated).

* **Round material** — for one round and one ledger, build a per-agent
  anonymized ledger view (delegated to :func:`anonymize.build_ledger_view`) plus
  the additive keys each round needs, and assemble the deterministic briefing
  markdown (via :func:`prompts.build_briefing_md`).

Import DAG (frozen interface section 0): models, config, anonymize, protocol
prompts, and the round-key helpers in store (store never imports protocol, so
this edge is acyclic). Everything here is pure and deterministic: no I/O, no
timestamps, no model calls, no absolute paths.
"""

# allow: SIZE_OK - the frozen interface (INTERFACES.md section 9) requires the
# round plan, the additive view keys, the markdown renderers, and the material
# assembly to live in this single module, and this task owns no other file to
# split them into.

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

_TRUSTED_TOPIC = "<<<DEBATE_TOPIC>>>"
_TRUSTED_PERSONA = "<<<DEBATE_PERSONA>>>"

from ..anonymize import (
    PEER_LABELS,
    assert_no_leak,
    build_ledger_view,
    forbidden_tokens,
    peer_map,
    redact_text,
)
from ..config import Config, NEUTRAL_PERSONA, effective_cross_rounds
from ..models import Framing, Ledger
from ..store import round_dir_name, round_suffix
from . import prompts

__all__ = [
    "RoundPlan",
    "RoundExtras",
    "RoundMaterial",
    "cross_round_key",
    "all_cross_keys",
    "round_plan",
    "round_sequence",
    "build_round_material",
    # Re-exported from store so later waves import round-key helpers from here.
    "round_suffix",
    "round_dir_name",
]

# ---------------------------------------------------------------------------
# Round plan (frozen table, interface section 1)
# ---------------------------------------------------------------------------

_CROSS_RE = re.compile(r"R(\d+)")

# round key -> (kind, response_round, index). Cross-exam keys are handled
# separately because their index depends on the cross-exam ordinal k.
_FIXED_PLAN: dict[str, tuple[str, str, int]] = {
    "R-1": ("framing", "framing", 0),
    "R0": ("blind", "blind", 1),
    "R1a": ("steelman_a", "steelman", 2),
    "R1b": ("steelman_b", "steelman_review", 3),
}

_KIND_LABEL: dict[str, str] = {
    "framing": "framing",
    "blind": "blind",
    "steelman_a": "steelman",
    "steelman_b": "steelman review",
    "cross_exam": "cross-examination",
    "final": "final",
    "endorse": "endorse",
}


@dataclass(frozen=True)
class RoundPlan:
    """A resolved plan for one round key (all fields frozen)."""

    round_key: str
    response_round: str
    index: int
    dir_name: str
    display_name: str
    kind: str  # framing|blind|steelman_a|steelman_b|cross_exam|final|endorse


def cross_round_key(k: int) -> str:
    """Cross-exam ordinal ``k`` (1-based) -> round key ``R{k+1}``."""
    if k < 1:
        raise ValueError(f"cross-exam ordinal must be >= 1, got {k}")
    return f"R{k + 1}"


def all_cross_keys(n: int) -> list[str]:
    """``n`` cross-exam round keys: ``["R2", ..., f"R{n+1}"]`` (empty for n<=0)."""
    return [cross_round_key(k) for k in range(1, n + 1)]


def _display(round_key: str, kind: str) -> str:
    return f"{_KIND_LABEL[kind]} ({round_key})"


def round_plan(round_key: str, cross_total: int = 3) -> RoundPlan:
    """Resolve ``round_key`` into a :class:`RoundPlan`.

    ``cross_total`` (the effective number of cross-exam rounds) is only needed
    for the indices of the terminal rounds: ``R-final`` -> ``4+N`` and
    ``R-endorse`` -> ``5+N``. Cross-exam round ``R{k+1}`` has index ``3+k``.
    """
    if cross_total < 0:
        raise ValueError(f"cross_total must be >= 0, got {cross_total}")

    if round_key in _FIXED_PLAN:
        kind, response_round, index = _FIXED_PLAN[round_key]
        return RoundPlan(
            round_key=round_key,
            response_round=response_round,
            index=index,
            dir_name=round_dir_name(round_key),
            display_name=_display(round_key, kind),
            kind=kind,
        )

    if round_key == "R-final":
        return RoundPlan(
            round_key=round_key,
            response_round="final",
            index=4 + cross_total,
            dir_name=round_dir_name(round_key),
            display_name=_display(round_key, "final"),
            kind="final",
        )

    if round_key == "R-endorse":
        return RoundPlan(
            round_key=round_key,
            response_round="endorse",
            index=5 + cross_total,
            dir_name=round_dir_name(round_key),
            display_name=_display(round_key, "endorse"),
            kind="endorse",
        )

    match = _CROSS_RE.fullmatch(round_key or "")
    if match is not None:
        number = int(match.group(1))
        if number < 2:
            raise ValueError(f"invalid cross-exam round key: {round_key!r}")
        k = number - 1
        if k > cross_total:
            raise ValueError(
                f"cross-exam round {round_key!r} exceeds cross_total={cross_total}"
            )
        return RoundPlan(
            round_key=round_key,
            response_round="cross_exam",
            index=3 + k,
            dir_name=round_dir_name(round_key),
            display_name=_display(round_key, "cross_exam"),
            kind="cross_exam",
        )

    raise ValueError(f"unknown round key: {round_key!r}")


def round_sequence(cross_total: int) -> list[str]:
    """The full ordered round-key sequence for ``cross_total`` cross-exams."""
    return [
        "R-1",
        "R0",
        "R1a",
        "R1b",
        *all_cross_keys(cross_total),
        "R-final",
        "R-endorse",
    ]


# ---------------------------------------------------------------------------
# Per-round extras supplied by the orchestrator
# ---------------------------------------------------------------------------


@dataclass
class RoundExtras:
    """Optional, orchestrator-provided material for specific rounds.

    * ``steelman_review_payload`` — keyed by internal agent name; the value is
      the (already anonymized) restatement that peer authored *about* that
      agent, injected in ``R1b``.
    * ``steelman_corrections`` — keyed by internal agent name; an authoritative
      correction recorded after a failed retry (``R1b``).
    * ``final_statements`` — keyed by ``S1``/``S2``/``S3``; anonymized final
      positions for ``R-endorse`` (no author information).
    * ``chair_note_round`` — the round index a chair note is injected into.
    """

    steelman_review_payload: dict[str, dict] | None = None
    steelman_corrections: dict[str, str] | None = None
    final_statements: dict[str, dict] | None = None
    chair_note_round: int | None = None


@dataclass
class RoundMaterial:
    """Everything one agent receives for one round."""

    agent: str
    briefing_md: str
    ledger_view: dict


# ---------------------------------------------------------------------------
# Small formatting helpers (deterministic, leak-free input assumed)
# ---------------------------------------------------------------------------

_EMPTY = "_(none)_"
_DASH = "—"


def _cell(value: Any) -> str:
    """Flatten a value into a single safe markdown table cell."""
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _num(value: Any) -> str:
    """Format a numeric confidence/credence deterministically."""
    if value is None:
        return _DASH
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        return f"{float(value):.2f}"
    return _cell(value)


def _inline(value: Any) -> str:
    """Render a possibly-nested payload value on one line."""
    if isinstance(value, dict):
        return "; ".join(
            f"{key}: {_inline(inner)}" for key, inner in sorted(value.items())
        )
    if isinstance(value, (list, tuple)):
        return "; ".join(_inline(item) for item in value)
    if value is None:
        return _DASH
    return _cell(value)


def _redact_obj(obj: Any, forbidden: set[str]) -> Any:
    """Recursively redact strings (and string keys) in a nested structure."""
    if isinstance(obj, str):
        return redact_text(obj, forbidden)
    if isinstance(obj, dict):
        return {
            redact_text(key, forbidden): _redact_obj(value, forbidden)
            for key, value in obj.items()
        }
    if isinstance(obj, list):
        return [_redact_obj(item, forbidden) for item in obj]
    return obj


# ---------------------------------------------------------------------------
# Additive view keys
# ---------------------------------------------------------------------------


def _proposer_label(
    proposer: str, viewer: str, mapping: dict[str, str]
) -> str:
    """Anonymous proposer label as seen by ``viewer`` ("You" for self)."""
    if proposer == viewer:
        return "You"
    return mapping.get(proposer, PEER_LABELS[-1])


def _build_framing_summary(
    framing: Framing,
    viewer: str,
    mapping: dict[str, str],
    forbidden: set[str],
) -> dict:
    """Redacted framing summary with anonymized proposer labels."""
    red = lambda text: redact_text(text, forbidden)  # noqa: E731 - tiny local

    return {
        "question": framing.question,  # trusted: the user-supplied topic
        "interpretations": [
            {
                "id": item.id,
                "text": red(item.text),
                "proposed_by": _proposer_label(
                    item.proposed_by_agent, viewer, mapping
                ),
            }
            for item in sorted(framing.interpretations, key=lambda item: item.id)
        ],
        "definitions": [
            {
                "id": item.id,
                "term": red(item.term),
                "definition": red(item.definition),
                "proposed_by": _proposer_label(
                    item.proposed_by_agent, viewer, mapping
                ),
            }
            for item in sorted(framing.definitions, key=lambda item: item.id)
        ],
        "scope_notes": [red(note) for note in framing.scope_notes],
        "sub_questions": [red(question) for question in framing.sub_questions],
        "credence_enabled": framing.credence_enabled,
    }


def _build_peer_positions(
    ledger: Ledger,
    viewer: str,
    mapping: dict[str, str],
    forbidden: set[str],
) -> dict[str, dict]:
    """``{peer_label: position}`` for the two peers (redacted)."""
    red = lambda text: redact_text(text, forbidden)  # noqa: E731
    inverse = {label: agent for agent, label in mapping.items()}

    positions: dict[str, dict] = {}
    for label in PEER_LABELS:
        peer = inverse.get(label)
        position = ledger.positions.get(peer) if peer is not None else None
        if position is None:
            positions[label] = {
                "statement": "",
                "premises": [],
                "confidence": 0.0,
                "credence": None,
                "bottom_line": "",
            }
            continue
        positions[label] = {
            "statement": red(position.statement),
            "premises": [red(premise) for premise in position.premises],
            "confidence": position.confidence,
            "credence": position.credence,
            "bottom_line": red(position.bottom_line),
        }
    return positions


def _build_statements(
    extras: RoundExtras | None, forbidden: set[str]
) -> dict[str, dict]:
    """``{S1,S2,S3}`` anonymized final statements for ``R-endorse``."""
    red = lambda text: redact_text(text, forbidden)  # noqa: E731
    statements: dict[str, dict] = {}
    if extras is None or not extras.final_statements:
        return statements

    for statement_id in sorted(extras.final_statements):
        entry = extras.final_statements[statement_id] or {}
        statement = entry.get("statement")
        if not statement:
            statement = entry.get("text") or ""
        statements[statement_id] = {
            "statement": red(statement),
            "bottom_line": red(entry.get("bottom_line") or ""),
            "confidence": entry.get("confidence"),
            "credence": entry.get("credence"),
        }
    return statements


# ---------------------------------------------------------------------------
# Markdown renderers
# ---------------------------------------------------------------------------


def _render_ledger_md(view: dict) -> str:
    """Claims table, then per-claim reviews/rebuttals, then the crux list."""
    claims = view.get("claims") or []
    lines = [
        "CLAIMS",
        "| id | author | confidence | status | text |",
        "| --- | --- | --- | --- | --- |",
    ]
    if claims:
        for claim in claims:
            lines.append(
                f"| {claim['id']} | {_cell(claim['author'])} | "
                f"{_num(claim.get('confidence'))} | {claim['status']} | "
                f"{_cell(claim.get('text', ''))} |"
            )
    else:
        lines.append("| _(none)_ | | | | |")

    lines += ["", "REVIEWS AND REBUTTALS BY CLAIM"]
    if not claims:
        lines.append(_EMPTY)
    for claim in claims:
        lines.append(f"#### {claim['id']}")
        reviews = claim.get("reviews") or []
        rebuttals = claim.get("rebuttals") or []
        if not reviews and not rebuttals:
            lines.append("- _(no reviews or rebuttals)_")
        for review in reviews:
            evidence = "; ".join(review.get("evidence") or [])
            line = (
                f"- review by {review['reviewer']}: {review['verdict']} — "
                f"{_cell(review.get('reason', ''))}"
            )
            if evidence:
                line += f" [evidence: {_cell(evidence)}]"
            lines.append(line)
        for rebuttal in rebuttals:
            flags = []
            if rebuttal.get("addressed"):
                flags.append("addressed")
            if rebuttal.get("conceded"):
                flags.append("conceded")
            suffix = f" ({', '.join(flags)})" if flags else ""
            evidence = "; ".join(rebuttal.get("evidence") or [])
            line = (
                f"- rebuttal {rebuttal['id']} by {rebuttal['author']}{suffix} — "
                f"{_cell(rebuttal.get('reason', ''))}"
            )
            if evidence:
                line += f" [evidence: {_cell(evidence)}]"
            lines.append(line)
        lines.append("")

    lines.append("CRUXES")
    cruxes = view.get("cruxes") or []
    if not cruxes:
        lines.append(_EMPTY)
    for crux in cruxes:
        side_claims = ", ".join(crux.get("side_claims") or [])
        suffix = f" (side claims: {side_claims})" if side_claims else ""
        lines.append(
            f"- {crux['id']} [{crux['type']}] "
            f"{_cell(crux.get('description', ''))}{suffix}"
        )
    return "\n".join(lines)


def _render_own_state_md(view: dict) -> str:
    """The viewer's last position plus any unaddressed rebuttals on them."""
    lines = ["LAST POSITION"]
    position = view.get("your_last_position")
    if not position:
        lines.append("_(no prior position recorded)_")
    else:
        lines.append(f"Statement: {_cell(position.get('statement', ''))}")
        lines.append("Premises:")
        premises = position.get("premises") or []
        if premises:
            lines.extend(f"- {_cell(premise)}" for premise in premises)
        else:
            lines.append(f"- {_EMPTY}")
        lines.append(f"Confidence: {_num(position.get('confidence'))}")
        lines.append(f"Credence: {_num(position.get('credence'))}")
        lines.append(f"Bottom line: {_cell(position.get('bottom_line', ''))}")

    lines += ["", "UNADDRESSED REBUTTALS ON YOU"]
    rebuttals = view.get("unaddressed_rebuttals_on_you") or []
    if not rebuttals:
        lines.append(_EMPTY)
    else:
        lines.append("| rebuttal | claim | reason | evidence |")
        lines.append("| --- | --- | --- | --- |")
        for rebuttal in rebuttals:
            evidence = "; ".join(rebuttal.get("evidence") or [])
            lines.append(
                f"| {rebuttal['id']} | {rebuttal['claim_id']} | "
                f"{_cell(rebuttal.get('reason', ''))} | {_cell(evidence)} |"
            )
    return "\n".join(lines)


def _render_framing_block(summary: dict | None) -> str:
    """Mechanical markdown of the redacted framing summary."""
    if not summary:
        return ""

    lines = ["Interpretations:"]
    interpretations = summary.get("interpretations") or []
    if interpretations:
        for item in interpretations:
            lines.append(
                f"- [{item['id']}] {_cell(item['text'])} "
                f"(proposed by {item['proposed_by']})"
            )
    else:
        lines.append(f"- {_EMPTY}")

    lines += ["", "Definitions:"]
    definitions = summary.get("definitions") or []
    if definitions:
        for item in definitions:
            lines.append(
                f"- [{item['id']}] {_cell(item['term'])}: "
                f"{_cell(item['definition'])} "
                f"(proposed by {item['proposed_by']})"
            )
    else:
        lines.append(f"- {_EMPTY}")

    lines += ["", "Scope notes:"]
    scope_notes = summary.get("scope_notes") or []
    if scope_notes:
        lines.extend(f"- {_cell(note)}" for note in scope_notes)
    else:
        lines.append(f"- {_EMPTY}")

    lines += ["", "Sub-questions:"]
    sub_questions = summary.get("sub_questions") or []
    if sub_questions:
        lines.extend(f"- {_cell(question)}" for question in sub_questions)
    else:
        lines.append(f"- {_EMPTY}")

    enabled = "enabled" if summary.get("credence_enabled") else "disabled"
    lines += ["", f"Credence scoring: {enabled}"]
    return "\n".join(lines)


def _render_peer_positions(positions: dict[str, dict]) -> str:
    """R1a extra material: the two peers' anonymized positions."""
    lines = ["PEER POSITIONS (anonymized)"]
    for label in PEER_LABELS:
        position = positions.get(label)
        lines += ["", f"#### {label}"]
        if not position:
            lines.append("_(not available)_")
            continue
        lines.append(f"Statement: {_cell(position.get('statement', ''))}")
        lines.append("Premises:")
        premises = position.get("premises") or []
        if premises:
            lines.extend(f"- {_cell(premise)}" for premise in premises)
        else:
            lines.append(f"- {_EMPTY}")
        lines.append(f"Confidence: {_num(position.get('confidence'))}")
        lines.append(f"Credence: {_num(position.get('credence'))}")
        lines.append(f"Bottom line: {_cell(position.get('bottom_line', ''))}")
    return "\n".join(lines)


def _render_steelman_payload(payload: dict | None, correction: str | None) -> str:
    """R1b extra material: the restatement about this agent + any correction."""
    lines = ["STEELMAN RESTATEMENT ABOUT YOU (anonymized)"]
    if not payload:
        lines.append("_(no restatement payload provided)_")
    else:
        for key in sorted(payload):
            lines.append(f"- {key}: {_inline(payload[key])}")
    if correction:
        lines += [
            "",
            "AUTHORITATIVE CORRECTION (recorded after a failed retry)",
            _cell(correction),
        ]
    return "\n".join(lines)


def _render_statements(statements: dict[str, dict]) -> str:
    """R-endorse extra material: S1/S2/S3 statements without authors."""
    lines = ["STATEMENTS TO RATE (anonymized)"]
    if not statements:
        lines.append("_(no statements provided)_")
        return "\n".join(lines)
    for statement_id in sorted(statements):
        statement = statements[statement_id]
        lines += ["", f"#### {statement_id}"]
        lines.append(f"Statement: {_cell(statement.get('statement', ''))}")
        lines.append(f"Bottom line: {_cell(statement.get('bottom_line', ''))}")
        lines.append(f"Confidence: {_num(statement.get('confidence'))}")
        lines.append(f"Credence: {_num(statement.get('credence'))}")
    return "\n".join(lines)


def _render_chair_note_md(view: dict, target_index: int) -> str:
    """Latest chair note whose injected round equals ``target_index``."""
    notes = [
        note
        for note in (view.get("chair_notes") or [])
        if note.get("round") == target_index
    ]
    if not notes:
        return ""
    latest = max(notes, key=lambda note: (note.get("round", 0), note.get("id", "")))
    return (
        f"- id: {latest['id']}\n"
        f"- round: {latest['round']}\n"
        f"- text: {_cell(latest.get('text', ''))}"
    )


# ---------------------------------------------------------------------------
# Material assembly
# ---------------------------------------------------------------------------


def _sort_view(view: dict) -> None:
    """Impose deterministic ordering on the anonymized view in place."""
    view["claims"] = sorted(view.get("claims") or [], key=lambda claim: claim["id"])
    for claim in view["claims"]:
        claim["reviews"] = sorted(
            claim.get("reviews") or [], key=lambda review: review.get("reviewer", "")
        )
        claim["rebuttals"] = sorted(
            claim.get("rebuttals") or [], key=lambda rebuttal: rebuttal.get("id", "")
        )
    view["cruxes"] = sorted(view.get("cruxes") or [], key=lambda crux: crux["id"])
    view["unaddressed_rebuttals_on_you"] = sorted(
        view.get("unaddressed_rebuttals_on_you") or [],
        key=lambda rebuttal: rebuttal.get("id", ""),
    )
    view["chair_notes"] = sorted(
        view.get("chair_notes") or [],
        key=lambda note: (note.get("round", 0), note.get("id", "")),
    )


def _resolve_persona(config: Config, agent: str) -> str:
    """The viewer's own persona, or the neutral persona when disabled."""
    if not config.personas:
        return NEUTRAL_PERSONA
    for config_agent in config.agents:
        if config_agent.name == agent:
            return config_agent.persona
    return ""


def build_round_material(
    round_key: str,
    ledger: Ledger,
    config: Config,
    language: str,
    extras: RoundExtras | None = None,
) -> dict[str, RoundMaterial]:
    """Build one round's material for every configured agent.

    Returns ``{agent_name: RoundMaterial}`` in configuration order. Each
    material carries the additive anonymized view and the assembled briefing
    markdown. Every briefing and serialized view is checked with
    :func:`anonymize.assert_no_leak` against that viewer's forbidden tokens; the
    agent's own letter/persona is permitted, peers' are not.
    """
    agents = [agent.name for agent in config.agents]
    plan = round_plan(round_key, cross_total=effective_cross_rounds(config))

    target_index = (
        extras.chair_note_round
        if extras is not None and extras.chair_note_round is not None
        else plan.index
    )

    materials: dict[str, RoundMaterial] = {}
    for agent in agents:
        forbidden = forbidden_tokens(config, agent)
        mapping = peer_map(agents, agent)

        view = build_ledger_view(
            ledger, agent, mapping, round_key, config=config
        )
        _sort_view(view)

        # -- additive keys (anonymize.py is never modified) -----------------
        if plan.index > 0:  # every round after R-1 carries the framing
            view["framing"] = _build_framing_summary(
                ledger.framing, agent, mapping, forbidden
            )

        if round_key == "R1a":
            view["peer_positions"] = _build_peer_positions(
                ledger, agent, mapping, forbidden
            )

        correction: str | None = None
        if round_key == "R1b":
            payload = None
            if extras is not None and extras.steelman_review_payload:
                payload = extras.steelman_review_payload.get(agent)
            if payload is not None:
                view["steelman_review_payload"] = _redact_obj(payload, forbidden)
            if extras is not None and extras.steelman_corrections:
                raw_correction = extras.steelman_corrections.get(agent)
                if raw_correction:
                    correction = redact_text(raw_correction, forbidden)
                    view["steelman_correction"] = correction

        if round_key == "R-endorse":
            view["statements"] = _build_statements(extras, forbidden)

        # -- markdown sections ---------------------------------------------
        framing_block = (
            _render_framing_block(view.get("framing")) if plan.index > 0 else ""
        )
        ledger_md = _render_ledger_md(view)
        own_state_md = _render_own_state_md(view)
        chair_note_md = _render_chair_note_md(view, target_index)

        if round_key == "R1a":
            extra_md = _render_peer_positions(view.get("peer_positions") or {})
        elif round_key == "R1b":
            extra_md = _render_steelman_payload(
                view.get("steelman_review_payload"), correction
            )
        elif round_key == "R-endorse":
            extra_md = _render_statements(view.get("statements") or {})
        else:
            extra_md = ""

        persona = _resolve_persona(config, agent)
        briefing = prompts.build_briefing_md(
            round_key=round_key,
            letter=agent,
            language=language,
            max_words=config.claim_limits.max_words,
            framing_block=framing_block,
            ledger_md=ledger_md,
            own_state_md=own_state_md,
            chair_note_md=chair_note_md,
            extra_md=extra_md,
            topic=_TRUSTED_TOPIC,
            persona=_TRUSTED_PERSONA,
            initial_max=config.claim_limits.initial,
            per_round_new=config.claim_limits.per_round_new,
            credence_enabled=ledger.credence_enabled,
        )
        # Final defense: redact the assembled briefing with the viewer's own
        # forbidden set so a peer's letter, persona, or model id can never ride
        # along in dynamic content (the viewer's own letter is never in that set
        # and is left intact). Static scaffolding in prompts.py is written so it
        # contains no standalone single-letter agent names, so this pass leaves
        # it intact. The example's literal ``agent`` is "DEBATER" (not an agent
        # letter), so the restore below is a harmless safety net.
        briefing = redact_text(briefing, forbidden)
        briefing = briefing.replace(
            '"agent": "[redacted]"', f'"agent": "{agent}"'
        )

        assert_no_leak(briefing, forbidden)
        briefing = briefing.replace(_TRUSTED_TOPIC, ledger.topic).replace(
            _TRUSTED_PERSONA, persona
        )

        # The framing question is the same trusted user topic; exempt it from
        # the identity check while every agent-authored field stays checked.
        view_for_check = json.loads(json.dumps(view))
        framing = view_for_check.get("framing")
        if isinstance(framing, dict):
            framing.pop("question", None)
        assert_no_leak(json.dumps(view_for_check, ensure_ascii=False), forbidden)

        materials[agent] = RoundMaterial(
            agent=agent,
            briefing_md=briefing,
            ledger_view=view,
        )

    return materials
