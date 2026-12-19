"""Source-format fixtures for independent OSM and Overture acquisition."""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from place_dataset_method.canonical import sha256_file
from place_dataset_method.geographic_scope import inside_scope, load_geographic_scope
from place_dataset_method.osm_source import (
    _center,
    adapt_osm,
    extract_osm_reference,
)
from place_dataset_method.overture_source import _duckdb_config, adapt_overture
from place_dataset_method.source_adapter import (
    inside_bbox,
    parse_bbox,
    verify_source_manifest,
)

ROOT = Path(__file__).resolve().parents[1]
HAS_OSMIUM = importlib.util.find_spec("osmium") is not None
HAS_DUCKDB = importlib.util.find_spec("duckdb") is not None


class BoundingBoxTests(unittest.TestCase):
    """Verify normal and antimeridian-wrapped source scopes."""

    def test_wrapped_bbox_contains_both_sides_of_antimeridian(self) -> None:
        """A Fiji-style scope includes positive and negative dateline longitudes."""

        bbox = parse_bbox("177,-19,-178,-16")
        self.assertEqual(bbox, (177.0, -19.0, -178.0, -16.0))
        self.assertTrue(inside_bbox(179.5, -17.5, bbox))
        self.assertTrue(inside_bbox(-179.5, -17.5, bbox))
        self.assertFalse(inside_bbox(170.0, -17.5, bbox))

    def test_equal_longitude_edges_are_rejected(self) -> None:
        """A zero-width or ambiguous whole-world longitude scope is invalid."""

        with self.assertRaisesRegex(ValueError, "invalid ordering"):
            parse_bbox("180,-19,180,-16")


class DuckDBResourceTests(unittest.TestCase):
    """Keep source scans within explicit operator resource budgets."""

    def test_defaults_and_overrides_are_validated(self) -> None:
        """Valid settings reach DuckDB while malformed budgets fail early."""

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "source.jsonl"
            with mock.patch.dict(
                "os.environ",
                {
                    "PLACE_DATASET_DUCKDB_MEMORY_LIMIT": "768MB",
                    "PLACE_DATASET_DUCKDB_THREADS": "1",
                },
                clear=False,
            ):
                config = _duckdb_config(output)
            self.assertEqual(config["memory_limit"], "768MB")
            self.assertEqual(config["threads"], "1")
            self.assertEqual(
                config["temp_directory"], str((output.parent / ".duckdb-tmp").resolve())
            )
            with mock.patch.dict(
                "os.environ",
                {"PLACE_DATASET_DUCKDB_MEMORY_LIMIT": "unlimited"},
                clear=False,
            ), self.assertRaisesRegex(ValueError, "must be like"):
                _duckdb_config(output)


class GeographicScopeTests(unittest.TestCase):
    """Verify exact, multi-region, holed, and antimeridian source scopes."""

    def test_feature_collection_unions_regions_and_respects_holes(self) -> None:
        """Independent polygons form one scope while polygon holes stay excluded."""

        payload = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "properties": {},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [
                            [
                                [-85, 33],
                                [-84, 33],
                                [-84, 34],
                                [-85, 34],
                                [-85, 33],
                            ],
                            [
                                [-84.6, 33.4],
                                [-84.4, 33.4],
                                [-84.4, 33.6],
                                [-84.6, 33.6],
                                [-84.6, 33.4],
                            ],
                        ],
                    },
                },
                {
                    "type": "Feature",
                    "properties": {},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [
                            [
                                [177, -19],
                                [-178, -19],
                                [-178, -16],
                                [177, -16],
                                [177, -19],
                            ]
                        ],
                    },
                },
            ],
        }
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "scope.geojson"
            path.write_text(json.dumps(payload), encoding="utf-8")
            scope = load_geographic_scope(path)

        assert scope is not None
        self.assertTrue(scope.contains(-84.7, 33.5))
        self.assertFalse(scope.contains(-84.5, 33.5))
        self.assertTrue(scope.contains(179.5, -17.5))
        self.assertTrue(scope.contains(-179.5, -17.5))
        self.assertFalse(scope.contains(170, -17.5))
        self.assertEqual(scope.manifest_identity()["polygons"], 2)

    def test_bbox_and_geojson_scope_are_mutually_exclusive(self) -> None:
        """One run cannot silently combine two different scope contracts."""

        payload = {
            "type": "Polygon",
            "coordinates": [
                [[-85, 33], [-84, 33], [-84, 34], [-85, 34], [-85, 33]]
            ],
        }
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "scope.geojson"
            path.write_text(json.dumps(payload), encoding="utf-8")
            scope = load_geographic_scope(path)

        with self.assertRaisesRegex(ValueError, "mutually exclusive"):
            inside_scope(-84.5, 33.5, (-85, 33, -84, 34), scope)


