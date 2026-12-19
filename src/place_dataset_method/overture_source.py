"""Convert pinned Overture Places GeoParquet into canonical observations."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .geographic_scope import GeographicScope, inside_scope
from .model import ProviderInput
from .progress import reporter
from .source_adapter import (
    CanonicalInputSorter,
    ensure_source_outputs_available,
    publish_source_manifest,
    source_files,
)
from .text_normalization import canonical_source_text

OVERTURE_ADAPTER_VERSION = "overture-geoparquet-v2"
MEMORY_LIMIT_PATTERN = re.compile(r"^[1-9][0-9]*(?:KB|MB|GB|TB)$", re.IGNORECASE)


def _text(value: Any) -> str:
    """Return a trimmed scalar string suitable for the strict source contract."""

    if value is None:
        return ""
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return canonical_source_text(str(value))


def _mapping(value: Any) -> dict[str, Any]:
    """Return a nested DuckDB struct as a normal mapping."""

    return value if isinstance(value, dict) else {}


def _duckdb_config(output_path: Path) -> dict[str, str]:
    """Resolve bounded DuckDB resources for one source scan.

    The method defaults to a 2 GB buffer budget and two workers. Larger machines
    may set `PLACE_DATASET_DUCKDB_MEMORY_LIMIT`,
    `PLACE_DATASET_DUCKDB_THREADS`, and `PLACE_DATASET_DUCKDB_TEMP_DIRECTORY`.
    These settings affect execution resources, not canonical output.
    """

    memory_limit = os.environ.get("PLACE_DATASET_DUCKDB_MEMORY_LIMIT", "2GB")
    if not MEMORY_LIMIT_PATTERN.fullmatch(memory_limit):
        raise ValueError("PLACE_DATASET_DUCKDB_MEMORY_LIMIT must be like 2GB")
    try:
        threads = int(os.environ.get("PLACE_DATASET_DUCKDB_THREADS", "2"))
    except ValueError as error:
        raise ValueError("PLACE_DATASET_DUCKDB_THREADS must be an integer") from error
    if not 1 <= threads <= 64:
        raise ValueError("PLACE_DATASET_DUCKDB_THREADS must be between 1 and 64")
    temp_directory = Path(
        os.environ.get(
            "PLACE_DATASET_DUCKDB_TEMP_DIRECTORY",
            str(output_path.parent / ".duckdb-tmp"),
        )
    ).resolve()
    temp_directory.mkdir(parents=True, exist_ok=True)
    return {
        "memory_limit": memory_limit.upper(),
        "threads": str(threads),
        "temp_directory": str(temp_directory),
    }


def _sequence(value: Any) -> list[Any]:
    """Return a nested DuckDB list while treating null as empty."""

    return list(value) if isinstance(value, (list, tuple)) else []


def _ordered_unique(values: Iterable[Any]) -> list[str]:
    """Return non-empty strings once in source order."""

    result: list[str] = []
    seen: set[str] = set()
    for raw in values:
        value = _text(raw)
        if value and value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _names(
    value: Any,
) -> tuple[str, str, list[str], dict[str, str], list[dict[str, str]]]:
    """Project Overture primary, common, and rule names without losing metadata."""

    names = _mapping(value)
    primary = _text(names.get("primary"))
    localized = {
        _text(language): _text(name)
        for language, name in sorted(_mapping(names.get("common")).items())
        if _text(language) and _text(name)
    }
    records = [
        {"value": name, "language": language, "kind": "common"}
        for language, name in localized.items()
    ]
    for raw_rule in _sequence(names.get("rules")):
        rule = _mapping(raw_rule)
        name = _text(rule.get("value"))
        if not name:
            continue
        record = {"value": name}
        language = _text(rule.get("language"))
        kind = _text(rule.get("variant"))
        if language:
            record["language"] = language
        if kind:
            record["kind"] = kind
        records.append(record)
    records.sort(
        key=lambda item: (
            item["value"],
            item.get("language", ""),
            item.get("kind", ""),
        )
    )
    alternates = sorted(
        {record["value"] for record in records if record["value"] != primary}
    )
    matching_languages = sorted(
        language for language, name in localized.items() if name == primary
    )
    primary_language = matching_languages[0] if len(matching_languages) == 1 else ""
    return primary, primary_language, alternates, localized, records


def _address(value: Any) -> dict[str, str]:
    """Project one Overture address into the provider address contract."""

    raw = _mapping(value)
    address = {
        "street": _text(raw.get("freeform")),
        "city": _text(raw.get("locality")),
        "region": _text(raw.get("region")),
        "postal_code": _text(raw.get("postcode")),
        "country_code": _text(raw.get("country")),
    }
    clean = {key: value for key, value in address.items() if value}
    formatted = ", ".join(clean.values())
    if formatted:
        clean["formatted"] = formatted
    return clean


def _source_records(value: Any) -> list[dict[str, Any]]:
    """Retain the documented Overture source provenance fields."""

    records: list[dict[str, Any]] = []
    for raw_value in _sequence(value):
        raw = _mapping(raw_value)
        dataset = _text(raw.get("dataset"))
        record_id = _text(raw.get("record_id"))
        if not dataset or not record_id:
            continue
        record: dict[str, Any] = {
            "dataset": dataset,
            "record_id": record_id,
            "provider": "overture",
        }
        for source_key, output_key in (
            ("update_time", "update_time"),
            ("license", "license"),
            ("property", "property"),
        ):
            item = _text(raw.get(source_key))
            if item:
                record[output_key] = item
        confidence = raw.get("confidence")
        if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
            record["confidence"] = float(confidence)
        records.append(record)
    records.sort(
        key=lambda item: (
            item["dataset"],
            item["record_id"],
            item.get("property", ""),
        )
    )
    return records


def _identity(value: Any) -> dict[str, str]:
    """Project an Overture brand into the shared identity contract."""

    raw = _mapping(value)
    names = _mapping(raw.get("names"))
    identity = {
        "name": _text(names.get("primary")),
        "wikidata": _text(raw.get("wikidata")),
    }
    return {key: value for key, value in identity.items() if value}


def _socials(value: Any) -> list[dict[str, str]]:
    """Normalize Overture social URLs into typed source records."""

    records = []
    for raw in _sequence(value):
        if isinstance(raw, dict):
            social = _mapping(raw)
            item = _text(social.get("value") or social.get("url"))
            kind = _text(social.get("kind") or "url")
        else:
            item = _text(raw)
            kind = "url"
        if item:
            records.append({"kind": kind, "value": item})
    return sorted(records, key=lambda item: (item["kind"], item["value"]))


def overture_record(
    raw: dict[str, Any],
    *,
    source_release: str,
    fallback_category: str = "",
) -> ProviderInput:
    """Convert one selected Overture row into the strict provider contract.

    ``fallback_category`` applies only when Overture supplied no taxonomy. The
    canonical ``categories`` field carries that public method decision while
    ``provider_facts.taxonomy`` retains the unchanged source-native values.
    """

    (
        primary_name,
        primary_language,
        alternate_names,
        localized_names,
        name_records,
    ) = _names(raw.get("names"))
    taxonomy = _mapping(raw.get("taxonomy"))
    primary_category = _text(taxonomy.get("primary"))
    alternate_categories = _ordered_unique(
        _sequence(taxonomy.get("alternates") or taxonomy.get("alternate"))
    )
    category_hierarchy = _ordered_unique(_sequence(taxonomy.get("hierarchy")))
    categories = _ordered_unique(
        [primary_category or _text(fallback_category), *alternate_categories]
    )
    addresses = [
        address
        for address in (_address(value) for value in _sequence(raw.get("addresses")))
        if address
    ]
    websites = _ordered_unique(_sequence(raw.get("websites")))
    phones = _ordered_unique(_sequence(raw.get("phones")))
    emails = _ordered_unique(_sequence(raw.get("emails")))
    facts: dict[str, Any] = {
        "schema_version": 1,
        "names": {
            "primary": primary_name,
            "primary_language": primary_language,
            "alternate": alternate_names,
            "localized": localized_names,
            "records": name_records,
        },
        "taxonomy": {
            "primary": primary_category,
            "alternate": alternate_categories,
            "hierarchy": category_hierarchy,
        },
    }
    feature_version = raw.get("version")
    if (
        isinstance(feature_version, int)
        and not isinstance(feature_version, bool)
        and feature_version >= 0
    ):
        facts["feature_version"] = feature_version
    basic_category = _text(raw.get("basic_category"))
    if basic_category:
        facts["basic_category"] = basic_category
    if websites:
        facts["websites"] = websites
    socials = _socials(raw.get("socials"))
    if socials:
        facts["socials"] = socials
    if emails:
        facts["emails"] = emails
    if phones:
        facts["phones"] = phones
    brand = _identity(raw.get("brand"))
    if brand:
        facts["brand"] = brand
    if addresses:
        facts["addresses"] = addresses
    sources = _source_records(raw.get("sources"))
    if sources:
        facts["sources"] = sources
    operating_status = _text(raw.get("operating_status"))
    if operating_status:
        facts["operating_status"] = operating_status
    confidence = raw.get("confidence")
    if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
        facts["confidence"] = float(confidence)

    primary_address = addresses[0] if addresses else {}
    record: dict[str, Any] = {
        "provider": "overture",
        "provider_id": _text(raw.get("id")),
        "source_release": source_release,
        "name": primary_name,
        "longitude": float(raw["longitude"]),
        "latitude": float(raw["latitude"]),
        "categories": categories,
        "locality": primary_address.get("city", ""),
        "address": primary_address,
        "websites": websites,
        "phones": phones,
        "provider_facts": facts,
    }
    if confidence is not None:
        record["confidence"] = confidence
    return ProviderInput.from_dict(record)


def _is_selected(
    raw: dict[str, Any],
    *,
    food_root: str,
    excluded_statuses: frozenset[str],
    food_name: re.Pattern[str],
) -> tuple[bool, str]:
    """Apply the shared Overture food and operating-status selection policy."""

    status = _text(raw.get("operating_status"))
    if status in excluded_statuses:
        return False, "closed"
    name, _, _, _, _ = _names(raw.get("names"))
    if not name:
        return False, "missing_name"
    taxonomy = _mapping(raw.get("taxonomy"))
    hierarchy = _ordered_unique(_sequence(taxonomy.get("hierarchy")))
    if hierarchy and hierarchy[0] == food_root:
        return True, "taxonomy"
    if not _text(taxonomy.get("primary")) and food_name.search(name.casefold()):
        return True, "name_recovery"
    return False, "non_food"


def adapt_overture(
    *,
    source_path: Path,
    source_uri: str,
    source_release: str,
    selection_path: Path,
    output_path: Path,
    bbox: tuple[float, float, float, float] | None = None,
    geographic_scope: GeographicScope | None = None,
    chunk_size: int = 50_000,
    fetch_size: int = 10_000,
) -> dict[str, Any]:
    """Stream pinned Places GeoParquet shards into canonical observations."""

    try:
        import duckdb
    except ImportError as error:
        raise ValueError(
            "Overture adaptation requires `pip install .[source-adapters]`"
        ) from error
    if fetch_size < 1:
        raise ValueError("DuckDB fetch size must be positive")
    ensure_source_outputs_available(output_path)
    raw_sources = source_files(source_path, suffixes=(".parquet",))
    selection = json.loads(selection_path.read_text(encoding="utf-8"))
    if selection.get("schema_version") != 1:
        raise ValueError("source-selection.json must use schema_version 1")
    policy = selection.get("overture")
    if not isinstance(policy, dict):
        raise ValueError("source-selection.json must contain an overture policy")
    excluded_statuses = frozenset(
        _text(value) for value in policy.get("excluded_operating_statuses", [])
    )
    food_root = _text(policy.get("food_taxonomy_root"))
    name_pattern = _text(policy.get("uncategorized_food_name_pattern"))
    fallback_category = _text(policy.get("uncategorized_food_fallback_category"))
    if (
        not food_root
        or not name_pattern
        or not fallback_category
        or policy.get("require_name") is not True
    ):
        raise ValueError(
            "Overture source selection must declare its food root, name recovery "
            "pattern, fallback category, and required name policy"
        )
    # The policy lists whole food terms. Bound the complete alternation so
    # short entries such as ``pho`` cannot admit unrelated names such as
    # ``iPhone Repair`` through a substring match.
    food_name = re.compile(
        rf"(?<!\w)(?:{name_pattern})(?!\w)",
        re.IGNORECASE,
    )

    sorter = CanonicalInputSorter(output_path, "overture", chunk_size=chunk_size)
    stats = {
        "rows": 0,
        "emitted": 0,
        "selected_taxonomy": 0,
        "selected_name_recovery": 0,
        "skipped_bbox": 0,
        "skipped_closed": 0,
        "skipped_missing_name": 0,
        "skipped_non_food": 0,
    }
    progress = reporter()
    progress.begin_phase("Scan Overture source", 1, 2, unit="source rows")
    columns = (
        "id, names, taxonomy, basic_category, confidence, operating_status, "
        "addresses, websites, socials, emails, phones, brand, sources, version, "
        "bbox.xmin AS longitude, bbox.ymin AS latitude"
    )
    connection = duckdb.connect(":memory:", config=_duckdb_config(output_path))
    try:
        for source in raw_sources:
            cursor = connection.execute(
                f"SELECT {columns} FROM read_parquet(?)",
                [str(source)],
            )
            names = [description[0] for description in cursor.description]
            while rows := cursor.fetchmany(fetch_size):
                for row in rows:
                    raw = dict(zip(names, row))
                    stats["rows"] += 1
                    try:
                        longitude = float(raw["longitude"])
                        latitude = float(raw["latitude"])
                    except (TypeError, ValueError):
                        stats["skipped_bbox"] += 1
                        continue
                    if not inside_scope(longitude, latitude, bbox, geographic_scope):
                        stats["skipped_bbox"] += 1
                        continue
                    selected, reason = _is_selected(
                        raw,
                        food_root=food_root,
                        excluded_statuses=excluded_statuses,
                        food_name=food_name,
                    )
                    if not selected:
                        stats[f"skipped_{reason}"] += 1
                        continue
                    raw["longitude"] = longitude
                    raw["latitude"] = latitude
                    sorter.add(
                        overture_record(
                            raw,
                            source_release=source_release,
                            fallback_category=(
                                fallback_category if reason == "name_recovery" else ""
                            ),
                        )
                    )
                    stats[f"selected_{reason}"] += 1
                    stats["emitted"] += 1
                progress.update(stats["rows"])
        progress.update(stats["rows"], force=True)
        progress.begin_phase(
            "Sort canonical Overture records",
            2,
            2,
            total=stats["emitted"],
            unit="records",
        )
        record_count, output_sha256 = sorter.finish(
            lambda count: progress.update(count, force=True)
        )
    except Exception:
        sorter.cleanup()
        output_path.unlink(missing_ok=True)
        raise
    finally:
        connection.close()
    return publish_source_manifest(
        provider="overture",
        adapter=OVERTURE_ADAPTER_VERSION,
        source_path=source_path,
        source_paths=raw_sources,
        source_uri=source_uri,
        source_release=source_release,
        selection_path=selection_path,
        output_path=output_path,
        output_sha256=output_sha256,
        record_count=record_count,
        bbox=bbox,
        geographic_scope=geographic_scope,
        stats=stats,
    )
