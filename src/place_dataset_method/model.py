"""Strict provider input and canonical provider output contracts."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

ALLOWED_PROVIDERS = frozenset({"osm", "overture"})
PROVIDER_FACT_FIELDS = frozenset(
    {
        "schema_version",
        "feature_version",
        "names",
        "taxonomy",
        "basic_category",
        "websites",
        "socials",
        "emails",
        "phones",
        "brand",
        "addresses",
        "sources",
        "operating_status",
        "confidence",
        "opening_hours",
        "opening_hours_url",
        "cuisines",
        "dietary_options",
        "accessibility",
        "service_options",
        "amenities",
        "payment_methods",
        "operator",
        "indoor",
    }
)
NAME_FACT_FIELDS = frozenset(
    {"primary", "primary_language", "alternate", "localized", "records"}
)
NAME_RECORD_FIELDS = frozenset({"value", "language", "kind"})
IDENTITY_FACT_FIELDS = frozenset({"name", "wikidata", "wikipedia"})
SOCIAL_FACT_FIELDS = frozenset({"kind", "value"})
ADDRESS_FACT_FIELDS = frozenset(
    {
        "street",
        "city",
        "neighborhood",
        "region",
        "postal_code",
        "country_code",
        "formatted",
    }
)
SOURCE_RECORD_FIELDS = frozenset(
    {
        "dataset",
        "record_id",
        "version",
        "update_time",
        "license",
        "provider",
        "resource",
        "property",
        "confidence",
    }
)
PROVIDER_INPUT_FIELDS = frozenset(
    {
        "provider",
        "provider_id",
        "source_release",
        "name",
        "longitude",
        "latitude",
        "confidence",
        "categories",
        "osm_tags",
        "locality",
        "address",
        "websites",
        "phones",
        "provider_facts",
    }
)


def _without_nul(value: str, field_name: str) -> str:
    """Reject strings that source adapters must normalize before validation."""

    if "\x00" in value:
        raise ValueError(f"{field_name} must not contain NUL")
    return value


def _required_string(raw: dict[str, Any], field_name: str) -> str:
    """Return one required, non-empty string without coercing its type."""

    value = raw.get(field_name)
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return _without_nul(value, field_name)


def _optional_string(raw: dict[str, Any], field_name: str) -> str:
    """Return one optional string while rejecting non-string values."""

    value = raw.get(field_name, "")
    if not isinstance(value, str) or value != value.strip():
        raise ValueError(f"{field_name} must be a canonical string")
    return _without_nul(value, field_name)


def _number(raw: dict[str, Any], field_name: str) -> float:
    """Return one finite JSON number without accepting booleans or strings."""

    value = raw.get(field_name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{field_name} must be finite")
    return number


def _ordered_string_list(value: Any, field_name: str) -> tuple[str, ...]:
    """Validate one canonical string array in provider-defined order."""

    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{field_name} must be a list of strings")
    if any(not item or item != item.strip() for item in value):
        raise ValueError(f"{field_name} must contain canonical non-empty strings")
    for item in value:
        _without_nul(item, field_name)
    if len(value) != len(set(value)):
        raise ValueError(f"{field_name} must not contain duplicate values")
    return tuple(value)


def _string_map(value: Any, field_name: str) -> dict[str, str]:
    """Validate one string-to-string object and return canonical key order."""

    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{field_name} must be an object")
    result: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, str):
            raise ValueError(f"{field_name} must contain only string values")
        if not key or key != key.strip() or not item or item != item.strip():
            raise ValueError(f"{field_name} must contain canonical non-empty strings")
        _without_nul(key, field_name)
        _without_nul(item, field_name)
        result[key] = item
    return dict(sorted(result.items()))


def _strict_object(
    value: Any, field_name: str, fields: frozenset[str]
) -> dict[str, Any]:
    """Return an object after rejecting fields outside one published contract."""

    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{field_name} must be an object")
    unknown = sorted(set(value) - fields)
    if unknown:
        raise ValueError(f"unknown {field_name} fields: {', '.join(unknown)}")
    return value


def _canonical_string(value: Any, field_name: str) -> str:
    """Return one optional canonical string from a nested provider fact."""

    if value is None:
        return ""
    if not isinstance(value, str) or value != value.strip():
        raise ValueError(f"{field_name} must be a canonical string")
    return _without_nul(value, field_name)


def _fact_records(
    value: Any,
    field_name: str,
    fields: frozenset[str],
    *,
    required: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """Validate a list of fixed-shape fact records in provider-defined order."""

    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{field_name} must be a list")
    result = []
    for index, raw in enumerate(value):
        item_name = f"{field_name}[{index}]"
        item = _strict_object(raw, item_name, fields)
        for required_field in required:
            required_value = _canonical_string(
                item.get(required_field), f"{item_name}.{required_field}"
            )
            if not required_value:
                raise ValueError(f"{item_name}.{required_field} must be non-empty")
        canonical: dict[str, Any] = {}
        for key in sorted(item):
            if key == "confidence":
                confidence = item[key]
                if isinstance(confidence, bool) or not isinstance(
                    confidence, (int, float)
                ):
                    raise ValueError(f"{item_name}.confidence must be a number")
                if (
                    not math.isfinite(float(confidence))
                    or not 0 <= float(confidence) <= 1
                ):
                    raise ValueError(
                        f"{item_name}.confidence must be between zero and one"
                    )
                canonical[key] = float(confidence)
            else:
                canonical[key] = _canonical_string(item[key], f"{item_name}.{key}")
        result.append(canonical)
    return result


def _provider_facts(value: Any, provider: str) -> dict[str, Any]:
    """Validate the versioned, source-native provider fact contract.

    The fixed semantic sections prevent unrelated material from entering a
    release while retaining the provider facts needed to rebuild names,
    contacts, addresses, provenance, and service attributes.
    """

    facts = _strict_object(value, "provider_facts", PROVIDER_FACT_FIELDS)
    if facts.get("schema_version") != 1:
        raise ValueError("provider_facts.schema_version must be 1")

    result: dict[str, Any] = {"schema_version": 1}
    if "feature_version" in facts:
        feature_version = facts["feature_version"]
        if (
            isinstance(feature_version, bool)
            or not isinstance(feature_version, int)
            or feature_version < 0
        ):
            raise ValueError(
                "provider_facts.feature_version must be a non-negative integer"
            )
        result["feature_version"] = feature_version
    if "names" in facts:
        names = _strict_object(facts["names"], "provider_facts.names", NAME_FACT_FIELDS)
        canonical_names: dict[str, Any] = {
            "primary": _canonical_string(
                names.get("primary"), "provider_facts.names.primary"
            ),
            "primary_language": _canonical_string(
                names.get("primary_language"),
                "provider_facts.names.primary_language",
            ),
            "alternate": list(
                _ordered_string_list(
                    names.get("alternate"), "provider_facts.names.alternate"
                )
            ),
            "localized": _string_map(
                names.get("localized"), "provider_facts.names.localized"
            ),
        }
        if "records" in names:
            canonical_names["records"] = _fact_records(
                names.get("records"),
                "provider_facts.names.records",
                NAME_RECORD_FIELDS,
                required=("value",),
            )
        result["names"] = canonical_names
    if "taxonomy" in facts:
        taxonomy = _strict_object(
            facts["taxonomy"],
            "provider_facts.taxonomy",
            frozenset({"primary", "alternate", "hierarchy"}),
        )
        canonical_taxonomy = {
            "primary": _canonical_string(
                taxonomy.get("primary"), "provider_facts.taxonomy.primary"
            ),
            "alternate": list(
                _ordered_string_list(
                    taxonomy.get("alternate"), "provider_facts.taxonomy.alternate"
                )
            ),
        }
        if "hierarchy" in taxonomy:
            canonical_taxonomy["hierarchy"] = list(
                _ordered_string_list(
                    taxonomy.get("hierarchy"),
                    "provider_facts.taxonomy.hierarchy",
                )
            )
        result["taxonomy"] = canonical_taxonomy

    for field_name in (
        "basic_category",
        "operating_status",
        "opening_hours",
        "opening_hours_url",
    ):
        if field_name in facts:
            result[field_name] = _canonical_string(
                facts[field_name], f"provider_facts.{field_name}"
            )
    for field_name in ("websites", "emails", "phones", "cuisines"):
        if field_name in facts:
            result[field_name] = list(
                _ordered_string_list(facts[field_name], f"provider_facts.{field_name}")
            )
    for field_name in (
        "dietary_options",
        "accessibility",
        "service_options",
        "amenities",
        "payment_methods",
        "indoor",
    ):
        if field_name in facts:
            result[field_name] = _string_map(
                facts[field_name], f"provider_facts.{field_name}"
            )
    for field_name in ("brand", "operator"):
        if field_name in facts:
            identity = _strict_object(
                facts[field_name],
                f"provider_facts.{field_name}",
                IDENTITY_FACT_FIELDS,
            )
            result[field_name] = {
                key: _canonical_string(
                    identity.get(key), f"provider_facts.{field_name}.{key}"
                )
                for key in sorted(IDENTITY_FACT_FIELDS)
            }
    if "socials" in facts:
        result["socials"] = _fact_records(
            facts["socials"],
            "provider_facts.socials",
            SOCIAL_FACT_FIELDS,
            required=("kind", "value"),
        )
    if "addresses" in facts:
        result["addresses"] = _fact_records(
            facts["addresses"], "provider_facts.addresses", ADDRESS_FACT_FIELDS
        )
    if "sources" in facts:
        result["sources"] = _fact_records(
            facts["sources"],
            "provider_facts.sources",
            SOURCE_RECORD_FIELDS,
            required=("dataset", "record_id"),
        )
        for index, source in enumerate(result["sources"]):
            source_provider = source.get("provider", provider)
            if source_provider not in ALLOWED_PROVIDERS:
                raise ValueError(
                    f"provider_facts.sources[{index}].provider must be one of "
                    f"{sorted(ALLOWED_PROVIDERS)}"
                )
    if "confidence" in facts:
        confidence = facts["confidence"]
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            raise ValueError("provider_facts.confidence must be a number")
        if not math.isfinite(float(confidence)) or not 0 <= float(confidence) <= 1:
            raise ValueError("provider_facts.confidence must be between zero and one")
        result["confidence"] = float(confidence)
    return result


@dataclass(frozen=True)
class ProviderInput:
    """One complete canonical observation from OSM or Overture.

    ``provider_facts`` is the versioned contract for normalized upstream facts
    such as multilingual names, typed contacts, address candidates, brands,
    operators, hours, accessibility, payments, and source provenance.
    The complete object is retained in output source observations even when its
    place loses canonical deduplication.
    """

    provider: str
    provider_id: str
    source_release: str
    name: str
    longitude: float
    latitude: float
    confidence: float | None = None
    categories: tuple[str, ...] = ()
    osm_tags: dict[str, str] = field(default_factory=dict)
    locality: str = ""
    address: dict[str, str] = field(default_factory=dict)
    websites: tuple[str, ...] = ()
    phones: tuple[str, ...] = ()
    provider_facts: dict[str, Any] = field(default_factory=dict)

    @property
    def qualified_id(self) -> str:
        """Return a globally unambiguous provider ID."""

        prefix = f"{self.provider}:"
        if self.provider_id.startswith(prefix):
            return self.provider_id
        return prefix + self.provider_id

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ProviderInput:
        """Validate one decoded record against the published strict contract."""

        unknown = sorted(set(raw) - PROVIDER_INPUT_FIELDS)
        if unknown:
            raise ValueError(f"unknown provider input fields: {', '.join(unknown)}")

        provider = _required_string(raw, "provider").lower()
        if provider not in ALLOWED_PROVIDERS:
            raise ValueError(
                f"provider must be one of {sorted(ALLOWED_PROVIDERS)}, got {provider!r}"
            )
        provider_id = _required_string(raw, "provider_id")
        source_release = _required_string(raw, "source_release")
        name = _required_string(raw, "name")
        longitude = _number(raw, "longitude")
        latitude = _number(raw, "latitude")
        if not -180 <= longitude <= 180 or not -90 <= latitude <= 90:
            raise ValueError("longitude or latitude is outside its valid range")

        confidence_raw = raw.get("confidence")
        confidence = None
        if confidence_raw is not None:
            confidence = _number(raw, "confidence")
            if not 0 <= confidence <= 1:
                raise ValueError("confidence must be between zero and one")

        provider_facts = (
            _provider_facts(raw["provider_facts"], provider)
            if "provider_facts" in raw
            else {}
        )
        return cls(
            provider=provider,
            provider_id=provider_id,
            source_release=source_release,
            name=name,
            longitude=longitude,
            latitude=latitude,
            confidence=confidence,
            categories=_ordered_string_list(raw.get("categories"), "categories"),
            osm_tags=_string_map(raw.get("osm_tags"), "osm_tags"),
            locality=_optional_string(raw, "locality"),
            address=_string_map(raw.get("address"), "address"),
            websites=_ordered_string_list(raw.get("websites"), "websites"),
            phones=_ordered_string_list(raw.get("phones"), "phones"),
            provider_facts=provider_facts,
        )

    def as_source_observation(self) -> dict[str, Any]:
        """Return every canonical provider fact for durable loser preservation."""

        observation = self.as_input_dict()
        observation["provider_id"] = self.qualified_id
        return observation

    def as_input_dict(self) -> dict[str, Any]:
        """Return the strict canonical input form used by source adapters."""

        record = {
            "provider": self.provider,
            "provider_id": self.provider_id,
            "source_release": self.source_release,
            "name": self.name,
            "longitude": round(self.longitude, 7),
            "latitude": round(self.latitude, 7),
            "categories": list(self.categories),
            "osm_tags": dict(sorted(self.osm_tags.items())),
            "locality": self.locality,
            "address": dict(sorted(self.address.items())),
            "websites": list(self.websites),
            "phones": list(self.phones),
        }
        if self.confidence is not None:
            record["confidence"] = self.confidence
        if self.provider_facts:
            record["provider_facts"] = self.provider_facts
        return record


@dataclass
class TagEvidence:
    """One provider-derived tag with complete source provenance.

    Provider categories are categorical facts. Their source contracts do not
    provide per-category fit confidence, so this model preserves membership and
    provenance without inventing a score.
    """

    slug: str
    sources: set[str] = field(default_factory=set)

    def merge(self, source: str) -> None:
        """Retain every provider source for the same canonical tag."""

        self.sources.add(source)

    def as_dict(self) -> dict[str, Any]:
        """Return canonical output form."""

        return {
            "slug": self.slug,
            "sources": sorted(self.sources),
        }


@dataclass
class ClassifiedPlace:
    """One provider record after public provider-only classification."""

    provider: str
    provider_id: str
    source_releases: set[str]
    source_provider_ids: set[str]
    source_observations: dict[str, dict[str, Any]]
    name: str
    longitude: float
    latitude: float
    place_confidence: float
    locality: str
    address: dict[str, str]
    websites: set[str]
    phones: set[str]
    primary_tag_slug: str | None
    tags: dict[str, TagEvidence]

    @classmethod
    def from_alteration(
        cls,
        source: ProviderInput,
        *,
        place_confidence: float,
        primary_tag_slug: str | None,
        tags: dict[str, TagEvidence],
    ) -> ClassifiedPlace:
        """Apply one exact classification row to a canonical source observation.

        Release reconstruction must not rerun classification. The alteration
        ledger already records the complete provider-derived tag state, while
        the canonical source remains the authority for names, coordinates,
        contacts, addresses, and source-native facts.
        """

        place = cls(
            provider=source.provider,
            provider_id=source.qualified_id,
            source_releases={source.source_release},
            source_provider_ids={source.qualified_id},
            source_observations={source.qualified_id: source.as_source_observation()},
            name=source.name,
            longitude=source.longitude,
            latitude=source.latitude,
            place_confidence=place_confidence,
            locality=source.locality,
            address=dict(source.address),
            websites=set(source.websites),
            phones=set(source.phones),
            primary_tag_slug=None,
            tags=tags,
        )
        place.set_primary_tag(primary_tag_slug)
        return place

    def add_tag(self, slug: str, source: str) -> None:
        """Add one provider-derived tag without losing source provenance."""

        clean_slug = slug.strip()
        if not clean_slug:
            return
        existing = self.tags.get(clean_slug)
        if existing is None:
            self.tags[clean_slug] = TagEvidence(
                slug=clean_slug,
                sources={source},
            )
        else:
            existing.merge(source)

    def set_primary_tag(self, slug: str | None) -> None:
        """Set the display identity after its canonical tag has been retained."""

        if slug is not None and slug not in self.tags:
            raise ValueError("primary tag must be present in provider tags")
        self.primary_tag_slug = slug

    def merge_provider_facts(self, other: ClassifiedPlace) -> None:
        """Union canonical projections and every source-native observation."""

        self.source_releases.update(other.source_releases)
        self.source_provider_ids.update(other.source_provider_ids)
        self.source_observations.update(other.source_observations)
        self.websites.update(other.websites)
        self.phones.update(other.phones)
        for tag in other.tags.values():
            for source in tag.sources:
                self.add_tag(tag.slug, source)

    def as_dict(self) -> dict[str, Any]:
        """Return the stable public provider output record."""

        return {
            "canonical_provider_id": self.provider_id,
            "provider": self.provider,
            "source_provider_ids": sorted(self.source_provider_ids),
            "source_releases": sorted(self.source_releases),
            "source_observations": [
                self.source_observations[provider_id]
                for provider_id in sorted(self.source_observations)
            ],
            "name": self.name,
            "longitude": round(self.longitude, 7),
            "latitude": round(self.latitude, 7),
            "place_confidence": round(self.place_confidence, 3),
            "locality": self.locality,
            "address": dict(sorted(self.address.items())),
            "websites": sorted(self.websites),
            "phones": sorted(self.phones),
            "primary_tag_slug": self.primary_tag_slug,
            "tags": [self.tags[slug].as_dict() for slug in sorted(self.tags)],
        }
