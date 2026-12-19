"""Build and verify immutable, replayable provider release artifacts."""

from __future__ import annotations

import hashlib
import json
import platform
import re
import shutil
import sqlite3
import subprocess
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import METHOD_VERSION, SOURCE_CONTRACT_VERSION
from .canonical import canonical_json, sha256_file
from .classification import ProviderClassifier
from .config import (
    LOCAL_LEDGER_FILES,
    METHOD_CONFIG_FILES,
    MethodConfig,
    require_release_config,
)
from .deduplication import ProviderDeduplicator
from .model import ClassifiedPlace, ProviderInput, TagEvidence
from .release_spec import SHA256_PATTERN, ReleaseSpec

MANIFEST_SCHEMA_VERSION = 3
OUTPUT_FILES = ("provider-aliases.jsonl", "provider-places.jsonl")
BUILD_CONFIG_FILES = (*METHOD_CONFIG_FILES, *LOCAL_LEDGER_FILES)
UNKNOWN_VALUE_FILES = (
    "unknown-provider-values.json",
    "unknown-provider-value-occurrences.jsonl",
)
COMMIT_PATTERN = re.compile(r"^[0-9a-f]{40}$")


def provider_state_digest(output_hashes: dict[str, str]) -> str:
    """Bind every canonical provider output into one stable state digest."""

    full_state = hashlib.sha256()
    for filename in sorted(output_hashes):
        full_state.update(filename.encode("utf-8"))
        full_state.update(b"\0")
        full_state.update(output_hashes[filename].encode("ascii"))
        full_state.update(b"\0")
    return full_state.hexdigest()


def load_release_spec(path: Path) -> ReleaseSpec:
    """Read and validate one operator-supplied release specification."""

    try:
        decoded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"cannot load release spec {path}: {error}") from error
    return ReleaseSpec.from_dict(decoded)


def iter_inputs(
    path: Path,
    expected_provider: str,
    expected_release: str | None = None,
) -> Iterator[ProviderInput]:
    """Stream one canonical source in strict provider-ID order."""

    prior_id = ""
    count = 0
    with path.open("r", encoding="utf-8") as source:
        for line_number, line in enumerate(source, start=1):
            if not line.strip():
                continue
            try:
                decoded = json.loads(line)
                if not isinstance(decoded, dict):
                    raise ValueError("record must be an object")
                if line.rstrip("\n") != canonical_json(decoded):
                    raise ValueError("input is not canonical JSON")
                record = ProviderInput.from_dict(decoded)
            except (json.JSONDecodeError, ValueError) as error:
                raise ValueError(f"{path}:{line_number}: {error}") from error
            if record.provider != expected_provider:
                raise ValueError(
                    f"{path}:{line_number}: expected {expected_provider}, "
                    f"got {record.provider}"
                )
            if (
                expected_release is not None
                and record.source_release != expected_release
            ):
                raise ValueError(
                    f"{path}:{line_number}: expected source release "
                    f"{expected_release}, got {record.source_release}"
                )
            if record.qualified_id == prior_id:
                raise ValueError(
                    f"{path}:{line_number}: duplicate provider ID {record.qualified_id}"
                )
            if record.qualified_id < prior_id:
                raise ValueError(
                    f"{path}:{line_number}: provider IDs are not strictly sorted"
                )
            prior_id = record.qualified_id
            count += 1
            yield record
    if count == 0:
        raise ValueError(f"{path} contains no provider records")


def read_inputs(
    path: Path,
    expected_provider: str,
    expected_release: str | None = None,
) -> list[ProviderInput]:
    """Materialize one canonical source for compact fixture operations."""

    return list(iter_inputs(path, expected_provider, expected_release))


