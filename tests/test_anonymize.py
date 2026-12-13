"""Isolation/anonymization tests for ``debate_arena.anonymize``.

These tests are deliberately strict: they build a ledger whose every text field
is stuffed with *every* forbidden token (model ids, provider, model families,
agent letters, peer personas) and then assert — per viewer — that the rendered
ledger view contains none of them and never uses an internal author name as a
label.
"""

from __future__ import annotations

import json
import re

import pytest

from debate_arena.anonymize import (
    PEER_LABELS,
    LeakError,
    assert_no_leak,
    build_ledger_view,
    forbidden_tokens,
    invert_map,
    peer_map,
    redact_text,
)
from debate_arena.config import AgentConfig, Config, NEUTRAL_PERSONA
from debate_arena.models import (
    ChairNote,
    Claim,
    Crux,
    Framing,
    Ledger,
    Position,
    Rebuttal,
    Review,
)
from debate_arena.protocol.rounds import RoundExtras, build_round_material, round_sequence

AGENTS = ("A", "B", "C")

PERSONAS = {
    "A": "analytic-philosopher-secret-alpha",
    "B": "pragmatist-secret-beta",
    "C": "skeptic-secret-gamma",
}


def make_config() -> Config:
    return Config(
        agents=[
            AgentConfig(
                name="A",
                model="opencode-go/deepseek-v4.1-flash",
                persona=PERSONAS["A"],
            ),
            AgentConfig(
                name="B",
                model="opencode-go/glm-5.3-flash",
                persona=PERSONAS["B"],
            ),
            AgentConfig(
                name="C",
                model="opencode-go/qwen3.8-flash",
                persona=PERSONAS["C"],
            ),
        ]
    )


def secret_text() -> str:
    """A single string containing every forbidden token for every viewer."""
    return (
        "A B C declare: opencode opencode-go oh-my-openagent "
        "opencode-go/deepseek-v4.1-flash opencode-go/glm-5.3-flash "
        "opencode-go/qwen3.8-flash deepseek glm qwen "
        "analytic-philosopher-secret-alpha pragmatist-secret-beta "
        "skeptic-secret-gamma"
    )


def make_ledger() -> Ledger:
    text = secret_text()
    claims = [
        Claim(
            id="c001",
            author="A",
            text=text,
            confidence=0.6,
            status="open",
            created_round=1,
            updated_round=2,
            reviews=[
                Review(
                    reviewer="B",
                    claim_id="c001",
                    verdict="rebut",
                    reason=text,
                    evidence=[text],
                )
            ],
            rebuttals=[
                Rebuttal(
                    id="r001",
                    claim_id="c001",
                    author="B",
                    reason=text,
                    evidence=[text],
                    addressed=False,
                    conceded=False,
                    created_round=1,
                )
            ],
        ),
        Claim(
            id="c002",
            author="B",
            text=text,
            confidence=0.5,
            status="accepted",
            created_round=1,
            updated_round=2,
            reviews=[
                Review(
                    reviewer="A",
                    claim_id="c002",
                    verdict="accept",
                    reason=text,
                    evidence=[text],
                )
            ],
        ),
        Claim(
            id="c003",
            author="C",
            text=text,
            confidence=0.4,
            status="withdrawn",
            created_round=1,
            updated_round=2,
        ),
    ]
    positions = {
        agent: Position(
            statement=text,
            premises=[text],
            confidence=0.5,
            credence=0.5,
            bottom_line=text,
        )
        for agent in AGENTS
    }
    cruxes = [Crux(id="C1", type="definition", description=text, side_claims=["c001", text])]
    chair_notes = [ChairNote(id="n001", round=4, text=text)]
    return Ledger(
        topic="T",
        language="en",
        credence_enabled=True,
        framing=Framing(question="Q?"),
        claims=claims,
        positions=positions,
        cruxes=cruxes,
        chair_notes=chair_notes,
    )


