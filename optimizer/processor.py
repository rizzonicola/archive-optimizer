"""Transactional per-file processing: convert, independently verify, or copy.

Safety contract: a conversion is published only after verification, any
per-file failure falls back to a hash-verified unchanged copy, replacing an
existing destination requires ``--overwrite`` or a recorded identity
(size + SHA-256) that still matches the file on disk, and resume skips a
file only when source fingerprint, source hash, parameters and destination
identity all still match the record.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .source import DirSource, Entry, ZipSource
from .state import State
from .tools import Tools
from .util import (
    DestinationExists,
    Interrupted,
    OptimizerError,
    ToolError,
    VerificationError,
    abort_requested,
    check_space,
    free_space,
    human_bytes,
    publish,
    run_tool,
    set_mtime_ns,
    sha256_file,
    stream_copy,
    temp_output,
)
from .verify import (
    BLOCK_DIFF_MAX,
    SSIM_ALPHA_MIN,
    SSIM_CHANNEL_MIN,
    PhotoMeta,
    compare_photo_meta,
    compare_video,
    deep_decode_video,
    ffprobe_json,
    photo_ssim_detail,
    photo_strip_problem,
    png_color_problem,
    png_inspect,
    raw_frame_hash,
    read_photo_meta,
    unhandled_png_entries,
)

PNG_SIG = b"\x89PNG\r\n\x1a\n"
SKIP_ALREADY_COMPRESSED = {"av1", "hevc", "vp9"}
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_METADATA_KEY_RE = re.compile(r"[A-Za-z0-9_.\-]{1,128}")
_OPUS_BITRATE_RE = re.compile(r"([1-9][0-9]{0,4})([kKmM])?")
_PIX_FMT_RE = re.compile(r"[a-z0-9_]{1,32}")
_SETPARAMS_VALUES = {
    "color_primaries": {
        "bt709", "bt470m", "bt470bg", "smpte170m", "smpte240m", "film",
        "bt2020", "smpte428", "smpte431", "smpte432", "jedec-p22", "ebu3213",
    },
    "color_transfer": {
        "bt709", "gamma22", "gamma28", "smpte170m", "smpte240m", "linear",
        "log100", "log316", "iec61966-2-4", "bt1361e", "iec61966-2-1",
        "bt2020-10", "bt2020-12", "smpte2084", "smpte428", "arib-std-b67",
    },
    "color_space": {
        "rgb", "bt709", "fcc", "bt470bg", "smpte170m", "smpte240m", "ycgco",
        "bt2020nc", "bt2020c", "smpte2085", "chroma-derived-nc",
        "chroma-derived-c", "ictcp",
    },
    "color_range": {"tv", "pc", "mpeg", "jpeg"},
}


@dataclass
class Config:
    output_root: Path
    staging_dir: Path
    temp_dir: Path
    tools: Tools
    state: State
    run_id: str
    overwrite: bool
    verify: bool
    audio_mode: str
    opus_bitrate: str
    crf: int
    preset: int
    photo_quality: int
    keep_metadata: bool
    jxl_effort: int
    timeout: int
    video_jobs: int = 1
    owned_paths: set[str] = field(default_factory=set)
    # dest_rel -> {"dest_size": int, "dest_sha256": str} recorded by the
    # run being resumed.  Replacement is authorised by identity, not name.
    owned_records: dict[str, dict] = field(default_factory=dict)


@dataclass
class Result:
    key: str
    dest_rel: str
    operation: str
    status: str  # converted | copied | skipped | failed
    verification: str = ""
    reason: str = ""
    error: str = ""
    src_sha256: str = ""
    dest_size: int | None = None
    dest_sha256: str = ""
    # Source fingerprint captured before processing this file.
    src_fingerprint: str = ""


def effective_jxl_effort(cfg: Config) -> int:
    effort = cfg.jxl_effort
    maximum = cfg.tools.jxl_max_effort if cfg.tools else None
    if maximum is not None:
        effort = min(effort, maximum)
    return effort


def effective_svt_preset(cfg: Config) -> int:
    preset = cfg.preset
    maximum = cfg.tools.svt_max_preset if cfg.tools else None
    if maximum is not None:
        preset = min(preset, maximum)
    return preset


def params_for(cfg: Config, entry: Entry) -> dict:
    if entry.kind == "jpeg":
        return {
            "codec": "jxl", "quality": cfg.photo_quality,
            "lossless_jpeg": cfg.photo_quality == 100,
            "keep_metadata": cfg.keep_metadata,
            "effort": effective_jxl_effort(cfg), "verify": cfg.verify,
        }
    if entry.kind == "png":
        return {
            "codec": "jxl", "lossless": True,
            "keep_metadata": cfg.keep_metadata,
            "effort": effective_jxl_effort(cfg), "verify": cfg.verify,
        }
    if entry.kind == "video":
        return {
            "codec": "av1", "crf": cfg.crf,
            "preset": effective_svt_preset(cfg),
            "audio_mode": cfg.audio_mode, "opus_bitrate": cfg.opus_bitrate,
            "keep_metadata": cfg.keep_metadata, "container": "mkv",
            "verify": cfg.verify,
        }
    return {}


def _params_json(params: dict) -> str:
    return json.dumps(params, sort_keys=True, ensure_ascii=False)


SSIM_MIN = 0.98
# A failed quality floor is retried at these steps (only above the configured
# quality). Measured on real archive failures: q90 recovers most of them.
QUALITY_RETRIES = (90, 92, 94, 96)


class PhotoQualityError(VerificationError):
    """SSIM below the floor at this quality; a higher quality may pass."""


def _photo_quality_ladder(configured: int) -> list[int]:
    return [configured] + [q for q in QUALITY_RETRIES if q > configured]


def _arg_path(path: Path) -> str:
    text = str(path)
    if os.path.isabs(text) or text.startswith(("./", "../")):
        return text
    return "./" + text


def _orientation_from_meta(meta: PhotoMeta) -> int:
    for value in meta.canonical.get("orientation", ()):
        try:
            number = int(float(value))
        except ValueError:
            continue
        if 1 <= number <= 8:
            return number
    return 1


def _strip_photo_metadata(tools: Tools, path: Path, orientation: int,
                          timeout: int = 0) -> None:
    """Remove container metadata; ICC lives in the codestream and is untouched."""
    if not tools.exiftool:
        raise OptimizerError("ExifTool non disponibile: impossibile rimuovere i metadati")
    cmd = [
        tools.exiftool, "-q", "-q", "-m", "-overwrite_original",
        "-all=", "--icc_profile:all",
    ]
    if orientation != 1:
        cmd.append(f"-Orientation#={orientation}")
        # Writing Orientation makes ExifTool add default resolution tags;
        # remove them again so strip really leaves orientation only.
        cmd += ["-ResolutionUnit=", "-XResolution=", "-YResolution=",
                "-YCbCrPositioning="]
    cmd.append(_arg_path(path))
    run_tool(cmd, timeout=timeout if timeout > 0 else 120)


def _sniff_photo_kind(path: Path) -> str:
    """Known image format from magic bytes, or '' when unrecognised."""
    try:
        with open(path, "rb") as f:
            head = f.read(16)
    except OSError as exc:
        raise OptimizerError(f"sorgente foto non leggibile: {exc}") from exc
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith(PNG_SIG):
        return "png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "webp"
    if head.startswith(b"BM"):
        return "bmp"
    if head.startswith((b"II*\0", b"MM\0*")):
        return "tiff"
    if head[4:8] == b"ftyp" and head[8:12] in (
        b"avif", b"avis", b"heic", b"heix", b"hevc", b"mif1", b"mif2",
    ):
        return "avif/heic"
    return ""


def _strip_png_metadata_chunks(path: Path) -> None:
    """Remove text/EXIF chunks from a decoded PNG, in place.

    djxl can emit zTXt EXIF chunks that FFmpeg rejects while decoding;
    pixels and the ICC profile (iCCP) are untouched by removing them.
    Only used on our own staging decode, never on user files.
    """
    import struct

    data = path.read_bytes()
    if not data.startswith(PNG_SIG):
        return
    out = bytearray(data[:8])
    pos = 8
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        end = pos + 12 + length
        if end > len(data):
            return
        if ctype not in (b"tEXt", b"zTXt", b"iTXt", b"eXIf"):
            out += data[pos:end]
        pos = end
        if ctype == b"IEND":
            break
    path.write_bytes(bytes(out))


class _SpaceBudget:
    """In-process space reservations shared by parallel jobs.

    ``check_space`` alone races: N jobs can each see enough free space and
    then fill the disk together.  A reservation is accounted until the job
    that made it finishes.

    Reservations are keyed by filesystem (``st_dev`` of the nearest
    existing ancestor), not by path: staging and temp on the same disk
    share one budget.  ``reserve_many`` takes all of a job's reservations
    atomically, so a job never blocks on space it reserved itself and
    waiting jobs hold nothing (no lock-ordering deadlock).
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._reserved: dict[object, int] = {}

    @staticmethod
    def _device_key(path: Path) -> object:
        ancestor = Path(path).absolute()
        while not ancestor.exists():
            if ancestor.parent == ancestor:
                break
            ancestor = ancestor.parent
        try:
            return ("dev", os.stat(ancestor).st_dev)
        except OSError:
            return ("path", str(ancestor))

    @contextmanager
    def reserve(self, path: Path, needed: int):
        with self.reserve_many([(path, needed)]):
            yield

    @contextmanager
    def reserve_many(self, items: list[tuple[Path, int]]):
        # Aggregate per filesystem: two directories on one disk draw from
        # the same free space, so their needs add up before checking.
        totals: dict[object, int] = {}
        representative: dict[object, Path] = {}
        for path, needed in items:
            if needed <= 0:
                continue
            key = self._device_key(path)
            totals[key] = totals.get(key, 0) + needed
            representative.setdefault(key, path)
        if not totals:
            yield
            return
        with self._cond:
            while True:
                if abort_requested():
                    raise Interrupted("interruzione richiesta")
                blocked: tuple[Path, int, int] | None = None
                hopeless: tuple[Path, int, int] | None = None
                for key, needed in totals.items():
                    path = representative[key]
                    free = free_space(path)
                    already = self._reserved.get(key, 0)
                    if free - already < needed:
                        blocked = (path, needed, free)
                        if already == 0:
                            # Nobody else is holding space that will be
                            # released: the disk really is too full.
                            hopeless = blocked
                if blocked is None:
                    break
                if hopeless is not None:
                    path, needed, free = hopeless
                    raise OptimizerError(
                        f"spazio temporaneo insufficiente in {path}: servono "
                        f"{human_bytes(needed)}, disponibili "
                        f"{human_bytes(free)}"
                    )
                # Other jobs hold reservations that will be released;
                # waiting is correct, failing the file is not.  This job
                # holds nothing yet, so waiting cannot deadlock.
                self._cond.wait(timeout=0.5)
            for key, needed in totals.items():
                self._reserved[key] = self._reserved.get(key, 0) + needed
        try:
            yield
        finally:
            with self._cond:
                for key, needed in totals.items():
                    left = self._reserved.get(key, 0) - needed
                    if left > 0:
                        self._reserved[key] = left
                    else:
                        self._reserved.pop(key, None)
                self._cond.notify_all()


