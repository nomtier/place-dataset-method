"""Prepare local classification and alias intermediates for a dataset build."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

from . import METHOD_VERSION
from .canonical import canonical_json, sha256_file, write_jsonl
from .classification import ProviderClassifier
from .config import METHOD_CONFIG_FILES, MethodConfig
from .pipeline import iter_inputs
from .progress import reporter, source_record_total
from .spatial_workspace import SpatialAliasWorkspace
from .unknown_values import UnknownValueWorkspace

PREPARATION_MANIFEST_SCHEMA_VERSION = 3


def _preparation_input_state(
    *,
    template_config_root: Path,
) -> dict[str, Any]:
    """Hash every reusable rule used by deterministic preparation.

    Provider identities are rebuilt from the current pinned sources and method
    rules. Historical alias ledgers are deliberately excluded because they
    would make a method-only release depend on unpublished per-record state.
    """

    return {
        "method_version": METHOD_VERSION,
        "method_config_sha256": {
            filename: sha256_file(template_config_root / filename)
            for filename in METHOD_CONFIG_FILES
        }
    }


def verify_prepared_release_config(
    *,
    overture_path: Path,
    osm_path: Path,
    template_config_root: Path,
    output_root: Path,
) -> dict[str, Any]:
    """Verify prepared intermediates against current inputs and method rules."""

    manifest_path = output_root / "preparation-manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"cannot read preparation manifest: {error}") from error
    if not isinstance(manifest, dict):
        raise ValueError("preparation manifest must be a JSON object")
    if manifest.get("schema_version") != PREPARATION_MANIFEST_SCHEMA_VERSION:
        raise ValueError("preparation manifest has an unsupported schema version")

    expected_inputs = {
        "overture": {
            "filename": overture_path.name,
            "records": manifest.get("inputs", {}).get("overture", {}).get("records"),
            "sha256": sha256_file(overture_path),
        },
        "osm": {
            "filename": osm_path.name,
            "records": manifest.get("inputs", {}).get("osm", {}).get("records"),
            "sha256": sha256_file(osm_path),
        },
    }
    if manifest.get("inputs") != expected_inputs:
        raise ValueError("prepared intermediates do not match provider inputs")
    if manifest.get("preparation_inputs") != _preparation_input_state(
        template_config_root=template_config_root,
    ):
        raise ValueError("prepared intermediates do not match method inputs")

    generated_hashes = MethodConfig.load(output_root, load_alterations=False).hashes()
    if manifest.get("config_sha256") != generated_hashes:
        raise ValueError("prepared configuration differs from its inventory")
    for key in ("summary", "occurrences"):
        metadata = manifest.get("unknown_values", {}).get(key, {})
        path = output_root / str(metadata.get("path") or "")
        if not path.is_file() or sha256_file(path) != metadata.get("sha256"):
            raise ValueError(f"prepared unknown-value {key} differs from manifest")
    return manifest


def prepare_release_config(
    *,
    overture_path: Path,
    osm_path: Path,
    template_config_root: Path,
    output_root: Path,
) -> dict[str, Any]:
    """Generate exact local classification, alias, and unknown-value state.

    The reusable method configuration works across provider releases. Exact
    tag and alias ledgers are local bounded-build intermediates. Unknown source
    values never stop acquisition; every affected provider ID is retained for
    deterministic replay after a mapping review.
    """

    preparation_inputs = _preparation_input_state(
        template_config_root=template_config_root,
    )
    config = MethodConfig.load(template_config_root)
    if config.dedup.get("release_alteration_mode") != "inferred":
        raise ValueError("preparation requires an inferred template config")
    if config.tag_alterations or config.alias_alterations:
        raise ValueError("preparation requires empty template ledgers")

    output_root.mkdir(parents=True, exist_ok=False)
    try:
        for filename in METHOD_CONFIG_FILES:
            if filename != "dedup-policy.json":
                shutil.copyfile(
                    template_config_root / filename,
                    output_root / filename,
                )
        authoritative_policy = config.dedup | {
            "release_alteration_mode": "authoritative"
        }
        (output_root / "dedup-policy.json").write_text(
            json.dumps(
                authoritative_policy,
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )

        counts = {"osm": 0, "overture": 0}
        progress = reporter()
        progress.begin_phase(
            "Classify provider records",
            1,
            4,
            total=source_record_total(osm_path, overture_path),
            unit="records",
        )
        tag_path = output_root / "provider-tag-alterations.jsonl"
        with (
            UnknownValueWorkspace(output_root.parent) as unknown_values,
            SpatialAliasWorkspace(output_root.parent, config.dedup) as workspace,
            tag_path.open("w", encoding="utf-8", newline="\n") as tag_output,
        ):
            classifier = ProviderClassifier(config, unknown_sink=unknown_values.add)
            for provider, path in (("osm", osm_path), ("overture", overture_path)):
                for record in iter_inputs(path, provider):
                    place = classifier.classify(record)
                    tag_output.write(
                        canonical_json(
                            {
                                "provider_id": place.provider_id,
                                "place_confidence": place.place_confidence,
                                "primary_tag_slug": place.primary_tag_slug,
                                "tags": [
                                    place.tags[slug].as_dict()
                                    for slug in sorted(place.tags)
                                ],
                            }
                        )
                        + "\n"
                    )
                    workspace.add(place)
                    counts[provider] += 1
                    processed = counts["osm"] + counts["overture"]
                    if processed % 10_000 == 0:
                        progress.update(processed)

            progress.update(sum(counts.values()), force=True)

            alias_count = workspace.plan()
            progress.begin_phase(
                "Write preparation artifacts",
                4,
                4,
                unit="artifacts",
            )
            write_jsonl(output_root / "provider-aliases.jsonl", workspace.aliases())
            unknown_metadata = unknown_values.write(output_root)

        generated_config = MethodConfig.load(output_root, load_alterations=False)
        manifest = {
            "schema_version": PREPARATION_MANIFEST_SCHEMA_VERSION,
            "preparation_inputs": preparation_inputs,
            "inputs": {
                "overture": {
                    "filename": overture_path.name,
                    "records": counts["overture"],
                    "sha256": sha256_file(overture_path),
                },
                "osm": {
                    "filename": osm_path.name,
                    "records": counts["osm"],
                    "sha256": sha256_file(osm_path),
                },
            },
            "local_intermediates": {
                "provider_tag_alterations": sum(counts.values()),
                "provider_aliases": alias_count,
            },
            "unknown_values": unknown_metadata,
            "config_sha256": generated_config.hashes(),
        }
        partial = output_root / "preparation-manifest.json.partial"
        partial.write_text(canonical_json(manifest) + "\n", encoding="utf-8")
        os.replace(partial, output_root / "preparation-manifest.json")
        return manifest
    except Exception:
        shutil.rmtree(output_root, ignore_errors=True)
        raise
