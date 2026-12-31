"""CLI behaviour that does not need the external photo/video tools."""

from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import archive_optimizer as cli
from optimizer.source import Entry
from optimizer.tuning import recommended_jobs
from optimizer.util import clear_abort, output_lock, request_abort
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
        # The report tells the current run's outcome: unchanged files are
        # "skipped", not the historical "copied".
        self.assertEqual(rows["b.json"]["status"], "skipped")
        self.assertEqual(
            sorted(p.name for p in self.out.iterdir() if p.is_file()),
            [".opt-lock", "a.json", "b.json"],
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
        # The lock is taken before the state is opened, so the output
        # directory and its (empty, permanent) lock file exist, but no
        # data file was produced.
        self.assertEqual(
            sorted(p.name for p in self.out.iterdir()), [".opt-lock"]
        )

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
            sorted(p.name for p in self.out.iterdir() if p.is_file()),
            [".opt-lock", "real.json"],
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


class CliValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="opt-cli-")
        self.root = Path(self.tmp.name)
        self.src = self.root / "in"
        self.out = self.root / "out"
        self.state = self.root / "state.sqlite3"
        self.report = self.root / "report.csv"
        self.src.mkdir()
        (self.src / "a.json").write_bytes(b"{}")

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *extra: object, report: Path | None = None,
             state: Path | None = None):
        return run_cli(
            "--input", self.src, "--output", self.out,
            "--state-db", state or self.state,
            "--report", report or self.report, *extra,
        )

    def test_existing_report_is_fail_closed(self):
        self.report.write_bytes(b"IMPORTANT")
        proc = self._run()
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("report esiste già", proc.stderr)
        self.assertEqual(self.report.read_bytes(), b"IMPORTANT")
        self.assertFalse(self.out.exists())
        self.assertFalse(self.state.exists())
        # --overwrite explicitly authorises replacing it.
        proc = self._run("--overwrite")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(b"a.json", self.report.read_bytes())

    def test_report_state_temp_inside_output_rejected(self):
        proc = self._run(report=self.out / "innocuo.csv")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("--report non può stare dentro l'output", proc.stderr)
        proc = self._run(state=self.out / "state.sqlite3")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("--state-db non può stare dentro l'output", proc.stderr)
        proc = self._run("--temp-dir", self.out / "tmp")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("--temp-dir non può stare dentro l'output", proc.stderr)
        self.assertFalse(self.out.exists())

    def test_report_fifo_and_hardlink_alias_rejected(self):
        fifo = self.root / "report.fifo"
        os.mkfifo(fifo)
        proc = self._run(report=fifo)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("non è un file regolare", proc.stderr)
        alias = self.root / "alias.csv"
        os.link(self.src / "a.json", alias)
        proc = self._run("--overwrite", report=alias)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("stesso file dell'input", proc.stderr)
        self.assertEqual((self.src / "a.json").read_bytes(), b"{}")

    def test_dry_run_resume_combination_rejected(self):
        proc = self._run("--dry-run", "--resume")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("--dry-run e --resume", proc.stderr)
        self.assertFalse(self.out.exists())
        self.assertFalse(self.state.exists())
        self.assertFalse(self.report.exists())

    def test_numeric_and_opus_validation(self):
        cases = [
            (("--jobs", "65"), "--jobs"),
            (("--jobs", "0"), "--jobs"),
            (("--video-jobs", "17"), "--video-jobs"),
            (("--jobs", "1", "--video-jobs", "2"), "--video-jobs"),
            (("--timeout", "86401"), "--timeout"),
            (("--opus-bitrate", "bogus;rm"), "--opus-bitrate"),
            (("--opus-bitrate", "160"), "--opus-bitrate"),
            (("--jxl-effort", "11"), "--jxl-effort"),
        ]
        for extra, needle in cases:
            with self.subTest(extra=extra):
                proc = self._run(*extra)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn(needle, proc.stderr)
        self.assertFalse(self.out.exists())

    def test_lock_is_taken_before_state_is_created(self):
        self.out.mkdir()
        with output_lock(self.out):
            proc = self._run()
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("già in corso", proc.stderr)
        # The losing process must not have created state or report.
        self.assertFalse(self.state.exists())
        self.assertFalse(self.report.exists())

    def test_non_utf8_name_end_to_end(self):
        raw_name = b"bad-\xff.json"
        fd = os.open(os.path.join(os.fsencode(self.src), raw_name),
                     os.O_CREAT | os.O_WRONLY)
        try:
            os.write(fd, b"{}")
        finally:
            os.close(fd)
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(
            os.path.exists(os.path.join(os.fsencode(self.out), raw_name))
        )
        self.assertIn(raw_name, self.report.read_bytes())

    def test_directory_conflict_fails_only_affected_entries(self):
        (self.src / "sub").mkdir()
        (self.src / "sub" / "b.json").write_bytes(b"{}")
        self.out.mkdir()
        (self.out / "sub").write_bytes(b"blocking file")
        proc = self._run()
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual((self.out / "a.json").read_bytes(), b"{}")
        self.assertEqual((self.out / "sub").read_bytes(), b"blocking file")
        rows = {r["source"]: r for r in read_report(self.report)}
        self.assertEqual(rows["a.json"]["status"], "copied")
        self.assertEqual(rows["sub/b.json"]["status"], "failed")
        self.assertIn("directory di destinazione bloccata",
                      rows["sub/b.json"]["reason"])


