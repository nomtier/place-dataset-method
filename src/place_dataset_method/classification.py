"""Classify Overture and OSM facts in one public provider vocabulary."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .config import MethodConfig
from .model import ClassifiedPlace, ProviderInput
from .text_normalization import provider_name_key

UnknownValueSink = Callable[[dict[str, str]], None]


def normalize_text(value: str) -> str:
    """Return the stable provider-name key used by duplicate matching."""

    return provider_name_key(value)


def slugify(value: str) -> str:
    """Normalize one source category for exact configured lookup."""

    return normalize_text(value).replace(" ", "_")


@dataclass(frozen=True)
class TaxonomyCategory:
    """One Overture food category retained by the public method.

    The fields come directly from Overture's versioned taxonomy. They are not
    application discovery metadata and do not describe application relationships.
    """

    slug: str
    basic_category: str
    hierarchy: tuple[str, ...]


@dataclass(frozen=True)
class OsmMapping:
    """One OSM value represented in the public provider vocabulary.

    Explicit mappings translate reviewed source values into the pinned Overture
    taxonomy or a small public extension. Admitted cuisine passthrough values
    retain their source-native normalized slug. That keeps legitimate OSM
    cuisine evidence available without importing an application taxonomy into
    the public method.
    """

    target: str
    identity_kind: str


class ProviderClassifier:
    """Apply reusable source-native classification from configured mappings."""

    def __init__(
        self,
        config: MethodConfig,
        *,
        unknown_sink: UnknownValueSink | None = None,
    ) -> None:
        """Validate static mappings and prepare one reusable classifier.

        ``unknown_sink`` receives every unresolved source occurrence. Builds do
        not fail on unknown values because canonical inputs remain replayable
        after the mapping is reviewed and updated.
        """

        self.config = config
        self.unknown_sink = unknown_sink
        self.unknown_occurrences: list[dict[str, str]] = []
        self.taxonomy = self._load_taxonomy(config.overture_taxonomy)
        redirects = config.overture_taxonomy.get("redirects", {})
        if not isinstance(redirects, dict) or any(
            not isinstance(source, str)
            or not isinstance(target, str)
            or target not in self.taxonomy
            for source, target in redirects.items()
        ):
            raise ValueError("Overture food taxonomy redirects are invalid")
        self.taxonomy_redirects = redirects
        self.osm_mappings = self._load_osm_mappings(config.osm)
        self.osm_cuisine_passthrough = self._load_osm_cuisine_passthrough(config.osm)

    @staticmethod
    def _load_taxonomy(raw: dict[str, Any]) -> dict[str, TaxonomyCategory]:
        """Load the pinned Overture food taxonomy and validate its hierarchy."""

        categories = raw.get("categories")
        if not isinstance(categories, dict) or not categories:
            raise ValueError("Overture food taxonomy categories must be non-empty")
        result: dict[str, TaxonomyCategory] = {}
        for slug, item in categories.items():
            if not isinstance(slug, str) or slugify(slug) != slug:
                raise ValueError(f"invalid Overture taxonomy category: {slug!r}")
            if not isinstance(item, dict):
                raise ValueError(f"Overture taxonomy category {slug} must be an object")
            hierarchy = item.get("hierarchy")
            basic = item.get("basic_category", "")
            if (
                not isinstance(hierarchy, list)
                or not hierarchy
                or hierarchy[-1] != slug
                or any(not isinstance(value, str) for value in hierarchy)
                or not isinstance(basic, str)
            ):
                raise ValueError(f"invalid Overture taxonomy metadata for {slug}")
            result[slug] = TaxonomyCategory(
                slug=slug,
                basic_category=basic,
                hierarchy=tuple(hierarchy),
            )
        unknown_hierarchy = sorted(
            {
                parent
                for category in result.values()
                for parent in category.hierarchy
                if parent not in result
            }
        )
        if unknown_hierarchy:
            raise ValueError(
                "Overture food taxonomy references unknown categories: "
                + ", ".join(unknown_hierarchy)
            )
        return result

    def _load_osm_mappings(
        self, raw: dict[str, Any]
    ) -> dict[str, dict[str, OsmMapping]]:
        """Validate every static OSM target against the public taxonomy."""

        result: dict[str, dict[str, OsmMapping]] = {}
        extensions = raw.get("provider_extensions", [])
        if not isinstance(extensions, list) or any(
            not isinstance(value, str) or slugify(value) != value
            for value in extensions
        ):
            raise ValueError("OSM provider_extensions must contain canonical slugs")
        allowed_targets = set(self.taxonomy) | set(extensions)
        for family in ("amenity", "shop", "cuisine"):
            mappings = raw.get(family)
            if not isinstance(mappings, dict):
                raise ValueError(f"OSM {family} mappings must be an object")
            family_result: dict[str, OsmMapping] = {}
            for source_value, item in mappings.items():
                if (
                    not isinstance(source_value, str)
                    or slugify(source_value) != source_value
                ):
                    raise ValueError(f"OSM {family} mapping keys must be canonical")
                if isinstance(item, str):
                    target = item
                    identity_kind = "venue" if family != "cuisine" else "specialty"
                elif isinstance(item, dict):
                    target = item.get("target")
                    identity_kind = item.get("identity_kind")
                else:
                    raise ValueError(f"OSM {family} mapping {source_value} is invalid")
                if target not in allowed_targets:
                    raise ValueError(
                        f"OSM {family} mapping {source_value} references "
                        f"unknown Overture category {target}"
                    )
                if identity_kind not in {"broad", "cuisine", "specialty", "venue"}:
                    raise ValueError(
                        f"OSM {family} mapping {source_value} has invalid identity_kind"
                    )
                family_result[source_value] = OsmMapping(target, identity_kind)
            result[family] = family_result
        return result

    @staticmethod
    def _load_osm_cuisine_passthrough(
        raw: dict[str, Any],
    ) -> tuple[bool, frozenset[str]]:
        """Load the bounded primary policy for unmapped OSM cuisine values.

        OSM's ``cuisine`` key is open vocabulary. Requiring a reviewed mapping
        before retaining each value silently loses legitimate source evidence
        between mapping updates. The fallback therefore preserves its canonical
        source slug as a specialty tag, while the short broad-value list keeps
        vague geographic or marketing labels out of primary identity selection.
        Every fallback occurrence remains in the unknown-value review ledger.
        """

        policy = raw.get("unmapped_cuisine_passthrough")
        if not isinstance(policy, dict) or policy.get("enabled") is not True:
            return False, frozenset()
        broad_values = policy.get("broad_values")
        if not isinstance(broad_values, list) or any(
            not isinstance(value, str) or slugify(value) != value
            for value in broad_values
        ):
            raise ValueError(
                "OSM unmapped_cuisine_passthrough broad_values must contain canonical slugs"
            )
        return True, frozenset(broad_values)

    def classify(self, source: ProviderInput) -> ClassifiedPlace:
        """Convert one source observation into public provider evidence."""

        default_confidence = float(
            self.config.confidence["place"][f"{source.provider}_default"]
        )
        result = ClassifiedPlace(
            provider=source.provider,
            provider_id=source.qualified_id,
            source_releases={source.source_release},
            source_provider_ids={source.qualified_id},
            source_observations={source.qualified_id: source.as_source_observation()},
            name=source.name,
            longitude=source.longitude,
            latitude=source.latitude,
            place_confidence=round(
                source.confidence
                if source.confidence is not None
                else default_confidence,
                3,
            ),
            locality=source.locality,
            address=dict(source.address),
            websites=set(source.websites),
            phones=set(source.phones),
            primary_tag_slug=None,
            tags={},
        )
        if source.provider == "overture":
            self._classify_overture(source, result)
        else:
            self._classify_osm(source, result)
        return result

    def suppress_redundant_parents(self, _place: ClassifiedPlace) -> int:
        """Retain source hierarchy members; application adapters may collapse them."""

        return 0

    def _record_unknown(
        self,
        source: ProviderInput,
        field: str,
        value: str,
    ) -> None:
        """Record one unresolved value without interrupting the source run."""

        clean = value.strip()
        if not clean:
            return
        occurrence = {
            "provider": source.provider,
            "field": field,
            "value": clean,
            "provider_id": source.qualified_id,
            "place_name": source.name,
            "source_release": source.source_release,
        }
        if self.unknown_sink is None:
            self.unknown_occurrences.append(occurrence)
        else:
            self.unknown_sink(occurrence)

    def _known_overture(
        self,
        source: ProviderInput,
        field: str,
        value: Any,
    ) -> TaxonomyCategory | None:
        """Resolve one exact Overture value or retain it in the unknown audit."""

        raw = str(value or "").strip()
        if not raw:
            return None
        category = self.taxonomy.get(self.taxonomy_redirects.get(raw, raw))
        if category is None:
            self._record_unknown(source, field, raw)
        return category

    def _classify_overture(
        self, source: ProviderInput, result: ClassifiedPlace
    ) -> None:
        """Respect Overture primary identity and retain every known source label."""

        taxonomy = source.provider_facts.get("taxonomy", {})
        if not isinstance(taxonomy, dict):
            taxonomy = {}
        primary_raw = str(taxonomy.get("primary") or "")
        primary_source = "overture:category"
        if not primary_raw and source.categories:
            primary_raw = source.categories[0]
            primary_source = "overture:name_recovery"
        alternate_raw = taxonomy.get("alternate") or source.categories[1:]
        hierarchy_raw = taxonomy.get("hierarchy") or ()
        basic_raw = str(source.provider_facts.get("basic_category") or "")

        known_hierarchy = []
        for value in hierarchy_raw if isinstance(hierarchy_raw, (list, tuple)) else ():
            category = self._known_overture(source, "taxonomy.hierarchy", value)
            if category is not None and category.slug not in known_hierarchy:
                known_hierarchy.append(category.slug)
                result.add_tag(category.slug, "overture:hierarchy")

        primary = self._known_overture(source, "taxonomy.primary", primary_raw)
        if primary is not None:
            result.add_tag(primary.slug, primary_source)
        for value in alternate_raw if isinstance(alternate_raw, (list, tuple)) else ():
            category = self._known_overture(source, "taxonomy.alternate", value)
            if category is not None:
                result.add_tag(category.slug, "overture:category_alt")
        basic = self._known_overture(source, "basic_category", basic_raw)
        if basic is not None:
            result.add_tag(basic.slug, "overture:basic")

        if primary is not None:
            result.set_primary_tag(primary.slug)
        elif known_hierarchy:
            result.set_primary_tag(known_hierarchy[-1])
        elif basic is not None:
            result.set_primary_tag(basic.slug)

    def _osm_mapping(
        self,
        source: ProviderInput,
        family: str,
        raw_value: str,
    ) -> OsmMapping | None:
        """Resolve one OSM value or record its exact key and occurrence."""

        value = slugify(raw_value)
        if not value:
            return None
        mapping = self.osm_mappings[family].get(value)
        if mapping is not None:
            return mapping

        self._record_unknown(source, family, raw_value)
        if family == "cuisine" and self.osm_cuisine_passthrough[0]:
            identity_kind = (
                "broad" if value in self.osm_cuisine_passthrough[1] else "specialty"
            )
            return OsmMapping(target=value, identity_kind=identity_kind)
        return None

    def _classify_osm(self, source: ProviderInput, result: ClassifiedPlace) -> None:
        """Map structural and unordered OSM food values into one taxonomy."""

        structural_candidates: list[OsmMapping] = []
        structural_targets: set[str] = set()
        for family in ("amenity", "shop"):
            for raw_value in re.split(r"[;,]", source.osm_tags.get(family, "")):
                mapping = self._osm_mapping(source, family, raw_value)
                if mapping is None or mapping.target in structural_targets:
                    continue
                structural_targets.add(mapping.target)
                structural_candidates.append(mapping)
                result.add_tag(mapping.target, "osm:category")

        cuisine_candidates: list[OsmMapping] = []
        seen_targets: set[str] = set()
        for raw_value in re.split(r"[;,]", source.osm_tags.get("cuisine", "")):
            mapping = self._osm_mapping(source, "cuisine", raw_value)
            if mapping is None or mapping.target in seen_targets:
                continue
            seen_targets.add(mapping.target)
            cuisine_candidates.append(mapping)
            result.add_tag(mapping.target, "osm:cuisine")

        generic_venues = set(
            self.config.osm.get("primary_policy", {}).get(
                "generic_structural_categories", ["restaurant"]
            )
        )
        primary = next(
            (
                candidate
                for candidate in structural_candidates
                if candidate.target not in generic_venues
            ),
            None,
        )
        non_broad_cuisines = [
            candidate
            for candidate in cuisine_candidates
            if candidate.identity_kind != "broad"
        ]
        if primary is None and non_broad_cuisines:
            identity_order = {"cuisine": 0, "venue": 1, "specialty": 2, "broad": 3}
            primary = min(
                non_broad_cuisines,
                key=lambda mapping: (
                    identity_order[mapping.identity_kind],
                    mapping.target,
                ),
            )
        if primary is None:
            primary = structural_candidates[0] if structural_candidates else None
        if primary is not None:
            result.set_primary_tag(primary.target)
