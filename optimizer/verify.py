"""Metadata extraction and independent verification of conversions."""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
import zlib
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

from .tools import Tools
from .util import OptimizerError, ToolError, VerificationError, run_tool

# Canonical names: EXIF and XMP spellings that carry the same information.
_CANON = {
    "datetimeoriginal": "datetimeoriginal",
    "createdate": "createdate",
    "modifydate": "modifydate",
    "offsettimeoriginal": "offsettimeoriginal",
    "offsettime": "offsettime",
    "offsettimedigitized": "offsettimedigitized",
    "gpslatitude": "gpslatitude",
    "gpslongitude": "gpslongitude",
    "gpsaltitude": "gpsaltitude",
    "gpsposition": "gpsposition",
    "gpsdatestamp": "gpsdatestamp",
    "gpstimestamp": "gpstimestamp",
    "orientation": "orientation",
    "make": "make",
    "model": "model",
    "lensmodel": "lensmodel",
    "lensid": "lensid",
    "serialnumber": "serialnumber",
    "bodyserialnumber": "bodyserialnumber",
    "cameraownername": "cameraownername",
    "ownername": "ownername",
    "artist": "artist",
    "creator": "artist",
    "copyright": "copyright",
    "rights": "copyright",
    "imagedescription": "imagedescription",
    "description": "imagedescription",
    "caption": "imagedescription",
    "usercomment": "usercomment",
    "comment": "usercomment",
    "title": "title",
    "xptitle": "title",
    "rating": "rating",
    "subject": "subject",
    "keywords": "subject",
}
_NUMERIC_TAGS = {"gpslatitude", "gpslongitude", "gpsaltitude", "orientation", "rating"}
_TEXT_TAGS = set(_CANON.values())
_EXIF_SKIP = {
    "thumbnailimage", "thumbnaillength", "thumbnailoffset", "previewimage",
    "previewlazyload", "exifthumbnail", "jfifversion", "jfifresolutionunits",
    "makerNOTEunknown", "makernoteunknown", "unknown", "warning",
}


def _norm(value) -> str:
    if isinstance(value, (list, tuple)):
        return "; ".join(_norm(v) for v in value)
    if isinstance(value, bytes):
        return value.hex()
    s = unicodedata.normalize("NFC", str(value)).strip()
    return re.sub(r"\s+", " ", s)


@dataclass
class PhotoMeta:
    canonical: dict[str, set[str]] = field(default_factory=dict)
    exif_all: dict[str, str] = field(default_factory=dict)
    icc_sha256: str = ""
    xmp_present: bool = False
    tags_seen: int = 0


def png_text_chunks(path: Path) -> dict[str, str]:
    """Textual PNG chunks; JPEG XL has no place to store them unchanged."""
    out: dict[str, str] = {}

    def add(key: bytes, value: str) -> None:
        name = key.decode("latin-1")
        if name != "XML:com.adobe.xmp":  # XMP is preserved and verified separately
            out[name] = value

    try:
        with open(path, "rb") as f:
            if f.read(8) != b"\x89PNG\r\n\x1a\n":
                return {}
            while True:
                header = f.read(8)
                if len(header) < 8:
                    break
                length = int.from_bytes(header[:4], "big")
                ctype = header[4:8]
                if length > 100_000_000:
                    f.seek(length + 4, os.SEEK_CUR)
                    continue
                data = f.read(length)
                f.read(4)  # CRC, checked by the PNG decoder in cjxl
                if ctype == b"IEND":
                    break
                if ctype == b"tEXt":
                    key, _, value = data.partition(b"\0")
                    add(key, value.decode("latin-1"))
                elif ctype == b"zTXt":
                    key, _, rest = data.partition(b"\0")
                    if len(rest) > 1:
                        add(key, zlib.decompress(rest[1:]).decode("latin-1"))
                elif ctype == b"iTXt":
                    key, _, rest = data.partition(b"\0")
                    if len(rest) > 2:
                        compressed, rest = rest[0], rest[2:]
                        _, _, rest = rest.partition(b"\0")     # language
                        _, _, text = rest.partition(b"\0")      # translated key
                        if compressed:
                            text = zlib.decompress(text)
                        add(key, text.decode("utf-8"))
    except (OSError, zlib.error, UnicodeDecodeError, ValueError):
        return {"__metadati_png_illeggibili__": "1"}
    return out


