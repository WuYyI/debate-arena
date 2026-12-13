"""End-to-end, offline integration tests for the orchestrator and CLI.

Every test here drives the *real* :class:`~debate_arena.orchestrator.Orchestrator`
and :class:`~debate_arena.cli` code paths against scripted
:class:`~debate_arena.debater.mock.MockDebater` backends. No network, no real
model call, no files outside ``tmp_path``.

Required scenarios (BUILD_PROMPT section 10, INTERFACES section 16):

* convergence within the configured cross-exam rounds,
* deadlock forced into a final verdict,
* a transient invalid response that the repair loop fixes,
* a persistently invalid response that aborts the run with artifacts kept,
* same-round parallelism (wall time ~ one wave, not three),
* CLI exit-code contract (0 / 2),
* full run-directory artifact layout.
"""

from __future__ import annotations

import json
import time

from conftest import base_config

from debate_arena.cli import app
from debate_arena.config import Config
from debate_arena.debater.mock import (
    FunctionScript,
    MockDebater,
    convergent_script,
    deadlock_script,
    invalid_always_script,
)
from debate_arena.orchestrator import Orchestrator, OrchestratorOptions
from debate_arena.store import RunStore

TOPIC = "Does the proposition hold under the stated reading?"


# ---------------------------------------------------------------------------
# Local builders
# ---------------------------------------------------------------------------


def make_config(
    *,
    cross: int = 1,
    human_gate: str = "none",
    credence: str = "never",
) -> Config:
    """Config shaped from the shared spec defaults with per-test overrides."""
    data = base_config()
    data["rounds"] = {**data["rounds"], "cross_exam": cross}
    data["human_gate"] = human_gate
    data["credence"] = credence
    return Config.model_validate(data)


def make_store(tmp_path, config: Config) -> RunStore:
    return RunStore.create(tmp_path, TOPIC, config, {})


def make_debaters(config: Config, script_factory=convergent_script, *, delay_s=0.0):
    return {
        agent.name: MockDebater(
            name=agent.name,
            script=script_factory(),
            config=config,
            delay_s=delay_s,
        )
        for agent in config.agents
    }


def run_orchestrator(store, config, debaters, *, resume: bool = False):
    orchestrator = Orchestrator(
        store, config, debaters, options=OrchestratorOptions(resume=resume)
    )
    return orchestrator.run()


