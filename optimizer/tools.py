"""Detection of the external tools and of their actual capabilities.

Presence of a binary is not enough: old tool versions may lack the options
this program passes (the classic case is libjxl 0.7 from Ubuntu 24.04, whose
``djxl`` has no ``--output_format`` and whose ``cjxl`` effort stops at 9).
``detect_tools`` therefore probes versions and the exact options used, and
``photo_ready``/``video_ready`` only claim a conversion path that the
installed tools can really execute. Anything unverified degrades to the
safe copy fallback with an explicit reason instead of failing file by file.

Capability fields are tri-state: ``None`` means "not probed" (a ``Tools``
built by hand asserts its binaries are usable), while ``detect_tools``
always fills them with a real ``True``/``False`` verdict.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass, field

# ExifTool gained JXL write support in 12.23; below that, metadata
# transplant/strip on .jxl files cannot be trusted.
EXIFTOOL_MIN_VERSION = (12, 23)
# Highest effort the CLI/GUI may request; older cjxl stops lower (0.7: 9).
JXL_EFFORT_CEILING = 10
# Highest SVT-AV1 preset the CLI may request; a libsvtav1 build may stop
# lower, so detect_tools probes the encoder help and callers clamp.
SVT_PRESET_CEILING = 13

_CJXL_REQUIRED_OPTIONS = (
    "--effort", "--lossless_jpeg", "--num_threads", "--quiet",
    "--quality", "--distance",
)
_DJXL_REQUIRED_OPTIONS = ("--quiet", "--color_space", "--orig_icc_out")


@dataclass
class Tools:
    cjxl: str | None = None
    djxl: str | None = None
    exiftool: str | None = None
    ffmpeg: str | None = None
    ffprobe: str | None = None
    versions: dict[str, str] = field(default_factory=dict)
    parsed_versions: dict[str, tuple[int, ...]] = field(default_factory=dict)
    encoders: set[str] = field(default_factory=set)
    decoders: set[str] = field(default_factory=set)
    exiftool_jxl_write: bool | None = None
    # Real capability verdicts from detect_tools (None = not probed).
    cjxl_capable: bool | None = None
    djxl_capable: bool | None = None
    ffmpeg_fps_mode: bool | None = None
    # Highest --effort the installed cjxl accepts (None = not probed).
    # Callers must clamp requests to this value.
    jxl_max_effort: int | None = None
    # Highest SVT-AV1 -preset the installed libsvtav1 accepts
    # (None = not probed).  Callers must clamp requests to this value.
    svt_max_preset: int | None = None
    # tool name -> human-readable capability problem, for honest reasons.
    capability_problems: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def _exiftool_too_old(self) -> bool:
        version = self.parsed_versions.get("exiftool")
        if version is None:
            version = _parse_version(self.versions.get("exiftool", ""))
        return version is not None and version < EXIFTOOL_MIN_VERSION

    @property
    def photo_ready(self) -> bool:
        # FFmpeg/ffprobe are part of the photo path: SSIM, pixel hashes and
        # dimension checks need them, so claiming readiness without them
        # would plan conversions that fall back file by file.
        return bool(
            self.cjxl and self.djxl and self.exiftool
            and self.ffmpeg and self.ffprobe
            and self.cjxl_capable is not False
            and self.djxl_capable is not False
            and self.exiftool_jxl_write is not False
            and not self._exiftool_too_old
            and not any(
                name in self.capability_problems
                for name in ("cjxl", "djxl", "exiftool")
            )
        )

    @property
    def video_ready(self) -> bool:
        return bool(
            self.ffmpeg and self.ffprobe
            and "libsvtav1" in self.encoders
            and self.ffmpeg_fps_mode is not False
            and "ffmpeg" not in self.capability_problems
        )

    @property
    def opus_ready(self) -> bool:
        return self.video_ready and "libopus" in self.encoders

    @property
    def jxl_decoder(self) -> bool:
        return bool({"libjxl", "jpegxl"} & self.decoders)

    def photo_disabled_reason(self) -> str:
        missing = [
            name for name, value in
            (("cjxl", self.cjxl), ("djxl", self.djxl),
             ("exiftool", self.exiftool), ("ffmpeg", self.ffmpeg),
             ("ffprobe", self.ffprobe))
            if not value
        ]
        if missing:
            return "strumenti fotografici mancanti: " + ", ".join(missing)
        problems = [
            self.capability_problems[name]
            for name in ("cjxl", "djxl", "exiftool")
            if name in self.capability_problems
        ]
        if problems:
            return "; ".join(problems)
        if self._exiftool_too_old:
            found = self.versions.get("exiftool", "?")
            return (
                f"ExifTool {found} è troppo vecchio: serve "
                f"{'.'.join(map(str, EXIFTOOL_MIN_VERSION))} o più recente "
                "con scrittura JXL"
            )
        if self.exiftool_jxl_write is False:
            return "ExifTool trovato senza supporto di scrittura JXL"
        if self.cjxl_capable is False:
            return "cjxl trovato ma senza le opzioni richieste"
        if self.djxl_capable is False:
            return "djxl trovato ma senza le opzioni richieste"
        return ""

    def video_disabled_reason(self) -> str:
        missing = [
            name for name, value in
            (("ffmpeg", self.ffmpeg), ("ffprobe", self.ffprobe))
            if not value
        ]
        if missing:
            return "strumenti video mancanti: " + ", ".join(missing)
        if "ffmpeg" in self.capability_problems:
            return self.capability_problems["ffmpeg"]
        if "libsvtav1" not in self.encoders:
            return "l'FFmpeg trovato non include l'encoder libsvtav1"
        if self.ffmpeg_fps_mode is False:
            return "l'FFmpeg trovato non supporta l'opzione -fps_mode"
        return ""


def _probe_text(tool: str, args: list[str], timeout: float = 20) -> tuple[str, str]:
    """Run a probe command; return (combined output, error description).

    Never raises for a vanished/broken binary, empty output, a non-zero
    exit or a timeout: detection must degrade to "not capable", not crash
    the whole run. Output is returned even on non-zero exit because some
    tools print their help and then exit non-zero.
    """
    try:
        proc = subprocess.run(
            [tool, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else ""
        err = exc.stderr if isinstance(exc.stderr, str) else ""
        return out + err, f"timeout dopo {timeout:g}s"
    except (OSError, ValueError) as exc:
        return "", f"non eseguibile ({exc.strerror or exc})" \
            if isinstance(exc, OSError) else f"non eseguibile ({exc})"
    return (proc.stdout or "") + (proc.stderr or ""), ""


def _parse_version(text: str) -> tuple[int, ...] | None:
    """First dotted version number in *text*, e.g. (0, 7, 0) or (12, 76)."""
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    if not match:
        return None
    return tuple(int(part) for part in match.groups() if part is not None)


def _version(tool: str, args: list[str]) -> str:
    text, _error = _probe_text(tool, args)
    for line in text.splitlines():
        if line.strip():
            return line.strip()[:200]
    return ""


def _missing_options(help_text: str, required: tuple[str, ...]) -> list[str]:
    return [option for option in required if option not in help_text]


def _parse_jxl_max_effort(help_text: str) -> int | None:
    """Effort ceiling from cjxl help, e.g. 'Range: 1 .. 9' after --effort."""
    anchor = help_text.find("--effort")
    if anchor < 0:
        return None
    match = re.search(r"[Rr]ange:?\s*1\s*\.\.\s*(\d+)", help_text[anchor:anchor + 300])
    if not match:
        return None
    effort = int(match.group(1))
    return effort if 1 <= effort <= JXL_EFFORT_CEILING else None


def _parse_svt_max_preset(help_text: str) -> int | None:
    """Preset ceiling from ``ffmpeg -h encoder=libsvtav1`` help.

    The option line reads ``-preset <int> ... Encoding preset
    (from -2 to 13) (default -2)``; older builds stop lower.
    """
    match = re.search(
        r"-preset\s+<int>.*?\(from\s+-?\d+\s+to\s+(\d+)\)",
        help_text or "", re.DOTALL,
    )
    if not match:
        return None
    preset = int(match.group(1))
    return preset if 0 <= preset <= SVT_PRESET_CEILING else None


def _probe_jxl_tool(
    t: Tools, name: str, path: str, required: tuple[str, ...],
) -> bool:
    """Check the options we pass exist in ``<tool> --help``.

    cjxl only lists --lossless_jpeg/--num_threads/--quiet in verbose help,
    so ask for that first and fall back to plain --help.
    """
    attempts = [["--help", "-v"], ["--help"]] if name == "cjxl" else [["--help"]]
    help_text, error = "", ""
    for args in attempts:
        help_text, error = _probe_text(path, args)
        if help_text.strip():
            break
    if name == "cjxl" and help_text.strip():
        t.jxl_max_effort = _parse_jxl_max_effort(help_text)
    if not help_text.strip():
        detail = f": {error}" if error else " (output vuoto)"
        t.capability_problems[name] = (
            f"{name} trovato ma non risponde a --help{detail}"
        )
        return False
    missing = _missing_options(help_text, required)
    if missing:
        t.capability_problems[name] = (
            f"{name} {t.versions.get(name, '')} senza le opzioni richieste: "
            + ", ".join(missing)
        ).replace("  ", " ")
        return False
    return True


def detect_tools() -> Tools:
    t = Tools()
    for name in ("cjxl", "djxl", "exiftool", "ffmpeg", "ffprobe"):
        setattr(t, name, shutil.which(name))
    version_args = {
        "cjxl": ["--version"], "djxl": ["--version"],
        "exiftool": ["-ver"], "ffmpeg": ["-version"], "ffprobe": ["-version"],
    }
    for name, args in version_args.items():
        path = getattr(t, name)
        if not path:
            continue
        t.versions[name] = _version(path, args)
        parsed = _parse_version(t.versions[name])
        if parsed is not None:
            t.parsed_versions[name] = parsed

    if t.cjxl:
        t.cjxl_capable = _probe_jxl_tool(t, "cjxl", t.cjxl, _CJXL_REQUIRED_OPTIONS)
        if t.cjxl_capable and t.jxl_max_effort is None:
            # Help did not state a range: 9 is the ceiling of every cjxl
            # up to 0.7 and a safe clamp for anything newer.
            t.jxl_max_effort = 9
            t.warnings.append(
                "effort massimo di cjxl non rilevato dall'help: "
                "limitato prudenzialmente a 9."
            )
        if t.jxl_max_effort is not None and t.jxl_max_effort < JXL_EFFORT_CEILING:
            t.warnings.append(
                f"cjxl supporta effort JPEG XL fino a {t.jxl_max_effort}: "
                "valori superiori non sono supportati da questa versione."
            )
    if t.djxl:
        t.djxl_capable = _probe_jxl_tool(t, "djxl", t.djxl, _DJXL_REQUIRED_OPTIONS)

    if t.exiftool:
        writable, error = _probe_text(t.exiftool, ["-listwf"], timeout=30)
        t.exiftool_jxl_write = "JXL" in writable.split()
        version = t.parsed_versions.get("exiftool")
        if version is None:
            t.capability_problems["exiftool"] = (
                "versione di ExifTool non riconosciuta: serve "
                f"{'.'.join(map(str, EXIFTOOL_MIN_VERSION))} o più recente "
                "con scrittura JXL"
            )
        elif version < EXIFTOOL_MIN_VERSION:
            t.capability_problems["exiftool"] = (
                f"ExifTool {t.versions.get('exiftool', '')} è troppo vecchio: "
                f"serve {'.'.join(map(str, EXIFTOOL_MIN_VERSION))} o più "
                "recente con scrittura JXL"
            ).replace("  ", " ")
        elif not t.exiftool_jxl_write:
            detail = f" ({error})" if error else ""
            t.capability_problems["exiftool"] = (
                f"ExifTool senza supporto di scrittura JXL{detail}"
            )

    if t.ffmpeg:
        enc, enc_error = _probe_text(
            t.ffmpeg, ["-hide_banner", "-encoders"], timeout=30)
        for line in enc.splitlines():
            fields = line.split()
            if len(fields) >= 2 and fields[0].startswith(("V", "A", "S")):
                t.encoders.add(fields[1])
        if not t.encoders:
            detail = f": {enc_error}" if enc_error else " (output vuoto)"
            t.capability_problems["ffmpeg"] = (
                f"impossibile leggere gli encoder FFmpeg{detail}"
            )
        dec, _dec_error = _probe_text(
            t.ffmpeg, ["-hide_banner", "-decoders"], timeout=30)
        for line in dec.splitlines():
            fields = line.split()
            if len(fields) >= 2 and fields[0].startswith("V"):
                t.decoders.add(fields[1])
        # -fps_mode (passthrough frame timing) is required for video
        # conversion; older FFmpeg only has -vsync. Probe the full help.
        full_help, _help_error = _probe_text(
            t.ffmpeg, ["-hide_banner", "-h", "full"], timeout=30)
        t.ffmpeg_fps_mode = "-fps_mode" in full_help
        if "libsvtav1" in t.encoders:
            encoder_help, _enc_error = _probe_text(
                t.ffmpeg, ["-hide_banner", "-h", "encoder=libsvtav1"],
                timeout=30)
            t.svt_max_preset = _parse_svt_max_preset(encoder_help)
            if t.svt_max_preset is None:
                # Help did not state a range: 12 is accepted by every
                # libsvtav1 that has presets at all, a safe clamp.
                t.svt_max_preset = 12
                t.warnings.append(
                    "preset massimo SVT-AV1 non rilevato dall'help di "
                    "FFmpeg: limitato prudenzialmente a 12."
                )
            elif t.svt_max_preset < SVT_PRESET_CEILING:
                t.warnings.append(
                    f"libsvtav1 supporta preset SVT-AV1 fino a "
                    f"{t.svt_max_preset}: valori superiori non sono "
                    "supportati da questa versione."
                )

    if not t.photo_ready:
        t.warnings.append(
            t.photo_disabled_reason()
            + " — le fotografie saranno copiate senza conversione."
        )
    if not t.video_ready:
        t.warnings.append(
            t.video_disabled_reason()
            + " — i video saranno copiati senza conversione."
        )
    return t


def nix_hint() -> str:
    return (
        "Su NixOS: nix shell nixpkgs#python3 nixpkgs#ffmpeg-full "
        "nixpkgs#libjxl nixpkgs#exiftool"
    )