def read_jsonl(path: Path) -> list[dict]:
    """Read one canonical fixture output into decoded rows."""

    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@unittest.skipUnless(HAS_OSMIUM, "source-adapters extra is not installed")
class OSMSourceAdapterTests(unittest.TestCase):
    """Verify PBF-compatible OSM streaming against a compact XML source."""

    def test_non_point_center_wraps_across_antimeridian(self) -> None:
        """Way and relation rings near the dateline stay near the dateline."""

        class Location:
            def __init__(self, longitude: float, latitude: float) -> None:
                self.lon = longitude
                self.lat = latitude

            def valid(self) -> bool:
                return True

        class Node:
            def __init__(self, longitude: float, latitude: float) -> None:
                self.location = Location(longitude, latitude)
                self.lon = longitude
                self.lat = latitude

        center = _center(
            (
                Node(179.8, -16.0),
                Node(-179.8, -15.8),
                Node(179.9, -15.9),
            )
        )
        self.assertIsNotNone(center)
        assert center is not None
        self.assertAlmostEqual(abs(center[0]), 180.0, places=6)
        self.assertAlmostEqual(center[1], -15.9, places=6)

    def test_osm_adapter_binds_exact_geojson_scope(self) -> None:
        """Scope bytes select records and remain part of source verification."""

        source = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="place-dataset-method-test">
  <node id="1" lat="33.75" lon="-84.39">
    <tag k="name" v="Inside Cafe"/>
    <tag k="amenity" v="cafe"/>
  </node>
  <node id="2" lat="40.71" lon="-74.00">
    <tag k="name" v="Outside Cafe"/>
    <tag k="amenity" v="cafe"/>
  </node>
