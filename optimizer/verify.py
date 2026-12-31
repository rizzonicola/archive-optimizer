"""Metadata extraction and independent verification of conversions.

Verification is fail-closed: malformed tool output, malformed PNG structure
and unverifiable content raise :class:`VerificationError` (or return a
problem string from the ``compare_*`` helpers), which the processor turns
into an unchanged copy.  Nothing here trusts a file name or a README claim;
only decoded pixels, packet content and the metadata actually present are
compared.
"""

from __future__ import annotations

import binascii
import hashlib
import json
import os
import re
import shutil
import unicodedata
import zlib
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

from .tools import Tools
from .util import ToolError, VerificationError, run_tool

# Declared verification timeouts, used when the user did not configure one
# (``cfg.timeout`` > 0 always wins and is propagated to every check).
EXIFTOOL_TIMEOUT = 120
FFPROBE_TIMEOUT = 300
FFMPEG_VERIFY_TIMEOUT = 300

# SSIM floors for lossy JPEG: the global value, every Y/U/V channel and the
# alpha plane are checked separately, so a locally destroyed area or a lost
# alpha channel cannot hide inside a good global average.
SSIM_CHANNEL_MIN = 0.95
SSIM_ALPHA_MIN = 0.999
# Local-damage floor: mean absolute luma difference inside any ~64x64
# block.  Measured: a 100x100 black hole on a 640x480 gradient scores
# ~73 (red-on-black ~41), a q88-class JPEG re-encode scores ~4, identical
# frames ~4 (limited-range offset of the difference plane).  20 separates
# local destruction from lossy noise with a wide margin both ways.
BLOCK_DIFF_MAX = 20.0
BLOCK_DIFF_SIZE = 64

# PNG text chunks: bounded reading and bounded decompression.  Anything
# larger is not verified, it is copied unchanged (fail-closed).
PNG_TEXT_MAX_COMPRESSED = 4 * 1024 * 1024
PNG_TEXT_MAX_DECOMPRESSED = 16 * 1024 * 1024
PNG_SMALL_CHUNK_MAX = 1024 * 1024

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
    "cameraserialnumber": "serialnumber",
    "lensserialnumber": "lensserialnumber",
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
    "xpcomment": "usercomment",
    "title": "title",
    "xptitle": "title",
    "rating": "rating",
    "subject": "subject",
    "keywords": "subject",
}
_NUMERIC_TAGS = {"gpslatitude", "gpslongitude", "gpsaltitude", "orientation", "rating"}
_EXIF_SKIP = {
    "thumbnailimage", "thumbnaillength", "thumbnailoffset", "previewimage",
    "previewlazyload", "exifthumbnail", "jfifversion", "jfifresolutionunits",
    "makernoteunknown", "unknown", "warning", "thumbnailresolutionunit",
    "thumbnailxresolution", "thumbnaityresolution", "thumbnailorientation",
    "photoshopthumbnail", "previewimagestart", "previewimagelength",
}
# Thumbnail/preview tags are excluded from the EXIF value comparison (the
# binary payload is not comparable as text) but they ARE embedded content:
# strip must remove them and strict must notice if they vanish, so they
# stay in ``embedded_all`` with a presence marker instead of the payload.
_THUMBNAIL_TAGS = {
    "thumbnailimage", "previewimage", "exifthumbnail", "photoshopthumbnail",
    "previewlazyload",
}
# Technical EXIF fields a container rewrite may legitimately add, drop or
# canonicalise.  Everything else in strict mode must match exactly, in both
# directions.  This list is deliberately small and explicit.
_EXIF_TECHNICAL = {
    "exifversion", "flashpixversion", "componentsconfiguration", "colorspace",
    "resolutionunit", "xresolution", "yresolution", "ycbcrpositioning",
    "gpsversionid", "interoperabilityindex", "interoperabilityversion",
    "pixelxdimension", "pixelydimension", "relatedimagewidth",
    "relatedimageheight", "ycbcrsubsampling", "encodingprocess",
    "bitspercomponent", "compression", "photometricinterpretation",
    "samplesperpixel", "planarconfiguration", "imagewidth", "imagelength",
    "stripbytecounts", "stripoffsets", "rowsperstrip",
}
_TECHNICAL_GROUPS = {
    "FILE", "SYSTEM", "COMPOSITE", "EXIFTOOL", "JPEG2000", "JFIF", "APP14",
    "ICC-HEADER", "ICC_PROFILE", "ICC-PROFILE", "PNG-PHYS", "PNG-CICP",
    "PNG-ICCP", "PNG-GAMA", "PNG-CHRM", "PNG-SRGB",
}
_PNG_TECHNICAL_NAMES = {
    "bitdepth", "colortype", "compression", "filter", "interlace",
    "imagewidth", "imageheight", "imagelength", "profilename",
    "exif_profile", "gamma", "whitepointx", "whitepointy", "redx", "redy",
    "greenx", "greeny", "bluex", "bluey", "renderingintent",
    "backgroundcolor", "transparentcolor", "palette", "histogram",
    "significantbits", "pixelunits", "pixelsperunitx", "pixelsperunity",
    "colorprimaries", "transfercharacteristics", "matrixcoefficients",
    "videofullrangeflag", "modificationtime", "createtime",
}
_VENDOR_GROUPS = {
    "CANON", "NIKON", "SONY", "PANASONIC", "OLYMPUS", "FUJIFILM", "PENTAX",
    "RICOH", "APPLE", "SAMSUNG", "GOOGLE", "LEICA", "SIGMA", "KODAK",
    "MINOLTA", "CASIO", "GOPRO", "DJI", "HUAWEI", "XIAOMI",
}


def _timeout(value: float | int | None, default: int) -> float:
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        return float(default)
    return number if number > 0 else float(default)


def _tool_path(path: Path) -> str:
    """A path argument that can never be read as a tool option."""
    text = str(path)
    if os.path.isabs(text) or text.startswith(("./", "../")):
        return text
    return "./" + text


def _norm(value) -> str:
    if isinstance(value, (list, tuple)):
        return "; ".join(_norm(v) for v in value)
    if isinstance(value, bytes):
        return value.hex()
    s = unicodedata.normalize("NFC", str(value)).strip()
    return re.sub(r"\s+", " ", s)


