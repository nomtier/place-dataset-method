"""Convert pinned OpenStreetMap files into canonical provider observations."""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .canonical import canonical_json, sha256_file
from .geographic_scope import GeographicScope, inside_scope
from .model import ProviderInput
from .progress import reporter
from .source_adapter import (
    CanonicalInputSorter,
    adapter_runtime,
    ensure_source_outputs_available,
    publish_source_manifest,
    source_files,
    source_inventory,
    source_selection_identity,
)
from .text_normalization import canonical_source_text

OSM_ADAPTER_VERSION = "osm-pbf-v6"
OSM_REFERENCE_SCHEMA_VERSION = 1
OSM_REFERENCE_ALGORITHM = "osm-food-reference-complete-v1"


@contextmanager
def _ordered_osm_source(
    osmium: Any,
    source_path: Path,
    scratch_root: Path,
) -> Iterator[Path]:
    """Yield one libosmium-ordered source suitable for area assembly.

    Planet and regional PBF extracts follow OSM's type-and-ID ordering and can
    stream directly. Overpass XML can contain valid but unordered ways because
    union-query branches are concatenated. Area assembly requires ordered IDs,
    so XML inputs are sorted into an ephemeral PBF without changing the pinned
    source bytes or the source manifest identity.
    """

    if source_path.suffix.casefold() != ".osm":
        yield source_path
        return

    with tempfile.TemporaryDirectory(
        prefix="place-dataset-osm-order-", dir=scratch_root
    ) as temporary:
        ordered_path = Path(temporary) / f"{source_path.stem}.osm.pbf"
        reader = osmium.MergeInputReader()
        reader.add_file(str(source_path))
        with osmium.SimpleWriter(ordered_path) as writer:
            reader.apply(writer)
        yield ordered_path


def _clean_tags(raw: Any) -> dict[str, str]:
    """Copy valid OSM tags while the callback-owned object is still alive."""

    result: dict[str, str] = {}
    for key, value in raw:
        clean_key = canonical_source_text(str(key))
        clean_value = canonical_source_text(str(value))
        if clean_key and clean_value:
            result[clean_key] = clean_value
    return dict(sorted(result.items()))


def _split_values(*values: str) -> list[str]:
    """Return sorted unique semicolon-delimited source values."""

    return sorted(
        {item.strip() for value in values for item in value.split(";") if item.strip()}
    )


def _taxonomy_values(value: str) -> list[str]:
    """Return ordered unique values from an OSM taxonomy field.

    OSM structural keys are intended to contain one value. Real snapshots also
    contain semicolon- and comma-delimited values. Parsing those values keeps a
    valid food identity from being lost because another mapper supplied a
    compound field.
    """

    values: list[str] = []
    seen: set[str] = set()
    for item in re.split(r"[;,]", value):
        clean = item.strip()
        if clean and clean not in seen:
            seen.add(clean)
            values.append(clean)
    return values


def _selected_taxonomy(
    tags: dict[str, str],
    eligible_amenities: frozenset[str],
    eligible_shops: frozenset[str],
) -> tuple[str, list[str]]:
    """Select only food taxonomy values admitted by the source policy.

    A food shop can also provide a non-food amenity such as ``post_office``.
    That unrelated amenity must not become the observation's primary food
    taxonomy. Eligible amenities retain key precedence, followed by eligible
    shops. Remaining admitted structural values are preserved as alternates.
    """

    selected = [
        value
        for value in _taxonomy_values(tags.get("amenity", ""))
        if value in eligible_amenities
    ]
    selected.extend(
        value
        for value in _taxonomy_values(tags.get("shop", ""))
        if value in eligible_shops
    )
    if not selected:
        return "", []
    primary = selected[0]
    return primary, sorted({value for value in selected[1:] if value != primary})


