"""Unit tests for debate_arena.config (contract section 16 names)."""

from __future__ import annotations

import pytest

from debate_arena.config import (
    DEFAULT_AGENTS,
    NEUTRAL_PERSONA,
    AgentConfig,
    Config,
    ConfigError,
    ConfigOverrides,
    detect_language,
    effective_cross_rounds,
    load_config,
    personas_for,
    resolve_credence,
    resolve_language,
    validate_config,
)


def test_defaults_exact_spec() -> None:
    cfg = load_config(None, ConfigOverrides())

    assert cfg.language == "auto"
    assert cfg.personas is True
    assert cfg.credence == "auto"
    assert cfg.human_gate == "after_steelman"

    assert cfg.rounds.cross_exam == 3
    assert cfg.rounds.max_steelman_retries == 2
    assert cfg.rounds.max_total_rounds == 12

    assert cfg.claim_limits.initial == 8
    assert cfg.claim_limits.per_round_new == 2
    assert cfg.claim_limits.max_words == 120

    assert cfg.timeout_s == 600
    assert cfg.max_repair_retries == 2
    assert cfg.out_dir == "runs"

    assert [agent.name for agent in cfg.agents] == ["A", "B", "C"]
    assert [agent.model for agent in cfg.agents] == [
        "opencode-go/deepseek-v4.1-flash",
        "opencode-go/glm-5.3-flash",
        "opencode-go/qwen3.8-flash",
    ]
    assert cfg.agents[0].persona == "严谨的分析哲学家；优先概念区分与逻辑一致性"
    assert cfg.agents[1].persona == "实用主义/后果导向；优先现实后果与权衡"
    assert cfg.agents[2].persona == "怀疑论者/反例制造者；优先攻击未经验证的假定"
    assert all(agent.variant is None for agent in cfg.agents)

    assert effective_cross_rounds(cfg) == 3
    assert validate_config(cfg) == []


def test_yaml_overrides_defaults(tmp_path) -> None:
    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text(
        "language: en\n"
        "rounds:\n"
        "  cross_exam: 1\n"
        "claim_limits:\n"
        "  initial: 5\n"
        "agents:\n"
        "  - {name: X, model: 'provider/m1', persona: p1}\n"
        "  - {name: Y, model: 'provider/m2', persona: p2}\n"
        "  - {name: Z, model: 'provider/m3', persona: p3}\n",
        encoding="utf-8",
    )

    cfg = load_config(yaml_path, ConfigOverrides())

    assert cfg.language == "en"
    assert cfg.rounds.cross_exam == 1
    # Deep merge: unspecified nested keys keep their defaults.
    assert cfg.rounds.max_steelman_retries == 2
    assert cfg.rounds.max_total_rounds == 12
    assert cfg.claim_limits.initial == 5
    assert cfg.claim_limits.per_round_new == 2
    assert cfg.claim_limits.max_words == 120
    # Agents list is replaced wholesale.
    assert [agent.name for agent in cfg.agents] == ["X", "Y", "Z"]
    assert [agent.model for agent in cfg.agents] == [
        "provider/m1",
        "provider/m2",
        "provider/m3",
    ]


def test_cli_overrides_beat_yaml(tmp_path) -> None:
    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text(
        "personas: true\n"
        "credence: never\n"
        "human_gate: none\n"
        "rounds:\n"
        "  cross_exam: 2\n",
        encoding="utf-8",
    )

    overrides = ConfigOverrides(
        no_personas=True,
        credence="always",
        human_gate="before_final",
        cross_rounds=1,
    )
    cfg = load_config(yaml_path, overrides)

    assert cfg.personas is False
    assert cfg.credence == "always"
    assert cfg.human_gate == "before_final"
    assert cfg.rounds.cross_exam == 1


def test_language_auto_detects_cjk() -> None:
    assert detect_language("自由意志是否存在？") == "zh"
    assert detect_language("中文字符") == "zh"
    assert detect_language("Does free will exist?") == "en"
    # Mostly-Latin text with a stray CJK character stays below the 20% threshold.
    assert detect_language("hello world 中") == "en"
    # Empty / whitespace-only input defaults to English.
    assert detect_language("") == "en"
    assert detect_language("   ") == "en"

    cfg = Config(language="auto")
    assert resolve_language(cfg, "决定论与自由意志") == "zh"
    assert resolve_language(cfg, "determinism and free will") == "en"


def test_language_explicit_passthrough() -> None:
    cfg_en = Config(language="en")
    assert resolve_language(cfg_en, "自由意志是否存在？") == "en"

    cfg_zh = Config(language="zh")
    assert resolve_language(cfg_zh, "Does free will exist?") == "zh"
    assert resolve_language(cfg_zh, "任意") == "zh"


def test_credence_auto_majority() -> None:
    assert resolve_credence("auto", [True, True, False]) is True
    assert resolve_credence("auto", [True, False, False]) is False
    assert resolve_credence("auto", [True, True, True]) is True
    assert resolve_credence("auto", [False, False, False]) is False
    assert resolve_credence("auto", []) is False


def test_credence_forced() -> None:
    assert resolve_credence("always", [False, False, False]) is True
    assert resolve_credence("never", [True, True, True]) is False


def test_personas_false_neutral_role() -> None:
    neutral_cfg = Config(personas=False)
    neutral_views = personas_for(neutral_cfg)

    assert len(neutral_views) == 3
    assert [view.name for view in neutral_views] == ["A", "B", "C"]
    assert [view.model for view in neutral_views] == [a.model for a in DEFAULT_AGENTS]
    assert all(view.persona == NEUTRAL_PERSONA for view in neutral_views)

    enabled_cfg = Config(personas=True)
    enabled_views = personas_for(enabled_cfg)
    assert enabled_views[0].persona == DEFAULT_AGENTS[0].persona
    assert enabled_views[0].persona != NEUTRAL_PERSONA


def test_validate_requires_three_agents(tmp_path) -> None:
    two_agents = Config(agents=DEFAULT_AGENTS[:2])
    problems = validate_config(two_agents)
    assert problems
    assert any("3 agents" in problem for problem in problems)

    yaml_path = tmp_path / "two.yaml"
    yaml_path.write_text(
        "agents:\n"
        "  - {name: A, model: 'provider/m1'}\n"
        "  - {name: B, model: 'provider/m2'}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as excinfo:
        load_config(yaml_path, ConfigOverrides())
    assert "3 agents" in str(excinfo.value)


def test_validate_rejects_duplicate_names() -> None:
    duplicate_cfg = Config(
        agents=[
            AgentConfig(name="A", model="provider/m1"),
            AgentConfig(name="A", model="provider/m2"),
            AgentConfig(name="C", model="provider/m3"),
        ]
    )
    problems = validate_config(duplicate_cfg)
    assert problems
    assert any(
        "unique" in problem.lower() or "duplicate" in problem.lower()
        for problem in problems
    )

    empty_name_cfg = Config(
        agents=[
            AgentConfig(name="A", model="provider/m1"),
            AgentConfig(name="  ", model="provider/m2"),
            AgentConfig(name="C", model="provider/m3"),
        ]
    )
    assert any("non-empty" in problem for problem in validate_config(empty_name_cfg))