def read_json(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. Convergence
# ---------------------------------------------------------------------------


def test_converge_within_two_rounds(tmp_path) -> None:
    config = make_config(cross=2)
    store = make_store(tmp_path, config)
    debaters = make_debaters(config, convergent_script)

    result = run_orchestrator(store, config, debaters)

    run_dir = result.run_dir
    assert result.status == "converged"
    assert result.exit_code == 0
    assert result.aborted is False

    meta = read_json(run_dir / "meta.json")
    assert meta["status"] == "settled"
    assert meta["protocol"]["cross_rounds_effective"] == 2
    assert meta["protocol"]["cross_rounds_done"] <= 2

    verdict = read_json(run_dir / "verdict.json")
    assert verdict["status"] == "converged"
    assert (run_dir / "verdict.md").is_file()
    assert verdict["consensus"]  # at least one accepted claim


# ---------------------------------------------------------------------------
# 2. Deadlock forced into a final verdict
# ---------------------------------------------------------------------------


def test_deadlock_forced_final(tmp_path) -> None:
    config = make_config(cross=2)
    store = make_store(tmp_path, config)
    debaters = make_debaters(config, deadlock_script)

    result = run_orchestrator(store, config, debaters)

    run_dir = result.run_dir
    assert result.status == "deadlocked"
    assert result.exit_code == 0
    assert (run_dir / "verdict.md").is_file()
    assert (run_dir / "verdict.json").is_file()

    verdict = read_json(run_dir / "verdict.json")
    assert verdict["status"] == "deadlocked"
    assert verdict["disagreements"]  # disagreements are recorded

    meta = read_json(run_dir / "meta.json")
    forced = meta["protocol"]["forced_reason"]
    assert forced is not None
    assert forced in ("max_rounds", "no_progress")


# ---------------------------------------------------------------------------
# 3. Invalid JSON repaired on retry
# ---------------------------------------------------------------------------


def test_invalid_json_repaired(tmp_path) -> None:
    config = make_config(cross=1)
    store = make_store(tmp_path, config)

    inner = convergent_script()
    state = {"calls": 0}

    def first_invalid(req, ctx):
        state["calls"] += 1
        if state["calls"] == 1:
            # Schema-invalid payload forces the mock's repair loop (attempt 2).
            return {"broken": True}
        return inner.render(req, ctx)

    debaters = {}
    for agent in config.agents:
        script = (
            FunctionScript(first_invalid)
            if agent.name == "A"
            else convergent_script()
        )
        debaters[agent.name] = MockDebater(
            name=agent.name, script=script, config=config
        )

    result = run_orchestrator(store, config, debaters)

    assert result.status == "converged"
    assert result.exit_code == 0

    accounting = read_json(result.run_dir / "accounting.json")
    # 21 baseline asks for a cross=1 run; the first failure adds one retry.
    assert accounting["totals"]["calls"] > 21

    a_calls = [rec for rec in accounting["per_call"] if rec["agent"] == "A"]
    assert any(rec["usage"]["calls"] >= 2 for rec in a_calls), (
        "the repaired agent should show >=2 opencode calls in its first round"
    )


# ---------------------------------------------------------------------------
# 4. Persistent invalid JSON aborts, artifacts preserved
# ---------------------------------------------------------------------------


def test_invalid_json_aborts_after_retries(tmp_path) -> None:
    config = make_config(cross=1)
    store = make_store(tmp_path, config)
    debaters = make_debaters(config, invalid_always_script)

    result = run_orchestrator(store, config, debaters)

    run_dir = result.run_dir
    assert result.aborted is True
    assert result.exit_code == 3

    meta = read_json(run_dir / "meta.json")
    assert meta["status"] == "aborted"
    assert not (run_dir / "verdict.md").exists()

    # Raw transport + last response artifacts are preserved for every agent.
    for name in ("A", "B", "C"):
        workdir = run_dir / "agents" / name
        assert list(workdir.glob("response_*.json")), f"missing response for {name}"
        assert list(workdir.glob("raw_*.jsonl")), f"missing raw jsonl for {name}"


# ---------------------------------------------------------------------------
# 5. Same-round parallelism
# ---------------------------------------------------------------------------


def test_concurrency_parallel_round(tmp_path) -> None:
    config = make_config(cross=1)

    # First measure the same run with no artificial delay. This captures the
    # fixed orchestration/IO cost on the current filesystem (atomic fsync writes
    # dominate) so the concurrency assertion isolates the ~0.3s sleeps rather
    # than hard-coding a wall-clock budget that depends on disk speed.
    base_store = make_store(tmp_path / "baseline", config)
    base_started = time.monotonic()
    base_result = run_orchestrator(
        base_store, config, make_debaters(config, convergent_script, delay_s=0.0)
    )
    baseline_elapsed = time.monotonic() - base_started
    assert base_result.exit_code == 0

    store = make_store(tmp_path / "delayed", config)
    debaters = make_debaters(config, convergent_script, delay_s=0.3)

    started = time.monotonic()
    result = run_orchestrator(store, config, debaters)
    elapsed = time.monotonic() - started

    assert result.exit_code == 0

    # 7 rounds x 3 agents. If the same-round calls were sequential the sleeps
    # alone would add 21 * 0.3 = 6.3s; run in parallel they add only
    # 7 * 0.3 = 2.1s. Requiring the delay-caused overhead to stay well under the
    # sequential total proves same-round parallelism without being brittle to
    # fixed IO cost.
    delay_overhead = elapsed - baseline_elapsed
    assert delay_overhead < 4.0, (
        f"delay overhead was {delay_overhead:.2f}s (elapsed={elapsed:.2f}s, "
        f"baseline={baseline_elapsed:.2f}s); expected ~2.1s for parallel waves, "
        "~6.3s if the round were sequential"
    )

    accounting = read_json(result.run_dir / "accounting.json")
    assert accounting["totals"]["calls"] == 21  # 7 rounds x 3 agents, no repairs


# ---------------------------------------------------------------------------
# 6. CLI exit-code contract
# ---------------------------------------------------------------------------


def test_cli_exit_codes(tmp_path, monkeypatch) -> None:
    from typer.testing import CliRunner

    monkeypatch.setenv("DEBATE_MOCK_SCRIPT", "converge")
    runner = CliRunner()

    # (a) run with no topic -> config/parameter error.
    result = runner.invoke(app, ["run"])
    assert result.exit_code == 2, result.output

    # (b) invalid --credence value -> config/parameter error.
    result = runner.invoke(app, ["run", "x", "--credence", "bogus"])
    assert result.exit_code == 2, result.output

    # (c) a real mock run succeeds and writes a verdict under --out.
    out_dir = tmp_path / "runs"
    result = runner.invoke(
        app,
        [
            "run",
            "测试",
            "--mock",
            "--cross-rounds",
            "1",
            "--human",
            "none",
            "--out",
            str(out_dir),
        ],
    )
    assert result.exit_code == 0, result.output

    verdicts = list(out_dir.glob("*/verdict.md"))
    assert len(verdicts) == 1, "expected exactly one run directory with a verdict"
    run_dir = verdicts[0].parent

    # (d) resuming the completed run exits 0.
    result = runner.invoke(app, ["run", "--resume", str(run_dir), "--mock"])
    assert result.exit_code == 0, result.output


# ---------------------------------------------------------------------------
# 7. Full artifact layout
# ---------------------------------------------------------------------------


def test_full_run_artifacts_present(tmp_path) -> None:
    config = make_config(cross=1)
    store = make_store(tmp_path, config)
    debaters = make_debaters(config, convergent_script)

    result = run_orchestrator(store, config, debaters)
    assert result.status == "converged"

    run_dir = result.run_dir
    for name in (
        "meta.json",
        "framing.json",
        "framing.md",
        "ledger.json",
        "verdict.md",
        "verdict.json",
        "accounting.json",
    ):
        assert (run_dir / name).is_file(), f"missing top-level artifact {name}"

    round_dirs = (
        "R_minus1_framing",
        "R0_blind",
        "R1a_steelman",
        "R1b_steelman_review",
        "R2_cross_exam",
        "R_final",
        "R_endorse",
    )
    for round_dir in round_dirs:
        agent_dir = run_dir / "rounds" / round_dir / "A"
        assert agent_dir.is_dir(), f"missing archive dir {round_dir}"
        assert list(agent_dir.glob("briefing_*.md")), round_dir
        assert list(agent_dir.glob("ledger_view_*.json")), round_dir
        assert list(agent_dir.glob("response_*.json")), round_dir

    assert list((run_dir / "agents" / "A").glob("raw_*.jsonl"))

    meta = read_json(run_dir / "meta.json")
    for name in ("A", "B", "C"):
        assert meta["sessions"][name] == f"ses_mock_{name}"
        mapping = meta["anonymization"][name]
        assert set(mapping.values()) == {"Peer-1", "Peer-2"}

    verdict = read_json(run_dir / "verdict.json")
    rounds = [entry["round"] for entry in verdict["round_summary"]]
    assert rounds == [
        "R-1",
        "R0",
        "R1a",
        "R1b",
        "R2",
        "R-final",
        "R-endorse",
    ]


class _InterruptingDebater:
    def __init__(self, inner) -> None:
        self._inner = inner
        self.name = inner.name
        self.session_id = inner.session_id

    async def ask(self, request):  # noqa: ANN001 - structural Debater protocol
        raise KeyboardInterrupt


def test_keyboard_interrupt_marks_aborted_and_exits_130(tmp_path) -> None:
    config = make_config(cross=1)
    store = make_store(tmp_path, config)
    inner = make_debaters(config, convergent_script)
    debaters = {name: _InterruptingDebater(debater) for name, debater in inner.items()}

    result = run_orchestrator(store, config, debaters)

    assert result.aborted is True
    assert result.exit_code == 130
    assert result.status == "aborted"
    reloaded = RunStore.load(store.run_dir)
    assert reloaded.meta.status == "aborted"
    ledger = reloaded.load_ledger()
    assert ledger is not None and ledger.status == "aborted"
    assert any("interrupt" in error.lower() for error in reloaded.meta.errors)
    assert not (store.run_dir / "verdict.md").exists()
    assert result.ledger_path is not None and result.ledger_path.exists()


def test_cli_keyboard_interrupt_exit_code(tmp_path, monkeypatch) -> None:
    import debate_arena.cli as cli_module
    from typer.testing import CliRunner

    monkeypatch.setenv("DEBATE_MOCK_SCRIPT", "converge")

    def _interrupt(self, *args, **kwargs):  # noqa: ANN001 - monkeypatched boundary
        raise KeyboardInterrupt

    monkeypatch.setattr(cli_module.Orchestrator, "run", _interrupt)
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "run",
            "中断测试",
            "--mock",
            "--cross-rounds",
            "1",
            "--human",
            "none",
            "--out",
            str(tmp_path),
        ],
    )
    assert result.exit_code == 130


