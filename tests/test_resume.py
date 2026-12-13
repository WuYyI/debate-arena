"""Store-level run persistence + resume tests (contract sections 1, 7).

Orchestrator-level resume tests (call counts, idempotent runs) are appended by
the integration wave; everything here exercises ``RunStore`` directly.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from conftest import base_config, make_ledger

from debate_arena.config import Config
from debate_arena.debater.mock import (
    FunctionScript,
    MockDebater,
    convergent_script,
)
from debate_arena.models import RoundSpec
from debate_arena.orchestrator import Orchestrator, OrchestratorOptions
from debate_arena.store import (
    RunStore,
    round_dir_name,
    round_suffix,
    slugify,
)

FIXED_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
FIXED_RUN_ID = "20260102-030405-does-free-will-exist"

VALID_BLIND = {
    "agent": "A",
    "round": "blind",
    "interpretation_used": "i001",
    "position": {"statement": "free will exists", "premises": ["p1"], "confidence": 0.6},
    "claims": [
        {"text": "claim one", "confidence": 0.6},
        {"text": "claim two", "confidence": 0.5},
        {"text": "claim three", "confidence": 0.7},
    ],
    "gate": {
        "unaddressed_rebuttals": [],
        "reviewed_all_open_claims": True,
        "what_would_change_my_mind": (
            "If controlled experiments showed decisions are fully predictable "
            "before conscious awareness, I would revise."
        ),
        "sign_ready": False,
    },
}


def _blind_spec() -> RoundSpec:
    return RoundSpec(round_key="R0", response_round="blind", index=1)


def _make_store(tmp_path, topic="Does free will exist?", config=None, overrides=None):
    return RunStore.create(
        tmp_path,
        topic,
        config or Config(),
        overrides or {},
        now=FIXED_NOW,
    )


def test_store_create_load_roundtrip(tmp_path) -> None:
    config = Config()
    store = _make_store(tmp_path, config=config)

    run_dir = tmp_path / FIXED_RUN_ID
    assert store.run_dir == run_dir
    assert (run_dir / "meta.json").is_file()
    for name in ("A", "B", "C"):
        assert (run_dir / "agents" / name).is_dir()
    assert (run_dir / "rounds").is_dir()
    assert list(run_dir.rglob("*.tmp")) == []

    meta = store.meta
    assert meta.run_id == FIXED_RUN_ID
    assert meta.topic == "Does free will exist?"
    assert meta.language == "en"  # resolved from the default "auto"
    assert meta.created_at == "2026-01-02T03:04:05Z"
    assert meta.updated_at == "2026-01-02T03:04:05Z"
    assert meta.status == "in_progress"
    assert meta.config == config.model_dump()
    assert meta.cli_overrides == {}
    assert [agent["name"] for agent in meta.agents] == ["A", "B", "C"]
    assert [agent["model"] for agent in meta.agents] == [
        agent.model for agent in config.agents
    ]
    for agent in meta.agents:
        assert agent["workdir"] == str(run_dir / "agents" / agent["name"])
    assert meta.sessions == {"A": None, "B": None, "C": None}
    assert meta.session_rebuilt == {"A": False, "B": False, "C": False}
    assert meta.anonymization == {
        "A": {"B": "Peer-1", "C": "Peer-2"},
        "B": {"A": "Peer-1", "C": "Peer-2"},
        "C": {"A": "Peer-1", "B": "Peer-2"},
    }
    assert meta.final_statement_map == {}
    assert meta.rounds == {}
    assert meta.steelman == {}
    assert meta.errors == []
    assert meta.protocol == {}

    reloaded = RunStore.load(run_dir)
    assert reloaded.meta == store.meta
    assert reloaded.agent_workdir("A") == run_dir / "agents" / "A"
    assert reloaded.round_dir("R-1") == run_dir / "rounds" / "R_minus1_framing"


def test_round_key_mappings() -> None:
    expected = {
        "R-1": ("r-1", "R_minus1_framing"),
        "R0": ("r0", "R0_blind"),
        "R1a": ("r1a", "R1a_steelman"),
        "R1b": ("r1b", "R1b_steelman_review"),
        "R2": ("r2", "R2_cross_exam"),
        "R7": ("r7", "R7_cross_exam"),
        "R-final": ("rfinal", "R_final"),
        "R-endorse": ("rendorse", "R_endorse"),
    }
    for round_key, (suffix, directory) in expected.items():
        assert round_suffix(round_key) == suffix
        assert round_dir_name(round_key) == directory


def test_slug_rules(tmp_path) -> None:
    # CJK-only topics have no ASCII alnum -> fallback.
    assert slugify("自由意志是否存在？") == "topic"
    assert slugify("Hello,   Free Will!!!") == "hello-free-will"
    assert slugify("--Ab--Cd--") == "ab-cd"
    assert len(slugify("a" * 100)) == 40
    assert slugify("a" * 39 + " - tail") == "a" * 39

    store = RunStore.create(tmp_path, "自由意志是否存在？", Config(), {}, now=FIXED_NOW)
    assert store.run_dir.name == "20260102-030405-topic"
    assert store.meta.language == "zh"


def test_raw_path_uniqueness(tmp_path) -> None:
    store = _make_store(tmp_path)

    assert store.response_path("A", "R2").name == "response_r2.json"
    assert store.briefing_path("A", "R2").name == "briefing_r2.md"
    assert store.ledger_view_path("A", "R-final").name == "ledger_view_rfinal.json"
    assert store.raw_path("A", "R2").name == "raw_r2.jsonl"
    assert store.raw_path("A", "R2", attempt=1, repair=True).name == "raw_r2_repair.jsonl"
    assert store.raw_path("A", "R2", attempt=3).name == "raw_r2_attempt3.jsonl"
    names = {
        store.raw_path("A", "R2").name,
        store.raw_path("A", "R2", repair=True).name,
        store.raw_path("A", "R2", attempt=2).name,
        store.raw_path("A", "R2", attempt=3).name,
    }
    assert len(names) == 4


def test_atomic_ledger_write(tmp_path) -> None:
    store = _make_store(tmp_path)
    ledger = make_ledger(topic="自由意志是否存在？")
    assert store.load_ledger() is None

    store.save_ledger(ledger)
    store.save_ledger(ledger)  # overwrite in place, still atomic

    ledger_path = store.run_dir / "ledger.json"
    assert ledger_path.is_file()
    raw_text = ledger_path.read_text(encoding="utf-8")
    assert "自由意志是否存在？" in raw_text  # ensure_ascii=False
    assert "\\u81ea" not in raw_text
    assert list(store.run_dir.rglob("*.tmp")) == []

    loaded = store.load_ledger()
    assert loaded is not None
    assert loaded.model_dump() == ledger.model_dump()


def test_round_marked_complete(tmp_path) -> None:
    store = _make_store(tmp_path)

    store.mark_agent_done("R2", "A")
    store.mark_agent_done("R2", "A")  # dedupe
    store.mark_agent_done("R2", "B")
    assert store.meta.rounds["R2"]["agents_done"] == ["A", "B"]
    assert store.is_round_done("R2") is False

    store.mark_round_done("R2", "hash-1")
    assert store.is_round_done("R2") is True
    assert store.meta.rounds["R2"]["hashes"] == ["hash-1"]

    store.mark_round_done("R2", "hash-2")
    assert store.meta.rounds["R2"]["hashes"] == ["hash-1", "hash-2"]

    reloaded = RunStore.load(store.run_dir)
    assert reloaded.is_round_done("R2") is True
    assert reloaded.meta.rounds["R2"]["agents_done"] == ["A", "B"]
    assert reloaded.meta.rounds["R2"]["hashes"] == ["hash-1", "hash-2"]
    assert list(store.run_dir.rglob("*.tmp")) == []


def test_resume_redoes_partial_round(tmp_path) -> None:
    store = _make_store(tmp_path)

    # A and B finished, C did not: the round is partial and must be redone.
    store.mark_agent_done("R1b", "A")
    store.mark_agent_done("R1b", "B")
    assert store.meta.rounds["R1b"]["agents_done"] == ["A", "B"]
    assert store.is_round_done("R1b") is False

    # Archiving a partial round does not flip the done flag either.
    store.write_agent_inputs("A", "R1b", "brief", {"viewer": "You"})
    store.archive_agent_round("A", "R1b")
    assert store.is_round_done("R1b") is False

    # Redoing C and then the round marks it complete.
    store.mark_agent_done("R1b", "C")
    store.mark_round_done("R1b", "hash")
    assert store.is_round_done("R1b") is True


def test_resume_uses_meta_config(tmp_path) -> None:
    config = Config(language="zh", personas=False, credence="never")
    store = _make_store(
        tmp_path,
        topic="测试辩题",
        config=config,
        overrides={"no_personas": True},
    )
    assert store.meta.language == "zh"

    store.meta.sessions["A"] = "ses_abc123"
    store.meta.session_rebuilt["B"] = True
    store.save_meta()

    reloaded = RunStore.load(store.run_dir)
    # The meta config snapshot is authoritative for resume.
    assert reloaded.meta.config == config.model_dump()
    assert reloaded.meta.config["language"] == "zh"
    assert reloaded.meta.config["personas"] is False
    assert reloaded.meta.config["credence"] == "never"
    assert reloaded.meta.cli_overrides == {"no_personas": True}
    # Session IDs survive the reload so opencode can resume the conversation.
    assert reloaded.meta.sessions["A"] == "ses_abc123"
    assert reloaded.meta.session_rebuilt["B"] is True


def test_resume_invalid_archived_response_rerun(tmp_path) -> None:
    store = _make_store(tmp_path)
    spec = _blind_spec()

    response_path = store.response_path("A", "R0")
    response_path.parent.mkdir(parents=True, exist_ok=True)
    response_path.write_text(json.dumps(VALID_BLIND), encoding="utf-8")
    assert store.read_response_json("A", "R0") == VALID_BLIND
    assert store.has_valid_response("A", "R0", spec) is True

    store.archive_agent_round("A", "R0")
    archived = store.round_dir("R0") / "A" / "response_r0.json"
    assert archived.is_file()

    # Corrupt both the working copy and the archived copy: neither is valid.
    response_path.write_text("{ not json", encoding="utf-8")
    archived.write_text("{ not json", encoding="utf-8")
    assert store.read_response_json("A", "R0") is None
    assert store.has_valid_response("A", "R0", spec) is False

    # Well-formed JSON that fails the round schema is also not valid.
    response_path.write_text(
        json.dumps({"agent": "A", "round": "final"}), encoding="utf-8"
    )
    assert store.read_response_json("A", "R0") is not None
    assert store.has_valid_response("A", "R0", spec) is False

    # Missing file: never raises, just invalid.
    response_path.unlink()
    assert store.read_response_json("A", "R0") is None
    assert store.has_valid_response("A", "R0", spec) is False


def test_archive_agent_round_copies_and_skips_missing(tmp_path) -> None:
    store = _make_store(tmp_path)
    store.write_agent_inputs("A", "R2", "# briefing", {"viewer": "You"})
    store.response_path("A", "R2").write_text("{}", encoding="utf-8")
    store.raw_path("A", "R2").write_text("{}\n", encoding="utf-8")

    store.archive_agent_round("A", "R2")

    archived = store.round_dir("R2") / "A"
    assert (archived / "briefing_r2.md").read_text(encoding="utf-8") == "# briefing"
    assert (archived / "ledger_view_r2.json").is_file()
    assert (archived / "response_r2.json").is_file()
    assert (archived / "raw_r2.jsonl").is_file()
    assert not (archived / "raw_r2_attempt2.jsonl").exists()


def test_framing_accounting_and_verdict_persist(tmp_path) -> None:
    store = _make_store(tmp_path)
    ledger = make_ledger(topic="Q?", language="zh")

    store.save_framing(ledger.framing)
    assert (store.run_dir / "framing.json").is_file()
    framing_md = (store.run_dir / "framing.md").read_text(encoding="utf-8")
    assert "Q?" in framing_md
    assert "term" in framing_md and "its definition" in framing_md
    assert "D1" in framing_md
    assert store.load_framing() == ledger.framing
    assert list(store.run_dir.rglob("*.tmp")) == []

    md_path, json_path = store.save_verdict("# verdict", {"status": "split"})
    assert md_path == store.run_dir / "verdict.md"
    assert json_path == store.run_dir / "verdict.json"
    assert md_path.read_text(encoding="utf-8") == "# verdict"
    assert json.loads(json_path.read_text(encoding="utf-8")) == {"status": "split"}
    assert list(store.run_dir.rglob("*.tmp")) == []


def test_add_error_persists(tmp_path) -> None:
    store = _make_store(tmp_path)
    store.add_error("boom")
    assert store.meta.errors == ["boom"]
    assert RunStore.load(store.run_dir).meta.errors == ["boom"]


# ---------------------------------------------------------------------------
# Orchestrator-level resume tests (appended by the integration wave)
#
# The store-level tests above already own the canonical required names
# ``test_resume_redoes_partial_round`` / ``test_resume_uses_meta_config`` /
# ``test_resume_invalid_archived_response_rerun``. The orchestrator-level
# variants below exercise the same behaviors end-to-end and are therefore
# suffixed with ``_orchestrator`` so they never shadow the existing tests.
# ---------------------------------------------------------------------------

_ORCH_TOPIC = "Does the proposition hold under the stated reading?"


def _orch_config(*, cross: int = 1) -> Config:
    data = base_config()
    data["rounds"] = {**data["rounds"], "cross_exam": cross}
    data["human_gate"] = "none"
    data["credence"] = "never"
    return Config.model_validate(data)


def _recording_convergent(record: list[tuple[str, str]]) -> FunctionScript:
    inner = convergent_script()

    def render(req, ctx):
        record.append((req.round_key, req.agent))
        return inner.render(req, ctx)

    return FunctionScript(render)


def _orch_debaters(config: Config, record: list[tuple[str, str]] | None):
    debaters: dict[str, MockDebater] = {}
    for agent in config.agents:
        script = (
            _recording_convergent(record)
            if record is not None
            else convergent_script()
        )
        debaters[agent.name] = MockDebater(
            name=agent.name, script=script, config=config
        )
    return debaters


def _fresh_completed_run(tmp_path, *, cross: int = 1, record=None):
    config = _orch_config(cross=cross)
    store = RunStore.create(tmp_path, _ORCH_TOPIC, config, {})
    debaters = _orch_debaters(config, record)
    result = Orchestrator(store, config, debaters, options=OrchestratorOptions()).run()
    return config, store, result


def _resume_run(run_dir, config: Config, record: list[tuple[str, str]]):
    store = RunStore.load(run_dir)
    debaters = _orch_debaters(config, record)
    return Orchestrator(
        store, config, debaters, options=OrchestratorOptions(resume=True)
    ).run()


def _calls(accounting_path) -> int:
    return json.loads(accounting_path.read_text(encoding="utf-8"))["totals"]["calls"]


def test_resume_skips_completed_rounds(tmp_path) -> None:
    first_record: list[tuple[str, str]] = []
    config, _store, result = _fresh_completed_run(tmp_path, record=first_record)
    assert result.status == "converged"
    assert first_record  # the fresh run rendered something

    run_dir = result.run_dir
    calls_before = _calls(run_dir / "accounting.json")

    second_record: list[tuple[str, str]] = []
    resumed = _resume_run(run_dir, config, second_record)

    assert resumed.status == result.status
    assert second_record == []  # no completed round re-rendered
    assert _calls(run_dir / "accounting.json") == calls_before


def test_resume_idempotent_double_run(tmp_path) -> None:
    config, _store, result = _fresh_completed_run(tmp_path)
    run_dir = result.run_dir
    calls_before = _calls(run_dir / "accounting.json")
    verdict_before = (run_dir / "verdict.md").read_bytes()

    record_one: list[tuple[str, str]] = []
    record_two: list[tuple[str, str]] = []
    resumed_one = _resume_run(run_dir, config, record_one)
    resumed_two = _resume_run(run_dir, config, record_two)

    assert resumed_one.status == resumed_two.status == result.status
    assert record_one == [] and record_two == []
    assert _calls(run_dir / "accounting.json") == calls_before
    assert (run_dir / "verdict.md").read_bytes() == verdict_before


def test_resume_redoes_partial_round_orchestrator(tmp_path) -> None:
    config, _store, result = _fresh_completed_run(tmp_path)
    run_dir = result.run_dir

    store = RunStore.load(run_dir)
    store.meta.status = "in_progress"
    # A partial/interrupted cross block is not "terminated"; clearing this flag
    # reproduces a run stopped mid-round rather than one that finished the block.
    store.meta.protocol["cross_terminated"] = False
    store.meta.protocol["forced_reason"] = None
    store.meta.rounds["R2"]["done"] = False
    store.meta.rounds["R2"]["agents_done"] = ["A"]
    for round_key in ("R-final", "R-endorse"):
        state = store.meta.rounds[round_key]
        state["done"] = False
        state["agents_done"] = []
    store.save_meta()

    ledger = store.load_ledger()
    assert ledger is not None
    ledger.status = "in_progress"
    store.save_ledger(ledger)

    (run_dir / "verdict.md").unlink()
    (run_dir / "verdict.json").unlink()

    record: list[tuple[str, str]] = []
    resumed = _resume_run(run_dir, config, record)

    assert resumed.status == "converged"
    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "settled"
    assert (run_dir / "verdict.md").is_file()
    assert (run_dir / "verdict.json").is_file()

    keys = [round_key for round_key, _agent in record]
    assert set(keys) == {"R2", "R-final", "R-endorse"}
    for round_key in ("R2", "R-final", "R-endorse"):
        agents = {agent for key, agent in record if key == round_key}
        assert agents == {"A", "B", "C"}
    for skipped in ("R-1", "R0", "R1a", "R1b"):
        assert skipped not in keys


def test_resume_invalid_archived_response_rerun_orchestrator(tmp_path) -> None:
    config, _store, result = _fresh_completed_run(tmp_path)
    run_dir = result.run_dir

    store = RunStore.load(run_dir)
    store.meta.status = "in_progress"
    # Re-enter the cross block so resume revalidates the completed R2 archive
    # instead of trusting the earlier block-level termination flag.
    store.meta.protocol["cross_terminated"] = False
    store.meta.protocol["forced_reason"] = None
    store.save_meta()
    ledger = store.load_ledger()
    assert ledger is not None
    ledger.status = "in_progress"
    store.save_ledger(ledger)

    working = run_dir / "agents" / "A" / "response_r2.json"
    archived = run_dir / "rounds" / "R2_cross_exam" / "A" / "response_r2.json"
    assert working.is_file() and archived.is_file()
    working.write_text("not json", encoding="utf-8")
    archived.write_text("not json", encoding="utf-8")

    record: list[tuple[str, str]] = []
    resumed = _resume_run(run_dir, config, record)

    assert resumed.aborted is True
    assert resumed.exit_code == 3
    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "aborted"


def test_lost_session_rebuild_recorded(tmp_path) -> None:
    config = _orch_config(cross=1)
    store = RunStore.create(tmp_path, _ORCH_TOPIC, config, {})

    class RebuildWrapper:
        """Thin Debater wrapper that flags one agent/round as session-rebuilt."""

        def __init__(self, inner: MockDebater, *, agent: str, round_key: str):
            self._inner = inner
            self.name = inner.name
            self._agent = agent
            self._round_key = round_key

        @property
        def session_id(self):
            return self._inner.session_id

        @session_id.setter
        def session_id(self, value):
            self._inner.session_id = value

        async def ask(self, req):
            result = await self._inner.ask(req)
            if req.agent == self._agent and req.round_key == self._round_key:
                return result.model_copy(update={"session_rebuilt": True})
            return result

    debaters = {}
    for agent in config.agents:
        inner = MockDebater(name=agent.name, script=convergent_script(), config=config)
        if agent.name == "A":
            debaters[agent.name] = RebuildWrapper(inner, agent="A", round_key="R2")
        else:
            debaters[agent.name] = inner

    result = Orchestrator(store, config, debaters, options=OrchestratorOptions()).run()
    assert result.exit_code == 0

    run_dir = result.run_dir
    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["session_rebuilt"]["A"] is True

    accounting = json.loads(
        (run_dir / "accounting.json").read_text(encoding="utf-8")
    )
    hit = [
        rec
        for rec in accounting["per_call"]
        if rec["agent"] == "A" and rec["round_key"] == "R2"
    ]
    assert hit and all(rec["session_rebuilt"] for rec in hit)


def test_resume_uses_meta_config_orchestrator(tmp_path) -> None:
    _config, _store, result = _fresh_completed_run(tmp_path, cross=1)
    run_dir = result.run_dir
    ledger_before = (run_dir / "ledger.json").read_bytes()
    history_before = json.loads(ledger_before)["round_history"]

    loaded = RunStore.load(run_dir)
    meta_config = Config.model_validate(loaded.meta.config)
    debaters = _orch_debaters(meta_config, None)
    resumed = Orchestrator(
        loaded, meta_config, debaters, options=OrchestratorOptions(resume=True)
    ).run()

    assert resumed.status == result.status
    meta_after = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta_after["protocol"]["cross_rounds_effective"] == 1
    assert (run_dir / "ledger.json").read_bytes() == ledger_before
    history_after = json.loads(
        (run_dir / "ledger.json").read_text(encoding="utf-8")
    )["round_history"]
    assert len(history_after) == len(history_before)
