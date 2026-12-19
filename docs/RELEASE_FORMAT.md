# Artifact formats

## Complete local dataset

A complete dataset contains:

```text
inputs/
method-config/
review/
evidence/
provider-places.jsonl
provider-aliases.jsonl
manifest.json
checksums.sha256
```

`provider-places.jsonl` contains one canonical place per line. Each place keeps
every source observation removed by duplicate resolution.

`provider-aliases.jsonl` maps every removed provider ID to its final canonical
provider ID.

`review/` contains the unknown-value summary and every exact occurrence.

The dataset verifier rejects missing or extra files, source drift, non-canonical
JSON, unsorted identities, lost observations, invalid aliases, hash mismatches,
and deterministic replay differences.

## Dataset delta

A delta contains:

```text
place-upserts.jsonl
place-removals.jsonl
alias-upserts.jsonl
alias-removals.jsonl
manifest.json
checksums.sha256
```

Upserts contain complete target rows. Removals contain only the relation key.
The manifest records added, changed, and removed counts and binds both the
previous and target dataset identities.

## Method-only package

A method package contains:

```text
method/source.tar.gz
config/
evidence/
release-spec.json
manifest.json
checksums.sha256
```

`config/` contains only reusable method files:

- `source-selection.json`
- `osm-tag-map.json`
- `overture-food-taxonomy.json`
- `dedup-policy.json`
- `confidence-policy.json`

The package verifier rejects any canonical input, generated place output,
alias output, or per-record alteration ledger.