def _osm_policy(selection_path: Path) -> tuple[frozenset[str], frozenset[str], bool]:
    """Load the shared OSM selection policy used by extraction and adaptation.

    Both stages use one parser so a reference extract cannot omit an object
    that canonical adaptation would have accepted from the raw source.
    """

    try:
        selection = json.loads(selection_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"cannot read OSM source selection: {selection_path}") from error
    if not isinstance(selection, dict) or selection.get("schema_version") != 1:
        raise ValueError("source-selection.json must use schema_version 1")
    policy = selection.get("osm")
    if not isinstance(policy, dict):
        raise ValueError("source-selection.json must contain an osm policy")
    amenities = frozenset(policy.get("eligible_amenity_values", []))
    shops = frozenset(policy.get("eligible_shop_values", []))
    require_name = policy.get("require_name") is True
    if not amenities or not shops or not require_name:
        raise ValueError(
            "OSM source selection must declare food values and require names"
        )
    return amenities, shops, require_name


def _reference_manifest_path(output_path: Path) -> Path:
    """Return the sidecar that makes a filtered OSM source safely reusable."""

    return output_path.with_name(output_path.name + ".manifest.json")


def _verify_reference_manifest(
    *,
    source_path: Path,
    selection_path: Path,
    output_path: Path,
    source_identity: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Verify a compact OSM extract against its raw source and policy.

    The compact PBF is an optimization only. Its sidecar proves that it was
    selected from the exact raw bytes and policy used by canonical adaptation.
    """

    manifest_path = _reference_manifest_path(output_path)
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"cannot read OSM reference manifest: {manifest_path}") from error
    raw_sources = source_files(source_path, suffixes=(".osm", ".pbf"))
    if len(raw_sources) != 1:
        raise ValueError("OSM reference extraction requires exactly one source file")
    expected_source = source_identity or source_inventory(source_path, raw_sources)
    expected_selection = source_selection_identity(selection_path, "osm")
    output = manifest.get("output")
    if (
        manifest.get("schema_version") != OSM_REFERENCE_SCHEMA_VERSION
        or manifest.get("algorithm") != OSM_REFERENCE_ALGORITHM
        or manifest.get("runtime") != adapter_runtime("osm")
        or manifest.get("source") != expected_source
        or manifest.get("selection") != expected_selection
        or not isinstance(output, dict)
        or output.get("filename") != output_path.name
        or output.get("bytes") != output_path.stat().st_size
        or output.get("sha256") != sha256_file(output_path)
    ):
        raise ValueError("OSM reference extract differs from its declared inputs")
    selected = manifest.get("selected_objects")
    if isinstance(selected, bool) or not isinstance(selected, int) or selected < 0:
        raise ValueError("OSM reference manifest has an invalid selected-object count")
    return manifest, expected_source


def extract_osm_reference(
    *,
    source_path: Path,
    selection_path: Path,
    output_path: Path,
) -> dict[str, Any]:
    """Create or verify a reference-complete food-place OSM subset.

    Selection happens before location caching and area construction. Selected
    ways and relations retain every referenced object needed to reconstruct
    geometry, while unrelated planet nodes never enter the later location
    index. Existing output is reused only after complete hash verification.
    """

    try:
        import osmium
    except ImportError as error:
        raise ValueError(
            "OSM extraction requires `pip install .[source-adapters]`"
        ) from error
    raw_sources = source_files(source_path, suffixes=(".osm", ".pbf"))
    if len(raw_sources) != 1:
        raise ValueError("OSM reference extraction requires exactly one source file")
    if output_path.suffix.casefold() != ".pbf":
        raise ValueError("OSM reference output must use a .pbf filename")
    manifest_path = _reference_manifest_path(output_path)
    progress = reporter()
    progress.begin_phase("Verify raw OSM source", 1, 3, unit="source files")
    source_identity = source_inventory(source_path, raw_sources)
    progress.update(len(raw_sources), force=True)
    if output_path.exists() or manifest_path.exists():
        if not output_path.is_file() or not manifest_path.is_file():
            raise ValueError("OSM reference extract and manifest must both exist")
        return _verify_reference_manifest(
            source_path=source_path,
            selection_path=selection_path,
            output_path=output_path,
            source_identity=source_identity,
        )[0]

    amenities, shops, _ = _osm_policy(selection_path)
    progress.begin_phase(
        "Select food-place OSM objects", 2, 3, unit="selected objects"
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    partial_output = output_path.with_name(f".{output_path.stem}.partial.osm.pbf")
    partial_output.unlink(missing_ok=True)
    selected = 0
    try:
        with (
            _ordered_osm_source(
                osmium, raw_sources[0], output_path.parent
            ) as ordered,
            osmium.BackReferenceWriter(
                partial_output,
                ref_src=ordered,
                remove_tags=True,
                relation_depth=1,
            ) as writer,
        ):
            processor = osmium.FileProcessor(ordered).with_filter(
                osmium.filter.KeyFilter("amenity", "shop")
            )
            for entity in processor:
                tags = _clean_tags(entity.tags)
                primary, _ = _selected_taxonomy(tags, amenities, shops)
                if not primary:
                    continue
                writer.add(entity)
                selected += 1
                if selected % 10_000 == 0:
                    progress.update(selected)
            progress.update(selected, force=True)
            progress.begin_phase(
                "Complete referenced OSM geometry",
                3,
                3,
                total=selected,
                unit="selected objects",
            )
        os.replace(partial_output, output_path)
        manifest = {
            "schema_version": OSM_REFERENCE_SCHEMA_VERSION,
            "algorithm": OSM_REFERENCE_ALGORITHM,
            "runtime": adapter_runtime("osm"),
            "source": source_identity,
            "selection": source_selection_identity(selection_path, "osm"),
            "selected_objects": selected,
            "output": {
                "filename": output_path.name,
                "bytes": output_path.stat().st_size,
                "sha256": sha256_file(output_path),
            },
        }
        partial_manifest = manifest_path.with_name(manifest_path.name + ".partial")
        partial_manifest.write_text(canonical_json(manifest) + "\n", encoding="utf-8")
        os.replace(partial_manifest, manifest_path)
        return manifest
    except Exception:
        partial_output.unlink(missing_ok=True)
        manifest_path.with_name(manifest_path.name + ".partial").unlink(missing_ok=True)
        raise


def _first_name(tags: dict[str, str]) -> str:
    """Select the stable display name used by the provider classifier."""

    for key in ("name", "official_name", "short_name", "loc_name"):
        if tags.get(key):
            return tags[key]
    localized = sorted(
        value for key, value in tags.items() if key.startswith("name:") and value
    )
    return localized[0] if localized else ""


def _localized_names(tags: dict[str, str], primary_name: str) -> dict[str, str]:
    """Normalize OSM localized-name suffixes without interpreting languages.

    OSM keys are free-form and occasionally contain whitespace after `name:`.
    Trimming that suffix retains the asserted source value. Conflicting values
    for the same normalized suffix fail rather than depending on tag order.
    """

    localized: dict[str, str] = {}
    for key, value in sorted(tags.items()):
        if not key.startswith("name:") or value == primary_name:
            continue
        locale = key.removeprefix("name:").strip()
        if not locale:
            continue
        existing = localized.get(locale)
        if existing is not None and existing != value:
            raise ValueError(f"conflicting localized OSM name for {locale}")
        localized[locale] = value
    return localized


def _address(tags: dict[str, str]) -> dict[str, str]:
    """Project common OSM address tags into the provider address contract."""

    street = " ".join(
        part
        for part in (tags.get("addr:housenumber", ""), tags.get("addr:street", ""))
        if part
    )
    address = {
        "street": street,
        "city": tags.get("addr:city", ""),
        "neighborhood": tags.get("addr:neighbourhood", ""),
        "region": tags.get("addr:state", ""),
        "postal_code": tags.get("addr:postcode", ""),
        "country_code": tags.get("addr:country", ""),
    }
    clean = {key: value for key, value in address.items() if value}
    formatted = ", ".join(
        value
        for value in (
            clean.get("street", ""),
            clean.get("city", ""),
            clean.get("region", ""),
            clean.get("postal_code", ""),
            clean.get("country_code", ""),
        )
        if value
    )
    if formatted:
        clean["formatted"] = formatted
    return clean


def _identity(tags: dict[str, str], prefix: str) -> dict[str, str]:
    """Project one OSM brand or operator identity without empty fields."""

    values = {
        "name": tags.get(prefix, ""),
        "wikidata": tags.get(f"{prefix}:wikidata", ""),
        "wikipedia": tags.get(f"{prefix}:wikipedia", ""),
    }
    return {key: value for key, value in values.items() if value}


def _prefixed_map(tags: dict[str, str], prefix: str) -> dict[str, str]:
    """Copy one family of OSM namespaced facts with canonical key ordering."""

    marker = prefix + ":"
    return {
        key[len(marker) :]: value
        for key, value in sorted(tags.items())
        if key.startswith(marker) and key != marker
    }


def _provider_facts(
    tags: dict[str, str],
    *,
    provider_id: str,
    primary_taxonomy: str,
    alternate_taxonomy: list[str],
    version: str,
    timestamp: str,
) -> dict[str, Any]:
    """Build normalized source-native facts retained through deduplication."""

    name = _first_name(tags)
    alternate = _split_values(
        tags.get("alt_name", ""),
        tags.get("official_name", ""),
        tags.get("short_name", ""),
        tags.get("loc_name", ""),
    )
    alternate = [value for value in alternate if value != name]
    localized = _localized_names(tags, name)
    primary_languages = sorted(
        key.removeprefix("name:").strip()
        for key, value in tags.items()
        if key.startswith("name:")
        and key.removeprefix("name:").strip()
        and value == name
    )
    websites = _split_values(tags.get("website", ""), tags.get("contact:website", ""))
    phones = _split_values(tags.get("phone", ""), tags.get("contact:phone", ""))
    emails = _split_values(tags.get("email", ""), tags.get("contact:email", ""))
    address = _address(tags)
    sources: dict[str, Any] = {
        "dataset": "openstreetmap",
        "record_id": provider_id,
        "license": "ODbL-1.0",
        "provider": "osm",
    }
    if version:
        sources["version"] = version
    if timestamp:
        sources["update_time"] = timestamp

    facts: dict[str, Any] = {
        "schema_version": 1,
        "names": {
            "primary": name,
            "primary_language": (
                primary_languages[0] if len(primary_languages) == 1 else ""
            ),
            "alternate": alternate,
            "localized": dict(sorted(localized.items())),
        },
        "sources": [sources],
    }
    if version.isdigit():
        facts["feature_version"] = int(version)
    cuisines = _split_values(tags.get("cuisine", ""))
    taxonomy_alternates = sorted(
        {
            *alternate_taxonomy,
            *(value for value in cuisines if value != primary_taxonomy),
        }
    )
    if primary_taxonomy or cuisines:
        facts["taxonomy"] = {
            "primary": primary_taxonomy,
            "alternate": taxonomy_alternates,
            "hierarchy": ["food_and_drink", primary_taxonomy]
            if primary_taxonomy
            else ["food_and_drink"],
        }
    if primary_taxonomy:
        facts["basic_category"] = primary_taxonomy
    if websites:
        facts["websites"] = websites
    if phones:
        facts["phones"] = phones
    if emails:
        facts["emails"] = emails
    socials = []
    for kind in ("facebook", "instagram", "twitter", "youtube", "tiktok"):
        value = tags.get(f"contact:{kind}", "")
        if value:
            socials.append({"kind": kind, "value": value})
    if socials:
        facts["socials"] = socials
    brand = _identity(tags, "brand")
    if brand:
        facts["brand"] = brand
    operator = _identity(tags, "operator")
    if operator:
        facts["operator"] = operator
    if address:
        facts["addresses"] = [address]
    if tags.get("opening_hours"):
        facts["opening_hours"] = tags["opening_hours"]
    if tags.get("opening_hours:url"):
        facts["opening_hours_url"] = tags["opening_hours:url"]
    if cuisines:
        facts["cuisines"] = cuisines
    for field, prefix in (
        ("dietary_options", "diet"),
        ("payment_methods", "payment"),
    ):
        values = _prefixed_map(tags, prefix)
        if values:
            facts[field] = values
    accessibility = {
        key: tags[key]
        for key in ("wheelchair", "wheelchair:description")
        if tags.get(key)
    }
    if accessibility:
        facts["accessibility"] = accessibility
    service_options = {
        key: tags[key]
        for key in ("delivery", "drive_through", "takeaway")
        if tags.get(key)
    }
    if service_options:
        facts["service_options"] = service_options
    amenities = {
        key: tags[key]
        for key in ("internet_access", "outdoor_seating", "smoking")
        if tags.get(key)
    }
    if amenities:
        facts["amenities"] = amenities
    indoor = {key: tags[key] for key in ("indoor", "level") if tags.get(key)}
    if indoor:
        facts["indoor"] = indoor
    return facts


def osm_record(
    *,
    entity_type: str,
    entity_id: int,
    tags: dict[str, str],
    longitude: float,
    latitude: float,
    source_release: str,
    primary_taxonomy: str,
    alternate_taxonomy: list[str],
    version: str = "",
    timestamp: str = "",
) -> ProviderInput:
    """Convert one policy-selected OSM entity into the provider contract.

    ``primary_taxonomy`` and ``alternate_taxonomy`` come from the same source
    selection policy that admitted the entity. This prevents unrelated OSM
    keys from changing the normalized food identity after selection.
    """

    provider_id = f"{entity_type}/{entity_id}"
    address = _address(tags)
    websites = _split_values(tags.get("website", ""), tags.get("contact:website", ""))
    phones = _split_values(tags.get("phone", ""), tags.get("contact:phone", ""))
    return ProviderInput.from_dict(
        {
            "provider": "osm",
            "provider_id": provider_id,
            "source_release": source_release,
            "name": _first_name(tags),
            "longitude": longitude,
            "latitude": latitude,
            "osm_tags": tags,
            "locality": address.get("city", ""),
            "address": address,
            "websites": websites,
            "phones": phones,
            "provider_facts": _provider_facts(
                tags,
                provider_id=provider_id,
                primary_taxonomy=primary_taxonomy,
                alternate_taxonomy=alternate_taxonomy,
                version=version,
                timestamp=timestamp,
            ),
        }
    )


def _center(locations: Iterable[Any]) -> tuple[float, float] | None:
    """Return the minimal-arc bounding center for non-point OSM features.

    A normal numeric longitude range treats ``-179.9`` and ``179.9`` as almost
    360 degrees apart. OSM ways and relations are local features, so spans over
    180 degrees are unwrapped through positive longitude before taking their
    center. The result is normalized back to ``[-180, 180]``.
    """

    coordinates = [
        (float(node.lon), float(node.lat))
        for node in locations
        if node.location.valid()
    ]
    if not coordinates:
        return None
    longitudes, latitudes = zip(*coordinates)
    if max(longitudes) - min(longitudes) <= 180:
        longitude = (min(longitudes) + max(longitudes)) / 2
    else:
        unwrapped = tuple(value + 360 if value < 0 else value for value in longitudes)
        longitude = (min(unwrapped) + max(unwrapped)) / 2
        if longitude > 180:
            longitude -= 360
    return longitude, (min(latitudes) + max(latitudes)) / 2


def adapt_osm(
    *,
    source_path: Path,
    source_uri: str,
    source_release: str,
    selection_path: Path,
    output_path: Path,
    bbox: tuple[float, float, float, float] | None = None,
    geographic_scope: GeographicScope | None = None,
    reference_source_path: Path | None = None,
    location_index: str = "flex_mem",
    chunk_size: int = 50_000,
) -> dict[str, Any]:
    """Stream pinned OSM files and publish independent canonical observations.

    A file may be a planet or regional extract. A directory may contain
    overlapping same-snapshot extracts: byte-identical canonical observations
    collapse once, while conflicting versions of one provider ID fail.
    """

    try:
        import osmium
    except ImportError as error:
        raise ValueError(
            "OSM adaptation requires `pip install .[source-adapters]`"
        ) from error
    ensure_source_outputs_available(output_path)
    raw_sources = source_files(source_path, suffixes=(".osm", ".pbf"))
    amenities, shops, require_name = _osm_policy(selection_path)
    source_identity = None
    processing_sources = raw_sources
    if reference_source_path is not None:
        if len(raw_sources) != 1:
            raise ValueError(
                "an OSM reference source requires exactly one raw source"
            )
        _, source_identity = _verify_reference_manifest(
            source_path=source_path,
            selection_path=selection_path,
            output_path=reference_source_path,
        )
        processing_sources = (reference_source_path,)

    sorter = CanonicalInputSorter(
        output_path,
        "osm",
        chunk_size=chunk_size,
        collapse_identical_ids=True,
    )
    stats = {
        "eligible": 0,
        "emitted": 0,
        "skipped_bbox": 0,
        "skipped_geometry": 0,
        "skipped_missing_name": 0,
    }
    progress = reporter()
    progress.begin_phase("Scan OSM source", 1, 2, unit="selected records")

    def emit(
        entity: Any,
        entity_type: str,
        coordinates: tuple[float, float] | None,
    ) -> None:
        """Validate and copy one natively prefiltered OSM object."""

        tags = _clean_tags(entity.tags)
        primary_taxonomy, alternate_taxonomy = _selected_taxonomy(
            tags, amenities, shops
        )
        if not primary_taxonomy:
            return
        stats["eligible"] += 1
        if require_name and not _first_name(tags):
            stats["skipped_missing_name"] += 1
            return
        if coordinates is None:
            stats["skipped_geometry"] += 1
            return
        longitude, latitude = coordinates
        if not inside_scope(longitude, latitude, bbox, geographic_scope):
            stats["skipped_bbox"] += 1
            return
        provider_id = (
            f"relation/{int(entity.orig_id())}"
            if entity_type == "relation"
            else f"{entity_type}/{int(entity.id)}"
        )
        try:
            record = osm_record(
                entity_type=entity_type,
                entity_id=int(entity.orig_id())
                if entity_type == "relation"
                else int(entity.id),
                tags=tags,
                longitude=longitude,
                latitude=latitude,
                source_release=source_release,
                primary_taxonomy=primary_taxonomy,
                alternate_taxonomy=alternate_taxonomy,
                version=str(entity.version) if entity.version else "",
                timestamp=str(entity.timestamp) if entity.timestamp else "",
            )
        except ValueError as error:
            raise ValueError(
                f"invalid OSM provider record {provider_id}: {error}"
            ) from error
        sorter.add(record)
        stats["emitted"] += 1
        if stats["emitted"] % 10_000 == 0:
            progress.update(stats["emitted"])

    try:
        for raw_source in processing_sources:
            with _ordered_osm_source(
                osmium, raw_source, output_path.parent
            ) as processor_source:
                # KeyFilter runs in libosmium before Python iteration. The
                # location and area handlers still see the complete source,
                # but unrelated nodes do not cross the Python callback boundary.
                key_filter = osmium.filter.KeyFilter("amenity", "shop")
                processor = (
                    osmium.FileProcessor(processor_source)
                    .with_locations(location_index)
                    .with_areas(key_filter)
                    .with_filter(key_filter)
                )
                for entity in processor:
                    entity_kind = entity.type_str()
                    if entity_kind == "n":
                        coordinates = None
                        if entity.location.valid():
                            coordinates = (
                                float(entity.location.lon),
                                float(entity.location.lat),
                            )
                        emit(entity, "node", coordinates)
                    elif entity_kind == "w":
                        emit(entity, "way", _center(entity.nodes))
                    elif entity_kind == "a" and not entity.from_way():
                        nodes = (node for ring in entity.outer_rings() for node in ring)
                        emit(entity, "relation", _center(nodes))
        progress.update(stats["emitted"], force=True)
        progress.begin_phase(
            "Sort canonical OSM records",
            2,
            2,
            total=stats["emitted"],
            unit="records",
        )
        record_count, output_sha256 = sorter.finish(
            lambda count: progress.update(count, force=True)
        )
        stats["collapsed_overlap_records"] = stats["emitted"] - record_count
    except Exception:
        sorter.cleanup()
        output_path.unlink(missing_ok=True)
        raise
    return publish_source_manifest(
        provider="osm",
        adapter=OSM_ADAPTER_VERSION,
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
        source_identity=source_identity,
    )
