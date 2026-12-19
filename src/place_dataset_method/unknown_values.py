"""Disk-backed unresolved provider-value reporting for long dataset runs."""

from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path
from typing import Any, Self

from .canonical import canonical_json, sha256_file


class UnknownValueWorkspace:
    """Retain every unknown occurrence without unbounded process memory.

    One SQLite row is stored for each provider place, field, and raw value.
    The final occurrence JSONL can be replayed after a mapping update, while the
    summary JSON gives operators compact counts for review.
    """

    def __init__(self, parent: Path) -> None:
        """Create a temporary local database beside the build workspace."""

        parent.mkdir(parents=True, exist_ok=True)
        self._temporary = tempfile.TemporaryDirectory(
            prefix=".unknown-provider-values-",
            dir=parent,
        )
        self.root = Path(self._temporary.name)
        self.connection = sqlite3.connect(self.root / "unknown-values.sqlite3")
        self.connection.execute("PRAGMA journal_mode=OFF")
        self.connection.execute("PRAGMA synchronous=OFF")
        self.connection.execute(
            """
            CREATE TABLE occurrences (
                provider TEXT NOT NULL,
                field TEXT NOT NULL,
                value TEXT NOT NULL,
                provider_id TEXT NOT NULL,
                place_name TEXT NOT NULL,
                source_release TEXT NOT NULL,
                PRIMARY KEY (provider, field, value, provider_id)
            ) WITHOUT ROWID
            """
        )
        self._pending: list[tuple[str, str, str, str, str, str]] = []

    def __enter__(self) -> Self:
        """Return the active workspace."""

        return self

    def __exit__(self, *_: object) -> None:
        """Close SQLite and remove temporary state."""

        self.connection.close()
        self._temporary.cleanup()

    def add(self, occurrence: dict[str, str]) -> None:
        """Queue one exact unknown source occurrence for durable insertion."""

        self._pending.append(
            tuple(
                occurrence[field]
                for field in (
                    "provider",
                    "field",
                    "value",
                    "provider_id",
                    "place_name",
                    "source_release",
                )
            )
        )
        if len(self._pending) >= 5_000:
            self._flush()

    def _flush(self) -> None:
        """Insert queued occurrences while deduplicating repeated source facts."""

        if not self._pending:
            return
        self.connection.executemany(
            "INSERT OR IGNORE INTO occurrences VALUES (?, ?, ?, ?, ?, ?)",
            self._pending,
        )
        self.connection.commit()
        self._pending.clear()

    def write(self, output_root: Path) -> dict[str, Any]:
        """Write complete occurrences and an aggregated operator summary."""

        self._flush()
        occurrence_path = output_root / "unknown-provider-value-occurrences.jsonl"
        occurrence_count = 0
        with occurrence_path.open("w", encoding="utf-8", newline="\n") as output:
            rows = self.connection.execute(
                "SELECT provider, field, value, provider_id, place_name, "
                "source_release FROM occurrences "
                "ORDER BY provider, field, value, provider_id"
            )
            for provider, field, value, provider_id, place_name, release in rows:
                output.write(
                    canonical_json(
                        {
                            "provider": provider,
                            "field": field,
                            "value": value,
                            "provider_id": provider_id,
                            "place_name": place_name,
                            "source_release": release,
                        }
                    )
                    + "\n"
                )
                occurrence_count += 1

        summary_rows = []
        summaries = self.connection.execute(
            "SELECT provider, field, value, count(*) FROM occurrences "
            "GROUP BY provider, field, value ORDER BY provider, field, value"
        )
        for provider, field, value, count in summaries:
            summary_rows.append(
                {
                    "provider": provider,
                    "field": field,
                    "value": value,
                    "occurrences": int(count),
                }
            )
        summary = {
            "schema_version": 1,
            "distinct_values": len(summary_rows),
            "occurrences": occurrence_count,
            "values": summary_rows,
        }
        summary_path = output_root / "unknown-provider-values.json"
        summary_path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return {
            "summary": {
                "path": summary_path.name,
                "sha256": sha256_file(summary_path),
                "distinct_values": len(summary_rows),
            },
            "occurrences": {
                "path": occurrence_path.name,
                "sha256": sha256_file(occurrence_path),
                "records": occurrence_count,
            },
        }