# ---------------------------------------------------------------------------
# 8. Prompt minimal examples structurally validate
# ---------------------------------------------------------------------------

MINIMAL_EXAMPLE_KEYS = ("R-1", "R0", "R1a", "R1b", "R2", "R-final", "R-endorse")


def test_prompt_minimal_examples_validate() -> None:
    from debate_arena.models import (
        AgentResponse,
        RoundSpec,
        validate_round_requirements,
    )
    from debate_arena.protocol import prompts
    from debate_arena.protocol.rounds import round_plan

    for round_key in MINIMAL_EXAMPLE_KEYS:
        plan = round_plan(round_key, cross_total=3)
        spec = RoundSpec(
            round_key=round_key,
            response_round=plan.response_round,
            index=plan.index,
        )
        example = prompts.minimal_example(round_key)
        response = AgentResponse.model_validate(example)
        assert validate_round_requirements(response, spec) == [], round_key


# ---------------------------------------------------------------------------
# 9. Chair note response is gated in the injected round (B3)
# ---------------------------------------------------------------------------


def test_chair_note_requires_response_after_steelman(tmp_path, monkeypatch) -> None:
    import debate_arena.orchestrator as orch_module
    from debate_arena.protocol.rounds import round_plan

    class StubHumanIO:
        def read_chair_note(self, summary: str) -> str:
            return "Please address the definitional ambiguity."

    config = make_config(cross=1, human_gate="after_steelman")
    store = make_store(tmp_path, config)

    inner = convergent_script()

    def a_script(req, ctx):
        resp = inner.render(req, ctx)
        if req.agent == "A" and req.round_key == "R2" and not ctx.repair_errors:
            resp.pop("chair_note_response", None)
        return resp

    debaters = {}
    for agent in config.agents:
        script = (
            FunctionScript(a_script) if agent.name == "A" else convergent_script()
        )
        debaters[agent.name] = MockDebater(
            name=agent.name, script=script, config=config
        )

    monkeypatch.setattr(orch_module, "_stdin_is_tty", lambda: True)
    result = Orchestrator(
        store, config, debaters, human_io=StubHumanIO()
    ).run()

    assert result.aborted is False
    assert result.exit_code == 0

    ledger = store.load_ledger()
    assert ledger is not None
    assert [note.id for note in ledger.chair_notes] == ["n001"]
    assert ledger.chair_notes[0].round == round_plan("R2", 1).index

    working = read_json(store.response_path("A", "R2"))
    assert (working.get("chair_note_response") or "").strip()
    archived = read_json(store.round_dir("R2") / "A" / "response_r2.json")
    assert (archived.get("chair_note_response") or "").strip()

    accounting = read_json(result.run_dir / "accounting.json")
    a_r2_calls = [
        rec
        for rec in accounting["per_call"]
        if rec["agent"] == "A" and rec["round_key"] == "R2"
    ]
    assert len(a_r2_calls) >= 2


