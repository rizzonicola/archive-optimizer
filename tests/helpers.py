"""Shared fixtures and helpers for the real-tool integration tests."""

from __future__ import annotations

import csv
import functools
import glob
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "archive_optimizer.py"


def have(*names: str) -> bool:
    return all(shutil.which(name) for name in names)


@functools.lru_cache(maxsize=1)
def photo_tools() -> bool:
    # Capability, not just presence: e.g. an ExifTool without JXL write
    # support or a cjxl/djxl missing the options used must skip, not fail.
    if not have("cjxl", "djxl", "exiftool", "ffmpeg", "ffprobe"):
        return False
    from optimizer.tools import detect_tools

    return detect_tools().photo_ready


@functools.lru_cache(maxsize=1)
def svt_ready() -> bool:
    if not have("ffmpeg", "ffprobe"):
        return False
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-encoders"],
        capture_output=True, text=True, timeout=60,
    )
    return "libsvtav1" in proc.stdout


@functools.lru_cache(maxsize=1)
def opus_ready() -> bool:
    if not have("ffmpeg"):
        return False
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-encoders"],
        capture_output=True, text=True, timeout=60,
    )
    return "libopus" in proc.stdout


def run_cli(*args: object, timeout: int = 1200, env: dict | None = None):
    cmd = [sys.executable, str(CLI), *(str(a) for a in args)]
    e = os.environ.copy() if env is None else env
    return subprocess.run(
        cmd, cwd=ROOT, capture_output=True, text=True, timeout=timeout, env=e,
    )


def run_ok(*args: object, timeout: int = 1200) -> subprocess.CompletedProcess:
    proc = run_cli(*args, timeout=timeout)
    if proc.returncode != 0:
        raise AssertionError(
            f"CLI fallita (rc={proc.returncode})\nSTDOUT:\n{proc.stdout}\n"
            f"STDERR:\n{proc.stderr}"
        )
    return proc


def ffmpeg(*args: object, timeout: int = 300) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-y",
         *(str(a) for a in args)],
        capture_output=True, text=True, timeout=timeout,
    )
    if proc.returncode != 0:
        raise AssertionError(f"ffmpeg fallita: {proc.stderr[-2000:]}")
    return proc


def exiftool(*args: object) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["exiftool", "-q", "-overwrite_original", *(str(a) for a in args)],
        capture_output=True, text=True, timeout=120,
    )
    if proc.returncode != 0:
        raise AssertionError(f"exiftool fallita: {proc.stderr[-2000:]}")
    return proc


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def find_srgb_icc() -> Path | None:
    patterns = [
        "/nix/store/*colord-*/share/color/icc/colord/sRGB.icc",
        "/usr/share/color/icc/colord/sRGB.icc",
        "/usr/share/color/icc/*sRGB*.icc",
        "/usr/share/color/icc/*.icc",
    ]
    for pattern in patterns:
        matches = sorted(glob.glob(pattern))
        if matches:
            return Path(matches[0])
    return None


def add_photo_metadata(path: Path, *, icc: Path | None = None) -> None:
    args: list[object] = [
        "-Make=TestCam", "-Model=TestModel",
        "-DateTimeOriginal=2024:05:06 07:08:09",
        "-CreateDate=2024:05:06 07:08:09",
        "-ModifyDate=2024:05:06 07:08:09",
        "-OffsetTimeOriginal=+02:00",
        "-GPSLatitude=45.4642", "-GPSLatitudeRef=N",
        "-GPSLongitude=9.19", "-GPSLongitudeRef=E",
        "-GPSAltitude=120.5",
        "-Artist=Test Artist", "-Copyright=Test Copyright",
        "-ImageDescription=Test Description",
        "-XMP:Creator=Test Artist", "-XMP:Description=Test Description",
    ]
    if icc is not None:
        args.append(f"-icc_profile<={icc}")
    exiftool(*args, path)


def make_jpeg(path: Path, *, size: str = "320x240", icc: Path | None = None) -> None:
    ffmpeg(
        "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=1",
        "-frames:v", "1", "-q:v", "2", path,
    )
    add_photo_metadata(path, icc=icc)


def make_png(
    path: Path,
    *,
    size: str = "160x120",
    alpha: bool = True,
    pix_fmt: str = "rgba",
    icc: Path | None = None,
) -> None:
    vf = "format=rgba,colorchannelmixer=aa=0.5" if alpha else "format=rgb24"
    ffmpeg(
        "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=1",
        "-vf", vf, "-frames:v", "1", "-pix_fmt", pix_fmt, path,
    )
    add_photo_metadata(path, icc=icc)


def make_gradient_png(
    path: Path,
    *,
    width: int = 256,
    height: int = 192,
    bit_depth: int = 8,
    icc: Path | None = None,
) -> None:
    """Deterministic smooth RGBA gradient PNG, written in pure Python.

    Unlike an ffmpeg lavfi fixture this is byte-identical on every
    ffmpeg version, and a smooth gradient compresses far better as
    lossless JXL than as PNG at any cjxl effort, so conversion never
    depends on the runner's tool versions (CI runs #5-#8).
    """
    import struct
    import zlib

    rows = []
    for y in range(height):
        row = bytearray(b"\x00")
        for x in range(width):
            # 16-bit values are byte-replicated (v * 257), like a real
            # 16-bit PNG promoted from 8-bit: cjxl 0.7 does not
            # round-trip arbitrary 16-bit alpha values losslessly.
            scale = 257 if bit_depth == 16 else 1
            r = x * 255 // max(width - 1, 1) * scale
            g = y * 255 // max(height - 1, 1) * scale
            b = (x + y) * 255 // max(width + height - 2, 1) * scale
            a = 127 * scale
            if bit_depth == 16:
                row += struct.pack(">HHHH", r, g, b, a)
            else:
                row += bytes((r, g, b, a))
        rows.append(bytes(row))

    def chunk(ctype: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload)) + ctype + payload
            + struct.pack(">I", zlib.crc32(ctype + payload) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, 6, 0, 0, 0)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(b"".join(rows), 6))
        + chunk(b"IEND", b"")
    )
    add_photo_metadata(path, icc=icc)


