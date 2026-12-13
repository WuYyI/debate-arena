"""Configuration models, defaults, loading, and small resolution helpers.

This module has no internal dependencies (see the frozen import DAG) and is the
single source of truth for runtime configuration precedence:

    built-in defaults -> YAML file deep-merge -> CLI overrides
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError


class RoundsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cross_exam: int = 3
    max_steelman_retries: int = 2
    max_total_rounds: int = 12


class ClaimLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    initial: int = 8
    per_round_new: int = 2
    max_words: int = 120


class AgentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    model: str
    persona: str = ""
    variant: str | None = None


DEFAULT_AGENTS: list[AgentConfig] = [
    AgentConfig(
        name="A",
        model="opencode-go/deepseek-v4.1-flash",
        persona="严谨的分析哲学家；优先概念区分与逻辑一致性",
    ),
    AgentConfig(
        name="B",
        model="opencode-go/glm-5.3-flash",
        persona="实用主义/后果导向；优先现实后果与权衡",
    ),
    AgentConfig(
        name="C",
        model="opencode-go/qwen3.8-flash",
        persona="怀疑论者/反例制造者；优先攻击未经验证的假定",
    ),
]

NEUTRAL_PERSONA = "A careful philosophical debater."


def _default_agents() -> list[AgentConfig]:
    return [agent.model_copy(deep=True) for agent in DEFAULT_AGENTS]


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    language: str = "auto"  # "auto" | "zh" | "en" | ...
    personas: bool = True
    credence: Literal["auto", "always", "never"] = "auto"
    human_gate: Literal["none", "after_steelman", "before_final"] = "after_steelman"
    rounds: RoundsConfig = Field(default_factory=RoundsConfig)
    claim_limits: ClaimLimits = Field(default_factory=ClaimLimits)
    agents: list[AgentConfig] = Field(default_factory=_default_agents)
    timeout_s: int = 600
    max_repair_retries: int = 2
    out_dir: str = "runs"


class ConfigOverrides(BaseModel):
    no_personas: bool = False
    credence: str | None = None
    human_gate: str | None = None
    cross_rounds: int | None = None


class ConfigError(ValueError):
    """Raised when configuration loading or validation fails.

    ``str(exc)`` lists every problem, one per line.
    """

    def __init__(self, problems: str | Iterable[str]) -> None:
        if isinstance(problems, str):
            items = [problems]
        else:
            items = [str(problem) for problem in problems]
        self.problems: list[str] = items
        super().__init__("\n".join(items))


def _deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge ``override`` into a copy of ``base``.

    Nested mappings merge key-by-key; any other value (including lists such as
    ``agents``) replaces the base value wholesale.
    """
    result: dict = dict(base)
    for key, value in override.items():
        existing = result.get(key)
        if isinstance(value, dict) and isinstance(existing, dict):
            result[key] = _deep_merge(existing, value)
        else:
            result[key] = value
    return result


def effective_cross_rounds(cfg: Config) -> int:
    """Number of cross-exam rounds that actually run.

    Six fixed rounds surround the cross-exam block: framing, blind, steelman A,
    steelman B, final, endorse. The cross-exam block cannot exceed what remains
    of ``max_total_rounds``.
    """
    return min(cfg.rounds.cross_exam, cfg.rounds.max_total_rounds - 6)


def validate_config(cfg: Config) -> list[str]:
    """Return a list of human-readable validation problems (empty when valid)."""
    problems: list[str] = []

    if len(cfg.agents) != 3:
        problems.append(f"exactly 3 agents are required, got {len(cfg.agents)}")

    seen_names: set[str] = set()
    for agent in cfg.agents:
        name = agent.name.strip()
        if not name:
            problems.append("agent names must be non-empty")
            continue
        if name in seen_names:
            problems.append(f"agent names must be unique; duplicate {name!r}")
        seen_names.add(name)

    if cfg.credence not in ("auto", "always", "never"):
        problems.append(
            f"credence must be one of 'auto', 'always', 'never'; got {cfg.credence!r}"
        )
    if cfg.human_gate not in ("none", "after_steelman", "before_final"):
        problems.append(
            "human_gate must be one of 'none', 'after_steelman', 'before_final'; "
            f"got {cfg.human_gate!r}"
        )

    if cfg.rounds.cross_exam < 0:
        problems.append(f"rounds.cross_exam must be >= 0, got {cfg.rounds.cross_exam}")
    if cfg.claim_limits.initial < 3:
        problems.append(
            f"claim_limits.initial must be >= 3, got {cfg.claim_limits.initial}"
        )
    if cfg.claim_limits.per_round_new < 0:
        problems.append(
            "claim_limits.per_round_new must be >= 0, "
            f"got {cfg.claim_limits.per_round_new}"
        )
    if cfg.claim_limits.max_words <= 0:
        problems.append(
            f"claim_limits.max_words must be > 0, got {cfg.claim_limits.max_words}"
        )
    if cfg.timeout_s <= 0:
        problems.append(f"timeout_s must be > 0, got {cfg.timeout_s}")
    if cfg.max_repair_retries < 0:
        problems.append(
            f"max_repair_retries must be >= 0, got {cfg.max_repair_retries}"
        )

    effective = effective_cross_rounds(cfg)
    if effective < 0:
        problems.append(
            f"effective cross rounds must be >= 0, got {effective} "
            f"(min(cross_exam={cfg.rounds.cross_exam}, "
            f"max_total_rounds-6={cfg.rounds.max_total_rounds - 6}))"
        )

    return problems