class Processor:
    def __init__(self, cfg: Config, source: DirSource | ZipSource, records: dict[str, dict]):
        self.cfg = cfg
        self.source = source
        self.records = records
        self.video_sem = threading.Semaphore(max(1, cfg.video_jobs))
        self._space = _SpaceBudget()
        self._hash_cache: dict[str, tuple[int, int, int, int, int, str]] = {}
        self._hash_cache_lock = threading.Lock()

    # ---------- public entry point ----------

    def process(self, entry: Entry) -> Result:
        fingerprint = ""
        try:
            try:
                fingerprint = self.source.fingerprint(entry)
            except Interrupted:
                raise
            except Exception:
                fingerprint = ""
            result = self._process(entry, fingerprint)
        except Interrupted:
            raise
        except (MemoryError, KeyboardInterrupt):
            raise
        except Exception as exc:  # noqa: BLE001 - one file must not kill the run
            result = Result(entry.key, "", "none", "failed", error=str(exc))
        if not result.src_fingerprint:
            result.src_fingerprint = fingerprint
        return result

    def _process(self, entry: Entry, fingerprint: str) -> Result:
        resumed = self._resume_result(entry, fingerprint)
        if resumed is not None:
            return resumed
        if entry.planned_action == "conflict":
            return Result(
                entry.key, "", "none", "failed",
                reason=entry.plan_reason or "collisione",
            )
        if entry.planned_action == "copy" or entry.kind not in ("jpeg", "png", "video"):
            return self._copy(entry, entry.copy_rel, self._copy_operation(entry),
                              reason=entry.plan_reason)
        try:
            return self._convert(entry)
        except (Interrupted, MemoryError, KeyboardInterrupt):
            raise
        except Exception as exc:  # noqa: BLE001 - any per-file failure copies
            reason = str(exc) or exc.__class__.__name__
            try:
                return self._copy(entry, entry.copy_rel, "copy_fallback", reason=reason)
            except (Interrupted, MemoryError, KeyboardInterrupt):
                raise
            except Exception as copy_exc:  # noqa: BLE001 - report, never lose silently
                return Result(
                    entry.key, entry.copy_rel, "copy_fallback", "failed",
                    reason=reason,
                    error=f"impossibile conservare l'originale: {copy_exc}",
                )

    # ---------- resume ----------

    def _source_sha256(self, entry: Entry) -> str:
        digest = hashlib.sha256()
        size = 0
        with self.source.open_entry(entry) as src:
            while True:
                if abort_requested():
                    raise Interrupted("interruzione richiesta")
                block = src.read(1024 * 1024)  # type: ignore[attr-defined]
                if not block:
                    break
                size += len(block)
                if size > entry.size:
                    raise VerificationError("sorgente cresciuta durante la lettura")
                digest.update(block)
        if size != entry.size:
            raise VerificationError("dimensione sorgente cambiata durante la lettura")
        return digest.hexdigest()

    def _resume_result(self, entry: Entry, fingerprint: str) -> Result | None:
        """Skip only a record that still describes this exact file/output."""
        try:
            rec = self.records.get(entry.key)
            if not isinstance(rec, dict):
                return None
            status = rec.get("status")
            operation = rec.get("operation")
            if status not in ("converted", "copied") or not isinstance(operation, str):
                return None
            if entry.planned_action == "conflict":
                return None
            if rec.get("rel") != entry.rel or rec.get("kind") != entry.kind:
                return None
            if rec.get("src_size") != entry.size:
                return None
            if status == "converted":
                expected_dest = entry.primary_rel
                expected_ops = (
                    {"convert_photo_jxl"} if entry.kind in ("jpeg", "png")
                    else {"convert_video_av1"} if entry.kind == "video" else set()
                )
                if operation not in expected_ops:
                    return None
                expected_params = params_for(self.cfg, entry)
            else:
                # A copy was a fallback (missing tools, failed
                # verification, unconvertible kind), not necessarily the
                # wanted outcome: if the current plan converts this file
                # (tools installed since, parameters changed), retry the
                # conversion instead of skipping the copy forever.  The
                # reverse case needs no guard: a converted record is
                # only skipped while params_for still matches exactly.
                if entry.planned_action == "convert":
                    return None
                expected_dest = entry.copy_rel
                if not operation.startswith("copy"):
                    return None
                expected_params = {}
            dest_rel = rec.get("dest_rel")
            if not expected_dest or dest_rel != expected_dest:
                return None
            if rec.get("params_json") != _params_json(expected_params):
                return None
            if not fingerprint or rec.get("src_fingerprint") != fingerprint:
                return None
            src_sha = rec.get("src_sha256")
            if not isinstance(src_sha, str) or not _SHA256_RE.fullmatch(src_sha):
                return None
            # The fingerprint alone is not proof: hash the current source.
            if self._source_sha256(entry) != src_sha:
                return None
            dest_size = rec.get("dest_size")
            dest_sha = rec.get("dest_sha256")
            if not isinstance(dest_size, int) or dest_size < 0:
                return None
            if not isinstance(dest_sha, str) or not _SHA256_RE.fullmatch(dest_sha):
                return None
            dest = self._dest_path(dest_rel)
            info = os.lstat(dest)
            if not stat.S_ISREG(info.st_mode) or info.st_size != dest_size:
                return None
            if sha256_file(dest) != dest_sha:
                return None
            return Result(
                entry.key, dest_rel, "resume_verified", "skipped",
                verification=str(rec.get("verification") or "ok"),
                src_sha256=src_sha, dest_size=dest_size, dest_sha256=dest_sha,
                src_fingerprint=fingerprint,
            )
        except (Interrupted, MemoryError, KeyboardInterrupt):
            raise
        except Exception:
            return None

    # ---------- paths ----------

    def _dest_path(self, rel: str) -> Path:
        if not rel or os.path.isabs(rel):
            raise OptimizerError(f"percorso di destinazione non sicuro: {rel!r}")
        root = self.cfg.output_root.resolve()
        dest = root / Path(rel)
        parent = dest.parent.resolve()
        if not parent.is_relative_to(root):
            raise OptimizerError(f"percorso di destinazione non sicuro: {rel!r}")
        # No symlink component below the output root, even one pointing
        # back inside it: publish must land where the plan says.
        current = root
        for part in Path(rel).parts[:-1]:
            current = current / part
            try:
                info = os.lstat(current)
            except FileNotFoundError:
                break
            except OSError as exc:
                raise OptimizerError(f"destinazione non verificabile: {exc}") from exc
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise OptimizerError(
                    f"componente di destinazione non sicura (symlink o file): {rel!r}"
                )
        return dest

    def _may_replace(self, rel: str) -> bool:
        """Overwrite, or replace exactly the file a previous run recorded."""
        if self.cfg.overwrite:
            return True
        record = (self.cfg.owned_records or {}).get(rel)
        if not isinstance(record, dict):
            return False
        dest_size = record.get("dest_size")
        dest_sha = record.get("dest_sha256")
        if not isinstance(dest_size, int) or not isinstance(dest_sha, str):
            return False
        try:
            dest = self._dest_path(rel)
            info = os.lstat(dest)
        except (OSError, OptimizerError):
            return False
        if not stat.S_ISREG(info.st_mode) or info.st_size != dest_size:
            return False
        # ctime cannot be restored with utime, so a same-size edit with
        # the mtime put back still misses the cache and is re-hashed.
        identity = (
            info.st_dev, info.st_ino, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns,
        )
        with self._hash_cache_lock:
            cached = self._hash_cache.get(rel)
        if cached is not None and cached[:5] == identity:
            return cached[5] == dest_sha
        try:
            digest = sha256_file(dest)
        except (OSError, Interrupted):
            if abort_requested():
                raise
            return False
        with self._hash_cache_lock:
            self._hash_cache[rel] = (*identity, digest)
        return digest == dest_sha

    def _publish(self, tmp: Path, dest_rel: str) -> Path:
        if abort_requested():
            raise Interrupted("interruzione richiesta")
        dest = self._dest_path(dest_rel)
        if abort_requested():
            raise Interrupted("interruzione richiesta")
        publish(tmp, dest, overwrite=self._may_replace(dest_rel))
        return dest

    # ---------- copy ----------

    @staticmethod
    def _copy_operation(entry: Entry) -> str:
        if entry.kind == "json":
            return "copy_json"
        return "copy_unchanged"

    def _copy(
        self,
        entry: Entry,
        dest_rel: str,
        operation: str,
        *,
        reason: str = "",
    ) -> Result:
        if abort_requested():
            raise Interrupted("interruzione richiesta")
        dest = self._dest_path(dest_rel)
        with self._space.reserve(
            self.cfg.staging_dir, entry.size + 4 * 1024 * 1024,
        ):
            check_space(dest.parent, entry.size + 4 * 1024 * 1024)
            try:
                with temp_output(self.cfg.staging_dir, ".part") as tmp:
                    with self.source.open_entry(entry) as src:
                        size, src_sha = stream_copy(src, tmp, expected_size=entry.size)
                    dest_sha = sha256_file(tmp)
                    if src_sha != dest_sha:
                        raise VerificationError(
                            "hash SHA-256 della copia diverso dall'originale"
                        )
                    dest = self._publish(tmp, dest_rel)
            except DestinationExists as exc:
                return Result(entry.key, dest_rel, operation, "failed", error=str(exc))
        set_mtime_ns(dest, entry.mtime_ns)
        verification = "crc+sha256_ok" if self.source.kind == "zip" else "sha256_ok"
        return Result(
            entry.key, dest_rel, operation, "copied",
            verification=verification, reason=reason,
            src_sha256=src_sha, dest_size=size, dest_sha256=dest_sha,
        )

    # ---------- conversion dispatch ----------

    def _convert(self, entry: Entry) -> Result:
        # The video semaphore is taken before materialising: extracting a
        # ZIP member for a job that then waits would waste disk and time.
        if entry.kind == "video":
            with self.video_sem:
                return self._convert_materialised(entry)
        return self._convert_materialised(entry)

    def _convert_materialised(self, entry: Entry) -> Result:
        if entry.kind == "video":
            # Encoded output plus verification headroom; the output must
            # end up smaller than the source to be kept at all.
            staging_needed = entry.size * 2 + 64 * 1024 * 1024
        else:
            staging_needed = entry.size * 3 + 32 * 1024 * 1024
        temp_needed = entry.size + 16 * 1024 * 1024 if self.source.kind == "zip" else 0
        with self._space.reserve_many([
            (self.cfg.staging_dir, staging_needed),
            (self.cfg.temp_dir, temp_needed),
        ]):
            if self.source.kind == "zip":
                # Space is proven before a single byte is extracted.
                check_space(self.cfg.temp_dir, temp_needed)
            check_space(self.cfg.staging_dir, staging_needed)
            with self.source.materialize(entry, self.cfg.temp_dir) as (local, extracted_sha):
                local_size = local.stat().st_size
                if local_size != entry.size:
                    raise VerificationError(
                        f"la sorgente è cambiata durante l'elaborazione "
                        f"({entry.size} -> {local_size} byte)"
                    )
                if entry.kind == "video":
                    return self._convert_video(entry, local, local_size, extracted_sha)
                return self._convert_photo(entry, local, local_size, extracted_sha)

    # ---------- photos ----------

    def _transplant_metadata(self, source: Path, target: Path,
                             before: PhotoMeta | None = None,
                             *, compact: bool = False) -> str:
        """Transplant metadata; return '' or the reason it could not run."""
        if not self.cfg.tools.exiftool_jxl_write:
            return "ExifTool senza scrittura JXL verificata: trapianto non eseguito"
        try:
            cmd = [
                self.cfg.tools.exiftool, "-q", "-q", "-m",
                # Compact XMP (PNG only): the default packet padding alone
                # can make a small PNG's JXL larger than the source.  On
                # JPEG it breaks djxl's byte-identical reconstruction.
                *(["-api", "Compact=1"] if compact else []),
                "-overwrite_original", "-TagsFromFile", _arg_path(source),
                "-all:all",
            ]
            if before is not None and "file:comment" in before.embedded_all and not any(
                key.endswith(":usercomment") for key in before.exif_all
            ):
                cmd.append("-EXIF:UserComment<File:Comment")
            cmd.append(_arg_path(target))
            run_tool(
                cmd,
                timeout=self.cfg.timeout if self.cfg.timeout > 0 else 120,
            )
        except ToolError as exc:
            return f"trapianto metadati fallito: {exc}"
        return ""

    def _convert_photo(self, entry: Entry, local: Path, local_size: int,
                       extracted_sha: str | None = None) -> Result:
        t = self.cfg.tools
        sniffed = _sniff_photo_kind(local)
        if sniffed != entry.kind:
            # Exact magic required: cjxl happily decodes PPM/PGM/EXR, so an
            # unrecognised format renamed .jpg would otherwise convert
            # under false pretences.
            raise OptimizerError(
                f"contenuto {sniffed or 'non riconosciuto'} con estensione "
                f"da {entry.kind}: copia invariata"
            )
        png_info = None
        if entry.kind == "png":
            png_info = png_inspect(local)  # malformed structure: fail-closed
            if png_info.animated:
                raise OptimizerError("PNG animato: conversione non supportata in sicurezza")
            unhandled = unhandled_png_entries(png_info.text_chunks)
            if unhandled:
                keys = ", ".join(sorted(unhandled)[:5])
                raise OptimizerError(
                    "PNG con metadati testuali non conservabili in JPEG XL "
                    f"({keys}): copia invariata"
                )
            if not t.ffmpeg:
                raise OptimizerError("FFmpeg mancante: impossibile verificare i pixel PNG")
        if not t.cjxl or not t.djxl or not t.exiftool:
            raise OptimizerError(t.photo_disabled_reason())
        if entry.kind == "jpeg" and self.cfg.photo_quality < 100 and not t.ffmpeg:
            raise OptimizerError(
                "FFmpeg mancante: impossibile verificare la qualità JPEG"
            )
        if entry.kind == "jpeg" and self.cfg.photo_quality == 100 and not self.cfg.keep_metadata:
            raise OptimizerError(
                "qualità 100 richiede la conservazione dei metadati per la "
                "ricostruzione JPEG byte-identica"
            )
        before = read_photo_meta(t, local, timeout=self.cfg.timeout)
        if (
            entry.kind == "jpeg"
            and not before.icc_sha256
            and any(
                value not in ("1", "1.0", "65535")
                for value in before.color_space_values
            )
        ):
            # Adobe RGB (2) declared only in EXIF, with no ICC profile:
            # stripping or converting would silently reinterpret the
            # colours as sRGB.  65535 (uncalibrated) declares nothing and
            # is what most encoders write; it is not a colour claim.
            raise OptimizerError(
                "JPEG con ColorSpace EXIF "
                f"{', '.join(before.color_space_values)} senza profilo ICC: "
                "copia invariata"
            )
        if entry.kind == "jpeg" and before.secondary_content:
            lossless_kept = self.cfg.photo_quality == 100 and self.cfg.keep_metadata
            if not lossless_kept:
                raise OptimizerError(
                    "JPEG con contenuto secondario ("
                    + ", ".join(before.secondary_content)
                    + "): copia invariata"
                )
        if entry.kind == "png" and png_info is not None:
            problem = png_color_problem(
                local, has_icc=bool(before.icc_sha256), info=png_info,
            )
            if problem:
                raise OptimizerError(problem)
        # The source hash is always recorded.  At q100 it is taken from the
        # byte-identical reconstruction check instead of a second read.
        src_sha = extracted_sha or ""
        if not src_sha and not (entry.kind == "jpeg" and self.cfg.photo_quality == 100):
            src_sha = sha256_file(local)
        orientation = _orientation_from_meta(before)
        qualities = (
            _photo_quality_ladder(self.cfg.photo_quality)
            if entry.kind == "jpeg" else [self.cfg.photo_quality]
        )
        last_error: VerificationError | None = None
        for quality in qualities:
            try:
                return self._encode_photo(
                    entry, local, local_size, before, orientation, quality,
                    src_sha=src_sha,
                )
            except PhotoQualityError as exc:
                last_error = exc
        assert last_error is not None
        raise last_error

    def _encode_photo(
        self, entry: Entry, local: Path, local_size: int,
        before: PhotoMeta, orientation: int, quality: int,
        *, src_sha: str = "",
    ) -> Result:
        t = self.cfg.tools
        with temp_output(self.cfg.staging_dir, ".jxl") as tmp:
            cmd = [
                t.cjxl, _arg_path(local), _arg_path(tmp),
                "-e", str(effective_jxl_effort(self.cfg)),
                "--num_threads=1", "--quiet",
            ]
            if entry.kind == "jpeg":
                if quality == 100:
                    cmd += ["--lossless_jpeg=1"]
                else:
                    cmd += ["--lossless_jpeg=0", "-q", str(quality)]
            else:
                cmd += ["-d", "0"]
            run_tool(cmd, timeout=self.cfg.timeout)

            # A result that is not smaller needs no expensive verification.
            # Stripping may still remove a little metadata, hence the margin.
            encoded_size = tmp.stat().st_size
            margin = 64 * 1024 if not self.cfg.keep_metadata else 0
            if encoded_size >= local_size + margin:
                raise OptimizerError(
                    f"risultato non più piccolo ({human_bytes(encoded_size)} >= "
                    f"{human_bytes(local_size)})"
                )

            # 1. Pixel/quality verification on the JXL as encoded, before
            #    any metadata transplant can make the decoded form unreadable
            #    to FFmpeg (libjxl 0.7 + ExifTool zTXt chunks).
            if entry.kind == "jpeg":
                if quality == 100:
                    src_sha = self._verify_jpeg(local, tmp, src_sha)
                    verification = "lossless-jpeg+metadata+icc"
                else:
                    score = self._verify_jpeg_lossy(local, tmp, before, quality, orientation)
                    verification = (
                        f"visually-lossless(ssim={score:.4f},q={quality})"
                        + ("+metadata" if self.cfg.keep_metadata else "+icc+orientation")
                    )
            else:
                self._verify_png(local, tmp, before)
                verification = (
                    "lossless+metadata+icc" if self.cfg.keep_metadata
                    else "lossless+icc+orientation"
                )

            # 2. Metadata: transplant/strip, then verify what is really there.
            if self.cfg.keep_metadata:
                after = read_photo_meta(t, tmp, timeout=self.cfg.timeout)
                problem = compare_photo_meta(
                    before, after, strict=self.cfg.verify,
                    comment_in_reconstruction=(
                        entry.kind == "jpeg" and quality == 100
                    ),
                )
                comment = before.embedded_all.get("file:comment")
                comment_missing = bool(
                    comment
                    and not (entry.kind == "jpeg" and quality == 100)
                    and comment not in after.canonical.get("usercomment", set())
                )
                transplant_reason = ""
                if problem or comment_missing:
                    transplant_reason = self._transplant_metadata(
                        local, tmp, before, compact=entry.kind == "png",
                    )
                    after = read_photo_meta(t, tmp, timeout=self.cfg.timeout)
                    problem = compare_photo_meta(
                        before, after, strict=self.cfg.verify,
                        comment_in_reconstruction=(
                            entry.kind == "jpeg" and quality == 100
                        ),
                    )
                if comment and not (entry.kind == "jpeg" and quality == 100):
                    kept = after.canonical.get("usercomment", set())
                    if comment not in kept:
                        problem = (problem + "; " if problem else "") + (
                            "commento JPEG non conservato"
                        )
                if problem:
                    detail = f" ({transplant_reason})" if transplant_reason else ""
                    raise VerificationError(f"metadati non conservati: {problem}{detail}")
            else:
                _strip_photo_metadata(t, tmp, orientation, timeout=self.cfg.timeout)
                after = read_photo_meta(t, tmp, timeout=self.cfg.timeout)
                problem = photo_strip_problem(after)
                if problem:
                    raise VerificationError(problem)
                if _orientation_from_meta(after) != orientation:
                    raise VerificationError("orientamento non conservato")
                if after.icc_sha256 != before.icc_sha256 and not (
                    before.icc_is_srgb
                    and (not after.icc_sha256 or after.icc_is_srgb)
                ):
                    raise VerificationError(
                        "profilo ICC non conservato dopo la rimozione metadati"
                    )
            if (
                before.width and before.height
                and after.width and after.height
                and (after.width, after.height) not in (
                    (before.width, before.height),
                    (before.height, before.width),
                )
            ):
                raise VerificationError(
                    f"dimensioni finali {after.width}x{after.height} diverse "
                    f"dall'originale {before.width}x{before.height}"
                )

            # 3. The final file must still decode, and (PNG/q100) the ICC /
            #    byte-identical reconstruction must survive the metadata step.
            self._verify_final_jxl(
                entry, local, tmp, before, quality, src_sha, orientation,
            )

            final_size = tmp.stat().st_size
            if final_size >= local_size:
                raise OptimizerError(
                    f"risultato non più piccolo ({human_bytes(final_size)} >= "
                    f"{human_bytes(local_size)})"
                )
            dest_sha = sha256_file(tmp)
            dest_rel = entry.primary_rel or ""
            dest = self._publish(tmp, dest_rel)
        set_mtime_ns(dest, entry.mtime_ns)
        return Result(
            entry.key, dest_rel, "convert_photo_jxl", "converted",
            verification=verification, dest_size=final_size,
            dest_sha256=dest_sha, src_sha256=src_sha,
        )

    def _check_decoded_icc(self, decoded: Path, before: PhotoMeta) -> None:
        proc = run_tool(
            [self.cfg.tools.exiftool, "-b", "-icc_profile", _arg_path(decoded)],
            timeout=self.cfg.timeout if self.cfg.timeout > 0 else 120,
            text=False,
        )
        got = hashlib.sha256(proc.stdout or b"").hexdigest()
        if got == before.icc_sha256:
            return
        if before.icc_is_srgb:
            # djxl writes its own sRGB ICC blob for an sRGB-encoded JXL;
            # a different blob describing the same sRGB space is the
            # profile preserved, not altered.
            meta = read_photo_meta(
                self.cfg.tools, decoded, timeout=self.cfg.timeout,
            )
            if meta.icc_is_srgb or not meta.icc_sha256:
                return
        raise VerificationError("profilo ICC non conservato nel PNG decodificato")

    def _verify_final_jxl(self, entry: Entry, local: Path, jxl: Path,
                          before: PhotoMeta, quality: int, src_sha: str,
                          orientation: int = 1) -> None:
        """Re-verify pixels/ICC on the final file, after the metadata step.

        The pre-metadata verification proves the encode; this proves the
        ExifTool rewrite did not damage pixels, dimensions or the ICC
        profile.  The FFmpeg-decoder fallback is only for the recognised
        libjxl 0.7 alpha-16 limitation, not for any djxl failure.
        """
        t = self.cfg.tools
        suffix = ".jpg" if entry.kind == "jpeg" and quality == 100 else ".png"
        with temp_output(self.cfg.staging_dir, suffix) as decoded:
            cmd = [t.djxl, _arg_path(jxl), _arg_path(decoded), "--quiet"]
            if suffix == ".png" and before.icc_sha256:
                # Render through the profile, as in the pre-metadata check.
                cmd += ["--color_space=RGB_D65_SRG_Per_SRG"]
            try:
                run_tool(cmd, timeout=self.cfg.timeout)
            except ToolError as exc:
                if (
                    entry.kind != "png"
                    or not t.jxl_decoder
                    or "alpha bit depth" not in str(exc).lower()
                ):
                    raise
                rebuilt = raw_frame_hash(
                    t, t.ffmpeg, jxl,  # type: ignore[arg-type]
                    timeout=self.cfg.timeout,
                )
                original = raw_frame_hash(
                    t, t.ffmpeg, local,  # type: ignore[arg-type]
                    timeout=self.cfg.timeout,
                )
                if rebuilt != original:
                    raise VerificationError(
                        "pixel finali diversi dall'originale dopo i metadati"
                    )
                if before.icc_sha256:
                    self._check_decoded_icc(jxl, before)
                return
            if not decoded.is_file() or decoded.stat().st_size == 0:
                raise VerificationError("JPEG XL finale non decodificabile")
            if suffix == ".jpg":
                if src_sha and sha256_file(decoded) != src_sha:
                    raise VerificationError(
                        "ricostruzione JPEG non più identica dopo i metadati"
                    )
                return
            _strip_png_metadata_chunks(decoded)
            if before.icc_sha256:
                self._check_decoded_icc(decoded, before)
            if entry.kind == "png":
                original = raw_frame_hash(
                    t, t.ffmpeg, local,  # type: ignore[arg-type]
                    timeout=self.cfg.timeout,
                )
                rebuilt = raw_frame_hash(
                    t, t.ffmpeg, decoded,  # type: ignore[arg-type]
                    timeout=self.cfg.timeout,
                )
                if rebuilt != original:
                    raise VerificationError(
                        "pixel finali diversi dall'originale dopo i metadati"
                    )
            elif t.ffmpeg:
                expected = None
                if before.width and before.height:
                    expected = (before.width, before.height)
                    if orientation in (5, 6, 7, 8):
                        expected = (before.height, before.width)
                detail = photo_ssim_detail(
                    t.ffmpeg, local, decoded,
                    timeout=self.cfg.timeout, expected_size=expected,
                )
                if (
                    detail["all"] < SSIM_MIN
                    or detail["channel_min"] < SSIM_CHANNEL_MIN
                    or detail["alpha"] < SSIM_ALPHA_MIN
                    or detail["block_max_diff"] > BLOCK_DIFF_MAX
                ):
                    raise VerificationError(
                        "qualità finale insufficiente dopo i metadati "
                        f"(SSIM {detail['all']:.4f}, canale minimo "
                        f"{detail['channel_min']:.4f}, alpha "
                        f"{detail['alpha']:.4f}, blocco "
                        f"{detail['block_max_diff']:.1f})"
                    )

    def _verify_jpeg(self, local: Path, jxl: Path, known_sha: str = "") -> str:
        with temp_output(self.cfg.staging_dir, ".jpg") as recon:
            run_tool(
                [self.cfg.tools.djxl, _arg_path(jxl), _arg_path(recon), "--quiet"],
                timeout=self.cfg.timeout,
            )
            original = known_sha or sha256_file(local)
            if original != sha256_file(recon):
                raise VerificationError(
                    "la ricostruzione JPEG dal JXL non è identica all'originale"
                )
            return original

    def _verify_jpeg_lossy(self, local: Path, jxl: Path, before: PhotoMeta,
                           quality: int, orientation: int = 1) -> float:
        t = self.cfg.tools
        expected = None
        if before.width and before.height:
            expected = (before.width, before.height)
            if orientation % 180 == 90 or orientation in (5, 6, 7, 8):
                expected = (before.height, before.width)
        # Direct FFmpeg decoding is faster but not color-managed: it reads the
        # JXL's native encoding, which can shift SSIM near the threshold when
        # the source carries an ICC profile. ICC photos keep the sRGB PNG path,
        # so both sides are rendered through the profile.  Residual: libjxl
        # may canonicalise a recognised ICC profile; what is proven is the
        # rendered appearance plus a non-empty original profile, not profile
        # byte identity.
        if t.jxl_decoder and not before.icc_sha256:
            detail = photo_ssim_detail(
                t.ffmpeg, local, jxl,  # type: ignore[arg-type]
                timeout=self.cfg.timeout, expected_size=expected,
            )
        else:
            with temp_output(self.cfg.staging_dir, ".png") as decoded, \
                    temp_output(self.cfg.staging_dir, ".icc") as orig_icc:
                run_tool(
                    [
                        t.djxl, _arg_path(jxl), _arg_path(decoded),
                        "--quiet",
                        "--color_space=RGB_D65_SRG_Per_SRG",
                        "--orig_icc_out", _arg_path(orig_icc),
                    ],
                    timeout=self.cfg.timeout,
                )
                detail = photo_ssim_detail(
                    t.ffmpeg, local, decoded,  # type: ignore[arg-type]
                    timeout=self.cfg.timeout, expected_size=expected,
                )
                if before.icc_sha256 and (
                    not orig_icc.is_file() or orig_icc.stat().st_size == 0
                ):
                    raise VerificationError("profilo ICC non conservato")
        if (
            detail["all"] < SSIM_MIN
            or detail["channel_min"] < SSIM_CHANNEL_MIN
            or detail["alpha"] < SSIM_ALPHA_MIN
            or detail["block_max_diff"] > BLOCK_DIFF_MAX
        ):
            raise PhotoQualityError(
                f"qualità visiva insufficiente a q{quality} "
                f"(SSIM {detail['all']:.4f}, canale minimo "
                f"{detail['channel_min']:.4f}, alpha {detail['alpha']:.4f}, "
                f"blocco {detail['block_max_diff']:.1f}; "
                f"soglie {SSIM_MIN}/{SSIM_CHANNEL_MIN}/{SSIM_ALPHA_MIN}/"
                f"{BLOCK_DIFF_MAX:g})"
            )
        return detail["all"]

    def _verify_png(self, local: Path, jxl: Path, before: PhotoMeta) -> None:
        original = raw_frame_hash(
            self.cfg.tools, self.cfg.tools.ffmpeg, local,  # type: ignore[arg-type]
            timeout=self.cfg.timeout,
        )
        with temp_output(self.cfg.staging_dir, ".png") as decoded:
            try:
                run_tool(
                    [self.cfg.tools.djxl, _arg_path(jxl), _arg_path(decoded), "--quiet"],
                    timeout=self.cfg.timeout,
                )
            except ToolError as exc:
                if (
                    not self.cfg.tools.jxl_decoder
                    or "alpha bit depth" not in str(exc).lower()
                ):
                    raise
                # djxl 0.7 cannot emit 16-bit-alpha PNGs; hash the JXL
                # through FFmpeg's decoder at full RGBA64 depth instead.
                rebuilt = raw_frame_hash(
                    self.cfg.tools, self.cfg.tools.ffmpeg, jxl,  # type: ignore[arg-type]
                    timeout=self.cfg.timeout,
                )
                if original != rebuilt:
                    raise VerificationError(
                        "i pixel RGBA decodificati dal JXL non coincidono con il PNG originale"
                    )
                if before.icc_sha256:
                    self._check_decoded_icc(jxl, before)
                return
            rebuilt = raw_frame_hash(
                self.cfg.tools, self.cfg.tools.ffmpeg, decoded,  # type: ignore[arg-type]
                timeout=self.cfg.timeout,
            )
            if original != rebuilt:
                raise VerificationError(
                    "i pixel RGBA decodificati dal JXL non coincidono con il PNG originale"
                )
            if before.icc_sha256:
                self._check_decoded_icc(decoded, before)

    # ---------- video ----------

    def _convert_video(self, entry: Entry, local: Path, local_size: int,
                       extracted_sha: str | None = None) -> Result:
        t = self.cfg.tools
        if not t.ffmpeg or not t.ffprobe or "libsvtav1" not in t.encoders:
            raise OptimizerError(t.video_disabled_reason())
        if self.cfg.audio_mode == "opus":
            match = _OPUS_BITRATE_RE.fullmatch(self.cfg.opus_bitrate or "")
            if not match:
                raise OptimizerError(
                    f"bitrate Opus non valido: {self.cfg.opus_bitrate!r}"
                )
            value = int(match.group(1))
            suffix = (match.group(2) or "").lower()
            bps = value * (1000 if suffix == "k" else 1_000_000 if suffix == "m" else 1)
            if not 6000 <= bps <= 510_000:
                raise OptimizerError(
                    f"bitrate Opus fuori intervallo: {self.cfg.opus_bitrate!r}"
                )
        src_sha = extracted_sha or sha256_file(local)
        before = ffprobe_json(t, local, timeout=self.cfg.timeout)
        streams = before.get("streams") or []
        for s in streams:
            # Data/unknown tracks (camera timecode tmcd and friends) cannot
            # live in Matroska, and FFmpeg can deadlock instead of failing
            # when asked to map them there: copy the file unchanged.
            if s.get("codec_type") not in (
                "video", "audio", "subtitle", "attachment",
            ) or s.get("codec_name") in (None, "", "unknown"):
                raise OptimizerError(
                    f"traccia {s.get('codec_type')}/"
                    f"{s.get('codec_name') or 'unknown'} "
                    "non conservabile in Matroska: copia invariata"
                )
        videos = [s for s in streams if s.get("codec_type") == "video"]
        if not videos:
            raise OptimizerError("nessuna traccia video rilevata")
        if len(videos) > 1:
            raise OptimizerError("video con più tracce video: conversione non sicura")
        video = videos[0]
        if video.get("codec_name") in SKIP_ALREADY_COMPRESSED:
            raise OptimizerError(
                f"codec {video.get('codec_name')} già efficiente: copia invariata"
            )
        disposition = video.get("disposition") or {}
        if disposition.get("attached_pic"):
            raise OptimizerError("traccia video usata come copertina: copia invariata")
        field_order = str(video.get("field_order") or "unknown")
        if field_order not in ("unknown", "progressive"):
            raise OptimizerError(
                "video interlacciato: conversione non sicura, copia invariata"
            )
        if field_order == "unknown" and video.get("codec_name") in {
            "mpeg1video", "mpeg2video", "dvvideo", "vc1", "wmv3", "rv40",
            "mjpeg",
        }:
            raise OptimizerError(
                "ordine dei campi sconosciuto su codec tipicamente "
                "interlacciato: copia invariata"
            )
        rotation = 0
        for item in video.get("side_data_list") or []:
            if not isinstance(item, dict):
                raise VerificationError("side_data video malformati")
            kind = str(item.get("side_data_type", "")).lower()
            if any(marker in kind for marker in (
                "dovi", "dolby vision", "spherical", "stereo 3d",
                "hdr dynamic", "hdr10+", "smpte2094", "film grain",
            )):
                raise OptimizerError(
                    f"side data non conservabile ({item.get('side_data_type')}): "
                    "copia invariata"
                )
            if "rotation" in item:
                try:
                    rotation = int(round(float(item["rotation"])))
                except (TypeError, ValueError) as exc:
                    raise VerificationError("rotazione video malformata") from exc
            matrix = item.get("displaymatrix")
            if isinstance(matrix, str):
                numbers = [int(x) for x in re.findall(r"-?\d+", matrix)]
                if len(numbers) >= 9:
                    # Display matrix rows are (a,b,tx / c,d,ty / ...): a
                    # negative determinant is a flip, which baking rotation
                    # alone cannot reproduce.
                    determinant = numbers[0] * numbers[4] - numbers[1] * numbers[3]
                    if determinant < 0:
                        raise OptimizerError(
                            "video con flip nella display matrix: copia invariata"
                        )
        if rotation % 90 != 0:
            raise OptimizerError(
                f"rotazione video non multipla di 90° ({rotation}): copia invariata"
            )
        if not self.cfg.keep_metadata:
            for chapter in before.get("chapters") or []:
                tags = chapter.get("tags") or {}
                extra = [k for k in tags if str(k).lower() != "title"]
                if extra:
                    raise OptimizerError(
                        "capitoli con metadati non rimovibili in sicurezza "
                        f"({', '.join(sorted(map(str, extra))[:4])}): copia invariata"
                    )
        audio = [s for s in streams if s.get("codec_type") == "audio"]
        if self.cfg.audio_mode == "opus":
            if not t.opus_ready:
                raise OptimizerError("encoder libopus non disponibile")
            for s in audio:
                try:
                    channels = int(s.get("channels") or 0)
                except (TypeError, ValueError) as exc:
                    raise VerificationError("canali audio malformati") from exc
                if channels > 8:
                    raise OptimizerError(
                        f"audio a {channels} canali non supportato da Opus"
                    )
        subtitle_codecs = [
            str(s.get("codec_name") or "") for s in streams
            if s.get("codec_type") == "subtitle"
        ]
        if self.cfg.verify:
            # A source that is already damaged is copied, not "repaired"
            # into a converted file that claims to be complete.
            deep_decode_video(
                t.ffmpeg, local, timeout=self.cfg.timeout,
                subtitle_codecs=subtitle_codecs,
            )
        with temp_output(self.cfg.staging_dir, ".mkv") as tmp:
            tags = (before.get("format") or {}).get("tags") or {}
            cmd = self._video_command(local, tmp, video, streams, audio, tags)
            run_tool(cmd, timeout=self.cfg.timeout)
            final_size = tmp.stat().st_size
            if final_size >= local_size:
                raise OptimizerError(
                    f"risultato non più piccolo ({human_bytes(final_size)} >= "
                    f"{human_bytes(local_size)})"
                )
            after = ffprobe_json(t, tmp, timeout=self.cfg.timeout)
            problem = compare_video(
                before, after,
                audio_mode=self.cfg.audio_mode,
                ffmpeg=t.ffmpeg,
                ffprobe=t.ffprobe,
                source_path=local,
                output_path=tmp,
                keep_metadata=self.cfg.keep_metadata,
                timeout=self.cfg.timeout,
                opus_bitrate=self.cfg.opus_bitrate,
                rotation_baked=rotation % 360 != 0,
            )
            if problem:
                raise VerificationError(f"verifica video fallita: {problem}")
            if self.cfg.verify:
                deep_decode_video(
                    t.ffmpeg, tmp, timeout=self.cfg.timeout,
                    subtitle_codecs=subtitle_codecs,
                )
            dest_sha = sha256_file(tmp)
            dest_rel = entry.primary_rel or ""
            dest = self._publish(tmp, dest_rel)
        set_mtime_ns(dest, entry.mtime_ns)
        return Result(
            entry.key, dest_rel, "convert_video_av1", "converted",
            verification=(
                "streams+metadata+decode" if self.cfg.keep_metadata
                else "streams+technical+decode"
            ),
            dest_size=final_size, dest_sha256=dest_sha, src_sha256=src_sha,
        )

    def _video_command(
        self, local: Path, tmp: Path, video: dict, streams: list[dict],
        audio: list[dict], global_tags: dict,
    ) -> list[str]:
        t = self.cfg.tools
        metadata = ["-map_metadata", "0"]
        if not self.cfg.keep_metadata:
            for key in global_tags:
                if not _METADATA_KEY_RE.fullmatch(str(key)):
                    raise OptimizerError(
                        f"chiave metadato non rimovibile in sicurezza: {key!r}"
                    )
                metadata += ["-metadata", f"{key}="]
            allowed_stream = {"language", "title", "filename", "mimetype",
                              "handler_name", "encoder", "duration"}
            for stream in streams:
                index = stream.get("index")
                for key in (stream.get("tags") or {}):
                    lowered = str(key).lower()
                    if lowered in allowed_stream or lowered.startswith(
                        ("bps", "number_of_", "_statistics")
                    ):
                        continue
                    if not _METADATA_KEY_RE.fullmatch(str(key)):
                        raise OptimizerError(
                            f"chiave metadato di traccia non rimovibile: {key!r}"
                        )
                    metadata += [f"-metadata:s:{index}", f"{key}="]
        # Explicit per-stream maps (never "-map 0": a data/unknown track
        # slipping through would hang or break the Matroska muxer).
        maps: list[str] = []
        for stream in streams:
            index = stream.get("index")
            if not isinstance(index, int) or index < 0:
                raise OptimizerError("indice traccia video non valido")
            maps += ["-map", f"0:{index}"]
        cmd = [
            t.ffmpeg, "-hide_banner", "-v", "error", "-nostdin", "-xerror",
            "-protocol_whitelist", "file", "-i", _arg_path(local),
            *maps,
            *metadata,
            "-map_chapters", "0",
            "-c", "copy",
            # Keep the original timestamps: the default CFR conversion drops
            # frames from slightly variable phone videos.
            "-fps_mode", "passthrough",
            "-c:v", "libsvtav1",
            "-crf", str(self.cfg.crf),
            "-preset", str(effective_svt_preset(self.cfg)),
        ]
        pix_fmt = video.get("pix_fmt")
        if pix_fmt and pix_fmt != "unknown":
            if not _PIX_FMT_RE.fullmatch(str(pix_fmt)):
                raise OptimizerError(f"pix_fmt non valido: {pix_fmt!r}")
            cmd += ["-pix_fmt", str(pix_fmt)]
        # Frame-level colour tags are what libsvtav1 actually reads; the
        # matching output options are ignored for these files.
        params = []
        for field_name, param in (
            ("color_primaries", "color_primaries"),
            ("color_transfer", "color_trc"),
            ("color_space", "colorspace"),
            ("color_range", "range"),
        ):
            value = video.get(field_name)
            if value and value != "unknown":
                if str(value) not in _SETPARAMS_VALUES[field_name]:
                    raise OptimizerError(
                        f"valore colore {field_name} non valido: {value!r}"
                    )
                params.append(f"{param}={value}")
        if params:
            cmd += ["-vf", "setparams=" + ":".join(params)]
        if self.cfg.audio_mode == "opus":
            if not _OPUS_BITRATE_RE.fullmatch(self.cfg.opus_bitrate or ""):
                raise OptimizerError(
                    f"bitrate Opus non valido: {self.cfg.opus_bitrate!r}"
                )
            cmd += ["-c:a", "libopus", "-b:a", self.cfg.opus_bitrate]
        else:
            cmd += ["-c:a", "copy"]
        subs = [s for s in streams if s.get("codec_type") == "subtitle"]
        for idx, sub in enumerate(subs):
            codec = "srt" if sub.get("codec_name") == "mov_text" else "copy"
            cmd += [f"-c:s:{idx}", codec]
        cmd += ["-y", "-f", "matroska", _arg_path(tmp)]
        return cmd


