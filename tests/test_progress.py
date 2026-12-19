"""Tests for durable method progress state and monitor formatting."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from place_dataset_method.progress import (
    ProgressReporter,
    render_progress,
    source_record_total,
)


class ProgressTest(unittest.TestCase):
    """Verify atomic progress state remains useful to independent monitors."""

    def test_reporter_renders_measurable_phase(self) -> None:
        """A measurable phase publishes counts, rate fields, and completion state."""

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "progress.json"
            progress = ProgressReporter(path)
            progress.start("prepare-ledgers")
            progress.begin_phase(
                "Classify provider records",
                1,
                4,
                total=100,
                unit="records",
            )
            progress.update(25, force=True)

            state = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(state["state"], "running")
            self.assertEqual(state["completed"], 25)
            self.assertEqual(state["total"], 100)
            rendered = render_progress(path)
            self.assertIn("[RUNNING: Classify provider records]", rendered)
            self.assertIn("WAITING: Resolve same-source duplicates", rendered)
            self.assertIn("25.00%", rendered)
            self.assertIn("25 / 100 records", rendered)

            progress.succeed()
            completed = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(completed["state"], "succeeded")
            self.assertEqual(completed["completed"], 100)
            self.assertEqual(len(completed["phase_history"]), 1)
            self.assertEqual(
                completed["phase_history"][0]["name"],
                "Classify provider records",
            )
            self.assertEqual(completed["phase_history"][0]["completed"], 100)
            self.assertEqual(completed["phase_history"][0]["state"], "succeeded")

    def test_advancing_phases_records_completed_timing(self) -> None:
        """Starting another phase retains the prior phase's terminal metrics."""

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "progress.json"
            progress = ProgressReporter(path)
            progress.start("prepare-ledgers")
            progress.begin_phase(
                "Classify provider records",
                1,
                4,
                total=100,
                unit="records",
            )
            progress.update(100, force=True)
            progress.begin_phase(
                "Resolve same-source duplicates",
                2,
                4,
                total=80,
                unit="records",
            )

            state = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(state["phase"], "Resolve same-source duplicates")
            self.assertEqual(len(state["phase_history"]), 1)
            self.assertEqual(state["phase_history"][0]["completed"], 100)
            self.assertIsNotNone(state["phase_history"][0]["elapsed_seconds"])
            rendered = render_progress(path)
            self.assertIn("DONE: Classify provider records", rendered)
            self.assertIn("100 records", rendered)
            self.assertIn("[RUNNING: Resolve same-source duplicates]", rendered)

    def test_source_totals_use_adapter_sidecars(self) -> None:
        """Preparation totals come from sidecars instead of rescanning JSONL."""

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            osm = root / "osm.jsonl"
            overture = root / "overture.jsonl"
            for path, records in ((osm, 7), (overture, 11)):
                path.write_text("", encoding="utf-8")
                path.with_name(path.name + ".manifest.json").write_text(
                    json.dumps({"canonical": {"records": records}}),
                    encoding="utf-8",
                )
            self.assertEqual(source_record_total(osm, overture), 18)


if __name__ == "__main__":
    unittest.main()
