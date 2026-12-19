"""Build and verify a method-only publication package."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

from . import METHOD_VERSION, SOURCE_CONTRACT_VERSION
from .canonical import canonical_json, sha256_file
from .config import METHOD_CONFIG_FILES, MethodConfig
from .pipeline import method_identity, write_method_archive
from .release_spec import ReleaseSpec

PACKAGE_SCHEMA_VERSION = 1
EXCLUDED_PAYLOADS = (
    "canonical provider inputs",
    "generated provider datasets",
    "generated provider aliases",
    "per-record classification intermediates",
)


def _payload_files(root: Path) -> list[Path]:
    """Return method-package files except the checksum inventory."""

    return sorted(
        path
        for path in root.rglob("*")
        if path.is_file() and path.name != "checksums.sha256"
    )


def _write_checksums(root: Path) -> None:
    """Write a complete deterministic package checksum inventory."""

    (root / "checksums.sha256").write_text(
        "".join(
            f"{sha256_file(path)}  {path.relative_to(root).as_posix()}\n"
            for path in _payload_files(root)
        ),
        encoding="ascii",
    )


def build_method_package(
    *,
    overture_path: Path,
    osm_path: Path,
    config_root: Path,
    release_spec: ReleaseSpec,
    evidence_root: Path,
    method_root: Path,
    output_root: Path,
    fixture: bool = False,
) -> dict[str, Any]:
    """Package method materials without canonical inputs or generated data."""

    expected_mode = "fixture" if fixture else "publication"
    if release_spec.mode != expected_mode:
        raise ValueError(
            f"release spec mode is {release_spec.mode}; expected {expected_mode}"
        )
    release_spec.verify_files(
        {"osm": osm_path, "overture": overture_path}, evidence_root
    )
    reusable_config = MethodConfig.load(config_root, load_alterations=False)
    if reusable_config.dedup.get("release_alteration_mode") != "inferred":
        raise ValueError("method package requires reusable inferred configuration")
    identity = method_identity(method_root, fixture)
    output_root.mkdir(parents=True, exist_ok=False)
    try:
        config_output = output_root / "config"
        evidence_output = output_root / "evidence"
        config_output.mkdir()
        evidence_output.mkdir()
        for filename in METHOD_CONFIG_FILES:
            shutil.copyfile(config_root / filename, config_output / filename)
        for item in release_spec.evidence:
            destination = evidence_output / item.path
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(evidence_root / item.path, destination)
        (output_root / "release-spec.json").write_text(
            canonical_json(release_spec.as_dict()) + "\n",
            encoding="utf-8",
        )
        archive_path = output_root / "method/source.tar.gz"
        identity["source_archive"] = {
            "path": "method/source.tar.gz",
            "sha256": write_method_archive(method_root, archive_path)
            if not fixture
            else "",
        }
        if fixture:
            archive_path.parent.mkdir(parents=True, exist_ok=True)
            archive_path.write_bytes(b"fixture method archive\n")
            identity["source_archive"]["sha256"] = sha256_file(archive_path)
        manifest = {
            "schema_version": PACKAGE_SCHEMA_VERSION,
            "package_kind": "provider-dataset-method",
            "method_version": METHOD_VERSION,
            "source_contract_version": SOURCE_CONTRACT_VERSION,
            "release_id": release_spec.release_id,
            "method": identity,
            "source_spec": release_spec.as_dict(),
            "configuration": {
                filename: {
                    "path": f"config/{filename}",
                    "sha256": sha256_file(config_output / filename),
                }
                for filename in METHOD_CONFIG_FILES
            },
            "evidence": [
                {
                    "role": item.role,
                    "path": f"evidence/{item.path.as_posix()}",
                    "sha256": item.sha256,
                }
                for item in release_spec.evidence
            ],
            "excluded_payloads": list(EXCLUDED_PAYLOADS),
        }
        (output_root / "manifest.json").write_text(
            canonical_json(manifest) + "\n", encoding="utf-8"
        )
        _write_checksums(output_root)
        return manifest
    except Exception:
        shutil.rmtree(output_root, ignore_errors=True)
        raise


def verify_method_package(output_root: Path) -> dict[str, Any]:
    """Verify package integrity, semantics, and the data-exclusion boundary.

    The checksum inventory detects accidental byte changes. The semantic checks
    below independently bind those bytes to the manifest so rewriting only the
    inventory cannot make altered configuration, evidence, or source archives
    appear valid. Authenticity still comes from publishing this package from a
    trusted immutable Git tag or release URL; a self-contained archive cannot
    prove its own publisher identity.
    """

    manifest = json.loads((output_root / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("schema_version") != PACKAGE_SCHEMA_VERSION:
        raise ValueError("unsupported method package schema")
    if manifest.get("package_kind") != "provider-dataset-method":
        raise ValueError("invalid method package kind")
    if manifest.get("method_version") != METHOD_VERSION:
        raise ValueError("method package version does not match this verifier")
    if manifest.get("source_contract_version") != SOURCE_CONTRACT_VERSION:
        raise ValueError("method package source contract does not match this verifier")
    expected: dict[str, str] = {}
    for line in (
        (output_root / "checksums.sha256").read_text(encoding="ascii").splitlines()
    ):
        digest, filename = line.split("  ", 1)
        path = Path(filename)
        if path.is_absolute() or ".." in path.parts or filename in expected:
            raise ValueError(f"invalid method package checksum path: {filename}")
        expected[filename] = digest
    actual = {
        path.relative_to(output_root).as_posix() for path in _payload_files(output_root)
    }
    if set(expected) != actual:
        raise ValueError("method package checksum inventory is incomplete")
    for filename, digest in expected.items():
        if sha256_file(output_root / filename) != digest:
            raise ValueError(f"method package checksum mismatch: {filename}")

    release_spec_raw = json.loads(
        (output_root / "release-spec.json").read_text(encoding="utf-8")
    )
    release_spec = ReleaseSpec.from_dict(release_spec_raw)
    if release_spec.as_dict() != manifest.get("source_spec"):
        raise ValueError("method package release spec differs from manifest")
    if release_spec.release_id != manifest.get("release_id"):
        raise ValueError("method package release ID differs from release spec")

    config_root = output_root / "config"
    reusable_config = MethodConfig.load(config_root, load_alterations=False)
    if reusable_config.dedup.get("release_alteration_mode") != "inferred":
        raise ValueError("method package contains non-reusable configuration")
    expected_configuration = {
        filename: {
            "path": f"config/{filename}",
            "sha256": sha256_file(config_root / filename),
        }
        for filename in METHOD_CONFIG_FILES
    }
    if manifest.get("configuration") != expected_configuration:
        raise ValueError("method package configuration differs from manifest")

    expected_evidence = [
        {
            "role": item.role,
            "path": f"evidence/{item.path.as_posix()}",
            "sha256": item.sha256,
        }
        for item in release_spec.evidence
    ]
    if manifest.get("evidence") != expected_evidence:
        raise ValueError("method package evidence differs from release spec")
    for item in release_spec.evidence:
        evidence_path = output_root / "evidence" / item.path
        if not evidence_path.is_file() or sha256_file(evidence_path) != item.sha256:
            raise ValueError(f"method package evidence mismatch: {item.path}")

    method = manifest.get("method")
    if not isinstance(method, dict):
        raise ValueError("method package method identity must be an object")
    archive = method.get("source_archive")
    if not isinstance(archive, dict) or archive.get("path") != "method/source.tar.gz":
        raise ValueError("method package source archive identity is invalid")
    archive_path = output_root / "method/source.tar.gz"
    if archive.get("sha256") != sha256_file(archive_path):
        raise ValueError("method package source archive differs from manifest")
    fixture = method.get("git_commit") == "UNCOMMITTED-FIXTURE"
    if fixture:
        if method.get("git_tree_clean") is not False:
            raise ValueError("fixture method package must record a dirty tree marker")
    elif not (
        method.get("git_tree_clean") is True
        and isinstance(method.get("git_commit"), str)
        and re.fullmatch(r"[0-9a-f]{40}", method["git_commit"]) is not None
        and isinstance(method.get("git_tag"), str)
        and method["git_tag"]
        and isinstance(method.get("repository"), str)
        and method["repository"].startswith(("https://", "ssh://", "git@"))
    ):
        raise ValueError("publication method package has an invalid Git identity")
    expected_mode = "fixture" if fixture else "publication"
    if release_spec.mode != expected_mode:
        raise ValueError(
            f"method package release mode is {release_spec.mode}; "
            f"expected {expected_mode} for its Git identity"
        )

    if manifest.get("excluded_payloads") != list(EXCLUDED_PAYLOADS):
        raise ValueError("method package exclusion boundary differs from the contract")
    forbidden = {
        "inputs",
        "provider-places.jsonl",
        "provider-aliases.jsonl",
        "provider-tag-alterations.jsonl",
    }
    if any(path.name in forbidden for path in output_root.rglob("*")):
        raise ValueError("method package contains a generated data payload")
    return manifest
