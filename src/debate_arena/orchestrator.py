"""Round orchestrator for the debate-arena protocol.

Executes the frozen round sequence (framing -> blind -> steelman A/B -> N
cross-exam rounds -> final -> endorse -> verdict), applies mechanical gates with
per-agent repair, persists every round through :class:`RunStore`, and supports
idempotent resume, SIGINT aborts, and a no-model dry-run plan.

Import DAG (INTERFACES section 0): models, config, accounting, anonymize, gates,
store, protocol/*, debater/base, render. This module is synchronous at the
boundary: ``run()`` drives the async ``Debater.ask`` calls through
``asyncio.run`` once per round sweep.

# allow: SIZE_OK - the frozen interface (INTERFACES section 14) requires the
# whole round loop, gate/repair logic, resume state machine, and dry-run planner
# to live in this single module, and task ownership forbids splitting it.
"""

from __future__ import annotations

import asyncio
import json
import random
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict

from .accounting import Accounting, CallRecord
from .anonymize import invert_map, peer_map
from .config import Config, ConfigError, effective_cross_rounds, resolve_credence
from .debater.base import AgentCallResult, AskRequest, Debater
from .gates import evaluate_gate, open_claim_ids_for
from .gates import repair_instruction as gate_repair_instruction
from .models import (
    AgentResponse,
    ChairNote,
    Claim,
    Framing,
    FramingDefinition,
    FramingInterpretation,
    Ledger,
    RoundHistoryEntry,
    RoundSpec,
    apply_claim_ops,
    apply_crux_notes,
    apply_position,
    apply_rebuttal_responses,
    apply_reviews,
    compute_ledger_hash,
    next_claim_id,
    transition_claim_states,
    validate_round_requirements,
)
from .protocol.rounds import (
    RoundExtras,
    build_round_material,
    cross_round_key,
    round_plan,
    round_sequence,
)
from .render import (
    ConsoleRenderer,
    build_verdict,
    compute_endorsement_outcome,
    render_verdict_json,
    render_verdict_md,
)
from .store import RunStore

__all__ = [
    "OrchestratorOptions",
    "HumanIO",
    "RunResult",
    "Orchestrator",
    "build_dry_run_plan",
]

_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime(_UTC_FORMAT)


def _stdin_is_tty() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


class _AbortRun(Exception):
    """Internal control flow for an unrepairable run failure."""

    def __init__(self, reason: str, exit_code: int = 3) -> None:
        self.reason = reason
        self.exit_code = exit_code
        super().__init__(reason)


# ---------------------------------------------------------------------------
# Public contracts (frozen, INTERFACES section 14)
# ---------------------------------------------------------------------------


@dataclass
class OrchestratorOptions:
    resume: bool = False
    dry_run: bool = False


class HumanIO(Protocol):
    """Minimal human gate seam (non-TTY / absent impls skip the gate)."""

    def read_chair_note(self, summary: str) -> str | None: ...


