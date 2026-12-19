"""Build and verify bounded provider-dataset change sets."""

from __future__ import annotations

import json
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .canonical import canonical_json, sha256_file
from .pipeline import OUTPUT_FILES, provider_state_digest

DELTA_SCHEMA_VERSION = 1
DELTA_FILES = (
    "alias-removals.jsonl",
    "alias-upserts.jsonl",
    "place-removals.jsonl",
    "place-upserts.jsonl",
)


def _release_state(root: Path) -> dict[str, Any]:
    """Validate the output identity needed to build or apply one delta."""

    try:
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"cannot read dataset manifest {root}: {error}") from error
    if not isinstance(manifest, dict):
        raise ValueError(f"dataset manifest must be an object: {root}")
    outputs = manifest.get("outputs")
    if not isinstance(outputs, dict) or set(outputs) != set(OUTPUT_FILES):
        raise ValueError(f"dataset output inventory is incomplete: {root}")
    output_hashes: dict[str, str] = {}
    for filename in OUTPUT_FILES:
        metadata = outputs.get(filename)
        path = root / filename
        if not isinstance(metadata, dict) or not path.is_file():
            raise ValueError(f"dataset output is missing: {path}")
        digest = sha256_file(path)
        if metadata.get("sha256") != digest:
            raise ValueError(f"dataset output hash differs from manifest: {path}")
        output_hashes[filename] = digest
    state = provider_state_digest(output_hashes)
    if manifest.get("provider_state_sha256") != state:
        raise ValueError(f"dataset state digest differs from manifest: {root}")
    release_id = manifest.get("release_id")
    if not isinstance(release_id, str) or not release_id:
        raise ValueError(f"dataset manifest has no release ID: {root}")
    return {
        "release_id": release_id,
        "provider_state_sha256": state,
        "outputs": outputs,
    }


