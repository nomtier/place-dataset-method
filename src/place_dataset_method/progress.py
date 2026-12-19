"""Durable progress reporting for long-running method commands.

Commands write one small JSON object atomically. Monitoring remains a separate
read-only process, so closing the monitor never affects the build. The path is
controlled by ``PLACE_DATASET_METHOD_PROGRESS_PATH`` and defaults to the ignored
``work/progress.json`` path for local repository use.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROGRESS_SCHEMA_VERSION = 1
PROGRESS_ENVIRONMENT = "PLACE_DATASET_METHOD_PROGRESS_PATH"
DEFAULT_PROGRESS_PATH = Path("work/progress.json")
UPDATE_INTERVAL = 10_000

COMMAND_PHASES = {
    "extract-osm": (
        "Verify raw OSM source",
        "Select food-place OSM objects",
        "Complete referenced OSM geometry",
    ),
    "adapt-osm": ("Scan OSM source", "Sort canonical OSM records"),
    "adapt-overture": (
        "Scan Overture source",
        "Sort canonical Overture records",
    ),
    "prepare-ledgers": (
        "Classify provider records",
        "Resolve same-source duplicates",
        "Resolve cross-source duplicates",
        "Write preparation artifacts",
    ),
    "build": (
        "Validate ledgers and stage duplicate observations",
        "Emit canonical provider places",
        "Write canonical aliases",
    ),
    "verify": (
        "Validate ledgers and stage duplicate observations",
        "Emit canonical provider places",
        "Write canonical aliases",
    ),
}


def _now() -> datetime:
    """Return one timezone-aware timestamp for durable state."""

    return datetime.now(UTC)


def _parse_time(value: object) -> datetime | None:
    """Parse one timestamp without making the monitor fail on partial state."""

    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _duration(seconds: float | None) -> str:
    """Format seconds for an operator-facing monitor."""

    if seconds is None or seconds < 0:
        return "unknown"
    whole = int(seconds)
    days, remainder = divmod(whole, 86_400)
    hours, remainder = divmod(remainder, 3_600)
    minutes, seconds = divmod(remainder, 60)
    if days:
        return f"{days}d {hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def _bar(completed: float, total: float, width: int = 28) -> str:
    """Render a fixed-width progress bar."""

    ratio = max(0.0, min(1.0, completed / total if total else 0.0))
    filled = round(width * ratio)
    return "[" + "#" * filled + "-" * (width - filled) + "]"


def progress_path() -> Path:
    """Return the configured durable progress path."""

    configured = os.environ.get(PROGRESS_ENVIRONMENT)
    return Path(configured) if configured else DEFAULT_PROGRESS_PATH


def source_record_total(*paths: Path) -> int | None:
    """Read canonical record totals from adapter sidecars without rescanning data."""

    total = 0
    for path in paths:
        manifest_path = path.with_name(path.name + ".manifest.json")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            records = manifest["canonical"]["records"]
        except (OSError, json.JSONDecodeError, KeyError, TypeError):
            return None
        if not isinstance(records, int) or records < 0:
            return None
        total += records
    return total


class ProgressReporter:
    """Atomically publish one command's current phase and work counters."""

    def __init__(self, path: Path | None = None) -> None:
        """Create a reporter without writing until a command starts."""

        self.path = path or progress_path()
        self.state: dict[str, Any] = {}

    def start(self, command: str) -> None:
        """Start one command with a generic phase until the command refines it."""

        now = _now().isoformat()
        self.state = {
            "schema_version": PROGRESS_SCHEMA_VERSION,
            "pid": os.getpid(),
            "command": command,
            "state": "running",
            "phase": command.replace("-", " ").title(),
            "phase_index": 1,
            "phase_total": 1,
            "completed": None,
            "total": None,
            "unit": "items",
            "started_at": now,
            "phase_started_at": now,
            "updated_at": now,
            "rate_per_second": None,
            "eta_seconds": None,
            "phase_is_explicit": False,
            "phase_history": [],
        }
        self._write()

    def begin_phase(
        self,
        phase: str,
        index: int,
        total_phases: int,
        *,
        total: int | None = None,
        unit: str = "records",
    ) -> None:
        """Begin one named phase with an optional measurable work total."""

        if not self.state:
            return
        now_value = _now()
        self._finish_current_phase(now_value, "succeeded")
        now = now_value.isoformat()
        self.state.update(
            {
                "phase": phase,
                "phase_index": index,
                "phase_total": total_phases,
                "completed": 0,
                "total": total,
                "unit": unit,
                "phase_started_at": now,
                "updated_at": now,
                "rate_per_second": None,
                "eta_seconds": None,
                "phase_is_explicit": True,
            }
        )
        self._write()

    def update(self, completed: int, *, force: bool = False) -> None:
        """Publish a monotonic counter at a bounded write frequency."""

        if not self.state:
            return
        prior = self.state.get("completed")
        if not force and isinstance(prior, int) and completed - prior < UPDATE_INTERVAL:
            return
        now = _now()
        phase_started = _parse_time(self.state.get("phase_started_at"))
        elapsed = (now - phase_started).total_seconds() if phase_started else 0.0
        rate = completed / elapsed if elapsed > 0 and completed >= 0 else None
        total = self.state.get("total")
        eta = None
        if isinstance(total, int) and rate and total >= completed:
            eta = (total - completed) / rate
        self.state.update(
            {
                "completed": completed,
                "updated_at": now.isoformat(),
                "rate_per_second": rate,
                "eta_seconds": eta,
            }
        )
        self._write()

    def succeed(self) -> None:
        """Mark the command complete while preserving its final counters."""

        if not self.state:
            return
        total = self.state.get("total")
        if isinstance(total, int):
            self.update(total, force=True)
        now = _now()
        self._finish_current_phase(now, "succeeded")
        self.state.update({"state": "succeeded", "updated_at": now.isoformat()})
        self._write()

    def fail(self, error: str) -> None:
        """Record a concise failure without swallowing the command exception."""

        if not self.state:
            return
        now = _now()
        self._finish_current_phase(now, "failed", error=error)
        self.state.update(
            {
                "state": "failed",
                "error": error,
                "updated_at": now.isoformat(),
            }
        )
        self._write()

    def _finish_current_phase(
        self,
        now: datetime,
        state: str,
        *,
        error: str | None = None,
    ) -> None:
        """Store one compact terminal summary before advancing to another phase."""

        if not self.state.get("phase_is_explicit"):
            return
        started = _parse_time(self.state.get("phase_started_at"))
        summary = {
            "name": self.state.get("phase"),
            "index": self.state.get("phase_index"),
            "state": state,
            "started_at": self.state.get("phase_started_at"),
            "finished_at": now.isoformat(),
            "elapsed_seconds": (
                max(0.0, (now - started).total_seconds()) if started else None
            ),
            "completed": self.state.get("completed"),
            "total": self.state.get("total"),
            "unit": self.state.get("unit"),
            "rate_per_second": self.state.get("rate_per_second"),
        }
        if error:
            summary["error"] = error
        history = self.state.get("phase_history")
        if not isinstance(history, list):
            history = []
        history.append(summary)
        self.state["phase_history"] = history
        self.state["phase_is_explicit"] = False

    def _write(self) -> None:
        """Replace the progress object atomically for lock-free readers."""

        self.path.parent.mkdir(parents=True, exist_ok=True)
        partial = self.path.with_name(self.path.name + ".partial")
        partial.write_text(
            json.dumps(self.state, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(partial, self.path)


_REPORTER = ProgressReporter()


def reporter() -> ProgressReporter:
    """Return the process-wide reporter shared by CLI orchestration and workers."""

    return _REPORTER


def render_progress(path: Path | None = None) -> str:
    """Render one durable command as a compact vertical phase tree."""

    target = path or progress_path()
    try:
        state = json.loads(target.read_text(encoding="utf-8"))
    except OSError as error:
        raise ValueError(f"progress state is unavailable: {target}") from error
    except json.JSONDecodeError as error:
        raise ValueError(f"progress state is invalid: {target}") from error
    if state.get("schema_version") != PROGRESS_SCHEMA_VERSION:
        raise ValueError("unsupported progress schema version")

    now = _now()
    started = _parse_time(state.get("started_at"))
    phase_started = _parse_time(state.get("phase_started_at"))
    completed = state.get("completed")
    total = state.get("total")
    unit = state.get("unit") or "items"
    command = str(state.get("command", "unknown"))
    current_name = str(state.get("phase", "unknown"))
    current_index = state.get("phase_index")
    phases = COMMAND_PHASES.get(command)
    if not phases or current_name not in phases or not isinstance(current_index, int):
        phases = (current_name,)
        current_index = 1
    raw_history = state.get("phase_history")
    if not isinstance(raw_history, list):
        raw_history = []
    history = {
        item.get("index"): item
        for item in raw_history
        if isinstance(item, dict) and isinstance(item.get("index"), int)
    }
    lines = [
        "Place dataset method",
        f"Command   {command}",
        f"State     {str(state.get('state', 'unknown')).upper()}",
        f"Elapsed   {_duration((now - started).total_seconds() if started else None)}",
        "",
        "Phases",
    ]
    for index, name in enumerate(phases, start=1):
        last = index == len(phases)
        prior = history.get(index)
        if isinstance(prior, dict):
            phase_state = str(prior.get("state") or "succeeded")
            status_label = "DONE" if phase_state == "succeeded" else phase_state.upper()
        elif index < current_index:
            phase_state = "succeeded"
            status_label = "DONE"
        elif index == current_index and state.get("state") == "running":
            phase_state = "running"
            status_label = "RUNNING"
        elif index == current_index and state.get("state") == "failed":
            phase_state = "failed"
            status_label = "FAILED"
        else:
            phase_state = "waiting"
            status_label = "WAITING"
        connector = "`- " if last else "|- "
        label = (
            f"[{status_label}: {name}]"
            if phase_state in {"running", "failed"}
            else f"{status_label}: {name}"
        )
        metrics = []
        if isinstance(prior, dict):
            elapsed = prior.get("elapsed_seconds")
            prior_completed = prior.get("completed")
            prior_unit = prior.get("unit") or "items"
            prior_rate = prior.get("rate_per_second")
            if isinstance(elapsed, (int, float)):
                metrics.append(_duration(float(elapsed)))
            if isinstance(prior_completed, (int, float)):
                metrics.append(f"{int(prior_completed):,} {prior_unit}")
            if isinstance(prior_rate, (int, float)) and prior_rate > 0:
                metrics.append(f"{prior_rate:,.1f} {prior_unit}/second")
        elif phase_state == "running" and phase_started:
            metrics.append(_duration((now - phase_started).total_seconds()))
        suffix = "" if not metrics else " · " + " · ".join(metrics)
        lines.append(connector + label + suffix)
        if phase_state != "running":
            continue
        child_prefix = "   " if last else "|  "
        details = []
        if (
            isinstance(completed, (int, float))
            and isinstance(total, (int, float))
            and total
        ):
            percent = completed * 100 / total
            details.append(
                f"Work {_bar(completed, total)} {percent:6.2f}%  "
                f"{int(completed):,} / {int(total):,} {unit}"
            )
        elif isinstance(completed, (int, float)):
            details.append(f"Work {int(completed):,} {unit}; total is not known yet")
        rate = state.get("rate_per_second")
        if isinstance(rate, (int, float)) and rate > 0:
            details.append(f"Rate {rate:,.1f} {unit}/second")
        eta = state.get("eta_seconds")
        if isinstance(eta, (int, float)):
            details.append(f"ETA {_duration(float(eta))}")
        else:
            details.append("ETA unavailable until total work is known")
        for detail_index, detail in enumerate(details):
            detail_connector = "`- " if detail_index == len(details) - 1 else "|- "
            lines.append(child_prefix + detail_connector + detail)
    lines.append(f"State file {target}")
    return "\n".join(lines)
