"""Fast, tool-independent unit tests."""

from __future__ import annotations

import base64
import contextlib
import io
import os
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from optimizer.planner import build_plan, check_overlap
from optimizer.processor import (
    Config,
    PhotoQualityError,
    Processor,
    Result,
    _orientation_from_meta,
    _photo_quality_ladder,
)
from optimizer.report import format_summary, render_progress, summarize, write_report
from optimizer.source import DirSource, Entry, ZipSource, _safe_zip_rel, classify
from optimizer.state import State, new_run_id
from optimizer.tools import Tools, detect_tools
from optimizer.tuning import recommended_jobs
from optimizer.util import (
    OptimizerError,
    VerificationError,
    dedupe_name,
    output_lock,
)
from optimizer.verify import (
    PhotoMeta,
    _compare_std_fields,
    compare_photo_meta,
    png_text_chunks,
    unhandled_png_text_chunks,
    video_snapshot,
)
from archive_optimizer import _validate_paths, parse_args

READY_TOOLS = Tools(
    cjxl="/bin/cjxl", djxl="/bin/djxl", exiftool="/bin/exiftool",
    ffmpeg="/bin/ffmpeg", ffprobe="/bin/ffprobe",
    encoders={"libsvtav1", "libopus"},
)

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8"
    "z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data)) + kind + data
        + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    )


def _png_with_chunks(chunks: list[tuple[bytes, bytes]]) -> bytes:
    assert PNG_1X1[:8] == b"\x89PNG\r\n\x1a\n"
    assert PNG_1X1[-12:-8] == b"\0\0\0\0" and PNG_1X1[-8:-4] == b"IEND"
    return PNG_1X1[:-12] + b"".join(
        _png_chunk(kind, data) for kind, data in chunks
    ) + PNG_1X1[-12:]


class ZipPathTests(unittest.TestCase):
    def test_safe_names(self):
        self.assertEqual(_safe_zip_rel("Viaggio/Perché 😀.jpg"), ("Viaggio/Perché 😀.jpg", False))
        self.assertEqual(_safe_zip_rel("a\\b\\"), ("a/b", True))
        self.assertEqual(_safe_zip_rel("./a//b.txt"), ("a/b.txt", False))

    def test_rejects_unsafe(self):
        for raw in ("../evil", "a/../../evil", "/abs", "C:\\x", "a\0b", "/"):
            with self.subTest(raw=raw), self.assertRaises(OptimizerError):
                _safe_zip_rel(raw)

    def test_classify(self):
        self.assertEqual(classify("A.JPG"), "jpeg")
        self.assertEqual(classify("A.jpe"), "jpeg")
        self.assertEqual(classify("a.json"), "json")
        self.assertEqual(classify("a.MP4"), "video")
        self.assertEqual(classify("a.txt"), "other")


class PlannerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.src = self.root / "in"
        self.out = self.root / "out"
        self.src.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _plan(self, **kwargs):
        source = DirSource(self.src)
        try:
            return build_plan(
                source, self.out, READY_TOOLS,
                overwrite=kwargs.get("overwrite", False),
                owned_paths=kwargs.get("owned", set()),
                sample=kwargs.get("sample"),
                audio_mode=kwargs.get("audio_mode", "copy"),
            )
        finally:
            source.close()

    def test_photo_target_collides_with_source_directory(self):
        (self.src / "photo.jpg").write_bytes(b"jpeg")
        (self.src / "photo.jxl").mkdir()
        (self.src / "photo.jxl" / "keep.txt").write_bytes(b"x")
        plan = self._plan()
        photo = next(e for e in plan.entries if e.rel == "photo.jpg")
        self.assertEqual(photo.planned_action, "copy")
        self.assertIn("directory", photo.plan_reason)

    def test_photo_target_collides_with_file(self):
        (self.src / "photo.jpg").write_bytes(b"jpeg")
        (self.src / "photo.jxl").write_bytes(b"already")
        plan = self._plan()
        photo = next(e for e in plan.entries if e.rel == "photo.jpg")
        self.assertEqual(photo.planned_action, "copy")
        self.assertIn("occupato", photo.plan_reason)

    def test_existing_output_is_not_overwritten(self):
        (self.src / "photo.jpg").write_bytes(b"jpeg")
        self.out.mkdir()
        (self.out / "photo.jxl").write_bytes(b"old")
        plan = self._plan()
        photo = next(e for e in plan.entries if e.rel == "photo.jpg")
        self.assertEqual(photo.planned_action, "copy")

    def test_owned_output_can_be_resumed(self):
        (self.src / "photo.jpg").write_bytes(b"jpeg")
        self.out.mkdir()
        (self.out / "photo.jxl").write_bytes(b"old")
        plan = self._plan(owned={"photo.jxl"})
        photo = next(e for e in plan.entries if e.rel == "photo.jpg")
        self.assertEqual(photo.planned_action, "convert")

    def test_sample_limits_entries(self):
        for i in range(3):
            (self.src / f"{i}.txt").write_text(str(i))
        plan = self._plan(sample=2)
        self.assertEqual(len(plan.entries), 2)
        self.assertEqual(plan.total_entries, 3)

    def test_missing_tools_fall_back_to_copy(self):
        (self.src / "photo.jpg").write_bytes(b"jpeg")
        source = DirSource(self.src)
        try:
            plan = build_plan(
                source, self.out, Tools(), overwrite=False, owned_paths=set(),
                sample=None, audio_mode="copy",
            )
        finally:
            source.close()
        self.assertEqual(plan.entries[0].planned_action, "copy")
        self.assertIn("mancanti", plan.entries[0].plan_reason)

    def test_check_overlap(self):
        with self.assertRaises(OptimizerError):
            check_overlap(self.src, self.src)
        with self.assertRaises(OptimizerError):
            check_overlap(self.src, self.src / "sub")
        with self.assertRaises(OptimizerError):
            check_overlap(self.src, self.root)
        check_overlap(self.src, self.out)


class ZipSourceTests(unittest.TestCase):
    def test_duplicate_entries_and_unicode(self):
        from tests.helpers import make_zip_archive

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "a.zip"
            make_zip_archive(path, {
                "Viaggio/Perché 😀.json": b'{"x":1}',
                "a.json": b'{"a":1}',
            })
            import zipfile
            with zipfile.ZipFile(path, "a") as z:
                z.writestr("a.json", b'{"a":2}')
                z.writestr("Vuota/", b"")
            source = ZipSource(path)
            try:
                self.assertEqual(len(source.entries), 3)
                dup = [e for e in source.entries if e.rel == "a.json"]
                self.assertEqual([e.duplicate for e in dup], [0, 1])
                self.assertIn("Vuota", source.directories)
                self.assertTrue(any("Perché" in e.rel for e in source.entries))
            finally:
                source.close()

    def test_file_directory_collision_rejected(self):
        from tests.helpers import make_zip_archive

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "a.zip"
            make_zip_archive(path, {"a": b"file", "a/b": b"nested"})
            with self.assertRaises(OptimizerError):
                ZipSource(path)

    def test_zip_slip_rejected(self):
        from tests.helpers import make_zip_archive

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "a.zip"
            make_zip_archive(path, {"../evil.txt": b"x"})
            with self.assertRaises(OptimizerError):
                ZipSource(path)