def _iter_keyed(path: Path, key_field: str) -> Iterator[tuple[str, str]]:
    """Yield canonical JSONL rows in strict key order."""

    prior = ""
    with path.open("r", encoding="utf-8") as source:
        for line_number, line in enumerate(source, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as error:
                raise ValueError(f"{path}:{line_number}: invalid JSON") from error
            if not isinstance(row, dict) or line.rstrip("\n") != canonical_json(row):
                raise ValueError(f"{path}:{line_number}: row is not canonical JSON")
            key = row.get(key_field)
            if not isinstance(key, str) or not key:
                raise ValueError(f"{path}:{line_number}: missing {key_field}")
            if prior and key <= prior:
                raise ValueError(f"{path}:{line_number}: rows are not strictly sorted")
            prior = key
            yield key, line.rstrip("\n")


def _next(iterator: Iterator[tuple[str, str]]) -> tuple[str, str] | None:
    """Return the next keyed row without a sentinel value."""

    try:
        return next(iterator)
    except StopIteration:
        return None


def _diff_file(
    *,
    previous: Path,
    current: Path,
    key_field: str,
    upserts: Path,
    removals: Path,
) -> dict[str, int]:
    """Stream exact additions, changes, and removals for one sorted relation."""

    previous_rows = iter(_iter_keyed(previous, key_field))
    current_rows = iter(_iter_keyed(current, key_field))
    old = _next(previous_rows)
    new = _next(current_rows)
    counts = {"added": 0, "changed": 0, "removed": 0}
    with (
        upserts.open("w", encoding="utf-8", newline="\n") as upsert_output,
        removals.open("w", encoding="utf-8", newline="\n") as removal_output,
    ):
        while old is not None or new is not None:
            if new is None or (old is not None and old[0] < new[0]):
                removal_output.write(canonical_json({key_field: old[0]}) + "\n")
                counts["removed"] += 1
                old = _next(previous_rows)
            elif old is None or new[0] < old[0]:
                upsert_output.write(new[1] + "\n")
                counts["added"] += 1
                new = _next(current_rows)
            else:
                if old[1] != new[1]:
                    upsert_output.write(new[1] + "\n")
                    counts["changed"] += 1
                old = _next(previous_rows)
                new = _next(current_rows)
    return counts


def _payload_files(root: Path) -> list[Path]:
    """Return every delta payload file except its checksum inventory."""

    return sorted(
        path
        for path in root.rglob("*")
        if path.is_file() and path.name != "checksums.sha256"
    )


def _write_checksums(root: Path) -> None:
    """Write the complete deterministic delta checksum inventory."""

    (root / "checksums.sha256").write_text(
        "".join(
            f"{sha256_file(path)}  {path.relative_to(root).as_posix()}\n"
            for path in _payload_files(root)
        ),
        encoding="ascii",
    )


def build_delta(
    previous_root: Path, current_root: Path, output_root: Path
) -> dict[str, Any]:
    """Build a compact change set between two complete provider datasets."""

    previous = _release_state(previous_root)
    current = _release_state(current_root)
    if previous["provider_state_sha256"] == current["provider_state_sha256"]:
        raise ValueError("previous and current provider datasets are identical")
    output_root.mkdir(parents=True, exist_ok=False)
    try:
        places = _diff_file(
            previous=previous_root / "provider-places.jsonl",
            current=current_root / "provider-places.jsonl",
            key_field="canonical_provider_id",
            upserts=output_root / "place-upserts.jsonl",
            removals=output_root / "place-removals.jsonl",
        )
        aliases = _diff_file(
            previous=previous_root / "provider-aliases.jsonl",
            current=current_root / "provider-aliases.jsonl",
            key_field="dropped_provider_id",
            upserts=output_root / "alias-upserts.jsonl",
            removals=output_root / "alias-removals.jsonl",
        )
        manifest = {
            "schema_version": DELTA_SCHEMA_VERSION,
            "previous": previous,
            "target": current,
            "changes": {"places": places, "aliases": aliases},
            "outputs": {
                filename: {
                    "records": sum(
                        1
                        for _ in _iter_keyed(
                            output_root / filename,
                            "canonical_provider_id"
                            if filename.startswith("place-")
                            else "dropped_provider_id",
                        )
                    ),
                    "sha256": sha256_file(output_root / filename),
                }
                for filename in DELTA_FILES
            },
        }
        (output_root / "manifest.json").write_text(
            canonical_json(manifest) + "\n", encoding="utf-8"
        )
        _write_checksums(output_root)
        return manifest
    except Exception:
        shutil.rmtree(output_root, ignore_errors=True)
        raise


def _read_checksums(root: Path) -> dict[str, str]:
    """Read a strict checksum inventory and reject unsafe paths."""

    result: dict[str, str] = {}
    for line in (root / "checksums.sha256").read_text(encoding="ascii").splitlines():
        try:
            digest, filename = line.split("  ", 1)
        except ValueError as error:
            raise ValueError("invalid delta checksum inventory") from error
        path = Path(filename)
        if path.is_absolute() or ".." in path.parts or filename in result:
            raise ValueError(f"invalid delta checksum path: {filename}")
        result[filename] = digest
    return result


def _apply_file(
    *,
    previous: Path,
    upserts: Path,
    removals: Path,
    key_field: str,
    output: Path,
) -> dict[str, int]:
    """Apply one sorted delta relation and reject unknown or no-op operations."""

    previous_rows = iter(_iter_keyed(previous, key_field))
    upsert_rows = iter(_iter_keyed(upserts, key_field))
    removal_rows = iter(_iter_keyed(removals, key_field))
    old = _next(previous_rows)
    upsert = _next(upsert_rows)
    removal = _next(removal_rows)
    counts = {"added": 0, "changed": 0, "removed": 0}
    with output.open("w", encoding="utf-8", newline="\n") as destination:
        while old is not None or upsert is not None:
            next_key = min(item[0] for item in (old, upsert) if item is not None)
            if removal is not None and removal[0] < next_key:
                raise ValueError(f"delta removes unknown {key_field}: {removal[0]}")
            if old is not None and old[0] == next_key:
                if removal is not None and removal[0] == next_key:
                    if upsert is not None and upsert[0] == next_key:
                        raise ValueError(f"delta both removes and upserts {next_key}")
                    counts["removed"] += 1
                    old = _next(previous_rows)
                    removal = _next(removal_rows)
                    continue
                if upsert is not None and upsert[0] == next_key:
                    if upsert[1] == old[1]:
                        raise ValueError(f"delta contains a no-op upsert: {next_key}")
                    destination.write(upsert[1] + "\n")
                    counts["changed"] += 1
                    old = _next(previous_rows)
                    upsert = _next(upsert_rows)
                    continue
                destination.write(old[1] + "\n")
                old = _next(previous_rows)
                continue
            if removal is not None and removal[0] == next_key:
                raise ValueError(f"delta removes unknown {key_field}: {next_key}")
            destination.write(upsert[1] + "\n")
            counts["added"] += 1
            upsert = _next(upsert_rows)
    if removal is not None:
        raise ValueError(f"delta removes unknown {key_field}: {removal[0]}")
    return counts


def verify_delta(previous_root: Path, delta_root: Path) -> dict[str, Any]:
    """Reconstruct the target dataset and verify its exact output identity."""

    try:
        manifest = json.loads(
            (delta_root / "manifest.json").read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"cannot read delta manifest: {error}") from error
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema_version") != DELTA_SCHEMA_VERSION
    ):
        raise ValueError("unsupported delta manifest")
    expected_checksums = _read_checksums(delta_root)
    actual_files = {
        path.relative_to(delta_root).as_posix() for path in _payload_files(delta_root)
    }
    if set(expected_checksums) != actual_files:
        raise ValueError("delta checksum inventory is incomplete")
    for filename, digest in expected_checksums.items():
        if sha256_file(delta_root / filename) != digest:
            raise ValueError(f"delta checksum mismatch: {filename}")
    previous = _release_state(previous_root)
    if manifest.get("previous") != previous:
        raise ValueError("delta does not apply to this previous dataset")

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        place_changes = _apply_file(
            previous=previous_root / "provider-places.jsonl",
            upserts=delta_root / "place-upserts.jsonl",
            removals=delta_root / "place-removals.jsonl",
            key_field="canonical_provider_id",
            output=root / "provider-places.jsonl",
        )
        alias_changes = _apply_file(
            previous=previous_root / "provider-aliases.jsonl",
            upserts=delta_root / "alias-upserts.jsonl",
            removals=delta_root / "alias-removals.jsonl",
            key_field="dropped_provider_id",
            output=root / "provider-aliases.jsonl",
        )
        if manifest.get("changes") != {
            "places": place_changes,
            "aliases": alias_changes,
        }:
            raise ValueError("delta change counts do not match replay")
        target = manifest.get("target")
        if not isinstance(target, dict):
            raise ValueError("delta target identity is missing")
        output_hashes = {
            filename: sha256_file(root / filename) for filename in OUTPUT_FILES
        }
        if target.get("provider_state_sha256") != provider_state_digest(output_hashes):
            raise ValueError("delta replay does not reconstruct the target dataset")
        for filename in OUTPUT_FILES:
            metadata = target.get("outputs", {}).get(filename)
            if (
                not isinstance(metadata, dict)
                or metadata.get("sha256") != output_hashes[filename]
            ):
                raise ValueError(f"delta target metadata differs for {filename}")
            if metadata.get("records") != sum(
                1
                for _ in _iter_keyed(
                    root / filename,
                    "canonical_provider_id"
                    if filename == "provider-places.jsonl"
                    else "dropped_provider_id",
                )
            ):
                raise ValueError(f"delta target count differs for {filename}")
    return manifest