def _exact(value) -> str:
    """Normalise a metadata value without collapsing meaningful spaces."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, (list, tuple)):
        return json.dumps([_exact(v) for v in value], ensure_ascii=False)
    if isinstance(value, dict):
        return json.dumps(
            {str(k): _exact(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))},
            ensure_ascii=False, sort_keys=True,
        )
    return unicodedata.normalize("NFC", str(value)).strip()


@dataclass
class PhotoMeta:
    canonical: dict[str, set[str]] = field(default_factory=dict)
    # ``group:name`` keys (group lower-cased): IFD0:Make and ExifIFD:Make
    # can no longer overwrite each other in one dict.
    exif_all: dict[str, str] = field(default_factory=dict)
    # Every embedded tag outside the technical allowlist, ``group:name``.
    embedded_all: dict[str, str] = field(default_factory=dict)
    xmp_tags: dict[str, str] = field(default_factory=dict)
    icc_sha256: str = ""
    # True when the ICC profile describes sRGB: cjxl encodes that as the
    # JXL colour encoding itself and drops the ICC blob, so exact-hash
    # comparison would reject every sRGB PNG (CI runs #6-#11).
    icc_is_srgb: bool = False
    xmp_present: bool = False
    xmp_sha256: str = ""
    tags_seen: int = 0
    width: int | None = None
    height: int | None = None
    file_type: str = ""
    # Secondary image content (gain map, depth, motion photo, MPF, ...).
    secondary_content: tuple[str, ...] = ()
    # EXIF ColorSpace values seen (1 = sRGB; anything else needs an ICC
    # profile to be rendered as declared).
    color_space_values: tuple[str, ...] = ()


# --------------------------------------------------------------------------
# PNG structure
# --------------------------------------------------------------------------

@dataclass
class PngInfo:
    text_chunks: list[tuple[str, str, str]] = field(default_factory=list)
    color_chunks: set[str] = field(default_factory=set)
    color_type: int | None = None
    bit_depth: int | None = None
    animated: bool = False
    phys: tuple[int, int, int] | None = None
    cicp: tuple[int, int, int, int] | None = None
    # Every chunk type seen, in order, and the ones outside the allowlist
    # below (auxiliary/private chunks JPEG XL cannot be proven to keep).
    chunks: list[str] = field(default_factory=list)
    unhandled_chunks: list[str] = field(default_factory=list)


# PNG chunks whose content is either the pixels themselves, verified
# separately (text/EXIF/XMP/ICC), or a colour declaration handled by
# png_color_problem.  Everything else (bKGD, sBIT, hIST, sPLT, private
# chunks, ...) would be silently dropped by a JXL conversion: copy.
_PNG_HANDLED_CHUNKS = {
    b"IHDR", b"IDAT", b"IEND", b"PLTE", b"tRNS", b"iCCP", b"eXIf",
    b"tEXt", b"zTXt", b"iTXt", b"gAMA", b"cHRM", b"sRGB", b"cICP",
    b"pHYs", b"acTL", b"fcTL", b"fdAT",
    # tIME is the PNG modification time: canonical ModifyDate in keep
    # mode (compared), intentionally dropped in strip mode.
    b"tIME",
}


def _png_decompress(data: bytes, what: str) -> bytes:
    obj = zlib.decompressobj()
    try:
        out = obj.decompress(data, PNG_TEXT_MAX_DECOMPRESSED + 1)
    except zlib.error as exc:
        raise VerificationError(f"chunk PNG {what} non decomprimibile: {exc}") from exc
    if len(out) > PNG_TEXT_MAX_DECOMPRESSED or obj.unconsumed_tail:
        raise VerificationError(
            f"chunk PNG {what} oltre il limite di decompressione "
            f"({PNG_TEXT_MAX_DECOMPRESSED} byte): copia invariata"
        )
    if not obj.eof or obj.unused_data:
        raise VerificationError(f"chunk PNG {what} con dati compressi malformati")
    return out


def _png_text_entry(ctype: bytes, data: bytes) -> tuple[str, str, str]:
    if ctype == b"tEXt":
        key, sep, value = data.partition(b"\0")
        if not sep or not key:
            raise VerificationError("chunk PNG tEXt malformato")
        return key.decode("latin-1"), "", value.decode("latin-1")
    if ctype == b"zTXt":
        key, sep, rest = data.partition(b"\0")
        if not sep or not key or len(rest) < 2 or rest[0] != 0:
            raise VerificationError("chunk PNG zTXt malformato")
        return key.decode("latin-1"), "", _png_decompress(rest[1:], "zTXt").decode("latin-1")
    # iTXt
    key, sep, rest = data.partition(b"\0")
    if not sep or not key or len(rest) < 3:
        raise VerificationError("chunk PNG iTXt malformato")
    compressed, method = rest[0], rest[1]
    if compressed not in (0, 1) or method != 0:
        raise VerificationError("chunk PNG iTXt con compressione non valida")
    language, sep, rest = rest[2:].partition(b"\0")
    if not sep:
        raise VerificationError("chunk PNG iTXt malformato")
    _translated, sep, text = rest.partition(b"\0")
    if not sep:
        raise VerificationError("chunk PNG iTXt malformato")
    if compressed:
        text = _png_decompress(text, "iTXt")
    try:
        return key.decode("latin-1"), language.decode("latin-1"), text.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise VerificationError(f"chunk PNG iTXt non UTF-8: {exc}") from exc


def png_inspect(path: Path) -> PngInfo:
    """Stream a PNG's chunk structure, validating lengths and CRCs.

    Non-text chunks are skipped with ``seek`` (never loaded), text chunks
    are size- and decompression-capped, duplicates are kept as a list and
    any structural problem raises instead of returning an empty result.
    """
    info = PngInfo()
    try:
        file_size = path.stat().st_size
        with open(path, "rb") as f:
            if f.read(8) != b"\x89PNG\r\n\x1a\n":
                raise VerificationError("firma PNG assente: contenuto non PNG")
            seen_singletons: set[bytes] = set()
            seen_idat = False
            first = True
            while True:
                header = f.read(8)
                if len(header) == 0:
                    raise VerificationError("PNG senza chunk IEND")
                if len(header) < 8:
                    raise VerificationError("PNG troncato in un header di chunk")
                length = int.from_bytes(header[:4], "big")
                ctype = header[4:8]
                if length > (1 << 31) - 1 or not all(
                    65 <= b <= 90 or 97 <= b <= 122 for b in ctype
                ):
                    raise VerificationError(f"chunk PNG non valido: {ctype!r}/{length}")
                pos = f.tell()
                if pos + length + 4 > file_size:
                    raise VerificationError(
                        f"chunk PNG {ctype.decode('latin-1')} oltre la fine del file"
                    )
                if first and ctype != b"IHDR":
                    raise VerificationError("PNG senza IHDR iniziale")
                first = False
                info.chunks.append(ctype.decode("latin-1"))
                if ctype not in _PNG_HANDLED_CHUNKS:
                    info.unhandled_chunks.append(ctype.decode("latin-1"))
                if ctype in (b"IHDR", b"PLTE", b"gAMA", b"cHRM", b"sRGB",
                             b"iCCP", b"sBIT", b"bKGD", b"hIST", b"tRNS",
                             b"pHYs", b"cICP", b"acTL"):
                    if ctype in seen_singletons:
                        raise VerificationError(
                            f"chunk PNG duplicato: {ctype.decode('latin-1')}"
                        )
                    seen_singletons.add(ctype)
                is_text = ctype in (b"tEXt", b"zTXt", b"iTXt")
                read_data = is_text or (
                    ctype != b"IDAT" and length <= PNG_SMALL_CHUNK_MAX
                )
                if is_text and length > PNG_TEXT_MAX_COMPRESSED:
                    raise VerificationError(
                        "chunk di testo PNG oltre il limite di lettura "
                        f"({PNG_TEXT_MAX_COMPRESSED} byte): copia invariata"
                    )
                if read_data:
                    data = f.read(length)
                    crc_raw = f.read(4)
                    if len(data) != length or len(crc_raw) != 4:
                        raise VerificationError("PNG troncato in un chunk")
                    if binascii.crc32(ctype + data) & 0xFFFFFFFF != int.from_bytes(crc_raw, "big"):
                        raise VerificationError(
                            f"CRC PNG errato nel chunk {ctype.decode('latin-1')}"
                        )
                else:
                    data = b""
                    f.seek(length + 4, os.SEEK_CUR)
                if ctype == b"IHDR":
                    if length != 13:
                        raise VerificationError("IHDR PNG malformato")
                    width = int.from_bytes(data[0:4], "big")
                    height = int.from_bytes(data[4:8], "big")
                    if width == 0 or height == 0:
                        raise VerificationError("dimensioni PNG nulle")
                    info.bit_depth = data[8]
                    info.color_type = data[9]
                    if info.color_type not in (0, 2, 3, 4, 6):
                        raise VerificationError("color type PNG non valido")
                elif ctype == b"acTL":
                    if seen_idat:
                        raise VerificationError("acTL PNG dopo IDAT")
                    info.animated = True
                elif ctype == b"IDAT":
                    seen_idat = True
                elif is_text:
                    info.text_chunks.append(_png_text_entry(ctype, data))
                elif ctype in (b"gAMA", b"cHRM", b"sRGB", b"tRNS", b"PLTE", b"cICP"):
                    info.color_chunks.add(ctype.decode("latin-1"))
                    if ctype == b"cICP" and length == 4:
                        info.cicp = (data[0], data[1], data[2], data[3])
                elif ctype == b"pHYs":
                    if length != 9:
                        raise VerificationError("pHYs PNG malformato")
                    info.phys = (
                        int.from_bytes(data[0:4], "big"),
                        int.from_bytes(data[4:8], "big"),
                        data[8],
                    )
                    info.color_chunks.add("pHYs")
                elif ctype == b"IEND":
                    if length != 0:
                        raise VerificationError("IEND PNG malformato")
                    if not seen_idat:
                        raise VerificationError("PNG senza IDAT")
                    if f.tell() != file_size:
                        raise VerificationError(
                            "dati extra dopo IEND PNG: contenuto secondario "
                            "non verificabile, copia invariata"
                        )
                    return info
    except VerificationError:
        raise
    except OSError as exc:
        raise VerificationError(f"PNG non leggibile: {exc}") from exc


def png_text_chunk_list(path: Path) -> list[tuple[str, str, str]]:
    return png_inspect(path).text_chunks


def png_text_chunks(path: Path) -> dict[str, str]:
    """Textual PNG chunks; JPEG XL has no place to store them unchanged."""
    try:
        entries = png_text_chunk_list(path)
    except VerificationError:
        return {"__metadati_png_illeggibili__": "1"}
    out: dict[str, str] = {}
    for key, _language, value in entries:
        if key != "XML:com.adobe.xmp":  # XMP is preserved and verified separately
            out[key] = value
    return out


def unhandled_png_text_chunks(path: Path) -> dict[str, str]:
    """Text chunks with no verified EXIF/XMP counterpart in JPEG XL.

    Duplicates are unhandled even for canonical keys: one of the copies
    would silently disappear in the conversion.
    """
    try:
        entries = png_text_chunk_list(path)
    except VerificationError as exc:
        return {"__metadati_png_illeggibili__": str(exc)}
    return unhandled_png_entries(entries)


def unhandled_png_entries(entries: list[tuple[str, str, str]]) -> dict[str, str]:
    counts: dict[tuple[str, str], int] = {}
    for key, language, _value in entries:
        counts[(key.lower(), language.lower())] = counts.get((key.lower(), language.lower()), 0) + 1
    out: dict[str, str] = {}
    for key, language, value in entries:
        duplicate = counts[(key.lower(), language.lower())] > 1
        canonical = re.sub(r"[^a-z0-9]", "", key.lower()) in _CANON
        if key == "XML:com.adobe.xmp" and not duplicate:
            continue
        if duplicate or not canonical:
            label = key if not language else f"{key}[{language}]"
            out[label] = value if label not in out else out[label] + "\n---\n" + value
    return out


def png_color_problem(path: Path, *, has_icc: bool,
                      info: PngInfo | None = None) -> str:
    """Colour-declaring PNG chunks that JXL cannot be proven to preserve.

    With an ICC profile the profile governs rendering and the conversion is
    verified against it.  Without one, gamma/chromaticity/sRGB intent,
    transparency colour, palette/grey colour types and a meaningful pHYs
    density would be reinterpreted silently: copy unchanged instead.
    A pHYs of 1x1 with unknown unit (what FFmpeg writes) declares nothing
    and is ignored, as is a suggested PLTE in a truecolour image.
    """
    if info is None:
        info = png_inspect(path)
    # Auxiliary/private chunks are lost regardless of any ICC profile, and
    # so is a meaningful pHYs density (print size is not colour).
    problems = [
        f"chunk {chunk}" for chunk in dict.fromkeys(info.unhandled_chunks)
    ]
    if "pHYs" in info.color_chunks:
        x, y, unit = info.phys or (0, 0, 0)
        if unit == 1 and (x, y) != (0, 0):
            problems.append("pHYs (densità)")
    if not has_icc:
        for chunk in sorted(info.color_chunks):
            if chunk == "pHYs":
                continue  # handled above, with or without ICC
            if chunk == "cICP":
                if info.cicp != (1, 13, 0, 1):  # not plain sRGB
                    problems.append("cICP")
            elif chunk == "PLTE":
                if info.color_type == 3:
                    problems.append("PLTE (palette)")
            else:
                problems.append(chunk)
        if info.color_type in (0, 4):
            problems.append("color type grey/grey+alpha")
        if info.color_type == 3 and "PLTE (palette)" not in problems:
            problems.append("color type palette")
    if problems:
        return (
            "PNG con contenuto non conservabile in JPEG XL "
            f"({', '.join(problems)}): copia invariata"
        )
    return ""


# --------------------------------------------------------------------------
# Photo metadata
# --------------------------------------------------------------------------

def _is_embedded(group: str, name: str) -> bool:
    upper = group.upper()
    short = name.strip().lower()
    if upper == "FILE":
        return short == "comment"
    if upper in _TECHNICAL_GROUPS:
        return False
    if upper == "PNG":
        return short not in _PNG_TECHNICAL_NAMES
    if upper.startswith(("EXIF", "XMP", "IPTC", "PHOTOSHOP", "MAKERNOTES", "MPF")):
        return True
    if upper in {"IFD0", "IFD1", "EXIFIFD", "GPS", "INTEROPIFD", "SUBIFD"}:
        return True
    if upper in _VENDOR_GROUPS:
        return True
    # Unknown group: fail closed.  In strip mode an unrecognised embedded
    # box (JUMBF and friends) must not pass as "clean".
    return True


def _is_exif_group(group: str) -> bool:
    upper = group.upper()
    return (
        upper.startswith("EXIF")
        or upper in {"IFD0", "IFD1", "EXIFIFD", "GPS", "INTEROPIFD",
                     "SUBIFD", "MAKERNOTES"}
        or upper in _VENDOR_GROUPS
    )


def _secondary_signals(items: list[tuple[str, str, object]]) -> tuple[str, ...]:
    """Secondary-image signals, group-aware.

    ExifTool exposes the namespace in the group (``XMP-GDepth``,
    ``XMP-Container``, ``XMP-HDRGM``) and plain names inside it
    (``Format``/``Near``/``Far``, ``DirectorySemantic``), so matching only
    the tag name misses exactly the real-world spellings.
    """
    signals: set[str] = set()
    mpf_tags: list[tuple[str, object]] = []
    for group, name, value in items:
        g = group.upper()
        g_flat = re.sub(r"[^A-Z0-9]", "", g)
        n = name.strip().lower().replace("_", "").replace("-", "")
        v = _exact(value).lower()
        if g == "MPF" or n.startswith("mpimage") or n == "numberofimages":
            mpf_tags.append((n, value))
        if (
            "HDRGAINMAP" in g_flat or "HDRGM" in g_flat
            or "hdrgainmap" in n or "gainmap" in n
        ):
            signals.add("gain map HDR")
        if (
            "GDEPTH" in g_flat or "gdepth" in n or "depthmap" in n
            or n.startswith("depthformat") or n == "depthimage"
        ):
            signals.add("depth map")
        if n in ("motionphoto", "microvideo"):
            if v not in ("", "0", "false", "no"):
                signals.add("motion photo / video incorporato")
        elif n in ("microvideooffset", "motionphotooffset"):
            # An offset to an embedded video, when actually present.
            # (MotionPhoto=0 plus a presentation timestamp is not one.)
            if v not in ("", "0", "false", "no"):
                signals.add("motion photo / video incorporato")
        if "CONTAINER" in g_flat or "container" in n:
            # DirectorySemantic lists every item in the container; anything
            # beyond the primary image is secondary content.
            semantics = {
                part.strip().replace(" ", "").replace("-", "")
                for part in re.split(r"[,;]", v)
            } if "semantic" in n else set()
            if semantics - {"", "primary"}:
                signals.add("contenuto secondario nel Container XMP")
            elif any(
                marker in v for marker in ("secondary", "gainmap", "gain map",
                                           "depth", "motion", "video")
            ):
                signals.add("contenuto secondario nel Container XMP")
    if mpf_tags:
        counts = [value for name, value in mpf_tags if name == "numberofimages"]
        try:
            multiple = any(int(float(str(c))) > 1 for c in counts)
        except (TypeError, ValueError):
            multiple = True
        # An MPF block without an explicit single-image count is treated as
        # secondary content: prudence beats a lost gain map.
        if multiple or not counts:
            signals.add("immagine secondaria MPF")
    return tuple(sorted(signals))


def _secondary_signals_from_xmp(xmp: bytes) -> tuple[str, ...]:
    """Secondary-content markers in the raw XMP packet.

    Needed because ExifTool's JSON output drops repeated Container
    directory items: a Primary+GainMap directory surfaces as just
    "Primary" there, while the packet itself declares both.
    """
    if not xmp:
        return ()
    text = xmp.decode("utf-8", errors="ignore")
    signals: set[str] = set()
    semantics = {
        match.group(1).lower()
        for match in re.finditer(
            r"Semantic\s*(?:>|=|:)\s*\"?([A-Za-z]+)", text,
        )
    }
    if semantics - {"primary"}:
        signals.add("contenuto secondario nel Container XMP")
    if re.search(r"(?:GDepth|DepthMap)\s*[:>]", text):
        signals.add("depth map")
    if re.search(r"(?:hdrgm|HDRGainMap|GainMapMax)\s*[:>]", text):
        signals.add("gain map HDR")
    if re.search(r"MotionPhoto\s*(?:>|=|:)\s*\"?(?:1|true)", text, re.I):
        signals.add("motion photo / video incorporato")
    return tuple(sorted(signals))


def _exiftool(tools: Tools, args: list[str], path: Path, *,
              binary: bool = False, timeout: float | int = 0):
    if not tools.exiftool:
        raise VerificationError("ExifTool non disponibile")
    return run_tool(
        [tools.exiftool, *args, _tool_path(path)],
        timeout=_timeout(timeout, EXIFTOOL_TIMEOUT), text=not binary,
    )


def read_photo_meta(tools: Tools, path: Path, *, timeout: float | int = 0) -> PhotoMeta:
    proc = _exiftool(tools, ["-j", "-G1", "-a", "-s", "-n"], path, timeout=timeout)
    try:
        doc = json.loads(proc.stdout)
    except (json.JSONDecodeError, TypeError) as exc:
        raise VerificationError(f"ExifTool ha restituito JSON non valido: {exc}") from exc
    if not isinstance(doc, list) or len(doc) != 1 or not isinstance(doc[0], dict):
        raise VerificationError("ExifTool ha restituito metadati malformati")
    data = doc[0]
    meta = PhotoMeta(tags_seen=len(data))
    items: list[tuple[str, str, object]] = []
    for key, value in data.items():
        if not isinstance(key, str):
            raise VerificationError("ExifTool ha restituito chiavi malformate")
        if key in ("SourceFile", "ExifToolVersion"):
            continue
        if not isinstance(value, (str, int, float, bool, list, dict, type(None))):
            raise VerificationError(f"valore ExifTool malformato per {key}")
        group, sep, name = key.partition(":")
        if not sep or not group or not name:
            continue
        if group == "ExifTool" and name.strip().lower() == "warning":
            raise VerificationError(
                f"ExifTool segnala metadati danneggiati ({_exact(value)[:120]}): "
                "copia invariata"
            )
        items.append((group, name, value))
        short = name.strip().lower()
        if short == "profiledescription" and group.lower().startswith("icc"):
            desc = _exact(value).lower()
            if desc in ("srgb", "srgb iec61966-2.1") or "srg_per_srg" in desc:
                meta.icc_is_srgb = True
        if group == "File" and short == "filetype":
            meta.file_type = _exact(value)
        if group == "File" and short in ("imagewidth", "imageheight"):
            try:
                number = int(float(str(value)))
            except (TypeError, ValueError) as exc:
                raise VerificationError("dimensioni ExifTool malformate") from exc
            if number <= 0:
                raise VerificationError("dimensioni ExifTool non valide")
            if short == "imagewidth":
                meta.width = number
            else:
                meta.height = number
        if value in (None, ""):
            continue
        canon = _CANON.get(short)
        # File:Comment (JPEG COM) is embedded and strip-checked, but it is
        # not a canonical field: at q100 the byte-identical reconstruction
        # is its proof, elsewhere the processor checks the transplant map.
        if canon and group != "File" and _is_embedded(group, name):
            meta.canonical.setdefault(canon, set()).add(_exact(value))
        if short == "colorspace" and _is_exif_group(group):
            meta.color_space_values += (_exact(value),)
        if short in _THUMBNAIL_TAGS:
            # Presence marker only: strip must remove it, strict must
            # notice its loss, but the binary payload is not compared.
            if _is_embedded(group, name):
                meta.embedded_all[f"{group.lower()}:{short}"] = "<presente>"
            continue
        if short in _EXIF_SKIP:
            continue
        qualified = f"{group.lower()}:{short}"
        if _is_embedded(group, name):
            # Duplicate keys from -a: keep every value, joined deterministically.
            previous = meta.embedded_all.get(qualified)
            meta.embedded_all[qualified] = (
                _exact(value) if previous is None
                else previous + "\n---\n" + _exact(value)
            )
        if _is_exif_group(group):
            previous = meta.exif_all.get(qualified)
            meta.exif_all[qualified] = (
                _exact(value) if previous is None
                else previous + "\n---\n" + _exact(value)
            )
        if group.upper().startswith("XMP") and qualified != "xmp-x:xmptoolkit":
            previous = meta.xmp_tags.get(qualified)
            meta.xmp_tags[qualified] = (
                _exact(value) if previous is None
                else previous + "\n---\n" + _exact(value)
            )
    meta.secondary_content = _secondary_signals(items)
    icc = _exiftool(tools, ["-b", "-icc_profile"], path, binary=True, timeout=timeout).stdout or b""
    if not isinstance(icc, (bytes, bytearray)):
        raise VerificationError("profilo ICC malformato da ExifTool")
    if icc:
        meta.icc_sha256 = hashlib.sha256(bytes(icc)).hexdigest()
    xmp = _exiftool(tools, ["-b", "-xmp"], path, binary=True, timeout=timeout).stdout or b""
    if not isinstance(xmp, (bytes, bytearray)):
        raise VerificationError("pacchetto XMP malformato da ExifTool")
    meta.xmp_present = bool(xmp)
    if xmp:
        meta.secondary_content = tuple(sorted(
            set(meta.secondary_content)
            | set(_secondary_signals_from_xmp(bytes(xmp)))
        ))
    if meta.xmp_tags:
        # Hash of the normalised XMP content (every parsed property, group
        # qualified): packet formatting and padding do not matter, content
        # does.  The toolkit stamp is the only excluded property.
        payload = json.dumps(meta.xmp_tags, sort_keys=True, ensure_ascii=False)
        meta.xmp_sha256 = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    elif xmp:
        # A packet ExifTool cannot parse into properties: only its exact
        # bytes can be verified, so a rewrite fails closed to a copy.
        meta.xmp_sha256 = hashlib.sha256(bytes(xmp).strip()).hexdigest()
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


def _short_key(qualified: str) -> str:
    return qualified.rsplit(":", 1)[-1]


def compare_photo_meta(
    before: PhotoMeta,
    after: PhotoMeta,
    *,
    strict: bool = False,
    comment_in_reconstruction: bool = False,
) -> str:
    """Return '' when the metadata survived, else a reason.

    Non-strict compares the canonical fields.  Strict additionally compares
    the whole EXIF set (group-qualified, both directions, minus the declared
    technical allowlist), the normalised XMP content hash and every
    IPTC/Photoshop tag.
    """
    problems: list[str] = []
    for canon, values in sorted(before.canonical.items()):
        got = after.canonical.get(canon, set())
        for value in sorted(values):
            if not any(_value_equal(canon, value, other) for other in got):
                problems.append(f"{canon}={value!r} mancante o alterato")
    # The ICC profile identity itself, in keep and strip alike: a profile
    # that changed or vanished changes how every pixel renders.  Sole
    # exception: an sRGB profile, which cjxl folds into the JXL colour
    # encoding and drops as a blob; sRGB in, sRGB (or no blob) out is
    # preservation, anything else still fails closed.
    srgb_equivalent = before.icc_is_srgb and (
        not after.icc_sha256 or after.icc_is_srgb
    )
    if before.icc_sha256 != after.icc_sha256 and not srgb_equivalent:
        problems.append("profilo ICC mancante, aggiunto o alterato")
    if strict:
        if before.xmp_present != after.xmp_present:
            problems.append("pacchetto XMP mancante o aggiunto")
        elif before.xmp_sha256 != after.xmp_sha256:
            problems.append("contenuto XMP alterato")
        for label, a_map, b_map in (
            ("EXIF", before.exif_all, after.exif_all),
        ):
            for key in sorted(set(a_map) | set(b_map)):
                if _short_key(key) in _EXIF_TECHNICAL:
                    continue
                # Declared COM -> UserComment mapping (see below).
                if (
                    key not in a_map
                    and _short_key(key) == "usercomment"
                    and before.embedded_all.get("file:comment") is not None
                    and b_map[key] == before.embedded_all["file:comment"]
                ):
                    continue
                if key not in b_map:
                    problems.append(f"campo {label} {key} mancante")
                elif key not in a_map:
                    problems.append(f"campo {label} {key} aggiunto")
                elif a_map[key] != b_map[key]:
                    problems.append(f"campo {label} {key} alterato")
        # Every other embedded group, symmetrically, minus the declared
        # technical allowlist.  XMP is covered by its content hash above;
        # PNG text chunks are covered by the canonical fields plus the
        # unhandled-chunk pre-check (their qualified names legitimately
        # change container).  Unknown groups (JUMBF and friends) and
        # thumbnail/preview presence are compared here.
        def _strict_embedded(meta: PhotoMeta) -> dict[str, str]:
            out = {}
            for key, value in meta.embedded_all.items():
                group = key.split(":", 1)[0]
                if group.startswith(("xmp", "png")) or group == "file":
                    continue
                if srgb_equivalent and group.startswith("icc"):
                    continue
                if _short_key(key) in _EXIF_TECHNICAL:
                    continue
                if key == "xmp-x:xmptoolkit":
                    continue
                out[key] = value
            return out

        a_map, b_map = _strict_embedded(before), _strict_embedded(after)
        # Declared mapping: a JPEG COM comment (File:Comment) is preserved
        # as EXIF:UserComment by the transplant.  That exact move, with
        # the same value, is preservation, not an added/lost field.
        comment = before.embedded_all.get("file:comment")
        if comment is not None:
            mapped = [
                key for key, value in b_map.items()
                if _short_key(key) == "usercomment" and value == comment
                and a_map.get(key) != value
            ]
            for key in mapped:
                del b_map[key]
            if (
                not mapped
                and not comment_in_reconstruction
                and after.embedded_all.get("file:comment") != comment
            ):
                # At q100 the COM segment lives in the byte-identical JPEG
                # reconstruction data, not in the JXL metadata boxes; the
                # caller proves it by the reconstruction hash instead.
                problems.append("commento JPEG (File:Comment) mancante o alterato")
        for key in sorted(set(a_map) | set(b_map)):
            # EXIF keys were already compared above with their own label.
            if key in before.exif_all or key in after.exif_all:
                continue
            if a_map.get(key) != b_map.get(key):
                problems.append(
                    f"campo embedded {key} mancante, aggiunto o alterato"
                )
    if problems:
        more = "" if len(problems) <= 8 else f" (+{len(problems) - 8} altri)"
        return "; ".join(problems[:8]) + more
    return ""


def photo_strip_problem(meta: PhotoMeta) -> str:
    """Any embedded tag left after stripping, outside orientation/ICC.

    ICC groups are technical (the profile lives in the codestream and is
    preserved on purpose); orientation is the one embedded tag kept.
    Everything else embedded — canonical or not, known group or not — is a
    privacy failure.
    """
    left = sorted(
        key for key in meta.embedded_all
        if _short_key(key) != "orientation"
    )
    if meta.xmp_present:
        left.append("pacchetto XMP")
    if left:
        more = "" if len(left) <= 8 else f" (+{len(left) - 8} altri)"
        return "metadati embedded ancora presenti: " + ", ".join(left[:8]) + more
    return ""


# --------------------------------------------------------------------------
# Pixel / quality verification
# --------------------------------------------------------------------------

def raw_frame_hash(tools: Tools, ffmpeg: str, path: Path,
                   *, timeout: float | int = 0) -> str:
    """Hash decoded RGBA pixels, streaming through FFmpeg (no full frame in RAM)."""
    proc = run_tool(
        [
            ffmpeg, "-hide_banner", "-v", "error", "-nostdin", "-xerror",
            "-protocol_whitelist", "file", "-i", _tool_path(path),
            "-map", "0:v:0", "-frames:v", "1",
            "-pix_fmt", "rgba64le", "-c:v", "rawvideo",
            "-f", "hash", "-hash", "sha256", "-",
        ],
        timeout=_timeout(timeout, FFMPEG_VERIFY_TIMEOUT),
    )
    text = (proc.stdout or "").strip()
    match = re.search(r"SHA256=([0-9a-fA-F]+)", text)
    if not match:
        raise VerificationError(f"hash pixel non ottenibile da {path.name}: {text[:200]}")
    return match.group(1).lower()


def _ffprobe_for(ffmpeg: str) -> str:
    if "/" in ffmpeg:
        sibling = str(Path(ffmpeg).with_name("ffprobe"))
        if os.path.exists(sibling):
            return sibling
    return shutil.which("ffprobe") or "ffprobe"


def _probe_dimensions(ffmpeg: str, path: Path, timeout: float) -> tuple[int, int]:
    proc = run_tool(
        [
            _ffprobe_for(ffmpeg), "-v", "error", "-protocol_whitelist", "file",
            "-select_streams", "v:0", "-show_streams",
            "-print_format", "json", _tool_path(path),
        ],
        timeout=timeout,
    )
    try:
        doc = json.loads(proc.stdout)
        stream = doc["streams"][0]
        width, height = int(stream["width"]), int(stream["height"])
    except (json.JSONDecodeError, TypeError, KeyError, IndexError, ValueError) as exc:
        raise VerificationError(f"dimensioni non verificabili per {path.name}") from exc
    if width <= 0 or height <= 0:
        raise VerificationError(f"dimensioni non valide per {path.name}")
    rotation = _rotation(stream) if isinstance(stream, dict) else 0
    if rotation % 180 == 90:
        width, height = height, width
    return width, height


def _ssim_run(ffmpeg: str, source: Path, decoded: Path, lavfi: str,
              timeout: float) -> dict[str, float]:
    proc = run_tool(
        [
            ffmpeg, "-hide_banner", "-nostdin", "-v", "info", "-xerror",
            "-protocol_whitelist", "file", "-i", _tool_path(source),
            "-protocol_whitelist", "file", "-i", _tool_path(decoded),
            "-lavfi", lavfi, "-frames:v", "1", "-f", "null", "-",
        ],
        timeout=timeout,
    )
    lines = [line for line in (proc.stderr or "").splitlines() if "SSIM" in line]
    if not lines:
        raise VerificationError("FFmpeg non ha riportato il valore SSIM")
    values: dict[str, float] = {}
    for name, raw in re.findall(r"([A-Za-z]+):(-?[0-9.]+)", lines[-1].split("SSIM", 1)[-1]):
        try:
            values[name] = float(raw)
        except ValueError:
            continue
    if "All" not in values or not all(-1.0 <= v <= 1.0 for v in values.values()):
        raise VerificationError(f"valori SSIM malformati: {lines[-1][:200]}")
    return values


def _block_diff_run(ffmpeg: str, source: Path, decoded: Path,
                    size: tuple[int, int], timeout: float) -> float:
    """Worst mean absolute luma difference inside any ~64x64 block.

    Global/channel SSIM can hide a locally destroyed area (a 100x100 black
    hole on 640x480 still scores SSIM 0.983); the block mean cannot.
    """
    blocks_x = max(1, -(-size[0] // BLOCK_DIFF_SIZE))
    blocks_y = max(1, -(-size[1] // BLOCK_DIFF_SIZE))
    lavfi = (
        "[0:v]format=rgb24[a];[1:v]format=rgb24[b];"
        "[a][b]blend=all_mode=difference,format=yuv444p,extractplanes=y,"
        f"scale={blocks_x}:{blocks_y}:flags=area:in_range=pc:out_range=pc,"
        "signalstats,metadata=print:key=lavfi.signalstats.YMAX"
    )
    proc = run_tool(
        [
            ffmpeg, "-hide_banner", "-nostdin", "-v", "info", "-xerror",
            "-protocol_whitelist", "file", "-i", _tool_path(source),
            "-protocol_whitelist", "file", "-i", _tool_path(decoded),
            "-lavfi", lavfi, "-frames:v", "1", "-f", "null", "-",
        ],
        timeout=timeout,
    )
    match = re.search(
        r"lavfi\.signalstats\.YMAX=([0-9.]+)", proc.stderr or "",
    )
    if not match:
        raise VerificationError("FFmpeg non ha riportato la differenza a blocchi")
    return float(match.group(1))


def photo_ssim_detail(
    ffmpeg: str, source: Path, decoded: Path,
    *, timeout: float | int = 0,
    expected_size: tuple[int, int] | None = None,
) -> dict[str, float]:
    """SSIM with explicit dimensions, per-channel minima and alpha.

    The colour comparison runs in yuva444p (the previous yuv444p space, so
    the 0.98 floor keeps its meaning); the alpha plane is compared
    separately because the ssim filter ignores a fourth channel.  When an
    ICC profile is present the caller decodes to sRGB first, so this sees
    the rendered colours on both sides.
    """
    limit = _timeout(timeout, FFMPEG_VERIFY_TIMEOUT)
    size_a = _probe_dimensions(ffmpeg, source, limit)
    size_b = _probe_dimensions(ffmpeg, decoded, limit)
    if size_a != size_b:
        # EXIF orientation: ffprobe reports coded dimensions for the JPEG
        # while djxl/FFmpeg render it rotated.  A transposed pair is only
        # accepted against the caller's expected display size; the SSIM
        # filter itself still fails if the rendered frames really differ.
        transposed = (size_a[1], size_a[0]) == size_b
        if not (transposed and expected_size in (size_a, size_b)):
            raise VerificationError(
                f"dimensioni diverse nella verifica SSIM: {size_a} != {size_b}"
            )
    elif expected_size is not None and size_a != expected_size and (
        (size_a[1], size_a[0]) != expected_size
    ):
        raise VerificationError(
            f"dimensioni {size_a} diverse da quelle attese {expected_size}"
        )
    colour = _ssim_run(
        ffmpeg, source, decoded,
        "[0:v]format=yuva444p[a];[1:v]format=yuva444p[b];[a][b]ssim", limit,
    )
    alpha = _ssim_run(
        ffmpeg, source, decoded,
        "[0:v]format=rgba,alphaextract,format=gray[a];"
        "[1:v]format=rgba,alphaextract,format=gray[b];[a][b]ssim",
        limit,
    )
    channels = [colour[k] for k in ("Y", "U", "V") if k in colour]
    return {
        "all": colour["All"],
        "channel_min": min(channels) if channels else colour["All"],
        "alpha": alpha["All"],
        "block_max_diff": _block_diff_run(ffmpeg, source, decoded, size_b, limit),
    }


def photo_ssim(ffmpeg: str, source: Path, decoded: Path,
               *, timeout: float | int = 0) -> float:
    """Effective SSIM: the worst of global, channel minimum and alpha."""
    detail = photo_ssim_detail(ffmpeg, source, decoded, timeout=timeout)
    return min(detail["all"], detail["channel_min"], detail["alpha"])


# --------------------------------------------------------------------------
# Video verification
# --------------------------------------------------------------------------

def _validate_probe(doc: object) -> dict:
    if not isinstance(doc, dict):
        raise VerificationError("FFprobe ha restituito un documento malformato")
    streams = doc.get("streams", [])
    if not isinstance(streams, list) or not all(isinstance(s, dict) for s in streams):
        raise VerificationError("FFprobe ha restituito tracce malformate")
    fmt = doc.get("format", {})
    if fmt is not None and not isinstance(fmt, dict):
        raise VerificationError("FFprobe ha restituito un formato malformato")
    chapters = doc.get("chapters", [])
    if not isinstance(chapters, list) or not all(isinstance(c, dict) for c in chapters):
        raise VerificationError("FFprobe ha restituito capitoli malformati")
    for stream in streams:
        for key in ("tags", "disposition"):
            if stream.get(key) is not None and not isinstance(stream[key], dict):
                raise VerificationError(f"FFprobe: {key} di traccia malformati")
        side = stream.get("side_data_list")
        if side is not None and (
            not isinstance(side, list) or not all(isinstance(x, dict) for x in side)
        ):
            raise VerificationError("FFprobe: side_data malformati")
    return doc


def ffprobe_json(tools: Tools, path: Path, *, timeout: float | int = 0) -> dict:
    if not tools.ffprobe:
        raise VerificationError("FFprobe non disponibile")
    proc = run_tool(
        [
            tools.ffprobe, "-v", "error", "-protocol_whitelist", "file",
            "-print_format", "json", "-count_packets",
            "-show_format", "-show_streams", "-show_chapters", _tool_path(path),
        ],
        timeout=_timeout(timeout, FFPROBE_TIMEOUT),
    )
    try:
        doc = json.loads(proc.stdout)
    except (json.JSONDecodeError, TypeError) as exc:
        raise VerificationError(f"FFprobe ha restituito JSON non valido: {exc}") from exc
    return _validate_probe(doc)


def _fraction(value) -> float:
    if value in (None, ""):
        return 0.0
    try:
        return float(Fraction(str(value)))
    except (ValueError, ZeroDivisionError) as exc:
        raise VerificationError(f"valore frazionario FFprobe malformato: {value!r}") from exc


def _int_field(value, what: str) -> int | None:
    if value in (None, "", "unknown", "N/A"):
        return None
    try:
        return int(float(str(value))) if isinstance(value, str) and "." in value else int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise VerificationError(f"campo FFprobe {what} malformato: {value!r}") from exc


def _float_field(value, what: str) -> float | None:
    if value in (None, "", "unknown", "N/A"):
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise VerificationError(f"campo FFprobe {what} malformato: {value!r}") from exc
    if number != number or number in (float("inf"), float("-inf")):
        raise VerificationError(f"campo FFprobe {what} non finito: {value!r}")
    return number


def _rotation(stream: dict) -> int:
    for item in stream.get("side_data_list") or []:
        if isinstance(item, dict) and "rotation" in item:
            value = _float_field(item["rotation"], "rotation")
            return int(round(value or 0))
    tags = stream.get("tags") or {}
    if isinstance(tags, dict) and tags.get("rotate") not in (None, ""):
        return _int_field(tags["rotate"], "rotate") or 0
    return 0


def _bit_depth(stream: dict) -> int | None:
    raw = _int_field(stream.get("bits_per_raw_sample"), "bits_per_raw_sample")
    if raw:
        return raw
    pix = str(stream.get("pix_fmt") or "")
    if not pix:
        return None
    packed = re.match(r"(?:rgb|bgr)(48|64)(?:le|be)?$", pix)
    if packed:
        return int(packed.group(1)) // 3
    packed = re.match(r"(?:rgba|bgra|argb|abgr)(64)(?:le|be)?$", pix)
    if packed:
        return 16
    match = re.search(r"(9|10|12|14|16)(?:le|be)?$", pix)
    if match:
        return int(match.group(1))
    return 8


# Tag keys a muxer/encoder writes by itself.  They are excluded from the
# symmetric tag comparison in both directions; everything else must match
# exactly in keep mode and must be gone (format) or reduced to the declared
# stream allowlist in strip mode.
_TECHNICAL_TAG_KEYS = {
    "encoder", "handler_name", "vendor_id", "major_brand",
    "minor_version", "compatible_brands", "encoder_options",
}
_STREAM_STRIP_ALLOWED = {"language", "title", "filename", "mimetype"}


def _is_technical_tag(key: str, value: str = "") -> bool:
    if key in _TECHNICAL_TAG_KEYS or key.startswith("_statistics"):
        return True
    # Muxer-written counters are numeric; a personal tag that merely
    # borrows a technical name ("duration=My holiday") is not technical.
    if key.startswith(("bps", "number_of_")):
        return bool(re.fullmatch(r"[0-9]+(\.[0-9]+)?", value.strip()))
    if key == "duration":
        return bool(re.fullmatch(
            r"[0-9]+(\.[0-9]+)?|[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?",
            value.strip(),
        ))
    return False


def _tags_all(tags: dict | None) -> dict[str, str]:
    if tags is not None and not isinstance(tags, dict):
        raise VerificationError("tag FFprobe malformati")
    out: dict[str, str] = {}
    for key, value in (tags or {}).items():
        name = str(key).lower()
        text = _exact(value)
        if _is_technical_tag(name, text):
            continue
        if name == "language":
            text = text.lower()
            if text in ("", "und"):
                continue
        if text == "":
            continue
        if name == "creation_time":
            text = _normalise_creation_time(text)
        out[name] = text
    return out


def _normalise_creation_time(text: str) -> str:
    """Same instant, any spelling: UTC ISO seconds (fraction kept if any).

    Timezone and fractional seconds are part of the value: dropping them
    would let a shifted creation time pass as preserved.
    """
    from datetime import datetime, timezone

    candidate = text.strip().replace("Z", "+00:00").replace("z", "+00:00")
    try:
        moment = datetime.fromisoformat(candidate)
    except ValueError:
        digits = re.sub(r"[^0-9]", "", text)
        return digits[:14] if len(digits) >= 14 else text
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(timezone.utc)
    base = moment.strftime("%Y-%m-%dT%H:%M:%S")
    if moment.microsecond:
        base += f".{moment.microsecond:06d}".rstrip("0")
    return base + "Z"


def _color_fields(stream: dict) -> dict:
    out: dict[str, object] = {}
    for key in ("width", "height", "coded_width", "coded_height"):
        out[key] = _int_field(stream.get(key), key)
    for key in ("pix_fmt", "color_range", "color_space", "color_transfer",
                "color_primaries", "sample_aspect_ratio", "field_order"):
        value = stream.get(key)
        out[key] = None if value in (None, "", "unknown", "N/A") else str(value)
    rotation = _rotation(stream)
    out["rotation"] = rotation
    if rotation % 180 == 90:
        out["width"], out["height"] = out["height"], out["width"]
        out["coded_width"], out["coded_height"] = (
            out["coded_height"], out["coded_width"],
        )
    out["bit_depth"] = _bit_depth(stream)
    out["fps"] = round(
        _fraction(stream.get("avg_frame_rate") or stream.get("r_frame_rate")), 3,
    )
    return out


def _side_data(stream: dict) -> list[str]:
    entries = []
    for item in stream.get("side_data_list") or []:
        if not isinstance(item, dict):
            raise VerificationError("side_data FFprobe malformati")
        entries.append(json.dumps(item, sort_keys=True, ensure_ascii=False, default=str))
    return sorted(entries)


def _dispositions(stream: dict) -> dict[str, int]:
    disp = stream.get("disposition") or {}
    if not isinstance(disp, dict):
        raise VerificationError("disposition FFprobe malformata")
    return {str(k): (_int_field(v, f"disposition.{k}") or 0) for k, v in disp.items()}


def video_snapshot(probe: dict) -> dict:
    probe = _validate_probe(probe)
    streams = []
    for s in probe.get("streams", []):
        entry: dict[str, object] = {
            "index": _int_field(s.get("index"), "index"),
            "codec_type": s.get("codec_type"),
            "codec_name": s.get("codec_name"),
            "profile": s.get("profile"),
            "tags": _tags_all(s.get("tags")),
            "disposition": _dispositions(s),
            "packets": _int_field(
                s.get("nb_read_packets") if s.get("nb_read_packets") is not None
                else s.get("nb_frames"), "nb_read_packets",
            ),
            "duration": _float_field(s.get("duration"), "duration"),
            "start_time": _float_field(s.get("start_time"), "start_time"),
            "side_data": _side_data(s),
            "extradata_size": _int_field(s.get("extradata_size"), "extradata_size"),
        }
        if s.get("codec_type") == "video":
            entry["color"] = _color_fields(s)
        elif s.get("codec_type") == "audio":
            entry.update({
                "channels": _int_field(s.get("channels"), "channels"),
                "channel_layout": s.get("channel_layout"),
                "sample_rate": _int_field(s.get("sample_rate"), "sample_rate"),
                "sample_fmt": s.get("sample_fmt"),
                "bit_rate": _int_field(s.get("bit_rate"), "bit_rate"),
                "bits_per_raw_sample": _int_field(
                    s.get("bits_per_raw_sample"), "bits_per_raw_sample",
                ),
            })
        streams.append(entry)
    fmt = probe.get("format") or {}
    # Container start offset (broadcast TS starts at ~1.4s, Matroska at 0):
    # stream/chapter times are compared relative to it, so a pure offset
    # normalisation is not reported as shifted content.
    start_offset = _float_field(fmt.get("start_time"), "format.start_time")
    if start_offset is None:
        starts = [
            s["start_time"] for s in streams if s.get("start_time") is not None
        ]
        start_offset = min(starts) if starts else 0.0
    chapters = []
    for ch in probe.get("chapters", []) or []:
        chapters.append({
            "start": (_float_field(ch.get("start_time"), "chapter.start_time") or 0.0)
                     - start_offset,
            "end": (_float_field(ch.get("end_time"), "chapter.end_time") or 0.0)
                   - start_offset,
            "tags": _tags_all(ch.get("tags")),
        })
    return {
        "duration": _float_field(fmt.get("duration"), "format.duration") or 0.0,
        "start_time": _float_field(fmt.get("start_time"), "format.start_time"),
        "start_offset": start_offset,
        "format_name": str(fmt.get("format_name") or ""),
        "streams": streams,
        "format_tags": _tags_all(fmt.get("tags")),
        "chapters": chapters,
    }


# Colour values an encoder writes as its own default when the source left
# them unknown.  Unknown -> anything else (full range, gamma22, ...) is a
# rendering change and fails; known -> different/unknown always fails.
_COLOR_DEFAULTS = {
    "color_range": {"tv"},
    "color_primaries": {"bt709"},
    "color_transfer": {"bt709", "iec61966-2-1"},
    # bt470bg is the VP8/BT.601 default a WebM source leaves unknown.
    "color_space": {"bt709", "bt470bg"},
    "sample_aspect_ratio": {"1:1"},
    "field_order": {"progressive"},
}


def _compare_color(where: str, a: dict, b: dict) -> list[str]:
    problems = []
    for key in sorted(set(a) | set(b)):
        va, vb = a.get(key), b.get(key)
        if key == "rotation":
            continue  # handled by the caller (baked rotation)
        if key == "fps":
            if va and vb and abs(float(va) - float(vb)) > max(0.05, float(va) * 0.01):
                problems.append(f"{where}: fps {va} -> {vb}")
            continue
        if va == vb:
            continue
        if va is None and vb is not None and str(vb) in _COLOR_DEFAULTS.get(key, set()):
            continue
        problems.append(f"{where}: {key} {va!r} -> {vb!r}")
    return problems


def _compare_tags(where: str, a: dict, b: dict, *, keep_metadata: bool,
                  strip_allowed: set[str] | None = None) -> list[str]:
    problems = []
    if keep_metadata:
        for key in sorted(set(a) | set(b)):
            if a.get(key) != b.get(key):
                problems.append(f"{where}: tag {key} {a.get(key)!r} -> {b.get(key)!r}")
    else:
        allowed = strip_allowed or set()
        for key in sorted(b):
            if key not in allowed:
                problems.append(f"{where}: tag personale {key} ancora presente")
        # Tags the strip is allowed to keep must not change value either.
        for key in sorted(allowed & set(a) & set(b)):
            if a[key] != b[key]:
                problems.append(f"{where}: tag {key} alterato")
    return problems


_TEXT_SUBTITLE_CODECS = {
    "subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text", "stl",
    "microdvd", "mpl2", "pjs", "vplayer", "sami", "realtext",
}


def _subtitle_cues(ffmpeg: str, path: Path, stream_index: int,
                   timeout: float) -> list[tuple[float, float, str]]:
    proc = run_tool(
        [
            ffmpeg, "-hide_banner", "-v", "error", "-nostdin", "-xerror",
            "-protocol_whitelist", "file", "-i", _tool_path(path),
            "-map", f"0:{stream_index}", "-f", "srt", "-",
        ],
        timeout=timeout,
    )
    cues: list[tuple[float, float, str]] = []
    block: list[str] = []

    def flush(lines: list[str]) -> None:
        timing = next((line for line in lines if "-->" in line), None)
        if timing is None:
            if any(line.strip() and not line.strip().isdigit() for line in lines):
                raise VerificationError("sottotitoli estratti malformati")
            return
        match = re.search(
            r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)",
            timing,
        )
        if not match:
            raise VerificationError("tempi sottotitoli malformati")
        g = [int(x) for x in match.groups()]
        start = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
        end = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
        text_lines = []
        for line in lines:
            if "-->" in line or line.strip().isdigit():
                continue
            cleaned = re.sub(r"<[^>]+>", "", line)
            cleaned = re.sub(r"\{[^}]*\}", "", cleaned)
            cleaned = re.sub(r"\s+", " ", cleaned).strip()
            if cleaned:
                text_lines.append(cleaned)
        cues.append((start, end, "\n".join(text_lines)))

    for line in (proc.stdout or "").splitlines():
        if line.strip() == "":
            flush(block)
            block = []
        else:
            block.append(line)
    flush(block)
    return cues


def _parse_streamhash(text: str) -> tuple[int | None, str, str] | None:
    """Parse streamhash muxer output, format v1 and v2.

    FFmpeg <= 6.1 (Ubuntu 24.04) writes v1: ``0,a,SHA256=<hash>`` — no
    size, no extradata line.  Newer FFmpeg writes v2 with a header block,
    ``#extradata`` and ``0, <size>, <hash>``.  Both sides of a comparison
    always come from the same binary, so a v1 tuple compares like with
    like; the packet hash is the content proof either way.
    """
    size = None
    digest = ""
    extradata = ""
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("#extradata"):
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 3:
                extradata = parts[2]
        elif line and not line.startswith("#"):
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 3:
                try:
                    size = int(parts[1])
                except ValueError:
                    size = None
                digest = parts[2].removeprefix("SHA256=")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", digest or ""):
        return None
    return size, digest.lower(), extradata.lower()


def _stream_hash(ffmpeg: str, path: Path, stream_index: int,
                 timeout: float) -> tuple[int | None, str, str]:
    """(size, packet hash, extradata hash) of one stream, copied as-is."""
    proc = run_tool(
        [
            ffmpeg, "-hide_banner", "-v", "error", "-nostdin", "-xerror",
            "-protocol_whitelist", "file", "-i", _tool_path(path),
            "-map", f"0:{stream_index}", "-c", "copy",
            "-f", "streamhash", "-hash", "sha256", "-",
        ],
        timeout=timeout,
    )
    parsed = _parse_streamhash(proc.stdout or "")
    if parsed is None:
        raise VerificationError(f"streamhash non ottenibile per {path.name}")
    return parsed


def _decoded_audio_hash(ffmpeg: str, path: Path, stream_index: int,
                        timeout: float) -> str:
    """Hash of the decoded PCM: framing-independent audio content proof.

    AAC in MPEG-TS carries ADTS headers that Matroska strips, so the
    packet hash differs although every frame is identical; the decoded
    samples are the same on both sides (verified on a real TS fixture).
    """
    proc = run_tool(
        [
            ffmpeg, "-hide_banner", "-v", "error", "-nostdin", "-xerror",
            "-protocol_whitelist", "file", "-i", _tool_path(path),
            "-map", f"0:{stream_index}", "-c:a", "pcm_s16le",
            "-f", "hash", "-hash", "sha256", "-",
        ],
        timeout=timeout,
    )
    match = re.search(r"SHA256=([0-9a-fA-F]{64})", proc.stdout or "")
    if not match:
        raise VerificationError(f"hash audio decodificato non ottenibile per {path.name}")
    return match.group(1).lower()


def _decode_stream_check(ffmpeg: str, path: Path, stream_index: int,
                         timeout: float) -> None:
    """Fully decode one stream with -xerror (Opus content proof)."""
    run_tool(
        [
            ffmpeg, "-hide_banner", "-v", "error", "-nostdin", "-xerror",
            "-protocol_whitelist", "file", "-i", _tool_path(path),
            "-map", f"0:{stream_index}", "-c:a", "pcm_s16le",
            "-f", "null", "-",
        ],
        timeout=timeout,
    )


def _video_pts(ffprobe: str, path: Path, timeout: float) -> list[tuple[float, float | None]]:
    """Sorted (pts, duration) of the video packets.

    Packet order in the file is decode order and legitimately changes with
    B-frames, so the presentation sequence is compared sorted.  Cost: one
    ffprobe pass over the packets of each file, CSV output.
    """
    proc = run_tool(
        [
            ffprobe, "-v", "error", "-protocol_whitelist", "file",
            "-select_streams", "v:0", "-show_packets",
            "-show_entries", "packet=pts_time,dts_time,duration_time",
            "-of", "csv=p=0", _tool_path(path),
        ],
        timeout=timeout,
    )
    rows: list[tuple[float, float | None]] = []
    for line in (proc.stdout or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3:
            continue
        pts = _float_field(parts[0], "packet.pts_time")
        if pts is None:
            pts = _float_field(parts[1], "packet.dts_time")
        if pts is None:
            raise VerificationError("pacchetto video senza timestamp")
        rows.append((pts, _float_field(parts[2], "packet.duration_time")))
    if not rows:
        raise VerificationError("nessun pacchetto video rilevato")
    rows.sort(key=lambda row: row[0])
    return rows


def _compare_std_fields(where: str, a: dict, b: dict, ignore: set[str]) -> list[str]:
    """Field comparison with the VFR fps tolerance (kept for callers/tests)."""
    problems = []
    for key, value in a.items():
        if key in ignore:
            continue
        other = b.get(key)
        if key == "fps":
            if abs(float(value) - float(other or 0)) > max(0.05, float(value) * 0.01):
                problems.append(f"{where}: fps {value} -> {other}")
        elif value != other:
            problems.append(f"{where}: {key} {value!r} -> {other!r}")
    return problems


_OPUS_RATES = (8000, 12000, 16000, 24000, 48000)
# Side data whose loss cannot be verified away: presence in the source is
# itself a problem for a re-encode (the processor copies such files before
# encoding; this is the second line of defence).
_UNPRESERVABLE_SIDE_DATA = (
    "hdr dynamic", "hdr10+", "smpte2094", "spherical", "stereo 3d",
    "dolby vision", "dovi", "film grain",
)


def _opus_target_bps(bitrate: str) -> int | None:
    match = re.fullmatch(r"([1-9][0-9]{0,4})([kKmM])?", (bitrate or "").strip())
    if not match:
        return None
    value = int(match.group(1))
    suffix = (match.group(2) or "").lower()
    return value * (1000 if suffix == "k" else 1_000_000 if suffix == "m" else 1)


def compare_video(
    before_probe: dict,
    after_probe: dict,
    *,
    audio_mode: str,
    ffmpeg: str,
    source_path: Path,
    output_path: Path,
    keep_metadata: bool = True,
    timeout: float | int = 0,
    ffprobe: str = "",
    opus_bitrate: str = "",
    rotation_baked: bool = False,
) -> str:
    """Symmetric comparison of source and converted video.

    Tags, dispositions, chapters and side data are compared in both
    directions (added keys count), audio-copy/subtitle/attachment/data
    content is hashed or cue-compared, and the video presentation
    timestamps are compared as a sequence.  ``ffmpeg=""`` skips the content
    checks (synthetic snapshot tests only; the processor always passes the
    real binary).
    """
    limit = _timeout(timeout, FFMPEG_VERIFY_TIMEOUT)
    a = video_snapshot(before_probe)
    b = video_snapshot(after_probe)
    problems: list[str] = []

    if len(a["streams"]) != len(b["streams"]):
        problems.append(f"numero tracce {len(a['streams'])} -> {len(b['streams'])}")
    for i, (sa, sb) in enumerate(zip(a["streams"], b["streams"])):
        where = f"traccia {i} ({sa.get('codec_type')})"
        if sa.get("codec_type") != sb.get("codec_type"):
            problems.append(f"{where}: tipo modificato")
            continue
        problems.extend(_compare_tags(
            where, sa["tags"], sb["tags"], keep_metadata=keep_metadata,
            strip_allowed=_STREAM_STRIP_ALLOWED,
        ))
        disp_keys = set(sa["disposition"]) | set(sb["disposition"])
        for key in sorted(disp_keys):
            if sa["disposition"].get(key, 0) != sb["disposition"].get(key, 0):
                problems.append(f"{where}: disposition {key} modificata")
        # Packet counts: exact wherever both probes counted them.  Opus
        # re-encoding legitimately changes the audio packet count.
        packets_a, packets_b = sa.get("packets"), sb.get("packets")
        packets_exempt = audio_mode == "opus" and sa.get("codec_type") == "audio"
        # mov_text carries empty-cue packets that SRT does not: packet count
        # is not comparable across that conversion (cues are compared).
        if sa.get("codec_type") == "subtitle" and sa.get("codec_name") != sb.get("codec_name"):
            packets_exempt = True
        if not packets_exempt and packets_a is not None and packets_b is not None:
            if packets_a != packets_b:
                problems.append(f"{where}: numero pacchetti {packets_a} -> {packets_b}")
        elif not packets_exempt and packets_a and not packets_b:
            problems.append(f"{where}: pacchetti non più rilevati")
        for field_name, tolerance in (("start_time", 0.1), ("duration", 0.15)):
            va, vb = sa.get(field_name), sb.get(field_name)
            if field_name == "start_time":
                # Relative to the container offset (TS -> MKV normalises
                # the absolute origin; the relative sync is what matters).
                if va is not None:
                    va = va - a.get("start_offset", 0.0)
                if vb is not None:
                    vb = vb - b.get("start_offset", 0.0)
            if (
                sa.get("codec_type") in ("video", "audio")
                and va is not None and vb is not None
                and abs(va - vb) > tolerance
            ):
                problems.append(f"{where}: {field_name} {va:.3f} -> {vb:.3f}")
        # Side data, complete.  A baked display matrix is the one declared
        # transformation; unpreservable side data fails outright.
        side_a = [
            entry for entry in sa["side_data"]
            if not (rotation_baked and "display matrix" in entry.lower())
        ]
        side_b = [
            entry for entry in sb["side_data"]
            if not (rotation_baked and "display matrix" in entry.lower())
        ]
        for entry in sa["side_data"]:
            if any(marker in entry.lower() for marker in _UNPRESERVABLE_SIDE_DATA):
                problems.append(f"{where}: side data non conservabile ({entry[:80]})")
        if side_a != side_b:
            problems.append(f"{where}: side data modificati o persi")

        ctype = sa.get("codec_type")
        index_a = sa.get("index") if sa.get("index") is not None else i
        index_b = sb.get("index") if sb.get("index") is not None else i
        if ctype == "video":
            if sb.get("codec_name") != "av1":
                problems.append(f"{where}: codec video {sb.get('codec_name')} != av1")
            problems.extend(_compare_color(where, sa.get("color", {}), sb.get("color", {})))
            rot_a = sa.get("color", {}).get("rotation", 0)
            rot_b = sb.get("color", {}).get("rotation", 0)
            if rotation_baked:
                if rot_b % 360 != 0:
                    problems.append(f"{where}: rotazione residua {rot_b}")
            elif rot_a != rot_b:
                problems.append(f"{where}: rotazione {rot_a} -> {rot_b}")
        elif ctype == "audio":
            if sa.get("channels") != sb.get("channels"):
                problems.append(f"{where}: canali modificati")
            if sa.get("channel_layout") and sb.get("channel_layout") and (
                sa["channel_layout"] != sb["channel_layout"]
            ):
                problems.append(f"{where}: layout canali modificato")
            if audio_mode == "copy":
                if sa.get("codec_name") != sb.get("codec_name"):
                    problems.append(
                        f"{where}: codec audio {sa.get('codec_name')} -> {sb.get('codec_name')}"
                    )
                if sa.get("profile") != sb.get("profile"):
                    problems.append(f"{where}: profilo audio modificato")
                if sa.get("sample_rate") != sb.get("sample_rate"):
                    problems.append(f"{where}: sample rate modificato")
                if sa.get("sample_fmt") and sb.get("sample_fmt") and (
                    sa["sample_fmt"] != sb["sample_fmt"]
                ):
                    problems.append(f"{where}: sample format modificato")
                if sa.get("bits_per_raw_sample") and sb.get("bits_per_raw_sample") and (
                    sa["bits_per_raw_sample"] != sb["bits_per_raw_sample"]
                ):
                    problems.append(f"{where}: bit depth audio modificata")
                rate_a, rate_b = sa.get("bit_rate"), sb.get("bit_rate")
                if rate_a and rate_b and abs(rate_a - rate_b) > max(2000, rate_a * 0.05):
                    problems.append(f"{where}: bitrate audio {rate_a} -> {rate_b}")
                if ffmpeg:
                    try:
                        if (
                            sa.get("codec_name") == "aac"
                            and "mpegts" in a.get("format_name", "")
                        ):
                            # ADTS framing is stripped by Matroska; compare
                            # the decoded content instead of the packets.
                            if _decoded_audio_hash(
                                ffmpeg, source_path, int(index_a), limit,
                            ) != _decoded_audio_hash(
                                ffmpeg, output_path, int(index_b), limit,
                            ):
                                problems.append(
                                    f"{where}: contenuto audio copiato diverso (hash)"
                                )
                        else:
                            hash_a = _stream_hash(ffmpeg, source_path, int(index_a), limit)
                            hash_b = _stream_hash(ffmpeg, output_path, int(index_b), limit)
                            if hash_a != hash_b:
                                problems.append(f"{where}: contenuto audio copiato diverso (hash)")
                    except (ToolError, VerificationError) as exc:
                        problems.append(f"{where}: hash audio non verificabile: {exc}")
            elif audio_mode == "opus":
                if sb.get("codec_name") != "opus":
                    problems.append(f"{where}: audio non convertito in Opus ({sb.get('codec_name')})")
                rate_b = sb.get("sample_rate")
                if rate_b not in _OPUS_RATES:
                    problems.append(f"{where}: sample rate Opus non valido {rate_b}")
                elif sa.get("sample_rate"):
                    expected = min(
                        (r for r in _OPUS_RATES if r >= sa["sample_rate"]),
                        default=48000,
                    )
                    if rate_b < expected:
                        problems.append(
                            f"{where}: sample rate Opus {rate_b} sotto l'atteso {expected}"
                        )
                target = _opus_target_bps(opus_bitrate)
                rate = sb.get("bit_rate")
                if target and rate and not (target * 0.5 <= rate <= target * 1.6):
                    problems.append(
                        f"{where}: bitrate Opus {rate} non plausibile per {opus_bitrate}"
                    )
                if ffmpeg:
                    # Content proof even without --verify: the whole Opus
                    # stream must decode without errors.
                    try:
                        _decode_stream_check(
                            ffmpeg, output_path, int(index_b), limit,
                        )
                    except (ToolError, VerificationError) as exc:
                        problems.append(f"{where}: audio Opus non decodificabile: {exc}")
        elif ctype == "subtitle":
            codec_a, codec_b = sa.get("codec_name"), sb.get("codec_name")
            converted = codec_a == "mov_text" and codec_b in ("subrip", "srt")
            if codec_a != codec_b and not converted:
                problems.append(f"{where}: codec sottotitoli {codec_a} -> {codec_b}")
            if ffmpeg:
                try:
                    if codec_a in _TEXT_SUBTITLE_CODECS and codec_b in _TEXT_SUBTITLE_CODECS:
                        cues_a = _subtitle_cues(ffmpeg, source_path, int(index_a), limit)
                        cues_b = _subtitle_cues(ffmpeg, output_path, int(index_b), limit)
                        if len(cues_a) != len(cues_b):
                            problems.append(
                                f"{where}: numero cue {len(cues_a)} -> {len(cues_b)}"
                            )
                        else:
                            for cue_a, cue_b in zip(cues_a, cues_b):
                                if (
                                    abs(cue_a[0] - cue_b[0]) > 0.05
                                    or abs(cue_a[1] - cue_b[1]) > 0.05
                                    or cue_a[2] != cue_b[2]
                                ):
                                    problems.append(
                                        f"{where}: cue sottotitoli diversa "
                                        f"({cue_a[0]:.3f}s -> {cue_b[0]:.3f}s)"
                                    )
                                    break
                    if codec_a == codec_b:
                        # Same codec copied: packet content must be identical
                        # (covers ASS styling and bitmap subtitles too).
                        hash_a = _stream_hash(ffmpeg, source_path, int(index_a), limit)
                        hash_b = _stream_hash(ffmpeg, output_path, int(index_b), limit)
                        if hash_a != hash_b:
                            problems.append(f"{where}: contenuto sottotitoli diverso (hash)")
                except (ToolError, VerificationError) as exc:
                    problems.append(f"{where}: sottotitoli non verificabili: {exc}")
        elif ctype in ("attachment", "data"):
            if sa.get("codec_name") != sb.get("codec_name"):
                problems.append(
                    f"{where}: codec {sa.get('codec_name')} -> {sb.get('codec_name')}"
                )
            if ffmpeg:
                try:
                    hash_a = _stream_hash(ffmpeg, source_path, int(index_a), limit)
                    hash_b = _stream_hash(ffmpeg, output_path, int(index_b), limit)
                    if hash_a != hash_b:
                        problems.append(f"{where}: contenuto diverso (hash)")
                except (ToolError, VerificationError) as exc:
                    problems.append(f"{where}: contenuto non verificabile: {exc}")

    # Video presentation timestamps as a sequence (VFR timing proof).
    if ffmpeg and any(s.get("codec_type") == "video" for s in a["streams"]):
        try:
            pts_a = _video_pts(ffprobe or _ffprobe_for(ffmpeg), source_path, limit)
            pts_b = _video_pts(ffprobe or _ffprobe_for(ffmpeg), output_path, limit)
            if len(pts_a) != len(pts_b):
                problems.append(f"frame video {len(pts_a)} -> {len(pts_b)}")
            else:
                # Relative to the first frame: a container offset (TS
                # starts at ~1.4s) is normalised away by Matroska, the
                # relative cadence is the content.  The last packet's
                # duration is container bookkeeping (MP4 vs MKV disagree
                # on a short final VFR frame), so it is not compared.
                base_a, base_b = pts_a[0][0], pts_b[0][0]
                for i, ((pa, da), (pb, db)) in enumerate(zip(pts_a, pts_b)):
                    rel_a, rel_b = pa - base_a, pb - base_b
                    duration_differs = (
                        i < len(pts_a) - 1
                        and da is not None and db is not None
                        and abs(da - db) > 0.01
                    )
                    if abs(rel_a - rel_b) > 0.01 or duration_differs:
                        problems.append(
                            "timestamp video modificati "
                            f"(frame {i}: {rel_a:.3f}s -> {rel_b:.3f}s, "
                            f"durata {da} -> {db})"
                        )
                        break
        except (ToolError, VerificationError) as exc:
            problems.append(f"timestamp video non verificabili: {exc}")

    dur_a, dur_b = a["duration"], b["duration"]
    if dur_a and abs(dur_a - dur_b) > max(0.15, dur_a * 0.002):
        problems.append(f"durata {dur_a:.3f}s -> {dur_b:.3f}s")
    problems.extend(_compare_tags(
        "contenitore", a["format_tags"], b["format_tags"],
        keep_metadata=keep_metadata,
    ))

    if len(a["chapters"]) != len(b["chapters"]):
        problems.append(f"capitoli {len(a['chapters'])} -> {len(b['chapters'])}")
    else:
        for i, (ca, cb) in enumerate(zip(a["chapters"], b["chapters"])):
            if abs(ca["start"] - cb["start"]) > 0.02 or abs(ca["end"] - cb["end"]) > 0.02:
                problems.append(f"capitolo {i}: tempi modificati")
            problems.extend(_compare_tags(
                f"capitolo {i}", ca["tags"], cb["tags"],
                keep_metadata=keep_metadata, strip_allowed={"title"},
            ))

    if problems:
        # De-duplicate while keeping order (side-data checks can repeat).
        unique = list(dict.fromkeys(problems))
        more = "" if len(unique) <= 8 else f" (+{len(unique) - 8} altri)"
        return "; ".join(unique[:8]) + more
    return ""


def deep_decode_video(
    ffmpeg: str, path: Path,
    *, timeout: float | int = 0,
    subtitle_codecs: list[str] | None = None,
) -> None:
    """Decode every track with -xerror; concealment is not a pass.

    Text subtitles are decoded to SRT, bitmap subtitles and attachment
    tracks are read packet by packet (their content is hash-verified in
    ``compare_video``).  Data/unknown tracks are deliberately not mapped:
    the processor copies such files before encoding (Matroska cannot hold
    them and FFmpeg can deadlock trying).
    """
    cmd = [
        ffmpeg, "-hide_banner", "-v", "error", "-nostdin", "-xerror",
        "-protocol_whitelist", "file", "-i", _tool_path(path),
        "-map", "0:v?", "-map", "0:a?", "-map", "0:s?", "-map", "0:t?",
        "-c:v", "wrapped_avframe", "-c:a", "pcm_s16le",
    ]
    if subtitle_codecs is None:
        cmd += ["-c:s", "srt"]
    else:
        for idx, codec in enumerate(subtitle_codecs):
            cmd += [f"-c:s:{idx}", "srt" if codec in _TEXT_SUBTITLE_CODECS else "copy"]
    cmd += ["-c:t", "copy", "-f", "null", "-"]
    run_tool(cmd, timeout=_timeout(timeout, FFMPEG_VERIFY_TIMEOUT))