def unhandled_png_text_chunks(path: Path) -> dict[str, str]:
    """Text chunks with no verified EXIF/XMP counterpart in JPEG XL."""
    chunks = png_text_chunks(path)
    return {
        key: value for key, value in chunks.items()
        if re.sub(r"[^a-z0-9]", "", key.lower()) not in _CANON
    }


def _exiftool(tools: Tools, args: list[str], path: Path, *, binary: bool = False):
    if not tools.exiftool:
        raise VerificationError("ExifTool non disponibile")
    return run_tool([tools.exiftool, *args, str(path)], timeout=120, text=not binary)


def read_photo_meta(tools: Tools, path: Path) -> PhotoMeta:
    proc = _exiftool(tools, ["-j", "-G1", "-a", "-s", "-n"], path)
    try:
        doc = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise VerificationError(f"ExifTool ha restituito JSON non valido: {exc}") from exc
    if not isinstance(doc, list) or not doc:
        raise VerificationError("ExifTool non ha restituito metadati")
    data = doc[0]
    meta = PhotoMeta(tags_seen=len(data))
    for key, value in data.items():
        if key in ("SourceFile", "ExifToolVersion"):
            continue
        group, _, name = key.partition(":")
        if not name:
            continue
        upper = group.upper()
        embedded = (
            upper.startswith(("EXIF", "XMP", "IPTC"))
            or upper in {"IFD0", "IFD1", "EXIFIFD", "GPS", "INTEROPIFD",
                         "SUBIFD", "PNG", "MAKERNOTES", "PHOTOSHOP"}
            or (upper == "COMPOSITE"
                and name.strip().lower() in {"gpslatitude", "gpslongitude",
                                             "gpsaltitude", "gpsposition"})
        )
        short = name.strip().lower()
        canon = _CANON.get(short)
        if embedded and canon and value not in (None, ""):
            meta.canonical.setdefault(canon, set()).add(_norm(value))
        exif_group = group.upper().startswith("EXIF") or group.upper() in {
            "IFD0", "IFD1", "EXIFIFD", "GPS", "INTEROPIFD", "SUBIFD",
            "MAKERNOTES", "PANASONIC", "CANON", "NIKON", "SONY",
        }
        if exif_group:
            if short not in _EXIF_SKIP and value not in (None, ""):
                meta.exif_all[f"{short}"] = _norm(value)

    icc = _exiftool(tools, ["-b", "-icc_profile"], path, binary=True).stdout or b""
    if icc:
        meta.icc_sha256 = hashlib.sha256(icc).hexdigest()
    xmp = _exiftool(tools, ["-b", "-xmp"], path, binary=True).stdout or b""
    meta.xmp_present = bool(xmp)
    return meta


def _value_equal(canon: str, a: str, b: str) -> bool:
    if canon in ("gpslatitude", "gpslongitude"):
        try:
            return abs(float(a) - float(b)) <= 1e-6
        except ValueError:
            return a == b
    if canon == "gpsaltitude":
        try:
            return abs(float(a) - float(b)) <= 0.01
        except ValueError:
            return a == b
    if canon in _NUMERIC_TAGS:
        try:
            return float(a) == float(b)
        except ValueError:
            return a == b
    return a == b


def compare_photo_meta(
    before: PhotoMeta,
    after: PhotoMeta,
    *,
    strict: bool = False,
) -> str:
    """Return '' when all important metadata survived, else a reason."""
    problems: list[str] = []
    for canon, values in sorted(before.canonical.items()):
        got = after.canonical.get(canon, set())
        for value in sorted(values):
            if not any(_value_equal(canon, value, other) for other in got):
                problems.append(f"{canon}={value!r} mancante o alterato")
    if strict:
        if before.xmp_present and not after.xmp_present:
            problems.append("pacchetto XMP mancante")
        for key, value in sorted(before.exif_all.items()):
            got = after.exif_all.get(key)
            if got is None:
                problems.append(f"campo EXIF {key} mancante")
            elif got != value:
                problems.append(f"campo EXIF {key} alterato")
    if problems:
        more = "" if len(problems) <= 8 else f" (+{len(problems) - 8} altri)"
        return "; ".join(problems[:8]) + more
    return ""


