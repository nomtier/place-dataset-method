"""Command-line interface for provider release builds and verification."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .dataset_delta import build_delta, verify_delta
from .geographic_scope import load_geographic_scope
from .method_package import build_method_package, verify_method_package
from .osm_source import adapt_osm, extract_osm_reference
from .overture_source import adapt_overture
from .pipeline import build_release, verify_release
from .preparation import prepare_release_config, verify_prepared_release_config
from .progress import render_progress, reporter
from .source_adapter import parse_bbox, verify_source_manifest


def parser() -> argparse.ArgumentParser:
    """Create the public command parser."""

    root = argparse.ArgumentParser(prog="place-dataset-method")
    commands = root.add_subparsers(dest="command", required=True)

    build = commands.add_parser("build", help="build one provider release")
    build.add_argument("--overture", type=Path, required=True)
    build.add_argument("--osm", type=Path, required=True)
    build.add_argument("--release-spec", type=Path, required=True)
    build.add_argument("--evidence", type=Path, required=True)
    build.add_argument("--output", type=Path, required=True)
    build.add_argument("--config", type=Path, default=Path("config"))
    build.add_argument("--method-root", type=Path, default=Path("."))
    build.add_argument(
        "--fixture",
        action="store_true",
        help="build the synthetic fixture without tagged Git release identity",
    )

    verify = commands.add_parser("verify", help="verify one provider release")
    verify.add_argument("--release", type=Path, required=True)
    verify.add_argument("--method-root", type=Path, default=Path("."))

    package = commands.add_parser(
        "package-method",
        help="package method source, rules, source pins, and notices only",
    )
    package.add_argument("--overture", type=Path, required=True)
    package.add_argument("--osm", type=Path, required=True)
    package.add_argument("--release-spec", type=Path, required=True)
    package.add_argument("--evidence", type=Path, required=True)
    package.add_argument("--output", type=Path, required=True)
    package.add_argument("--config", type=Path, default=Path("config"))
    package.add_argument("--method-root", type=Path, default=Path("."))
    package.add_argument("--fixture", action="store_true")

    verify_package = commands.add_parser(
        "verify-method-package",
        help="verify a method-only publication package",
    )
    verify_package.add_argument("--package", type=Path, required=True)

    delta = commands.add_parser(
        "build-delta",
        help="emit changed, added, and removed rows between provider datasets",
    )
    delta.add_argument("--previous", type=Path, required=True)
    delta.add_argument("--current", type=Path, required=True)
    delta.add_argument("--output", type=Path, required=True)

    verify_delta_parser = commands.add_parser(
        "verify-delta",
        help="replay a provider-dataset delta against its previous dataset",
    )
    verify_delta_parser.add_argument("--previous", type=Path, required=True)
    verify_delta_parser.add_argument("--delta", type=Path, required=True)

    osm = commands.add_parser(
        "adapt-osm",
        help="convert one pinned OSM PBF or XML snapshot to canonical JSONL",
    )
    osm.add_argument("--source", type=Path, required=True)
    osm.add_argument("--source-uri", required=True)
    osm.add_argument("--source-release", required=True)
    osm.add_argument("--output", type=Path, required=True)
    osm.add_argument(
        "--selection", type=Path, default=Path("config/source-selection.json")
    )
    osm.add_argument("--bbox", help="optional xmin,ymin,xmax,ymax scope")
    osm.add_argument(
        "--scope-geojson",
        type=Path,
        help="optional Polygon, MultiPolygon, or feature collection scope",
    )
    osm.add_argument("--location-index", default="flex_mem")
    osm.add_argument(
        "--reference-source",
        type=Path,
        help="verified reference-complete PBF prepared from the raw source",
    )
    osm.add_argument("--chunk-size", type=int, default=50_000)

    extract_osm = commands.add_parser(
        "extract-osm",
        help="prepare a reusable reference-complete food-place OSM PBF",
    )
    extract_osm.add_argument("--source", type=Path, required=True)
    extract_osm.add_argument("--output", type=Path, required=True)
    extract_osm.add_argument(
        "--selection", type=Path, default=Path("config/source-selection.json")
    )

    overture = commands.add_parser(
        "adapt-overture",
        help="convert pinned Overture Places GeoParquet to canonical JSONL",
    )
    overture.add_argument("--source", type=Path, required=True)
    overture.add_argument("--source-uri", required=True)
    overture.add_argument("--source-release", required=True)
    overture.add_argument("--output", type=Path, required=True)
    overture.add_argument(
        "--selection", type=Path, default=Path("config/source-selection.json")
    )
    overture.add_argument("--bbox", help="optional xmin,ymin,xmax,ymax scope")
    overture.add_argument(
        "--scope-geojson",
        type=Path,
        help="optional Polygon, MultiPolygon, or feature collection scope",
    )
    overture.add_argument("--chunk-size", type=int, default=50_000)

    prepare = commands.add_parser(
        "prepare-ledgers",
        help="prepare local tag, alias, and unknown-value intermediates",
    )
    prepare.add_argument("--overture", type=Path, required=True)
    prepare.add_argument("--osm", type=Path, required=True)
    prepare.add_argument("--config", type=Path, default=Path("config"))
    prepare.add_argument("--output", type=Path, required=True)

    verify_preparation = commands.add_parser(
        "verify-preparation",
        help="verify that generated ledgers still match every authoring input",
    )
    verify_preparation.add_argument("--overture", type=Path, required=True)
    verify_preparation.add_argument("--osm", type=Path, required=True)
    verify_preparation.add_argument("--config", type=Path, default=Path("config"))
    verify_preparation.add_argument("--prepared", type=Path, required=True)

    verify_source = commands.add_parser(
        "verify-source",
        help="verify one canonical source and its raw-source sidecar",
    )
    verify_source.add_argument("--manifest", type=Path, required=True)
    verify_source.add_argument("--source", type=Path, required=True)
    verify_source.add_argument("--output", type=Path, required=True)
    verify_source.add_argument(
        "--selection", type=Path, default=Path("config/source-selection.json")
    )
    verify_source.add_argument("--provider", choices=("osm", "overture"), required=True)
    verify_source.add_argument("--source-uri", required=True)
    verify_source.add_argument("--source-release", required=True)
    verify_source.add_argument("--bbox", help="expected xmin,ymin,xmax,ymax scope")
    verify_source.add_argument(
        "--scope-geojson",
        type=Path,
        help="expected Polygon, MultiPolygon, or feature collection scope",
    )

    monitor = commands.add_parser(
        "monitor",
        help="show progress for the current or most recent method command",
    )
    monitor.add_argument(
        "--progress-file",
        type=Path,
        help="progress path; defaults to PLACE_DATASET_METHOD_PROGRESS_PATH or work/progress.json",
    )
    return root


def main() -> int:
    """Run one build or verification command and print its manifest."""

    arguments = parser().parse_args()
    if arguments.command == "monitor":
        try:
            print(render_progress(arguments.progress_file))
        except ValueError as error:
            raise SystemExit(f"error: {error}") from error
        return 0

    progress = reporter()
    progress.start(arguments.command)
    try:
        if arguments.command == "build":
            manifest = build_release(
                overture_path=arguments.overture,
                osm_path=arguments.osm,
                config_root=arguments.config,
                release_spec_path=arguments.release_spec,
                evidence_root=arguments.evidence,
                output_root=arguments.output,
                method_root=arguments.method_root,
                fixture=arguments.fixture,
            )
        elif arguments.command == "verify":
            manifest = verify_release(
                arguments.release,
                method_root=arguments.method_root,
            )
        elif arguments.command == "package-method":
            from .pipeline import load_release_spec

            manifest = build_method_package(
                overture_path=arguments.overture,
                osm_path=arguments.osm,
                config_root=arguments.config,
                release_spec=load_release_spec(arguments.release_spec),
                evidence_root=arguments.evidence,
                method_root=arguments.method_root,
                output_root=arguments.output,
                fixture=arguments.fixture,
            )
        elif arguments.command == "verify-method-package":
            manifest = verify_method_package(arguments.package)
        elif arguments.command == "build-delta":
            manifest = build_delta(
                arguments.previous,
                arguments.current,
                arguments.output,
            )
        elif arguments.command == "verify-delta":
            manifest = verify_delta(arguments.previous, arguments.delta)
        elif arguments.command == "adapt-osm":
            manifest = adapt_osm(
                source_path=arguments.source,
                source_uri=arguments.source_uri,
                source_release=arguments.source_release,
                selection_path=arguments.selection,
                output_path=arguments.output,
                bbox=parse_bbox(arguments.bbox),
                geographic_scope=load_geographic_scope(arguments.scope_geojson),
                reference_source_path=arguments.reference_source,
                location_index=arguments.location_index,
                chunk_size=arguments.chunk_size,
            )
        elif arguments.command == "extract-osm":
            manifest = extract_osm_reference(
                source_path=arguments.source,
                selection_path=arguments.selection,
                output_path=arguments.output,
            )
        elif arguments.command == "adapt-overture":
            manifest = adapt_overture(
                source_path=arguments.source,
                source_uri=arguments.source_uri,
                source_release=arguments.source_release,
                selection_path=arguments.selection,
                output_path=arguments.output,
                bbox=parse_bbox(arguments.bbox),
                geographic_scope=load_geographic_scope(arguments.scope_geojson),
                chunk_size=arguments.chunk_size,
            )
        elif arguments.command == "prepare-ledgers":
            manifest = prepare_release_config(
                overture_path=arguments.overture,
                osm_path=arguments.osm,
                template_config_root=arguments.config,
                output_root=arguments.output,
            )
        elif arguments.command == "verify-preparation":
            manifest = verify_prepared_release_config(
                overture_path=arguments.overture,
                osm_path=arguments.osm,
                template_config_root=arguments.config,
                output_root=arguments.prepared,
            )
        else:
            manifest = verify_source_manifest(
                manifest_path=arguments.manifest,
                source_path=arguments.source,
                output_path=arguments.output,
                selection_path=arguments.selection,
                expected_provider=arguments.provider,
                expected_source_uri=arguments.source_uri,
                expected_source_release=arguments.source_release,
                expected_bbox=parse_bbox(arguments.bbox),
                expected_geographic_scope=load_geographic_scope(
                    arguments.scope_geojson
                ),
            )
    except (OSError, ValueError) as error:
        progress.fail(str(error))
        raise SystemExit(f"error: {error}") from error
    except Exception as error:
        progress.fail(str(error))
        raise
    progress.succeed()
    print(json.dumps(manifest, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