def test_peer_map_stable_and_symmetric() -> None:
    agents = list(AGENTS)
    a_map = peer_map(agents, "A")
    b_map = peer_map(agents, "B")

    assert a_map == {"B": "Peer-1", "C": "Peer-2"}
    assert b_map == {"A": "Peer-1", "C": "Peer-2"}

    # Stable across repeated calls.
    assert peer_map(agents, "A") == a_map
    assert peer_map(agents, "B") == b_map

    # Viewer is excluded; relative order of the remaining agents is preserved.
    for viewer in agents:
        mapping = peer_map(agents, viewer)
        assert viewer not in mapping
        assert list(mapping) == [agent for agent in agents if agent != viewer]
        assert set(mapping.values()) == set(PEER_LABELS)

    # Inverse-consistent.
    assert invert_map(a_map) == {"Peer-1": "B", "Peer-2": "C"}
    assert invert_map(b_map) == {"Peer-1": "A", "Peer-2": "C"}

    # Symmetric: the same pair keeps Peer-1 as the first non-viewer agent.
    assert a_map["B"] == "Peer-1"
    assert b_map["A"] == "Peer-1"


def test_peer_labels_per_viewer() -> None:
    assert PEER_LABELS == ("Peer-1", "Peer-2")
    config = make_config()
    names = [agent.name for agent in config.agents]

    per_viewer = {}
    for viewer in names:
        mapping = peer_map(names, viewer)
        assert sorted(mapping.values()) == list(PEER_LABELS)
        assert set(mapping) == set(names) - {viewer}
        per_viewer[viewer] = mapping

    # Each viewer gets its own stable labelling of the other two.
    assert per_viewer["A"]["B"] == "Peer-1"
    assert per_viewer["A"]["C"] == "Peer-2"
    assert per_viewer["B"]["A"] == "Peer-1"
    assert per_viewer["B"]["C"] == "Peer-2"
    assert per_viewer["C"]["A"] == "Peer-1"
    assert per_viewer["C"]["B"] == "Peer-2"


def test_no_model_or_provider_in_view() -> None:
    config = make_config()
    ledger = make_ledger()
    names = [agent.name for agent in config.agents]

    forbidden_terms = {"opencode", "oh-my-openagent", "deepseek", "glm", "qwen"}
    for agent in config.agents:
        forbidden_terms.add(agent.model)
        forbidden_terms.add(agent.model.split("/", 1)[0])

    for viewer in names:
        view = build_ledger_view(
            ledger, viewer, peer_map(names, viewer), "R2", config=config
        )
        serialized = json.dumps(view, ensure_ascii=False)
        for term in forbidden_terms:
            assert term.lower() not in serialized.lower(), (viewer, term)
        # Also via the redaction contract primitive.
        assert_no_leak(serialized, forbidden_terms)


def test_no_internal_letters_or_persona() -> None:
    config = make_config()
    ledger = make_ledger()
    names = [agent.name for agent in config.agents]

    for viewer in names:
        view = build_ledger_view(
            ledger, viewer, peer_map(names, viewer), "R2", config=config
        )
        serialized = json.dumps(view, ensure_ascii=False)

        # Everything the viewer must not see is redacted.
        assert_no_leak(serialized, forbidden_tokens(config, viewer))

        for other in names:
            if other == viewer:
                continue
            # Peer persona full text never appears.
            assert PERSONAS[other] not in serialized
            # Peer internal letter never appears as a standalone word.
            pattern = rf"(?<!\w){re.escape(other)}(?!\w)"
            assert re.search(pattern, serialized) is None, (viewer, other)


