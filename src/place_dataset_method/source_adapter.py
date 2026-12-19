"""Bounded-memory canonical source output and immutable adapter manifests."""

from __future__ import annotations

import hashlib
import heapq
import json
import os
import tempfile
from collections.abc import Callable, Iterator
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import SOURCE_CONTRACT_VERSION
from .canonical import canonical_json, sha256_file
from .model import ProviderInput

if TYPE_CHECKING:
    from .geographic_scope import GeographicScope

ADAPTER_MANIFEST_SCHEMA_VERSION = 2
DEFAULT_SORT_CHUNK_SIZE = 50_000
EXPECTED_ADAPTERS = {
    "osm": "osm-pbf-v6",
    "overture": "overture-geoparquet-v2",
}
EXPECTED_STATS = {
    "osm": frozenset(
        {
            "eligible",
            "emitted",
            "skipped_bbox",
            "skipped_geometry",
            "skipped_missing_name",
            "collapsed_overlap_records",
        }
    ),
    "overture": frozenset(
        {
            "rows",
            "emitted",
            "selected_taxonomy",
            "selected_name_recovery",
            "skipped_bbox",
            "skipped_closed",
            "skipped_missing_name",
            "skipped_non_food",
        }
    ),
}


def adapter_runtime(provider: str) -> dict[str, str]:
    """Return the exact source-adapter dependency used for one provider.

    The package lock makes installations reproducible. Recording the resolved
    runtime version in every sidecar also prevents a cached canonical source
    from surviving an accidental environment change.
    """

    package = "osmium" if provider == "osm" else "duckdb"
    try:
        version = metadata.version(package)
    except metadata.PackageNotFoundError as error:
        raise ValueError(
            f"source adapter dependency is not installed: {package}"
        ) from error
    return {"package": package, "version": version}


def parse_bbox(value: str | None) -> tuple[float, float, float, float] | None:
    """Parse a geographic bbox, including antimeridian-wrapped longitude ranges.

    A longitude range whose west edge is greater than its east edge crosses the
    antimeridian. Equal longitude edges are rejected because they describe an
    ambiguous zero-width or whole-world scope.
    """

    if value is None:
        return None
    try:
        xmin, ymin, xmax, ymax = (float(part) for part in value.split(","))
    except (TypeError, ValueError) as error:
        raise ValueError("bbox must be xmin,ymin,xmax,ymax") from error
    if not (
        -180 <= xmin <= 180
        and -180 <= xmax <= 180
        and xmin != xmax
        and -90 <= ymin < ymax <= 90
    ):
        raise ValueError("bbox is outside geographic bounds or has invalid ordering")
    return xmin, ymin, xmax, ymax


def inside_bbox(
    longitude: float,
    latitude: float,
    bbox: tuple[float, float, float, float] | None,
) -> bool:
    """Return whether a coordinate falls inside an optional closed bbox.

    Wrapped bboxes use ``xmin > xmax`` and contain longitudes on either side of
    the antimeridian.
    """

    if bbox is None:
        return True
    xmin, ymin, xmax, ymax = bbox
    longitude_inside = (
        xmin <= longitude <= xmax
        if xmin < xmax
        else longitude >= xmin or longitude <= xmax
    )
    return longitude_inside and ymin <= latitude <= ymax


