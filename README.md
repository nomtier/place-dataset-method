# Place dataset method

This repository contains a deterministic method for deriving a provider-place
dataset from pinned OpenStreetMap and Overture Maps inputs.

The publishable method package contains source code, source-selection rules,
source-category mappings, source identities, required notices, and checksums.
It does not contain canonical provider inputs, generated place rows, aliases,
or per-record build intermediates.

## Method scope

The method performs:

- Strict OSM and Overture input adaptation.
- Stable source-native classification.
- Open OSM cuisine-value retention with explicit broad-identity safeguards.
- Independent-source spatial and name deduplication.
- Complete source-observation retention.
- Unknown-value collection without interrupting long runs.
- Deterministic full-dataset and delta output.
- Replay verification for full datasets and deltas.
- Method-only package construction and integrity verification.

The accepted source contract contains only `osm` and `overture` observations.
Schemas are under `schemas/`. Reusable source rules are under `config/`.

## Requirements

Python 3.11 or newer is required. Raw-source adaptation uses optional DuckDB
and pyosmium dependencies.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes \
  -r requirements-source-adapters.lock
.venv/bin/python -m pip install --no-deps -e .
```

## Check the method

```bash
just check-adapters
just verify-example
just verify-method-package-example
```

## Adapt pinned sources

Every path is caller-controlled. Raw inputs, temporary files, canonical inputs,
and outputs may live on separate local volumes.

```bash
PYTHONPATH=src .venv/bin/python -m place_dataset_method.cli extract-osm \
  --source /data/osm/planet-2026-08.osm.pbf \
  --selection config/source-selection.json \
  --output /data/osm/cache/food-reference-2026-08.osm.pbf

PYTHONPATH=src .venv/bin/python -m place_dataset_method.cli adapt-osm \
  --source /data/osm/planet-2026-08.osm.pbf \
  --reference-source /data/osm/cache/food-reference-2026-08.osm.pbf \
  --source-uri https://download.example/planet-2026-08.osm.pbf \
  --source-release 2026-08-01 \
  --output /data/place-build/osm.jsonl

PYTHONPATH=src .venv/bin/python -m place_dataset_method.cli adapt-overture \
  --source /data/overture/2026-08/places \
  --source-uri s3://overturemaps-us-west-2/release/2026-08/theme=places/type=place \
  --source-release 2026-08 \
  --output /data/place-build/overture.jsonl
```

`extract-osm` selects admitted OSM objects before location indexing and area
assembly. It adds the nodes and ways needed to reconstruct selected geometry,
then records the raw-source, policy, runtime, and output hashes in a sidecar.
Repeating the command verifies and reuses that output. `adapt-osm` verifies the
sidecar before reading the compact PBF while retaining the original raw source
as its source identity. This path is strongly recommended for planet files.
Regional files may still be adapted directly.

Use `--bbox xmin,ymin,xmax,ymax` for one rectangular region. Use
`--scope-geojson /data/scope.geojson` for an exact polygon or a union of
regions. The options are mutually exclusive. Both adapters apply the same
point-in-polygon boundary and bind the scope file hash into their sidecars.

Each adapter writes a sidecar that binds the raw file inventory, selection
policy, source release, geographic scope, canonical hash, and record count.

Overture scans default to a 2 GB DuckDB memory budget and two worker threads,
with spill files beside the output. Override them with
`PLACE_DATASET_DUCKDB_MEMORY_LIMIT`, `PLACE_DATASET_DUCKDB_THREADS`, and
`PLACE_DATASET_DUCKDB_TEMP_DIRECTORY` when the host has a different resource
budget.

Global duplicate planning uses SQLite instead of DuckDB. Set
`PLACE_DATASET_SQLITE_MEMORY_LIMIT` to bound its combined page-cache and mmap
budget. The default is `2GB`. Temporary tables remain disk-backed. This value
configures SQLite cache maxima; it is not a process-wide operating-system cap.

Release verification streams provider identities through a temporary SQLite
index instead of materializing source and output files as Python objects.
Deterministic replay and validation workspaces are created beside the release,
so the selected dataset volume also owns their temporary disk use.

## Monitor a run

Every CLI operation writes atomic progress state to `work/progress.json` by
default. Set `PLACE_DATASET_METHOD_PROGRESS_PATH` when an orchestrator needs the state
beside its own run files. Monitoring is read-only and can be stopped or
restarted without affecting the active command.

```bash
just monitor
```

The monitor reports the command, phase number, completed and total records,
average rate, elapsed time, and ETA. A source scan whose final selected-record
count cannot be known in advance reports its count and rate without inventing
an ETA. Later sorting and classification phases have exact totals.

## Build a local dataset

Prepare deterministic local intermediates first:

```bash
PYTHONPATH=src .venv/bin/python -m place_dataset_method.cli prepare-ledgers \
  --overture /data/place-build/overture.jsonl \
  --osm /data/place-build/osm.jsonl \
  --config config \
  --output /data/place-build/release-config
```

Provider aliases are recomputed from the pinned sources and current matching
policy on every release. Historical aliases cannot influence canonical keepers.
Unknown source values are written both as a compact summary and as complete
provider-ID occurrences for later mapping review.

Build and replay-verify the dataset:

```bash
PYTHONPATH=src .venv/bin/python -m place_dataset_method.cli build \
  --overture /data/place-build/overture.jsonl \
  --osm /data/place-build/osm.jsonl \
  --release-spec /data/place-build/release-spec.json \
  --evidence /data/place-build/evidence \
  --config /data/place-build/release-config \
  --method-root . \
  --output /data/place-datasets/2026-08

PYTHONPATH=src .venv/bin/python -m place_dataset_method.cli verify \
  --release /data/place-datasets/2026-08 \
  --method-root .
```

Fixture builds use `--fixture`. They carry `UNCOMMITTED-FIXTURE` and are not
tagged releases.

## Build a delta

After the first complete dataset, later runs can emit only changed records:

```bash
PYTHONPATH=src .venv/bin/python -m place_dataset_method.cli build-delta \
  --previous /data/place-datasets/2026-07 \
  --current /data/place-datasets/2026-08 \
  --output /data/place-deltas/2026-08

PYTHONPATH=src .venv/bin/python -m place_dataset_method.cli verify-delta \
  --previous /data/place-datasets/2026-07 \
  --delta /data/place-deltas/2026-08
```

The delta contains full rows for place and alias upserts, IDs for removals, a
manifest, and checksums. Verification reconstructs the target output and
requires its exact state digest.

## Package the method

```bash
PYTHONPATH=src .venv/bin/python -m place_dataset_method.cli package-method \
  --overture /data/place-build/overture.jsonl \
  --osm /data/place-build/osm.jsonl \
  --release-spec /data/place-build/release-spec.json \
  --evidence /data/place-build/evidence \
  --config config \
  --method-root . \
  --output /data/method-packages/2026-08

PYTHONPATH=src .venv/bin/python -m place_dataset_method.cli verify-method-package \
  --package /data/method-packages/2026-08
```

The method package verifies the pinned source identities but excludes source
records and generated data. It includes the exact tagged method archive,
reusable configuration, release specification, required notices, and a full
checksum inventory.

See:

- `docs/METHOD.md`
- `docs/REPRODUCTION.md`
- `docs/RELEASE_FORMAT.md`
- `docs/SOURCE_LICENSES.md`

## Licenses

- Method software: Apache-2.0.
- OpenStreetMap data and applicable derived data: ODbL 1.0.
- Overture inputs: release-specific upstream licenses and notices.
