"""Bonifica batch E: media integrity regressions (synthetic + real SSIM)."""

from __future__ import annotations

import base64
import hashlib
import os
import struct
import sys
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from optimizer.processor import Config, Processor, cleanup_stale_staging, params_for
from optimizer.source import DirSource, Entry
from optimizer.tools import Tools
from optimizer.util import OptimizerError, VerificationError
from optimizer.verify import (
    PhotoMeta,
    _parse_streamhash,
    _secondary_signals,
    _secondary_signals_from_xmp,
    compare_photo_meta,
    compare_video,
    photo_ssim_detail,
    photo_strip_problem,
    png_color_problem,
    png_inspect,
    unhandled_png_text_chunks,
)
from tests.helpers import ffmpeg, have

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII="
)


def _chunk(ctype: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data)) + ctype + data
        + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)
    )


def _png_with(chunks: list[tuple[bytes, bytes]]) -> bytes:
    return PNG_1X1[:-12] + b"".join(_chunk(t, d) for t, d in chunks) + PNG_1X1[-12:]


def _probe(**overrides) -> dict:
    doc = {
        "streams": [
            {
                "index": 0, "codec_type": "video", "codec_name": "av1",
                "width": 320, "height": 240, "coded_width": 320,
                "coded_height": 240, "pix_fmt": "yuv420p",
                "color_range": "tv", "field_order": "progressive",
                "avg_frame_rate": "30/1", "nb_read_packets": 90,
                "start_time": "0.0", "duration": "3.0",
                "disposition": {"default": 1, "hearing_impaired": 0},
                "tags": {"language": "und", "title": "Main"},
            },
            {
                "index": 1, "codec_type": "audio", "codec_name": "aac",
                "profile": "LC", "sample_rate": "48000", "channels": 2,
                "channel_layout": "stereo", "sample_fmt": "fltp",
                "bit_rate": "128000", "nb_read_packets": 142,
                "start_time": "0.0", "duration": "3.0",
                "disposition": {"default": 1},
                "tags": {"language": "eng", "title": "Audio"},
            },
        ],
        "format": {"duration": "3.0", "tags": {"title": "Clip", "encoder": "Lavf"}},
        "chapters": [
            {"start_time": "0.0", "end_time": "3.0", "tags": {"title": "All"}},
        ],
    }
    doc.update(overrides)
    return doc


def _compare(a: dict, b: dict, **kwargs) -> str:
    return compare_video(
        a, b, audio_mode=kwargs.pop("audio_mode", "copy"), ffmpeg="",
        source_path=Path("in.mkv"), output_path=Path("out.mkv"), **kwargs,
    )