def test_agent_authored_text_redacted() -> None:
    config = make_config()
    ledger = make_ledger()
    names = [agent.name for agent in config.agents]

    for viewer in names:
        forbidden = forbidden_tokens(config, viewer)
        view = build_ledger_view(
            ledger, viewer, peer_map(names, viewer), "R2", config=config
        )

        for claim in view["claims"]:
            assert_no_leak(claim["text"], forbidden)
            for review in claim["reviews"]:
                assert_no_leak(review["reason"], forbidden)
                for item in review["evidence"]:
                    assert_no_leak(item, forbidden)
            for rebuttal in claim["rebuttals"]:
                assert_no_leak(rebuttal["reason"], forbidden)
                for item in rebuttal["evidence"]:
                    assert_no_leak(item, forbidden)

        for crux in view["cruxes"]:
            assert_no_leak(crux["description"], forbidden)
            for side in crux["side_claims"]:
                assert_no_leak(side, forbidden)

        for note in view["chair_notes"]:
            assert_no_leak(note["text"], forbidden)

        position = view["your_last_position"]
        assert position is not None
        assert_no_leak(position["statement"], forbidden)
        for premise in position["premises"]:
            assert_no_leak(premise, forbidden)
        assert_no_leak(position["bottom_line"], forbidden)

        for item in view["unaddressed_rebuttals_on_you"]:
            assert_no_leak(item["reason"], forbidden)
            for evidence in item["evidence"]:
                assert_no_leak(evidence, forbidden)

        # Redaction actually happened: every claim carried the secret payload.
        assert all("[redacted]" in claim["text"] for claim in view["claims"])


def test_ledger_view_excludes_internal_authors() -> None:
    config = make_config()
    ledger = make_ledger()
    names = [agent.name for agent in config.agents]
    allowed = {"You", *PEER_LABELS}

    for viewer in names:
        mapping = peer_map(names, viewer)
        view = build_ledger_view(ledger, viewer, mapping, "R2", config=config)
        assert view["viewer"] == "You"

        for claim in view["claims"]:
            assert claim["author"] in allowed
            for review in claim["reviews"]:
                assert review["reviewer"] in allowed
            for rebuttal in claim["rebuttals"]:
                assert rebuttal["author"] in allowed

        # Own claims render as "You"; peers render as this viewer's labels.
        for claim in ledger.claims:
            rendered = next(c for c in view["claims"] if c["id"] == claim.id)
            if claim.author == viewer:
                assert rendered["author"] == "You"
            else:
                assert rendered["author"] == mapping[claim.author]

        # No raw internal agent name is ever used as an author label.
        authors = {claim["author"] for claim in view["claims"]}
        assert authors.issubset(allowed)
        assert not (authors & set(names))


def test_redact_text_whole_word_and_case_rules() -> None:
    # Single-character agent letters are whole-word and case-sensitive.
    assert redact_text("a cat A dog AB", {"A"}) == "a cat [redacted] dog AB"
    # Multi-character tokens are case-insensitive substrings.
    assert redact_text("DeepSeek and deepseek", {"deepseek"}) == (
        "[redacted] and [redacted]"
    )
    # Longest first: a model id is not shredded by its own family token.
    assert redact_text(
        "opencode-go/deepseek-v4.1-flash", {"deepseek", "opencode-go/deepseek-v4.1-flash"}
    ) == "[redacted]"


def test_assert_no_leak_raises_listing_token() -> None:
    with pytest.raises(LeakError) as excinfo:
        assert_no_leak("the GLM model", {"glm"})
    assert "glm" in str(excinfo.value)

    with pytest.raises(LeakError):
        assert_no_leak("agent A spoke", {"A"})

    # No false positive on a word merely containing the letter.
    assert_no_leak("agent Alpha spoke", {"A"})


# ---------------------------------------------------------------------------
# Briefing content: topic, own persona, and no peer leaks (B1/B2/N3)
# ---------------------------------------------------------------------------

BRIEFING_TOPIC = "Should public libraries receive stable public funding?"


def _briefing_ledger(topic: str = BRIEFING_TOPIC) -> Ledger:
    return Ledger(
        topic=topic,
        language="en",
        credence_enabled=False,
        framing=Framing(question=topic),
    )


def _briefing_extras(agents: list[str]) -> RoundExtras:
    """Extras required by R1b and R-endorse, all leak-free for every viewer."""
    return RoundExtras(
        steelman_review_payload={
            agent: {"about_me_from_peer": "Peer-1", "accurate": True}
            for agent in agents
        },
        final_statements={
            "S1": {"statement": "Statement one goes here.", "bottom_line": "Bottom line one."},
            "S2": {"statement": "Statement two goes here.", "bottom_line": "Bottom line two."},
            "S3": {"statement": "Statement three goes here.", "bottom_line": "Bottom line three."},
        },
    )


