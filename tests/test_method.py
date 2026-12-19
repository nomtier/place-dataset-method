"""Focused tests for the reusable provider dataset method."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from place_dataset_method import METHOD_VERSION
from place_dataset_method.canonical import canonical_json, sha256_file
from place_dataset_method.classification import ProviderClassifier
from place_dataset_method.config import MethodConfig
from place_dataset_method.deduplication import ProviderDeduplicator, haversine_meters
from place_dataset_method.method_package import (
    build_method_package,
    verify_method_package,
)
from place_dataset_method.model import ProviderInput
from place_dataset_method.pipeline import (
    _validate_outputs,
    build_release,
    iter_inputs,
    load_release_spec,
    verify_release,
)
from place_dataset_method.preparation import (
    prepare_release_config,
    verify_prepared_release_config,
)
from place_dataset_method.spatial_workspace import SpatialAliasWorkspace
from place_dataset_method.unknown_values import UnknownValueWorkspace

ROOT = Path(__file__).resolve().parents[1]


def rewrite_package_checksums(root: Path) -> None:
    """Model an attacker who rewrites only the package checksum inventory."""

    files = sorted(
        path
        for path in root.rglob("*")
        if path.is_file() and path.name != "checksums.sha256"
    )
    (root / "checksums.sha256").write_text(
        "".join(
            f"{sha256_file(path)}  {path.relative_to(root).as_posix()}\n"
            for path in files
        ),
        encoding="ascii",
    )


def source(
    provider: str,
    identifier: str,
    *,
    name: str = "Example Place",
    longitude: float = -84.39,
    latitude: float = 33.75,
    categories: tuple[str, ...] = (),
    osm_tags: dict[str, str] | None = None,
    taxonomy: dict | None = None,
    basic_category: str = "",
    phones: tuple[str, ...] = (),
    address: dict[str, str] | None = None,
) -> ProviderInput:
    """Build one strict source observation for classification tests."""

    raw = {
        "provider": provider,
        "provider_id": identifier,
        "source_release": "test-release",
        "name": name,
        "longitude": longitude,
        "latitude": latitude,
        "categories": list(categories),
        "osm_tags": osm_tags or {},
        "phones": list(phones),
        "address": address or {},
    }
    if taxonomy is not None or basic_category:
        raw["provider_facts"] = {
            "schema_version": 1,
            "taxonomy": taxonomy or {},
            "basic_category": basic_category,
        }
    return ProviderInput.from_dict(raw)


class ClassificationTests(unittest.TestCase):
    """Validate source-native identity, membership, and unknown reporting."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.config = MethodConfig.load(ROOT / "config")

    def setUp(self) -> None:
        self.classifier = ProviderClassifier(self.config)

    def test_provider_contract_rejects_unsanitized_nul(self) -> None:
        """Canonical inputs cannot carry text PostgreSQL is unable to store."""

        with self.assertRaisesRegex(ValueError, "address must not contain NUL"):
            source("overture", "nul-address", address={"street": "10 Main\x00 St"})

    def test_taxonomy_is_pinned_and_complete_for_food(self) -> None:
        """The generated mapping pins source bytes and key food branches."""

        taxonomy = self.config.overture_taxonomy
        self.assertEqual(taxonomy["taxonomy_release"], "2026-03-04")
        self.assertEqual(len(taxonomy["categories"]), 312)
        self.assertIn("food_and_drink", taxonomy["categories"])
        self.assertIn("coffee_shop", taxonomy["categories"])
        self.assertIn("azerbaijani_restaurant", taxonomy["categories"])
        self.assertEqual(len(taxonomy["source"]["sha256"]), 64)

    def test_overture_retains_primary_alternate_hierarchy_and_basic(self) -> None:
        """All known source labels remain facts while primary stays explicit."""

        place = self.classifier.classify(
            source(
                "overture",
                "o1",
                taxonomy={
                    "primary": "spanish_restaurant",
                    "alternate": ["seafood_restaurant"],
                    "hierarchy": [
                        "food_and_drink",
                        "restaurant",
                        "european_restaurant",
                        "spanish_restaurant",
                    ],
                },
                basic_category="restaurant",
            )
        )
        self.assertEqual(place.primary_tag_slug, "spanish_restaurant")
        self.assertEqual(
            set(place.tags),
            {
                "food_and_drink",
                "restaurant",
                "european_restaurant",
                "spanish_restaurant",
                "seafood_restaurant",
            },
        )

    def test_osm_structural_venue_precedes_cuisine(self) -> None:
        """A cafe remains a cafe while every cuisine value is retained."""

        place = self.classifier.classify(
            source(
                "osm",
                "node/1",
                osm_tags={"amenity": "cafe", "cuisine": "korean;coffee_shop"},
            )
        )
        self.assertEqual(place.primary_tag_slug, "cafe")
        self.assertEqual(set(place.tags), {"cafe", "korean_restaurant", "coffee_shop"})

    def test_osm_retains_each_structural_food_value(self) -> None:
        """Specific food shops survive generic, compound, or non-food amenities."""

        bakery = self.classifier.classify(
            source(
                "osm",
                "node/structural-bakery",
                osm_tags={
                    "amenity": "restaurant",
                    "shop": "bakery",
                    "cuisine": "korean",
                },
            )
        )
        self.assertEqual(bakery.primary_tag_slug, "bakery")
        self.assertEqual(
            set(bakery.tags), {"restaurant", "bakery", "korean_restaurant"}
        )

        compound = self.classifier.classify(
            source(
                "osm",
                "node/compound-cafe",
                osm_tags={"amenity": "restaurant;cafe", "shop": "pastry"},
            )
        )
        self.assertEqual(compound.primary_tag_slug, "cafe")
        self.assertEqual(set(compound.tags), {"restaurant", "cafe", "bakery"})

        mail_bakery = self.classifier.classify(
            source(
                "osm",
                "node/mail-bakery",
                osm_tags={"amenity": "post_office", "shop": "bakery"},
            )
        )
        self.assertEqual(mail_bakery.primary_tag_slug, "bakery")
        self.assertEqual(set(mail_bakery.tags), {"bakery"})
        self.assertIn(
            ("amenity", "post_office"),
            {
                (row["field"], row["value"])
                for row in self.classifier.unknown_occurrences
            },
        )

    def test_osm_cuisine_precedes_specialty_for_generic_restaurant(self) -> None:
        """Concrete cuisine wins identity without discarding specialties."""

        place = self.classifier.classify(
            source(
                "osm",
                "node/2",
                osm_tags={"amenity": "restaurant", "cuisine": "sea_food;spanish"},
            )
        )
        self.assertEqual(place.primary_tag_slug, "spanish_restaurant")
        self.assertEqual(
            set(place.tags),
            {"restaurant", "seafood_restaurant", "spanish_restaurant"},
        )

    def test_osm_common_open_values_remain_mapped_across_snapshots(self) -> None:
        """Recurring open-vocabulary values retain reviewed provider tags."""

        place = self.classifier.classify(
            source(
                "osm",
                "node/recurring-values",
                osm_tags={
                    "amenity": "restaurant",
                    "cuisine": "chicken;donut;fish_and_chips;malaysian;soba",
                },
            )
        )
        self.assertEqual(place.primary_tag_slug, "malaysian_restaurant")
        self.assertEqual(
            set(place.tags),
            {
                "chicken_restaurant",
                "donut_shop",
                "fish_and_chips_restaurant",
                "malaysian_restaurant",
                "noodle_shop",
                "restaurant",
            },
        )
        self.assertFalse(self.classifier.unknown_occurrences)

    def test_osm_unmapped_cuisine_is_retained_as_source_native_evidence(self) -> None:
        """Open OSM cuisine values remain discoverable without a finite map."""

        place = self.classifier.classify(
            source(
                "osm",
                "node/source-native-cuisine",
                osm_tags={"amenity": "restaurant", "cuisine": "shawarma"},
            )
        )
        self.assertEqual(place.primary_tag_slug, "shawarma")
        self.assertEqual(set(place.tags), {"restaurant", "shawarma"})
        self.assertEqual(
            {
                (row["field"], row["value"])
                for row in self.classifier.unknown_occurrences
            },
            {("cuisine", "shawarma")},
        )

    def test_osm_source_native_cuisine_examples_remain_tagged(self) -> None:
        """Representative open-vocabulary food concepts survive static-map gaps."""

        values = (
            "shawarma",
            "empanada",
            "austrian",
            "bavarian",
            "heuriger",
            "piadina",
        )
        for value in values:
            with self.subTest(value=value):
                place = self.classifier.classify(
                    source(
                        "osm",
                        f"node/source-native-{value}",
                        osm_tags={"amenity": "restaurant", "cuisine": value},
                    )
                )
                self.assertEqual(place.primary_tag_slug, value)
                self.assertEqual(set(place.tags), {"restaurant", value})

    def test_osm_broad_cuisine_never_becomes_primary_identity(self) -> None:
        """Vague OSM cuisines stay attached while structural venue identity remains primary."""

        place = self.classifier.classify(
            source(
                "osm",
                "node/broad-cuisine",
                osm_tags={"amenity": "restaurant", "cuisine": "regional;shawarma"},
            )
        )
        self.assertEqual(place.primary_tag_slug, "shawarma")
        self.assertEqual(set(place.tags), {"restaurant", "regional", "shawarma"})

        only_broad = self.classifier.classify(
            source(
                "osm",
                "node/only-broad-cuisine",
                osm_tags={"amenity": "restaurant", "cuisine": "regional"},
            )
        )
        self.assertEqual(only_broad.primary_tag_slug, "restaurant")
        self.assertEqual(set(only_broad.tags), {"restaurant", "regional"})

        explicit_broad = self.classifier.classify(
            source(
                "osm",
                "node/explicit-broad-cuisine",
                osm_tags={"amenity": "restaurant", "cuisine": "asian"},
            )
        )
        self.assertEqual(explicit_broad.primary_tag_slug, "restaurant")
        self.assertEqual(set(explicit_broad.tags), {"restaurant", "asian_restaurant"})

    def test_unknown_values_do_not_abort_and_preserve_every_field(self) -> None:
        """Unknown source labels are audited while known identity survives."""

        overture = self.classifier.classify(
            source(
                "overture",
                "o2",
                taxonomy={
                    "primary": "future_food",
                    "alternate": ["future_drink"],
                    "hierarchy": ["food_and_drink", "future_food"],
                },
                basic_category="restaurant",
            )
        )
        osm = self.classifier.classify(
            source(
                "osm",
                "node/3",
                osm_tags={
                    "amenity": "restaurant",
                    "shop": "future_shop",
                    "cuisine": "future_cuisine",
                },
            )
        )
        self.assertEqual(overture.primary_tag_slug, "food_and_drink")
        self.assertEqual(osm.primary_tag_slug, "future_cuisine")
        self.assertEqual(set(osm.tags), {"restaurant", "future_cuisine"})
        self.assertEqual(
            {
                (row["field"], row["value"])
                for row in self.classifier.unknown_occurrences
            },
            {
                ("taxonomy.primary", "future_food"),
                ("taxonomy.alternate", "future_drink"),
                ("taxonomy.hierarchy", "future_food"),
                ("shop", "future_shop"),
                ("cuisine", "future_cuisine"),
            },
        )

    def test_invalid_osm_target_is_rejected(self) -> None:
        """Mapping typos fail configuration validation before a long run."""

        broken = json.loads(json.dumps(self.config.osm))
        broken["amenity"]["restaurant"]["target"] = "not_a_provider_category"
        with self.assertRaisesRegex(ValueError, "unknown Overture category"):
            ProviderClassifier(replace(self.config, osm=broken))