class MetadataUnitTests(unittest.TestCase):
    def test_png_text_chunks_are_exposed_but_xmp_is_not(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "a.png"
            path.write_bytes(_png_with_chunks([
                (b"tEXt", b"Author\0Jane"),
                (b"tEXt", b"XML:com.adobe.xmp\0<xmp/>"),
                (b"zTXt", b"ZKey\0\0" + zlib.compress(b"compressed")),
                (b"iTXt", b"Unicode\0\0\0it\0chiave\0valore"),
            ]))
            self.assertEqual(
                png_text_chunks(path),
                {"Author": "Jane", "ZKey": "compressed", "Unicode": "valore"},
            )

    def test_png_text_chunks_malformed_is_not_silently_empty(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "a.png"
            bad = _png_chunk(b"zTXt", b"Key\0\0not-zlib")
            path.write_bytes(PNG_1X1[:-12] + bad + PNG_1X1[-12:])
            self.assertIn("__metadati_png_illeggibili__", png_text_chunks(path))

    def test_png_text_chunks_with_exif_counterpart_are_allowed(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "a.png"
            path.write_bytes(_png_with_chunks([
                (b"tEXt", b"Artist\0Jane"),
                (b"tEXt", b"create-date\x002024:05:06 07:08:09"),
                (b"tEXt", b"CustomKey\0value"),
                (b"tEXt", b"Software\0Tool 1.0"),
            ]))
            self.assertEqual(
                set(unhandled_png_text_chunks(path)),
                {"CustomKey", "Software"},
            )

    def test_compare_photo_meta(self):
        before = PhotoMeta(canonical={
            "datetimeoriginal": {"2024:05:06 07:08:09"},
            "gpslatitude": {"45.4642"},
            "artist": {"Jane"},
        })
        after = PhotoMeta(canonical={
            "datetimeoriginal": {"2024:05:06 07:08:09"},
            "gpslatitude": {"45.464200"},
            "artist": {"Jane"},
        })
        self.assertEqual(compare_photo_meta(before, after), "")
        after.canonical["artist"] = {"Other"}
        self.assertIn("artist", compare_photo_meta(before, after))

    def test_strict_metadata(self):
        before = PhotoMeta(
            exif_all={"make": "TestCam"}, xmp_present=True,
            canonical={"make": {"TestCam"}},
        )
        after = PhotoMeta(canonical={"make": {"TestCam"}}, xmp_present=False)
        self.assertEqual(compare_photo_meta(before, after), "")
        self.assertIn("XMP", compare_photo_meta(before, after, strict=True))
        self.assertIn("make", compare_photo_meta(before, after, strict=True))


class StateTests(unittest.TestCase):
    def test_state_roundtrip_and_resume(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "state.sqlite3"
            state = State(db)
            run = new_run_id()
            state.start_run(run, "/in", "/out", {"x": 1})
            entry = Entry(key="a", rel="a.json", size=2, kind="json")
            state.save(
                run, entry, src_fingerprint="fp", dest_rel="a.json",
                operation="copy_json", status="copied", src_sha256="aa",
                dest_size=2, dest_sha256="aa", params={},
                verification="sha256_ok",
            )
            self.assertEqual(state.find_resume_run("/in", "/out")["run_id"], run)
            self.assertEqual(state.records(run)["a"]["status"], "copied")
            self.assertEqual(state.owned_paths(run), {"a.json"})
            self.assertEqual(len(state.report_rows(run)), 1)
            state.finish_run(run, "finished")
            state.close()


class ReportTests(unittest.TestCase):
    def test_report_and_summary(self):
        rows = [{
            "rel": "a.jpg", "dest_rel": "a.jxl", "kind": "jpeg",
            "operation": "convert_photo_jxl", "status": "converted",
            "src_size": 100, "dest_size": 60, "verification": "ok",
            "reason": "", "error": "", "src_sha256": "aa", "dest_sha256": "bb",
            "updated_at": "now",
        }]
        summary = summarize(rows, 2.0)
        self.assertEqual((summary["converted"], summary["saved"]), (1, 40))
        self.assertIn("40 B", format_summary(summary))
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "r.csv"
            write_report(path, rows)
            text = path.read_text(encoding="utf-8")
            self.assertIn("saved_percent", text)
            self.assertIn("40.00", text)

    def test_render_progress_bar(self):
        line = render_progress(
            1, 2, converted=1, copied=0, skipped=0, failed=0,
            speed=1024, eta=5, width=10, tty=True,
        )
        self.assertIn("[#####-----]", line)
        self.assertIn("50%", line)
        self.assertIn("1/2", line)
        plain = render_progress(
            1, 2, converted=1, copied=0, skipped=0, failed=0,
            speed=1024, eta=5, tty=False,
        )
        self.assertIn("[1/2]", plain)
        self.assertNotIn("#####", plain)


class UtilTests(unittest.TestCase):
    def test_dedupe_name(self):
        self.assertEqual(dedupe_name("a.json", 1), "a.dup1.json")
        self.assertEqual(dedupe_name("dir/a.b.c", 2), "dir/a.b.dup2.c")
        self.assertEqual(dedupe_name("README", 1), "README.dup1")

    def test_output_lock_excludes_second_writer(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "out"
            with output_lock(root):
                with self.assertRaises(OptimizerError):
                    with output_lock(root):
                        pass
            self.assertFalse((root / ".opt-lock").exists())
            with output_lock(root):
                pass

    def test_detect_tools_with_empty_path(self):
        with mock.patch.dict(os.environ, {"PATH": ""}):
            tools = detect_tools()
        self.assertFalse(tools.photo_ready)
        self.assertFalse(tools.video_ready)


class CliTests(unittest.TestCase):
    def test_profile_crf_defaults(self):
        base = ["--input", "in", "--output", "out"]
        self.assertEqual(parse_args(base).crf, 28)
        self.assertEqual(parse_args(base).photo_quality, 88)
        self.assertFalse(parse_args(base).keep_metadata)
        archive = parse_args(base + ["--profile", "archive"])
        self.assertEqual((archive.crf, archive.photo_quality), (20, 100))
        self.assertTrue(archive.keep_metadata)
        compact = parse_args(base + ["--profile", "compact"])
        self.assertEqual((compact.crf, compact.photo_quality), (32, 82))
        self.assertEqual(parse_args(base + ["--crf", "18"]).crf, 18)
        self.assertEqual(parse_args(base + ["--photo-quality", "70"]).photo_quality, 70)
        self.assertTrue(parse_args(base + ["--keep-metadata"]).keep_metadata)

    def test_lossless_photo_requires_metadata(self):
        base = [
            "--input", "in", "--output", "out",
            "--photo-quality", "100", "--no-keep-metadata",
        ]
        with contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit):
            parse_args(base)

    def test_invalid_numbers(self):
        base = ["--input", "in", "--output", "out"]
        for extra in (["--crf", "64"], ["--preset", "14"],
                      ["--jxl-effort", "0"], ["--jobs", "0"]):
            with self.subTest(extra=extra), \
                    contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                parse_args(base + extra)

    def test_path_safety(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src"
            src.mkdir()
            (src / "a.json").write_text("{}")
            out = root / "out"
            ns = parse_args([
                "--input", str(src), "--output", str(out),
                "--state-db", str(src / "state.db"),
            ])
            with self.assertRaises(OptimizerError):
                _validate_paths(ns)
            ns = parse_args([
                "--input", str(src), "--output", str(out),
                "--report", str(src / "r.csv"),
            ])
            with self.assertRaises(OptimizerError):
                _validate_paths(ns)
            ns = parse_args([
                "--input", str(src), "--output", str(src / "out"),
            ])
            with self.assertRaises(OptimizerError):
                _validate_paths(ns)
            ns = parse_args([
                "--input", str(src), "--output", str(root),
            ])
            with self.assertRaises(OptimizerError):
                _validate_paths(ns)
            ns = parse_args([
                "--input", str(src), "--output", str(out),
                "--temp-dir", str(src / "tmp"),
            ])
            with self.assertRaises(OptimizerError):
                _validate_paths(ns)

            archive = root / "archive.zip"
            archive.write_bytes(b"PK\x05\x06" + b"\0" * 18)
            ns = parse_args(["--input", str(archive), "--output", str(root)])
            with self.assertRaises(OptimizerError):
                _validate_paths(ns)

            state_dir = root / "state-dir"
            state_dir.mkdir()
            ns = parse_args([
                "--input", str(src), "--output", str(out),
                "--state-db", str(state_dir),
            ])
            with self.assertRaises(OptimizerError):
                _validate_paths(ns)

            ns = parse_args([
                "--input", str(src), "--output", str(out),
                "--report", str(state_dir),
            ])
            with self.assertRaises(OptimizerError):
                _validate_paths(ns)


class TuningTests(unittest.TestCase):
    def test_recommended_jobs_follow_cpu_count(self):
        self.assertEqual(recommended_jobs(1), 1)
        self.assertEqual(recommended_jobs(2), 1)
        self.assertEqual(recommended_jobs(4), 2)
        self.assertEqual(recommended_jobs(8), 4)
        self.assertEqual(recommended_jobs(16), 8)
        self.assertEqual(recommended_jobs(32), 8)

    def test_detects_jxl_decoder_name(self):
        self.assertTrue(Tools(decoders={"libjxl"}).jxl_decoder)
        self.assertTrue(Tools(decoders={"jpegxl"}).jxl_decoder)
        self.assertFalse(Tools(decoders={"h264"}).jxl_decoder)
        self.assertFalse(Tools().jxl_decoder)

    def test_orientation_from_metadata(self):
        def meta(*values):
            return PhotoMeta(canonical={"orientation": set(values)})

        self.assertEqual(_orientation_from_meta(meta("6")), 6)
        self.assertEqual(_orientation_from_meta(meta("6.0")), 6)
        self.assertEqual(_orientation_from_meta(meta("0")), 1)
        self.assertEqual(_orientation_from_meta(meta("9")), 1)
        self.assertEqual(_orientation_from_meta(PhotoMeta()), 1)


class EventEmitTests(unittest.TestCase):
    def test_broken_event_pipe_disables_events_without_raising(self):
        class BrokenPipe:
            def write(self, _text):
                raise BrokenPipeError

            def flush(self):
                raise BrokenPipeError

        import archive_optimizer

        with mock.patch.object(archive_optimizer, "_JSON_EVENTS", True), \
                mock.patch.object(archive_optimizer, "_EVENT_OUT", BrokenPipe()):
            archive_optimizer._emit("progress", done=1)
            self.assertIsNone(archive_optimizer._EVENT_OUT)


class MainErrorPathTests(unittest.TestCase):
    def _main(self, argv: list[str]) -> tuple[int, str, str]:
        import archive_optimizer
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = archive_optimizer.main(argv)
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_path_oserror_is_reported_without_traceback(self):
        import archive_optimizer
        with mock.patch.object(
            archive_optimizer, "_validate_paths",
            side_effect=OSError("permesso negato"),
        ):
            rc, _, stderr = self._main(["--input", "in", "--output", "out"])
        self.assertEqual(rc, 1)
        self.assertIn("errore di I/O sui percorsi", stderr)
        self.assertNotIn("Traceback", stderr)

    def test_plan_oserror_marks_the_run_failed(self):
        import archive_optimizer
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "in"
            src.mkdir()
            argv = [
                "--input", str(src), "--output", str(root / "out"),
                "--state-db", str(root / "state.sqlite3"),
                "--report", str(root / "report.csv"),
            ]
            with mock.patch.object(
                archive_optimizer, "build_plan",
                side_effect=OSError("permesso negato"),
            ):
                rc, _, stderr = self._main(argv)
            self.assertEqual(rc, 1)
            self.assertIn("impossibile analizzare l'archivio", stderr)
            self.assertNotIn("Traceback", stderr)
            state = State(root / "state.sqlite3")
            try:
                runs = state.conn.execute("SELECT status FROM runs").fetchall()
            finally:
                state.close()
            self.assertEqual([row[0] for row in runs], ["failed"])


class PhotoQualityRetryTests(unittest.TestCase):
    def test_ladder_starts_at_configured_quality(self):
        self.assertEqual(_photo_quality_ladder(88), [88, 90, 92, 94, 96])
        self.assertEqual(_photo_quality_ladder(82), [82, 90, 92, 94, 96])
        self.assertEqual(_photo_quality_ladder(95), [95, 96])
        self.assertEqual(_photo_quality_ladder(96), [96])
        self.assertEqual(_photo_quality_ladder(100), [100])
        for quality in range(0, 101):
            ladder = _photo_quality_ladder(quality)
            self.assertEqual(ladder, sorted(set(ladder)))
            self.assertTrue(all(0 <= q <= 100 for q in ladder))

    def _processor(self, root: Path, quality: int = 88) -> tuple[Processor, Entry]:
        cfg = Config(
            output_root=root, staging_dir=root, temp_dir=root,
            tools=Tools(
                cjxl="cjxl", djxl="djxl", exiftool="exiftool",
                ffmpeg="ffmpeg", ffprobe="ffprobe",
            ),
            state=None,  # type: ignore[arg-type]
            run_id="run", overwrite=False, verify=True, audio_mode="copy",
            opus_bitrate="160k", crf=28, preset=6, photo_quality=quality,
            keep_metadata=False, jxl_effort=7, timeout=0,
        )
        entry = Entry(
            key="photo.jpg", rel="photo.jpg", size=1000, kind="jpeg",
            primary_rel="photo.jxl",
        )
        return Processor(cfg, mock.Mock(kind="dir"), {}), entry

    def test_retries_at_the_next_quality_when_ssim_is_low(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "photo.jpg").write_bytes(b"x" * 1000)
            processor, entry = self._processor(root)
            expected = Result(entry.key, "photo.jxl", "convert_photo_jxl", "converted")
            with mock.patch(
                "optimizer.processor.read_photo_meta", return_value=PhotoMeta(),
            ), mock.patch.object(
                processor, "_encode_photo",
                side_effect=[PhotoQualityError("low"), expected],
            ) as encode:
                self.assertIs(processor._convert_photo(entry, root / "photo.jpg", 1000), expected)
            self.assertEqual([call.args[-1] for call in encode.call_args_list], [88, 90])

    def test_other_verification_errors_are_not_retried(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "photo.jpg").write_bytes(b"x" * 1000)
            processor, entry = self._processor(root)
            with mock.patch(
                "optimizer.processor.read_photo_meta", return_value=PhotoMeta(),
            ), mock.patch.object(
                processor, "_encode_photo",
                side_effect=VerificationError("metadati non conservati"),
            ) as encode:
                with self.assertRaises(VerificationError):
                    processor._convert_photo(entry, root / "photo.jpg", 1000)
            self.assertEqual(encode.call_count, 1)

    def test_reports_the_last_quality_attempt_when_all_fail(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "photo.jpg").write_bytes(b"x" * 1000)
            processor, entry = self._processor(root)
            with mock.patch(
                "optimizer.processor.read_photo_meta", return_value=PhotoMeta(),
            ), mock.patch.object(
                processor, "_encode_photo",
                side_effect=PhotoQualityError("low"),
            ) as encode:
                with self.assertRaises(PhotoQualityError):
                    processor._convert_photo(entry, root / "photo.jpg", 1000)
            self.assertEqual(encode.call_count, 5)


class VideoVerifyTests(unittest.TestCase):
    def test_snapshot_uses_display_geometry_and_packet_count(self):
        snap = video_snapshot({
            "streams": [{
                "index": 1, "codec_type": "video", "codec_name": "h264",
                "width": 1920, "height": 1080,
                "avg_frame_rate": "30000/1001",
                "side_data_list": [{"rotation": -90}],
                "nb_read_packets": 1003,
            }],
            "format": {"duration": "10.0"},
        })
        color = snap["streams"][0]["color"]
        self.assertEqual((color["width"], color["height"]), (1080, 1920))
        self.assertEqual(snap["streams"][0]["packets"], 1003)

    def test_vfr_rounding_is_tolerated(self):
        a = {"fps": 29.937, "width": 1080, "height": 1920}
        b = {"fps": 29.97, "width": 1080, "height": 1920}
        self.assertEqual(_compare_std_fields("video", a, b, set()), [])

    def test_large_fps_drift_is_reported(self):
        a = {"fps": 29.937}
        b = {"fps": 25.0}
        self.assertTrue(_compare_std_fields("video", a, b, set()))


if __name__ == "__main__":
    unittest.main()
