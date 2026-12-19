# Source licenses and notices

## OpenStreetMap

OpenStreetMap data is available under the Open Database License 1.0.

- Data: https://www.openstreetmap.org/copyright
- License: https://opendatacommons.org/licenses/odbl/1-0/

Required attribution:

> Contains information from OpenStreetMap, which is made available under the
> Open Database License (ODbL).

## Overture Maps Places

The exact Overture release must be recorded in each release manifest. Overture
publishes current source-level notices at:

https://docs.overturemaps.org/attribution/

At the time this repository was prepared, Places included data under
CDLA-Permissive-2.0, Apache-2.0, and CC0. Foursquare data requires preservation
of its Apache NOTICE. Do not rely on this summary for a later release. Archive
the attribution page and notices used by every build.

## Additional sources

This method accepts only `osm` and `overture` provider records. Adding another
provider requires all of the following:

1. A reviewed compatible license.
2. Preserved attribution and notices.
3. A source-contract version change.
4. A method release describing the new interaction.
5. Updated fixtures and deterministic-output tests.
