"""Anonymization: peer labels, forbidden-token sets, redaction, ledger views.

Isolation rule (BUILD_PROMPT.md sections 4 and 6, contract section 5): a debater
must only ever see peers as ``Peer-1`` / ``Peer-2`` and must never see a model
id, provider, internal agent letter, or peer persona. This module owns:

* the per-viewer stable peer mapping (:func:`peer_map`, :func:`invert_map`),
* the forbidden-token set (:func:`forbidden_tokens`),
* the redaction/assert primitives (:func:`redact_text`, :func:`assert_no_leak`),
* the anonymized ledger projection (:func:`build_ledger_view`).

Only stdlib + pydantic models/config are used; this module must stay import-safe
(no printing, no side effects at import).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from .config import Config
from .models import Ledger

PEER_LABELS: tuple[str, str] = ("Peer-1", "Peer-2")

# Always-forbidden literals: the harness/model-provider vocabulary must never
# surface in any peer-visible text, regardless of which agents are configured.
_ALWAYS_FORBIDDEN: frozenset[str] = frozenset({"opencode", "oh-my-openagent"})

# Fallback used only if a claim/review/rebuttal references an author that is not
# the viewer and not present in the mapping (should not happen with exactly 3
# agents, but must never leak the internal name).
_UNKNOWN_AUTHOR_LABEL = PEER_LABELS[-1]


class LeakError(ValueError):
    """Raised by :func:`assert_no_leak` when forbidden tokens remain in text."""


# ---------------------------------------------------------------------------
# Peer mapping
# ---------------------------------------------------------------------------

def peer_map(agents: Sequence[str], viewer: str) -> dict[str, str]:
    """Map every agent except ``viewer`` to Peer-1/Peer-2 in config order.

    Stable for a given viewer: the remaining agents keep their relative order,
    so the first other agent is always ``Peer-1``.
    """
    others = [agent for agent in agents if agent != viewer]
    return {agent: PEER_LABELS[index] for index, agent in enumerate(others)}


def invert_map(mapping: dict[str, str]) -> dict[str, str]:
    """Invert ``{agent: label}`` into ``{label: agent}``."""
    return {label: agent for agent, label in mapping.items()}


# ---------------------------------------------------------------------------
# Forbidden tokens
# ---------------------------------------------------------------------------

def _model_family(model: str) -> str:
    """Leading alphabetic run of the model basename ("qwen3.8" -> "qwen")."""
    basename = model.rsplit("/", 1)[-1]
    match = re.match(r"[A-Za-z]+", basename)
    return match.group(0) if match else ""


def forbidden_tokens(config: Config, viewer: str | None = None) -> set[str]:
    """Collect every string that must be redacted from ``viewer``'s view.

    Includes (with ``None`` meaning "include everyone"):

    * every agent model id, its provider prefix (before ``/``), and its model
      family token (leading alphabetic run of the basename);
    * the always-forbidden literals ``opencode`` / ``oh-my-openagent``;
    * every *other* agent's name and full persona text. When ``viewer`` is
      ``None`` the viewer's own name/persona are included too.

    Model ids/providers/families are always included for every agent (a view
    must not leak any model identity, not even the viewer's own).
    """
    tokens: set[str] = set(_ALWAYS_FORBIDDEN)

    for agent in config.agents:
        model = (agent.model or "").strip()
        if model:
            tokens.add(model)
            provider = model.split("/", 1)[0].strip()
            if provider:
                tokens.add(provider)
            family = _model_family(model)
            if family:
                tokens.add(family)

        if viewer is not None and agent.name == viewer:
            continue
        if agent.name:
            tokens.add(agent.name)
        if agent.persona:
            tokens.add(agent.persona)

    tokens.discard("")
    return tokens


# ---------------------------------------------------------------------------
# Redaction + leak assertion
# ---------------------------------------------------------------------------

def _single_char_pattern(token: str) -> str:
    """Whole-word, case-sensitive regex for a single-character token."""
    return rf"(?<!\w){re.escape(token)}(?!\w)"


def redact_text(text: str, forbidden: Iterable[str]) -> str:
    """Redact forbidden tokens from ``text``.

    * Multi-character tokens are replaced case-insensitively with
      ``[redacted]`` (longest first, so a model id is not partially shredded by
      its own provider/family token).
    * Single-character tokens (agent letters such as ``A``) are replaced only as
      whole words and case-sensitively, so ``A`` does not destroy every word
      containing ``a``.
    """
    if text is None:  # defensive: untyped callers may pass None
        return ""

    tokens = [token for token in forbidden if token]
    multi = sorted({token for token in tokens if len(token) > 1}, key=len, reverse=True)
    result = text
    for token in multi:
        result = re.sub(re.escape(token), "[redacted]", result, flags=re.IGNORECASE)

    single = sorted({token for token in tokens if len(token) == 1})
    for token in single:
        result = re.sub(_single_char_pattern(token), "[redacted]", result)

    return result


def assert_no_leak(text: str, forbidden: Iterable[str]) -> None:
    """Raise :class:`LeakError` listing every forbidden token still present."""
    if text is None:
        return

    offending: list[str] = []
    for token in {token for token in forbidden if token}:
        if len(token) > 1:
            if re.search(re.escape(token), text, flags=re.IGNORECASE):
                offending.append(token)
        elif re.search(_single_char_pattern(token), text):
            offending.append(token)

    if offending:
        listed = ", ".join(repr(token) for token in sorted(offending))
        raise LeakError(f"leaked forbidden token(s): {listed}")


# ---------------------------------------------------------------------------
# Ledger view
# ---------------------------------------------------------------------------

def build_ledger_view(
    ledger: Ledger,
    viewer: str,
    mapping: dict[str, str],
    round_key: str,
    config: Config | None = None,
) -> dict:
    """Project ``ledger`` into the anonymized schema for ``viewer``.

    ``config`` supplies the forbidden-token set; when omitted, the built-in
    default :class:`Config` is used (the frozen public signature keeps four
    positional arguments, with ``config`` as an optional keyword extension for
    callers/tests that use a custom agent configuration).

    Every text field — claim text, review/rebuttal reasons and evidence, crux
    descriptions and side-claims, the viewer's own position, and chair notes —
    passes through :func:`redact_text` with
    ``forbidden_tokens(config, viewer)``.
    """
    cfg = config if config is not None else Config()
    forbidden = forbidden_tokens(cfg, viewer)

    def label(agent: str) -> str:
        if agent == viewer:
            return "You"
        return mapping.get(agent, _UNKNOWN_AUTHOR_LABEL)

    def red(text: str) -> str:
        return redact_text(text, forbidden)

    def red_list(items: Iterable[str]) -> list[str]:
        return [red(item) for item in items]

    claims_out: list[dict] = []
    for claim in ledger.claims:
        claims_out.append(
            {
                "id": claim.id,
                "author": label(claim.author),
                "text": red(claim.text),
                "confidence": claim.confidence,
                "status": claim.status,
                "reviews": [
                    {
                        "reviewer": label(review.reviewer),
                        "verdict": review.verdict,
                        "reason": red(review.reason),
                        "evidence": red_list(review.evidence),
                    }
                    for review in claim.reviews
                ],
                "rebuttals": [
                    {
                        "id": rebuttal.id,
                        "author": label(rebuttal.author),
                        "reason": red(rebuttal.reason),
                        "evidence": red_list(rebuttal.evidence),
                        "addressed": rebuttal.addressed,
                        "conceded": rebuttal.conceded,
                    }
                    for rebuttal in claim.rebuttals
                ],
            }
        )

    cruxes_out: list[dict] = [
        {
            "id": crux.id,
            "type": crux.type,
            "description": red(crux.description),
            "side_claims": red_list(crux.side_claims),
        }
        for crux in ledger.cruxes
    ]

    position = ledger.positions.get(viewer)
    your_last_position: dict | None = None
    if position is not None:
        your_last_position = {
            "statement": red(position.statement),
            "premises": red_list(position.premises),
            "confidence": position.confidence,
            "credence": position.credence,
            "bottom_line": red(position.bottom_line),
        }

    unaddressed_rebuttals: list[dict] = []
    for claim in ledger.claims:
        if claim.author != viewer or claim.status == "withdrawn":
            continue
        for rebuttal in claim.rebuttals:
            if rebuttal.addressed or rebuttal.conceded:
                continue
            unaddressed_rebuttals.append(
                {
                    "id": rebuttal.id,
                    "claim_id": rebuttal.claim_id,
                    "reason": red(rebuttal.reason),
                    "evidence": red_list(rebuttal.evidence),
                }
            )

    chair_notes_out: list[dict] = [
        {"id": note.id, "round": note.round, "text": red(note.text)}
        for note in ledger.chair_notes
    ]

    return {
        "viewer": "You",
        "language": ledger.language,
        "round": round_key,
        "credence_enabled": ledger.credence_enabled,
        "claims": claims_out,
        "cruxes": cruxes_out,
        "your_last_position": your_last_position,
        "unaddressed_rebuttals_on_you": unaddressed_rebuttals,
        "chair_notes": chair_notes_out,
    }
