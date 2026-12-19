"""Load and validate the public provider transformation configuration."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .alterations import (
    ProviderAliasAlteration,
    ProviderTagAlteration,
    load_alias_alterations,
    load_tag_alterations,
)
from .canonical import sha256_file

METHOD_CONFIG_FILES = (
    "confidence-policy.json",
    "dedup-policy.json",
    "osm-tag-map.json",
    "overture-food-taxonomy.json",
    "source-selection.json",
)

LOCAL_LEDGER_FILES = (
    "provider-aliases.jsonl",
    "provider-tag-alterations.jsonl",
)


def _load_json(path: Path) -> Any:
    """Read one required JSON configuration file."""

    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"cannot load configuration {path}: {error}") from error


@dataclass(frozen=True)
class MethodConfig:
    """Public rules used to classify and deduplicate provider observations."""

    root: Path
    confidence: dict[str, Any]
    dedup: dict[str, Any]
    osm: dict[str, Any]
    overture_taxonomy: dict[str, Any]
    source_selection: dict[str, Any]
    tag_alterations: dict[str, ProviderTagAlteration]
    alias_alterations: tuple[ProviderAliasAlteration, ...]

    @classmethod
    def load(
        cls,
        root: Path,
        *,
        load_alterations: bool = True,
    ) -> MethodConfig:
        """Load public method rules and optional local build ledgers.

        ``overture-food-taxonomy.json`` contains only Overture's public source
        hierarchy. ``osm-tag-map.json`` maps reviewed OSM values into that
        vocabulary and defines source-native handling for its open ``cuisine``
        key. Neither file contains application discovery relationships.
        Local ledgers are generated build intermediates and are never part of
        a published method package.
        """

        missing = [name for name in METHOD_CONFIG_FILES if not (root / name).is_file()]
        if missing:
            raise ValueError(f"missing configuration files: {', '.join(missing)}")

        confidence = _load_json(root / "confidence-policy.json")
        dedup = _load_json(root / "dedup-policy.json")
        osm = _load_json(root / "osm-tag-map.json")
        overture_taxonomy = _load_json(root / "overture-food-taxonomy.json")
        source_selection = _load_json(root / "source-selection.json")
        tag_alterations = (
            load_tag_alterations(root / "provider-tag-alterations.jsonl")
            if load_alterations
            else {}
        )
        alias_alterations = (
            load_alias_alterations(root / "provider-aliases.jsonl")
            if load_alterations
            else ()
        )
        for name, value in (
            ("confidence-policy.json", confidence),
            ("dedup-policy.json", dedup),
            ("osm-tag-map.json", osm),
            ("overture-food-taxonomy.json", overture_taxonomy),
            ("source-selection.json", source_selection),
        ):
            if not isinstance(value, dict) or value.get("schema_version") != 1:
                raise ValueError(f"{name} must use schema_version 1")
        if not isinstance(overture_taxonomy.get("categories"), dict):
            raise ValueError("overture-food-taxonomy.json must contain categories")
        overture_selection = source_selection.get("overture")
        fallback_category = (
            overture_selection.get("uncategorized_food_fallback_category")
            if isinstance(overture_selection, dict)
            else None
        )
        if fallback_category not in overture_taxonomy["categories"]:
            raise ValueError(
                "source-selection.json name-recovery fallback must reference "
                "the pinned Overture taxonomy"
            )
        source = overture_taxonomy.get("source")
        if not isinstance(source, dict) or not all(
            isinstance(source.get(field), str) and source[field]
            for field in ("repository", "commit", "path", "sha256")
        ):
            raise ValueError("overture-food-taxonomy.json must pin its upstream source")

        return cls(
            root=root,
            confidence=confidence,
            dedup=dedup,
            osm=osm,
            overture_taxonomy=overture_taxonomy,
            source_selection=source_selection,
            tag_alterations=tag_alterations,
            alias_alterations=alias_alterations,
        )

    def hashes(self) -> dict[str, str]:
        """Return the immutable checksum inventory for release manifests."""

        return {name: sha256_file(self.root / name) for name in METHOD_CONFIG_FILES}


def require_release_config(root: Path) -> None:
    """Require local build ledgers without treating them as publishable files."""

    missing = [name for name in LOCAL_LEDGER_FILES if not (root / name).is_file()]
    if missing:
        raise ValueError(f"missing release files: {', '.join(missing)}")