class UnknownValueTests(unittest.TestCase):
    """Validate complete disk-backed occurrence and summary artifacts."""

    def test_workspace_retains_all_provider_ids_and_deduplicates_rows(self) -> None:
        """Every affected place is retained without duplicate occurrences."""

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            occurrence = {
                "provider": "osm",
                "field": "cuisine",
                "value": "future_food",
                "provider_id": "osm:node/1",
                "place_name": "First",
                "source_release": "test",
            }
            with UnknownValueWorkspace(root) as workspace:
                workspace.add(occurrence)
                workspace.add(occurrence)
                workspace.add(
                    occurrence | {"provider_id": "osm:node/2", "place_name": "Second"}
                )
                metadata = workspace.write(root)
            rows = [
                json.loads(line)
                for line in (root / "unknown-provider-value-occurrences.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
            ]
            summary = json.loads(
                (root / "unknown-provider-values.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                [row["provider_id"] for row in rows],
                ["osm:node/1", "osm:node/2"],
            )
            self.assertEqual(summary["values"][0]["occurrences"], 2)
            self.assertEqual(metadata["occurrences"]["records"], 2)


class DeduplicationTests(unittest.TestCase):
    """Preserve deterministic independent-source deduplication behavior."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.config = MethodConfig.load(ROOT / "config")
        cls.classifier = ProviderClassifier(cls.config)
        cls.deduplicator = ProviderDeduplicator(cls.config.dedup)

    def test_cross_source_match_keeps_overture_and_unions_observations(self) -> None:
        """Direct nearby name matches retain one keeper and one alias."""

        overture = self.classifier.classify(
            source(
                "overture",
                "o1",
                name="Seoul Garden",
                categories=("korean_restaurant",),
            )
        )
        osm = self.classifier.classify(
            source(
                "osm",
                "node/1",
                name="Seoul Garden Restaurant",
                longitude=-84.38995,
                latitude=33.75002,
                osm_tags={"amenity": "restaurant", "cuisine": "korean"},
            )
        )
        places, aliases = self.deduplicator.deduplicate([overture, osm])
        self.assertEqual([place.provider_id for place in places], ["overture:o1"])
        self.assertEqual(aliases[0].dropped_provider_id, "osm:node/1")
        self.assertEqual(len(places[0].source_observations), 2)
        self.assertIn("korean_restaurant", places[0].tags)

    def test_conflicting_locality_prevents_match(self) -> None:
        """Nearby names in different explicit localities remain separate."""

        left = self.classifier.classify(source("overture", "a", name="Same"))
        right = self.classifier.classify(
            replace(
                source(
                    "osm",
                    "b",
                    name="Same",
                    longitude=-84.3899,
                    osm_tags={"amenity": "cafe"},
                ),
                locality="Elsewhere",
            )
        )
        left.locality = "Here"
        places, aliases = self.deduplicator.deduplicate([left, right])
        self.assertEqual(len(places), 2)
        self.assertEqual(aliases, [])

    def test_exact_identity_overrides_admin_level_disagreement(self) -> None:
        """Identical names and coordinates merge across differing admin levels."""

        left = self.classifier.classify(
            replace(
                source(
                    "osm",
                    "node/1",
                    name="\ub0a8\uc6d0",
                    osm_tags={"amenity": "restaurant"},
                ),
                locality="\uc11c\uc6b8\ud2b9\ubcc4\uc2dc",
            )
        )
        right = self.classifier.classify(
            replace(
                source(
                    "osm",
                    "node/2",
                    name="\ub0a8\uc6d0",
                    osm_tags={"amenity": "restaurant"},
                ),
                locality="\ub3d9\ub300\ubb38\uad6c",
            )
        )
        places, aliases = self.deduplicator.deduplicate([left, right])
        self.assertEqual(len(places), 1)
        self.assertEqual(len(aliases), 1)

    def test_exact_identity_tolerance_aligns_sphere_and_spheroid_boundaries(self) -> None:
        """A real sub-metre PostGIS pair survives mean-sphere rounding error."""

        left = self.classifier.classify(
            replace(
                source(
                    "osm",
                    "node/9784123038",
                    name="McDonald's",
                    longitude=-72.5534360,
                    latitude=42.1428427,
                    osm_tags={"amenity": "fast_food"},
                ),
                locality="Springield",
            )
        )
        right = self.classifier.classify(
            replace(
                source(
                    "overture",
                    "02b38e3e-4cf7-42df-a8a6-fde0aa5b8f76",
                    name="McDonald's",
                    longitude=-72.5534363,
                    latitude=42.1428337,
                    basic_category="fast_food_restaurant",
                ),
                locality="Springfield",
            )
        )

        self.assertGreater(haversine_meters(left, right), 1.0)
        places, aliases = self.deduplicator.deduplicate([left, right])

        self.assertEqual(
            [place.provider_id for place in places],
            ["overture:02b38e3e-4cf7-42df-a8a6-fde0aa5b8f76"],
        )
        self.assertEqual(len(aliases), 1)

    def test_locality_conflict_still_blocks_outside_exact_identity_radius(self) -> None:
        """The exact-identity override does not weaken wider spatial matches."""

        left = self.classifier.classify(
            replace(
                source("osm", "node/1", name="Same", osm_tags={"amenity": "cafe"}),
                locality="Here",
            )
        )
        right = self.classifier.classify(
            replace(
                source(
                    "osm",
                    "node/2",
                    name="Same",
                    longitude=-84.3899,
                    osm_tags={"amenity": "cafe"},
                ),
                locality="Elsewhere",
            )
        )
        places, aliases = self.deduplicator.deduplicate([left, right])
        self.assertEqual(len(places), 2)
        self.assertEqual(aliases, [])

    def test_shared_phone_resolves_cross_provider_locality_disagreement(self) -> None:
        """Exact names and one full shared phone identify one provider place."""

        left = self.classifier.classify(
            replace(
                source(
                    "overture",
                    "a",
                    name="Same",
                    phones=("+1 404-555-0100",),
                ),
                locality="Atlanta",
            )
        )
        right = self.classifier.classify(
            replace(
                source(
                    "osm",
                    "node/1",
                    name="Same",
                    longitude=-84.3899,
                    phones=("+14045550100",),
                    osm_tags={"amenity": "cafe"},
                ),
                locality="Fulton County",
            )
        )
        places, aliases = self.deduplicator.deduplicate([left, right])
        self.assertEqual(len(places), 1)
        self.assertEqual(len(aliases), 1)

    def test_shared_phone_does_not_override_different_names(self) -> None:
        """A shared chain or switchboard number cannot merge different names."""

        left = self.classifier.classify(
            source("overture", "a", name="First", phones=("+14045550100",))
        )
        right = self.classifier.classify(
            replace(
                source(
                    "osm",
                    "node/1",
                    name="Second",
                    longitude=-84.3899,
                    phones=("+14045550100",),
                    osm_tags={"amenity": "cafe"},
                ),
                locality="Elsewhere",
            )
        )
        left.locality = "Here"
        places, aliases = self.deduplicator.deduplicate([left, right])
        self.assertEqual(len(places), 2)
        self.assertEqual(aliases, [])

    def test_shared_address_resolves_cross_provider_locality_disagreement(self) -> None:
        """A complete exact address can resolve conflicting admin labels."""

        address = {
            "street": "10 Main Street",
            "postal_code": "30303",
            "country_code": "US",
        }
        left = self.classifier.classify(
            replace(
                source("overture", "a", name="Same", address=address),
                locality="Atlanta",
            )
        )
        right = self.classifier.classify(
            replace(
                source(
                    "osm",
                    "node/1",
                    name="Same",
                    longitude=-84.3899,
                    address=address,
                    osm_tags={"amenity": "cafe"},
                ),
                locality="Fulton County",
            )
        )
        places, aliases = self.deduplicator.deduplicate([left, right])
        self.assertEqual(len(places), 1)
        self.assertEqual(len(aliases), 1)

    def test_spatial_workspace_retains_shared_phone_identity(self) -> None:
        """Global disk-backed planning applies the same shared-phone policy."""

        left = self.classifier.classify(
            replace(
                source(
                    "overture", "a", name="Same", phones=("+14045550100",)
                ),
                locality="Atlanta",
            )
        )
        right = self.classifier.classify(
            replace(
                source(
                    "osm",
                    "node/1",
                    name="Same",
                    longitude=-84.3899,
                    phones=("+1 404-555-0100",),
                    osm_tags={"amenity": "cafe"},
                ),
                locality="Fulton County",
            )
        )
        with (
            tempfile.TemporaryDirectory() as root,
            SpatialAliasWorkspace(Path(root), self.config.dedup) as workspace,
        ):
            workspace.add(left)
            workspace.add(right)
            self.assertEqual(workspace.plan(), 1)
            self.assertEqual(len(list(workspace.aliases())), 1)

    def test_spatial_workspace_skips_impossible_cross_source_queries(self) -> None:
        """Only providers with a higher-priority keeper run spatial searches."""

        overture = self.classifier.classify(
            source("overture", "o1", name="Overture Only")
        )
        osm = self.classifier.classify(
            source(
                "osm",
                "node/1",
                name="OSM Only",
                longitude=-80.0,
                latitude=30.0,
                osm_tags={"amenity": "cafe"},
            )
        )
        statements: list[str] = []
        with (
            tempfile.TemporaryDirectory() as root,
            SpatialAliasWorkspace(Path(root), self.config.dedup) as workspace,
        ):
            workspace.add(overture)
            workspace.add(osm)
            workspace.connection.set_trace_callback(statements.append)
            self.assertEqual(workspace.plan(), 0)
            index = workspace.connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'index' AND name = 'candidates_keeper_order'"
            ).fetchone()
            cross_source_queries = [
                statement
                for statement in statements
                if "FROM spatial" in statement
                and "candidates.provider IN" in statement
            ]
            ordering_query = next(
                statement
                for statement in statements
                if "FROM candidates ORDER BY provider" in statement
            )
            spatial_plan = [
                str(row[3])
                for row in workspace.connection.execute(
                    "EXPLAIN QUERY PLAN " + cross_source_queries[0]
                )
            ]
            ordering_plan = [
                str(row[3])
                for row in workspace.connection.execute(
                    "EXPLAIN QUERY PLAN " + ordering_query
                )
            ]

        self.assertEqual(len(cross_source_queries), 1)
        self.assertIn("candidates.provider IN ('overture')", cross_source_queries[0])
        self.assertEqual(index, ("candidates_keeper_order",))
        self.assertIn("SCAN spatial VIRTUAL TABLE INDEX", spatial_plan[0])
        self.assertIn("SEARCH candidates USING INTEGER PRIMARY KEY", spatial_plan[1])
        self.assertIn(
            "SCAN candidates USING INDEX candidates_keeper_order",
            ordering_plan[0],
        )

    def test_spatial_workspace_applies_explicit_sqlite_memory_budget(self) -> None:
        """The configured SQLite mmap and page cache share one total budget."""

        with (
            tempfile.TemporaryDirectory() as root,
            mock.patch.dict(
                os.environ,
                {"PLACE_DATASET_SQLITE_MEMORY_LIMIT": "64MB"},
            ),
            SpatialAliasWorkspace(Path(root), self.config.dedup) as workspace,
        ):
            self.assertEqual(workspace.sqlite_memory_limit, "64MB")
            self.assertEqual(workspace.sqlite_cache_kib, 16_384)
            self.assertEqual(workspace.sqlite_mmap_bytes, 48 * 1024**2)
            self.assertEqual(
                workspace.connection.execute("PRAGMA cache_size").fetchone()[0],
                -16_384,
            )
            self.assertEqual(
                workspace.connection.execute("PRAGMA mmap_size").fetchone()[0],
                48 * 1024**2,
            )

    def test_spatial_workspace_rejects_invalid_sqlite_memory_budget(self) -> None:
        """Invalid operator limits fail before any long-running work starts."""

        with (
            tempfile.TemporaryDirectory() as root,
            mock.patch.dict(
                os.environ,
                {"PLACE_DATASET_SQLITE_MEMORY_LIMIT": "unlimited"},
            ),
            self.assertRaisesRegex(
                ValueError,
                "PLACE_DATASET_SQLITE_MEMORY_LIMIT must be like 2GB",
            ),
        ):
            SpatialAliasWorkspace(Path(root), self.config.dedup)


class BuildTests(unittest.TestCase):
    """Exercise preparation, bounded build, replay, and tamper detection."""

    def _build_fixture(self, root: Path) -> tuple[Path, Path, dict]:
        """Build one complete fixture under a caller-owned temporary root."""

        prepared = root / "prepared"
        release = root / "release"
        preparation = prepare_release_config(
            overture_path=ROOT / "examples/overture.jsonl",
            osm_path=ROOT / "examples/osm.jsonl",
            template_config_root=ROOT / "config",
            output_root=prepared,
        )
        manifest = build_release(
            overture_path=ROOT / "examples/overture.jsonl",
            osm_path=ROOT / "examples/osm.jsonl",
            config_root=prepared,
            release_spec_path=ROOT / "examples/release-spec.json",
            evidence_root=ROOT / "examples/evidence",
            output_root=release,
            method_root=ROOT,
            fixture=True,
        )
        return prepared, release, preparation | {"release_manifest": manifest}

    def test_fixture_prepares_builds_and_replays(self) -> None:
        """The complete local data path is deterministic and self-verifying."""

        with tempfile.TemporaryDirectory() as temporary:
            prepared, release, state = self._build_fixture(Path(temporary))
            preparation = dict(state)
            manifest = preparation.pop("release_manifest")
            self.assertEqual(preparation["inputs"]["osm"]["records"], 2)
            self.assertEqual(
                verify_prepared_release_config(
                    overture_path=ROOT / "examples/overture.jsonl",
                    osm_path=ROOT / "examples/osm.jsonl",
                    template_config_root=ROOT / "config",
                    output_root=prepared,
                ),
                preparation,
            )
            self.assertEqual(verify_release(release), manifest)
            self.assertTrue(
                (release / "review/unknown-provider-value-occurrences.jsonl").is_file()
            )

    def test_fixture_verification_does_not_materialize_source_inputs(self) -> None:
        """Local release identity must not imply fixture-sized verifier memory."""

        with tempfile.TemporaryDirectory() as temporary:
            _, release, state = self._build_fixture(Path(temporary))
            with mock.patch(
                "place_dataset_method.pipeline.read_inputs",
                side_effect=AssertionError("compact reader must remain unused"),
            ):
                self.assertEqual(
                    verify_release(release), state["release_manifest"]
                )

    def test_preparation_binds_method_version(self) -> None:
        """Prepared ledgers cannot be reused across method implementations."""

        with tempfile.TemporaryDirectory() as temporary:
            prepared, _, state = self._build_fixture(Path(temporary))
            self.assertEqual(
                state["preparation_inputs"]["method_version"], METHOD_VERSION
            )
            manifest_path = prepared / "preparation-manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["preparation_inputs"]["method_version"] = "0.0.0"
            manifest_path.write_text(
                canonical_json(manifest) + "\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "method inputs"):
                verify_prepared_release_config(
                    overture_path=ROOT / "examples/overture.jsonl",
                    osm_path=ROOT / "examples/osm.jsonl",
                    template_config_root=ROOT / "config",
                    output_root=prepared,
                )

    def test_alias_validation_uses_indexed_canonical_ids(self) -> None:
        """Alias targets must not scan every canonical ID for each alias row."""

        class ComparisonLimitedId(str):
            """Fail if validation regresses to repeated linear membership scans."""

            comparisons = 0

            def __eq__(self, other: object) -> bool:
                type(self).comparisons += 1
                if type(self).comparisons > 2500:
                    raise AssertionError("canonical ID lookup is not indexed")
                return super().__eq__(other)

            __hash__ = str.__hash__

        inputs: list[ProviderInput] = []
        places: list[dict] = []
        for index in range(1000):
            record = source(
                "osm",
                f"node/{index:04d}",
                osm_tags={"amenity": "cafe"},
            )
            inputs.append(record)
            observations = [record.as_input_dict()]
            source_provider_ids = [record.qualified_id]
            if index == 999:
                dropped = source(
                    "overture",
                    "dropped",
                    taxonomy={"primary": "coffee_shop"},
                )
                inputs.append(dropped)
                observations.append(dropped.as_input_dict())
                observations.sort(key=lambda item: f"{item['provider']}:{item['provider_id']}")
                source_provider_ids.append(dropped.qualified_id)
                source_provider_ids.sort()
            places.append(
                {
                    "canonical_provider_id": ComparisonLimitedId(record.qualified_id),
                    "provider": "osm",
                    "source_provider_ids": source_provider_ids,
                    "source_releases": ["test-release"],
                    "source_observations": observations,
                    "name": record.name,
                    "longitude": record.longitude,
                    "latitude": record.latitude,
                    "place_confidence": 0.75,
                    "locality": "",
                    "address": {},
                    "websites": [],
                    "phones": [],
                    "primary_tag_slug": "cafe",
                    "tags": [{"slug": "cafe", "sources": ["osm:category"]}],
                }
            )

        aliases = [
            {
                "dropped_provider_id": "overture:dropped",
                "canonical_provider_id": "osm:node/0999",
                "reason": "spatial_duplicate",
            }
        ]
        _validate_outputs(places, aliases, inputs)
        self.assertLess(ComparisonLimitedId.comparisons, 2500)

    def test_input_iteration_rejects_unsorted_rows(self) -> None:
        """Canonical providers must remain ordered for bounded merge joins."""

        from place_dataset_method.canonical import canonical_json

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "osm.jsonl"
            rows = [
                source("osm", "node/2", osm_tags={"amenity": "cafe"}).as_input_dict(),
                source("osm", "node/1", osm_tags={"amenity": "cafe"}).as_input_dict(),
            ]
            path.write_text(
                "".join(canonical_json(row) + "\n" for row in rows),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "strictly sorted"):
                list(iter_inputs(path, "osm"))

    def test_release_checksum_tampering_is_rejected(self) -> None:
        """Any modified local payload fails before deterministic replay."""

        with tempfile.TemporaryDirectory() as temporary:
            _, release, _ = self._build_fixture(Path(temporary))
            path = release / "provider-places.jsonl"
            path.write_text(
                path.read_text(encoding="utf-8") + "\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                verify_release(release)

    def test_method_package_excludes_inputs_and_generated_data(self) -> None:
        """Publication material contains rules and pins but no dataset rows."""

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "method-package"
            manifest = build_method_package(
                overture_path=ROOT / "examples/overture.jsonl",
                osm_path=ROOT / "examples/osm.jsonl",
                config_root=ROOT / "config",
                release_spec=load_release_spec(ROOT / "examples/release-spec.json"),
                evidence_root=ROOT / "examples/evidence",
                method_root=ROOT,
                output_root=output,
                fixture=True,
            )
            self.assertEqual(verify_method_package(output), manifest)
            names = {path.name for path in output.rglob("*")}
            self.assertNotIn("provider-places.jsonl", names)
            self.assertNotIn("provider-aliases.jsonl", names)
            self.assertNotIn("osm.jsonl", names)
            self.assertNotIn("overture.jsonl", names)

    def test_method_package_rejects_rehashed_configuration_tampering(self) -> None:
        """Rewriting checksums cannot hide rules that contradict the manifest."""

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "method-package"
            build_method_package(
                overture_path=ROOT / "examples/overture.jsonl",
                osm_path=ROOT / "examples/osm.jsonl",
                config_root=ROOT / "config",
                release_spec=load_release_spec(ROOT / "examples/release-spec.json"),
                evidence_root=ROOT / "examples/evidence",
                method_root=ROOT,
                output_root=output,
                fixture=True,
            )
            policy_path = output / "config/dedup-policy.json"
            policy = json.loads(policy_path.read_text(encoding="utf-8"))
            policy["candidate_radius_meters"] += 1
            policy_path.write_text(canonical_json(policy) + "\n", encoding="utf-8")
            rewrite_package_checksums(output)
            with self.assertRaisesRegex(ValueError, "configuration differs"):
                verify_method_package(output)

    def test_method_package_rejects_rehashed_archive_tampering(self) -> None:
        """Rewriting checksums cannot hide an archive-manifest mismatch."""

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "method-package"
            build_method_package(
                overture_path=ROOT / "examples/overture.jsonl",
                osm_path=ROOT / "examples/osm.jsonl",
                config_root=ROOT / "config",
                release_spec=load_release_spec(ROOT / "examples/release-spec.json"),
                evidence_root=ROOT / "examples/evidence",
                method_root=ROOT,
                output_root=output,
                fixture=True,
            )
            archive_path = output / "method/source.tar.gz"
            archive_path.write_bytes(b"replaced archive\n")
            rewrite_package_checksums(output)
            with self.assertRaisesRegex(ValueError, "archive differs"):
                verify_method_package(output)

    def test_method_package_rejects_mode_identity_mismatch(self) -> None:
        """A fixture release cannot claim a publication Git identity."""

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "method-package"
            build_method_package(
                overture_path=ROOT / "examples/overture.jsonl",
                osm_path=ROOT / "examples/osm.jsonl",
                config_root=ROOT / "config",
                release_spec=load_release_spec(ROOT / "examples/release-spec.json"),
                evidence_root=ROOT / "examples/evidence",
                method_root=ROOT,
                output_root=output,
                fixture=True,
            )
            manifest_path = output / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["method"].update(
                {
                    "git_commit": "a" * 40,
                    "git_tree_clean": True,
                    "git_tag": "method-v1",
                    "repository": "https://example.test/method.git",
                }
            )
            manifest_path.write_text(
                canonical_json(manifest) + "\n", encoding="utf-8"
            )
            rewrite_package_checksums(output)
            with self.assertRaisesRegex(ValueError, "expected publication"):
                verify_method_package(output)

    def test_method_package_rejects_non_hex_git_commit(self) -> None:
        """Rehashed publication metadata cannot use a non-Git commit value."""

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "method-package"
            build_method_package(
                overture_path=ROOT / "examples/overture.jsonl",
                osm_path=ROOT / "examples/osm.jsonl",
                config_root=ROOT / "config",
                release_spec=load_release_spec(ROOT / "examples/release-spec.json"),
                evidence_root=ROOT / "examples/evidence",
                method_root=ROOT,
                output_root=output,
                fixture=True,
            )
            manifest_path = output / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["method"].update(
                {
                    "git_commit": "z" * 40,
                    "git_tree_clean": True,
                    "git_tag": "method-v1",
                    "repository": "https://example.test/method.git",
                }
            )
            manifest_path.write_text(
                canonical_json(manifest) + "\n", encoding="utf-8"
            )
            rewrite_package_checksums(output)
            with self.assertRaisesRegex(ValueError, "invalid Git identity"):
                verify_method_package(output)


if __name__ == "__main__":
    unittest.main()
