"""Load strict release-scoped classification and alias alterations."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .canonical import canonical_json

TAG_ROW_FIELDS = frozenset(
    {"provider_id", "place_confidence", "primary_tag_slug", "tags"}
)
TAG_FIELDS = frozenset({"slug", "sources"})
ALIAS_FIELDS = frozenset({"dropped_provider_id", "canonical_provider_id", "reason"})
ALLOWED_PROVIDER_PREFIXES = ("osm:", "overture:")
TAG_SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:_[a-z0-9]+)*$")
ALLOWED_TAG_SOURCES = frozenset(
    {
        "osm:category",
        "osm:cuisine",
        "overture:basic",
        "overture:category",
        "overture:category_alt",
        "overture:hierarchy",
        "overture:name_recovery",
    }
)


def _canonical_string(value: Any, field_name: str) -> str:
    """Return one non-empty string without whitespace coercion."""

    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{field_name} must be a canonical non-empty string")
    return value


def _provider_id(value: Any, field_name: str) -> str:
    """Return one provider-qualified identifier from a declared source."""

    identifier = _canonical_string(value, field_name)
    if not identifier.startswith(ALLOWED_PROVIDER_PREFIXES):
        raise ValueError(f"{field_name} must start with osm: or overture:")
    return identifier


def _confidence(value: Any, field_name: str) -> float:
    """Return one finite confidence value inside the closed unit interval."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a number")
    confidence = float(value)
    if not math.isfinite(confidence) or not 0 <= confidence <= 1:
        raise ValueError(f"{field_name} must be between zero and one")
    return confidence


def _iter_rows(path: Path) -> Iterator[tuple[int, dict[str, Any]]]:
    """Stream canonical object rows from one immutable JSONL alteration file."""

    with path.open("r", encoding="utf-8") as source:
        for line_number, line in enumerate(source, start=1):
            if not line.strip():
                continue
            try:
                decoded = json.loads(line)
            except json.JSONDecodeError as error:
                raise ValueError(f"{path}:{line_number}: invalid JSON") from error
            if not isinstance(decoded, dict):
                raise ValueError(f"{path}:{line_number}: row must be an object")
            if line.rstrip("\n") != canonical_json(decoded):
                raise ValueError(f"{path}:{line_number}: row is not canonical JSON")
            yield line_number, decoded


@dataclass(frozen=True)
class ProviderTagAlteration:
    """Complete provider-derived classification state for one source record."""

    provider_id: str
    place_confidence: float
    primary_tag_slug: str | None
    tags: tuple[tuple[str, tuple[str, ...]], ...]


@dataclass(frozen=True)
class ProviderAliasAlteration:
    """One provider identifier removed in favor of a canonical provider row."""

    dropped_provider_id: str
    canonical_provider_id: str
    reason: str


