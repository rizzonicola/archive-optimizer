"""CLI behaviour that does not need the external photo/video tools."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.helpers import make_zip_archive, read_report, run_cli


class CliIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="opt-cli-")
        self.root = Path(self.tmp.name)
        self.src = self.root / "in"
        self.out = self.root / "out"
        self.state = self.root / "state.sqlite3"
        self.report = self.root / "report.csv"
        self.src.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *extra: object, report: Path | None = None):
        return run_cli(
            "--input", self.src, "--output", self.out,
            "--state-db", self.state, "--report", report or self.report,
            "--timeout", "120", *extra,
        )

    def test_resume_skips_unchanged_and_reprocesses_changed(self):
        first = self.src / "a.json"
        second = self.src / "b.json"
        first.write_bytes(b'{"n": 1}')
        second.write_bytes(b'{"n": 2}')
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual((self.out / "a.json").read_bytes(), b'{"n": 1}')

        first.write_bytes(b'{"n": 111}')
        report2 = self.root / "report2.csv"
        proc = self._run("--resume", report=report2)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("già completati: 1", proc.stdout)
        self.assertEqual((self.out / "a.json").read_bytes(), b'{"n": 111}')
        self.assertEqual((self.out / "b.json").read_bytes(), b'{"n": 2}')
        rows = {r["source"]: r for r in read_report(report2)}
        self.assertEqual(rows["a.json"]["status"], "copied")
        self.assertEqual(rows["b.json"]["status"], "copied")
        self.assertEqual(
            sorted(p.name for p in self.out.iterdir() if p.is_file()),
            ["a.json", "b.json"],
        )

    def test_resume_without_previous_state_fails(self):
        (self.src / "a.json").write_bytes(b"{}")
        proc = self._run("--resume")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("database di stato non esiste", proc.stderr)
        self.assertFalse(self.out.exists())

    def test_corrupt_state_database_fails_cleanly(self):
        (self.src / "a.json").write_bytes(b"{}")
        self.state.write_bytes(b"not a sqlite database" * 100)
        proc = self._run()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("database di stato", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertFalse(self.out.exists())

    def test_second_run_without_resume_reports_conflicts(self):
        (self.src / "a.json").write_bytes(b"{}")
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report1 = self.report.read_bytes()

        report2 = self.root / "report2.csv"
        proc = self._run(report=report2)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        rows = read_report(report2)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "failed")
        self.assertIn("già esistente", rows[0]["reason"])
        self.assertEqual(self.report.read_bytes(), report1)
        self.assertEqual((self.out / "a.json").read_bytes(), b"{}")

    def test_symlinks_are_skipped_with_warning(self):
        target = self.src / "real.json"
        target.write_bytes(b'{"x": 1}')
        os.symlink(target, self.src / "link.json")
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("symlink", proc.stderr)
        self.assertEqual(
            sorted(p.name for p in self.out.iterdir() if p.is_file()), ["real.json"]
        )
        self.assertEqual(len(read_report(self.report)), 1)

    def test_input_zip_inside_output_is_rejected(self):
        archive = self.root / "archive.zip"
        make_zip_archive(archive, {"a.json": b"{}"})
        proc = run_cli(
            "--input", archive, "--output", self.root,
            "--state-db", self.state, "--report", self.root / "r.csv",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("contenuto nella cartella di output", proc.stderr)
        self.assertTrue(archive.is_file())


if __name__ == "__main__":
    unittest.main()