def test_chair_note_requires_response_before_final(tmp_path, monkeypatch) -> None:
    import debate_arena.orchestrator as orch_module
    from debate_arena.protocol.rounds import round_plan

    class StubHumanIO:
        def read_chair_note(self, summary: str) -> str:
            return "Please address the definitional ambiguity."

    config = make_config(cross=1, human_gate="before_final")
    store = make_store(tmp_path, config)

    inner = convergent_script()

    def a_script(req, ctx):
        resp = inner.render(req, ctx)
        if req.agent == "A" and req.round_key == "R-final" and not ctx.repair_errors:
            resp.pop("chair_note_response", None)
        return resp

    debaters = {}
    for agent in config.agents:
        script = (
            FunctionScript(a_script) if agent.name == "A" else convergent_script()
        )
        debaters[agent.name] = MockDebater(
            name=agent.name, script=script, config=config
        )

    monkeypatch.setattr(orch_module, "_stdin_is_tty", lambda: True)
    result = Orchestrator(store, config, debaters, human_io=StubHumanIO()).run()

    assert result.aborted is False
    assert result.exit_code == 0

    ledger = store.load_ledger()
    assert ledger is not None
    assert [note.id for note in ledger.chair_notes] == ["n001"]
    assert ledger.chair_notes[0].round == round_plan("R-final", 1).index

    working = read_json(store.response_path("A", "R-final"))
    assert (working.get("chair_note_response") or "").strip()
    archived = read_json(store.round_dir("R-final") / "A" / "response_rfinal.json")
    assert (archived.get("chair_note_response") or "").strip()

    accounting = read_json(result.run_dir / "accounting.json")
    a_final_calls = [
        rec
        for rec in accounting["per_call"]
        if rec["agent"] == "A" and rec["round_key"] == "R-final"
    ]
    assert len(a_final_calls) >= 2