def load_config(path: Path | None, overrides: ConfigOverrides) -> Config:
    """Load configuration with precedence defaults -> YAML -> CLI overrides.

    ``path=None`` means "use built-in defaults only". An explicitly provided path
    that does not exist raises ``ConfigError``. Unknown YAML keys are rejected by
    the models' ``extra="forbid"`` policy.
    """
    merged: dict = Config().model_dump()

    if path is not None:
        config_path = Path(path)
        if not config_path.exists():
            raise ConfigError(f"config file not found: {config_path}")
        try:
            raw_text = config_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(
                f"could not read config file {config_path}: {exc}"
            ) from exc
        try:
            loaded = yaml.safe_load(raw_text)
        except yaml.YAMLError as exc:
            raise ConfigError(
                f"could not parse YAML in {config_path}: {exc}"
            ) from exc
        if loaded is None:
            loaded = {}
        if not isinstance(loaded, dict):
            raise ConfigError(
                f"config file {config_path} must contain a YAML mapping at the top level"
            )
        merged = _deep_merge(merged, loaded)

    if overrides.no_personas:
        merged["personas"] = False
    if overrides.credence is not None:
        merged["credence"] = overrides.credence
    if overrides.human_gate is not None:
        merged["human_gate"] = overrides.human_gate
    if overrides.cross_rounds is not None:
        rounds = merged.get("rounds")
        if not isinstance(rounds, dict):
            rounds = {}
        merged["rounds"] = {**rounds, "cross_exam": overrides.cross_rounds}

    try:
        cfg = Config.model_validate(merged)
    except ValidationError as exc:
        problems: list[str] = []
        for error in exc.errors():
            location = ".".join(str(part) for part in error["loc"]) or "<root>"
            problems.append(f"{location}: {error['msg']}")
        raise ConfigError(problems) from exc

    problems = validate_config(cfg)
    if problems:
        raise ConfigError(problems)
    return cfg


_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")


def detect_language(topic: str) -> str:
    """Heuristic: CJK character ratio > 0.20 -> ``"zh"`` else ``"en"``.

    The denominator counts non-whitespace visible characters (minimum 1).
    """
    visible = [char for char in topic if not char.isspace()]
    denominator = max(len(visible), 1)
    cjk = sum(1 for char in visible if _CJK_RE.fullmatch(char))
    return "zh" if cjk / denominator > 0.20 else "en"


def resolve_language(cfg: Config, topic: str) -> str:
    """Resolve ``auto`` to a detected language; otherwise pass the config through."""
    if cfg.language == "auto":
        return detect_language(topic)
    return cfg.language


def resolve_credence(mode: str, votes: list[bool]) -> bool:
    """Resolve the credence mode into a boolean.

    ``always`` -> True, ``never`` -> False, ``auto`` -> strict majority of votes.
    """
    match mode:
        case "always":
            return True
        case "never":
            return False
        case "auto":
            return sum(votes) * 2 > len(votes)
        case _:
            raise ValueError(f"unknown credence mode: {mode!r}")


class PersonaView(BaseModel):
    name: str
    model: str
    persona: str
    variant: str | None = None


def personas_for(config: Config) -> list[PersonaView]:
    """Return per-agent persona views; every persona is neutral when disabled."""
    return [
        PersonaView(
            name=agent.name,
            model=agent.model,
            persona=agent.persona if config.personas else NEUTRAL_PERSONA,
            variant=agent.variant,
        )
        for agent in config.agents
    ]