class CanonicalInputSorter:
    """Validate and externally sort one provider's canonical observations.

    Source traversal order is not a release identity. Records are therefore
    sorted by provider-qualified ID in bounded chunks and merged into one
    canonical JSONL file. Duplicate IDs fail before the temporary output is
    moved into place.
    """

    def __init__(
        self,
        output_path: Path,
        provider: str,
        *,
        chunk_size: int = DEFAULT_SORT_CHUNK_SIZE,
        collapse_identical_ids: bool = False,
    ) -> None:
        """Create an empty sorter beside the final output for atomic rename."""

        if output_path.exists():
            raise ValueError(f"output already exists: {output_path}")
        if chunk_size < 1:
            raise ValueError("sort chunk size must be positive")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        self.output_path = output_path
        self.provider = provider
        self.chunk_size = chunk_size
        self.collapse_identical_ids = collapse_identical_ids
        self._buffer: list[tuple[str, str]] = []
        self._chunks: list[Path] = []
        self._temp = tempfile.TemporaryDirectory(
            prefix=f".{output_path.name}.adapter-",
            dir=output_path.parent,
        )
        self._temp_root = Path(self._temp.name)

    def add(self, record: ProviderInput) -> None:
        """Validate and queue one source observation for canonical sorting."""

        if record.provider != self.provider:
            raise ValueError(
                f"adapter for {self.provider} cannot emit {record.provider} records"
            )
        canonical_record = ProviderInput.from_dict(record.as_input_dict())
        self._buffer.append(
            (
                canonical_record.qualified_id,
                canonical_json(canonical_record.as_input_dict()),
            )
        )
        if len(self._buffer) >= self.chunk_size:
            self._flush_chunk()

    def _flush_chunk(self) -> None:
        """Sort one in-memory batch and persist it as a mergeable temp file."""

        if not self._buffer:
            return
        self._buffer.sort(key=lambda item: item[0])
        unique: list[tuple[str, str]] = []
        for item in self._buffer:
            if unique and item[0] == unique[-1][0]:
                if self.collapse_identical_ids and item[1] == unique[-1][1]:
                    continue
                raise ValueError(f"duplicate provider ID {item[0]}")
            unique.append(item)
        chunk_path = self._temp_root / f"chunk-{len(self._chunks):06d}.jsonl"
        with chunk_path.open("w", encoding="utf-8", newline="\n") as destination:
            for key, line in unique:
                destination.write(canonical_json([key, line]))
                destination.write("\n")
        self._chunks.append(chunk_path)
        self._buffer.clear()

    @staticmethod
    def _chunk_rows(path: Path) -> Iterator[tuple[str, str]]:
        """Yield sorted key and canonical-row pairs from one temporary chunk."""

        with path.open("r", encoding="utf-8") as source:
            for line in source:
                key, canonical_line = json.loads(line)
                yield str(key), str(canonical_line)

    def finish(
        self,
        progress_callback: Callable[[int], None] | None = None,
    ) -> tuple[int, str]:
        """Merge every chunk, reject cross-chunk duplicates, and publish output."""

        self._flush_chunk()
        if not self._chunks:
            raise ValueError(f"source adapter produced no {self.provider} records")

        partial = self._temp_root / "canonical.partial.jsonl"
        digest = hashlib.sha256()
        count = 0
        prior_key = ""
        prior_line = ""
        rows = heapq.merge(*(self._chunk_rows(path) for path in self._chunks))
        with partial.open("w", encoding="utf-8", newline="\n") as destination:
            for key, canonical_line in rows:
                if key == prior_key:
                    if self.collapse_identical_ids and canonical_line == prior_line:
                        continue
                    raise ValueError(f"duplicate provider ID {key}")
                prior_key = key
                prior_line = canonical_line
                encoded = canonical_line.encode("utf-8") + b"\n"
                destination.write(canonical_line)
                destination.write("\n")
                digest.update(encoded)
                count += 1
                if progress_callback is not None and count % 10_000 == 0:
                    progress_callback(count)
        os.replace(partial, self.output_path)
        self._temp.cleanup()
        if progress_callback is not None:
            progress_callback(count)
        return count, digest.hexdigest()

    def cleanup(self) -> None:
        """Remove temporary chunks after an adapter error."""

        self._temp.cleanup()


def source_manifest_path(output_path: Path) -> Path:
    """Return the deterministic sidecar path for one canonical source file."""

    return output_path.with_name(output_path.name + ".manifest.json")


def ensure_source_outputs_available(output_path: Path) -> None:
    """Reject an adapter run before reading sources when either output exists."""

    manifest_path = source_manifest_path(output_path)
    existing = [path for path in (output_path, manifest_path) if path.exists()]
    if existing:
        raise ValueError(
            "source adapter output already exists: "
            + ", ".join(str(path) for path in existing)
        )


def source_files(
    source_path: Path,
    *,
    suffixes: tuple[str, ...] | None = None,
) -> tuple[Path, ...]:
    """Resolve one immutable file or directory into a sorted source inventory.

    Directory inputs let an operator pin a set of disjoint regional extracts
    instead of requiring one planet-scale file. Filtering happens before both
    adaptation and hashing so unrelated checksum or README files do not become
    part of the source identity.
    """

    normalized_suffixes = (
        tuple(suffix.casefold() for suffix in suffixes) if suffixes else None
    )

    def selected(path: Path) -> bool:
        """Return whether one source filename belongs to the declared format."""

        return normalized_suffixes is None or path.name.casefold().endswith(
            normalized_suffixes
        )

    if source_path.is_file():
        if not selected(source_path):
            expected = ", ".join(suffixes or ())
            raise ValueError(
                f"source file must end in one of {expected}: {source_path}"
            )
        return (source_path,)
    if not source_path.is_dir():
        raise ValueError(f"source path does not exist: {source_path}")
    files = tuple(
        sorted(
            path for path in source_path.rglob("*") if path.is_file() and selected(path)
        )
    )
    if not files:
        qualifier = f" {'/'.join(suffixes)}" if suffixes else ""
        raise ValueError(
            f"source directory contains no{qualifier} files: {source_path}"
        )
    return files