# ---------------------------------------------------------------------------
# 10. Steelman retries re-verify until accurate (B4)
# ---------------------------------------------------------------------------


def test_steelman_retry_reverifies_until_accurate(tmp_path) -> None:
    config = make_config(cross=1)
    store = make_store(tmp_path, config)

    convergent = convergent_script()

    def b_script(req, ctx):
        resp = convergent.render(req, ctx)
        if req.round_key == "R1a":
            revised = bool(ctx.repair_errors)
            for item in resp.get("steelman", []):
                item["restatement"] = (
                    "REVISED restatement" if revised else "original restatement"
                )
        return resp

    def a_script(req, ctx):
        resp = convergent.render(req, ctx)
        if req.round_key == "R1b":
            payload = ctx.ledger_view.get("steelman_review_payload") or {}
            restatement = payload.get("restatement", "")
            accurate = "REVISED" in restatement
            resp["steelman_review"] = [
                {
                    "about_me_from_peer": payload.get(
                        "about_me_from_peer", "Peer-1"
                    ),
                    "accurate": accurate,
                    "missing": "" if accurate else "it omits my central premise",
                    "correction": "" if accurate else "revise the restatement",
                }
            ]
        return resp

    debaters = {}
    for agent in config.agents:
        if agent.name == "A":
            script = FunctionScript(a_script)
        elif agent.name == "B":
            script = FunctionScript(b_script)
        else:
            script = convergent_script()
        debaters[agent.name] = MockDebater(
            name=agent.name, script=script, config=config
        )

    result = run_orchestrator(store, config, debaters)
    assert result.exit_code == 0

    meta = read_json(result.run_dir / "meta.json")
    assert "A" in meta["steelman"]["verified"]
    assert "A" not in meta["steelman"]["disputed"]

    accounting = read_json(result.run_dir / "accounting.json")
    b_r1a_attempts = [
        rec["attempt"]
        for rec in accounting["per_call"]
        if rec["agent"] == "B" and rec["round_key"] == "R1a"
    ]
    assert max(b_r1a_attempts) >= 2


