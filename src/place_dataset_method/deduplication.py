"""Deterministic provider-only spatial and name deduplication."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass

from .alterations import ProviderAliasAlteration
from .classification import normalize_text
from .model import ClassifiedPlace

EARTH_RADIUS_METERS = 6_371_000.0


def haversine_meters(left: ClassifiedPlace, right: ClassifiedPlace) -> float:
    """Return great-circle distance between two provider observations."""

    latitude_delta = math.radians(right.latitude - left.latitude)
    longitude_delta = math.radians(right.longitude - left.longitude)
    left_latitude = math.radians(left.latitude)
    right_latitude = math.radians(right.latitude)
    value = (
        math.sin(latitude_delta / 2) ** 2
        + math.cos(left_latitude)
        * math.cos(right_latitude)
        * math.sin(longitude_delta / 2) ** 2
    )
    return 2 * EARTH_RADIUS_METERS * math.asin(min(1.0, math.sqrt(value)))


def compact_name(value: str) -> str:
    """Return the exact-name key used by the residual provider pass."""

    return normalize_text(value).replace(" ", "")


def name_tokens(value: str) -> set[str]:
    """Return meaningful tokens for cross-source name matching."""

    return {token for token in normalize_text(value).split() if len(token) > 1}


def phone_identities(values: object) -> set[str]:
    """Return conservative phone identities for duplicate matching.

    Provider punctuation differs, so only digits participate. Short local
    numbers and extensions are excluded because they are weak identity evidence.
    """

    return {
        digits
        for value in values or ()
        if len(digits := "".join(character for character in str(value) if character.isdigit()))
        >= 7
    }


def structured_address_identity(place: object) -> tuple[str, str, str] | None:
    """Return one exact street, postal, and country identity when complete."""

    address = getattr(place, "address", {}) or {}
    street = normalize_text(str(address.get("street", "")))
    postal_code = "".join(
        character
        for character in str(address.get("postal_code", "")).casefold()
        if character.isalnum()
    )
    country_code = normalize_text(str(address.get("country_code", "")))
    if not street or not postal_code or not country_code:
        return None
    return street, postal_code, country_code


@dataclass(frozen=True)
class Alias:
    """One removed provider identifier and its final canonical identifier."""

    dropped_provider_id: str
    canonical_provider_id: str
    reason: str = "provider-spatial-name-match"

    def as_dict(self) -> dict[str, str]:
        """Return canonical JSON output form."""

        return {
            "dropped_provider_id": self.dropped_provider_id,
            "canonical_provider_id": self.canonical_provider_id,
            "reason": self.reason,
        }


class ProviderDeduplicator:
    """Build provider duplicate components and deterministic canonical rows."""

    def __init__(self, policy: dict) -> None:
        """Compile numeric thresholds and source preference from public policy."""

        self.radius = float(policy["candidate_radius_meters"])
        self.exact_identity_radius = float(policy["exact_identity_radius_meters"])
        self.exact_identity_distance_tolerance = float(
            policy["exact_identity_distance_tolerance_meters"]
        )
        self.shared_token_minimum = int(policy["cross_source_shared_token_minimum"])
        self.substring_match = bool(policy["cross_source_substring_match"])
        self.minimum_substring_length = int(
            policy["cross_source_minimum_substring_length"]
        )
        self.same_source_exact = bool(
            policy["same_source_requires_exact_normalized_name"]
        )
        self.reject_conflicting_localities = bool(
            policy["reject_conflicting_localities"]
        )
        priority = list(policy["keeper_source_priority"])
        self.source_priority = {
            provider: len(priority) - index for index, provider in enumerate(priority)
        }
        if self.radius <= 0:
            raise ValueError("candidate_radius_meters must be positive")
        if not 0 <= self.exact_identity_radius <= self.radius:
            raise ValueError(
                "exact_identity_radius_meters must be between zero and "
                "candidate_radius_meters"
            )
        if self.exact_identity_distance_tolerance < 0:
            raise ValueError(
                "exact_identity_distance_tolerance_meters must be non-negative"
            )

    def deduplicate(
        self, places: list[ClassifiedPlace]
    ) -> tuple[list[ClassifiedPlace], list[Alias]]:
        """Return canonical places without transitive proximity collapse.

        Same-provider rows first collapse only into an already selected exact-name
        representative. Lower-priority providers then attach to one directly
        matching higher-priority representative. A match never joins two existing
        representatives, so a chain of nearby names cannot erase valid locations.
        """

        ordered = sorted(places, key=lambda place: place.provider_id)
        by_id = {place.provider_id: place for place in ordered}
        if len(by_id) != len(ordered):
            raise ValueError("classified provider IDs must be unique")

        same_source_representatives: dict[str, list[ClassifiedPlace]] = defaultdict(
            list
        )
        target_by_dropped: dict[str, str] = {}
        for place in sorted(
            ordered,
            key=lambda item: (
                item.provider,
                *self.keeper_sort_key(item),
            ),
        ):
            candidates = [
                candidate
                for candidate in same_source_representatives[place.provider]
                if self._matches(place, candidate)
            ]
            if candidates:
                target = min(
                    candidates,
                    key=lambda candidate: self.match_sort_key(place, candidate),
                )
                target_by_dropped[place.provider_id] = target.provider_id
            else:
                same_source_representatives[place.provider].append(place)

        active: list[ClassifiedPlace] = []
        providers = sorted(
            same_source_representatives,
            key=lambda provider: (-self.source_priority.get(provider, 0), provider),
        )
        for provider in providers:
            for place in sorted(
                same_source_representatives[provider], key=self.keeper_sort_key
            ):
                higher_priority = [
                    candidate
                    for candidate in active
                    if self.source_priority.get(candidate.provider, 0)
                    > self.source_priority.get(place.provider, 0)
                    and self._matches(place, candidate)
                ]
                if higher_priority:
                    target = min(
                        higher_priority,
                        key=lambda candidate: self.match_sort_key(place, candidate),
                    )
                    target_by_dropped[place.provider_id] = target.provider_id
                else:
                    active.append(place)

        def final_target(provider_id: str) -> str:
            """Resolve a same-source alias through a later cross-source alias."""

            seen: set[str] = set()
            current = provider_id
            while current in target_by_dropped:
                if current in seen:
                    raise ValueError("inferred provider aliases contain a cycle")
                seen.add(current)
                current = target_by_dropped[current]
            return current

        for dropped in sorted(target_by_dropped):
            keeper = by_id[final_target(dropped)]
            keeper.merge_provider_facts(by_id[dropped])
        canonical_places = [
            place for place in ordered if place.provider_id not in target_by_dropped
        ]
        aliases = [
            Alias(
                dropped_provider_id=dropped,
                canonical_provider_id=final_target(dropped),
            )
            for dropped in sorted(target_by_dropped)
        ]
        return canonical_places, aliases

    def apply_alias_alterations(
        self,
        places: list[ClassifiedPlace],
        alterations: tuple[ProviderAliasAlteration, ...],
    ) -> tuple[list[ClassifiedPlace], list[Alias]]:
        """Apply a complete release-scoped alias ledger.

        The ledger is authoritative when selected by the release policy. Every
        target is resolved to its final keeper before facts are merged, which
        makes the result independent of alteration row order.
        """

        by_id = {place.provider_id: place for place in places}
        if len(by_id) != len(places):
            raise ValueError("classified provider IDs must be unique")
        target_by_dropped = {
            item.dropped_provider_id: item.canonical_provider_id for item in alterations
        }
        unknown = sorted(
            identifier
            for item in alterations
            for identifier in (item.dropped_provider_id, item.canonical_provider_id)
            if identifier not in by_id
        )
        if unknown:
            raise ValueError(
                "provider alias alterations reference unknown IDs: "
                + ", ".join(sorted(set(unknown)))
            )

        resolved: dict[str, str] = {}
        for dropped in target_by_dropped:
            trail = []
            current = dropped
            while current in target_by_dropped:
                if current in trail:
                    cycle = " -> ".join([*trail, current])
                    raise ValueError(
                        f"provider alias alterations contain a cycle: {cycle}"
                    )
                trail.append(current)
                current = target_by_dropped[current]
            for identifier in trail:
                resolved[identifier] = current

        for dropped in sorted(resolved):
            by_id[resolved[dropped]].merge_provider_facts(by_id[dropped])
        canonical_places = [
            place for provider_id, place in by_id.items() if provider_id not in resolved
        ]
        canonical_places.sort(key=lambda place: place.provider_id)
        aliases = [
            Alias(
                dropped_provider_id=item.dropped_provider_id,
                canonical_provider_id=resolved[item.dropped_provider_id],
                reason=item.reason,
            )
            for item in alterations
        ]
        return canonical_places, aliases

    def _cell(self, place: ClassifiedPlace) -> tuple[int, int, int]:
        """Return an Earth-centered candidate bucket.

        Cartesian Earth coordinates avoid longitude distortion near the poles
        and wrap naturally across the antimeridian. A pair inside the arc
        radius has a chord shorter than one cell width, so it must occupy the
        same or an adjacent cell on every axis.
        """

        latitude = math.radians(place.latitude)
        longitude = math.radians(place.longitude)
        x = EARTH_RADIUS_METERS * math.cos(latitude) * math.cos(longitude)
        y = EARTH_RADIUS_METERS * math.cos(latitude) * math.sin(longitude)
        z = EARTH_RADIUS_METERS * math.sin(latitude)
        return tuple(math.floor(coordinate / self.radius) for coordinate in (x, y, z))

    def _matches(self, left: ClassifiedPlace, right: ClassifiedPlace) -> bool:
        """Apply distance, locality, and source-aware name agreement."""

        distance = haversine_meters(left, right)
        if distance > self.radius:
            return False

        left_name = compact_name(left.name)
        right_name = compact_name(right.name)
        if not left_name or not right_name:
            return False

        # Provider locality fields can represent different administrative levels
        # for the same coordinate. An exact normalized name at effectively the
        # same point is stronger identity evidence than that source disagreement.
        #
        # Haversine uses a mean-radius sphere while the post-load invariant uses
        # PostGIS geography on a spheroid. The configured centimetre allowance
        # prevents that representation difference from leaving a pair whose
        # authoritative distance is inside the one-metre identity boundary.
        if left_name == right_name and distance <= (
            self.exact_identity_radius + self.exact_identity_distance_tolerance
        ):
            return True

        # Exact cross-provider names plus an independent contact or complete
        # structured-address identity can resolve providers that label the same
        # coordinate with different administrative levels. Website equality is
        # intentionally excluded because chain locations commonly share domains.
        if (
            left.provider != right.provider
            and left_name == right_name
            and (
                phone_identities(getattr(left, "phones", ()))
                & phone_identities(getattr(right, "phones", ()))
                or (
                    (left_address := structured_address_identity(left)) is not None
                    and left_address == structured_address_identity(right)
                )
            )
        ):
            return True

        left_locality = normalize_text(left.locality)
        right_locality = normalize_text(right.locality)
        if (
            self.reject_conflicting_localities
            and left_locality
            and right_locality
            and left_locality != right_locality
        ):
            return False

        if left_name == right_name:
            return True
        if left.provider == right.provider and self.same_source_exact:
            return False
        if (
            self.substring_match
            and min(len(left_name), len(right_name)) >= self.minimum_substring_length
            and (left_name in right_name or right_name in left_name)
        ):
            return True
        return (
            len(name_tokens(left.name) & name_tokens(right.name))
            >= self.shared_token_minimum
        )

    def matches(self, left: ClassifiedPlace, right: ClassifiedPlace) -> bool:
        """Expose the exact pair policy to disk-backed candidate planners."""

        return self._matches(left, right)

    def match_sort_key(self, left: ClassifiedPlace, right: ClassifiedPlace) -> tuple:
        """Rank direct matches by name strength, distance, and keeper quality."""

        left_name = compact_name(left.name)
        right_name = compact_name(right.name)
        if left_name == right_name:
            name_rank = 0
        elif left_name in right_name or right_name in left_name:
            name_rank = 1
        else:
            name_rank = 2
        return (
            name_rank,
            haversine_meters(left, right),
            self.keeper_sort_key(right),
        )

    def keeper_sort_key(self, place: ClassifiedPlace) -> tuple:
        """Return the total ordering used to select one component keeper."""

        tag_count = getattr(place, "tag_count", None)
        if tag_count is None:
            tag_count = len(place.tags)
        return (
            -place.place_confidence,
            -tag_count,
            -self.source_priority.get(place.provider, 0),
            place.provider_id,
        )

    def _select_keeper(self, indices: list[int], places: list[ClassifiedPlace]) -> int:
        """Prefer provider confidence, richer provider evidence, then source."""

        return min(
            indices,
            key=lambda index: self.keeper_sort_key(places[index]),
        )
