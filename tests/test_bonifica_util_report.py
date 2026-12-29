"""Regression tests for the util/report bonifica batch (S7/S9/S10/S15-S17,
P1-2, G2). Fast and tool-independent: fake tools are small Python scripts.
"""

from __future__ import annotations

import csv
import errno
import hashlib
import io
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from optimizer import util
from optimizer.report import format_summary, summarize, write_report
from optimizer.util import (
    DestinationExists,
    Interrupted,
    OptimizerError,
    ToolError,
    clear_abort,
    human_bytes,
    output_lock,
    publish,
    request_abort,
    run_tool,
    set_mtime_ns,
    stream_copy,
    temp_output,
    verify_temp_identity,
)


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class _Base(unittest.TestCase):
    def tearDown(self):
        clear_abort()


class OutputLockTests(_Base):
    def test_lock_file_is_left_in_place_and_reusable(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "out"
            with output_lock(root):
                with self.assertRaises(OptimizerError):
                    with output_lock(root):
                        pass
            # No blind unlink: the file stays, so a concurrent opener can
            # never lock a different inode than the next creator.
            self.assertTrue((root / ".opt-lock").is_file())
            self.assertEqual(_mode(root / ".opt-lock"), 0o600)
            with output_lock(root):
                pass
            self.assertTrue((root / ".opt-lock").is_file())

    def test_preexisting_wide_permissions_are_tightened(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lock = root / ".opt-lock"
            lock.write_bytes(b"")
            os.chmod(lock, 0o644)
            with output_lock(root):
                self.assertEqual(_mode(lock), 0o600)

    def test_symlink_lock_is_refused_and_target_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            victim = root / "victim"
            victim.write_bytes(b"keep")
            os.symlink(victim, root / ".opt-lock")
            with self.assertRaises(OptimizerError):
                with output_lock(root):
                    pass
            self.assertEqual(victim.read_bytes(), b"keep")
            self.assertTrue((root / ".opt-lock").is_symlink())


class StreamCopyTests(_Base):
    def test_aborts_at_expected_size_without_writing_beyond(self):
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "dest.bin"
            with self.assertRaises(OptimizerError):
                stream_copy(io.BytesIO(b"x" * 100_000), dest, expected_size=10)
            self.assertEqual(dest.stat().st_size, 10)
            self.assertEqual(_mode(dest), 0o600)

    def test_exact_copy_returns_size_and_hash(self):
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "dest.bin"
            data = b"hello" * 1000
            size, digest = stream_copy(
                io.BytesIO(data), dest, expected_size=len(data))
            self.assertEqual(size, len(data))
            self.assertEqual(digest, hashlib.sha256(data).hexdigest())
            self.assertEqual(dest.read_bytes(), data)

    def test_short_source_is_an_error(self):
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "dest.bin"
            with self.assertRaises(OptimizerError):
                stream_copy(io.BytesIO(b"abc"), dest, expected_size=10)

    def test_symlink_destination_is_not_followed(self):
        with tempfile.TemporaryDirectory() as td:
            victim = Path(td) / "victim"
            victim.write_bytes(b"VICTIM")
            dest = Path(td) / "dest.bin"
            os.symlink(victim, dest)
            with self.assertRaises(OSError):
                stream_copy(io.BytesIO(b"PWNED"), dest, expected_size=5)
            self.assertEqual(victim.read_bytes(), b"VICTIM")


class TempAndPublishTests(_Base):
    def test_temp_identity_and_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            with temp_output(Path(td), ".part") as tmp:
                identity = verify_temp_identity(tmp)
                self.assertEqual(verify_temp_identity(tmp, identity), identity)
                self.assertEqual(_mode(tmp), 0o600)
                tmp.write_bytes(b"data")
            self.assertFalse(tmp.exists())

    def test_swapped_temp_symlink_is_left_alone(self):
        with tempfile.TemporaryDirectory() as td:
            victim = Path(td) / "victim"
            victim.write_bytes(b"VICTIM")
            with temp_output(Path(td), ".part") as tmp:
                tmp.unlink()
                os.symlink(victim, tmp)
                with self.assertRaises(OptimizerError):
                    verify_temp_identity(tmp)
            # Cleanup must not delete through the swapped symlink.
            self.assertEqual(victim.read_bytes(), b"VICTIM")
            self.assertTrue(tmp.is_symlink())

    def test_publish_no_clobber_and_overwrite(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            temp = root / "temp"
            temp.write_bytes(b"new")
            dest = root / "dest"
            dest.write_bytes(b"old")
            with self.assertRaises(DestinationExists):
                publish(temp, dest, overwrite=False)
            self.assertEqual(dest.read_bytes(), b"old")
            publish(temp, dest, overwrite=True)
            self.assertEqual(dest.read_bytes(), b"new")
            self.assertFalse(temp.exists())

    def test_publish_link_exdev_falls_back_via_staging(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            temp = root / "temp"
            temp.write_bytes(b"payload")
            dest = root / "sub" / "dest"
            real_link = os.link
            calls = []

            def flaky_link(src, dst, **kwargs):
                calls.append((src, dst))
                if len(calls) == 1:
                    raise OSError(errno.EXDEV, "cross-device")
                return real_link(src, dst, **kwargs)

            with mock.patch.object(util.os, "link", flaky_link):
                publish(temp, dest, overwrite=False)
            self.assertEqual(dest.read_bytes(), b"payload")
            self.assertFalse(temp.exists())
            self.assertEqual(len(calls), 2)

    def test_publish_link_eperm_falls_back_to_exclusive_copy(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            temp = root / "temp"
            temp.write_bytes(b"payload")
            dest = root / "dest"
            with mock.patch.object(
                util.os, "link",
                side_effect=OSError(errno.EPERM, "no hardlinks"),
            ):
                publish(temp, dest, overwrite=False)
            self.assertEqual(dest.read_bytes(), b"payload")
            self.assertEqual(_mode(dest), 0o600)
            self.assertFalse(temp.exists())

    def test_publish_exclusive_fallback_still_no_clobber(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            temp = root / "temp"
            temp.write_bytes(b"new")
            dest = root / "dest"
            dest.write_bytes(b"old")
            with mock.patch.object(
                util.os, "link",
                side_effect=OSError(errno.EPERM, "no hardlinks"),
            ):
                with self.assertRaises(DestinationExists):
                    publish(temp, dest, overwrite=False)
            self.assertEqual(dest.read_bytes(), b"old")

    def test_publish_overwrite_exdev_falls_back_via_staging(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            temp = root / "temp"
            temp.write_bytes(b"new")
            dest = root / "dest"
            dest.write_bytes(b"old")
            real_replace = os.replace
            calls = []

            def flaky_replace(src, dst, **kwargs):
                calls.append((src, dst))
                if len(calls) == 1:
                    raise OSError(errno.EXDEV, "cross-device")
                return real_replace(src, dst, **kwargs)

            with mock.patch.object(util.os, "replace", flaky_replace):
                publish(temp, dest, overwrite=True)
            self.assertEqual(dest.read_bytes(), b"new")
            self.assertFalse(temp.exists())

    def test_unlink_temp_failure_after_link_is_success(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            temp = root / "temp"
            temp.write_bytes(b"payload")
            dest = root / "dest"
            real_unlink = os.unlink

            def failing_unlink(path, **kwargs):
                if Path(path) == temp:
                    raise OSError(errno.EPERM, "cannot unlink")
                return real_unlink(path, **kwargs)

            with mock.patch.object(util.os, "unlink", failing_unlink):
                publish(temp, dest, overwrite=False)  # must not raise
            self.assertEqual(dest.read_bytes(), b"payload")

    def test_set_mtime_does_not_follow_symlink(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            victim = root / "victim"
            victim.write_bytes(b"x")
            before = victim.stat().st_mtime_ns
            link = root / "link"
            os.symlink(victim, link)
            set_mtime_ns(link, 1_000_000_000)
            self.assertEqual(victim.stat().st_mtime_ns, before)


class RunToolTests(_Base):
    def _script(self, root: Path, body: str) -> list[str]:
        script = root / "fake_tool.py"
        script.write_text(body, encoding="utf-8")
        return [sys.executable, str(script)]

    def test_text_and_binary_output(self):
        with tempfile.TemporaryDirectory() as td:
            cmd = self._script(
                Path(td),
                "import sys; sys.stdout.buffer.write(b'\\x00\\xffok'); "
                "sys.stderr.write('warn')",
            )
            proc = run_tool(cmd, timeout=10, text=False)
            self.assertEqual(proc.stdout, b"\x00\xffok")
            self.assertEqual(proc.stderr, b"warn")
            proc = run_tool(cmd, timeout=10, text=True)
            self.assertTrue(proc.stdout.endswith("ok"))

    def test_nonzero_exit_raises_with_detail(self):
        with tempfile.TemporaryDirectory() as td:
            cmd = self._script(
                Path(td), "import sys; sys.stderr.write('boom'); sys.exit(3)")
            with self.assertRaises(ToolError) as ctx:
                run_tool(cmd, timeout=10)
            self.assertIn("boom", str(ctx.exception))

    def test_timeout_kills_group_and_reaps(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pid_file = root / "pid"
            cmd = self._script(root, (
                "import os, signal, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
                "time.sleep(60)\n"
            ))
            started = time.monotonic()
            with self.assertRaises(ToolError) as ctx:
                run_tool(cmd, timeout=0.5)
            self.assertIn("timeout", str(ctx.exception))
            self.assertLess(time.monotonic() - started, 10)
            pid = int(pid_file.read_text())
            self.assertFalse(_pid_alive(pid))

    def test_abort_escalates_term_to_kill(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pid_file = root / "pid"
            cmd = self._script(root, (
                "import os, signal, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
                "time.sleep(60)\n"
            ))
            errors = []

            def target():
                try:
                    run_tool(cmd, timeout=0)
                except BaseException as exc:  # noqa: BLE001 - test capture
                    errors.append(exc)

            with mock.patch.object(util, "ABORT_GRACE_SECONDS", 0.3):
                thread = threading.Thread(target=target)
                started = time.monotonic()
                thread.start()
                deadline = time.monotonic() + 10
                while not pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(pid_file.exists())
                request_abort()
                thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
            self.assertLess(time.monotonic() - started, 10)
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], Interrupted)
            pid = int(pid_file.read_text())
            self.assertFalse(_pid_alive(pid))

    def test_abort_already_requested_never_spawns(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            marker = root / "ran"
            cmd = self._script(
                root, f"open({str(marker)!r}, 'w').write('x')")
            request_abort()
            with self.assertRaises(Interrupted):
                run_tool(cmd, timeout=10)
            self.assertFalse(marker.exists())

    def test_stdout_over_cap_is_explicit_error_not_truncation(self):
        with tempfile.TemporaryDirectory() as td:
            cmd = self._script(
                Path(td),
                "import sys; sys.stdout.write('x' * 100000); "
                "sys.stdout.flush()",
            )
            with mock.patch.object(util, "TOOL_STDOUT_CAP_BYTES", 1024):
                with self.assertRaises(ToolError) as ctx:
                    run_tool(cmd, timeout=10)
            self.assertIn("oltre il limite", str(ctx.exception))

    def test_stderr_keeps_only_tail(self):
        with tempfile.TemporaryDirectory() as td:
            cmd = self._script(Path(td), (
                "import sys\n"
                "sys.stderr.write('y' * 100000 + 'END-MARKER')\n"
                "sys.stdout.write('ok')\n"
            ))
            with mock.patch.object(util, "TOOL_STDERR_TAIL_BYTES", 1024):
                proc = run_tool(cmd, timeout=10)
            self.assertEqual(proc.stdout, "ok")
            self.assertLessEqual(len(proc.stderr), 1024)
            self.assertTrue(proc.stderr.endswith("END-MARKER"))


class ReportTests(_Base):
    def test_csv_formula_injection_neutralized(self):
        rows = [{
            "rel": "=2+5+cmd.txt",
            "dest_rel": " @SUM(1+1)",
            "kind": "|calc",
            "operation": "%calc",
            "status": "copied",
            "src_size": 100,
            "dest_size": 150,
            "verification": "\t=cmd",
            "reason": "+2+2",
            "error": "-2+2",
            "src_sha256": "aa",
            "dest_sha256": "bb",
            "updated_at": "now",
        }, {
            "rel": "normale.txt",
            "dest_rel": "normale.txt",
            "kind": "other",
            "operation": "copy",
            "status": "copied",
            "src_size": 10,
            "dest_size": 10,
            "verification": "ok",
            "reason": "",
            "error": "",
            "src_sha256": "",
            "dest_sha256": "",
            "updated_at": "now",
        }]
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "r.csv"
            write_report(path, rows)
            self.assertEqual(_mode(path), 0o600)
            with open(path, newline="", encoding="utf-8") as f:
                parsed = list(csv.DictReader(f))
        first, second = parsed
        for field in ("source", "destination", "kind", "operation",
                      "metadata_verification", "reason", "error"):
            self.assertTrue(
                first[field].startswith("'"),
                f"{field} not neutralized: {first[field]!r}",
            )
        # Generated numbers stay numbers, even when negative.
        self.assertEqual(first["saved_bytes"], "-50")
        self.assertEqual(first["saved_percent"], "-50.00")
        self.assertEqual(second["source"], "normale.txt")

    def test_csv_formula_injection_exotic_prefixes(self):
        # R-S7: BOM/NBSP/VT/FF/ZWSP before a formula starter must not
        # slip through as a live formula cell.
        prefixes = ["\ufeff", "\u00a0", "\v", "\f", "\u200b", " \ufeff\u00a0"]
        rows = [{
            "rel": f"{prefix}=2+5.txt",
            "dest_rel": f"{prefix}@SUM(1+1)",
            "kind": "other", "operation": "copy", "status": "copied",
            "src_size": 1, "dest_size": 1,
        } for prefix in prefixes]
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "r.csv"
            write_report(path, rows)
            with open(path, newline="", encoding="utf-8") as f:
                parsed = list(csv.DictReader(f))
        self.assertEqual(len(parsed), len(prefixes))
        for row in parsed:
            self.assertTrue(row["source"].startswith("'"), row)
            self.assertTrue(row["destination"].startswith("'"), row)

    def test_malformed_rows_do_not_crash(self):
        rows = [
            {"rel": "a", "status": "copied", "src_size": "boh",
             "dest_size": object()},
            {"rel": "b", "status": "converted", "src_size": "12.9",
             "dest_size": None},
            "not-a-dict",
            {},
        ]
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "r.csv"
            write_report(path, rows)
            text = path.read_text(encoding="utf-8")
        self.assertIn("source", text)
        summary = summarize(rows, "boh")
        self.assertEqual(summary["total"], 4)
        self.assertIn("File considerati: 4", format_summary(summary))
        self.assertIn("File considerati: 0", format_summary({}))

    def test_surrogate_filename_roundtrips_as_bytes(self):
        name = os.fsdecode(b"bad-\xff-name.txt")
        rows = [{"rel": name, "dest_rel": name, "status": "copied",
                 "src_size": 1, "dest_size": 1}]
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "r.csv"
            write_report(path, rows)
            raw = path.read_bytes()
        self.assertIn(b"bad-\xff-name.txt", raw)


class MiscTests(_Base):
    def test_human_bytes(self):
        self.assertEqual(human_bytes(0), "0 B")
        self.assertEqual(human_bytes(512), "512 B")
        self.assertEqual(human_bytes(1024), "1.0 KiB")
        self.assertEqual(human_bytes(1536), "1.5 KiB")
        self.assertEqual(human_bytes(-2048), "-2.0 KiB")
        self.assertEqual(human_bytes(1024 ** 5), "1024.0 TiB")


if __name__ == "__main__":
    unittest.main()
