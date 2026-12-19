"""Disk-backed planning for global provider duplicate aliases."""

from __future__ import annotations

import math
import os
import re
import sqlite3
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

from .deduplication import EARTH_RADIUS_METERS, ProviderDeduplicator
from .model import ClassifiedPlace
from .progress import reporter

INSERT_BATCH_SIZE = 10_000
CANDIDATE_COLUMN_COUNT = 13
SQLITE_MEMORY_LIMIT_PATTERN = re.compile(
    r"^(?P<amount>[1-9][0-9]*)(?P<unit>KB|MB|GB|TB)$",
    re.IGNORECASE,
)
SQLITE_MEMORY_UNITS = {
    "KB": 1024,
    "MB": 1024**2,
    "GB": 1024**3,
    "TB": 1024**4,
}


def _sqlite_memory_budget(value: str) -> tuple[int, int]:
    """Split one operator budget between SQLite's page cache and mmap.

    The duplicate planner keeps temporary tables on disk. One quarter of the
    requested budget backs SQLite's decoded page cache, while the remainder is
    available for read-only memory mapping. Their combined configured maxima
    therefore remain inside the operator's explicit budget.
    """

    match = SQLITE_MEMORY_LIMIT_PATTERN.fullmatch(value)
    if match is None:
        raise ValueError("PLACE_DATASET_SQLITE_MEMORY_LIMIT must be like 2GB")
    total_bytes = int(match.group("amount")) * SQLITE_MEMORY_UNITS[
        match.group("unit").upper()
    ]
    cache_kib = max(1, total_bytes // 4 // 1024)
    mmap_bytes = max(0, total_bytes - cache_kib * 1024)
    return cache_kib, mmap_bytes


@dataclass(frozen=True)
class DedupCandidate:
    """Compact provider fields needed by duplicate matching and keeper choice."""

    index: int
    provider_id: str
    provider: str
    name: str
    longitude: float
    latitude: float
    locality: str
    place_confidence: float
    tag_count: int
    phones: tuple[str, ...] = ()
    address: dict[str, str] | None = None
    tags: tuple = ()


class SpatialAliasWorkspace:
    """Plan global aliases while retaining candidate state on local disk.

    Source classification streams into SQLite. Only a compact union-find array
    and one geographic neighborhood are resident during matching. Keeper
    selection and final provider-ID ordering are delegated to SQLite so memory
    usage does not scale with source observations, names, contacts, or tags.
    """

    def __init__(self, parent: Path, policy: dict[str, Any]) -> None:
        """Create a temporary workspace beside the requested release output.

        `PLACE_DATASET_SQLITE_MEMORY_LIMIT` controls the combined page-cache
        and mmap ceiling. It is independent from DuckDB because duplicate
        planning runs entirely through SQLite.
        """

        memory_limit = os.environ.get("PLACE_DATASET_SQLITE_MEMORY_LIMIT", "2GB")
        cache_kib, mmap_bytes = _sqlite_memory_budget(memory_limit)
        parent.mkdir(parents=True, exist_ok=True)
        self._temporary = tempfile.TemporaryDirectory(
            prefix=".provider-alias-workspace-",
            dir=parent,
        )
        self.root = Path(self._temporary.name)
        self.connection = sqlite3.connect(self.root / "candidates.sqlite3")
        self.connection.execute("PRAGMA journal_mode=OFF")
        self.connection.execute("PRAGMA synchronous=OFF")
        self.connection.execute("PRAGMA temp_store=FILE")
        total_memory_bytes = cache_kib * 1024 + mmap_bytes
        self.connection.execute(f"PRAGMA mmap_size={mmap_bytes}")
        mmap_bytes = int(self.connection.execute("PRAGMA mmap_size").fetchone()[0])
        # SQLite may clamp mmap below the requested value at compile time. Give
        # that unused allowance to the page cache so the effective configured
        # maxima still use, but never exceed, the operator's total budget.
        cache_kib = max(1, (total_memory_bytes - mmap_bytes) // 1024)
        self.connection.execute(f"PRAGMA cache_size=-{cache_kib}")
        self.connection.execute(
            """
            CREATE TABLE candidates (
                idx INTEGER PRIMARY KEY,
                provider_id TEXT NOT NULL UNIQUE,
                provider TEXT NOT NULL,
                name TEXT NOT NULL,
                longitude REAL NOT NULL,
                latitude REAL NOT NULL,
                locality TEXT NOT NULL,
                place_confidence REAL NOT NULL,
                tag_count INTEGER NOT NULL,
                phone_values TEXT NOT NULL,
                address_street TEXT NOT NULL,
                address_postal_code TEXT NOT NULL,
                address_country_code TEXT NOT NULL,
                coordinate_x INTEGER NOT NULL,
                coordinate_y INTEGER NOT NULL,
                coordinate_z INTEGER NOT NULL
            )
            """
        )
        self.connection.execute(
            "CREATE VIRTUAL TABLE spatial USING rtree_i32("
            "idx, min_x, max_x, min_y, max_y, min_z, max_z)"
        )
        self.deduplicator = ProviderDeduplicator(policy)
        self.search_radius = math.ceil(self.deduplicator.radius) + 2
        self.sqlite_memory_limit = memory_limit.upper()
        self.sqlite_cache_kib = cache_kib
        self.sqlite_mmap_bytes = mmap_bytes
        self._pending: list[tuple[Any, ...]] = []
        self.count = 0
        self._planned = False

    def close(self) -> None:
        """Close SQLite and remove the temporary workspace."""

        self.connection.close()
        self._temporary.cleanup()

    def __enter__(self) -> Self:
        """Return the active workspace."""

        return self

    def __exit__(self, *_: object) -> None:
        """Remove all temporary candidate state."""

        self.close()

    def add(self, place: ClassifiedPlace) -> None:
        """Append one classified source as a compact spatial candidate."""

        coordinate_x, coordinate_y, coordinate_z = self._coordinates(
            place.longitude, place.latitude
        )
        self._pending.append(
            (
                self.count,
                place.provider_id,
                place.provider,
                place.name,
                place.longitude,
                place.latitude,
                place.locality,
                place.place_confidence,
                len(place.tags),
                "\u001f".join(sorted(place.phones)),
                place.address.get("street", ""),
                place.address.get("postal_code", ""),
                place.address.get("country_code", ""),
                coordinate_x,
                coordinate_y,
                coordinate_z,
            )
        )
        self.count += 1
        if len(self._pending) >= INSERT_BATCH_SIZE:
            self._flush()

    def _flush(self) -> None:
        """Persist one candidate batch in its deterministic source order."""

        if not self._pending:
            return
        self.connection.executemany(
            "INSERT INTO candidates VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            self._pending,
        )
        self.connection.executemany(
            "INSERT INTO spatial VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                (row[0], row[13], row[13], row[14], row[14], row[15], row[15])
                for row in self._pending
            ),
        )
        self.connection.commit()
        self._pending.clear()

    def _coordinates(self, longitude: float, latitude: float) -> tuple[int, int, int]:
        """Return integer Earth-centered coordinates for the spatial R-tree.

        Cartesian coordinates wrap naturally across the antimeridian and avoid
        polar longitude distortion. Rounding can change each axis by less than
        one meter, so candidate bounds include a two-meter safety margin before
        the exact great-circle policy decides whether a pair matches.
        """

        latitude_radians = math.radians(latitude)
        longitude_radians = math.radians(longitude)
        coordinates = (
            EARTH_RADIUS_METERS
            * math.cos(latitude_radians)
            * math.cos(longitude_radians),
            EARTH_RADIUS_METERS
            * math.cos(latitude_radians)
            * math.sin(longitude_radians),
            EARTH_RADIUS_METERS * math.sin(latitude_radians),
        )
        return tuple(round(coordinate) for coordinate in coordinates)

    @staticmethod
    def _candidate(row: tuple[Any, ...]) -> DedupCandidate:
        """Decode one compact SQLite candidate row."""

        return DedupCandidate(
            index=int(row[0]),
            provider_id=str(row[1]),
            provider=str(row[2]),
            name=str(row[3]),
            longitude=float(row[4]),
            latitude=float(row[5]),
            locality=str(row[6]),
            place_confidence=float(row[7]),
            tag_count=int(row[8]),
            phones=tuple(value for value in str(row[9]).split("\u001f") if value),
            address={
                key: value
                for key, value in (
                    ("street", str(row[10])),
                    ("postal_code", str(row[11])),
                    ("country_code", str(row[12])),
                )
                if value
            },
        )

    def plan(self) -> int:
        """Select direct representatives and persist final aliases.

        The two passes mirror :class:`ProviderDeduplicator`. First, each source
        keeps independent exact-name representatives. Second, a lower-priority
        source can attach to one higher-priority representative. Existing
        representatives are never unioned, which prevents transitive spatial
        chains from collapsing distinct nearby venues.
        """

        if self._planned:
            raise ValueError("spatial aliases have already been planned")
        self._flush()
        if self.count == 0:
            raise ValueError("cannot plan aliases for an empty provider dataset")
        # One persisted ordering serves the global same-source scan and every
        # provider-specific cross-source scan. Without it SQLite materializes
        # the same multi-million-row keeper sort more than once.
        self.connection.execute(
            "CREATE INDEX candidates_keeper_order ON candidates "
            "(provider, place_confidence DESC, tag_count DESC, provider_id)"
        )
        candidate_columns = (
            "candidates.idx, candidates.provider_id, candidates.provider, "
            "candidates.name, candidates.longitude, candidates.latitude, "
            "candidates.locality, candidates.place_confidence, candidates.tag_count, "
            "candidates.phone_values, candidates.address_street, "
            "candidates.address_postal_code, candidates.address_country_code"
        )
        self.connection.execute(
            "CREATE TABLE canonical (idx INTEGER PRIMARY KEY) WITHOUT ROWID"
        )
        self.connection.execute(
            "CREATE TABLE aliases ("
            "dropped_idx INTEGER PRIMARY KEY, keeper_idx INTEGER NOT NULL, "
            "reason TEXT NOT NULL)"
        )
        self.connection.execute(
            "CREATE INDEX aliases_keeper_idx ON aliases (keeper_idx)"
        )
        places = self.connection.execute(
            f"SELECT {candidate_columns}, coordinate_x, coordinate_y, coordinate_z "
            "FROM candidates ORDER BY provider, place_confidence DESC, "
            "tag_count DESC, provider_id"
        )
        progress = reporter()
        progress.begin_phase(
            "Resolve same-source duplicates",
            2,
            4,
            total=self.count,
            unit="records",
        )
        same_source_processed = 0
        for row in places:
            place = self._candidate(row[:CANDIDATE_COLUMN_COUNT])
            coordinate_x, coordinate_y, coordinate_z = row[CANDIDATE_COLUMN_COUNT:]
            neighbors = self.connection.execute(
                f"SELECT {candidate_columns} FROM spatial "
                "CROSS JOIN candidates ON candidates.idx = spatial.idx "
                "CROSS JOIN canonical ON canonical.idx = candidates.idx "
                "WHERE min_x BETWEEN ? AND ? "
                "AND min_y BETWEEN ? AND ? "
                "AND min_z BETWEEN ? AND ? "
                "AND candidates.provider = ?",
                (
                    coordinate_x - self.search_radius,
                    coordinate_x + self.search_radius,
                    coordinate_y - self.search_radius,
                    coordinate_y + self.search_radius,
                    coordinate_z - self.search_radius,
                    coordinate_z + self.search_radius,
                    place.provider,
                ),
            )
            matches = []
            for candidate_row in neighbors:
                candidate = self._candidate(candidate_row)
                if self.deduplicator.matches(place, candidate):
                    matches.append(candidate)
            if matches:
                keeper = min(
                    matches,
                    key=lambda candidate: self.deduplicator.match_sort_key(
                        place, candidate
                    ),
                )
                self.connection.execute(
                    "INSERT INTO aliases VALUES (?, ?, ?)",
                    (place.index, keeper.index, "provider-spatial-name-match"),
                )
            else:
                self.connection.execute(
                    "INSERT INTO canonical VALUES (?)", (place.index,)
                )
            same_source_processed += 1
            if same_source_processed % INSERT_BATCH_SIZE == 0:
                progress.update(same_source_processed)

        progress.update(same_source_processed, force=True)

        priorities = self.deduplicator.source_priority
        providers = sorted(
            priorities,
            key=lambda provider: (-priorities[provider], provider),
        )
        higher_priority_providers = {
            provider: tuple(
                candidate_provider
                for candidate_provider in providers
                if priorities[candidate_provider] > priorities[provider]
            )
            for provider in providers
        }
        eligible_providers = tuple(
            provider
            for provider in providers
            if higher_priority_providers[provider]
        )
        placeholders = ", ".join("?" for _ in eligible_providers)
        cross_source_total = (
            int(
                self.connection.execute(
                    "SELECT count(*) FROM candidates JOIN canonical USING (idx) "
                    f"WHERE candidates.provider IN ({placeholders})",
                    eligible_providers,
                ).fetchone()[0]
            )
            if eligible_providers
            else 0
        )
        progress.begin_phase(
            "Resolve cross-source duplicates",
            3,
            4,
            total=cross_source_total,
            unit="records",
        )
        cross_source_processed = 0
        for provider in providers:
            higher_providers = higher_priority_providers[provider]
            if not higher_providers:
                # The highest-priority provider cannot be replaced. Skipping
                # it avoids one guaranteed-empty spatial query per record.
                continue
            places = self.connection.execute(
                f"SELECT {candidate_columns}, coordinate_x, coordinate_y, "
                "coordinate_z FROM candidates JOIN canonical USING (idx) "
                "WHERE provider = ? ORDER BY place_confidence DESC, "
                "tag_count DESC, provider_id",
                (provider,),
            )
            higher_provider_placeholders = ", ".join("?" for _ in higher_providers)
            for row in places:
                place = self._candidate(row[:CANDIDATE_COLUMN_COUNT])
                coordinate_x, coordinate_y, coordinate_z = row[CANDIDATE_COLUMN_COUNT:]
                neighbors = self.connection.execute(
                    f"SELECT {candidate_columns} FROM spatial "
                    "CROSS JOIN candidates ON candidates.idx = spatial.idx "
                    "CROSS JOIN canonical ON canonical.idx = candidates.idx "
                    "WHERE min_x BETWEEN ? AND ? AND min_y BETWEEN ? AND ? "
                    "AND min_z BETWEEN ? AND ? "
                    f"AND candidates.provider IN ({higher_provider_placeholders})",
                    (
                        coordinate_x - self.search_radius,
                        coordinate_x + self.search_radius,
                        coordinate_y - self.search_radius,
                        coordinate_y + self.search_radius,
                        coordinate_z - self.search_radius,
                        coordinate_z + self.search_radius,
                        *higher_providers,
                    ),
                )
                matches = []
                for candidate_row in neighbors:
                    candidate = self._candidate(candidate_row)
                    if self.deduplicator.matches(place, candidate):
                        matches.append(candidate)
                if not matches:
                    cross_source_processed += 1
                    if cross_source_processed % INSERT_BATCH_SIZE == 0:
                        progress.update(cross_source_processed)
                    continue
                keeper = min(
                    matches,
                    key=lambda candidate: self.deduplicator.match_sort_key(
                        place, candidate
                    ),
                )
                self.connection.execute(
                    "UPDATE aliases SET keeper_idx = ? WHERE keeper_idx = ?",
                    (keeper.index, place.index),
                )
                self.connection.execute(
                    "INSERT INTO aliases VALUES (?, ?, ?)",
                    (place.index, keeper.index, "provider-spatial-name-match"),
                )
                self.connection.execute(
                    "DELETE FROM canonical WHERE idx = ?", (place.index,)
                )
                cross_source_processed += 1
                if cross_source_processed % INSERT_BATCH_SIZE == 0:
                    progress.update(cross_source_processed)

        progress.update(cross_source_processed, force=True)
        self.connection.commit()
        self._planned = True
        return int(
            self.connection.execute("SELECT count(*) FROM aliases").fetchone()[0]
        )

    def aliases(self) -> Iterator[dict[str, str]]:
        """Yield final loser-to-keeper rows in provider-ID order."""

        if not self._planned:
            raise ValueError("spatial aliases must be planned before reading")
        rows = self.connection.execute(
            """
            SELECT dropped.provider_id, keeper.provider_id, aliases.reason
            FROM aliases
            JOIN candidates AS dropped ON dropped.idx = aliases.dropped_idx
            JOIN candidates AS keeper ON keeper.idx = aliases.keeper_idx
            ORDER BY dropped.provider_id
            """
        )
        for dropped, keeper, reason in rows:
            yield {
                "dropped_provider_id": str(dropped),
                "canonical_provider_id": str(keeper),
                "reason": str(reason),
            }
