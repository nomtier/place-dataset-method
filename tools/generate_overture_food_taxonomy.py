#!/usr/bin/env python3
"""Generate the reusable food taxonomy from Overture's official CSV.

The generator copies source category identifiers, hierarchy paths, basic
categories, and redirects. Maintainers run it when Overture publishes a new
taxonomy release.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from pathlib import Path
from typing import Any


def sha256_file(path: Path) -> str:
    """Return the SHA-256 digest used to pin the official source table."""

    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parser() -> argparse.ArgumentParser:
    """Create the maintainer-only taxonomy generator parser."""

    result = argparse.ArgumentParser()
    result.add_argument("--csv", type=Path, required=True)
    result.add_argument("--repository", required=True)
    result.add_argument("--commit", required=True)
    result.add_argument("--source-path", required=True)
    result.add_argument("--taxonomy-release", required=True)
    result.add_argument("--output", type=Path, required=True)
    return result


def build_taxonomy(arguments: argparse.Namespace) -> dict[str, Any]:
    """Extract active food categories and historical source redirects."""

    categories: dict[str, dict[str, Any]] = {}
    redirects: dict[str, str] = {}
    with arguments.csv.open(encoding="utf-8-sig", newline="") as source:
        rows = csv.DictReader(source)
        for row in rows:
            if row.get("Group (L0)") != "food_and_drink":
                continue
            category = (row.get("New Primary Category") or "").strip()
            hierarchy = [
                value.strip()
                for value in (row.get("New Primary Hierarchy") or "").split(">")
                if value.strip()
            ]
            if not category or not hierarchy or hierarchy[-1] != category:
                raise ValueError(f"invalid food taxonomy row for {category!r}")
            metadata = {
                "basic_category": (row.get("New Basic Level Category") or "").strip(),
                "hierarchy": hierarchy,
            }
            existing = categories.get(category)
            if existing is not None and existing != metadata:
                raise ValueError(f"conflicting taxonomy rows for {category}")
            categories[category] = metadata

            old_category = (row.get("Old Primary Category") or "").strip()
            redirect = (row.get("PC Redirect To") or category).strip()
            if old_category and old_category != category:
                redirects[old_category] = redirect

    unknown_redirects = sorted(set(redirects.values()) - set(categories))
    if unknown_redirects:
        raise ValueError(
            "food taxonomy redirects reference unknown categories: "
            + ", ".join(unknown_redirects)
        )
    return {
        "schema_version": 1,
        "taxonomy_release": arguments.taxonomy_release,
        "source": {
            "repository": arguments.repository,
            "commit": arguments.commit,
            "path": arguments.source_path,
            "sha256": sha256_file(arguments.csv),
        },
        "categories": dict(sorted(categories.items())),
        "redirects": dict(sorted(redirects.items())),
    }


def main() -> int:
    """Write one deterministic generated taxonomy file."""

    arguments = parser().parse_args()
    taxonomy = build_taxonomy(arguments)
    arguments.output.parent.mkdir(parents=True, exist_ok=True)
    arguments.output.write_text(
        json.dumps(taxonomy, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(
        f"wrote {len(taxonomy['categories'])} categories and "
        f"{len(taxonomy['redirects'])} redirects to {arguments.output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