class PhotoMetaBonificaTests(unittest.TestCase):
    def test_strip_residual_noncanonical_tag_fails(self):
        meta = PhotoMeta(embedded_all={
            "ifd0:orientation": "6",
            "exififd:cameraserialnumber": "SECRET123",
        })
        self.assertIn("cameraserialnumber", photo_strip_problem(meta))
        clean = PhotoMeta(embedded_all={"ifd0:orientation": "6"})
        self.assertEqual(photo_strip_problem(clean), "")
        clean.xmp_present = True
        self.assertIn("XMP", photo_strip_problem(clean))

    def test_strict_xmp_content_and_group_qualified_exif(self):
        before = PhotoMeta(
            exif_all={"ifd0:make": "Cam", "exififd:make": "Other"},
            xmp_present=True, xmp_sha256="a" * 64,
            embedded_all={"iptc:caption-abstract": "hello"},
        )
        after = PhotoMeta(
            exif_all={"ifd0:make": "Cam"},
            xmp_present=True, xmp_sha256="b" * 64,
            embedded_all={},
        )
        problem = compare_photo_meta(before, after, strict=True)
        self.assertIn("XMP", problem)
        self.assertIn("exififd:make", problem)
        self.assertIn("iptc:caption-abstract", problem)

    def test_secondary_content_signals(self):
        self.assertTrue(_secondary_signals([("XMP-GCamera", "MotionPhoto", 1)]))
        self.assertTrue(_secondary_signals([("XMP-HDRGainMap", "HDRGainMapVersion", "1.0")]))
        self.assertTrue(_secondary_signals([("MPF", "NumberOfImages", 2)]))
        # Real ExifTool spellings: namespace in the group, plain names.
        self.assertTrue(_secondary_signals([
            ("XMP-GDepth", "Format", "RangeInverse"),
            ("XMP-GDepth", "Near", 0.5), ("XMP-GDepth", "Far", 5.0),
        ]))
        self.assertTrue(_secondary_signals([
            ("XMP-Container", "DirectorySemantic", "Primary, GainMap"),
            ("XMP-Container", "DirectoryMime", "image/jpeg, image/jpeg"),
            ("XMP-Container", "DirectoryLength", "0, 12345"),
        ]))
        self.assertTrue(_secondary_signals([
            ("XMP-HDRGM", "Version", "1.0"),
        ]))
        self.assertEqual(_secondary_signals([
            ("IFD0", "Make", "Cam"), ("XMP-GCamera", "MotionPhoto", 0),
            ("XMP-GCamera", "MotionPhotoPresentationTimestampUs", 123456),
            ("MPF", "NumberOfImages", 1),
            ("XMP-Container", "DirectorySemantic", "Primary"),
            ("XMP-Container", "DirectoryMime", "image/jpeg"),
        ]), ())

    def test_container_packet_scan(self):
        packet = (
            b"<Container:Directory><rdf:Seq>"
            b"<rdf:li><Item:Semantic>Primary</Item:Semantic></rdf:li>"
            b"<rdf:li><Item:Semantic>GainMap</Item:Semantic></rdf:li>"
            b"</rdf:Seq></Container:Directory>"
        )
        self.assertTrue(_secondary_signals_from_xmp(packet))
        primary_only = b"<Item:Semantic>Primary</Item:Semantic>"
        self.assertEqual(_secondary_signals_from_xmp(primary_only), ())

    def test_com_comment_strict_mapping_and_thumbnail(self):
        before = PhotoMeta(embedded_all={"file:comment": "Lavc63.24.100"})
        after = PhotoMeta(
            exif_all={"exififd:usercomment": "Lavc63.24.100"},
            embedded_all={"exififd:usercomment": "Lavc63.24.100"},
            canonical={"usercomment": {"Lavc63.24.100"}},
        )
        self.assertEqual(compare_photo_meta(before, after, strict=True), "")
        # Thumbnail loss is noticed in strict, residue fails strip.
        with_thumb = PhotoMeta(embedded_all={"ifd1:thumbnailimage": "<presente>"})
        self.assertIn("thumbnailimage", photo_strip_problem(with_thumb))
        self.assertIn(
            "thumbnailimage",
            compare_photo_meta(with_thumb, PhotoMeta(), strict=True),
        )
        # Unknown embedded group loss is noticed in strict.
        unknown = PhotoMeta(embedded_all={"jumbf:uuid": "abc"})
        self.assertIn(
            "jumbf:uuid", compare_photo_meta(unknown, PhotoMeta(), strict=True),
        )
        # ICC identity is compared in both modes.
        icc_a = PhotoMeta(icc_sha256="a" * 64)
        self.assertIn("ICC", compare_photo_meta(icc_a, PhotoMeta()))
        self.assertIn("ICC", compare_photo_meta(icc_a, PhotoMeta(), strict=True))


