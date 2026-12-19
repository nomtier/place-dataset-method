# Reproduction instructions

## 0. Install the locked adapter environment

Create a virtual environment and install `requirements-source-adapters.lock`
with `pip --require-hashes`, then install this method checkout with `--no-deps`.
The exact DuckDB and pyosmium versions are also recorded in every source
sidecar and checked before cached canonical output can be reused.

## 1. Pin source releases

Record the exact Overture release and OSM snapshot. Preserve source URIs,
release-specific notices, and raw file checksums. Do not substitute a later live
query for the recorded OSM snapshot.

## 2. Adapt each provider independently

For a planet or other broad OSM source, run `extract-osm` first and pass its
output to `adapt-osm --reference-source`. Repeating extraction against the same
raw source and selection policy verifies and reuses the compact PBF. The
adapter rejects a missing, modified, or differently configured extract.

Run `adapt-osm` and `adapt-overture` as shown in the README. Use `--bbox` for
one rectangular region or `--scope-geojson` for an exact polygon or union of
regions. The options are mutually exclusive. Omit both for complete coverage.

Verify each adapter sidecar before continuing:

```bash
PYTHONPATH=src .venv/bin/python -m place_dataset_method.cli verify-source \
  --manifest /data/place-build/osm.jsonl.manifest.json \
  --source /data/osm/region.osm.pbf \
  --output /data/place-build/osm.jsonl \
  --selection config/source-selection.json \
  --provider osm \
  --source-uri https://download.example/region.osm.pbf \
  --source-release 2026-08-01
```

The verifier streams canonical rows and does not materialize a complete source
in memory.

Run `just monitor` from another terminal while an adapter, preparation, build,
or verification command is active. Set `PLACE_DATASET_METHOD_PROGRESS_PATH`
for both processes when progress should live outside the repository workspace.

## 3. Review unknown source values

Run `prepare-ledgers`. The command writes:

- `unknown-provider-values.json` for grouped counts;
- `unknown-provider-value-occurrences.jsonl` for every provider ID and field;
- `provider-tag-alterations.jsonl` for exact classifications;
- `provider-aliases.jsonl` for exact duplicate decisions.

Unknown values do not fail preparation. Update the reusable source mapping,
rerun preparation, and compare the occurrence report when a new value should be
recognized.

## 4. Build and verify

Create a release specification satisfying `schemas/release-spec.schema.json`.
It identifies both source releases, canonical hashes, licenses, attribution,
coverage, and evidence files.

Run `build`, then `verify`. A tagged build requires a clean checkout at an exact
Git tag and a publishable `origin`. A fixture build uses `--fixture`.

## 5. Build later deltas

After two complete verified datasets exist, run `build-delta`. Its verifier
reconstructs the target from the previous dataset and the four sorted delta
relations. It rejects unknown removals, conflicting operations, no-op upserts,
incorrect counts, and target hash differences.

## 6. Build the method-only package

Run `package-method` against the same source identities and evidence used by the
dataset build. The command verifies those inputs but does not copy their record
data into the package.

Run `verify-method-package` and publish the tagged method repository plus the
method package at stable URLs. Retain every referenced tag and package.