def decode_jpeg(jxl: Path, dest: Path) -> Path:
    proc = subprocess.run(
        ["djxl", str(jxl), str(dest), "--quiet"],
        capture_output=True, text=True, timeout=300,
    )
    if proc.returncode != 0:
        raise AssertionError(f"djxl fallita: {proc.stderr[-2000:]}")
    return dest


def decode_png(jxl: Path, dest: Path) -> Path:
    proc = subprocess.run(
        ["djxl", str(jxl), str(dest), "--quiet"],
        capture_output=True, text=True, timeout=60,
    )
    if proc.returncode != 0:
        # Old djxl (0.7) cannot write 16-bit alpha PNGs ("Alpha bit
        # depth does not match image bit depth"), and forcing
        # --bits_per_sample=8 silently rescales RGB/alpha, so it cannot
        # prove the pixels either. FFmpeg's JXL decoder can, at full
        # RGBA64 depth; the pixel hash below is what is being checked.
        # Mirror the product's proven raw_frame_hash invocation
        # (-nostdin/-xerror, rgba64le): the plain form without
        # -nostdin hung for the full 60s on CI's FFmpeg 6.1 while the
        # product path decoded the same JXL fine (CI run #12).
        proc = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-v", "error", "-nostdin",
                "-xerror", "-y", "-i", str(jxl),
                "-map", "0:v:0", "-frames:v", "1",
                "-pix_fmt", "rgba64le", str(dest),
            ],
            capture_output=True, text=True, timeout=60,
            stdin=subprocess.DEVNULL,
        )
    if proc.returncode != 0:
        raise AssertionError(f"decode PNG fallita: {proc.stderr[-2000:]}")
    return dest


def _png_without_metadata_chunks(path: Path) -> Path | None:
    """Copy of a PNG without text/EXIF chunks, or None if not a PNG.

    djxl can emit zTXt EXIF chunks that FFmpeg rejects while decoding;
    pixels and the ICC profile (iCCP) are untouched by removing them.
    """
    import struct
    import tempfile

    data = path.read_bytes()
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    out = bytearray(data[:8])
    pos = 8
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        end = pos + 12 + length
        if end > len(data):
            return None
        if ctype not in (b"tEXt", b"zTXt", b"iTXt", b"eXIf"):
            out += data[pos:end]
        pos = end
        if ctype == b"IEND":
            break
    fd, name = tempfile.mkstemp(suffix=".png")
    with os.fdopen(fd, "wb") as f:
        f.write(out)
    return Path(name)


def raw_pixel_hash(path: Path) -> str:
    cleaned = _png_without_metadata_chunks(path)
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-v", "error", "-nostdin",
                "-i", str(cleaned or path),
                "-map", "0:v:0", "-frames:v", "1", "-pix_fmt", "rgba64le",
                "-c:v", "rawvideo", "-f", "hash", "-hash", "sha256", "-",
            ],
            capture_output=True, text=True, timeout=300,
        )
    finally:
        if cleaned is not None:
            cleaned.unlink(missing_ok=True)
    if proc.returncode != 0:
        raise AssertionError(f"hash pixel fallito: {proc.stderr[-2000:]}")
    for token in proc.stdout.split():
        if token.startswith("SHA256="):
            return token.split("=", 1)[1]
    raise AssertionError(f"hash pixel assente: {proc.stdout}")


def probe(path: Path) -> dict:
    proc = subprocess.run(
        [
            "ffprobe", "-v", "error", "-print_format", "json",
            "-show_format", "-show_streams", "-show_chapters", str(path),
        ],
        capture_output=True, text=True, timeout=300,
    )
    if proc.returncode != 0:
        raise AssertionError(f"ffprobe fallita: {proc.stderr[-2000:]}")
    return json.loads(proc.stdout)


def stream_summary(path: Path) -> dict:
    doc = probe(path)
    return {
        "streams": [
            (s.get("codec_type"), s.get("codec_name"), s.get("width"),
             s.get("height"), (s.get("tags") or {}).get("language"))
            for s in doc.get("streams", [])
        ],
        "chapters": len(doc.get("chapters", []) or []),
        "tags": {k.lower(): v for k, v in (doc.get("format", {}).get("tags") or {}).items()},
    }


def read_report(path: Path) -> list[dict]:
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def tree_state(root: Path) -> dict[str, tuple[int, int]]:
    """Relative path -> (size, mtime_ns) for every file and directory."""
    out: dict[str, tuple[int, int]] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        st = path.lstat()
        out[rel + ("/" if path.is_dir() else "")] = (st.st_size, st.st_mtime_ns)
    return out


def make_zip_archive(path: Path, members: dict[str, bytes],
                     directories: list[str] | None = None) -> None:
    import warnings
    import zipfile

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            for name in directories or []:
                z.writestr(name.rstrip("/") + "/", b"")
            for name, data in members.items():
                z.writestr(name, data)


def temporary_directory():
    return tempfile.TemporaryDirectory(prefix="opt-test-")