def raw_frame_hash(tools: Tools, ffmpeg: str, path: Path) -> str:
    """Hash decoded RGBA pixels, streaming through FFmpeg (no full frame in RAM)."""
    proc = run_tool(
        [
            ffmpeg, "-hide_banner", "-v", "error", "-i", str(path),
            "-map", "0:v:0", "-frames:v", "1",
            "-pix_fmt", "rgba64le", "-c:v", "rawvideo",
            "-f", "hash", "-hash", "sha256", "-",
        ],
        timeout=300,
    )
    text = (proc.stdout or "").strip()
    match = re.search(r"SHA256=([0-9a-fA-F]+)", text)
    if not match:
        raise VerificationError(f"hash pixel non ottenibile da {path.name}: {text[:200]}")
    return match.group(1).lower()


def ffprobe_json(tools: Tools, path: Path) -> dict:
    if not tools.ffprobe:
        raise VerificationError("FFprobe non disponibile")
    proc = run_tool(
        [
            tools.ffprobe, "-v", "error", "-print_format", "json",
            "-count_packets",
            "-show_format", "-show_streams", "-show_chapters", str(path),
        ],
        timeout=300,
    )
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise VerificationError(f"FFprobe ha restituito JSON non valido: {exc}") from exc


def _fraction(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        return float(Fraction(value))
    except (ValueError, ZeroDivisionError):
        return 0.0


def _rotation(stream: dict) -> int:
    try:
        for item in stream.get("side_data_list", []) or []:
            if "rotation" in item:
                return int(round(float(item["rotation"])))
    except (TypeError, ValueError):
        pass
    try:
        return int(stream.get("tags", {}).get("rotate", 0))
    except (TypeError, ValueError):
        return 0


def _bit_depth(stream: dict) -> int | None:
    raw = stream.get("bits_per_raw_sample")
    if raw not in (None, "", "unknown"):
        try:
            return int(raw)
        except ValueError:
            pass
    pix = str(stream.get("pix_fmt") or "")
    match = re.search(r"(9|10|12|14|16)(?:le|be)?$", pix)
    if match:
        return int(match.group(1))
    if pix:
        return 8
    return None


def _color_fields(stream: dict) -> dict:
    keys = (
        "width", "height", "pix_fmt", "color_range", "color_space",
        "color_transfer", "color_primaries", "sample_aspect_ratio",
        "field_order",
    )
    out = {k: stream.get(k) for k in keys if stream.get(k) not in (None, "", "unknown")}
    # Rotated videos are baked upright during the conversion, so compare the
    # geometry a viewer sees, not the stored frame dimensions.
    rotation = _rotation(stream)
    if rotation % 180 == 90 and out.get("width") and out.get("height"):
        out["width"], out["height"] = out["height"], out["width"]
    out["bit_depth"] = _bit_depth(stream)
    out["fps"] = round(_fraction(stream.get("avg_frame_rate") or stream.get("r_frame_rate")), 3)
    return out


def _tags_lower(tags: dict | None) -> dict[str, str]:
    return {str(k).lower(): v for k, v in (tags or {}).items()}


def photo_ssim(ffmpeg: str, source: Path, decoded: Path) -> float:
    """SSIM between the original and the decoded output; FFmpeg auto-rotates both."""
    proc = run_tool(
        [
            ffmpeg, "-hide_banner", "-nostdin", "-i", str(source),
            "-i", str(decoded),
            "-lavfi",
            "[0:v]format=yuv444p[a];[1:v]format=yuv444p[b];[a][b]ssim",
            "-f", "null", "-",
        ],
        timeout=0,
    )
    match = re.search(r"All:([0-9.]+)", proc.stderr or "")
    if not match:
        raise VerificationError("FFmpeg non ha riportato il valore SSIM")
    return float(match.group(1))


def _stream_tags(stream: dict) -> dict[str, str]:
    tags = _tags_lower(stream.get("tags"))
    keep = ("language", "title", "filename", "mimetype")
    return {
        k: _norm(tags[k]) for k in keep
        if k in tags and str(tags[k]).strip() not in ("", "und")
    }


def _dispositions(stream: dict) -> dict[str, int]:
    disp = stream.get("disposition") or {}
    return {k: int(disp.get(k, 0)) for k in ("default", "forced", "attached_pic")}


def video_snapshot(probe: dict) -> dict:
    streams = []
    for s in probe.get("streams", []):
        entry = {
            "index": s.get("index"),
            "codec_type": s.get("codec_type"),
            "codec_name": s.get("codec_name"),
            "tags": _stream_tags(s),
            "disposition": _dispositions(s),
        }
        if s.get("codec_type") == "video":
            entry["color"] = _color_fields(s)
            entry["packets"] = int(s.get("nb_read_packets") or s.get("nb_frames") or 0)
            entry["hdr"] = [
                item for item in (s.get("side_data_list") or [])
                if any(
                    marker in str(item.get("side_data_type", "")).lower()
                    for marker in (
                        "hdr", "mastering", "content light", "ambient",
                        "dovi", "dolby vision",
                    )
                )
            ]
        elif s.get("codec_type") == "audio":
            entry.update({
                "channels": s.get("channels"),
                "channel_layout": s.get("channel_layout"),
                "sample_rate": s.get("sample_rate"),
                "bit_rate": s.get("bit_rate"),
            })
        streams.append(entry)
    fmt = probe.get("format") or {}
    fmt_tags = _tags_lower(fmt.get("tags"))
    keep_tags = (
        "title", "artist", "album", "album_artist", "comment", "description",
        "synopsis", "copyright", "creation_time", "date", "location", "show",
        "genre", "episode_id",
    )
    chapters = []
    for ch in probe.get("chapters", []) or []:
        chapters.append({
            "start": round(float(ch.get("start_time", 0)), 3),
            "end": round(float(ch.get("end_time", 0)), 3),
            "title": _norm((ch.get("tags") or {}).get("title", "")),
        })
    return {
        "duration": float(fmt.get("duration") or 0),
        "streams": streams,
        "format_tags": {
            k: _norm(fmt_tags[k]) for k in keep_tags
            if k in fmt_tags and str(fmt_tags[k]).strip()
        },
        "chapters": chapters,
    }


def _compare_std_fields(where: str, a: dict, b: dict, ignore: set[str]) -> list[str]:
    problems = []
    for key, value in a.items():
        if key in ignore:
            continue
        other = b.get(key)
        if key == "fps":
            if abs(float(value) - float(other or 0)) > max(0.05, float(value) * 0.01):
                problems.append(f"{where}: fps {value} -> {other}")
        elif key == "hdr":
            if other != value:
                problems.append(f"{where}: metadati HDR modificati/persi")
        elif value != other:
            problems.append(f"{where}: {key} {value!r} -> {other!r}")
    return problems


def _subtitle_text(ffmpeg: str, path: Path, stream_index: int) -> str:
    proc = run_tool(
        [
            ffmpeg, "-hide_banner", "-v", "error", "-i", str(path),
            "-map", f"0:{stream_index}", "-f", "srt", "-",
        ],
        timeout=300,
    )
    lines = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line or line.isdigit() or "-->" in line:
            continue
        line = re.sub(r"<[^>]+>", "", line)
        line = re.sub(r"\s+", " ", line).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def compare_video(
    before_probe: dict,
    after_probe: dict,
    *,
    audio_mode: str,
    ffmpeg: str,
    source_path: Path,
    output_path: Path,
    keep_metadata: bool = True,
) -> str:
    a = video_snapshot(before_probe)
    b = video_snapshot(after_probe)
    problems: list[str] = []

    if len(a["streams"]) != len(b["streams"]):
        problems.append(
            f"numero tracce {len(a['streams'])} -> {len(b['streams'])}"
        )
    for i, (sa, sb) in enumerate(zip(a["streams"], b["streams"])):
        where = f"traccia {i} ({sa.get('codec_type')})"
        if sa.get("codec_type") != sb.get("codec_type"):
            problems.append(f"{where}: tipo modificato")
            continue
        if sa.get("tags") != sb.get("tags"):
            problems.append(f"{where}: lingua/titolo modificati")
        if sa.get("disposition") != sb.get("disposition"):
            problems.append(f"{where}: disposition modificata")
        ctype = sa.get("codec_type")
        if ctype == "video":
            problems.extend(_compare_std_fields(where, sa.get("color", {}), sb.get("color", {}), set()))
            packets_a, packets_b = sa.get("packets") or 0, sb.get("packets") or 0
            if packets_a and packets_b and packets_a != packets_b:
                problems.append(f"{where}: numero frame {packets_a} -> {packets_b}")
            if sa.get("hdr") != sb.get("hdr"):
                problems.append(f"{where}: metadati HDR persi")
        elif ctype == "audio":
            if audio_mode == "copy":
                if sa.get("codec_name") != sb.get("codec_name"):
                    problems.append(f"{where}: codec audio {sa.get('codec_name')} -> {sb.get('codec_name')}")
                if str(sa.get("sample_rate")) != str(sb.get("sample_rate")):
                    problems.append(f"{where}: sample rate modificato")
            elif audio_mode == "opus" and sb.get("codec_name") != "opus":
                problems.append(f"{where}: audio non convertito in Opus ({sb.get('codec_name')})")
            if sa.get("channels") != sb.get("channels"):
                problems.append(f"{where}: canali modificati")
            if sa.get("channel_layout") and sa.get("channel_layout") != sb.get("channel_layout"):
                problems.append(f"{where}: layout canali modificato")
        elif ctype == "subtitle":
            if sa.get("codec_name") != sb.get("codec_name"):
                if not (sa.get("codec_name") == "mov_text" and sb.get("codec_name") in ("subrip", "srt")):
                    problems.append(f"{where}: codec sottotitoli {sa.get('codec_name')} -> {sb.get('codec_name')}")
                elif _subtitle_text(
                    ffmpeg, source_path, int(sa.get("index", i))
                ) != _subtitle_text(
                    ffmpeg, output_path, int(sb.get("index", i))
                ):
                    problems.append(f"{where}: testo sottotitoli diverso")
        elif ctype == "attachment":
            if sa.get("tags") != sb.get("tags"):
                problems.append(f"{where}: allegato modificato")

    dur_a, dur_b = a["duration"], b["duration"]
    if dur_a and abs(dur_a - dur_b) > max(0.5, dur_a * 0.002):
        problems.append(f"durata {dur_a:.3f}s -> {dur_b:.3f}s")

    for key, value in a["format_tags"].items():
        other = b["format_tags"].get(key)
        if not keep_metadata:
            if other is not None:
                problems.append(f"metadato contenitore {key} ancora presente")
        elif key == "creation_time":
            def norm_time(v):
                return re.sub(r"[^0-9]", "", str(v))[:14]
            if norm_time(value) != norm_time(other):
                problems.append(f"metadato contenitore {key} alterato")
        elif value != other:
            problems.append(f"metadato contenitore {key} mancante/alterato")

    if len(a["chapters"]) != len(b["chapters"]):
        problems.append(f"capitoli {len(a['chapters'])} -> {len(b['chapters'])}")
    else:
        for i, (ca, cb) in enumerate(zip(a["chapters"], b["chapters"])):
            if ca["title"] != cb["title"]:
                problems.append(f"capitolo {i}: titolo modificato")
            if abs(ca["start"] - cb["start"]) > 0.5 or abs(ca["end"] - cb["end"]) > 0.5:
                problems.append(f"capitolo {i}: tempi modificati")

    if problems:
        more = "" if len(problems) <= 8 else f" (+{len(problems) - 8} altri)"
        return "; ".join(problems[:8]) + more
    return ""


def deep_decode_video(ffmpeg: str, path: Path) -> None:
    run_tool(
        [
            ffmpeg, "-hide_banner", "-v", "error", "-i", str(path),
            "-map", "0:v:0", "-f", "null", "-",
        ],
        timeout=0,
    )