class PngBonificaTests(unittest.TestCase):
    def _write(self, root: Path, data: bytes) -> Path:
        path = root / "a.png"
        path.write_bytes(data)
        return path

    def test_duplicate_text_chunks_are_unhandled(self):
        with tempfile.TemporaryDirectory() as td:
            path = self._write(Path(td), _png_with([
                (b"tEXt", b"Description\0first"),
                (b"tEXt", b"Description\0second"),
            ]))
            self.assertIn("Description", unhandled_png_text_chunks(path))
            self.assertEqual(len(png_inspect(path).text_chunks), 2)

    def test_text_bomb_is_fail_closed(self):
        with tempfile.TemporaryDirectory() as td:
            bomb = zlib.compress(b"\0" * (17 * 1024 * 1024))
            path = self._write(Path(td), _png_with([(b"zTXt", b"Key\0\0" + bomb)]))
            with self.assertRaises(VerificationError):
                png_inspect(path)
            self.assertIn("__metadati_png_illeggibili__", unhandled_png_text_chunks(path))

    def test_gamma_without_icc_copies_but_with_icc_proceeds(self):
        with tempfile.TemporaryDirectory() as td:
            path = self._write(Path(td), _png_with([
                (b"gAMA", struct.pack(">I", 100000)),
            ]))
            self.assertIn("gAMA", png_color_problem(path, has_icc=False))
            self.assertEqual(png_color_problem(path, has_icc=True), "")

    def test_auxiliary_and_private_chunks_copy_even_with_icc(self):
        with tempfile.TemporaryDirectory() as td:
            for ctype, data in (
                (b"bKGD", b"\0\xff\0\xff\0\xff"),
                (b"sBIT", b"\x08\x08\x08"),
                (b"hIST", b"\0\x01"),
                (b"prVt", b"secret-personal-data"),
            ):
                path = self._write(Path(td), _png_with([(ctype, data)]))
                self.assertIn(
                    ctype.decode(), png_color_problem(path, has_icc=True),
                )
                self.assertIn(
                    ctype.decode(), png_color_problem(path, has_icc=False),
                )
                self.assertEqual(
                    png_inspect(path).unhandled_chunks, [ctype.decode()],
                )

    def test_phys_density_copies_even_with_icc(self):
        with tempfile.TemporaryDirectory() as td:
            path = self._write(Path(td), _png_with([
                (b"pHYs", struct.pack(">IIB", 11811, 11811, 1)),  # 300 dpi
            ]))
            self.assertIn("pHYs", png_color_problem(path, has_icc=True))
            self.assertIn("pHYs", png_color_problem(path, has_icc=False))

    def test_malformed_png_raises_instead_of_empty(self):
        with tempfile.TemporaryDirectory() as td:
            path = self._write(Path(td), PNG_1X1[:-12] + b"\xff" * 20)
            with self.assertRaises(VerificationError):
                png_inspect(path)


