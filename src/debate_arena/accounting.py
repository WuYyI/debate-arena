"""Token and cost accounting for debate runs.

Aggregates per-call opencode usage into by-agent, by-round, and total views and
persists a pretty, atomically-written ``accounting.json``. This module has no
internal imports (stdlib + pydantic only).
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class Usage(BaseModel):
    """Accumulated token and cost usage. Token counts are integers."""

    model_config = ConfigDict(extra="ignore")

    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float = 0.0
    calls: int = 0

    def merged(self, other: "Usage") -> "Usage":
        """Return a new Usage with every field summed with ``other``."""
        return type(self)(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
            cache_write_tokens=self.cache_write_tokens + other.cache_write_tokens,
            cost_usd=self.cost_usd + other.cost_usd,
            calls=self.calls + other.calls,
        )


class CallRecord(BaseModel):
    """One model call (an ``AskRequest`` ask, including its repair retries)."""

    model_config = ConfigDict(extra="ignore")

    agent: str
    model: str
    round_key: str
    round_name: str
    attempt: int
    session_id: str | None = None
    session_rebuilt: bool = False
    started_at: str
    duration_s: float
    ok: bool
    usage: Usage = Field(default_factory=Usage)
    error: str | None = None


class AccountingReport(BaseModel):
    """Aggregated view of all recorded calls in a run."""

    model_config = ConfigDict(extra="ignore")

    run_id: str
    by_agent: dict[str, Usage] = Field(default_factory=dict)
    by_round: dict[str, Usage] = Field(default_factory=dict)
    totals: Usage = Field(default_factory=Usage)
    per_call: list[CallRecord] = Field(default_factory=list)


class Accounting:
    """Collects CallRecords and produces an AccountingReport."""

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        self._records: list[CallRecord] = []

    def record(self, rec: CallRecord) -> None:
        """Append a call record. All calls are counted, including failures."""
        self._records.append(rec)

    def report(self) -> AccountingReport:
        """Aggregate recorded calls by agent, by round, and in total."""
        by_agent: dict[str, Usage] = {}
        by_round: dict[str, Usage] = {}
        totals = Usage()

        for rec in self._records:
            usage = rec.usage
            by_agent[rec.agent] = (
                by_agent[rec.agent].merged(usage)
                if rec.agent in by_agent
                else usage.model_copy()
            )
            by_round[rec.round_key] = (
                by_round[rec.round_key].merged(usage)
                if rec.round_key in by_round
                else usage.model_copy()
            )
            totals = totals.merged(usage)

        return AccountingReport(
            run_id=self.run_id,
            by_agent=by_agent,
            by_round=by_round,
            totals=totals,
            per_call=list(self._records),
        )

    def save(self, path: Path) -> None:
        """Write the report as pretty JSON atomically (temp file + os.replace)."""
        payload = self.report().model_dump(mode="json")
        text = json.dumps(payload, indent=2, ensure_ascii=False)

        path = Path(path)
        directory = path.parent
        fd, tmp_name = tempfile.mkstemp(
            dir=directory, prefix=f".{path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
            raise
