"""Tests for bounded provider-dataset delta construction and replay."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from place_dataset_method.canonical import canonical_json, sha256_file
from place_dataset_method.dataset_delta import build_delta, verify_delta
from place_dataset_method.pipeline import provider_state_digest


def write_jsonl(path: Path, rows: list[dict]) -> None:
    """Write caller-ordered canonical fixture rows."""

    path.write_text(
        "".join(canonical_json(row) + "\n" for row in rows),
        encoding="utf-8",
    )


def write_release(
    root: Path,
    release_id: str,
    places: list[dict],
    aliases: list[dict],
) -> None:
    """Create the minimal verified output identity consumed by delta tests."""

    root.mkdir()
    write_jsonl(root / "provider-places.jsonl", places)
    write_jsonl(root / "provider-aliases.jsonl", aliases)
    outputs = {
        filename: {
            "records": len(places)
            if filename == "provider-places.jsonl"
            else len(aliases),
            "sha256": sha256_file(root / filename),
        }
        for filename in ("provider-aliases.jsonl", "provider-places.jsonl")
    }
    manifest = {
        "release_id": release_id,
        "outputs": outputs,
        "provider_state_sha256": provider_state_digest(
            {filename: metadata["sha256"] for filename, metadata in outputs.items()}
        ),
    }
    (root / "manifest.json").write_text(
        canonical_json(manifest) + "\n", encoding="utf-8"
    )


class DatasetDeltaTests(unittest.TestCase):
    """Exercise additions, changes, removals, and deterministic replay."""

    def test_delta_reconstructs_exact_target_outputs(self) -> None:
        """A mixed place and alias change set recreates the target byte for byte."""

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            previous = root / "previous"
            current = root / "current"
            delta = root / "delta"
            write_release(
                previous,
                "previous",
                [
                    {"canonical_provider_id": "osm:a", "name": "Old"},
                    {"canonical_provider_id": "osm:b", "name": "Removed"},
                ],
                [
                    {
                        "dropped_provider_id": "osm:x",
                        "canonical_provider_id": "osm:a",
                        "reason": "fixture",
                    }
                ],
            )
            write_release(
                current,
                "current",
                [
                    {"canonical_provider_id": "osm:a", "name": "Changed"},
                    {"canonical_provider_id": "osm:c", "name": "Added"},
                ],
                [
                    {
                        "dropped_provider_id": "osm:x",
                        "canonical_provider_id": "osm:c",
                        "reason": "fixture",
                    },
                    {
                        "dropped_provider_id": "osm:y",
                        "canonical_provider_id": "osm:c",
                        "reason": "fixture",
                    },
                ],
            )

            manifest = build_delta(previous, current, delta)
            self.assertEqual(
                manifest["changes"]["places"],
                {"added": 1, "changed": 1, "removed": 1},
            )
            self.assertEqual(
                manifest["changes"]["aliases"],
                {"added": 1, "changed": 1, "removed": 0},
            )
            self.assertEqual(verify_delta(previous, delta), manifest)

    def test_identical_datasets_do_not_create_empty_delta(self) -> None:
        """An unchanged state is reported explicitly instead of publishing noise."""

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            previous = root / "previous"
            current = root / "current"
            rows = [{"canonical_provider_id": "osm:a", "name": "Same"}]
            write_release(previous, "previous", rows, [])
            write_release(current, "current", rows, [])
            with self.assertRaisesRegex(ValueError, "identical"):
                build_delta(previous, current, root / "delta")


if __name__ == "__main__":
    unittest.main()
