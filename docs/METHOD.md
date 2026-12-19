# Provider dataset method

## Source boundary

The method accepts only canonical OSM and Overture place observations. Each
record retains its provider identifier, source release, coordinates, categories
or OSM tags, names, contacts, address candidates, and source provenance. The
published schema rejects undeclared fields.

OSM and Overture adaptation are independent. Neither adapter reads the other
provider. A source change invalidates only that provider's canonical input.
Cross-provider matching begins after both canonical inputs exist.

Raw inputs may be one pinned file or a directory of same-release regional
files. Canonical rows are externally sorted by provider ID. Identical OSM
overlap rows collapse once. Conflicting duplicate IDs fail.

Planet-scale OSM processing first selects admitted food-place objects into a
reference-complete PBF. Referenced nodes and ways have nonessential tags
removed but retain the geometry required by selected ways and multipolygon
relations. The extract is bound to the raw-source and source-selection hashes.
Location indexing and area assembly then operate only on that verified subset.
This preprocessing changes execution cost, not source selection or canonical
records.

## Classification

Overture categories resolve through the complete pinned food-and-drink taxonomy.
The documented Overture primary category remains primary. Alternate, hierarchy,
and basic categories remain attached as source facts.

Categoryless rows may be recovered by whole food terms in their names. The
configured generic `restaurant` fallback keeps those rows discoverable without
claiming a more specific source category. The original empty Overture taxonomy
remains unchanged in the observation, and tag evidence identifies public name
recovery as the source of the fallback. Whole-term matching prevents short
terms such as `pho` from matching unrelated words such as `iPhone`.

OSM `amenity`, `shop`, and reviewed `cuisine` values resolve through
`config/osm-tag-map.json`. A specific structural venue such as `cafe`, `bakery`,
or `pub` remains primary. For a generic restaurant, a concrete cuisine precedes
a venue-like cuisine value, then a specialty. Broad geographic or marketing
labels never become primary identity. Every resolved value remains attached
regardless of which value is primary. Compound structural values are resolved
individually. A non-food amenity on an eligible food shop remains source
evidence but cannot replace the food taxonomy.

The OSM map is a reusable vocabulary translation, not a list of records from
one snapshot. Reviewed values apply to every later snapshot that uses the same
OSM key and value. OSM values remain open-ended, so no finite map is assumed to
be permanently complete. The configured fallback retains an unmapped cuisine as
its normalized source-native tag while also recording every occurrence for
review. Updating the versioned map can later provide a reviewed public mapping
without fetching either provider again.

Unknown values do not stop a run. The method writes a grouped summary and a
complete occurrence file containing provider, source field, raw value,
provider ID, place name, and source release.

Provider categories are categorical facts. OSM and Overture do not provide one
comparable per-category confidence score. The method therefore retains tag
membership and source provenance without assigning a score by category type.

## Duplicate matching

The method stores candidates in Earth-centered Cartesian space. Exact
great-circle distance still decides whether a pair is within the configured
radius. This works across the antimeridian and avoids longitude distortion near
the poles.

Conflicting non-empty localities normally reject a match. An exact cross-provider
name may override that disagreement when both observations also share a full
normalized phone number or the same complete street, postal, and country key.
Website equality is not identity evidence because chains reuse domains.
Same-provider residual matches require exact normalized names. Cross-provider
residual matches may otherwise use exact, substring, or shared-token agreement
under the versioned policy.

Same-provider rows first select independent representatives. A lower-priority
provider may then attach directly to one higher-priority representative.
Existing representatives are never joined through a third nearby observation.
This prevents transitive spatial chains from removing distinct venues.

Keeper ranking uses provider place confidence, resolved source-tag count,
provider priority, and provider ID. The keeper retains every complete source
observation, source release, provider ID, website, phone, and resolved tag.
Every removed provider ID becomes an alias to its final keeper.

Every release recomputes aliases from its pinned sources and current matching
policy. Historical alias decisions never override current source evidence or
become an unpublished reconstruction input.

## Address facts

Canonical records retain rendered addresses and structured address candidates
from their pinned sources. Duplicate resolution preserves addresses on both
keepers and aliased observations. The method does not infer administrative
divisions absent from those sources.

## Determinism

Canonical inputs, classification rows, aliases, places, and delta relations are
strictly sorted and serialized as canonical JSON Lines. Manifests bind source
identities, configuration, evidence, counts, hashes, and aggregate state.

A complete dataset verification rebuilds provider outputs and requires exact
hashes. Delta verification applies upserts and removals to the previous dataset
and requires the target state digest.

## Package boundary

The method-only package contains:

- the exact tagged source archive;
- reusable source selection and category mappings;
- pinned Overture taxonomy identity;
- source release identities and geographic coverage;
- release-specific licenses, attribution, and notices;
- a complete checksum inventory.

It excludes canonical provider inputs, generated provider datasets, alias rows,
per-record classification rows, and unknown-value occurrence data.