def source_inventory(source_path: Path, files: tuple[Path, ...]) -> dict[str, Any]:
    """Hash all raw source files and return one deterministic aggregate identity."""

    rows = []
    total_bytes = 0
    for path in files:
        relative = (
            path.name
            if source_path.is_file()
            else path.relative_to(source_path).as_posix()
        )
        size = path.stat().st_size
        total_bytes += size
        rows.append(
            {
                "filename": relative,
                "bytes": size,
                "sha256": sha256_file(path),
            }
        )
    aggregate = (
        rows[0]["sha256"]
        if len(rows) == 1
        else hashlib.sha256(canonical_json(rows).encode("utf-8")).hexdigest()
    )
    return {
        "path": source_path.name,
        "bytes": total_bytes,
        "sha256": aggregate,
        "files": rows,
    }


def source_selection_identity(selection_path: Path, provider: str) -> dict[str, str]:
    """Hash only the selected provider's canonical acquisition policy.

    OSM and Overture share one readable configuration file, but their source
    adapters are independent. Including the other provider's policy in this
    cache key would rebuild expensive canonical inputs that cannot be affected
    by that edit.
    """

    try:
        selection = json.loads(selection_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"cannot read source selection {selection_path}") from error
    policy = selection.get(provider) if isinstance(selection, dict) else None
    if (
        not isinstance(selection, dict)
        or selection.get("schema_version") != 1
        or not isinstance(policy, dict)
    ):
        raise ValueError(
            f"source selection must contain schema version 1 {provider} policy"
        )
    identity = {
        "schema_version": 1,
        "provider": provider,
        "policy": policy,
    }
    return {
        "filename": selection_path.name,
        "section": provider,
        "sha256": hashlib.sha256(canonical_json(identity).encode("utf-8")).hexdigest(),
    }


