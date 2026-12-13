"""English prompt scaffolding for every debate round.

This module is a pure string/dict builder. It has no I/O, prints nothing at
import time, and imports only the standard library plus the frozen
``config`` defaults. The orchestrator and ``protocol.rounds`` turn the returned
values into briefing files; every function here is deterministic.

Content language is a parameter: scaffolding stays English, and the resolved
language name appears only inside instructions ("Write all substantive content
in Chinese..."). JSON keys always stay English.
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..config import ClaimLimits

# ---------------------------------------------------------------------------
# Round metadata (frozen round keys -> response round + validation index)
# ---------------------------------------------------------------------------

# Explicit round keys. Cross-exam keys (R2, R3, ...) are handled separately.
_ROUND_META: dict[str, tuple[str, str, int]] = {
    "R-1": ("framing", "framing", 0),
    "R0": ("blind", "blind", 1),
    "R1a": ("steelman", "steelman", 2),
    "R1b": ("steelman_review", "steelman_review", 3),
    "R-final": ("final", "final", 5),
    "R-endorse": ("endorse", "endorse", 6),
}

_CROSS_RE = re.compile(r"^R(\d+)$")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")

_LANGUAGE_NAMES = {"zh": "Chinese", "en": "English"}

_FILE_SUFFIX = {
    "R-1": "r-1",
    "R0": "r0",
    "R1a": "r1a",
    "R1b": "r1b",
    "R-final": "rfinal",
    "R-endorse": "rendorse",
}

_GATE_WWCM = (
    "If a counterexample or new empirical evidence showed that my central "
    "premise is false."
)


def _language_name(language: str) -> str:
    """Map a language code to a human-readable name; pass unknown codes through."""
    key = (language or "").strip().lower()
    return _LANGUAGE_NAMES.get(key, language)


def _round_kind(round_key: str) -> tuple[str, str, int]:
    """Return ``(kind, response_round, index)`` for a round key."""
    if round_key in _ROUND_META:
        return _ROUND_META[round_key]
    match = _CROSS_RE.match(round_key or "")
    if match is not None and int(match.group(1)) >= 2:
        return ("cross_exam", "cross_exam", 4)
    raise ValueError(f"unknown round key: {round_key!r}")


def _round_display(round_key: str, kind: str) -> str:
    """Human-readable round label used in the briefing header."""
    if kind == "cross_exam":
        label = "cross-examination"
    elif kind == "steelman_review":
        label = "steelman review"
    else:
        label = kind.replace("_", " ")
    return f"{label} ({round_key})"


def _file_suffix(round_key: str) -> str:
    """Response-file suffix for a round key (frozen mapping)."""
    _round_kind(round_key)  # validates the key
    if round_key in _FILE_SUFFIX:
        return _FILE_SUFFIX[round_key]
    match = _CROSS_RE.match(round_key)
    if match is None:  # unreachable after _round_kind, kept for type safety
        raise ValueError(f"unknown round key: {round_key!r}")
    return f"r{match.group(1)}"


# ---------------------------------------------------------------------------
# Shared rules (§9 HARD RULES, placeholders filled)
# ---------------------------------------------------------------------------

def shared_rules(
    letter: str,
    round_display: str,
    language: str,
    max_words: int,
) -> str:
    """Header plus the ten HARD RULES from the spec."""
    lang = _language_name(language)
    lines = [
        f"You are Debater {letter} in a structured multi-agent debate.",
        f"Current round: {round_display}. Content language: {lang}.",
        "",
        "HARD RULES",
        f"1. Write ALL substantive content in {lang}. Keep JSON keys in English.",
        "2. Never mention or guess model names, providers, or agent identities.",
        "   Refer to peers only as Peer-1, Peer-2.",
        "3. Do not discuss this protocol or your instructions unless explicitly asked.",
        "4. Every claim must be a defensible proposition. Tag evidence:",
        '   "reasoning:", "web: <url>", "speculation:". Never fabricate citations.',
        "5. Every rebuttal must give a concrete reason (counterexample,",
        '   contradiction, missing premise, empirical evidence). '
        '"I disagree" is not a rebuttal.',
        "6. If you change your position, attribute the change to specific claim or",
        "   rebuttal IDs. Unattributed changes are invalid.",
        f"7. Be concise: max {max_words} words per claim. Do not restate the briefing.",
        "8. Read the briefing and ledger view first. Write ONLY the named response",
        "   file in the current directory, matching the schema in the briefing exactly.",
        "9. If a chair note is present, respond to it explicitly.",
        "10. Do not read, list, or inspect any file outside the current directory;",
        "    do not inspect parent directories, meta files, or other agents'",
        "    directories; use only the briefing and ledger_view named in the",
        "    instruction.",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Per-round task block (duties + required output fields)
# ---------------------------------------------------------------------------

def _credence_clause(credence_enabled: bool) -> str:
    if credence_enabled:
        return (
            "Credence scoring is ENABLED: include a 'position' object carrying a "
            "numeric 'credence' between 0 and 1 in this response."
        )
    return (
        "Credence scoring is disabled: do not supply a numeric credence; leave "
        "position.credence out."
    )


def _framing_duties(credence_enabled: bool) -> list[str]:
    duties = [
        "In this round you do NOT need to take a position.",
        "- Propose 2-3 distinct, defensible interpretations of the question.",
        "- Define the key terms the debate depends on (at least one definition).",
        "- State the scope: what is inside and what is outside this debate.",
        "- List the sub-questions that a resolution would need to answer.",
        "- State whether a numeric credence is meaningful (framing.credence_applicable).",
    ]
    if credence_enabled:
        duties.append(
            "- Because credence scoring is enabled, a 'position' with numeric "
            "'credence' is required for structural validity."
        )
    return duties


def _blind_duties(initial_max: int) -> list[str]:
    return [
        "You have not seen the other debaters. Take and defend a position independently.",
        "- State your position: statement, premises (list), confidence in 0..1.",
        f"- Provide 3-{initial_max} core claims. Each claim carries its own confidence",
        '  and at least one evidence tag ("reasoning: ...", "web: <url>", '
        '"speculation: ...").',
        "- Record your initial crux_notes: what the disagreement will turn on.",
        "- Declare which framing interpretation you adopt as interpretation_used;",
        "  if you reject every listed interpretation, say so explicitly.",
        "- Declare what would change your mind.",
    ]


def _steelman_duties() -> list[str]:
    return [
        "You receive the anonymized positions and claims of your two peers. Your job",
        "is to represent each peer at their strongest, not to attack them.",
        "- For EACH peer label as you see them (Peer-1 and Peer-2), write exactly one entry.",
        "- restatement: the strongest, most charitable version of that peer's position",
        "  and core argument.",
        "- strongest_remaining_objection: the strongest objection you still believe",
        "  survives even after the charitable restatement.",
        "- Add crux_notes for the disagreements you now see.",
    ]


def _steelman_review_duties() -> list[str]:
    return [
        "You will see one peer's restatement of YOUR position. Judge whether it is faithful.",
        "- Set accurate = true if the restatement captures your position correctly.",
        "- If accurate = false, state precisely what is missing (missing:) and give a",
        "  correction. Be specific: name the point that was misread or omitted.",
    ]


def _cross_exam_duties(per_round_new: int) -> list[str]:
    return [
        "The anonymized ledger is attached. This round is adversarial review of the",
        "shared ledger, and the gate is mechanical. Do ALL of the following:",
        "1. Review EVERY open or contested claim authored by a peer: one entry each",
        "   (accept | rebut | hold) with a reason. 'rebut' needs a concrete reason.",
        "2. Respond to EVERY rebuttal against your own claims in rebuttal_responses,",
        "   or concede (concede = true).",
        "3. Optionally revise or withdraw your own claims (claim_ops: revise | withdraw).",
        f"   You may add at most {per_round_new} new claims (claim_ops op='add').",
        "4. If your position changed, set position_change.changed = true and attribute",
        "   it to specific claim/rebuttal IDs. Unattributed changes are invalid.",
        "5. Update crux_notes.",
        "6. Declare the gate: "
        "unaddressed_rebuttals, reviewed_all_open_claims, "
        "what_would_change_my_mind.",
    ]


def _final_duties(credence_enabled: bool) -> list[str]:
    duties = [
        "Give your final position after the full debate.",
        "- State your final position, premises, and confidence.",
        "- Write a one-sentence bottom_line.",
        "- Declare what would change your mind.",
        "- Set sign_ready = true to confirm you are ready to sign the verdict.",
    ]
    if credence_enabled:
        duties.append("- Include position.credence (numeric, 0..1).")
    return duties


def _endorse_duties() -> list[str]:
    return [
        "You see three anonymized final statements (S1, S2, S3). Rate each one.",
        "- Provide exactly 3 endorsements, one for each of S1, S2, S3.",
        "- rating: endorse | acceptable | reject.",
        "- reason: one line.",
    ]


def task_block(
    round_key: str,
    *,
    language: str,
    max_words: int,
    initial_max: int,
    per_round_new: int,
    credence_enabled: bool,
) -> str:
    """Per-round duties plus the REQUIRED OUTPUT FIELDS list."""
    kind, _, _ = _round_kind(round_key)
    lang = _language_name(language)
    display = _round_display(round_key, kind)

    intro = (
        f"Write all substantive content in {lang}. Keep each claim under "
        f"{max_words} words. JSON keys stay in English."
    )
    credence = _credence_clause(credence_enabled)

    if kind == "framing":
        duties = _framing_duties(credence_enabled)
        required = [
            "REQUIRED OUTPUT FIELDS (JSON keys in English):",
            "- agent: string",
            '- round: "framing"',
            "- framing.interpretations: list of 2-3 strings",
            "- framing.definitions: list of {term, definition}; at least one entry",
            "- framing.scope_notes: list of strings",
            "- framing.sub_questions: list of strings",
            "- framing.credence_applicable: boolean",
            "- chair_note_response: string (only if a chair note is present)",
        ]
    elif kind == "blind":
        duties = _blind_duties(initial_max)
        required = [
            "REQUIRED OUTPUT FIELDS (JSON keys in English):",
            "- agent: string",
            '- round: "blind"',
            "- position.statement: string",
            "- position.premises: list of strings",
            "- position.confidence: number in 0..1",
            "- position.credence: number in 0..1 "
            + ("(required)" if credence_enabled else "(omit; credence disabled)"),
            f"- claims: list of 3-{initial_max} objects, each "
            "{text, confidence, evidence: string[]}",
            "- crux_notes: list of {type, text} (optional but recommended)",
            "- gate.what_would_change_my_mind: non-empty string",
            "- chair_note_response: string (only if a chair note is present)",
        ]
    elif kind == "steelman":
        duties = _steelman_duties()
        required = [
            "REQUIRED OUTPUT FIELDS (JSON keys in English):",
            "- agent: string",
            '- round: "steelman"',
            "- steelman: exactly 2 entries, each "
            '{target_peer: "Peer-1" | "Peer-2", restatement, '
            "strongest_remaining_objection}",
            "- crux_notes: list of {type, text} (optional)",
        ]
    elif kind == "steelman_review":
        duties = _steelman_review_duties()
        required = [
            "REQUIRED OUTPUT FIELDS (JSON keys in English):",
            "- agent: string",
            '- round: "steelman_review"',
            "- steelman_review: exactly 1 entry "
            '{about_me_from_peer: "Peer-1" | "Peer-2", accurate: boolean, '
            "missing: string, correction: string}",
            "- chair_note_response: string (only if a chair note is present)",
        ]
    elif kind == "cross_exam":
        duties = _cross_exam_duties(per_round_new)
        required = [
            "REQUIRED OUTPUT FIELDS (JSON keys in English):",
            "- agent: string",
            '- round: "cross_exam"',
            "- reviews: one entry per peer open/contested claim "
            "{claim_id, verdict, reason, evidence}",
            "- rebuttal_responses: {rebuttal_id, response, concede} for each "
            "rebuttal on your claims",
            "- claim_ops: list of {op, claim_id, text, confidence, reason} "
            f"(optional; at most {per_round_new} 'add' ops)",
            "- position_change: {changed, attribution, explanation} "
            "(attribution required when changed = true)",
            "- crux_notes: list of {type, text}",
            "- gate.unaddressed_rebuttals: list of rebuttal IDs (should be [])",
            "- gate.reviewed_all_open_claims: true",
            "- gate.what_would_change_my_mind: non-empty string",
        ]
        if credence_enabled:
            required.append(
                "- position.credence: number in 0..1 (required; credence enabled)"
            )
        required.append(
            "- chair_note_response: string (only if a chair note is present)"
        )
    elif kind == "final":
        duties = _final_duties(credence_enabled)
        required = [
            "REQUIRED OUTPUT FIELDS (JSON keys in English):",
            "- agent: string",
            '- round: "final"',
            "- position.statement: string",
            "- position.premises: list of strings",
            "- position.confidence: number in 0..1",
            "- position.credence: number in 0..1 "
            + ("(required)" if credence_enabled else "(omit; credence disabled)"),
            "- position.bottom_line: non-empty one-sentence string",
            "- gate.what_would_change_my_mind: non-empty string",
            "- gate.sign_ready: true",
            "- chair_note_response: string (only if a chair note is present)",
        ]
    elif kind == "endorse":
        duties = _endorse_duties()
        required = [
            "REQUIRED OUTPUT FIELDS (JSON keys in English):",
            "- agent: string",
            '- round: "endorse"',
            "- endorsements: exactly 3 entries "
            '{statement_id: "S1" | "S2" | "S3", rating, reason}, '
            "covering S1, S2, S3 exactly once",
        ]
    else:  # pragma: no cover - _round_kind already rejects unknown keys
        raise ValueError(f"unknown round kind: {kind!r}")

    lines = [f"TASK — {display.upper()}", intro, credence, "", *duties, "", *required]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Output schema table
# ---------------------------------------------------------------------------

def round_schema(round_key: str) -> dict[str, str]:
    """Map field name -> short type/required annotation for the round."""
    kind, _, _ = _round_kind(round_key)

    common = {
        "agent": "string (required)",
        "round": f'"{kind}" (required)',
    }

    if kind == "framing":
        return {
            **common,
            "framing.interpretations": "string[] of length 2-3 (required)",
            "framing.definitions": "{term, definition}[] non-empty (required)",
            "framing.scope_notes": "string[] (optional)",
            "framing.sub_questions": "string[] (optional)",
            "framing.credence_applicable": "boolean (required)",
            "chair_note_response": "string (required if a chair note is present)",
        }
    if kind == "blind":
        return {
            **common,
            "position.statement": "string (required)",
            "position.premises": "string[] (required)",
            "position.confidence": "number 0..1 (required)",
            "position.credence": "number 0..1 (required when credence enabled)",
            "claims": "{text, confidence, evidence[]}[] of length 3..max (required)",
            "interpretation_used": "string (required; which framing interpretation you adopt)",
            "crux_notes": "{type, text, side_claims[]}[] (optional)",
            "gate.what_would_change_my_mind": "string non-empty (required)",
            "gate.unaddressed_rebuttals": "string[] (optional)",
            "gate.reviewed_all_open_claims": "boolean (optional)",
            "gate.sign_ready": "boolean (optional)",
            "chair_note_response": "string (required if a chair note is present)",
        }
    if kind == "steelman":
        return {
            **common,
            "steelman": "{target_peer, restatement, strongest_remaining_objection}"
            "[] of length exactly 2 (required)",
            "crux_notes": "{type, text, side_claims[]}[] (optional)",
        }
    if kind == "steelman_review":
        return {
            **common,
            "steelman_review": "{about_me_from_peer, accurate, missing, correction}"
            "[] of length exactly 1 (required)",
            "chair_note_response": "string (required if a chair note is present)",
        }
    if kind == "cross_exam":
        return {
            **common,
            "reviews": "{claim_id, verdict, reason, evidence[]}[] "
            "(required: one per peer open/contested claim)",
            "rebuttal_responses": "{rebuttal_id, response, concede}[] "
            "(required: one per rebuttal on your claims)",
            "claim_ops": "{op, claim_id, text, confidence, reason}[] "
            "(optional; bounded number of 'add' ops)",
            "position_change": "{changed, attribution[], explanation} "
            "(required when changed; attribution mandatory)",
            "crux_notes": "{type, text, side_claims[]}[] (optional)",
            "gate.unaddressed_rebuttals": "string[] (required; should be [])",
            "gate.reviewed_all_open_claims": "boolean (required; must be true)",
            "gate.what_would_change_my_mind": "string non-empty (required)",
            "position.credence": "number 0..1 (required when credence enabled)",
            "chair_note_response": "string (required if a chair note is present)",
        }
    if kind == "final":
        return {
            **common,
            "position.statement": "string (required)",
            "position.premises": "string[] (required)",
            "position.confidence": "number 0..1 (required)",
            "position.credence": "number 0..1 (required when credence enabled)",
            "position.bottom_line": "string non-empty (required)",
            "gate.what_would_change_my_mind": "string non-empty (required)",
            "gate.sign_ready": "boolean (required; must be true)",
            "chair_note_response": "string (required if a chair note is present)",
        }
    # endorse
    return {
        **common,
        "endorsements": "{statement_id, rating, reason}[] of length exactly 3 "
        "covering S1, S2, S3 (required)",
    }


# ---------------------------------------------------------------------------
# Minimal valid example per round
# ---------------------------------------------------------------------------

def _position_example(credence_enabled: bool, bottom_line: str = "") -> dict[str, Any]:
    position: dict[str, Any] = {
        "statement": "One concise, defensible position statement.",
        "premises": ["One stated premise the position rests on."],
        "confidence": 0.6,
    }
    if credence_enabled:
        position["credence"] = 0.6
    if bottom_line:
        position["bottom_line"] = bottom_line
    return position


def _gate_example(*, sign_ready: bool = False) -> dict[str, Any]:
    return {
        "unaddressed_rebuttals": [],
        "reviewed_all_open_claims": True,
        "what_would_change_my_mind": _GATE_WWCM,
        "sign_ready": sign_ready,
    }


def minimal_example(
    round_key: str,
    *,
    credence_enabled: bool = False,
) -> dict:
    """Return a minimal JSON object that structurally validates for the round.

    The frozen validator applies its credence check to every round, so when
    credence is enabled a ``position`` with a numeric ``credence`` is added even
    for rounds that otherwise do not use a position.
    """
    kind, response_round, _ = _round_kind(round_key)

    if kind == "framing":
        example: dict[str, Any] = {
            "agent": "DEBATER",
            "round": response_round,
            "framing": {
                "interpretations": [
                    "First interpretation of the question.",
                    "Second interpretation of the question.",
                ],
                "definitions": [
                    {"term": "key term", "definition": "a precise definition"}
                ],
                "scope_notes": ["What this debate covers."],
                "sub_questions": ["Which sub-question must be answered first?"],
                "credence_applicable": bool(credence_enabled),
            },
        }
    elif kind == "blind":
        example = {
            "agent": "DEBATER",
            "round": response_round,
            "interpretation_used": "i001",
            "position": _position_example(credence_enabled),
            "claims": [
                {
                    "text": "Core claim one.",
                    "confidence": 0.7,
                    "evidence": ["reasoning: a short justification."],
                },
                {
                    "text": "Core claim two.",
                    "confidence": 0.6,
                    "evidence": ["reasoning: a short justification."],
                },
                {
                    "text": "Core claim three.",
                    "confidence": 0.5,
                    "evidence": ["reasoning: a short justification."],
                },
            ],
            "crux_notes": [
                {
                    "type": "definition",
                    "text": "The dispute turns on how a key term is defined.",
                }
            ],
            "gate": _gate_example(),
        }
    elif kind == "steelman":
        example = {
            "agent": "DEBATER",
            "round": response_round,
            "steelman": [
                {
                    "target_peer": "Peer-1",
                    "restatement": "The strongest version of Peer-1's position.",
                    "strongest_remaining_objection": (
                        "The strongest objection that still survives."
                    ),
                },
                {
                    "target_peer": "Peer-2",
                    "restatement": "The strongest version of Peer-2's position.",
                    "strongest_remaining_objection": (
                        "The strongest objection that still survives."
                    ),
                },
            ],
            "crux_notes": [
                {"type": "value", "text": "One residual value disagreement."}
            ],
        }
    elif kind == "steelman_review":
        example = {
            "agent": "DEBATER",
            "round": response_round,
            "steelman_review": [
                {
                    "about_me_from_peer": "Peer-1",
                    "accurate": True,
                    "missing": "",
                    "correction": "",
                }
            ],
        }
    elif kind == "cross_exam":
        example = {
            "agent": "DEBATER",
            "round": response_round,
            "reviews": [
                {
                    "claim_id": "c001",
                    "verdict": "accept",
                    "reason": "Well-supported by the reasoning offered.",
                    "evidence": [],
                }
            ],
            "rebuttal_responses": [],
            "claim_ops": [],
            "position_change": {
                "changed": False,
                "attribution": [],
                "explanation": "",
            },
            "crux_notes": [],
            "gate": _gate_example(),
        }
    elif kind == "final":
        example = {
            "agent": "DEBATER",
            "round": response_round,
            "position": _position_example(
                credence_enabled, bottom_line="My one-sentence bottom line."
            ),
            "gate": _gate_example(sign_ready=True),
        }
    else:  # endorse
        example = {
            "agent": "DEBATER",
            "round": response_round,
            "endorsements": [
                {
                    "statement_id": "S1",
                    "rating": "endorse",
                    "reason": "Closest to my final position.",
                },
                {
                    "statement_id": "S2",
                    "rating": "acceptable",
                    "reason": "Reasonable, though not my view.",
                },
                {
                    "statement_id": "S3",
                    "rating": "reject",
                    "reason": "Its central premise conflicts with mine.",
                },
            ],
        }

    if credence_enabled and "position" not in example:
        example["position"] = _position_example(True)
    return example


# ---------------------------------------------------------------------------
# Briefing assembly
# ---------------------------------------------------------------------------

def _render_schema_table(round_key: str) -> str:
    lines = [
        "OUTPUT SCHEMA",
        "| Field | Type / requirement |",
        "| --- | --- |",
    ]
    for field, annotation in round_schema(round_key).items():
        lines.append(f"| `{field}` | {annotation} |")
    return "\n".join(lines)


def build_briefing_md(
    *,
    round_key: str,
    letter: str,
    language: str,
    max_words: int,
    framing_block: str,
    ledger_md: str,
    own_state_md: str,
    chair_note_md: str,
    extra_md: str = "",
    topic: str = "",
    persona: str = "",
    initial_max: int | None = None,
    per_round_new: int | None = None,
    credence_enabled: bool | None = None,
) -> str:
    """Assemble the deterministic briefing document for one agent and round.

    ``topic`` and ``persona`` render near the top of every briefing (including
    R-1). ``persona`` is expected to be the viewer's own resolved persona; when
    personas are disabled the caller passes the neutral persona. The final three
    keyword arguments are optional and default to the frozen config values; they
    let callers pass the run-specific claim limits and credence flag without
    changing the documented call shape.
    """
    kind, _, _ = _round_kind(round_key)
    limits = ClaimLimits()
    resolved_initial = limits.initial if initial_max is None else initial_max
    resolved_new = limits.per_round_new if per_round_new is None else per_round_new
    resolved_credence = bool(credence_enabled)

    display = _round_display(round_key, kind)
    response_name = f"response_{_file_suffix(round_key)}.json"

    parts = [
        "DEBATE TOPIC\n" + (topic.strip() or "_(none)_"),
        "YOUR ROLE\n" + (persona.strip() or "_(none)_"),
        shared_rules(letter, display, language, max_words),
        task_block(
            round_key,
            language=language,
            max_words=max_words,
            initial_max=resolved_initial,
            per_round_new=resolved_new,
            credence_enabled=resolved_credence,
        ),
        "FRAMING / CONTEXT\n" + (framing_block.strip() or "_(none)_"),
        "CURRENT ANONYMIZED LEDGER\n" + (ledger_md.strip() or "_(none)_"),
        "YOUR PRIOR POSITION AND UNADDRESSED REBUTTALS\n"
        + (own_state_md.strip() or "_(none)_"),
    ]
    if chair_note_md.strip():
        parts.append("CHAIR NOTE\n" + chair_note_md.strip())
    if extra_md.strip():
        parts.append("ADDITIONAL MATERIAL\n" + extra_md.strip())

    example_json = json.dumps(
        minimal_example(round_key, credence_enabled=resolved_credence),
        indent=2,
        ensure_ascii=False,
        sort_keys=True,
    )
    parts.append(_render_schema_table(round_key))
    parts.append("MINIMAL JSON EXAMPLE\n```json\n" + example_json + "\n```")
    parts.append(
        "FINAL INSTRUCTION\n"
        f"Write your structured response to {response_name} in the current "
        "directory, following the schema above exactly. Output one JSON object "
        "and nothing else."
    )
    return "\n\n".join(parts).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Short runner instructions
# ---------------------------------------------------------------------------

def pointer_instruction(
    round_key: str,
    briefing_name: str,
    ledger_view_name: str,
    response_name: str,
) -> str:
    """First-attempt instruction: read inputs, write the response file."""
    _round_kind(round_key)
    return (
        f"Read {briefing_name} and {ledger_view_name} in the current directory, "
        f"follow the briefing exactly, and write your structured response to "
        f"{response_name}."
    )


def repair_instruction(
    round_key: str,
    response_name: str,
    errors: list[str],
) -> str:
    """Repair instruction: list concrete errors, demand a full JSON rewrite."""
    _, response_round, _ = _round_kind(round_key)
    bullets = "\n".join(f"- {error}" for error in errors)
    if not bullets:
        bullets = "- The previous response did not match the required schema."
    return (
        f"Your previous response for round {round_key} ({response_round}) could "
        f"not be accepted. Fix every problem listed below:\n{bullets}\n\n"
        f"Rewrite {response_name} now as a complete, valid JSON object that "
        "matches the required schema. Output the full JSON only: no prose, no "
        "markdown fences, no explanations."
    )


def rebuild_instruction(
    round_key: str,
    briefing_name: str,
    ledger_view_name: str,
    response_name: str,
) -> str:
    """Session-lost instruction: recover state from files and continue."""
    _round_kind(round_key)
    return (
        f"The previous session for round {round_key} was lost. Read "
        f"{briefing_name} and {ledger_view_name} in the current directory to "
        "recover the debate state, continue the debate from where it left off, "
        f"and write your full structured response to {response_name}. Output "
        "the complete JSON object only: no prose, no markdown fences."
    )


# ---------------------------------------------------------------------------
# Length limiting
# ---------------------------------------------------------------------------

def truncate_words(text: str, max_words: int) -> str:
    """Whitespace-trim Latin text to ``max_words``; CJK text to 2x characters.

    Never returns an empty string for non-empty input.
    """
    if not text:
        return text

    if max_words < 1:
        words = text.split()
        return words[0] if words else text

    if _CJK_RE.search(text):
        limit = max(1, max_words * 2)
        return text if len(text) <= limit else text[:limit]

    words = text.split()
    if len(words) <= max_words:
        return text
    return " ".join(words[:max_words])
