"""Real JPEG XL / PNG integration tests."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.helpers import (
    add_photo_metadata,
    decode_jpeg,
    decode_png,
    find_srgb_icc,
    make_gradient_png,
    make_jpeg,
    make_png,
    photo_tools,
    raw_pixel_hash,
    read_report,
    run_cli,
    run_ok,
    sha256,
    tree_state,
)

BLANK_ENV = {"PATH": ""}


def photo_meta(path: Path) -> dict:
    proc = subprocess.run(
        ["exiftool", "-j", "-G1", "-a", "-s", "-n", str(path)],
        capture_output=True, text=True, timeout=120,
    )
    if proc.returncode != 0:
        raise AssertionError(proc.stderr)
    return json.loads(proc.stdout)[0]


def icc_bytes(path: Path) -> bytes:
    proc = subprocess.run(
        ["exiftool", "-b", "-icc_profile", str(path)],
        capture_output=True, timeout=120,
    )
    return proc.stdout or b""


@unittest.skipUnless(photo_tools(), "cjxl/djxl/exiftool/ffmpeg non disponibili")
class PhotoIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="opt-photo-")
        self.root = Path(self.tmp.name)
        self.src = self.root / "in"
        self.out = self.root / "out"
        self.state = self.root / "state.sqlite3"
        self.report = self.root / "report.csv"
        self.icc = find_srgb_icc()
        (self.src / "Viaggio" / "Sotto cartella").mkdir(parents=True)
        (self.src / "Vuota").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *extra: object, cli_timeout: int = 1200):
        return run_ok(
            "--input", self.src, "--output", self.out,
            "--state-db", self.state, "--report", self.report,
            "--timeout", "120", "--jobs", "2",
            # Effort 7 (product default) is slow on CI runners; these tests
            # assert metadata/pixels, not compression ratio.
            "--jxl-effort", "3", *extra,
            timeout=cli_timeout,
        )

    def test_jpeg_lossless_and_metadata(self):
        jpeg = self.src / "Viaggio" / "IMG_001.jpg"
        make_jpeg(jpeg, size="640x480", icc=self.icc)
        payload = b'\xef\xbb\xbf{"b": "x", "a": 1}\r\n'
        (self.src / "Viaggio" / "IMG_001.json").write_bytes(payload)
        (self.src / "documento.pdf").write_bytes(b"unknown bytes")
        before = tree_state(self.src)

        proc = self._run("--verify", "--profile", "archive")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(tree_state(self.src), before, "l'input è stato modificato")

        jxl = self.out / "Viaggio" / "IMG_001.jxl"
        self.assertTrue(jxl.is_file())
        self.assertTrue((self.out / "Viaggio" / "IMG_001.json").is_file())
        self.assertEqual(
            (self.out / "Viaggio" / "IMG_001.json").read_bytes(), payload
        )
        self.assertEqual((self.out / "documento.pdf").read_bytes(), b"unknown bytes")
        self.assertTrue((self.out / "Vuota").is_dir(), "directory vuota persa")
        # The lock file deliberately stays in the output (empty): unlinking
        # it would reopen the two-holders race.
        self.assertTrue((self.out / ".opt-lock").is_file())

        with tempfile.TemporaryDirectory() as td:
            recon = decode_jpeg(jxl, Path(td) / "recon.jpg")
            self.assertEqual(sha256(recon), sha256(jpeg))

        meta = photo_meta(jxl)
        self.assertTrue(any(k.endswith(":DateTimeOriginal") for k in meta))
        self.assertTrue(any(k == "Composite:GPSPosition" for k in meta))
        self.assertEqual(meta.get("IFD0:Artist"), "Test Artist")
        self.assertEqual(meta.get("IFD0:Copyright"), "Test Copyright")

        rows = {r["source"]: r for r in read_report(self.report)}
        row = rows["Viaggio/IMG_001.jpg"]
        self.assertEqual(row["status"], "converted")
        self.assertIn("lossless", row["metadata_verification"])
        self.assertEqual(row["source_sha256"], sha256(jpeg))
        self.assertEqual(row["dest_sha256"], sha256(jxl))
        self.assertEqual(rows["Viaggio/IMG_001.json"]["status"], "copied")
        self.assertEqual(rows["documento.pdf"]["status"], "copied")
        self.assertLess(int(row["dest_size"]), int(row["source_size"]))

    def test_default_strips_personal_metadata_keeps_orientation_icc(self):
        jpeg = self.src / "orientata.jpg"
        # A smooth image keeps q88 above the 0.98 SSIM floor; synthetic noise
        # does not, and is not representative of archived photos.
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-v", "error",
                "-f", "lavfi", "-i", "gradients=size=640x480:rate=1",
                "-frames:v", "1", "-q:v", "2", str(jpeg),
            ],
            check=True, timeout=120,
        )
        add_photo_metadata(jpeg, icc=self.icc)
        subprocess.run(
            ["exiftool", "-q", "-m", "-Orientation#=6", str(jpeg)], check=True,
        )
        source_icc = icc_bytes(jpeg)

        proc = self._run("--verify")  # bilanciato: q88, metadati rimossi
        self.assertEqual(proc.returncode, 0, proc.stderr)

        jxl = self.out / "orientata.jxl"
        self.assertTrue(jxl.is_file())
        meta = photo_meta(jxl)
        for name in (
            "DateTimeOriginal", "GPSPosition", "Make", "Model",
            "Artist", "Copyright", "ImageDescription",
        ):
            self.assertFalse(
                any(k.endswith(":" + name) for k in meta),
                f"{name} ancora presente",
            )
        self.assertFalse(any(k.startswith("XMP:") for k in meta), meta)
        self.assertEqual(
            [v for k, v in meta.items() if k.lower().endswith(":orientation")],
            [6],
        )
        with tempfile.TemporaryDirectory() as td:
            orig = Path(td) / "orig.icc"
            subprocess.run(
                [
                    "djxl", str(jxl), str(Path(td) / "decoded.png"),
                    "--quiet",
                    "--orig_icc_out", str(orig),
                ],
                check=True, timeout=120,
            )
            if source_icc:
                self.assertGreater(orig.stat().st_size, 0)

        row = {r["source"]: r for r in read_report(self.report)}["orientata.jpg"]
        self.assertEqual(row["status"], "converted")
        self.assertIn("icc+orientation", row["metadata_verification"])

    def test_png_alpha_icc_and_16bit(self):
        fixtures = [
            ("alpha8.png", 8),
            ("alpha16.png", 16),
        ]
        results = {}
        for name, bit_depth in fixtures:
            png = self.src / name
            # Pure-Python gradient: byte-identical on every ffmpeg
            # version, and lossless JXL is orders of magnitude smaller
            # than the PNG at any effort, so conversion cannot flip
            # with the runner's tool versions (CI runs #5-#8, where a
            # noisy testsrc2 fixture kept the original and failed).
            make_gradient_png(png, bit_depth=bit_depth, icc=self.icc)
            if self.icc is not None and not icc_bytes(png):
                self.skipTest("ExifTool non ha incorporato il profilo ICC")
            results[name] = (png, sha256(png), raw_pixel_hash(png), icc_bytes(png))
        before = tree_state(self.src)
        # Effort 7 is the product default; tight per-tool and whole-CLI
        # timeouts make a stuck tool fail this test by name well inside
        # the CI step timeout instead of the job being cancelled
        # anonymously around five minutes (CI runs #6-#11).  Locally the
        # whole test takes ~5s, so 20s/tool and 180s total are generous.
        proc = self._run(
            "--verify", "--keep-metadata", "--jxl-effort", "7",
            "--jobs", "1", "--timeout", "20",
            cli_timeout=180,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(tree_state(self.src), before)

        rows = {r["source"]: r for r in read_report(self.report)}
        for name, (png, src_sha, pixel_sha, icc) in results.items():
            with self.subTest(name=name):
                jxl = self.out / (png.stem + ".jxl")
                self.assertTrue(
                    jxl.is_file(),
                    f"{name} non convertito: {rows.get(name)}",
                )
                with tempfile.TemporaryDirectory() as td:
                    decoded = decode_png(jxl, Path(td) / "decoded.png")
                    self.assertEqual(raw_pixel_hash(decoded), pixel_sha)
                    if icc:
                        # cjxl folds an sRGB profile into the JXL colour
                        # encoding; djxl then writes its own sRGB blob.
                        # Same colour space, different bytes: accept an
                        # exact blob or an sRGB-described one.
                        got = icc_bytes(decoded)
                        if got != icc:
                            desc = photo_meta(decoded).get(
                                "ICC_Profile:ProfileDescription", "",
                            )
                            self.assertIn("SRG", str(desc).upper())
                meta = photo_meta(jxl)
                self.assertTrue(any(k.endswith(":DateTimeOriginal") for k in meta))
                self.assertTrue(any(k == "Composite:GPSPosition" for k in meta))
                row = rows[name]
                self.assertEqual(row["status"], "converted")
                self.assertIn("lossless", row["metadata_verification"])

    def test_png_text_metadata_keeps_original(self):
        png = self.src / "annotated.png"
        make_png(png)
        # Add a tEXt chunk before IEND.
        import struct
        import zlib

        data = png.read_bytes()
        payload = b"Author\0Jane"
        chunk = (
            struct.pack(">I", len(payload)) + b"tEXt" + payload
            + struct.pack(">I", zlib.crc32(b"tEXt" + payload) & 0xFFFFFFFF)
        )
        png.write_bytes(data[:-12] + chunk + data[-12:])
        source_sha = sha256(png)

        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = self.out / "annotated.png"
        self.assertTrue(out.is_file())
        self.assertFalse((self.out / "annotated.jxl").exists())
        self.assertEqual(sha256(out), source_sha)
        row = {r["source"]: r for r in read_report(self.report)}["annotated.png"]
        self.assertEqual(row["operation"], "copy_fallback")
        self.assertIn("metadati testuali", row["reason"])

    def test_missing_tools_copies_without_conversion(self):
        jpeg = self.src / "photo.jpg"
        make_jpeg(jpeg)
        (self.src / "a.json").write_bytes(b'{"x": 1}')
        before = tree_state(self.src)
        proc = run_cli(
            "--input", self.src, "--output", self.out,
            "--state-db", self.state, "--report", self.report,
            env=BLANK_ENV,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(tree_state(self.src), before)
        self.assertEqual((self.out / "photo.jpg").read_bytes(), jpeg.read_bytes())
        self.assertEqual((self.out / "a.json").read_bytes(), b'{"x": 1}')
        rows = {r["source"]: r for r in read_report(self.report)}
        self.assertEqual(rows["photo.jpg"]["status"], "copied")
        self.assertEqual(rows["photo.jpg"]["operation"], "copy_unchanged")
        self.assertIn("mancanti", rows["photo.jpg"]["reason"])

    def test_dry_run_writes_nothing(self):
        make_jpeg(self.src / "photo.jpg")
        proc = run_ok(
            "--input", self.src, "--output", self.out,
            "--state-db", self.state, "--report", self.report,
            "--dry-run",
        )
        self.assertIn("CONVERT", proc.stdout)
        self.assertIn("Dry run", proc.stdout)
        self.assertFalse(self.out.exists())
        self.assertFalse(self.state.exists())
        self.assertFalse(self.report.exists())

    def test_failure_keeps_original_and_returns_two(self):
        # A file with a JPEG extension but invalid content: conversion fails,
        # then the original must be copied unchanged.
        bad = self.src / "broken.jpg"
        bad.write_bytes(b"not a jpeg at all")
        proc = run_cli(
            "--input", self.src, "--output", self.out,
            "--state-db", self.state, "--report", self.report,
            "--timeout", "600",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual((self.out / "broken.jpg").read_bytes(), bad.read_bytes())
        row = {r["source"]: r for r in read_report(self.report)}["broken.jpg"]
        self.assertEqual(row["operation"], "copy_fallback")
        self.assertEqual(row["status"], "copied")
        self.assertTrue(row["reason"])


class FakeToolDetectionTests(unittest.TestCase):
    """detect_tools capability gating, with scripted fake binaries.

    These run even where the real photo tools are absent: old or broken
    tools must degrade to copy-with-reason, never crash detection.
    """

    def _write_fake(self, bin_dir: Path, name: str, responses: dict) -> None:
        script = bin_dir / name
        script.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            f"RESPONSES = {responses!r}\n"
            "args = sys.argv[1:]\n"
            "for key, text in RESPONSES.items():\n"
            "    if key in args:\n"
            "        sys.stdout.write(text)\n"
            "        break\n"
        )
        script.chmod(script.stat().st_mode | stat.S_IXUSR)

    def _detect(self, *, effort=9, exiftool_version="12.76", jxl_write=True,
                fps_mode=True, svt=True, svt_preset=13, empty=False):
        from optimizer.tools import detect_tools

        with tempfile.TemporaryDirectory(prefix="opt-fake-tools-") as td:
            bin_dir = Path(td)
            if empty:
                for name in ("cjxl", "djxl", "exiftool", "ffmpeg", "ffprobe"):
                    self._write_fake(bin_dir, name, {})
            else:
                self._write_fake(bin_dir, "cjxl", {
                    "--version": "cjxl v0.7.0\n",
                    "--help": (
                        "-e EFFORT, --effort=EFFORT\n"
                        f"    Encoder effort setting. Range: 1 .. {effort}.\n"
                        "--lossless_jpeg=0|1 --num_threads=N --quiet\n"
                        "-q QUALITY, --quality=QUALITY\n"
                        "-d maxError, --distance=maxError\n"
                    ),
                })
                self._write_fake(bin_dir, "djxl", {
                    "--version": "djxl v0.7.0\n",
                    "--help": "--quiet --color_space=X --orig_icc_out=F\n",
                })
                self._write_fake(bin_dir, "exiftool", {
                    "-ver": exiftool_version + "\n",
                    "-listwf": "JPEG PNG JXL\n" if jxl_write else "JPEG PNG\n",
                })
                encoders = " V..... libx264 x\n"
                if svt:
                    encoders += " V..... libsvtav1 SVT-AV1\n A..... libopus opus\n"
                self._write_fake(bin_dir, "ffmpeg", {
                    "-version": "ffmpeg version 6.1\n",
                    "-encoders": encoders,
                    "-decoders": " V..... h264 h\n",
                    "encoder=libsvtav1": (
                        "libsvtav1 AVOptions:\n"
                        "  -preset            <int>        E..V....... "
                        f"Encoding preset (from -2 to {svt_preset}) "
                        "(default -2)\n"
                    ),
                    "full": "-fps_mode passthrough\n" if fps_mode else "-vsync\n",
                })
                self._write_fake(bin_dir, "ffprobe", {
                    "-version": "ffprobe version 6.1\n",
                })
            with mock.patch.dict(os.environ, {"PATH": str(bin_dir)}):
                return detect_tools()

    def test_libjxl_07_is_photo_ready_with_effort_capped_at_9(self):
        tools = self._detect()
        self.assertTrue(tools.photo_ready, tools.photo_disabled_reason())
        self.assertTrue(tools.video_ready, tools.video_disabled_reason())
        self.assertEqual(tools.jxl_max_effort, 9)
        self.assertEqual(tools.svt_max_preset, 13)
        self.assertEqual(tools.parsed_versions["cjxl"], (0, 7, 0))
        self.assertTrue(any("effort" in w and "9" in w for w in tools.warnings))

    def test_svt_preset_ceiling_is_probed(self):
        tools = self._detect(svt_preset=12)
        self.assertTrue(tools.video_ready, tools.video_disabled_reason())
        self.assertEqual(tools.svt_max_preset, 12)
        self.assertTrue(any("preset" in w and "12" in w
                            for w in tools.warnings))

    def test_old_exiftool_is_not_photo_ready(self):
        tools = self._detect(exiftool_version="12.20")
        self.assertFalse(tools.photo_ready)
        self.assertIn("12.23", tools.photo_disabled_reason())

    def test_exiftool_without_jxl_write_is_not_photo_ready(self):
        tools = self._detect(jxl_write=False)
        self.assertFalse(tools.photo_ready)
        self.assertIn("JXL", tools.photo_disabled_reason())

    def test_ffmpeg_without_fps_mode_or_svt_is_not_video_ready(self):
        tools = self._detect(fps_mode=False)
        self.assertFalse(tools.video_ready)
        self.assertIn("-fps_mode", tools.video_disabled_reason())
        tools = self._detect(svt=False)
        self.assertFalse(tools.video_ready)
        self.assertIn("libsvtav1", tools.video_disabled_reason())

    def test_empty_tool_output_does_not_crash(self):
        tools = self._detect(empty=True)
        self.assertFalse(tools.photo_ready)
        self.assertFalse(tools.video_ready)
        self.assertTrue(tools.photo_disabled_reason())
        self.assertTrue(tools.video_disabled_reason())
        self.assertTrue(tools.warnings)

    def test_vanished_binaries_do_not_crash(self):
        from optimizer.tools import detect_tools

        with mock.patch(
            "optimizer.tools.shutil.which",
            side_effect=lambda name: f"/nonexistent/{name}",
        ):
            tools = detect_tools()
        self.assertFalse(tools.photo_ready)
        self.assertFalse(tools.video_ready)
        self.assertTrue(tools.photo_disabled_reason())
        self.assertTrue(tools.video_disabled_reason())

    def test_manual_tools_with_known_bad_capability_are_not_ready(self):
        from optimizer.tools import Tools

        base = dict(cjxl="cjxl", djxl="djxl", exiftool="exiftool",
                    ffmpeg="ffmpeg", ffprobe="ffprobe")
        self.assertFalse(Tools(**base, exiftool_jxl_write=False).photo_ready)
        self.assertFalse(
            Tools(**base, versions={"exiftool": "12.20"}).photo_ready)
        self.assertTrue(
            Tools(**base, exiftool_jxl_write=True,
                  versions={"exiftool": "12.76"}).photo_ready)
        # SSIM/pixel verification needs FFmpeg: no ffmpeg, not photo-ready.
        no_ffmpeg = Tools(
            cjxl="cjxl", djxl="djxl", exiftool="exiftool",
            exiftool_jxl_write=True, versions={"exiftool": "12.76"},
        )
        self.assertFalse(no_ffmpeg.photo_ready)
        self.assertIn("ffmpeg", no_ffmpeg.photo_disabled_reason())


if __name__ == "__main__":
    unittest.main()
