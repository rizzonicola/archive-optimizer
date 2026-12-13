"""Detection of the external tools and of their actual capabilities."""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field

from .util import ToolError, run_tool


@dataclass
class Tools:
    cjxl: str | None = None
    djxl: str | None = None
    exiftool: str | None = None
    ffmpeg: str | None = None
    ffprobe: str | None = None
    versions: dict[str, str] = field(default_factory=dict)
    encoders: set[str] = field(default_factory=set)
    decoders: set[str] = field(default_factory=set)
    exiftool_jxl_write: bool = False
    warnings: list[str] = field(default_factory=list)

    @property
    def photo_ready(self) -> bool:
        return bool(self.cjxl and self.djxl and self.exiftool)

    @property
    def video_ready(self) -> bool:
        return bool(self.ffmpeg and self.ffprobe and "libsvtav1" in self.encoders)

    @property
    def opus_ready(self) -> bool:
        return self.video_ready and "libopus" in self.encoders

    @property
    def jxl_decoder(self) -> bool:
        return bool({"libjxl", "jpegxl"} & self.decoders)

    def photo_disabled_reason(self) -> str:
        missing = [
            name for name, value in
            (("cjxl", self.cjxl), ("djxl", self.djxl), ("exiftool", self.exiftool))
            if not value
        ]
        if missing:
            return "strumenti fotografici mancanti: " + ", ".join(missing)
        return ""

    def video_disabled_reason(self) -> str:
        missing = [
            name for name, value in
            (("ffmpeg", self.ffmpeg), ("ffprobe", self.ffprobe))
            if not value
        ]
        if missing:
            return "strumenti video mancanti: " + ", ".join(missing)
        if "libsvtav1" not in self.encoders:
            return "l'FFmpeg trovato non include l'encoder libsvtav1"
        return ""


def _version(tool: str, args: list[str]) -> str:
    try:
        proc = run_tool([tool, *args], timeout=20)
    except ToolError:
        return ""
    return (proc.stdout or proc.stderr or "").strip().splitlines()[0][:200]


def detect_tools() -> Tools:
    t = Tools()
    for name in ("cjxl", "djxl", "exiftool", "ffmpeg", "ffprobe"):
        setattr(t, name, shutil.which(name))
    if t.cjxl:
        t.versions["cjxl"] = _version(t.cjxl, ["--version"])
    if t.djxl:
        t.versions["djxl"] = _version(t.djxl, ["--version"])
    if t.exiftool:
        t.versions["exiftool"] = _version(t.exiftool, ["-ver"])
    if t.ffmpeg:
        t.versions["ffmpeg"] = _version(t.ffmpeg, ["-version"])
    if t.ffprobe:
        t.versions["ffprobe"] = _version(t.ffprobe, ["-version"])

    if t.ffmpeg:
        try:
            enc = run_tool(
                [t.ffmpeg, "-hide_banner", "-encoders"], timeout=30
            ).stdout
            for line in enc.splitlines():
                fields = line.split()
                if len(fields) >= 2 and fields[0].startswith(("V", "A", "S")):
                    t.encoders.add(fields[1])
        except ToolError as exc:
            t.warnings.append(f"impossibile leggere gli encoder FFmpeg: {exc}")
        try:
            dec = run_tool(
                [t.ffmpeg, "-hide_banner", "-decoders"], timeout=30
            ).stdout
            for line in dec.splitlines():
                fields = line.split()
                if len(fields) >= 2 and fields[0].startswith("V"):
                    t.decoders.add(fields[1])
        except ToolError as exc:
            t.warnings.append(f"impossibile leggere i decoder FFmpeg: {exc}")

    if t.exiftool:
        try:
            writable = run_tool([t.exiftool, "-listwf"], timeout=30).stdout
            t.exiftool_jxl_write = "JXL" in writable.split()
        except ToolError:
            t.exiftool_jxl_write = False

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