def _all_materials(config: Config) -> dict[str, dict]:
    ledger = _briefing_ledger()
    agents = [agent.name for agent in config.agents]
    extras = _briefing_extras(agents)
    return {
        round_key: build_round_material(round_key, ledger, config, "en", extras)
        for round_key in round_sequence(2)
    }


def _distinct_persona_config() -> Config:
    return Config(
        personas=True,
        agents=[
            AgentConfig(
                name="A",
                model="opencode-go/deepseek-v4.1-flash",
                persona="analytic-philosopher-alpha",
            ),
            AgentConfig(
                name="B",
                model="opencode-go/glm-5.3-flash",
                persona="pragmatist-beta",
            ),
            AgentConfig(
                name="C",
                model="opencode-go/qwen3.8-flash",
                persona="skeptic-gamma",
            ),
        ],
    )


def _neutral_persona_config() -> Config:
    # Additional coverage with multi-character agent names (the default A/B/C
    # names are covered by test_trusted_topic_and_neutral_persona_survive_agent_letters).
    return Config(
        personas=False,
        agents=[
            AgentConfig(
                name="Alpha",
                model="opencode-go/deepseek-v4.1-flash",
                persona="original-alpha-persona",
            ),
            AgentConfig(
                name="Beta",
                model="opencode-go/glm-5.3-flash",
                persona="original-beta-persona",
            ),
            AgentConfig(
                name="Gamma",
                model="opencode-go/qwen3.8-flash",
                persona="original-gamma-persona",
            ),
        ],
    )


def test_briefings_include_topic_and_own_persona() -> None:
    config = _distinct_persona_config()
    personas = {agent.name: agent.persona for agent in config.agents}
    materials = _all_materials(config)

    for round_key, per_agent in materials.items():
        for viewer, material in per_agent.items():
            briefing = material.briefing_md
            assert BRIEFING_TOPIC in briefing, (round_key, viewer, "topic")
            assert personas[viewer] in briefing, (round_key, viewer, "own persona")
            for peer in config.agents:
                if peer.name == viewer:
                    continue
                assert peer.persona not in briefing, (round_key, viewer, peer.name)

    neutral_config = _neutral_persona_config()
    neutral_materials = _all_materials(neutral_config)
    for round_key, per_agent in neutral_materials.items():
        for viewer, material in per_agent.items():
            briefing = material.briefing_md
            assert BRIEFING_TOPIC in briefing, (round_key, viewer, "topic")
            assert NEUTRAL_PERSONA in briefing, (round_key, viewer, "neutral persona")
            for original in neutral_config.agents:
                assert original.persona not in briefing, (
                    round_key,
                    viewer,
                    original.name,
                )


def test_trusted_topic_and_neutral_persona_survive_agent_letters() -> None:
    config = Config()
    config.personas = False
    topic = "A just society requires free will; plan B is not enough; option C fails"
    ledger = _briefing_ledger(topic)
    extras = _briefing_extras([agent.name for agent in config.agents])

    for round_key in round_sequence(2):
        per_agent = build_round_material(round_key, ledger, config, "en", extras)
        for viewer, material in per_agent.items():
            assert topic in material.briefing_md, (round_key, viewer, "topic")
            assert NEUTRAL_PERSONA in material.briefing_md, (
                round_key,
                viewer,
                "neutral persona",
            )
            framing = material.ledger_view.get("framing")
            if framing is not None:
                assert framing["question"] == topic, (round_key, viewer, "framing")


def test_briefings_have_no_peer_leaks() -> None:
    config = _distinct_persona_config()
    materials = _all_materials(config)

    for round_key, per_agent in materials.items():
        for viewer, material in per_agent.items():
            forbidden = forbidden_tokens(config, viewer)
            assert_no_leak(material.briefing_md, forbidden)
            assert_no_leak(
                json.dumps(material.ledger_view, ensure_ascii=False), forbidden
            )