def publish_source_manifest(
    *,
    provider: str,
    adapter: str,
    source_path: Path,
    source_paths: tuple[Path, ...] | None = None,
    source_uri: str,
    source_release: str,
    selection_path: Path,
    output_path: Path,
    output_sha256: str,
    record_count: int,
    bbox: tuple[float, float, float, float] | None,
    geographic_scope: GeographicScope | None = None,
    stats: dict[str, int],
    source_identity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write the source and policy identities needed to reproduce one adapter run.

    ``source_identity`` lets a caller reuse an inventory it already computed
    while validating a reference-complete preprocessing artifact. Reusing that
    immutable value avoids hashing a planet-scale input twice in one command.
    """

    manifest_path = source_manifest_path(output_path)
    if manifest_path.exists():
        output_path.unlink(missing_ok=True)
        raise ValueError(f"source manifest already exists: {manifest_path}")
    manifest: dict[str, Any] = {
        "schema_version": ADAPTER_MANIFEST_SCHEMA_VERSION,
        "source_contract_version": SOURCE_CONTRACT_VERSION,
        "provider": provider,
        "adapter": adapter,
        "runtime": adapter_runtime(provider),
        "source_release": source_release,
        "source_uri": source_uri,
        "source": source_identity
        or source_inventory(
            source_path,
            source_paths if source_paths is not None else source_files(source_path),
        ),
        "selection": source_selection_identity(selection_path, provider),
        "canonical": {
            "filename": output_path.name,
            "records": record_count,
            "sha256": output_sha256,
        },
        "scope": source_scope_identity(bbox, geographic_scope),
        "stats": dict(sorted(stats.items())),
    }
    partial = manifest_path.with_name(manifest_path.name + ".partial")
    try:
        partial.write_text(canonical_json(manifest) + "\n", encoding="utf-8")
        os.replace(partial, manifest_path)
    except OSError:
        partial.unlink(missing_ok=True)
        output_path.unlink(missing_ok=True)
        raise
    return manifest


def verify_source_manifest(
    *,
    manifest_path: Path,
    source_path: Path,
    output_path: Path,
    selection_path: Path,
    expected_provider: str,
    expected_source_uri: str,
    expected_source_release: str,
    expected_bbox: tuple[float, float, float, float] | None,
    expected_geographic_scope: GeographicScope | None = None,
) -> dict[str, Any]:
    """Recompute source identities and enforce the caller's declared run scope."""

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(
            f"cannot read source manifest {manifest_path}: {error}"
        ) from error
    if manifest.get("schema_version") != ADAPTER_MANIFEST_SCHEMA_VERSION:
        raise ValueError("unsupported source adapter manifest schema")
    if manifest.get("source_contract_version") != SOURCE_CONTRACT_VERSION:
        raise ValueError("source adapter contract differs from this verifier")
    provider = manifest.get("provider")
    if provider not in {"osm", "overture"}:
        raise ValueError("source adapter manifest has an invalid provider")
    if provider != expected_provider:
        raise ValueError("source adapter provider differs from requested provider")
    if manifest.get("adapter") != EXPECTED_ADAPTERS[provider]:
        raise ValueError("source adapter implementation differs from this verifier")
    if manifest.get("runtime") != adapter_runtime(provider):
        raise ValueError("source adapter runtime differs from source manifest")
    if manifest.get("source_uri") != expected_source_uri:
        raise ValueError("source URI differs from requested source")
    if manifest.get("source_release") != expected_source_release:
        raise ValueError("source release differs from requested release")
    if manifest.get("scope") != source_scope_identity(
        expected_bbox, expected_geographic_scope
    ):
        raise ValueError("source scope differs from requested scope")
    suffixes = (".parquet",) if provider == "overture" else (".osm", ".pbf")
    files = source_files(source_path, suffixes=suffixes)
    if source_inventory(source_path, files) != manifest.get("source"):
        raise ValueError("raw source inventory differs from source manifest")
    selection = manifest.get("selection")
    if selection != source_selection_identity(selection_path, provider):
        raise ValueError("source selection differs from source manifest")
    canonical = manifest.get("canonical")
    if (
        not isinstance(canonical, dict)
        or canonical.get("filename") != output_path.name
        or canonical.get("sha256") != sha256_file(output_path)
    ):
        raise ValueError("canonical source differs from source manifest")
    from .pipeline import iter_inputs

    record_count = sum(
        1
        for _ in iter_inputs(
            output_path,
            provider,
            str(manifest.get("source_release", "")),
        )
    )
    if record_count != canonical.get("records"):
        raise ValueError("canonical source record count differs from source manifest")
    stats = manifest.get("stats")
    if (
        not isinstance(stats, dict)
        or set(stats) != EXPECTED_STATS[provider]
        or any(
            isinstance(value, bool) or not isinstance(value, int) or value < 0
            for value in stats.values()
        )
    ):
        raise ValueError("source adapter stats do not match the adapter contract")
    collapsed = stats.get("collapsed_overlap_records", 0)
    if stats["emitted"] - collapsed != record_count:
        raise ValueError("source adapter emitted count differs from canonical records")
    if provider == "osm" and stats["eligible"] != (
        stats["emitted"]
        + stats["skipped_bbox"]
        + stats["skipped_geometry"]
        + stats["skipped_missing_name"]
    ):
        raise ValueError("OSM source adapter stats do not reconcile")
    if provider == "overture" and (
        stats["rows"]
        != (
            stats["emitted"]
            + stats["skipped_bbox"]
            + stats["skipped_closed"]
            + stats["skipped_missing_name"]
            + stats["skipped_non_food"]
        )
        or stats["emitted"]
        != stats["selected_taxonomy"] + stats["selected_name_recovery"]
    ):
        raise ValueError("Overture source adapter stats do not reconcile")
    return manifest


def source_scope_identity(
    bbox: tuple[float, float, float, float] | None,
    geographic_scope: GeographicScope | None,
) -> dict[str, Any]:
    """Return the backward-compatible manifest identity for one source scope."""

    if bbox is not None and geographic_scope is not None:
        raise ValueError("bbox and GeoJSON source scope are mutually exclusive")
    identity: dict[str, Any] = {
        "bbox": list(bbox) if bbox is not None else None,
    }
    if geographic_scope is not None:
        identity["geojson"] = geographic_scope.manifest_identity()
    return identity