</osm>
"""
        scope_payload = {
            "type": "Polygon",
            "coordinates": [
                [[-85, 33], [-84, 33], [-84, 34], [-85, 34], [-85, 33]]
            ],
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_path = root / "fixture.osm"
            scope_path = root / "scope.geojson"
            output = root / "osm.jsonl"
            source_path.write_text(source, encoding="utf-8")
            scope_path.write_text(json.dumps(scope_payload), encoding="utf-8")
            scope = load_geographic_scope(scope_path)
            manifest = adapt_osm(
                source_path=source_path,
                source_uri="https://example.test/fixture.osm",
                source_release="2026-08-01",
                selection_path=ROOT / "config/source-selection.json",
                output_path=output,
                geographic_scope=scope,
                chunk_size=1,
            )

            self.assertEqual(
                [row["provider_id"] for row in read_jsonl(output)], ["node/1"]
            )
            self.assertEqual(manifest["scope"]["geojson"]["polygons"], 1)
            self.assertEqual(
                verify_source_manifest(
                    manifest_path=output.with_name(output.name + ".manifest.json"),
                    source_path=source_path,
                    output_path=output,
                    selection_path=ROOT / "config/source-selection.json",
                    expected_provider="osm",
                    expected_source_uri="https://example.test/fixture.osm",
                    expected_source_release="2026-08-01",
                    expected_bbox=None,
                    expected_geographic_scope=scope,
                )["canonical"]["records"],
                1,
            )

            scope_payload["coordinates"][0][1][0] = -83.9
            scope_path.write_text(json.dumps(scope_payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "source scope differs"):
                verify_source_manifest(
                    manifest_path=output.with_name(output.name + ".manifest.json"),
                    source_path=source_path,
                    output_path=output,
                    selection_path=ROOT / "config/source-selection.json",
                    expected_provider="osm",
                    expected_source_uri="https://example.test/fixture.osm",
                    expected_source_release="2026-08-01",
                    expected_bbox=None,
                    expected_geographic_scope=load_geographic_scope(scope_path),
                )

    def test_osm_adapter_selects_food_without_overture_subtraction(self) -> None:
        """Selected nodes and ways remain independent from Overture inputs."""

        source = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="place-dataset-method-test">
  <node id="1" lat="33.7500" lon="-84.3900" version="3" timestamp="2026-08-01T00:00:00Z">
    <tag k="name" v="Fixture Cafe"/>
    <tag k="name: english" v="Fixture Cafe EN"/>
    <tag k="name:ko" v="픽스처 카페"/>
    <tag k="amenity" v="cafe"/>
    <tag k="cuisine" v="coffee_shop"/>
    <tag k="contact:website" v="https://fixture.example"/>
    <tag k="addr:housenumber" v="10"/>
    <tag k="addr:street" v="Peachtree St"/>
    <tag k="addr:city" v="Atlanta"/>
  </node>
  <node id="2" lat="33.7510" lon="-84.3910">
    <tag k="name" v="Fixture Bank"/>
    <tag k="amenity" v="bank"/>
  </node>
  <node id="3" lat="33.7520" lon="-84.3920">
    <tag k="amenity" v="restaurant"/>
  </node>
  <node id="4" lat="40.0000" lon="-74.0000">
    <tag k="name" v="Outside Cafe"/>
    <tag k="amenity" v="cafe"/>
  </node>
  <node id="10" lat="33.7600" lon="-84.4000"/>
  <node id="11" lat="33.7620" lon="-84.3980"/>
  <way id="20" version="2" timestamp="2026-08-02T00:00:00Z">
    <nd ref="10"/>
    <nd ref="11"/>
    <tag k="name" v="Fixture Bakery"/>
    <tag k="shop" v="bakery"/>
  </way>
</osm>
"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_path = root / "fixture.osm"
            output = root / "osm.jsonl"
            source_path.write_text(source, encoding="utf-8")
            manifest = adapt_osm(
                source_path=source_path,
                source_uri="https://example.test/fixture.osm",
                source_release="2026-08-01",
                selection_path=ROOT / "config/source-selection.json",
                output_path=output,
                bbox=(-85, 33, -84, 34),
                location_index=f"sparse_file_array,{root / 'locations.idx'}",
                chunk_size=1,
            )

            rows = read_jsonl(output)
            self.assertEqual(
                [row["provider_id"] for row in rows],
                ["node/1", "way/20"],
            )
            self.assertEqual(rows[0]["locality"], "Atlanta")
            self.assertEqual(rows[0]["provider_facts"]["feature_version"], 3)
            self.assertEqual(
                rows[0]["provider_facts"]["names"]["localized"],
                {"english": "Fixture Cafe EN", "ko": "픽스처 카페"},
            )
            self.assertEqual(rows[1]["longitude"], -84.399)
            self.assertEqual(manifest["canonical"]["records"], 2)
            self.assertEqual(manifest["canonical"]["sha256"], sha256_file(output))
            self.assertEqual(manifest["selection"]["section"], "osm")
            self.assertTrue((root / "locations.idx").is_file())
            self.assertEqual(manifest["stats"]["skipped_bbox"], 1)
            self.assertEqual(manifest["stats"]["skipped_missing_name"], 1)
            self.assertEqual(
                verify_source_manifest(
                    manifest_path=output.with_name(output.name + ".manifest.json"),
                    source_path=source_path,
                    output_path=output,
                    selection_path=ROOT / "config/source-selection.json",
                    expected_provider="osm",
                    expected_source_uri="https://example.test/fixture.osm",
                    expected_source_release="2026-08-01",
                    expected_bbox=(-85, 33, -84, 34),
                )["canonical"]["records"],
                2,
            )
            with self.assertRaisesRegex(ValueError, "source URI differs"):
                verify_source_manifest(
                    manifest_path=output.with_name(output.name + ".manifest.json"),
                    source_path=source_path,
                    output_path=output,
                    selection_path=ROOT / "config/source-selection.json",
                    expected_provider="osm",
                    expected_source_uri="https://example.test/other.osm",
                    expected_source_release="2026-08-01",
                    expected_bbox=(-85, 33, -84, 34),
                )

            selection = json.loads(
                (ROOT / "config/source-selection.json").read_text(encoding="utf-8")
            )
            local_selection = root / "source-selection.json"
            selection["overture"]["require_name"] = False
            local_selection.write_text(json.dumps(selection), encoding="utf-8")
            self.assertEqual(
                verify_source_manifest(
                    manifest_path=output.with_name(output.name + ".manifest.json"),
                    source_path=source_path,
                    output_path=output,
                    selection_path=local_selection,
                    expected_provider="osm",
                    expected_source_uri="https://example.test/fixture.osm",
                    expected_source_release="2026-08-01",
                    expected_bbox=(-85, 33, -84, 34),
                )["canonical"]["records"],
                2,
            )
            selection["osm"]["require_name"] = False
            local_selection.write_text(json.dumps(selection), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "source selection differs"):
                verify_source_manifest(
                    manifest_path=output.with_name(output.name + ".manifest.json"),
                    source_path=source_path,
                    output_path=output,
                    selection_path=local_selection,
                    expected_provider="osm",
                    expected_source_uri="https://example.test/fixture.osm",
                    expected_source_release="2026-08-01",
                    expected_bbox=(-85, 33, -84, 34),
                )

            manifest_path = output.with_name(output.name + ".manifest.json")
            tampered = json.loads(manifest_path.read_text(encoding="utf-8"))
            tampered["stats"]["eligible"] += 1
            manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "stats do not reconcile"):
                verify_source_manifest(
                    manifest_path=manifest_path,
                    source_path=source_path,
                    output_path=output,
                    selection_path=ROOT / "config/source-selection.json",
                    expected_provider="osm",
                    expected_source_uri="https://example.test/fixture.osm",
                    expected_source_release="2026-08-01",
                    expected_bbox=(-85, 33, -84, 34),
                )

    def test_reference_extract_preserves_exact_canonical_output(self) -> None:
        """Early filtering retains selected nodes, ways, relations, and compounds."""

        source = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="place-dataset-method-test">
  <node id="1" lat="33.7500" lon="-84.3900">
    <tag k="name" v="Node Cafe"/><tag k="amenity" v="cafe"/>
  </node>
  <node id="2" lat="33.7510" lon="-84.3910">
    <tag k="name" v="Bank"/><tag k="amenity" v="bank"/>
  </node>
  <node id="3" lat="33.7520" lon="-84.3920">
    <tag k="amenity" v="restaurant"/>
  </node>
  <node id="10" lat="33.7600" lon="-84.4000"/>
  <node id="11" lat="33.7620" lon="-84.3980"/>
  <node id="12" lat="33.7640" lon="-84.4000"/>
  <way id="20">
    <nd ref="10"/><nd ref="11"/>
    <tag k="name" v="Compound Venue"/>
    <tag k="amenity" v="restaurant;cafe"/>
  </way>
  <way id="30">
    <nd ref="10"/><nd ref="11"/><nd ref="12"/><nd ref="10"/>
  </way>
  <relation id="40">
    <member type="way" ref="30" role="outer"/>
    <tag k="type" v="multipolygon"/>
    <tag k="name" v="Relation Bakery"/>
    <tag k="shop" v="bakery"/>
  </relation>
</osm>
"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_path = root / "source.osm"
            reference_path = root / "food-reference.osm.pbf"
            direct_output = root / "direct.jsonl"
            reference_output = root / "reference.jsonl"
            source_path.write_text(source, encoding="utf-8")

            manifest = extract_osm_reference(
                source_path=source_path,
                selection_path=ROOT / "config/source-selection.json",
                output_path=reference_path,
            )
            self.assertEqual(manifest["selected_objects"], 4)
            self.assertGreater(reference_path.stat().st_size, 0)
            self.assertEqual(
                extract_osm_reference(
                    source_path=source_path,
                    selection_path=ROOT / "config/source-selection.json",
                    output_path=reference_path,
                ),
                manifest,
            )

            direct = adapt_osm(
                source_path=source_path,
                source_uri="https://example.test/source.osm",
                source_release="2026-08-10",
                selection_path=ROOT / "config/source-selection.json",
                output_path=direct_output,
            )
            referenced = adapt_osm(
                source_path=source_path,
                source_uri="https://example.test/source.osm",
                source_release="2026-08-10",
                selection_path=ROOT / "config/source-selection.json",
                output_path=reference_output,
                reference_source_path=reference_path,
            )
            self.assertEqual(read_jsonl(reference_output), read_jsonl(direct_output))
            self.assertEqual(referenced["stats"], direct["stats"])
            self.assertEqual(referenced["source"], direct["source"])

            reference_path.write_bytes(reference_path.read_bytes() + b"tampered")
            with self.assertRaisesRegex(ValueError, "differs from its declared inputs"):
                adapt_osm(
                    source_path=source_path,
                    source_uri="https://example.test/source.osm",
                    source_release="2026-08-10",
                    selection_path=ROOT / "config/source-selection.json",
                    output_path=root / "tampered.jsonl",
                    reference_source_path=reference_path,
                )

    def test_osm_adapter_normalizes_only_admitted_food_taxonomy(self) -> None:
        """Non-food and compound structural values cannot replace food identity."""

        source = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="place-dataset-method-test">
  <node id="1" lat="33.7500" lon="-84.3900">
    <tag k="name" v="Mail Counter Bakery"/>
    <tag k="amenity" v="post_office"/>
    <tag k="shop" v="bakery"/>
  </node>
  <node id="2" lat="33.7510" lon="-84.3910">
    <tag k="name" v="Compound Cafe"/>
    <tag k="amenity" v="restaurant;cafe"/>
  </node>
  <node id="3" lat="33.7520" lon="-84.3920">
    <tag k="name" v="Mail Counter"/>
    <tag k="amenity" v="post_office"/>
  </node>
</osm>
"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_path = root / "fixture.osm"
            output = root / "osm.jsonl"
            source_path.write_text(source, encoding="utf-8")

            adapt_osm(
                source_path=source_path,
                source_uri="https://example.test/fixture.osm",
                source_release="2026-08-01",
                selection_path=ROOT / "config/source-selection.json",
                output_path=output,
                chunk_size=1,
            )

            rows = read_jsonl(output)
            self.assertEqual(
                [row["provider_id"] for row in rows], ["node/1", "node/2"]
            )
            bakery = rows[0]["provider_facts"]
            self.assertEqual(bakery["taxonomy"]["primary"], "bakery")
            self.assertEqual(bakery["taxonomy"]["alternate"], [])
            self.assertEqual(bakery["basic_category"], "bakery")
            compound = rows[1]["provider_facts"]
            self.assertEqual(compound["taxonomy"]["primary"], "restaurant")
            self.assertEqual(compound["taxonomy"]["alternate"], ["cafe"])

    def test_osm_adapter_accepts_regional_extract_directory(self) -> None:
        """A sorted regional source set has one aggregate source identity."""

        extracts = (
            (
                "a.osm",
                ((101, "First Cafe", 33.75, -84.39),),
            ),
            (
                "b.osm",
                (
                    (101, "First Cafe", 33.75, -84.39),
                    (202, "Second Bakery", 40.71, -74.00),
                ),
            ),
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_root = root / "osm-extracts"
            source_root.mkdir()
            for filename, records in extracts:
                nodes = "".join(
                    f'''  <node id="{identifier}" lat="{latitude}" lon="{longitude}">
    <tag k="name" v="{name}"/>
    <tag k="amenity" v="cafe"/>
  </node>
'''
                    for identifier, name, latitude, longitude in records
                )
                (source_root / filename).write_text(
                    f"""<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="place-dataset-method-test">
{nodes}
</osm>
""",
                    encoding="utf-8",
                )
            (source_root / "README.txt").write_text(
                "not part of the source inventory\n", encoding="utf-8"
            )
            output = root / "osm.jsonl"
            manifest = adapt_osm(
                source_path=source_root,
                source_uri="https://example.test/osm-extracts/",
                source_release="2026-08-01",
                selection_path=ROOT / "config/source-selection.json",
                output_path=output,
                chunk_size=1,
            )

            self.assertEqual(
                [row["provider_id"] for row in read_jsonl(output)],
                ["node/101", "node/202"],
            )
            self.assertEqual(
                [item["filename"] for item in manifest["source"]["files"]],
                ["a.osm", "b.osm"],
            )
            self.assertEqual(manifest["stats"]["collapsed_overlap_records"], 1)
            self.assertEqual(
                verify_source_manifest(
                    manifest_path=output.with_name(output.name + ".manifest.json"),
                    source_path=source_root,
                    output_path=output,
                    selection_path=ROOT / "config/source-selection.json",
                    expected_provider="osm",
                    expected_source_uri="https://example.test/osm-extracts/",
                    expected_source_release="2026-08-01",
                    expected_bbox=None,
                )["canonical"]["records"],
                2,
            )

    def test_osm_adapter_orders_overpass_xml_ways(self) -> None:
        """Valid unordered Overpass XML is normalized before area assembly."""

        source = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="place-dataset-method-test">
  <node id="1" lat="33.7500" lon="-84.3900"/>
  <node id="2" lat="33.7500" lon="-84.3800"/>
  <node id="3" lat="33.7600" lon="-84.3800"/>
  <node id="4" lat="33.7600" lon="-84.3900"/>
  <way id="20">
    <nd ref="1"/><nd ref="2"/><nd ref="3"/><nd ref="4"/><nd ref="1"/>
    <tag k="name" v="Later Identifier Cafe"/>
    <tag k="amenity" v="cafe"/>
  </way>
  <way id="10">
    <nd ref="1"/><nd ref="2"/><nd ref="3"/><nd ref="4"/><nd ref="1"/>
    <tag k="name" v="Earlier Identifier Cafe"/>
    <tag k="amenity" v="cafe"/>
  </way>
</osm>
"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_path = root / "overpass.osm"
            output = root / "osm.jsonl"
            source_path.write_text(source, encoding="utf-8")

            adapt_osm(
                source_path=source_path,
                source_uri="https://example.test/overpass",
                source_release="2026-08-10T00:00:00Z",
                selection_path=ROOT / "config/source-selection.json",
                output_path=output,
            )

            self.assertEqual(
                [row["provider_id"] for row in read_jsonl(output)],
                ["way/10", "way/20"],
            )

    def test_osm_adapter_emits_tagged_multipolygon_relations(self) -> None:
        """A food relation is emitted once from its assembled outer geometry."""

        source = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="place-dataset-method-test">
  <node id="1" lat="33.7500" lon="-84.3900"/>
  <node id="2" lat="33.7500" lon="-84.3800"/>
  <node id="3" lat="33.7600" lon="-84.3800"/>
  <node id="4" lat="33.7600" lon="-84.3900"/>
  <way id="10">
    <nd ref="1"/><nd ref="2"/><nd ref="3"/><nd ref="4"/><nd ref="1"/>
  </way>
  <relation id="20" version="4" timestamp="2026-08-03T00:00:00Z">
    <member type="way" ref="10" role="outer"/>
    <tag k="type" v="multipolygon"/>
    <tag k="name" v="Fixture Food Hall"/>
    <tag k="amenity" v="food_court"/>
  </relation>
</osm>
"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_path = root / "relation.osm"
            output = root / "osm.jsonl"
            source_path.write_text(source, encoding="utf-8")
            adapt_osm(
                source_path=source_path,
                source_uri="https://example.test/relation.osm",
                source_release="2026-08-03",
                selection_path=ROOT / "config/source-selection.json",
                output_path=output,
            )

            rows = read_jsonl(output)
            self.assertEqual([row["provider_id"] for row in rows], ["relation/20"])
            self.assertEqual(rows[0]["longitude"], -84.385)
            self.assertEqual(rows[0]["latitude"], 33.755)


@unittest.skipUnless(HAS_DUCKDB, "source-adapters extra is not installed")
class OvertureSourceAdapterTests(unittest.TestCase):
    """Verify nested Places GeoParquet conversion and immutable shard identity."""

    def test_overture_adapter_selects_taxonomy_and_name_recovery(self) -> None:
        """Food taxonomy and uncategorized-name recovery match shared policy."""

        import duckdb

        rows = [
            {
                "id": "ov-food",
                "names": {
                    "primary": "Fixture Restaurant",
                    "common": {
                        "en": "Fixture Restaurant",
                        "ko": "픽스처 식당",
                    },
                    "rules": [
                        {
                            "value": "Fixture Dining",
                            "language": "en",
                            "variant": "alternate",
                        }
                    ],
                },
                "taxonomy": {
                    "primary": "restaurant",
                    "alternates": ["korean_restaurant"],
                    "hierarchy": ["food_and_drink", "restaurant"],
                },
                "basic_category": "restaurant",
                "confidence": 0.91,
                "operating_status": "open",
                "addresses": [
                    {
                        "freeform": "10 Peachtree\u0000 St",
                        "locality": "Atlanta",
                        "region": "GA",
                        "postcode": "30303",
                        "country": "US",
                    }
                ],
                "websites": ["https://restaurant.example"],
                "socials": ["https://instagram.com/fixture"],
                "emails": ["hello@restaurant.example"],
                "phones": ["+14045550100"],
                "brand": {"names": {"primary": "Fixture"}, "wikidata": "Q1"},
                "sources": [
                    {
                        "dataset": "fixture",
                        "record_id": "source-1",
                        "update_time": "2026-08-01T00:00:00Z",
                        "license": "fixture-license",
                        "property": "fixture-property",
                        "confidence": 0.8,
                    }
                ],
                "version": 4,
                "bbox": {"xmin": -84.3900, "ymin": 33.7500},
            },
            {
                "id": "ov-recovered",
                "names": {"primary": "Aloha Poke", "common": None, "rules": None},
                "taxonomy": {"primary": None, "alternates": None, "hierarchy": None},
                "basic_category": None,
                "confidence": 0.42,
                "operating_status": None,
                "addresses": None,
                "websites": None,
                "socials": None,
                "emails": None,
                "phones": None,
                "brand": None,
                "sources": None,
                "version": 1,
                "bbox": {"xmin": -84.4000, "ymin": 33.7600},
            },
            {
                "id": "ov-closed",
                "names": {"primary": "Closed Cafe", "common": None, "rules": None},
                "taxonomy": {
                    "primary": "cafe",
                    "alternates": None,
                    "hierarchy": ["food_and_drink"],
                },
                "basic_category": "cafe",
                "confidence": 0.9,
                "operating_status": "permanently_closed",
                "addresses": None,
                "websites": None,
                "socials": None,
                "emails": None,
                "phones": None,
                "brand": None,
                "sources": None,
                "version": 1,
                "bbox": {"xmin": -84.4100, "ymin": 33.7700},
            },
            {
                "id": "ov-non-food",
                "names": {"primary": "Fixture Bank", "common": None, "rules": None},
                "taxonomy": {
                    "primary": "bank",
                    "alternates": None,
                    "hierarchy": ["service"],
                },
                "basic_category": "bank",
                "confidence": 0.8,
                "operating_status": "open",
                "addresses": None,
                "websites": None,
                "socials": None,
                "emails": None,
                "phones": None,
                "brand": None,
                "sources": None,
                "version": 1,
                "bbox": {"xmin": -84.4200, "ymin": 33.7800},
            },
            {
                "id": "ov-substring-false-positive",
                "names": {
                    "primary": "FixAce - iPhone Repair",
                    "common": None,
                    "rules": None,
                },
                "taxonomy": {"primary": None, "alternates": None, "hierarchy": None},
                "basic_category": None,
                "confidence": 0.8,
                "operating_status": "open",
                "addresses": None,
                "websites": None,
                "socials": None,
                "emails": None,
                "phones": None,
                "brand": None,
                "sources": None,
                "version": 1,
                "bbox": {"xmin": -84.4300, "ymin": 33.7900},
            },
        ]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_root = root / "source"
            source_root.mkdir()
            source_json = root / "source.jsonl"
            source_json.write_text(
                "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
                encoding="utf-8",
            )
            source_parquet = source_root / "places.parquet"
            connection = duckdb.connect(":memory:")
            try:
                connection.read_json(str(source_json)).write_parquet(
                    str(source_parquet)
                )
            finally:
                connection.close()
            output = root / "overture.jsonl"
            manifest = adapt_overture(
                source_path=source_root,
                source_uri="s3://overturemaps-us-west-2/release/fixture/theme=places/type=place",
                source_release="fixture",
                selection_path=ROOT / "config/source-selection.json",
                output_path=output,
                bbox=(-85, 33, -84, 34),
                chunk_size=1,
                fetch_size=1,
            )

            converted = read_jsonl(output)
            self.assertEqual(
                [row["provider_id"] for row in converted],
                ["ov-food", "ov-recovered"],
            )
            self.assertEqual(
                converted[0]["provider_facts"]["names"]["records"],
                [
                    {"kind": "alternate", "language": "en", "value": "Fixture Dining"},
                    {"kind": "common", "language": "en", "value": "Fixture Restaurant"},
                    {"kind": "common", "language": "ko", "value": "픽스처 식당"},
                ],
            )
            self.assertEqual(
                converted[0]["provider_facts"]["names"]["primary_language"],
                "en",
            )
            self.assertEqual(converted[0]["provider_facts"]["feature_version"], 4)
            self.assertEqual(converted[0]["address"]["street"], "10 Peachtree St")
            self.assertEqual(converted[0]["address"]["city"], "Atlanta")
            self.assertEqual(
                converted[0]["categories"], ["restaurant", "korean_restaurant"]
            )
            self.assertEqual(converted[1]["categories"], ["restaurant"])
            self.assertEqual(converted[1]["provider_facts"]["taxonomy"]["primary"], "")
            self.assertEqual(manifest["canonical"]["records"], 2)
            self.assertEqual(manifest["stats"]["selected_taxonomy"], 1)
            self.assertEqual(manifest["stats"]["selected_name_recovery"], 1)
            self.assertEqual(manifest["stats"]["skipped_closed"], 1)
            self.assertEqual(manifest["stats"]["skipped_non_food"], 2)
            self.assertEqual(
                manifest["source"]["files"][0]["filename"], "places.parquet"
            )
            self.assertEqual(
                verify_source_manifest(
                    manifest_path=output.with_name(output.name + ".manifest.json"),
                    source_path=source_root,
                    output_path=output,
                    selection_path=ROOT / "config/source-selection.json",
                    expected_provider="overture",
                    expected_source_uri=(
                        "s3://overturemaps-us-west-2/release/fixture/"
                        "theme=places/type=place"
                    ),
                    expected_source_release="fixture",
                    expected_bbox=(-85, 33, -84, 34),
                )["canonical"]["records"],
                2,
            )


if __name__ == "__main__":
    unittest.main()