class _FakeState:
    def __init__(self):
        self.saved: list[dict] = []
        self.finished: str | None = None

    def save(self, run_id, entry, **kwargs):
        self.saved.append({"key": entry.key, "rel": entry.rel, **kwargs})

    def report_rows(self, run_id):
        return [
            {"key": s["key"], "rel": s["rel"], "dest_rel": s["dest_rel"],
             "kind": "other", "operation": s["operation"],
             "status": s["status"], "src_size": 1,
             "dest_size": s["dest_size"], "verification": "",
             "reason": s["reason"], "error": s["error"],
             "src_sha256": None, "dest_sha256": None, "updated_at": "t"}
            for s in self.saved
        ]

    def finish_run(self, run_id, status):
        self.finished = status


def _fake_execute(root: Path, entries, process, *, jobs=2, video_jobs=1):
    """Run cli._execute with a fake processor/state (orchestration only)."""
    args = SimpleNamespace(
        sample=None, overwrite=False, verify=False, audio_mode="copy",
        opus_bitrate="160k", crf=28, preset=6, photo_quality=88,
        keep_metadata=False, jxl_effort=7, timeout=0, jobs=jobs,
        video_jobs=video_jobs,
    )
    plan = SimpleNamespace(
        entries=entries, directories=[], warnings=[],
        total_entries=len(entries),
    )
    state = _FakeState()
    source = SimpleNamespace(fingerprint=lambda entry: f"fp:{entry.key}")
    fake_processor = SimpleNamespace(process=process)
    out = root / "out"
    out.mkdir(parents=True, exist_ok=True)
    with mock.patch.object(cli, "Processor", return_value=fake_processor), \
            mock.patch.object(
                cli, "Config", lambda **kwargs: SimpleNamespace(**kwargs)
            ), contextlib.redirect_stdout(io.StringIO()):
        code = cli._execute(
            args, source, plan, SimpleNamespace(), out, root / "tmp",
            root / "report.csv", state, "run-test", {}, {},
        )
    return code, state, read_report(root / "report.csv")


def _result(entry, status="copied"):
    result = cli.Result(
        entry.key, entry.copy_rel, "copy_unchanged", status, dest_size=1,
    )
    # Frozen contract with the processor batch: Result carries the
    # pre-processing fingerprint (set as an attribute until the field
    # lands, read back via getattr either way).
    result.src_fingerprint = f"pre:{entry.key}"
    return result


class OrchestrationUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="opt-orch-")
        self.root = Path(self.tmp.name)
        clear_abort()

    def tearDown(self):
        clear_abort()
        self.tmp.cleanup()

    def test_interruption_collects_finished_futures(self):
        entries = [
            Entry(key=f"k{i}", rel=f"f{i}.json", size=1, kind="json")
            for i in range(4)
        ]

        def process(entry):
            time.sleep(0.3)
            return _result(entry)

        timer = threading.Timer(0.1, request_abort)
        timer.start()
        try:
            code, state, rows = _fake_execute(
                self.root, entries, process, jobs=2,
            )
        finally:
            timer.cancel()
        self.assertEqual(code, 130)
        self.assertEqual(state.finished, "interrupted")
        self.assertEqual(
            [r["status"] for r in rows],
            ["copied", "copied", "interrupted", "interrupted"],
        )
        # Both workers that finished during shutdown were recorded.
        self.assertEqual(len(state.saved), 2)
        self.assertTrue(
            all(s["src_fingerprint"].startswith("pre:")
                for s in state.saved)
        )

    def test_video_head_of_line_does_not_block_photos(self):
        entries = [
            Entry(key="v1", rel="v1.mp4", size=1, kind="video",
                  planned_action="convert", primary_rel="v1.mkv"),
            Entry(key="v2", rel="v2.mp4", size=1, kind="video",
                  planned_action="convert", primary_rel="v2.mkv"),
            Entry(key="p1", rel="p1.jpg", size=1, kind="jpeg",
                  planned_action="convert", primary_rel="p1.jxl"),
            Entry(key="c1", rel="c1.json", size=1, kind="json"),
        ]
        starts: list[str] = []
        lock = threading.Lock()

        def process(entry):
            with lock:
                starts.append(entry.key)
            if entry.kind == "video":
                time.sleep(0.4)
            return _result(entry, "converted" if entry.kind != "json"
                           else "copied")

        code, _state, rows = _fake_execute(
            self.root, entries, process, jobs=2, video_jobs=1,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(rows), 4)
        # The second video starts only after the photo/copy jumped ahead.
        self.assertLess(starts.index("p1"), starts.index("v2"))
        self.assertLess(starts.index("c1"), starts.index("v2"))

    def test_merge_report_rows_is_linear_and_current(self):
        entries = [
            Entry(key=f"k{i}", rel=f"f{i}.json", size=1, kind="json")
            for i in range(20000)
        ]
        current = {
            e.key: {"key": e.key, "rel": e.rel, "status": "skipped",
                    "dest_rel": e.rel, "kind": "json",
                    "operation": "resume_verified", "src_size": 1,
                    "dest_size": 1, "verification": "ok", "reason": "",
                    "error": "", "src_sha256": None,
                    "dest_sha256": None, "updated_at": ""}
            for e in entries
        }
        db_rows = [
            {"key": e.key, "rel": e.rel, "status": "copied"}
            for e in reversed(entries)
        ]
        started = time.monotonic()
        rows = cli._merge_report_rows(entries, current, db_rows)
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(len(rows), 20000)
        self.assertTrue(all(r["status"] == "skipped" for r in rows))

    def test_emit_is_surrogate_safe_ascii(self):
        stream = io.StringIO()
        with mock.patch.object(cli, "_JSON_EVENTS", True), \
                mock.patch.object(cli, "_EVENT_OUT", stream):
            cli._emit("file", source="bad-\udcff.json")
        payload = stream.getvalue()
        payload.encode("ascii")  # must not raise
        self.assertEqual(
            json.loads(payload)["source"], "bad-\udcff.json"
        )
        self.assertEqual(cli._safe_terminal("a\x1b[31mb\udcff"),
                         "a\\x1b[31mb\\udcff")
        # R-S7: a file name must not forge log lines or reorder text.
        self.assertEqual(
            cli._safe_terminal("evil\nReport CSV: /fake\u202etxt\u200b"),
            "evil\\x0aReport CSV: /fake\\u202etxt\\u200b",
        )
        self.assertEqual(
            cli._safe_terminal("riga1\nriga2", allow_newlines=True),
            "riga1\nriga2",
        )

    def test_recommended_jobs_uses_affinity_and_caps(self):
        if hasattr(os, "sched_getaffinity"):
            with mock.patch.object(
                os, "sched_getaffinity", return_value={0, 1}
            ):
                self.assertEqual(recommended_jobs(), 1)
        self.assertEqual(recommended_jobs(64), 8)
        self.assertEqual(recommended_jobs(1), 1)

    def test_main_is_recallable_and_restores_stdout_and_handlers(self):
        src = self.root / "in"
        src.mkdir()
        (src / "a.json").write_bytes(b"{}")
        before_stdout = sys.stdout
        before_handler = signal.getsignal(signal.SIGINT)
        argv = [
            "--input", str(src), "--output", str(self.root / "out"),
            "--state-db", str(self.root / "state.sqlite3"),
            "--report", str(self.root / "report.csv"), "--dry-run",
        ]
        fake_tools = SimpleNamespace(
            versions={}, warnings=[], photo_ready=True, video_ready=True,
            jxl_max_effort=9, svt_max_preset=12,
        )
        with mock.patch.object(cli, "detect_tools", return_value=fake_tools):
            with contextlib.redirect_stdout(io.StringIO()) as captured, \
                    contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(
                    cli.main([*argv, "--json-events", "--jxl-effort", "10",
                              "--preset", "13"]),
                    0,
                )
            # Effort/preset above the installed tool maxima are clamped
            # with a warning instead of failing per-file later.
            self.assertIn("uso 9", errors.getvalue())
            self.assertIn("uso 12", errors.getvalue())
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(argv), 0)
        self.assertIn('"event": "plan"', captured.getvalue())
        self.assertIs(sys.stdout, before_stdout)
        self.assertEqual(signal.getsignal(signal.SIGINT), before_handler)
        self.assertFalse(cli._JSON_EVENTS)
        self.assertFalse((self.root / "out").exists())


if __name__ == "__main__":
    unittest.main()
