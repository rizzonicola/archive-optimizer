"""Real SVT-AV1 / FFmpeg video integration tests."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.helpers import (
    ffmpeg,
    opus_ready,
    probe,
    read_report,
    run_cli,
    run_ok,
    sha256,
    svt_ready,
    tree_state,
)

SRT = """1
00:00:00,200 --> 00:00:01,200
Ciao mondo

2
00:00:01,500 --> 00:00:02,800
Seconda riga
"""


def chapters_file(path: Path, end_ms: int) -> None:
    half = end_ms // 2
    path.write_text(
        ";FFMETADATA1\n"
        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\n"
        f"END={half}\ntitle=Inizio\n\n"
        "[CHAPTER]\nTIMEBASE=1/1000\n"
        f"START={half}\nEND={end_ms}\ntitle=Fine\n",
        encoding="utf-8",
    )


def make_video(
    path: Path,
    *,
    duration: float = 6.0,
    size: str = "640x480",
    fps: str = "30",
    codec: str = "libx264",
    pix_fmt: str = "yuv420p",
    crf: str = "18",
    container_options: tuple[str, ...] = (),
    extra_metadata: tuple[str, ...] = (),
    hdr: bool = False,
) -> None:
    base = path.parent
    srt = base / "subs.srt"
    chapters = base / "chapters.txt"
    srt.write_text(SRT, encoding="utf-8")
    chapters_file(chapters, int(duration * 1000))
    args: list[object] = [
        "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={fps}",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
        "-i", srt, "-i", chapters, "-t", str(duration),
        "-map", "0:v:0", "-map", "1:a:0", "-map", "2:s:0",
        "-map_chapters", "3",
        "-c:v", codec, "-preset", "ultrafast", "-pix_fmt", pix_fmt, "-crf", crf,
        "-c:a", "aac", "-b:a", "128k", "-c:s", "srt",
        "-metadata", "title=Test Title",
        "-metadata", "artist=Test Artist",
        "-metadata", "creation_time=2024-05-06T07:08:09Z",
        "-metadata", "location=+45.4642+009.1900/",
        "-metadata:s:a:0", "language=eng",
        "-metadata:s:a:0", "title=English audio",
        "-metadata:s:s:0", "language=ita",
        "-metadata:s:s:0", "title=Italian subs",
        "-metadata:s:v:0", "title=Main video",
        *extra_metadata,
        *container_options,
        path,
    ]
    if hdr:
        # FFmpeg 9/libx264 ignore the generic -color_* options for primaries
        # and transfer; the x264 params are what actually tag the stream.
        args = [
            *args[:-1],
            "-x264-params",
            "colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc",
            "-color_range", "tv",
            path,
        ]
    ffmpeg(*args)


def make_mp4_with_mov_text(path: Path, *, duration: float = 4.0) -> None:
    srt = path.parent / "subs.srt"
    srt.write_text(SRT, encoding="utf-8")
    ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
        "-i", srt, "-t", str(duration),
        "-map", "0:v:0", "-map", "1:a:0", "-map", "2:s:0",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-crf", "20",
        "-c:a", "aac", "-b:a", "128k", "-c:s", "mov_text",
        "-metadata", "title=MP4 Title",
        "-metadata:s:a:0", "language=eng",
        "-metadata:s:s:0", "language=ita",
        path,
    )


@unittest.skipUnless(svt_ready(), "FFmpeg con libsvtav1 non disponibile")
class VideoIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="opt-video-")
        self.root = Path(self.tmp.name)
        self.src = self.root / "in"
        self.out = self.root / "out"
        self.state = self.root / "state.sqlite3"
        self.report = self.root / "report.csv"
        self.src.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *extra: object):
        return run_ok(
            "--input", self.src, "--output", self.out,
            "--state-db", self.state, "--report", self.report,
            "--timeout", "300", "--verify", "--video-jobs", "1",
            # Preset 6 (product default) is minutes per clip on CI runners with
            # Ubuntu 24.04 libsvtav1 1.8 (run #6 canceled in this step);
            # these tests assert streams/metadata/verify, not encode speed.
            "--preset", "13", *extra,
        )

    def assert_converted(self, name: str) -> dict:
        # The report reason is the diagnosis when a conversion falls
        # back to copy (e.g. an old-FFmpeg verify difference in CI):
        # surface it in the failure instead of a bare codec mismatch.
        row = {r["source"]: r for r in read_report(self.report)}[name]
        self.assertEqual(row["status"], "converted", row)
        return row

    def test_av1_conversion_preserves_streams_metadata_chapters(self):
        source = self.src / "Clip 01.mkv"
        make_video(source, duration=3.0, size="320x240")
        before = tree_state(self.src)
        source_size = source.stat().st_size

        self._run("--profile", "balanced", "--keep-metadata")
        self.assert_converted("Clip 01.mkv")
        self.assertEqual(tree_state(self.src), before)

        output = self.out / "Clip 01.mkv"
        self.assertTrue(output.is_file())
        doc = probe(output)
        fmt = doc["format"]
        self.assertEqual(fmt.get("format_name"), "matroska,webm")
        self.assertLess(output.stat().st_size, source_size)
        streams = doc["streams"]
        self.assertEqual([s["codec_type"] for s in streams],
                         ["video", "audio", "subtitle"])
        self.assertEqual(streams[0]["codec_name"], "av1")
        self.assertEqual(streams[0]["width"], 320)
        self.assertEqual(streams[0]["height"], 240)
        self.assertEqual(streams[0]["pix_fmt"], "yuv420p")
        self.assertAlmostEqual(float(streams[0]["avg_frame_rate"].split("/")[0])
                               / float(streams[0]["avg_frame_rate"].split("/")[1]),
                               30.0, places=2)
        self.assertEqual(streams[1]["codec_name"], "aac")
        self.assertEqual(streams[1]["tags"]["language"], "eng")
        self.assertEqual(streams[1]["tags"]["title"], "English audio")
        self.assertEqual(streams[2]["codec_name"], "subrip")
        self.assertEqual(streams[2]["tags"]["language"], "ita")
        chapters = doc.get("chapters") or []
        self.assertEqual(len(chapters), 2)
        self.assertEqual(chapters[0]["tags"]["title"], "Inizio")
        self.assertEqual(chapters[1]["tags"]["title"], "Fine")
        tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
        self.assertEqual(tags.get("title"), "Test Title")
        self.assertEqual(tags.get("artist"), "Test Artist")
        self.assertEqual(tags.get("location"), "+45.4642+009.1900/")
        self.assertTrue(tags.get("creation_time", "").startswith("2024-05-06"))

        row = {r["source"]: r for r in read_report(self.report)}["Clip 01.mkv"]
        self.assertEqual(row["status"], "converted")
        self.assertEqual(row["operation"], "convert_video_av1")
        self.assertIn("streams+metadata+decode", row["metadata_verification"])
        self.assertEqual(row["dest_sha256"], sha256(output))

    def test_rotated_video_is_baked_upright(self):
        source = self.src / "rotated.mp4"
        ffmpeg(
            "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-t", "4", "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-crf", "18",
            "-c:a", "aac", "-b:a", "128k", source,
        )
        rotated = self.src / "rotated-source.mp4"
        ffmpeg("-display_rotation", "90", "-i", source, "-c", "copy", rotated)
        rotated.replace(source)

        self._run("--profile", "balanced")
        self.assert_converted("rotated.mp4")
        output = self.out / "rotated.mkv"
        self.assertTrue(output.is_file())
        stream = next(
            s for s in probe(output)["streams"] if s["codec_type"] == "video"
        )
        self.assertEqual(stream["width"], 240)
        self.assertEqual(stream["height"], 320)
        side_data = stream.get("side_data_list") or []
        self.assertFalse(any("rotation" in item for item in side_data))

    def test_default_strips_global_tags_keeps_streams_and_chapters(self):
        source = self.src / "privacy.mkv"
        make_video(source, duration=3.0, size="320x240")
        self._run()  # bilanciato: metadati contenitore rimossi
        self.assert_converted("privacy.mkv")

        output = self.out / "privacy.mkv"
        self.assertTrue(output.is_file())
        doc = probe(output)
        tags = {k.lower(): v for k, v in (doc["format"].get("tags") or {}).items()}
        for key in ("title", "artist", "location", "creation_time", "date"):
            self.assertNotIn(key, tags)

        streams = doc["streams"]
        self.assertEqual(streams[1]["tags"]["language"], "eng")
        self.assertEqual(streams[1]["tags"]["title"], "English audio")
        self.assertEqual(streams[2]["tags"]["language"], "ita")
        self.assertEqual(streams[2]["tags"]["title"], "Italian subs")
        chapters = doc.get("chapters") or []
        self.assertEqual([c["tags"]["title"] for c in chapters], ["Inizio", "Fine"])

        row = {r["source"]: r for r in read_report(self.report)}["privacy.mkv"]
        self.assertEqual(row["status"], "converted")
        self.assertEqual(row["metadata_verification"], "streams+technical+decode")

    def test_mov_text_subtitles_become_srt_and_text_matches(self):
        source = self.src / "sottotitoli.mp4"
        make_mp4_with_mov_text(source)
        # Synthetic footage is already cheap in H.264: use the compact profile
        # so the size rule (keep original when AV1 is bigger) does not apply.
        self._run("--profile", "compact")
        self.assert_converted("sottotitoli.mp4")

        output = self.out / "sottotitoli.mkv"
        doc = probe(output)
        subs = [s for s in doc["streams"] if s["codec_type"] == "subtitle"]
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]["codec_name"], "subrip")
        self.assertEqual(subs[0]["tags"]["language"], "ita")
        extracted = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-v", "error", "-i", str(output),
                "-map", "0:s:0", "-f", "srt", "-",
            ],
            capture_output=True, text=True, timeout=120,
        ).stdout
        self.assertIn("Ciao mondo", extracted)
        self.assertIn("Seconda riga", extracted)
        row = {r["source"]: r for r in read_report(self.report)}["sottotitoli.mp4"]
        self.assertEqual(row["status"], "converted")

    def test_already_av1_is_copied_unchanged(self):
        source = self.src / "gia_av1.mkv"
        ffmpeg(
            "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=30",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-t", "2", "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "libsvtav1", "-preset", "10", "-crf", "40",
            "-c:a", "aac", source,
        )
        source_hash = sha256(source)
        proc = run_cli(
            "--input", self.src, "--output", self.out,
            "--state-db", self.state, "--report", self.report,
            "--timeout", "600",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        output = self.out / "gia_av1.mkv"
        self.assertEqual(sha256(output), source_hash)
        row = {r["source"]: r for r in read_report(self.report)}["gia_av1.mkv"]
        self.assertEqual(row["operation"], "copy_fallback")
        self.assertEqual(row["status"], "copied")
        self.assertIn("già efficiente", row["reason"])

    def test_lossless_av1_larger_than_source_keeps_original(self):
        source = self.src / "piccolo.mkv"
        make_video(
            source, duration=1.0, size="160x120", crf="51",
            container_options=("-an",),
        )
        source_hash = sha256(source)
        proc = run_cli(
            "--input", self.src, "--output", self.out,
            "--state-db", self.state, "--report", self.report,
            "--timeout", "300", "--preset", "13", "--crf", "0",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        output = self.out / "piccolo.mkv"
        self.assertTrue(output.is_file())
        self.assertEqual(sha256(output), source_hash)
        row = {r["source"]: r for r in read_report(self.report)}["piccolo.mkv"]
        self.assertEqual(row["operation"], "copy_fallback")
        self.assertIn("non più piccolo", row["reason"])

    @unittest.skipUnless(opus_ready(), "libopus non disponibile")
    def test_audio_mode_opus_is_explicit_and_verified(self):
        source = self.src / "audio.mkv"
        make_video(source, duration=4.0, size="320x240")
        self._run("--audio-mode", "opus", "--opus-bitrate", "128k")
        self.assert_converted("audio.mkv")
        output = self.out / "audio.mkv"
        doc = probe(output)
        audio = [s for s in doc["streams"] if s["codec_type"] == "audio"]
        self.assertEqual(audio[0]["codec_name"], "opus")
        self.assertEqual(audio[0]["tags"]["language"], "eng")
        row = {r["source"]: r for r in read_report(self.report)}["audio.mkv"]
        self.assertEqual(row["status"], "converted")

    def test_10bit_hdr_color_metadata_is_preserved(self):
        source = self.src / "hdr.mkv"
        try:
            make_video(
                source, duration=4.0, size="320x240", pix_fmt="yuv420p10le",
                hdr=True,
            )
        except AssertionError as exc:
            self.skipTest(f"encoder 10-bit non disponibile: {exc}")
        proc = run_cli(
            "--input", self.src, "--output", self.out,
            "--state-db", self.state, "--report", self.report,
            "--timeout", "300", "--preset", "13",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assert_converted("hdr.mkv")
        output = self.out / "hdr.mkv"
        stream = next(s for s in probe(output)["streams"] if s["codec_type"] == "video")
        self.assertEqual(stream["codec_name"], "av1")
        self.assertEqual(stream["pix_fmt"], "yuv420p10le")
        self.assertEqual(stream["color_primaries"], "bt2020")
        self.assertEqual(stream["color_transfer"], "smpte2084")
        self.assertEqual(stream["color_space"], "bt2020nc")
        row = {r["source"]: r for r in read_report(self.report)}["hdr.mkv"]
        self.assertEqual(row["status"], "converted")


if __name__ == "__main__":
    unittest.main()