def _png_is_animated(path: Path) -> bool:
    """True for APNG; malformed PNG structure raises (fail-closed)."""
    return png_inspect(path).animated


_STAGING_RE = re.compile(r"\.opt-staging-([0-9a-f]{32})")
_RUN_ID_RE = re.compile(r"[A-Za-z0-9_.\-]{1,128}")


def _staging_marker_run_id(marker: Path) -> str | None:
    try:
        with open(marker, "rb") as f:
            raw = f.read(4097)
    except OSError:
        return None
    if len(raw) > 4096:
        return None
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    if not text:
        return None
    if text.startswith("{"):
        try:
            doc = json.loads(text)
        except json.JSONDecodeError:
            return None
        run_id = doc.get("run_id") if isinstance(doc, dict) else None
        return run_id if isinstance(run_id, str) and _RUN_ID_RE.fullmatch(run_id) else None
    for line in text.splitlines():
        line = line.strip()
        if line.lower().startswith("run_id="):
            value = line.split("=", 1)[1].strip()
            return value if _RUN_ID_RE.fullmatch(value) else None
    return text if _RUN_ID_RE.fullmatch(text) else None


def cleanup_stale_staging(
    output_root: Path, current_run_id: str | None = None,
) -> list[Path]:
    """Remove stale ``.opt-staging-<hex32>`` directories, prudently.

    A directory is removed only when it is not a symlink, its marker is a
    regular file whose run id equals the hex suffix of the directory name
    (exactly how real staging directories are created), and either it is
    older than 24 hours or its run id is not the current one.  Without a
    current run id only the age rule applies, so a concurrent run is
    never disturbed.  Returns the removed paths.
    """
    removed: list[Path] = []
    try:
        children = list(output_root.iterdir())
    except OSError:
        return removed
    now = time.time()
    for child in children:
        match = _STAGING_RE.fullmatch(child.name)
        if not match:
            continue
        try:
            info = os.lstat(child)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                continue
            marker = child / ".opt-staging"
            marker_info = os.lstat(marker)
            if stat.S_ISLNK(marker_info.st_mode) or not stat.S_ISREG(marker_info.st_mode):
                continue
            run_id = _staging_marker_run_id(marker)
            if run_id is None or run_id != match.group(1):
                # Not a staging directory this tool created: a planted or
                # hand-made marker must not authorise recursive deletion.
                continue
            age = now - max(info.st_mtime, marker_info.st_mtime)
            stale = age > 24 * 3600 or (
                current_run_id is not None and run_id != current_run_id
            )
            if not stale:
                continue
            # Re-check identity immediately before removal: never rmtree a
            # symlink swapped in after the checks above.
            again = os.lstat(child)
            if (
                stat.S_ISLNK(again.st_mode)
                or (again.st_dev, again.st_ino) != (info.st_dev, info.st_ino)
            ):
                continue
            shutil.rmtree(child)
            removed.append(child)
        except OSError:
            continue
    return removed
