"""Typer CLI entry point for debate-arena (INTERFACES.md §15).

Owns argument parsing, configuration-error mapping (exit 2), mock/real debater
construction, the human-gate prompt, and the final exit-code contract:
``0`` success, ``2`` config/parameter error, ``3`` run failure, ``130`` SIGINT.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

import typer
from pydantic import ValidationError
from rich.console import Console
from rich.markup import escape

from .config import (
    Config,
    ConfigError,
    ConfigOverrides,
    load_config,
    resolve_language,
)
from .debater.mock import (
    MockDebater,
    convergent_script,
    deadlock_script,
    invalid_always_script,
    invalid_once_script,
)
from .debater.opencode import OpenCodeDebater
from .orchestrator import Orchestrator, OrchestratorOptions, build_dry_run_plan
from .render import ConsoleRenderer
from .store import RunStore

__all__ = ["app", "main", "run"]

app = typer.Typer(add_completion=False, no_args_is_help=True)
console = Console()


@app.callback()
def _root() -> None:
    """Force ``run`` to stay a real subcommand (Typer may collapse a lone command)."""


_CREDENCE_VALUES = ("auto", "always", "never")
_HUMAN_VALUES = ("none", "after_steelman", "before_final")
_MOCK_SCRIPTS = {
    "converge": convergent_script,
    "deadlock": deadlock_script,
    "invalid_once": invalid_once_script,
    "invalid_always": invalid_always_script,
}


@dataclass(slots=True)
class _Execution:
    """Everything needed to drive one run through the orchestrator."""

    store: RunStore
    config: Config
    resume: bool
    mock: bool
    verbose: bool
    dry_run: bool = False

    def options(self) -> OrchestratorOptions:
        return OrchestratorOptions(resume=self.resume, dry_run=self.dry_run)


class _ChairNoteIO:
    """Human gate seam: read one optional chair note from the terminal."""

    def read_chair_note(self, summary: str) -> str | None:
        typer.echo(summary)
        try:
            note = typer.prompt("chair note (empty to skip)", default="")
        except (EOFError, KeyboardInterrupt, typer.Abort):
            return None
        text = (note or "").strip()
        return text or None


def _fail(message: str, code: int = 2) -> NoReturn:
    console.print(f"[bold red]error:[/bold red] {escape(str(message))}", highlight=False)
    raise typer.Exit(code)


def _print_dry_run(cfg: Config, topic: str) -> None:
    language = resolve_language(cfg, topic)
    rows = build_dry_run_plan(cfg, language)
    ConsoleRenderer(console=console).dry_run(rows)
    total = sum(int(row["calls"]) for row in rows)
    console.print(
        f"[bold]total calls:[/bold] {total}  "
        f"[dim](language={escape(language)}, agents={len(cfg.agents)})[/dim]"
    )


def _check_resume_overrides(
    cfg: Config, overrides: ConfigOverrides, config_path: Path | None
) -> None:
    conflicts: list[str] = []
    if overrides.no_personas and cfg.personas:
        conflicts.append("--no-personas")
    if overrides.credence is not None and overrides.credence != cfg.credence:
        conflicts.append(f"--credence {overrides.credence} (stored: {cfg.credence})")
    if overrides.human_gate is not None and overrides.human_gate != cfg.human_gate:
        conflicts.append(f"--human {overrides.human_gate} (stored: {cfg.human_gate})")
    if (
        overrides.cross_rounds is not None
        and overrides.cross_rounds != cfg.rounds.cross_exam
    ):
        conflicts.append(
            f"--cross-rounds {overrides.cross_rounds} (stored: {cfg.rounds.cross_exam})"
        )
    if config_path is not None:
        file_cfg = load_config(config_path, ConfigOverrides())
        if file_cfg.model_dump() != cfg.model_dump():
            conflicts.append(f"--config {config_path}")
    if conflicts:
        _fail(
            "resume uses the run's stored configuration; conflicting overrides "
            "ignored: " + ", ".join(conflicts) + ". Omit them or start a new run."
        )


def _build_debaters(execution: _Execution) -> dict[str, OpenCodeDebater | MockDebater]:
    cfg = execution.config
    if not execution.mock:
        return {
            agent.name: OpenCodeDebater(
                name=agent.name,
                model=agent.model,
                workdir=execution.store.agent_workdir(agent.name),
                config=cfg,
                session_id=execution.store.meta.sessions.get(agent.name),
                variant=agent.variant,
            )
            for agent in cfg.agents
        }

    script_name = (os.environ.get("DEBATE_MOCK_SCRIPT") or "converge").strip()
    script_name = script_name or "converge"
    factory = _MOCK_SCRIPTS.get(script_name)
    if factory is None:
        _fail(
            f"unknown DEBATE_MOCK_SCRIPT {script_name!r}; expected one of: "
            + ", ".join(_MOCK_SCRIPTS)
        )
    return {
        agent.name: MockDebater(name=agent.name, script=factory(), config=cfg)
        for agent in cfg.agents
    }


def _drive(execution: _Execution) -> None:
    store = execution.store
    cfg = execution.config
    renderer = ConsoleRenderer(console=console, verbose=execution.verbose)
    # Fresh runs print the banner inside Orchestrator._run_fresh; print it here
    # only for resumes so every run shows the banner exactly once.
    if execution.resume:
        renderer.banner(
            run_dir=store.run_dir,
            topic=store.meta.topic,
            language=store.meta.language,
            agents=[{"name": a.name, "model": a.model} for a in cfg.agents],
        )
    debaters = _build_debaters(execution)
    orchestrator = Orchestrator(
        store,
        cfg,
        debaters,
        options=execution.options(),
        renderer=renderer,
        human_io=_ChairNoteIO(),
    )
    try:
        result = orchestrator.run()
    except KeyboardInterrupt:
        console.print(
            "[yellow]aborted; resume with: debate run --resume "
            f"{escape(str(store.run_dir))}[/yellow]"
        )
        raise typer.Exit(130)
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001 - boundary maps every failure to exit 3
        if execution.verbose:
            console.print_exception(show_locals=False)
        else:
            console.print(
                f"[bold red]run failed:[/bold red] {escape(str(exc))}",
                highlight=False,
            )
        raise typer.Exit(3)
    raise typer.Exit(result.exit_code)


@app.command("run")
def run(
    topic: str | None = typer.Argument(None),
    resume: Path | None = typer.Option(None, "--resume"),
    config: Path | None = typer.Option(None, "--config"),
    out: Path | None = typer.Option(None, "--out"),
    no_personas: bool = typer.Option(False, "--no-personas"),
    credence: str | None = typer.Option(None, "--credence"),
    human: str | None = typer.Option(None, "--human"),
    cross_rounds: int | None = typer.Option(None, "--cross-rounds"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    verbose: bool = typer.Option(False, "--verbose"),
    mock: bool = typer.Option(False, "--mock", hidden=True),
) -> None:
    overrides = ConfigOverrides(
        no_personas=no_personas,
        credence=credence,
        human_gate=human,
        cross_rounds=cross_rounds,
    )

    if resume is not None and topic is not None:
        _fail("provide either a TOPIC or --resume, not both")
    if resume is None and topic is None:
        _fail("a TOPIC argument is required unless --resume is given")
    if credence is not None and credence not in _CREDENCE_VALUES:
        _fail(
            f"--credence must be one of {'|'.join(_CREDENCE_VALUES)}; got {credence!r}"
        )
    if human is not None and human not in _HUMAN_VALUES:
        _fail(f"--human must be one of {'|'.join(_HUMAN_VALUES)}; got {human!r}")

    try:
        if resume is not None:
            try:
                store = RunStore.load(resume)
            except (FileNotFoundError, ValidationError) as exc:
                _fail(f"cannot resume {resume}: {exc}", 3)
            try:
                cfg = Config.model_validate(store.meta.config)
            except ValidationError as exc:
                _fail(f"resume uses the run's config, but it is invalid: {exc}")
            _check_resume_overrides(cfg, overrides, config)
            if dry_run:
                _print_dry_run(cfg, store.meta.topic)
                return
            _drive(
                _Execution(
                    store=store,
                    config=cfg,
                    resume=True,
                    mock=mock,
                    verbose=verbose,
                    dry_run=dry_run,
                )
            )
            return

        cfg = load_config(config, overrides)
        if dry_run:
            _print_dry_run(cfg, topic)
            return
        base_out = out if out is not None else Path(cfg.out_dir)
        try:
            store = RunStore.create(base_out, topic, cfg, overrides.model_dump())
        except OSError as exc:
            _fail(f"could not create a run directory under {base_out}: {exc}", 3)
    except ConfigError as exc:
        _fail(str(exc))

    _drive(
        _Execution(
            store=store,
            config=cfg,
            resume=False,
            mock=mock,
            verbose=verbose,
            dry_run=dry_run,
        )
    )


def main() -> None:
    app()