@unittest.skipUnless(have("ffmpeg", "ffprobe"), "ffmpeg/ffprobe assenti")
class SsimAlphaTests(unittest.TestCase):
    def test_alpha_difference_is_visible(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            opaque, transparent = root / "opaque.png", root / "transparent.png"
            ffmpeg("-f", "lavfi", "-i", "color=red:s=64x64",
                   "-frames:v", "1", opaque)
            ffmpeg("-f", "lavfi", "-i", "color=red@0.0:s=64x64,format=rgba",
                   "-frames:v", "1", transparent)
            detail = photo_ssim_detail("ffmpeg", opaque, transparent)
            self.assertLess(detail["alpha"], 0.999)
            same = photo_ssim_detail("ffmpeg", opaque, opaque)
            self.assertGreaterEqual(same["alpha"], 0.999)
            self.assertGreaterEqual(same["channel_min"], 0.95)
            self.assertLessEqual(same["block_max_diff"], 20.0)

    def test_local_hole_is_visible_to_block_diff(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            grad, hole = root / "grad.png", root / "hole.png"
            ffmpeg(
                "-f", "lavfi", "-i",
                "gradients=s=640x480:c0=0x204060:c1=0xC0A080"
                ":x0=0:y0=0:x1=640:y1=480",
                "-frames:v", "1", grad,
            )
            ffmpeg(
                "-i", grad, "-vf",
                "drawbox=x=270:y=190:w=100:h=100:color=black:t=fill",
                "-frames:v", "1", hole,
            )
            detail = photo_ssim_detail("ffmpeg", grad, hole)
            # Global SSIM alone would pass this; the block floor must not.
            self.assertGreater(detail["all"], 0.98)
            self.assertGreater(detail["block_max_diff"], 20.0)


class VideoCompareBonificaTests(unittest.TestCase):
    def test_identical_snapshots_pass(self):
        self.assertEqual(_compare(_probe(), _probe()), "")

    def test_added_format_tag_and_lost_disposition_fail(self):
        after = _probe()
        after["format"]["tags"]["com.apple.quicktime.location"] = "secret"
        after["streams"][0]["disposition"]["hearing_impaired"] = 1
        problem = _compare(_probe(), after)
        self.assertIn("com.apple.quicktime.location", problem)
        self.assertIn("hearing_impaired", problem)

    def test_strip_stream_personal_tag_fails(self):
        after = _probe()
        after["format"]["tags"] = {"encoder": "Lavf"}
        after["streams"][1]["tags"]["description"] = "personal-audio-desc"
        problem = _compare(_probe(), after, keep_metadata=False)
        self.assertIn("description", problem)

    def test_audio_copy_fields_and_opus_plausibility(self):
        after = _probe()
        after["streams"][1].update(
            sample_rate="8000", bit_rate="6000", nb_read_packets=10,
        )
        problem = _compare(_probe(), after)
        self.assertIn("sample rate", problem)
        self.assertIn("pacchetti", problem)

        opus = _probe()
        opus["streams"][1].update(
            codec_name="opus", sample_rate="8000", bit_rate="6000",
            nb_read_packets=150,
        )
        problem = _compare(_probe(), opus, audio_mode="opus", opus_bitrate="128k")
        self.assertIn("sample rate Opus", problem)
        self.assertIn("bitrate Opus", problem)

    def test_side_data_and_rotation_loss_fail(self):
        before = _probe()
        before["streams"][0]["side_data_list"] = [
            {"side_data_type": "Spherical Mapping", "projection": "equirectangular"},
            {"side_data_type": "Display Matrix", "rotation": -180},
        ]
        problem = _compare(before, _probe())
        self.assertIn("side data", problem)

    def test_chapter_time_and_tag_changes_fail(self):
        after = _probe()
        after["chapters"][0]["start_time"] = "0.49"
        after["chapters"][0]["tags"]["description"] = "extra"
        problem = _compare(_probe(), after)
        self.assertIn("capitolo 0", problem)

    def test_container_start_offset_is_normalised(self):
        before = _probe()
        before["format"].update(
            format_name="mpegts", start_time="1.445333", duration="3.021",
        )
        before["streams"][0]["start_time"] = "1.466667"
        before["streams"][1]["start_time"] = "1.445333"
        before["chapters"][0].update(start_time="1.445", end_time="4.445")
        after = _probe()
        after["format"].update(
            format_name="matroska,webm", start_time="0.0", duration="3.029",
        )
        after["streams"][0]["start_time"] = "0.021"
        after["streams"][1]["start_time"] = "0.0"
        self.assertEqual(_compare(before, after), "")

    def test_vp8_unknown_color_space_default_and_personal_duration(self):
        before = _probe()
        before["streams"][0]["color_space"] = "unknown"
        after = _probe()
        after["streams"][0]["color_space"] = "bt470bg"
        self.assertEqual(_compare(before, after), "")
        # A personal tag borrowing a technical name is not technical.
        after["format"]["tags"] = {"duration": "My holiday"}
        problem = _compare(before, after, keep_metadata=False)
        self.assertIn("duration", problem)

    def test_malformed_probe_raises_verification_error(self):
        bad = _probe()
        bad["streams"][1]["nb_read_packets"] = "x"
        with self.assertRaises(VerificationError):
            _compare(bad, _probe())


class ProcessorBonificaTests(unittest.TestCase):
    def _setup(self, root: Path):
        src, out = root / "in", root / "out"
        src.mkdir()
        out.mkdir()
        (src / "a.txt").write_bytes(b"AAAA")
        (out / "a.txt").write_bytes(b"AAAA")
        source = DirSource(src)
        entry = source.entries[0]
        entry.planned_action = "copy"
        cfg = Config(
            output_root=out, staging_dir=out, temp_dir=root, tools=Tools(),
            state=None, run_id="run", overwrite=False, verify=True,  # type: ignore[arg-type]
            audio_mode="copy", opus_bitrate="160k", crf=28, preset=6,
            photo_quality=88, keep_metadata=False, jxl_effort=10, timeout=0,
            owned_records={
                "a.txt": {
                    "dest_size": 4,
                    "dest_sha256": hashlib.sha256(b"AAAA").hexdigest(),
                },
            },
        )
        record = {
            "rel": "a.txt", "kind": entry.kind, "src_size": 4,
            "status": "copied", "operation": "copy_unchanged",
            "dest_rel": "a.txt", "params_json": "{}",
            "src_fingerprint": source.fingerprint(entry),
            "src_sha256": hashlib.sha256(b"AAAA").hexdigest(),
            "dest_size": 4,
            "dest_sha256": hashlib.sha256(b"AAAA").hexdigest(),
            "verification": "sha256_ok",
        }
        processor = Processor(cfg, source, {entry.key: record})
        return src, out, source, entry, cfg, record, processor

    def test_resume_verified_then_source_change_and_poisoning(self):
        with tempfile.TemporaryDirectory() as td:
            src, _out, source, entry, _cfg, record, processor = self._setup(Path(td))
            resumed = processor._resume_result(entry, source.fingerprint(entry))
            self.assertIsNotNone(resumed)
            self.assertEqual(resumed.status, "skipped")
            # Same size, same fingerprint fields: the source hash must catch it.
            (src / "a.txt").write_bytes(b"BBBB")
            self.assertIsNone(
                processor._resume_result(entry, record["src_fingerprint"]),
            )
            (src / "a.txt").write_bytes(b"AAAA")
            record["dest_rel"] = "../evil.txt"
            self.assertIsNone(
                processor._resume_result(entry, record["src_fingerprint"]),
            )

    def test_owned_replacement_requires_identity(self):
        with tempfile.TemporaryDirectory() as td:
            _src, out, _source, _entry, _cfg, _record, processor = self._setup(Path(td))
            self.assertTrue(processor._may_replace("a.txt"))
            (out / "a.txt").write_bytes(b"USER")
            self.assertFalse(processor._may_replace("a.txt"))
            (out / "a.txt").unlink()
            self.assertFalse(processor._may_replace("a.txt"))

    def test_any_conversion_exception_falls_back_to_copy(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _src, out, _source, entry, _cfg, _record, processor = self._setup(root)
            entry.kind = "jpeg"
            entry.planned_action = "convert"
            entry.primary_rel = "a.jxl"
            processor.records = {}
            (out / "a.txt").unlink()
            with mock.patch.object(
                processor, "_convert", side_effect=RuntimeError("boom"),
            ):
                result = processor.process(entry)
            self.assertEqual(result.status, "copied")
            self.assertEqual(result.operation, "copy_fallback")
            self.assertIn("boom", result.reason)
            self.assertTrue(result.src_fingerprint)
            with mock.patch.object(
                processor, "_convert", side_effect=MemoryError("oom"),
            ):
                with self.assertRaises(MemoryError):
                    processor.process(entry)

    def test_sniff_discordant_content_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _src, _out, _source, _entry, _cfg, _record, processor = self._setup(root)
            fake_jpeg = root / "fake.jpg"
            fake_jpeg.write_bytes(PNG_1X1)
            entry = Entry(key="fake.jpg", rel="fake.jpg", size=len(PNG_1X1),
                          kind="jpeg", primary_rel="fake.jxl")
            with self.assertRaises(OptimizerError):
                processor._convert_photo(entry, fake_jpeg, len(PNG_1X1))

    def test_sniff_unknown_magic_and_adobe_rgb_without_icc(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _src, _out, _source, _entry, cfg, _record, processor = self._setup(root)
            ppm = root / "fake.jpg"
            ppm.write_bytes(b"P6\n2 2\n255\n" + b"\x00" * 12)
            entry = Entry(key="fake.jpg", rel="fake.jpg", size=ppm.stat().st_size,
                          kind="jpeg", primary_rel="fake.jxl")
            with self.assertRaises(OptimizerError) as ctx:
                processor._convert_photo(entry, ppm, entry.size)
            self.assertIn("non riconosciuto", str(ctx.exception))

            jpeg = root / "adobe.jpg"
            jpeg.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 32)
            cfg.tools = Tools(
                cjxl="cjxl", djxl="djxl", exiftool="exiftool",
                ffmpeg="ffmpeg", ffprobe="ffprobe",
            )
            entry = Entry(key="adobe.jpg", rel="adobe.jpg",
                          size=jpeg.stat().st_size, kind="jpeg",
                          primary_rel="adobe.jxl")
            meta = PhotoMeta(width=2, height=2, color_space_values=("2",))
            with mock.patch(
                "optimizer.processor.read_photo_meta", return_value=meta,
            ):
                with self.assertRaises(OptimizerError) as ctx:
                    processor._convert_photo(entry, jpeg, entry.size)
            self.assertIn("ColorSpace", str(ctx.exception))

    def test_video_data_track_copies_instead_of_hanging(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _src, _out, _source, _entry, cfg, _record, processor = self._setup(root)
            cfg.tools = Tools(
                ffmpeg="ffmpeg", ffprobe="ffprobe",
                encoders={"libsvtav1"},
            )
            local = root / "clip.mov"
            local.write_bytes(b"\x00" * 64)
            entry = Entry(key="clip.mov", rel="clip.mov", size=64,
                          kind="video", primary_rel="clip.mkv")
            probe = {"streams": [
                {"index": 0, "codec_type": "video", "codec_name": "h264"},
                {"index": 1, "codec_type": "data", "codec_name": "unknown",
                 "codec_tag_string": "tmcd"},
            ], "format": {}, "chapters": []}
            with mock.patch(
                "optimizer.processor.ffprobe_json", return_value=probe,
            ):
                with self.assertRaises(OptimizerError) as ctx:
                    processor._convert_video(entry, local, 64)
            self.assertIn("Matroska", str(ctx.exception))

    def test_params_include_verify_and_clamped_effort(self):
        with tempfile.TemporaryDirectory() as td:
            _src, _out, _source, _entry, cfg, _record, _p = self._setup(Path(td))
            cfg.tools = Tools(jxl_max_effort=9)
            entry = Entry(key="p.jpg", rel="p.jpg", size=1, kind="jpeg")
            params = params_for(cfg, entry)
            self.assertEqual(params["effort"], 9)
            self.assertEqual(params["verify"], True)

    def test_params_clamp_svt_preset_to_probed_maximum(self):
        with tempfile.TemporaryDirectory() as td:
            _src, _out, _source, _entry, cfg, _record, _p = self._setup(Path(td))
            cfg.preset = 13
            cfg.tools = Tools(svt_max_preset=12)
            entry = Entry(key="v.mkv", rel="v.mkv", size=1, kind="video")
            self.assertEqual(params_for(cfg, entry)["preset"], 12)

    def test_streamhash_v1_and_v2_formats_parse(self):
        digest = "d543c9c255fca057939f8c81003f2f04351624e622aa6da1923f2e21e22d9ce9"
        # FFmpeg 6.1 (Ubuntu 24.04) streamhash format v1.
        self.assertEqual(
            _parse_streamhash(f"0,a,SHA256={digest}\n"),
            (None, digest, ""),
        )
        # Newer FFmpeg format v2 with header and extradata.
        extra = "643b0e23faf2831be78dddd3de11c0f1b4aac4d4f762554c9bdaab7cc1e9e409"
        v2 = (
            "#format: stream checksums\n#version: 2\n#hash: SHA256\n"
            f"#extradata 0,                               5, {extra}\n"
            "#stream#, size, hash\n"
            f"0,       47237, {digest}\n"
        )
        self.assertEqual(_parse_streamhash(v2), (47237, digest, extra))
        self.assertIsNone(_parse_streamhash("0,a,SHA256=xyz\n"))
        self.assertIsNone(_parse_streamhash(""))


class CleanupStagingTests(unittest.TestCase):
    def test_prudent_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            current = root / (".opt-staging-" + "a" * 32)
            other = root / (".opt-staging-" + "b" * 32)
            old = root / (".opt-staging-" + "c" * 32)
            for path in (current, other, old):
                path.mkdir()
                # Marker run id equals the hex suffix, as created for real.
                (path / ".opt-staging").write_text(path.name.removeprefix(".opt-staging-"))
            past = time.time() - 25 * 3600
            os.utime(old / ".opt-staging", (past, past))
            os.utime(old, (past, past))
            link = root / (".opt-staging-" + "d" * 32)
            link.symlink_to(current, target_is_directory=True)
            removed = cleanup_stale_staging(root, current_run_id="a" * 32)
            self.assertEqual(set(removed), {other, old})
            self.assertTrue(current.is_dir())
            self.assertTrue(link.is_symlink())


if __name__ == "__main__":
    unittest.main()