class RunResult(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    status: str
    run_dir: Path
    verdict_md_path: Path | None = None
    verdict_json_path: Path | None = None
    ledger_path: Path | None = None
    accounting_path: Path | None = None
    exit_code: int = 0
    aborted: bool = False


class _NullRenderer:
    """No-op renderer used when the caller passes ``renderer=None``."""

    def banner(self, **_kwargs: Any) -> None: ...
    def round_start(self, *_args: Any, **_kwargs: Any) -> None: ...
    def agent_result(self, *_args: Any, **_kwargs: Any) -> None: ...
    def gate_failures(self, *_args: Any, **_kwargs: Any) -> None: ...
    def ledger_stats(self, *_args: Any, **_kwargs: Any) -> None: ...
    def dry_run(self, *_args: Any, **_kwargs: Any) -> None: ...
    def human_gate_summary(self, _ledger: Ledger) -> str:
        return ""
    def summary(self, _result: dict) -> None: ...


# ---------------------------------------------------------------------------
# Dry-run plan
# ---------------------------------------------------------------------------


def _dry_extras(round_key: str, agents: list[str]) -> RoundExtras | None:
    if round_key == "R1b":
        payload = {
            agent: {
                "about_me_from_peer": "Peer-1",
                "restatement": "placeholder restatement about this debater",
            }
            for agent in agents
        }
        return RoundExtras(steelman_review_payload=payload)
    if round_key == "R-endorse":
        statements = {
            f"S{index + 1}": {
                "statement": "placeholder final statement",
                "bottom_line": "placeholder bottom line",
                "confidence": 0.5,
                "credence": None,
            }
            for index in range(len(agents))
        }
        return RoundExtras(final_statements=statements)
    return None


def build_dry_run_plan(config: Config, language: str) -> list[dict]:
    """Estimate every protocol round without creating a run dir or calling a model."""
    cross = effective_cross_rounds(config)
    agents = [agent.name for agent in config.agents]
    sequence = round_sequence(cross)

    proposer = agents[0] if agents else "A"
    framing = Framing(
        question="<topic>",
        interpretations=[
            FramingInterpretation(
                id="i001",
                text="placeholder interpretation of the topic",
                proposed_by_agent=proposer,
            )
        ],
        definitions=[
            FramingDefinition(
                id="D1",
                term="placeholder term",
                definition="placeholder definition",
                proposed_by_agent=proposer,
            )
        ],
        scope_notes=[],
        sub_questions=[],
        credence_enabled=config.credence == "always",
    )
    ledger = Ledger(
        topic="<topic>",
        language=language,
        credence_enabled=framing.credence_enabled,
        framing=framing,
        claims=[],
        positions={},
        cruxes=[],
    )

    rows: list[dict] = []
    for round_key in sequence:
        plan = round_plan(round_key, cross_total=cross)
        material = build_round_material(
            round_key, ledger, config, language, _dry_extras(round_key, agents)
        )
        briefing_bytes = sum(
            len(item.briefing_md.encode("utf-8")) for item in material.values()
        )
        ledger_view_bytes = sum(
            len(json.dumps(item.ledger_view, ensure_ascii=False).encode("utf-8"))
            for item in material.values()
        )
        rows.append(
            {
                "round": round_key,
                "agents": len(agents),
                "calls": len(agents),
                "briefing_bytes": briefing_bytes,
                "ledger_view_bytes": ledger_view_bytes,
                "note": plan.kind,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


class Orchestrator:
    """Drives the full protocol for one run directory."""

    def __init__(
        self,
        store: RunStore,
        config: Config,
        debaters: dict[str, Debater],
        *,
        options: OrchestratorOptions | None = None,
        renderer: ConsoleRenderer | None = None,
        human_io: HumanIO | None = None,
    ) -> None:
        self.store = store
        self.config = config
        self.debaters = debaters
        self.options = options or OrchestratorOptions()
        self.renderer = renderer if renderer is not None else _NullRenderer()
        self.human_io = human_io
        self.accounting = Accounting(store.meta.run_id)

        self._agents: list[str] = [agent.name for agent in config.agents]
        self._sorted_agents: list[str] = sorted(self._agents)
        self._language: str = store.meta.language
        self._cross: int = 0
        self._total_rounds: int = 0
        self._last_hash: str | None = None

    # -- entrypoint -------------------------------------------------------

    def run(self) -> RunResult:
        try:
            if self.options.dry_run:
                return self._run_dry()
            if self.options.resume:
                return self._run_resume()
            return self._run_fresh()
        except KeyboardInterrupt:
            return self._abort("interrupted by SIGINT", 130)
        except _AbortRun as exc:
            return self._abort(exc.reason, exc.exit_code)

    # -- run modes --------------------------------------------------------

    def _run_dry(self) -> RunResult:
        rows = build_dry_run_plan(self.config, self.store.meta.language)
        self.renderer.dry_run(rows)
        return RunResult(
            status="dry_run", run_dir=self.store.run_dir, exit_code=0, aborted=False
        )

    def _run_fresh(self) -> RunResult:
        topic = self.store.meta.topic
        ledger = Ledger(
            topic=topic,
            language=self.store.meta.language,
            credence_enabled=False,
            framing=Framing(
                question=topic,
                interpretations=[],
                definitions=[],
                scope_notes=[],
                sub_questions=[],
                credence_enabled=False,
            ),
            claims=[],
            positions={},
            cruxes=[],
            round_history=[],
            chair_notes=[],
            status="in_progress",
        )
        self.store.meta.protocol = {
            "cross_rounds_effective": effective_cross_rounds(self.config),
            "forced_reason": None,
            "cross_terminated": False,
            "cross_rounds_done": 0,
        }
        self.store.save_meta()
        # Persist the initial ledger so a SIGINT during R-1 still leaves a
        # resumable (and abortable) run directory behind.
        self.store.save_ledger(ledger)
        self.renderer.banner(
            run_dir=self.store.run_dir,
            topic=topic,
            language=self.store.meta.language,
            agents=[
                {"name": agent.name, "model": agent.model}
                for agent in self.config.agents
            ],
        )
        return self._execute(ledger, resume=False)

    def _run_resume(self) -> RunResult:
        authoritative = Config.model_validate(self.store.meta.config)
        provided = self.config.model_dump()
        if provided != authoritative.model_dump() and provided != Config().model_dump():
            raise ConfigError(
                [
                    "resume: provided config conflicts with the run's meta.config; "
                    "resume uses the stored configuration"
                ]
            )
        self.config = authoritative
        self._agents = [agent.name for agent in self.config.agents]
        self._sorted_agents = sorted(self._agents)
        self._language = self.store.meta.language

        for name, debater in self.debaters.items():
            session = self.store.meta.sessions.get(name)
            if session:
                debater.session_id = session

        if (
            self.store.meta.status in ("settled", "deadlocked")
            and (self.store.run_dir / "verdict.json").exists()
        ):
            return self._completed_result()

        ledger = self.store.load_ledger()
        if ledger is None:
            raise _AbortRun("resume: ledger.json is missing", 3)

        self._seed_accounting()
        return self._execute(ledger, resume=True)

    def _completed_result(self) -> RunResult:
        run_dir = self.store.run_dir
        status = self.store.meta.status
        verdict_json = run_dir / "verdict.json"
        try:
            status = json.loads(verdict_json.read_text(encoding="utf-8")).get(
                "status", status
            )
        except (OSError, ValueError):
            pass
        verdict_md = run_dir / "verdict.md"
        ledger_path = run_dir / "ledger.json"
        accounting_path = run_dir / "accounting.json"
        return RunResult(
            status=status,
            run_dir=run_dir,
            verdict_md_path=verdict_md if verdict_md.exists() else None,
            verdict_json_path=verdict_json if verdict_json.exists() else None,
            ledger_path=ledger_path if ledger_path.exists() else None,
            accounting_path=accounting_path if accounting_path.exists() else None,
            exit_code=0,
            aborted=False,
        )

    # -- core execution ---------------------------------------------------

    def _execute(self, ledger: Ledger, *, resume: bool) -> RunResult:
        self._cross = effective_cross_rounds(self.config)
        self._total_rounds = len(round_sequence(self._cross))
        self._last_hash = None

        if self._skip_done("R-1", resume, credence_required=False):
            self._last_hash = self._recorded_hash("R-1")
        else:
            responses = self._simple_round("R-1", ledger, credence_required=False)
            framing = self._merge_framing(responses)
            ledger.framing = framing
            ledger.credence_enabled = framing.credence_enabled
            self.store.save_framing(framing)
            self._finish_round("R-1", ledger, self._summary_framing(framing))

        if self._skip_done("R0", resume, credence_required=ledger.credence_enabled):
            self._last_hash = self._recorded_hash("R0") or self._last_hash
        else:
            responses = self._simple_round(
                "R0", ledger, credence_required=ledger.credence_enabled
            )
            round_index = round_plan("R0", self._cross).index
            for agent in self._sorted_agents:
                response = responses[agent]
                if response.position is not None:
                    apply_position(ledger, agent, response.position)
                for draft in response.claims:
                    ledger.claims.append(
                        Claim(
                            id=next_claim_id(ledger),
                            author=agent,
                            text=draft.text,
                            confidence=draft.confidence,
                            status="open",
                            created_round=round_index,
                            updated_round=round_index,
                        )
                    )
            for agent in self._sorted_agents:
                apply_crux_notes(
                    ledger, agent, responses[agent].crux_notes, round_index
                )
            self._finish_round("R0", ledger, self._summary_claims(ledger, "R0"))

        if self._skip_done("R1a", resume, credence_required=False):
            self._last_hash = self._recorded_hash("R1a") or self._last_hash
        else:
            responses = self._simple_round("R1a", ledger, credence_required=False)
            round_index = round_plan("R1a", self._cross).index
            restatements: dict[str, dict[str, dict[str, str]]] = {}
            for reviewer in self._sorted_agents:
                inverse = self._invert_for(reviewer)
                for item in responses[reviewer].steelman:
                    author = inverse.get(item.target_peer)
                    if author is None:
                        continue
                    restatements.setdefault(author, {})[reviewer] = {
                        "restatement": item.restatement,
                        "strongest_remaining_objection": (
                            item.strongest_remaining_objection
                        ),
                    }
            verification = {
                author: self._first_peer(author) for author in self._agents
            }
            self.store.meta.steelman = {
                "restatements": restatements,
                "disputed": {},
                "verified": {},
                "verification": verification,
            }
            for agent in self._sorted_agents:
                apply_crux_notes(
                    ledger, agent, responses[agent].crux_notes, round_index
                )
            self.store.save_meta()
            self._finish_round("R1a", ledger, self._summary_cruxes(ledger, "R1a"))

        if self._skip_done("R1b", resume, credence_required=False):
            self._last_hash = self._recorded_hash("R1b") or self._last_hash
        else:
            self._run_r1b(ledger)
            self.store.save_meta()
            self._finish_round("R1b", ledger, self._summary_steelman(ledger))

        self._maybe_human_gate(
            ledger, "after_steelman", self._after_steelman_index()
        )

        forced_reason = self.store.meta.protocol.get("forced_reason")
        cross_terminated = bool(self.store.meta.protocol.get("cross_terminated"))
        streak = 0
        for k in range(1, self._cross + 1):
            if cross_terminated:
                continue
            round_key = cross_round_key(k)
            if self._skip_done(
                round_key, resume, credence_required=ledger.credence_enabled
            ):
                self._last_hash = self._recorded_hash(round_key) or self._last_hash
                continue

            plan = round_plan(round_key, self._cross)
            responses = self._cross_round(round_key, plan, ledger)
            for agent in self._sorted_agents:
                response = responses[agent]
                apply_reviews(ledger, agent, response.reviews, plan.index)
                ledger_errors = apply_rebuttal_responses(
                    ledger, agent, response.rebuttal_responses, plan.index
                )
                ledger_errors += apply_claim_ops(
                    ledger,
                    agent,
                    response.claim_ops,
                    plan.index,
                    self.config.claim_limits.per_round_new,
                )
                if ledger_errors:
                    raise _AbortRun(
                        f"{agent} {round_key} produced invalid ledger "
                        f"operations: {ledger_errors}",
                        3,
                    )
                if response.position is not None:
                    apply_position(ledger, agent, response.position)
                apply_crux_notes(ledger, agent, response.crux_notes, plan.index)
            transition_claim_states(ledger, plan.index, self._sorted_agents)

            new_hash = compute_ledger_hash(ledger)
            previous = self._last_hash
            unchanged = previous is not None and new_hash == previous
            streak = streak + 1 if unchanged else 0

            terminate = False
            reason: str | None = None
            if unchanged:
                terminate = True
            elif streak >= 2:
                terminate = True
                reason = "no_progress"
            elif k == self._cross:
                terminate = True
                reason = "max_rounds"

            ledger.round_history.append(
                RoundHistoryEntry(
                    round=round_key,
                    timestamp=_utc_now(),
                    summary=self._summary_claims(ledger, round_key),
                    ledger_hash=new_hash,
                )
            )
            self.store.save_ledger(ledger)
            self.store.mark_round_done(round_key, new_hash)
            self._save_accounting()
            self._archive_all(round_key)
            self._last_hash = new_hash
            self.store.meta.protocol["cross_rounds_done"] = k
            self.renderer.ledger_stats(ledger)
            self.store.save_meta()

            if terminate:
                forced_reason = reason
                cross_terminated = True
                self.store.meta.protocol["cross_terminated"] = True
                self.store.meta.protocol["forced_reason"] = reason
                self.store.save_meta()
                break

        if self._cross == 0 and not cross_terminated:
            forced_reason = "max_rounds"
            self.store.meta.protocol["cross_terminated"] = True
            self.store.meta.protocol["forced_reason"] = "max_rounds"
            self.store.save_meta()

        self._maybe_human_gate(
            ledger, "before_final", round_plan("R-final", self._cross).index
        )

        if self._skip_done(
            "R-final", resume, credence_required=ledger.credence_enabled
        ):
            self._last_hash = self._recorded_hash("R-final") or self._last_hash
            final_responses = self._load_responses("R-final")
        else:
            responses = self._simple_round(
                "R-final", ledger, credence_required=ledger.credence_enabled
            )
            for agent in self._sorted_agents:
                if responses[agent].position is not None:
                    apply_position(ledger, agent, responses[agent].position)
            names = list(self._agents)
            random.Random(self.store.meta.run_id).shuffle(names)
            self.store.meta.final_statement_map = {
                f"S{index + 1}": names[index] for index in range(len(names))
            }
            self.store.save_meta()
            self._finish_round("R-final", ledger, self._summary_final(ledger))
            final_responses = responses

        if self._skip_done("R-endorse", resume, credence_required=False):
            self._last_hash = self._recorded_hash("R-endorse") or self._last_hash
            endorsement_responses = self._load_responses("R-endorse")
        else:
            responses = self._simple_round(
                "R-endorse",
                ledger,
                credence_required=False,
                extras=RoundExtras(
                    final_statements=self._final_statement_payload(ledger)
                ),
            )
            endorsement_responses = responses
            self._finish_round(
                "R-endorse", ledger, self._summary_endorse(endorsement_responses)
            )
        return self._build_and_save_verdict(
            ledger, final_responses, endorsement_responses, forced_reason
        )

    # -- round executors --------------------------------------------------

    def _simple_round(
        self,
        round_key: str,
        ledger: Ledger,
        *,
        credence_required: bool,
        extras: RoundExtras | None = None,
    ) -> dict[str, AgentResponse]:
        plan = round_plan(round_key, self._cross)
        self.renderer.round_start(
            round_key, plan.display_name, plan.index, self._total_rounds
        )
        material = build_round_material(
            round_key, ledger, self.config, self._language, extras
        )
        for agent in self._agents:
            item = material[agent]
            self.store.write_agent_inputs(
                agent, round_key, item.briefing_md, item.ledger_view
            )

        spec = self._make_spec(round_key, credence_required=credence_required)
        specs = [
            {
                "agent": agent,
                "round_key": round_key,
                "round_name": plan.response_round,
                "attempt": self._next_attempt(round_key, agent),
            }
            for agent in self._agents
        ]
        results = {result.agent: result for result in self._invoke(specs)}
        for agent in self._agents:
            result = results[agent]
            if not result.ok or result.response is None:
                raise _AbortRun(f"{agent} {round_key} call failed: {result.error}", 3)

        responses: dict[str, AgentResponse] = {}
        for agent in self._agents:
            responses[agent] = self._validate_with_repair(
                agent, round_key, spec, results[agent].response, plan.response_round
            )
            responses[agent] = self._enforce_chair_note_response(
                agent,
                round_key,
                spec,
                plan.response_round,
                responses[agent],
                ledger,
            )
            self.store.mark_agent_done(round_key, agent)
        return responses

    def _cross_round(
        self, round_key: str, plan: Any, ledger: Ledger
    ) -> dict[str, AgentResponse]:
        self.renderer.round_start(
            round_key, plan.display_name, plan.index, self._total_rounds
        )
        material = build_round_material(
            round_key, ledger, self.config, self._language
        )
        for agent in self._agents:
            item = material[agent]
            self.store.write_agent_inputs(
                agent, round_key, item.briefing_md, item.ledger_view
            )

        snapshot = {
            agent: open_claim_ids_for(ledger, agent) for agent in self._agents
        }
        spec = self._make_spec(
            round_key, credence_required=ledger.credence_enabled
        )
        specs = [
            {
                "agent": agent,
                "round_key": round_key,
                "round_name": plan.response_round,
                "attempt": self._next_attempt(round_key, agent),
            }
            for agent in self._agents
        ]
        results = {result.agent: result for result in self._invoke(specs)}
        responses: dict[str, AgentResponse] = {}
        for agent in self._agents:
            result = results[agent]
            if not result.ok or result.response is None:
                raise _AbortRun(f"{agent} {round_key} call failed: {result.error}", 3)
            responses[agent] = result.response

        for agent in self._sorted_agents:
            response = responses[agent]
            gate = evaluate_gate(
                agent,
                ledger,
                response,
                spec,
                target_claim_ids=snapshot[agent],
                chair_note_round=self._chair_note_round(ledger),
                step_index=plan.index,
            )
            repairs = 0
            while not gate.passed:
                self.renderer.gate_failures(agent, gate.failures)
                if repairs >= self.config.max_repair_retries:
                    raise _AbortRun(
                        f"{agent} {round_key} gate failed after repair: "
                        f"{', '.join(gate.failures)}",
                        3,
                    )
                repairs += 1
                repair_result = self._invoke(
                    [
                        {
                            "agent": agent,
                            "round_key": round_key,
                            "round_name": plan.response_round,
                            "attempt": self._next_attempt(round_key, agent),
                            "repair_errors": [
                                gate_repair_instruction(
                                    gate.failures,
                                    gate.details,
                                    self.store.response_path(
                                        agent, round_key
                                    ).name,
                                )
                            ],
                        }
                    ]
                )[0]
                if not repair_result.ok or repair_result.response is None:
                    raise _AbortRun(
                        f"{agent} {round_key} repair call failed: "
                        f"{repair_result.error}",
                        3,
                    )
                response = repair_result.response
                responses[agent] = response
                gate = evaluate_gate(
                    agent,
                    ledger,
                    response,
                    spec,
                    target_claim_ids=snapshot[agent],
                    chair_note_round=self._chair_note_round(ledger),
                    step_index=plan.index,
                )
            self.store.mark_agent_done(round_key, agent)

        return responses

    def _run_r1b(self, ledger: Ledger) -> None:
        steelman = self.store.meta.steelman
        restatements = steelman.get("restatements", {}) or {}
        verification = steelman.get("verification", {}) or {}

        payload: dict[str, dict[str, Any]] = {}
        for author in self._agents:
            reviewer = verification.get(author) or self._first_peer(author)
            entry = (restatements.get(author, {}) or {}).get(reviewer) or {}
            payload[author] = {
                "about_me_from_peer": self._label_for(author, reviewer),
                "restatement": entry.get("restatement", ""),
            }

        responses = self._simple_round(
            "R1b",
            ledger,
            credence_required=False,
            extras=RoundExtras(steelman_review_payload=payload),
        )

        disputed = steelman.setdefault("disputed", {})
        verified = steelman.setdefault("verified", {})
        for author in self._sorted_agents:
            review_items = responses[author].steelman_review
            if not review_items:
                disputed[author] = "no steelman review returned"
                continue
            review = review_items[0]
            if review.accurate:
                verified[author] = True
                disputed.pop(author, None)
                continue

            reviewer = verification.get(author) or self._first_peer(author)
            correction = (
                review.correction.strip()
                or review.missing.strip()
                or "restatement was marked inaccurate"
            )
            confirmed = False
            for _ in range(self.config.rounds.max_steelman_retries):
                # 1. Re-ask the reviewer to revise its restatement about the
                # author, then refresh the injected payload.
                material = build_round_material(
                    "R1a", ledger, self.config, self._language
                )
                reviewer_item = material[reviewer]
                self.store.write_agent_inputs(
                    reviewer,
                    "R1a",
                    reviewer_item.briefing_md,
                    reviewer_item.ledger_view,
                )
                reviewer_result = self._invoke(
                    [
                        {
                            "agent": reviewer,
                            "round_key": "R1a",
                            "round_name": "steelman",
                            "attempt": self._next_attempt("R1a", reviewer),
                            "repair_errors": [correction],
                        }
                    ]
                )[0]
                if not reviewer_result.ok or reviewer_result.response is None:
                    break
                inverse = self._invert_for(reviewer)
                revised: dict[str, str] | None = None
                for steel in reviewer_result.response.steelman:
                    if inverse.get(steel.target_peer) == author:
                        revised = {
                            "restatement": steel.restatement,
                            "strongest_remaining_objection": (
                                steel.strongest_remaining_objection
                            ),
                        }
                        break
                if revised is None:
                    break
                restatements.setdefault(author, {})[reviewer] = revised
                payload[author] = {
                    "about_me_from_peer": self._label_for(author, reviewer),
                    "restatement": revised["restatement"],
                }

                # 2. Re-ask the author to re-validate the revised restatement.
                r1b_material = build_round_material(
                    "R1b",
                    ledger,
                    self.config,
                    self._language,
                    RoundExtras(
                        steelman_review_payload={author: payload[author]}
                    ),
                )
                author_item = r1b_material[author]
                self.store.write_agent_inputs(
                    author,
                    "R1b",
                    author_item.briefing_md,
                    author_item.ledger_view,
                )
                author_result = self._invoke(
                    [
                        {
                            "agent": author,
                            "round_key": "R1b",
                            "round_name": "steelman_review",
                            "attempt": self._next_attempt("R1b", author),
                            "repair_errors": [
                                "The steelman restatement about you was "
                                "revised. Re-validate it."
                            ],
                        }
                    ]
                )[0]
                if not author_result.ok or author_result.response is None:
                    break
                responses[author] = author_result.response
                new_items = author_result.response.steelman_review
                if not new_items:
                    break
                new_review = new_items[0]
                if new_review.accurate:
                    verified[author] = True
                    confirmed = True
                    disputed.pop(author, None)
                    break
                correction = (
                    new_review.correction.strip()
                    or new_review.missing.strip()
                    or correction
                )

            if confirmed:
                continue
            disputed[author] = correction
            for claim in ledger.claims:
                if claim.author == author and claim.status != "withdrawn":
                    claim.steelman_disputed = True

    # -- verdict ----------------------------------------------------------

    def _build_and_save_verdict(
        self,
        ledger: Ledger,
        final_responses: dict[str, AgentResponse],
        endorsement_responses: dict[str, AgentResponse],
        forced_reason: str | None,
    ) -> RunResult:
        outcome, _majority = compute_endorsement_outcome(
            dict(self.store.meta.final_statement_map),
            endorsement_responses,
            forced_reason is not None,
        )
        self.store.meta.protocol["forced_reason"] = forced_reason
        data = build_verdict(
            ledger,
            final_responses,
            endorsement_responses,
            self.store.meta,
            self.config,
            forced_reason,
        )
        md_path, json_path = self.store.save_verdict(
            render_verdict_md(data), render_verdict_json(data)
        )

        ledger.status = "deadlocked" if outcome == "deadlocked" else "settled"
        self.store.meta.status = ledger.status
        self.store.save_ledger(ledger)
        self.store.save_meta()
        self._save_accounting()

        result = RunResult(
            status=outcome,
            run_dir=self.store.run_dir,
            verdict_md_path=md_path,
            verdict_json_path=json_path,
            ledger_path=self.store.run_dir / "ledger.json",
            accounting_path=self._accounting_path(),
            exit_code=0,
            aborted=False,
        )
        self.renderer.summary(result.model_dump())
        return result

    # -- response validation / invocation ---------------------------------

    def _validate_with_repair(
        self,
        agent: str,
        round_key: str,
        spec: RoundSpec,
        response: AgentResponse,
        round_name: str,
    ) -> AgentResponse:
        errors = validate_round_requirements(response, spec)
        repairs = 0
        while errors:
            if repairs >= self.config.max_repair_retries:
                raise _AbortRun(
                    f"{agent} {round_key} response invalid: {'; '.join(errors)}", 3
                )
            repairs += 1
            result = self._invoke(
                [
                    {
                        "agent": agent,
                        "round_key": round_key,
                        "round_name": round_name,
                        "attempt": self._next_attempt(round_key, agent),
                        "repair_errors": errors,
                    }
                ]
            )[0]
            if not result.ok or result.response is None:
                raise _AbortRun(
                    f"{agent} {round_key} repair call failed: {result.error}", 3
                )
            response = result.response
            errors = validate_round_requirements(response, spec)
        return response

    def _chair_note_round(self, ledger: Ledger) -> int | None:
        """Index of the round the latest chair note was injected into."""
        if not ledger.chair_notes:
            return None
        return max(note.round for note in ledger.chair_notes)

    def _enforce_chair_note_response(
        self,
        agent: str,
        round_key: str,
        spec: RoundSpec,
        round_name: str,
        response: AgentResponse,
        ledger: Ledger,
    ) -> AgentResponse:
        """Require a non-empty chair_note_response in the injected round."""
        target_index = round_plan(round_key, self._cross).index
        if self._chair_note_round(ledger) != target_index:
            return response

        repairs = 0
        while not (response.chair_note_response or "").strip():
            if repairs >= self.config.max_repair_retries:
                raise _AbortRun(
                    f"{agent} {round_key} did not answer the chair note after "
                    "repair",
                    3,
                )
            repairs += 1
            result = self._invoke(
                [
                    {
                        "agent": agent,
                        "round_key": round_key,
                        "round_name": round_name,
                        "attempt": self._next_attempt(round_key, agent),
                        "repair_errors": [
                            "chair_note_unanswered: respond explicitly to the "
                            "injected chair note in chair_note_response."
                        ],
                    }
                ]
            )[0]
            if not result.ok or result.response is None:
                raise _AbortRun(
                    f"{agent} {round_key} repair call failed: {result.error}", 3
                )
            response = result.response
            if validate_round_requirements(response, spec):
                response = self._validate_with_repair(
                    agent, round_key, spec, response, round_name
                )
        return response

    def _invoke(self, specs: list[dict[str, Any]]) -> list[AgentCallResult]:
        results = asyncio.run(self._ask_all(specs))
        for spec, result in zip(specs, results):
            self._record_call(spec, result)
        return results

    async def _ask_all(self, specs: list[dict[str, Any]]) -> list[AgentCallResult]:
        return await asyncio.gather(*(self._ask_one(spec) for spec in specs))

    async def _ask_one(self, spec: dict[str, Any]) -> AgentCallResult:
        agent = spec["agent"]
        round_key = spec["round_key"]
        request = AskRequest(
            agent=agent,
            round_key=round_key,
            round_name=spec["round_name"],
            briefing_path=self.store.briefing_path(agent, round_key),
            ledger_view_path=self.store.ledger_view_path(agent, round_key),
            response_path=self.store.response_path(agent, round_key),
            raw_path=self.store.raw_path(
                agent, round_key, attempt=int(spec["attempt"])
            ),
            attempt=int(spec["attempt"]),
            repair_errors=list(spec.get("repair_errors") or []),
            timeout_s=self.config.timeout_s,
        )
        return await self.debaters[agent].ask(request)

    def _record_call(self, spec: dict[str, Any], result: AgentCallResult) -> None:
        self.accounting.record(
            CallRecord(
                agent=result.agent,
                model=self._model_for(result.agent),
                round_key=result.round_key,
                round_name=spec.get("round_name", ""),
                attempt=result.attempt,
                session_id=result.session_id,
                session_rebuilt=result.session_rebuilt,
                started_at=result.started_at,
                duration_s=result.duration_s,
                ok=result.ok,
                usage=result.usage,
                error=result.error,
            )
        )
        if result.session_id:
            self.store.meta.sessions[result.agent] = result.session_id
        if result.session_rebuilt:
            self.store.meta.session_rebuilt[result.agent] = True
        self.renderer.agent_result(
            result.agent,
            result.ok,
            result.duration_s,
            result.usage,
            attempt=result.attempt,
            error=result.error,
        )

    # -- human gate -------------------------------------------------------

    def _maybe_human_gate(
        self, ledger: Ledger, phase: str, next_index: int
    ) -> None:
        if self.config.human_gate == "none":
            return
        if self.config.human_gate != phase:
            return
        if self.store.meta.protocol.get("human_gate_done"):
            return

        if self.human_io is None or not _stdin_is_tty():
            self._note("human gate skipped: no interactive TTY")
            self.store.meta.protocol["human_gate_done"] = True
            self.store.save_meta()
            return

        summary = self.renderer.human_gate_summary(ledger)
        self._note(self._steelman_summary())
        note = self.human_io.read_chair_note(summary)
        if note and note.strip() and not ledger.chair_notes:
            ledger.chair_notes.append(
                ChairNote(id="n001", round=next_index, text=note.strip())
            )
            self.store.save_ledger(ledger)
        self.store.meta.protocol["human_gate_done"] = True
        self.store.save_meta()

    def _note(self, message: str) -> None:
        console = getattr(self.renderer, "console", None)
        if console is not None:
            console.print(f"[dim]{message}[/dim]")

    # -- resume helpers ---------------------------------------------------

    def _skip_done(
        self, round_key: str, resume: bool, *, credence_required: bool
    ) -> bool:
        if not resume:
            return False
        if not self.store.is_round_done(round_key):
            return False
        spec = self._make_spec(round_key, credence_required=credence_required)
        for agent in self._agents:
            if not self.store.has_valid_response(agent, round_key, spec):
                raise _AbortRun(
                    f"resume: completed round {round_key} has an invalid "
                    f"archived response for {agent}",
                    3,
                )
        return True

    def _load_responses(self, round_key: str) -> dict[str, AgentResponse]:
        responses: dict[str, AgentResponse] = {}
        for agent in self._agents:
            payload = self.store.read_response_json(agent, round_key)
            if payload is None:
                raise _AbortRun(
                    f"resume: missing response for {agent} in {round_key}", 3
                )
            responses[agent] = AgentResponse.model_validate(payload)
        return responses

    def _recorded_hash(self, round_key: str) -> str | None:
        hashes = self.store.meta.rounds.get(round_key, {}).get("hashes") or []
        return hashes[-1] if hashes else None

    def _seed_accounting(self) -> None:
        path = self.store.run_dir / "accounting.json"
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for record in data.get("per_call", []) or []:
            try:
                self.accounting.record(CallRecord.model_validate(record))
            except (ValueError, TypeError):
                continue

    # -- abort ------------------------------------------------------------

    def _abort(self, reason: str, exit_code: int) -> RunResult:
        disk_ledger = self.store.load_ledger()
        if disk_ledger is not None:
            disk_ledger.status = "aborted"
            self.store.save_ledger(disk_ledger)
        self.store.meta.status = "aborted"
        self.store.meta.protocol["forced_reason"] = reason
        if reason not in self.store.meta.errors:
            self.store.meta.errors.append(reason)
        self.store.save_meta()
        self._save_accounting()

        if exit_code == 130:
            self._note(
                f"run interrupted; resume with: debate run --resume "
                f"{self.store.run_dir}"
            )
        ledger_path = self.store.run_dir / "ledger.json"
        return RunResult(
            status="aborted",
            run_dir=self.store.run_dir,
            verdict_md_path=None,
            verdict_json_path=None,
            ledger_path=ledger_path if ledger_path.exists() else None,
            accounting_path=self._accounting_path(),
            exit_code=exit_code,
            aborted=True,
        )

    def _save_accounting(self) -> None:
        self.store.save_accounting(self.accounting.report())

    def _accounting_path(self) -> Path:
        return self.store.run_dir / "accounting.json"

    # -- small helpers ----------------------------------------------------

    def _make_spec(
        self, round_key: str, *, credence_required: bool
    ) -> RoundSpec:
        plan = round_plan(round_key, self._cross)
        return RoundSpec(
            round_key=round_key,
            response_round=plan.response_round,  # type: ignore[arg-type]
            index=plan.index,
            credence_required=credence_required,
            max_initial_claims=self.config.claim_limits.initial,
            max_new_claims=self.config.claim_limits.per_round_new,
        )

    def _round_state(self, round_key: str) -> dict[str, Any]:
        state = self.store.meta.rounds.setdefault(
            round_key,
            {"done": False, "agents_done": [], "attempts": {}, "hashes": []},
        )
        state.setdefault("done", False)
        state.setdefault("agents_done", [])
        state.setdefault("attempts", {})
        state.setdefault("hashes", [])
        return state

    def _next_attempt(self, round_key: str, agent: str) -> int:
        state = self._round_state(round_key)
        attempt = int(state["attempts"].get(agent, 0)) + 1
        state["attempts"][agent] = attempt
        return attempt

    def _model_for(self, agent: str) -> str:
        for config_agent in self.config.agents:
            if config_agent.name == agent:
                return config_agent.model
        return ""

    def _first_peer(self, author: str) -> str:
        for agent in self._agents:
            if agent != author:
                return agent
        return author

    def _invert_for(self, agent: str) -> dict[str, str]:
        mapping = self.store.meta.anonymization.get(agent) or peer_map(
            self._agents, agent
        )
        return invert_map(mapping)

    def _label_for(self, author: str, reviewer: str) -> str:
        mapping = self.store.meta.anonymization.get(author) or peer_map(
            self._agents, author
        )
        return mapping.get(reviewer, "Peer-1")

    def _after_steelman_index(self) -> int:
        if self._cross > 0:
            return round_plan(cross_round_key(1), self._cross).index
        return round_plan("R-final", self._cross).index

    def _merge_framing(self, responses: dict[str, AgentResponse]) -> Framing:
        interpretations: list[FramingInterpretation] = []
        definitions: list[FramingDefinition] = []
        scope_notes: list[str] = []
        sub_questions: list[str] = []
        seen_interp: set[str] = set()
        seen_def: set[tuple[str, str]] = set()
        seen_scope: set[str] = set()
        seen_question: set[str] = set()
        votes: list[bool] = []

        for agent in self._sorted_agents:
            framing = responses[agent].framing
            if framing is None:
                continue
            votes.append(bool(framing.credence_applicable))

            for text in framing.interpretations:
                key = (text or "").strip().casefold()
                if key and key not in seen_interp:
                    seen_interp.add(key)
                    interpretations.append(
                        FramingInterpretation(
                            id=f"i{len(interpretations) + 1:03d}",
                            text=text,
                            proposed_by_agent=agent,
                        )
                    )
            for definition in framing.definitions:
                key = (
                    (definition.term or "").strip().casefold(),
                    (definition.definition or "").strip().casefold(),
                )
                if key not in seen_def:
                    seen_def.add(key)
                    definitions.append(
                        FramingDefinition(
                            id=f"D{len(definitions) + 1}",
                            term=definition.term,
                            definition=definition.definition,
                            proposed_by_agent=agent,
                        )
                    )
            for note in framing.scope_notes:
                key = (note or "").strip().casefold()
                if key and key not in seen_scope:
                    seen_scope.add(key)
                    scope_notes.append(note)
            for question in framing.sub_questions:
                key = (question or "").strip().casefold()
                if key and key not in seen_question:
                    seen_question.add(key)
                    sub_questions.append(question)

        return Framing(
            question=self.store.meta.topic,
            interpretations=interpretations,
            definitions=definitions,
            scope_notes=scope_notes,
            sub_questions=sub_questions,
            credence_enabled=resolve_credence(self.config.credence, votes),
        )

    def _final_statement_payload(self, ledger: Ledger) -> dict[str, dict]:
        statements: dict[str, dict] = {}
        for statement_id, agent in self.store.meta.final_statement_map.items():
            position = ledger.positions.get(agent)
            statements[statement_id] = {
                "statement": position.statement if position else "",
                "bottom_line": position.bottom_line if position else "",
                "confidence": position.confidence if position else None,
                "credence": position.credence if position else None,
            }
        return statements

    # -- mechanical round summaries ---------------------------------------

    def _finish_round(self, round_key: str, ledger: Ledger, summary: str) -> None:
        ledger_hash = compute_ledger_hash(ledger)
        ledger.round_history.append(
            RoundHistoryEntry(
                round=round_key,
                timestamp=_utc_now(),
                summary=summary,
                ledger_hash=ledger_hash,
            )
        )
        self.store.save_ledger(ledger)
        self.store.mark_round_done(round_key, ledger_hash)
        self._archive_all(round_key)
        self._last_hash = ledger_hash
        self.renderer.ledger_stats(ledger)
        self._save_accounting()

    def _archive_all(self, round_key: str) -> None:
        for agent in self._agents:
            self.store.archive_agent_round(agent, round_key)


    def _summary_framing(self, framing: Framing) -> str:
        return (
            f"framing: {len(framing.interpretations)} interpretations, "
            f"{len(framing.definitions)} definitions, "
            f"credence={str(framing.credence_enabled).lower()}"
        )

    def _summary_claims(self, ledger: Ledger, round_key: str) -> str:
        counts: dict[str, int] = {}
        for claim in ledger.claims:
            counts[claim.status] = counts.get(claim.status, 0) + 1
        parts = " ".join(f"{key}={counts[key]}" for key in sorted(counts))
        return f"{round_key}: claims={len(ledger.claims)} {parts}".strip()

    def _summary_cruxes(self, ledger: Ledger, round_key: str) -> str:
        return (
            f"{round_key}: claims={len(ledger.claims)} cruxes={len(ledger.cruxes)}"
        )

    def _summary_steelman(self, ledger: Ledger) -> str:
        disputed = len(self.store.meta.steelman.get("disputed", {}) or {})
        return f"R1b: cruxes={len(ledger.cruxes)} disputed={disputed}"

    def _steelman_summary(self) -> str:
        steelman = self.store.meta.steelman or {}
        restatements = steelman.get("restatements", {}) or {}
        pairs = sum(len(by_reviewer) for by_reviewer in restatements.values())
        verified = len(steelman.get("verified", {}) or {})
        disputed = len(steelman.get("disputed", {}) or {})
        return (
            f"steelman: restatement_pairs={pairs} verified={verified} "
            f"disputed={disputed}"
        )

    def _summary_final(self, ledger: Ledger) -> str:
        return f"R-final: positions={len(ledger.positions)}"

    def _summary_endorse(
        self, responses: dict[str, AgentResponse]
    ) -> str:
        ratings = sum(len(response.endorsements) for response in responses.values())
        statements = len(self.store.meta.final_statement_map)
        return f"R-endorse: statements={statements} ratings={ratings}"