# ---------------------------------------------------------------------------
# 11. Persistent steelman inaccuracy marks disputed (B4)
# ---------------------------------------------------------------------------


def test_steelman_persistent_inaccuracy_marks_disputed(tmp_path) -> None:
    config = make_config(cross=1)
    store = make_store(tmp_path, config)

    convergent = convergent_script()

    def a_script(req, ctx):
        resp = convergent.render(req, ctx)
        if req.round_key == "R1b":
            payload = ctx.ledger_view.get("steelman_review_payload") or {}
            resp["steelman_review"] = [
                {
                    "about_me_from_peer": payload.get(
                        "about_me_from_peer", "Peer-1"
                    ),
                    "accurate": False,
                    "missing": "it omits my central premise",
                    "correction": "restate the central premise explicitly",
                }
            ]
        return resp

    def b_script(req, ctx):
        resp = convergent.render(req, ctx)
        if req.round_key == "R1a":
            for item in resp.get("steelman", []):
                item["restatement"] = "constant restatement"
        return resp

    debaters = {}
    for agent in config.agents:
        if agent.name == "A":
            script = FunctionScript(a_script)
        elif agent.name == "B":
            script = FunctionScript(b_script)
        else:
            script = convergent_script()
        debaters[agent.name] = MockDebater(
            name=agent.name, script=script, config=config
        )

    result = run_orchestrator(store, config, debaters)
    assert result.exit_code == 0

    meta = read_json(result.run_dir / "meta.json")
    assert "A" in meta["steelman"]["disputed"]

    ledger = read_json(result.run_dir / "ledger.json")
    a_claims = [
        claim
        for claim in ledger["claims"]
        if claim["author"] == "A" and claim["status"] != "withdrawn"
    ]
    assert a_claims
    assert all(claim["steelman_disputed"] for claim in a_claims)


# ---------------------------------------------------------------------------
# 12. Accounting is saved per completed round (B9)
# ---------------------------------------------------------------------------


def test_accounting_saved_each_round(tmp_path, monkeypatch) -> None:
    import debate_arena.orchestrator as orch_module

    config = make_config(cross=1)
    store = make_store(tmp_path, config)
    debaters = make_debaters(config, convergent_script)

    original = orch_module.Orchestrator._save_accounting
    counter = {"n": 0}

    def counting_save(self):
        counter["n"] += 1
        original(self)

    monkeypatch.setattr(
        orch_module.Orchestrator, "_save_accounting", counting_save
    )

    result = run_orchestrator(store, config, debaters)
    assert result.exit_code == 0
    assert counter["n"] >= 7

    accounting = read_json(result.run_dir / "accounting.json")
    assert accounting["totals"]["calls"] == 21


# ---------------------------------------------------------------------------
# 13. Invalid ledger operations abort as an integrity backstop (B10)
# ---------------------------------------------------------------------------


def test_invalid_claim_ops_abort_after_gate_repairs(tmp_path) -> None:
    config = make_config(cross=1)
    store = make_store(tmp_path, config)

    convergent = convergent_script()

    def bad_ops_script(req, ctx):
        resp = convergent.render(req, ctx)
        if req.round_key == "R2":
            resp["claim_ops"] = [
                {
                    "op": "add",
                    "text": "",
                    "confidence": None,
                    "reason": "invalid operation",
                }
            ]
        return resp

    debaters = {
        agent.name: MockDebater(
            name=agent.name,
            script=FunctionScript(bad_ops_script),
            config=config,
        )
        for agent in config.agents
    }

    result = run_orchestrator(store, config, debaters)
    assert result.aborted is True
    assert result.exit_code == 3

    meta = read_json(result.run_dir / "meta.json")
    assert meta["status"] == "aborted"