def _build_rows(
    overture: list[ProviderInput],
    osm: list[ProviderInput],
    config: MethodConfig,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Classify and deduplicate one already-validated provider input pair."""

    alteration_mode = config.dedup.get("release_alteration_mode", "inferred")
    if alteration_mode not in {"authoritative", "inferred"}:
        raise ValueError(
            "dedup-policy.json release_alteration_mode must be authoritative or inferred"
        )
    if alteration_mode == "authoritative":
        sources = [*overture, *osm]
        expected_ids = {source.qualified_id for source in sources}
        alteration_ids = set(config.tag_alterations)
        missing = sorted(expected_ids - alteration_ids)
        extra = sorted(alteration_ids - expected_ids)
        if missing or extra:
            details = []
            if missing:
                details.append(f"missing {len(missing)} provider IDs")
            if extra:
                details.append(f"contains {len(extra)} unknown provider IDs")
            raise ValueError("provider tag alterations " + " and ".join(details))
        classified = []
        for source in sources:
            alteration = config.tag_alterations[source.qualified_id]
            classified.append(
                ClassifiedPlace.from_alteration(
                    source,
                    place_confidence=alteration.place_confidence,
                    primary_tag_slug=alteration.primary_tag_slug,
                    tags={
                        slug: TagEvidence(slug, set(tag_sources))
                        for slug, tag_sources in alteration.tags
                    },
                )
            )
        places, aliases = ProviderDeduplicator(config.dedup).apply_alias_alterations(
            classified, config.alias_alterations
        )
    else:
        if config.tag_alterations or config.alias_alterations:
            raise ValueError(
                "inferred alteration mode requires empty alteration ledgers"
            )
        classifier = ProviderClassifier(config)
        classified = [classifier.classify(record) for record in [*overture, *osm]]
        places, aliases = ProviderDeduplicator(config.dedup).deduplicate(classified)
        for place in places:
            classifier.suppress_redundant_parents(place)
    return (
        [place.as_dict() for place in places],
        [alias.as_dict() for alias in aliases],
    )


def _git_output(method_root: Path, *arguments: str) -> str:
    """Run one read-only Git identity command for a release checkout."""

    result = subprocess.run(
        ["git", "-C", str(method_root), *arguments],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise ValueError(result.stderr.strip() or "cannot read method Git identity")
    return result.stdout.strip()


def verify_runtime_checkout(method_root: Path) -> None:
    """Require publication execution from the checkout being identified.

    ``--method-root`` is operator input. Without this ownership check, an
    installed or modified package could execute while the release archives an
    unrelated clean repository. Fixture builds remain available for installed
    package tests and examples.
    """

    expected_package = method_root.resolve() / "src" / "place_dataset_method"
    runtime_package = Path(__file__).resolve().parent
    try:
        matches = runtime_package.samefile(expected_package)
    except OSError as error:
        raise ValueError(
            "method checkout does not contain the executing package"
        ) from error
    if not matches:
        raise ValueError("executing package does not belong to method checkout")


def method_identity(method_root: Path, fixture: bool) -> dict[str, Any]:
    """Return a pinned clean commit, or an explicit non-release fixture marker."""

    if fixture:
        return {
            "git_commit": "UNCOMMITTED-FIXTURE",
            "git_tree_clean": False,
            "runtime": {
                "implementation": platform.python_implementation(),
                "python": platform.python_version(),
            },
        }
    verify_runtime_checkout(method_root)
    commit = _git_output(method_root, "rev-parse", "HEAD")
    if COMMIT_PATTERN.fullmatch(commit) is None:
        raise ValueError("method checkout does not have a full Git commit")
    if _git_output(method_root, "status", "--porcelain", "--untracked-files=normal"):
        raise ValueError("publication release requires a clean method checkout")
    tag = _git_output(method_root, "describe", "--tags", "--exact-match", "HEAD")
    remote = _git_output(method_root, "remote", "get-url", "origin")
    if not remote.startswith(("https://", "ssh://", "git@")):
        raise ValueError("publication release requires a publishable origin remote")
    if remote.startswith("https://"):
        authority = remote.split("://", 1)[1].split("/", 1)[0]
        if "@" in authority:
            raise ValueError("method origin must not contain embedded credentials")
    return {
        "git_commit": commit,
        "git_tag": tag,
        "repository": remote,
        "git_tree_clean": True,
        "runtime": {
            "implementation": platform.python_implementation(),
            "python": platform.python_version(),
        },
    }


def write_method_archive(method_root: Path, destination: Path) -> str:
    """Archive the exact committed method tree and return its SHA-256 digest."""

    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("wb") as archive:
        result = subprocess.run(
            ["git", "-C", str(method_root), "archive", "--format=tar.gz", "HEAD"],
            check=False,
            stdout=archive,
            stderr=subprocess.PIPE,
        )
    if result.returncode != 0:
        destination.unlink(missing_ok=True)
        message = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(message or "cannot archive the method commit")
    return sha256_file(destination)


def build_release(
    overture_path: Path,
    osm_path: Path,
    config_root: Path,
    release_spec_path: Path,
    evidence_root: Path,
    output_root: Path,
    method_root: Path,
    *,
    fixture: bool = False,
) -> dict[str, Any]:
    """Build one immutable provider release with all reconstruction evidence."""

    spec = load_release_spec(release_spec_path)
    expected_mode = "fixture" if fixture else "publication"
    if spec.mode != expected_mode:
        raise ValueError(f"release spec mode is {spec.mode}; expected {expected_mode}")
    provider_paths = {"osm": osm_path, "overture": overture_path}
    spec.verify_files(provider_paths, evidence_root)
    identity = method_identity(method_root, fixture)
    require_release_config(config_root)

    output_root.mkdir(parents=True, exist_ok=False)
    try:
        inputs_root = output_root / "inputs"
        bundled_config_root = output_root / "method-config"
        bundled_evidence_root = output_root / "evidence" / "files"
        review_root = output_root / "review"
        inputs_root.mkdir(parents=True)
        bundled_config_root.mkdir()
        bundled_evidence_root.mkdir(parents=True)
        review_root.mkdir()

        shutil.copyfile(osm_path, inputs_root / "osm.jsonl")
        shutil.copyfile(overture_path, inputs_root / "overture.jsonl")
        for filename in BUILD_CONFIG_FILES:
            shutil.copyfile(config_root / filename, bundled_config_root / filename)
        for filename in UNKNOWN_VALUE_FILES:
            source = config_root / filename
            if not source.is_file():
                raise ValueError(f"prepared release is missing {filename}")
            shutil.copyfile(source, review_root / filename)
        for evidence in spec.evidence:
            destination = bundled_evidence_root / evidence.path
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(evidence_root / evidence.path, destination)
        (output_root / "evidence" / "release-spec.json").write_text(
            canonical_json(spec.as_dict()) + "\n",
            encoding="utf-8",
        )

        from .authoritative import build_authoritative_outputs

        result = build_authoritative_outputs(
            overture_path=overture_path,
            osm_path=osm_path,
            expected_releases={
                provider: spec.sources[provider].release_id
                for provider in ("osm", "overture")
            },
            config_root=config_root,
            output_root=output_root,
        )
        input_counts = result["inputs"]
        output_metadata = result["outputs"]

        output_hashes = {
            name: metadata["sha256"] for name, metadata in output_metadata.items()
        }
        if spec.mode == "publication":
            archive_path = output_root / "method" / "source.tar.gz"
            identity["source_archive"] = {
                "path": "method/source.tar.gz",
                "sha256": write_method_archive(method_root, archive_path),
            }

        manifest = {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "method_version": METHOD_VERSION,
            "source_contract_version": SOURCE_CONTRACT_VERSION,
            "release_id": spec.release_id,
            "build_mode": spec.mode,
            "created_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
            "method": identity,
            "source_spec": spec.as_dict(),
            "inputs": {
                provider: {
                    "path": f"inputs/{provider}.jsonl",
                    "records": input_counts[provider],
                    "sha256": spec.sources[provider].canonical_sha256,
                    "release_id": spec.sources[provider].release_id,
                }
                for provider in ("osm", "overture")
            },
            "configuration": {
                filename: {
                    "path": f"method-config/{filename}",
                    "sha256": sha256_file(config_root / filename),
                }
                for filename in BUILD_CONFIG_FILES
            },
            "unknown_values": {
                filename: {
                    "path": f"review/{filename}",
                    "sha256": sha256_file(review_root / filename),
                }
                for filename in UNKNOWN_VALUE_FILES
            },
            "evidence": [
                {
                    "role": item.role,
                    "path": f"evidence/files/{item.path.as_posix()}",
                    "sha256": item.sha256,
                }
                for item in spec.evidence
            ],
            "outputs": output_metadata,
            "provider_state_sha256": provider_state_digest(output_hashes),
        }
        manifest_path = output_root / "manifest.json"
        manifest_path.write_text(canonical_json(manifest) + "\n", encoding="utf-8")
        _write_checksums(output_root)
        return manifest
    except Exception:
        shutil.rmtree(output_root, ignore_errors=True)
        raise


def _payload_files(output_root: Path) -> list[Path]:
    """Return every regular release file except the checksum inventory."""

    return sorted(
        path
        for path in output_root.rglob("*")
        if path.is_file() and path.name != "checksums.sha256"
    )


def _write_checksums(output_root: Path) -> None:
    """Write the complete recursive SHA-256 inventory."""

    lines = [
        f"{sha256_file(path)}  {path.relative_to(output_root).as_posix()}"
        for path in _payload_files(output_root)
    ]
    (output_root / "checksums.sha256").write_text(
        "\n".join(lines) + "\n",
        encoding="ascii",
    )


def _read_checksums(output_root: Path) -> dict[str, str]:
    """Read a strict checksum inventory without accepting unsafe paths."""

    checksum_path = output_root / "checksums.sha256"
    expected: dict[str, str] = {}
    try:
        lines = checksum_path.read_text(encoding="ascii").splitlines()
    except OSError as error:
        raise ValueError(f"invalid checksum inventory: {error}") from error
    for line in lines:
        try:
            digest, filename = line.split("  ", 1)
        except ValueError as error:
            raise ValueError("invalid checksum inventory line") from error
        path = Path(filename)
        if SHA256_PATTERN.fullmatch(digest) is None:
            raise ValueError(f"invalid checksum digest for {filename}")
        if path.is_absolute() or ".." in path.parts or filename in expected:
            raise ValueError(f"invalid checksum path: {filename}")
        expected[filename] = digest
    return expected


def _iter_canonical_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    """Stream JSONL while enforcing canonical bytes and object rows."""

    with path.open("r", encoding="utf-8") as source:
        for line_number, line in enumerate(source, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as error:
                raise ValueError(f"{path}:{line_number}: invalid JSON") from error
            if not isinstance(row, dict):
                raise ValueError(f"{path}:{line_number}: row must be an object")
            if line.rstrip("\n") != canonical_json(row):
                raise ValueError(f"{path}:{line_number}: row is not canonical JSON")
            yield row


def _read_canonical_jsonl(path: Path) -> list[dict[str, Any]]:
    """Materialize canonical JSONL for compact fixture validation."""

    return list(_iter_canonical_jsonl(path))


def _validated_place_identity(
    place: dict[str, Any], index: int
) -> tuple[str, list[str]]:
    """Validate one provider-place row and return its identity ownership.

    Local row checks stay independent from the collection used for global
    referential checks. Compact tests can use normal Python collections while
    full releases persist the returned IDs in SQLite, so release size does not
    change verifier memory use.
    """

    place_fields = {
        "canonical_provider_id",
        "provider",
        "source_provider_ids",
        "source_releases",
        "source_observations",
        "name",
        "longitude",
        "latitude",
        "place_confidence",
        "locality",
        "address",
        "websites",
        "phones",
        "primary_tag_slug",
        "tags",
    }
    if set(place) != place_fields:
        raise ValueError(f"place output row {index} does not match its schema")
    canonical_id = place["canonical_provider_id"]
    if not isinstance(canonical_id, str) or not canonical_id:
        raise ValueError(f"place output row {index} has an invalid canonical ID")
    observations = place["source_observations"]
    if not isinstance(observations, list) or not observations:
        raise ValueError(f"place output row {index} has no source observations")
    observation_ids: list[str] = []
    observation_releases: set[str] = set()
    for observation in observations:
        record = ProviderInput.from_dict(observation)
        observation_ids.append(record.qualified_id)
        observation_releases.add(record.source_release)
    if observation_ids != sorted(observation_ids):
        raise ValueError(f"source observations are not sorted for {canonical_id}")
    if place["source_provider_ids"] != observation_ids:
        raise ValueError(
            f"source provider IDs do not match observations for {canonical_id}"
        )
    if place["source_releases"] != sorted(observation_releases):
        raise ValueError(
            f"source releases do not match observations for {canonical_id}"
        )
    if canonical_id not in observation_ids:
        raise ValueError(f"canonical provider is not an observation for {canonical_id}")
    if place["provider"] != canonical_id.split(":", 1)[0]:
        raise ValueError(f"canonical provider type is inconsistent for {canonical_id}")
    tags = place["tags"]
    if not isinstance(tags, list):
        raise ValueError(f"tags must be an array for {canonical_id}")
    tag_slugs: list[str] = []
    for tag in tags:
        if not isinstance(tag, dict) or set(tag) != {"slug", "sources"}:
            raise ValueError(f"invalid tag evidence for {canonical_id}")
        if not isinstance(tag["slug"], str) or not tag["slug"]:
            raise ValueError(f"invalid tag slug for {canonical_id}")
        if not isinstance(tag["sources"], list) or tag["sources"] != sorted(
            set(tag["sources"])
        ):
            raise ValueError(f"invalid tag sources for {canonical_id}")
        tag_slugs.append(tag["slug"])
    if tag_slugs != sorted(set(tag_slugs)):
        raise ValueError(f"tags are not sorted and unique for {canonical_id}")
    primary_tag_slug = place["primary_tag_slug"]
    if not tag_slugs or not isinstance(primary_tag_slug, str) or not primary_tag_slug:
        raise ValueError(f"place has no provider identity for {canonical_id}")
    if primary_tag_slug not in tag_slugs:
        raise ValueError(f"primary tag is not retained for {canonical_id}")
    return canonical_id, observation_ids


def _validated_alias_identity(
    alias: dict[str, Any], index: int
) -> tuple[str, str]:
    """Validate one provider-alias row and return loser and keeper IDs."""

    if set(alias) != {"dropped_provider_id", "canonical_provider_id", "reason"}:
        raise ValueError(f"alias output row {index} does not match its schema")
    dropped = alias["dropped_provider_id"]
    canonical = alias["canonical_provider_id"]
    if not isinstance(dropped, str) or not isinstance(canonical, str):
        raise ValueError(f"alias output row {index} has invalid IDs")
    if dropped == canonical:
        raise ValueError(f"alias output row {index} has an invalid target")
    return dropped, canonical


def _validate_outputs(
    places: list[dict[str, Any]],
    aliases: list[dict[str, Any]],
    source_inputs: list[ProviderInput],
) -> None:
    """Validate schemas, ordering, identities, and alias referential integrity."""

    canonical_ids: list[str] = []
    observation_owner: dict[str, str] = {}
    for index, place in enumerate(places):
        canonical_id, observation_ids = _validated_place_identity(place, index)
        canonical_ids.append(canonical_id)
        for observation_id in observation_ids:
            if observation_id in observation_owner:
                raise ValueError(f"source observation appears twice: {observation_id}")
            observation_owner[observation_id] = canonical_id

    # Alias validation can cover millions of rows. Keep the sorted list for the
    # deterministic-order invariant and use a set for referential lookups.
    canonical_id_set = set(canonical_ids)
    if canonical_ids != sorted(canonical_id_set):
        raise ValueError("canonical provider IDs are not sorted and unique")

    dropped_ids: list[str] = []
    for index, alias in enumerate(aliases):
        dropped, canonical = _validated_alias_identity(alias, index)
        if canonical not in canonical_id_set:
            raise ValueError(f"alias output row {index} has an invalid target")
        if observation_owner.get(dropped) != canonical:
            raise ValueError(
                f"alias output row {index} does not match observation ownership"
            )
        dropped_ids.append(dropped)
    if dropped_ids != sorted(set(dropped_ids)):
        raise ValueError("dropped provider IDs are not sorted and unique")

    input_ids = {record.qualified_id for record in source_inputs}
    if set(observation_owner) != input_ids:
        raise ValueError("provider output does not preserve every source observation")
    if set(dropped_ids) != input_ids - canonical_id_set:
        raise ValueError("aliases do not cover every non-canonical source observation")


def _validate_output_files(
    *,
    output_root: Path,
    bundled_inputs: dict[str, Path],
    expected_releases: dict[str, str],
) -> dict[str, int]:
    """Validate full release semantics with disk-backed global identity state.

    Provider places contain every source observation, so materializing a global
    release multiplies the raw JSON size several times in Python objects. This
    verifier keeps only one row at a time in memory and uses SQLite primary-key
    constraints plus relational set checks for global uniqueness and coverage.
    The temporary database lives beside the release so large verification work
    follows the operator-selected data volume rather than the system disk.
    """

    output_root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=".provider-output-validation-", dir=output_root.parent
    ) as temporary:
        connection = sqlite3.connect(Path(temporary) / "identities.sqlite3")
        try:
            connection.execute("PRAGMA journal_mode=OFF")
            connection.execute("PRAGMA synchronous=OFF")
            connection.execute("PRAGMA temp_store=FILE")
            connection.execute("PRAGMA cache_size=-262144")
            connection.executescript(
                """
                CREATE TABLE canonical_ids (
                    provider_id TEXT PRIMARY KEY
                ) WITHOUT ROWID;
                CREATE TABLE observations (
                    provider_id TEXT PRIMARY KEY,
                    canonical_provider_id TEXT NOT NULL
                ) WITHOUT ROWID;
                CREATE TABLE aliases (
                    dropped_provider_id TEXT PRIMARY KEY,
                    canonical_provider_id TEXT NOT NULL
                ) WITHOUT ROWID;
                CREATE TABLE source_inputs (
                    provider_id TEXT PRIMARY KEY
                ) WITHOUT ROWID;
                """
            )

            place_count = 0
            prior_canonical_id = ""
            canonical_batch: list[tuple[str]] = []
            observation_batch: list[tuple[str, str]] = []
            for place_count, place in enumerate(
                _iter_canonical_jsonl(output_root / "provider-places.jsonl"),
                start=1,
            ):
                canonical_id, observation_ids = _validated_place_identity(
                    place, place_count - 1
                )
                if canonical_id <= prior_canonical_id:
                    raise ValueError(
                        "canonical provider IDs are not sorted and unique"
                    )
                prior_canonical_id = canonical_id
                canonical_batch.append((canonical_id,))
                observation_batch.extend(
                    (observation_id, canonical_id)
                    for observation_id in observation_ids
                )
                if len(observation_batch) >= 10_000:
                    try:
                        connection.executemany(
                            "INSERT INTO canonical_ids VALUES (?)", canonical_batch
                        )
                        connection.executemany(
                            "INSERT INTO observations VALUES (?, ?)",
                            observation_batch,
                        )
                    except sqlite3.IntegrityError as error:
                        raise ValueError(
                            "provider output repeats a canonical ID or source observation"
                        ) from error
                    canonical_batch.clear()
                    observation_batch.clear()
            try:
                connection.executemany(
                    "INSERT INTO canonical_ids VALUES (?)", canonical_batch
                )
                connection.executemany(
                    "INSERT INTO observations VALUES (?, ?)", observation_batch
                )
            except sqlite3.IntegrityError as error:
                raise ValueError(
                    "provider output repeats a canonical ID or source observation"
                ) from error

            alias_count = 0
            prior_dropped_id = ""
            alias_batch: list[tuple[str, str]] = []
            for alias_count, alias in enumerate(
                _iter_canonical_jsonl(output_root / "provider-aliases.jsonl"),
                start=1,
            ):
                dropped, canonical = _validated_alias_identity(alias, alias_count - 1)
                if dropped <= prior_dropped_id:
                    raise ValueError("dropped provider IDs are not sorted and unique")
                prior_dropped_id = dropped
                alias_batch.append((dropped, canonical))
                if len(alias_batch) >= 10_000:
                    try:
                        connection.executemany(
                            "INSERT INTO aliases VALUES (?, ?)", alias_batch
                        )
                    except sqlite3.IntegrityError as error:
                        raise ValueError(
                            "dropped provider IDs are not sorted and unique"
                        ) from error
                    alias_batch.clear()
            try:
                connection.executemany(
                    "INSERT INTO aliases VALUES (?, ?)", alias_batch
                )
            except sqlite3.IntegrityError as error:
                raise ValueError(
                    "dropped provider IDs are not sorted and unique"
                ) from error

            source_count = 0
            source_batch: list[tuple[str]] = []
            for provider in ("osm", "overture"):
                for record in iter_inputs(
                    bundled_inputs[provider],
                    provider,
                    expected_releases[provider],
                ):
                    source_count += 1
                    source_batch.append((record.qualified_id,))
                    if len(source_batch) >= 10_000:
                        connection.executemany(
                            "INSERT INTO source_inputs VALUES (?)", source_batch
                        )
                        source_batch.clear()
            connection.executemany(
                "INSERT INTO source_inputs VALUES (?)", source_batch
            )
            connection.commit()

            invalid_alias = connection.execute(
                """
                SELECT aliases.dropped_provider_id
                FROM aliases
                LEFT JOIN canonical_ids AS target
                  ON target.provider_id = aliases.canonical_provider_id
                LEFT JOIN canonical_ids AS dropped_canonical
                  ON dropped_canonical.provider_id = aliases.dropped_provider_id
                LEFT JOIN observations
                  ON observations.provider_id = aliases.dropped_provider_id
                WHERE target.provider_id IS NULL
                   OR dropped_canonical.provider_id IS NOT NULL
                   OR observations.provider_id IS NULL
                   OR observations.canonical_provider_id
                      <> aliases.canonical_provider_id
                LIMIT 1
                """
            ).fetchone()
            if invalid_alias is not None:
                raise ValueError(
                    "provider alias does not match canonical observation ownership: "
                    + str(invalid_alias[0])
                )
            missing_observation = connection.execute(
                """
                SELECT source_inputs.provider_id
                FROM source_inputs
                LEFT JOIN observations USING (provider_id)
                WHERE observations.provider_id IS NULL
                LIMIT 1
                """
            ).fetchone()
            extra_observation = connection.execute(
                """
                SELECT observations.provider_id
                FROM observations
                LEFT JOIN source_inputs USING (provider_id)
                WHERE source_inputs.provider_id IS NULL
                LIMIT 1
                """
            ).fetchone()
            if missing_observation is not None or extra_observation is not None:
                raise ValueError(
                    "provider output does not preserve every source observation"
                )
            missing_alias = connection.execute(
                """
                SELECT observations.provider_id
                FROM observations
                LEFT JOIN canonical_ids USING (provider_id)
                LEFT JOIN aliases
                  ON aliases.dropped_provider_id = observations.provider_id
                WHERE canonical_ids.provider_id IS NULL
                  AND aliases.dropped_provider_id IS NULL
                LIMIT 1
                """
            ).fetchone()
            if missing_alias is not None or alias_count != source_count - place_count:
                raise ValueError(
                    "aliases do not cover every non-canonical source observation"
                )
            return {
                "provider-places.jsonl": place_count,
                "provider-aliases.jsonl": alias_count,
            }
        finally:
            connection.close()


def verify_release(
    output_root: Path,
    method_root: Path | None = None,
) -> dict[str, Any]:
    """Verify release integrity, semantics, evidence, and deterministic replay."""

    manifest_path = output_root / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"invalid manifest: {error}") from error
    if manifest.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        raise ValueError("unsupported manifest schema version")
    if manifest.get("method_version") != METHOD_VERSION:
        raise ValueError("manifest method version does not match this checkout")
    if manifest.get("source_contract_version") != SOURCE_CONTRACT_VERSION:
        raise ValueError("manifest source contract does not match this checkout")

    expected_checksums = _read_checksums(output_root)
    actual_files = {
        path.relative_to(output_root).as_posix() for path in _payload_files(output_root)
    }
    if set(expected_checksums) != actual_files:
        raise ValueError("checksum inventory does not match the release payload")
    for filename, expected in expected_checksums.items():
        if sha256_file(output_root / filename) != expected:
            raise ValueError(f"checksum mismatch for {filename}")

    spec_path = output_root / "evidence" / "release-spec.json"
    spec = load_release_spec(spec_path)
    if manifest.get("source_spec") != spec.as_dict():
        raise ValueError("manifest source spec does not match bundled evidence")
    if manifest.get("build_mode") != spec.mode:
        raise ValueError("manifest build mode does not match release spec")
    if manifest.get("release_id") != spec.release_id:
        raise ValueError("manifest release ID does not match release spec")

    bundled_inputs = {
        "osm": output_root / "inputs" / "osm.jsonl",
        "overture": output_root / "inputs" / "overture.jsonl",
    }
    spec.verify_files(bundled_inputs, output_root / "evidence" / "files")
    config_root = output_root / "method-config"
    require_release_config(config_root)
    input_counts = {
        provider: sum(
            1
            for _ in iter_inputs(
                bundled_inputs[provider],
                provider,
                spec.sources[provider].release_id,
            )
        )
        for provider in ("osm", "overture")
    }
    expected_inputs = {
        provider: {
            "path": f"inputs/{provider}.jsonl",
            "records": input_counts[provider],
            "sha256": spec.sources[provider].canonical_sha256,
            "release_id": spec.sources[provider].release_id,
        }
        for provider in ("osm", "overture")
    }
    if manifest.get("inputs") != expected_inputs:
        raise ValueError("manifest input inventory does not match bundled sources")
    expected_configuration = {
        filename: {
            "path": f"method-config/{filename}",
            "sha256": sha256_file(config_root / filename),
        }
        for filename in BUILD_CONFIG_FILES
    }
    if manifest.get("configuration") != expected_configuration:
        raise ValueError(
            "manifest configuration inventory does not match bundled files"
        )
    expected_unknown_values = {
        filename: {
            "path": f"review/{filename}",
            "sha256": sha256_file(output_root / "review" / filename),
        }
        for filename in UNKNOWN_VALUE_FILES
    }
    if manifest.get("unknown_values") != expected_unknown_values:
        raise ValueError("manifest unknown-value inventory does not match files")
    expected_evidence = [
        {
            "role": item.role,
            "path": f"evidence/files/{item.path.as_posix()}",
            "sha256": item.sha256,
        }
        for item in spec.evidence
    ]
    if manifest.get("evidence") != expected_evidence:
        raise ValueError("manifest evidence inventory does not match release spec")

    if spec.mode == "fixture":
        output_counts = _validate_output_files(
            output_root=output_root,
            bundled_inputs=bundled_inputs,
            expected_releases={
                provider: spec.sources[provider].release_id
                for provider in ("osm", "overture")
            },
        )
    else:
        output_counts = {
            filename: sum(1 for _ in _iter_canonical_jsonl(output_root / filename))
            for filename in OUTPUT_FILES
        }
    output_hashes: dict[str, str] = {}
    for filename in OUTPUT_FILES:
        metadata = manifest.get("outputs", {}).get(filename)
        if not isinstance(metadata, dict):
            raise ValueError(f"missing output metadata for {filename}")
        actual_hash = sha256_file(output_root / filename)
        if metadata.get("sha256") != actual_hash:
            raise ValueError(f"manifest hash mismatch for {filename}")
        if metadata.get("records") != output_counts[filename]:
            raise ValueError(f"manifest record count mismatch for {filename}")
        output_hashes[filename] = actual_hash
    if set(manifest.get("outputs", {})) != set(OUTPUT_FILES):
        raise ValueError("manifest output inventory is incomplete")
    if provider_state_digest(output_hashes) != manifest.get("provider_state_sha256"):
        raise ValueError("provider state digest mismatch")
    if spec.mode == "publication":
        if method_root is None:
            raise ValueError("publication verification requires the method checkout")
        current_identity = method_identity(method_root, fixture=False)
        manifest_method = manifest.get("method")
        if not isinstance(manifest_method, dict):
            raise ValueError("manifest method identity is missing")
        for field in ("git_commit", "git_tag", "repository", "git_tree_clean"):
            if current_identity[field] != manifest_method.get(field):
                raise ValueError(f"method checkout does not match release {field}")
        archive = manifest_method.get("source_archive")
        if not isinstance(archive, dict) or set(archive) != {"path", "sha256"}:
            raise ValueError("manifest method archive identity is missing")
        if archive.get("path") != "method/source.tar.gz":
            raise ValueError("manifest method archive path is invalid")
        archive_path = output_root / "method" / "source.tar.gz"
        if archive.get("sha256") != sha256_file(archive_path):
            raise ValueError("manifest method archive hash does not match")
        with tempfile.TemporaryDirectory() as temporary:
            replay_archive = Path(temporary) / "source.tar.gz"
            if write_method_archive(method_root, replay_archive) != archive["sha256"]:
                raise ValueError("method source archive does not match the release")
    elif manifest.get("method", {}).get("git_commit") != "UNCOMMITTED-FIXTURE":
        raise ValueError("fixture release has an invalid method identity")

    with tempfile.TemporaryDirectory(
        prefix=".provider-release-replay-", dir=output_root.parent
    ) as temporary:
        replay_root = Path(temporary)
        from .authoritative import build_authoritative_outputs

        replay_outputs = build_authoritative_outputs(
            overture_path=bundled_inputs["overture"],
            osm_path=bundled_inputs["osm"],
            expected_releases={
                provider: spec.sources[provider].release_id
                for provider in ("osm", "overture")
            },
            config_root=config_root,
            output_root=replay_root,
        )["outputs"]
        for filename in OUTPUT_FILES:
            if replay_outputs[filename] != manifest["outputs"][filename]:
                label = "place" if filename == "provider-places.jsonl" else "alias"
                raise ValueError(f"provider {label} replay does not match the release")
    return manifest
