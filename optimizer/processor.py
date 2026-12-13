"""Transactional per-file processing: convert, independently verify, or copy."""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import shutil
import tempfile
import threading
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
    human_bytes,
    publish,
    run_tool,
    set_mtime_ns,
    sha256_file,
    stream_copy,
    temp_output,
)
from .verify import (
    PhotoMeta,
    compare_photo_meta,
    compare_video,
    deep_decode_video,
    ffprobe_json,
    photo_ssim,
    raw_frame_hash,
    read_photo_meta,
    unhandled_png_text_chunks,
)

PNG_SIG = b"\x89PNG\r\n\x1a\n"
SKIP_ALREADY_COMPRESSED = {"av1", "hevc", "vp9"}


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


def params_for(cfg: Config, entry: Entry) -> dict:
    if entry.kind == "jpeg":
        return {
            "codec": "jxl", "quality": cfg.photo_quality,
            "lossless_jpeg": cfg.photo_quality == 100,
            "keep_metadata": cfg.keep_metadata, "effort": cfg.jxl_effort,
        }
    if entry.kind == "png":
        return {
            "codec": "jxl", "lossless": True,
            "keep_metadata": cfg.keep_metadata, "effort": cfg.jxl_effort,
        }
    if entry.kind == "video":
        return {
            "codec": "av1", "crf": cfg.crf, "preset": cfg.preset,
            "audio_mode": cfg.audio_mode, "opus_bitrate": cfg.opus_bitrate,
            "keep_metadata": cfg.keep_metadata,
            "container": "mkv",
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


def _orientation_from_meta(meta: PhotoMeta) -> int:
    for value in meta.canonical.get("orientation", ()):
        try:
            number = int(float(value))
        except ValueError:
            continue
        if 1 <= number <= 8:
            return number
    return 1


def _strip_photo_metadata(tools: Tools, path: Path, orientation: int) -> None:
    """Remove container metadata; ICC lives in the codestream and is untouched."""
    if not tools.exiftool:
        raise OptimizerError("ExifTool non disponibile: impossibile rimuovere i metadati")
    cmd = [
        tools.exiftool, "-q", "-q", "-m", "-overwrite_original",
        "-all=", "--icc_profile:all",
    ]
    if orientation != 1:
        cmd.append(f"-Orientation#={orientation}")
    cmd.append(str(path))
    run_tool(cmd, timeout=120)


class Processor:
    def __init__(self, cfg: Config, source: DirSource | ZipSource, records: dict[str, dict]):
        self.cfg = cfg
        self.source = source
        self.records = records
        self.video_sem = threading.Semaphore(max(1, cfg.video_jobs))

    # ---------- public entry point ----------

    def process(self, entry: Entry) -> Result:
        try:
            resumed = self._resume_result(entry)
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
            except Interrupted:
                raise
            except (OptimizerError, ToolError, VerificationError, OSError) as exc:
                reason = str(exc)
                try:
                    return self._copy(
                        entry, entry.copy_rel, "copy_fallback", reason=reason,
                    )
                except Interrupted:
                    raise
                except Exception as copy_exc:  # noqa: BLE001 - report, never lose silently
                    return Result(
                        entry.key, entry.copy_rel, "copy_fallback", "failed",
                        reason=reason,
                        error=f"impossibile conservare l'originale: {copy_exc}",
                    )
        except Interrupted:
            raise
        except Exception as exc:  # noqa: BLE001
            return Result(entry.key, "", "none", "failed", error=str(exc))

    # ---------- resume ----------

    def _resume_result(self, entry: Entry) -> Result | None:
        rec = self.records.get(entry.key)
        if not rec or rec.get("status") not in ("converted", "copied"):
            return None
        operation = rec.get("operation") or ""
        expected = {} if operation.startswith("copy") else params_for(self.cfg, entry)
        if rec.get("params_json") != _params_json(expected):
            return None
        try:
            fingerprint = self.source.fingerprint(entry)
        except OSError:
            return None
        if rec.get("src_fingerprint") != fingerprint:
            return None
        dest_rel = rec.get("dest_rel") or ""
        if not dest_rel:
            return None
        try:
            dest = self._dest_path(dest_rel)
            if not dest.is_file():
                return None
            if dest.stat().st_size != rec.get("dest_size"):
                return None
            if sha256_file(dest) != rec.get("dest_sha256"):
                return None
        except OSError:
            return None
        return Result(
            entry.key, dest_rel, "resume_verified", "skipped",
            verification=rec.get("verification") or "ok",
            src_sha256=rec.get("src_sha256") or "",
            dest_size=rec.get("dest_size"),
            dest_sha256=rec.get("dest_sha256") or "",
        )

    # ---------- paths ----------

    def _dest_path(self, rel: str) -> Path:
        root = self.cfg.output_root.resolve()
        dest = root / Path(rel)
        parent = dest.parent.resolve()
        if not parent.is_relative_to(root):
            raise OptimizerError(f"percorso di destinazione non sicuro: {rel!r}")
        return dest

    def _may_replace(self, rel: str) -> bool:
        return self.cfg.overwrite or rel in self.cfg.owned_paths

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
        check_space(dest.parent, entry.size + 16 * 1024 * 1024)
        try:
            with temp_output(self.cfg.staging_dir, ".part") as tmp:
                with self.source.open_entry(entry) as src:
                    size, src_sha = stream_copy(src, tmp, expected_size=entry.size)
                dest_sha = sha256_file(tmp)
                if src_sha != dest_sha:
                    raise VerificationError(
                        "hash SHA-256 della copia diverso dall'originale"
                    )
                publish(tmp, dest, overwrite=self._may_replace(dest_rel))
            set_mtime_ns(dest, entry.mtime_ns)
            verification = "crc+sha256_ok" if self.source.kind == "zip" else "sha256_ok"
            return Result(
                entry.key, dest_rel, operation, "copied",
                verification=verification, reason=reason,
                src_sha256=src_sha, dest_size=size, dest_sha256=dest_sha,
            )
        except DestinationExists as exc:
            return Result(entry.key, dest_rel, operation, "failed", error=str(exc))

    # ---------- conversion dispatch ----------

    def _convert(self, entry: Entry) -> Result:
        with self.source.materialize(entry, self.cfg.temp_dir) as (local, extracted_sha):
            local_size = local.stat().st_size
            if local_size != entry.size:
                raise VerificationError(
                    f"la sorgente è cambiata durante l'elaborazione "
                    f"({entry.size} -> {local_size} byte)"
                )
            if entry.kind == "video":
                return self._convert_video(entry, local, local_size)
            return self._convert_photo(entry, local, local_size)

    # ---------- photos ----------

    def _transplant_metadata(self, source: Path, target: Path) -> None:
        if not self.cfg.tools.exiftool_jxl_write:
            return
        try:
            run_tool(
                [
                    self.cfg.tools.exiftool, "-q", "-q", "-m",
                    "-overwrite_original", "-TagsFromFile", str(source),
                    "-all:all", str(target),
                ],
                timeout=120,
            )
        except ToolError:
            pass

    def _convert_photo(self, entry: Entry, local: Path, local_size: int) -> Result:
        t = self.cfg.tools
        if entry.kind == "png" and _png_is_animated(local):
            raise OptimizerError("PNG animato: conversione non supportata in sicurezza")
        if entry.kind == "png":
            unhandled = unhandled_png_text_chunks(local)
            if unhandled:
                keys = ", ".join(sorted(unhandled)[:5])
                raise OptimizerError(
                    "PNG con metadati testuali non conservabili in JPEG XL "
                    f"({keys}): copia invariata"
                )
        if entry.kind == "png" and not t.ffmpeg:
            raise OptimizerError("FFmpeg mancante: impossibile verificare i pixel PNG")
        if not t.cjxl or not t.djxl or not t.exiftool:
            raise OptimizerError(t.photo_disabled_reason())

        needed = local_size * 2 + 32 * 1024 * 1024
        check_space(self.cfg.staging_dir, needed)
        if self.source.kind == "zip":
            check_space(self.cfg.temp_dir, local_size + 16 * 1024 * 1024)

        if entry.kind == "jpeg" and self.cfg.photo_quality < 100 and not t.ffmpeg:
            raise OptimizerError(
                "FFmpeg mancante: impossibile verificare la qualità JPEG"
            )
        if entry.kind == "jpeg" and self.cfg.photo_quality == 100 and not self.cfg.keep_metadata:
            raise OptimizerError(
                "qualità 100 richiede la conservazione dei metadati per la "
                "ricostruzione JPEG byte-identica"
            )
        before = read_photo_meta(t, local)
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
                )
            except PhotoQualityError as exc:
                last_error = exc
        assert last_error is not None
        raise last_error

    def _encode_photo(
        self, entry: Entry, local: Path, local_size: int,
        before: PhotoMeta, orientation: int, quality: int,
    ) -> Result:
        t = self.cfg.tools
        with temp_output(self.cfg.staging_dir, ".jxl") as tmp:
            cmd = [
                t.cjxl, str(local), str(tmp),
                "-e", str(self.cfg.jxl_effort),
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

            if self.cfg.keep_metadata:
                after = read_photo_meta(t, tmp)
                problem = compare_photo_meta(before, after, strict=self.cfg.verify)
                if problem:
                    self._transplant_metadata(local, tmp)
                    after = read_photo_meta(t, tmp)
                    problem = compare_photo_meta(before, after, strict=self.cfg.verify)
                if problem:
                    raise VerificationError(f"metadati non conservati: {problem}")
            else:
                _strip_photo_metadata(t, tmp, orientation)
                after = read_photo_meta(t, tmp)
                left = {
                    key: values for key, values in after.canonical.items()
                    if key != "orientation"
                }
                if left:
                    raise VerificationError(
                        "metadati personali ancora presenti: "
                        + ", ".join(sorted(left)[:8])
                    )
                if after.xmp_present:
                    raise VerificationError("pacchetto XMP ancora presente")
                if _orientation_from_meta(after) != orientation:
                    raise VerificationError("orientamento non conservato")

            if entry.kind == "jpeg":
                if quality == 100:
                    self._verify_jpeg(local, tmp)
                    verification = "lossless-jpeg+metadata+icc"
                else:
                    score = self._verify_jpeg_lossy(local, tmp, before, quality)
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

            final_size = tmp.stat().st_size
            if final_size >= local_size:
                raise OptimizerError(
                    f"risultato non più piccolo ({human_bytes(final_size)} >= "
                    f"{human_bytes(local_size)})"
                )
            dest_sha = sha256_file(tmp)
            dest = self._dest_path(entry.primary_rel or "")  # type: ignore[arg-type]
            publish(tmp, dest, overwrite=self._may_replace(entry.primary_rel or ""))
        set_mtime_ns(dest, entry.mtime_ns)
        return Result(
            entry.key, entry.primary_rel or "", "convert_photo_jxl", "converted",
            verification=verification, dest_size=final_size,
            dest_sha256=dest_sha, src_sha256=sha256_file(local) if entry.kind == "jpeg" else "",
        )

    def _verify_jpeg(self, local: Path, jxl: Path) -> None:
        with temp_output(self.cfg.staging_dir, ".jpg") as recon:
            run_tool(
                [
                    self.cfg.tools.djxl, str(jxl), str(recon),
                    "--output_format", "jpg", "--quiet",
                ],
                timeout=self.cfg.timeout,
            )
            original = sha256_file(local)
            rebuilt = sha256_file(recon)
            if original != rebuilt:
                raise VerificationError(
                    "la ricostruzione JPEG dal JXL non è identica all'originale"
                )

    def _verify_jpeg_lossy(self, local: Path, jxl: Path, before, quality: int) -> float:
        t = self.cfg.tools
        # Direct FFmpeg decoding is faster but not color-managed: it reads the
        # JXL's native encoding, which can shift SSIM near the threshold when
        # the source carries an ICC profile. ICC photos keep the sRGB PNG path.
        if t.jxl_decoder and not before.icc_sha256:
            score = photo_ssim(
                t.ffmpeg, local, jxl,  # type: ignore[arg-type]
            )
        else:
            with temp_output(self.cfg.staging_dir, ".png") as decoded, \
                    temp_output(self.cfg.staging_dir, ".icc") as orig_icc:
                # Decode to display-referred sRGB so SSIM sees the rendered
                # colors; libjxl re-encodes ICC profiles in its own color
                # encoding, so the original profile is only available through
                # --orig_icc_out.
                run_tool(
                    [
                        t.djxl, str(jxl), str(decoded),
                        "--output_format", "png", "--quiet",
                        "--color_space=RGB_D65_SRG_Per_SRG",
                        "--orig_icc_out", str(orig_icc),
                    ],
                    timeout=self.cfg.timeout,
                )
                score = photo_ssim(
                    t.ffmpeg, local, decoded,  # type: ignore[arg-type]
                )
                # libjxl may canonicalize a recognized profile (for example the
                # phone's own sRGB) while keeping its color meaning; the sRGB
                # SSIM above is what proves the rendered appearance. Byte
                # equality is only possible for profiles libjxl stores verbatim.
                if before.icc_sha256 and (
                    not orig_icc.is_file() or orig_icc.stat().st_size == 0
                ):
                    raise VerificationError("profilo ICC non conservato")
        if score < SSIM_MIN:
            raise PhotoQualityError(
                f"qualità visiva insufficiente a q{quality} "
                f"(SSIM {score:.4f} < {SSIM_MIN})"
            )
        return score

    def _verify_png(self, local: Path, jxl: Path, before) -> None:
        with temp_output(self.cfg.staging_dir, ".png") as decoded:
            run_tool(
                [
                    self.cfg.tools.djxl, str(jxl), str(decoded),
                    "--output_format", "png", "--quiet",
                ],
                timeout=self.cfg.timeout,
            )
            original = raw_frame_hash(self.cfg.tools, self.cfg.tools.ffmpeg, local)  # type: ignore[arg-type]
            rebuilt = raw_frame_hash(self.cfg.tools, self.cfg.tools.ffmpeg, decoded)  # type: ignore[arg-type]
            if original != rebuilt:
                raise VerificationError(
                    "i pixel RGBA decodificati dal JXL non coincidono con il PNG originale"
                )
            if before.icc_sha256:
                proc = run_tool(
                    [self.cfg.tools.exiftool, "-b", "-icc_profile", str(decoded)],
                    timeout=120, text=False,
                )
                got = hashlib.sha256(proc.stdout or b"").hexdigest()
                if got != before.icc_sha256:
                    raise VerificationError("profilo ICC non conservato nel PNG decodificato")

    # ---------- video ----------

    def _convert_video(self, entry: Entry, local: Path, local_size: int) -> Result:
        t = self.cfg.tools
        if not t.ffmpeg or not t.ffprobe or "libsvtav1" not in t.encoders:
            raise OptimizerError(t.video_disabled_reason())
        with self.video_sem:
            check_space(self.cfg.staging_dir, local_size * 2 + 256 * 1024 * 1024)
            if self.source.kind == "zip":
                check_space(self.cfg.temp_dir, local_size + 32 * 1024 * 1024)
            before = ffprobe_json(t, local)
            streams = before.get("streams") or []
            videos = [s for s in streams if s.get("codec_type") == "video"]
            if not videos:
                raise OptimizerError("nessuna traccia video rilevata")
            if len(videos) > 1:
                raise OptimizerError("video con più tracce video: conversione non sicura")
            if videos[0].get("codec_name") in SKIP_ALREADY_COMPRESSED:
                raise OptimizerError(
                    f"codec {videos[0].get('codec_name')} già efficiente: copia invariata"
                )
            if videos[0].get("disposition", {}).get("attached_pic"):
                raise OptimizerError("traccia video usata come copertina: copia invariata")
            field_order = str(videos[0].get("field_order") or "unknown")
            if field_order not in ("unknown", "progressive"):
                raise OptimizerError(
                    "video interlacciato: conversione non sicura, copia invariata"
                )
            if any(
                "dovi" in str(s.get("side_data_type", "")).lower()
                or "dolby vision" in str(s.get("side_data_type", "")).lower()
                for s in (videos[0].get("side_data_list") or [])
            ):
                raise OptimizerError(
                    "Dolby Vision: conversione non sicura, copia invariata"
                )

            audio = [s for s in streams if s.get("codec_type") == "audio"]
            if self.cfg.audio_mode == "opus":
                if not t.opus_ready:
                    raise OptimizerError("encoder libopus non disponibile")
                for s in audio:
                    if int(s.get("channels") or 0) > 8:
                        raise OptimizerError(
                            f"audio a {s.get('channels')} canali non supportato da Opus"
                        )

            with temp_output(self.cfg.staging_dir, ".mkv") as tmp:
                tags = (before.get("format") or {}).get("tags") or {}
                cmd = self._video_command(
                    local, tmp, videos[0], streams, audio, tags,
                )
                run_tool(cmd, timeout=self.cfg.timeout)
                after = ffprobe_json(t, tmp)
                problem = compare_video(
                    before, after,
                    audio_mode=self.cfg.audio_mode,
                    ffmpeg=t.ffmpeg,
                    source_path=local,
                    output_path=tmp,
                    keep_metadata=self.cfg.keep_metadata,
                )
                if problem:
                    raise VerificationError(f"verifica video fallita: {problem}")
                if self.cfg.verify:
                    deep_decode_video(t.ffmpeg, tmp)
                final_size = tmp.stat().st_size
                if final_size >= local_size:
                    raise OptimizerError(
                        f"risultato non più piccolo ({human_bytes(final_size)} >= "
                        f"{human_bytes(local_size)})"
                    )
                dest_sha = sha256_file(tmp)
                dest_rel = entry.primary_rel or ""
                dest = self._dest_path(dest_rel)
                publish(tmp, dest, overwrite=self._may_replace(dest_rel))
        set_mtime_ns(dest, entry.mtime_ns)
        return Result(
            entry.key, dest_rel, "convert_video_av1", "converted",
            verification=(
                "streams+metadata+decode" if self.cfg.keep_metadata
                else "streams+technical+decode"
            ),
            dest_size=final_size, dest_sha256=dest_sha,
        )

    def _video_command(
        self, local: Path, tmp: Path, video: dict, streams: list[dict],
        audio: list[dict], global_tags: dict,
    ) -> list[str]:
        t = self.cfg.tools
        metadata = ["-map_metadata", "0"]
        if not self.cfg.keep_metadata:
            for key in global_tags:
                metadata += ["-metadata", f"{key}="]
        cmd = [
            t.ffmpeg, "-hide_banner", "-v", "error", "-nostdin",
            "-i", str(local),
            "-map", "0",
            *metadata,
            "-map_chapters", "0",
            "-c", "copy",
            # Keep the original timestamps: the default CFR conversion drops
            # frames from slightly variable phone videos.
            "-fps_mode", "passthrough",
            "-c:v", "libsvtav1",
            "-crf", str(self.cfg.crf),
            "-preset", str(self.cfg.preset),
        ]
        pix_fmt = video.get("pix_fmt")
        if pix_fmt and pix_fmt != "unknown":
            cmd += ["-pix_fmt", pix_fmt]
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
                params.append(f"{param}={value}")
        if params:
            cmd += ["-vf", "setparams=" + ":".join(params)]
        if self.cfg.audio_mode == "opus":
            cmd += ["-c:a", "libopus", "-b:a", self.cfg.opus_bitrate]
        else:
            cmd += ["-c:a", "copy"]
        subs = [s for s in streams if s.get("codec_type") == "subtitle"]
        for idx, sub in enumerate(subs):
            codec = "srt" if sub.get("codec_name") == "mov_text" else "copy"
            cmd += [f"-c:s:{idx}", codec]
        cmd += ["-y", "-f", "matroska", str(tmp)]
        return cmd


def _png_is_animated(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            if f.read(8) != PNG_SIG:
                return False
            while True:
                header = f.read(8)
                if len(header) < 8:
                    return False
                length = int.from_bytes(header[:4], "big")
                ctype = header[4:8]
                if ctype == b"acTL":
                    return True
                if ctype == b"IDAT":
                    return False
                if length > (1 << 31):
                    return False
                f.seek(length + 4, os.SEEK_CUR)
    except OSError:
        return False


def cleanup_stale_staging(output_root: Path) -> None:
    try:
        for child in output_root.iterdir():
            if (child.is_dir() and child.name.startswith(".opt-staging-")
                    and (child / ".opt-staging").is_file()):
                shutil.rmtree(child, ignore_errors=True)
    except OSError:
        pass