def iter_tag_alterations(path: Path) -> Iterator[ProviderTagAlteration]:
    """Stream one complete deterministic provider classification ledger."""

    prior_provider_id = ""
    for line_number, raw in _iter_rows(path):
        unknown = sorted(set(raw) - TAG_ROW_FIELDS)
        if unknown:
            raise ValueError(
                f"{path}:{line_number}: unknown tag alteration fields: "
                + ", ".join(unknown)
            )
        provider_id = _provider_id(raw.get("provider_id"), "provider_id")
        if provider_id == prior_provider_id:
            raise ValueError(
                f"{path}:{line_number}: duplicate provider_id {provider_id}"
            )
        if prior_provider_id and provider_id <= prior_provider_id:
            raise ValueError(
                f"{path}:{line_number}: tag alterations must be sorted by provider_id"
            )
        prior_provider_id = provider_id
        raw_tags = raw.get("tags")
        if not isinstance(raw_tags, list):
            raise ValueError(f"{path}:{line_number}: tags must be a list")
        tags = []
        seen_slugs = set()
        for index, raw_tag in enumerate(raw_tags):
            if not isinstance(raw_tag, dict) or set(raw_tag) != TAG_FIELDS:
                raise ValueError(
                    f"{path}:{line_number}: tags[{index}] must contain slug and sources"
                )
            slug = _canonical_string(raw_tag["slug"], f"tags[{index}].slug")
            if TAG_SLUG_PATTERN.fullmatch(slug) is None:
                raise ValueError(
                    f"{path}:{line_number}: tag slug is not canonical: {slug}"
                )
            if slug in seen_slugs:
                raise ValueError(f"{path}:{line_number}: duplicate tag slug {slug}")
            seen_slugs.add(slug)
            sources_raw = raw_tag["sources"]
            if not isinstance(sources_raw, list):
                raise ValueError(f"{path}:{line_number}: tag sources must be a list")
            sources = tuple(
                _canonical_string(source, f"tags[{index}].sources")
                for source in sources_raw
            )
            if not sources or tuple(sorted(set(sources))) != sources:
                raise ValueError(
                    f"{path}:{line_number}: tag sources must be sorted and unique"
                )
            unsupported_sources = sorted(set(sources) - ALLOWED_TAG_SOURCES)
            if unsupported_sources:
                raise ValueError(
                    f"{path}:{line_number}: unsupported provider tag sources: "
                    + ", ".join(unsupported_sources)
                )
            tags.append(
                (
                    slug,
                    sources,
                )
            )
        if tuple(sorted(tag[0] for tag in tags)) != tuple(tag[0] for tag in tags):
            raise ValueError(f"{path}:{line_number}: tags must be sorted by slug")
        primary_raw = raw.get("primary_tag_slug")
        primary_tag_slug = (
            None
            if primary_raw is None
            else _canonical_string(primary_raw, "primary_tag_slug")
        )
        if (
            primary_tag_slug is not None
            and TAG_SLUG_PATTERN.fullmatch(primary_tag_slug) is None
        ):
            raise ValueError(f"{path}:{line_number}: primary_tag_slug is not canonical")
        if primary_tag_slug is not None and primary_tag_slug not in seen_slugs:
            raise ValueError(
                f"{path}:{line_number}: primary_tag_slug must be present in tags"
            )
        yield ProviderTagAlteration(
            provider_id=provider_id,
            place_confidence=_confidence(
                raw.get("place_confidence"), "place_confidence"
            ),
            primary_tag_slug=primary_tag_slug,
            tags=tuple(tags),
        )


def load_tag_alterations(path: Path) -> dict[str, ProviderTagAlteration]:
    """Load one compact classification ledger for fixture-scale operations."""

    return {item.provider_id: item for item in iter_tag_alterations(path)}


def iter_alias_alterations(path: Path) -> Iterator[ProviderAliasAlteration]:
    """Stream a deterministic provider alias ledger with unique loser IDs."""

    prior_key = ""
    for line_number, raw in _iter_rows(path):
        if set(raw) != ALIAS_FIELDS:
            raise ValueError(
                f"{path}:{line_number}: alias rows must contain "
                "dropped_provider_id, canonical_provider_id, and reason"
            )
        dropped = _provider_id(raw["dropped_provider_id"], "dropped_provider_id")
        canonical = _provider_id(raw["canonical_provider_id"], "canonical_provider_id")
        if dropped == canonical:
            raise ValueError(f"{path}:{line_number}: alias cannot target itself")
        if dropped == prior_key:
            raise ValueError(f"{path}:{line_number}: duplicate alias loser {dropped}")
        if prior_key and dropped <= prior_key:
            raise ValueError(f"{path}:{line_number}: aliases must be sorted by loser")
        prior_key = dropped
        yield ProviderAliasAlteration(
            dropped_provider_id=dropped,
            canonical_provider_id=canonical,
            reason=_canonical_string(raw["reason"], "reason"),
        )


def load_alias_alterations(path: Path) -> tuple[ProviderAliasAlteration, ...]:
    """Load one compact alias ledger for fixture-scale operations."""

    return tuple(iter_alias_alterations(path))
