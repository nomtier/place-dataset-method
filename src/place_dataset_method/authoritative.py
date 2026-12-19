"""Bounded-memory reconstruction from complete release alteration ledgers."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Self

from .alterations import (
    ProviderTagAlteration,
    iter_alias_alterations,
    iter_tag_alterations,
)
from .canonical import canonical_json, sha256_file
from .model import ClassifiedPlace, ProviderInput, TagEvidence
from .pipeline import iter_inputs
from .progress import reporter, source_record_total

SQL_BATCH_SIZE = 10_000


def _next_or_none(iterator: Iterator[Any]) -> Any | None:
    """Return the next stream item without using sentinels in merge joins."""

    try:
        return next(iterator)
    except StopIteration:
        return None


def _alteration_dict(alteration: ProviderTagAlteration) -> dict[str, Any]:
    """Return one canonical temporary representation of classification state."""

    return {
        "provider_id": alteration.provider_id,
        "place_confidence": alteration.place_confidence,
        "primary_tag_slug": alteration.primary_tag_slug,
        "tags": [
            {
                "slug": slug,
                "sources": list(sources),
            }
            for slug, sources in alteration.tags
        ],
    }


def _alteration_from_dict(raw: dict[str, Any]) -> ProviderTagAlteration:
    """Restore one ledger row written by :func:`_alteration_dict`."""

    return ProviderTagAlteration(
        provider_id=str(raw["provider_id"]),
        place_confidence=float(raw["place_confidence"]),
        primary_tag_slug=(
            str(raw["primary_tag_slug"])
            if raw.get("primary_tag_slug") is not None
            else None
        ),
        tags=tuple(
            (
                str(tag["slug"]),
                tuple(str(source) for source in tag["sources"]),
            )
            for tag in raw["tags"]
        ),
    )


def _apply_alteration(
    record: ProviderInput,
    alteration: ProviderTagAlteration,
) -> ClassifiedPlace:
    """Apply one exact release classification row to its source observation."""

    return ClassifiedPlace.from_alteration(
        record,
        place_confidence=alteration.place_confidence,
        primary_tag_slug=alteration.primary_tag_slug,
        tags={
            slug: TagEvidence(slug, set(sources)) for slug, sources in alteration.tags
        },
    )


class AuthoritativeWorkspace:
    """Resolve aliases and retain only dropped observations on local disk.

    Complete canonical inputs and classification ledgers remain sorted streams.
    SQLite stores the much smaller alias graph and loser payloads. A second
    sequential input pass can then emit canonical rows in provider-ID order
    without a full-dataset in-memory map or external sort.
    """

    def __init__(self, parent: Path, alias_path: Path) -> None:
        """Create the temporary alias database and resolve every final keeper."""

        parent.mkdir(parents=True, exist_ok=True)
        self._temporary = tempfile.TemporaryDirectory(
            prefix=".provider-build-workspace-",
            dir=parent,
        )
        self.root = Path(self._temporary.name)
        self.connection = sqlite3.connect(self.root / "authoritative.sqlite3")
        self.connection.execute("PRAGMA journal_mode=OFF")
        self.connection.execute("PRAGMA synchronous=OFF")
        self.connection.execute("PRAGMA temp_store=FILE")
        self.connection.execute("PRAGMA cache_size=-262144")
        self.connection.execute(
            """
            CREATE TABLE aliases (
                dropped_provider_id TEXT PRIMARY KEY,
                target_provider_id TEXT NOT NULL,
                reason TEXT NOT NULL
            )
            """
        )
        pending = []
        for alias in iter_alias_alterations(alias_path):
            pending.append(
                (
                    alias.dropped_provider_id,
                    alias.canonical_provider_id,
                    alias.reason,
                )
            )
            if len(pending) >= SQL_BATCH_SIZE:
                self.connection.executemany(
                    "INSERT INTO aliases VALUES (?, ?, ?)", pending
                )
                pending.clear()
        if pending:
            self.connection.executemany("INSERT INTO aliases VALUES (?, ?, ?)", pending)
        self.connection.execute(
            "CREATE TABLE resolved ("
            "dropped_provider_id TEXT PRIMARY KEY, "
            "canonical_provider_id TEXT NOT NULL)"
        )
        self._resolve_aliases()
        self.connection.execute(
            """
            CREATE TABLE losers (
                canonical_provider_id TEXT NOT NULL,
                dropped_provider_id TEXT PRIMARY KEY,
                source_record TEXT NOT NULL,
                tag_alteration TEXT NOT NULL
            )
            """
        )
        self.connection.commit()

    def __enter__(self) -> Self:
        """Return the active workspace."""

        return self

    def __exit__(self, *_: object) -> None:
        """Close SQLite and remove temporary release state."""

        self.connection.close()
        self._temporary.cleanup()

    def _resolve_aliases(self) -> None:
        """Resolve chains to final keepers and reject cyclic alias graphs."""

        dropped_ids = self.connection.execute(
            "SELECT dropped_provider_id FROM aliases ORDER BY dropped_provider_id"
        )
        for (dropped_provider_id,) in dropped_ids:
            trail: list[str] = []
            seen: set[str] = set()
            current = str(dropped_provider_id)
            while True:
                if current in seen:
                    cycle = " -> ".join([*trail, current])
                    raise ValueError(
                        f"provider alias alterations contain a cycle: {cycle}"
                    )
                seen.add(current)
                cached = self.connection.execute(
                    "SELECT canonical_provider_id FROM resolved "
                    "WHERE dropped_provider_id = ?",
                    (current,),
                ).fetchone()
                if cached is not None:
                    canonical_provider_id = str(cached[0])
                    break
                edge = self.connection.execute(
                    "SELECT target_provider_id FROM aliases "
                    "WHERE dropped_provider_id = ?",
                    (current,),
                ).fetchone()
                if edge is None:
                    canonical_provider_id = current
                    break
                trail.append(current)
                current = str(edge[0])
            self.connection.executemany(
                "INSERT OR IGNORE INTO resolved VALUES (?, ?)",
                ((identifier, canonical_provider_id) for identifier in trail),
            )
        alias_count = int(
            self.connection.execute("SELECT count(*) FROM aliases").fetchone()[0]
        )
        resolved_count = int(
            self.connection.execute("SELECT count(*) FROM resolved").fetchone()[0]
        )
        if alias_count != resolved_count:
            raise ValueError("provider alias resolution is incomplete")
        self.connection.commit()

    def resolved_aliases(self) -> Iterator[tuple[str, str]]:
        """Yield loser-to-final-keeper pairs in loser ID order."""

        rows = self.connection.execute(
            "SELECT dropped_provider_id, canonical_provider_id "
            "FROM resolved ORDER BY dropped_provider_id"
        )
        for dropped, canonical in rows:
            yield str(dropped), str(canonical)

    def write_aliases(self, destination: Path) -> tuple[int, str]:
        """Write final alias rows while retaining each declared reason."""

        partial = destination.with_name(destination.name + ".partial")
        count = 0
        try:
            with partial.open("w", encoding="utf-8", newline="\n") as output:
                rows = self.connection.execute(
                    """
                    SELECT
                        aliases.dropped_provider_id,
                        resolved.canonical_provider_id,
                        aliases.reason
                    FROM aliases
                    JOIN resolved USING (dropped_provider_id)
                    ORDER BY aliases.dropped_provider_id
                    """
                )
                for dropped, canonical, reason in rows:
                    output.write(
                        canonical_json(
                            {
                                "dropped_provider_id": str(dropped),
                                "canonical_provider_id": str(canonical),
                                "reason": str(reason),
                            }
                        )
                        + "\n"
                    )
                    count += 1
            os.replace(partial, destination)
        except Exception:
            partial.unlink(missing_ok=True)
            raise
        return count, sha256_file(destination)

    def add_loser(
        self,
        canonical_provider_id: str,
        record: ProviderInput,
        alteration: ProviderTagAlteration,
    ) -> None:
        """Persist one dropped observation for the canonical output pass."""

        self.connection.execute(
            "INSERT INTO losers VALUES (?, ?, ?, ?)",
            (
                canonical_provider_id,
                record.qualified_id,
                canonical_json(record.as_input_dict()),
                canonical_json(_alteration_dict(alteration)),
            ),
        )

    def finish_losers(self) -> None:
        """Index dropped observations by final keeper after staging."""

        self.connection.execute(
            "CREATE INDEX losers_canonical_idx ON losers "
            "(canonical_provider_id, dropped_provider_id)"
        )
        self.connection.commit()

    def losers(self) -> Iterator[tuple[str, ProviderInput, ProviderTagAlteration]]:
        """Yield dropped observations grouped by final canonical provider ID."""

        rows = self.connection.execute(
            "SELECT canonical_provider_id, source_record, tag_alteration "
            "FROM losers ORDER BY canonical_provider_id, dropped_provider_id"
        )
        for canonical_provider_id, source_record, tag_alteration in rows:
            yield (
                str(canonical_provider_id),
                ProviderInput.from_dict(json.loads(source_record)),
                _alteration_from_dict(json.loads(tag_alteration)),
            )


def _iter_joined_inputs(
    *,
    overture_path: Path,
    osm_path: Path,
    expected_releases: dict[str, str],
    config_root: Path,
    workspace: AuthoritativeWorkspace,
) -> Iterator[tuple[ProviderInput, ProviderTagAlteration, str]]:
    """Merge canonical inputs, complete tag rows, and resolved aliases by ID."""

    tag_iterator = iter_tag_alterations(config_root / "provider-tag-alterations.jsonl")
    alias_iterator = workspace.resolved_aliases()
    current_tag = _next_or_none(tag_iterator)
    current_alias = _next_or_none(alias_iterator)

    for provider, path in (("osm", osm_path), ("overture", overture_path)):
        for record in iter_inputs(path, provider, expected_releases[provider]):
            provider_id = record.qualified_id
            if current_tag is None or current_tag.provider_id != provider_id:
                if current_tag is not None and current_tag.provider_id < provider_id:
                    raise ValueError(
                        "provider tag alterations contain unknown provider IDs"
                    )
                raise ValueError(f"provider tag alterations are missing {provider_id}")
            canonical_provider_id = provider_id
            if current_alias is not None:
                dropped_provider_id, alias_target = current_alias
                if dropped_provider_id < provider_id:
                    raise ValueError(
                        "provider alias alterations reference unknown IDs: "
                        + dropped_provider_id
                    )
                if dropped_provider_id == provider_id:
                    canonical_provider_id = alias_target
                    current_alias = _next_or_none(alias_iterator)
            yield record, current_tag, canonical_provider_id
            current_tag = _next_or_none(tag_iterator)

    if current_tag is not None:
        raise ValueError("provider tag alterations contain unknown provider IDs")
    if current_alias is not None:
        raise ValueError(
            "provider alias alterations reference unknown IDs: " + current_alias[0]
        )


def build_authoritative_outputs(
    *,
    overture_path: Path,
    osm_path: Path,
    expected_releases: dict[str, str],
    config_root: Path,
    output_root: Path,
) -> dict[str, Any]:
    """Stream exact release ledgers into canonical places and aliases.

    The first pass validates complete source and tag coverage and stores only
    dropped observations. The second pass emits surviving places in canonical
    ID order and merges each dropped observation into its final keeper.
    """

    counts = {"osm": 0, "overture": 0}
    progress = reporter()
    total_inputs = source_record_total(osm_path, overture_path)
    progress.begin_phase(
        "Validate ledgers and stage duplicate observations",
        1,
        3,
        total=total_inputs,
        unit="records",
    )
    alias_path = config_root / "provider-aliases.jsonl"
    with AuthoritativeWorkspace(output_root.parent, alias_path) as workspace:
        for record, alteration, canonical_provider_id in _iter_joined_inputs(
            overture_path=overture_path,
            osm_path=osm_path,
            expected_releases=expected_releases,
            config_root=config_root,
            workspace=workspace,
        ):
            counts[record.provider] += 1
            processed = counts["osm"] + counts["overture"]
            if processed % SQL_BATCH_SIZE == 0:
                progress.update(processed)
            if canonical_provider_id != record.qualified_id:
                workspace.add_loser(canonical_provider_id, record, alteration)
        progress.update(sum(counts.values()), force=True)
        workspace.finish_losers()

        places_path = output_root / "provider-places.jsonl"
        places_partial = places_path.with_name(places_path.name + ".partial")
        place_count = 0
        loser_iterator = workspace.losers()
        current_loser = _next_or_none(loser_iterator)
        progress.begin_phase(
            "Emit canonical provider places",
            2,
            3,
            total=total_inputs,
            unit="records",
        )
        replayed = 0
        try:
            with places_partial.open(
                "w", encoding="utf-8", newline="\n"
            ) as destination:
                for record, alteration, canonical_provider_id in _iter_joined_inputs(
                    overture_path=overture_path,
                    osm_path=osm_path,
                    expected_releases=expected_releases,
                    config_root=config_root,
                    workspace=workspace,
                ):
                    replayed += 1
                    if replayed % SQL_BATCH_SIZE == 0:
                        progress.update(replayed)
                    if canonical_provider_id != record.qualified_id:
                        continue
                    if (
                        current_loser is not None
                        and current_loser[0] < canonical_provider_id
                    ):
                        raise ValueError(
                            "provider alias alterations reference an unknown final keeper: "
                            + current_loser[0]
                        )
                    place = _apply_alteration(record, alteration)
                    while (
                        current_loser is not None
                        and current_loser[0] == canonical_provider_id
                    ):
                        _, loser_record, loser_alteration = current_loser
                        place.merge_provider_facts(
                            _apply_alteration(loser_record, loser_alteration)
                        )
                        current_loser = _next_or_none(loser_iterator)
                    destination.write(canonical_json(place.as_dict()) + "\n")
                    place_count += 1
            progress.update(replayed, force=True)
            if current_loser is not None:
                raise ValueError(
                    "provider alias alterations reference an unknown final keeper: "
                    + current_loser[0]
                )
            os.replace(places_partial, places_path)
        except Exception:
            places_partial.unlink(missing_ok=True)
            raise

        progress.begin_phase(
            "Write canonical aliases",
            3,
            3,
            unit="aliases",
        )
        alias_count, alias_sha256 = workspace.write_aliases(
            output_root / "provider-aliases.jsonl"
        )
        progress.update(alias_count, force=True)
        return {
            "inputs": counts,
            "outputs": {
                "provider-places.jsonl": {
                    "records": place_count,
                    "sha256": sha256_file(places_path),
                },
                "provider-aliases.jsonl": {
                    "records": alias_count,
                    "sha256": alias_sha256,
                },
            },
        }
