"""Streaming sources: a directory tree or a ZIP/ZIP64 archive."""

from __future__ import annotations

import os
import posixpath
import re
import stat
import threading
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from .util import OptimizerError, stream_copy, temp_source, zip_timestamp

VIDEO_EXTS = {
    ".3g2", ".3gp", ".asf", ".avi", ".divx", ".f4v", ".flv", ".m2ts",
    ".m2v", ".m4v", ".mkv", ".mov", ".mp4", ".mpeg", ".mpg", ".mpv",
    ".mts", ".mxf", ".ogv", ".rm", ".rmvb", ".ts", ".vob", ".webm",
    ".wmv",
}


def classify(rel: str) -> str:
    ext = posixpath.splitext(rel)[1].lower()
    if ext in (".jpg", ".jpeg", ".jpe", ".jfif"):
        return "jpeg"
    if ext == ".png":
        return "png"
    if ext == ".json":
        return "json"
    if ext in VIDEO_EXTS:
        return "video"
    return "other"


@dataclass
class Entry:
    key: str
    rel: str
    size: int
    kind: str = "other"
    mtime_ns: int | None = None
    crc: int | None = None
    duplicate: int = 0
    copy_rel: str = ""
    primary_rel: str | None = None
    planned_action: str = "copy"  # convert | copy | conflict
    plan_reason: str = ""
    info: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.copy_rel:
            self.copy_rel = self.rel


def _safe_zip_rel(raw: str) -> tuple[str, bool]:
    """Return (relative POSIX path, is_dir) or raise on unsafe names."""
    if "\x00" in raw:
        raise OptimizerError("nome ZIP contenente NUL")
    normalized = raw.replace("\\", "/")
    is_dir = normalized.endswith("/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise OptimizerError(f"percorso ZIP assoluto non consentito: {raw!r}")
    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise OptimizerError(f"Zip Slip rilevato: {raw!r}")
    if not parts:
        raise OptimizerError(f"percorso ZIP vuoto: {raw!r}")
    return "/".join(parts), is_dir


class DirSource:
    kind = "dir"

    def __init__(self, root: Path):
        self.root = root
        self.entries: list[Entry] = []
        self.directories: list[str] = []
        self.warnings: list[str] = []
        self._scan()

    def _scan(self) -> None:
        stack: list[tuple[str, str]] = [(str(self.root), "")]
        seen: set[str] = set()
        while stack:
            disk_dir, rel_dir = stack.pop()
            try:
                children = list(os.scandir(disk_dir))
            except OSError as exc:
                raise OptimizerError(f"impossibile leggere {disk_dir}: {exc}") from exc
            for child in children:
                rel = posixpath.join(rel_dir, child.name) if rel_dir else child.name
                try:
                    if child.is_symlink():
                        kind = "directory" if child.is_dir(follow_symlinks=True) else "file"
                        self.warnings.append(f"symlink a {kind} ignorato: {rel}")
                        continue
                    if child.is_dir(follow_symlinks=False):
                        self.directories.append(rel)
                        stack.append((child.path, rel))
                        continue
                    if not child.is_file(follow_symlinks=False):
                        continue
                    st = child.stat(follow_symlinks=False)
                except OSError as exc:
                    raise OptimizerError(f"impossibile leggere {child.path}: {exc}") from exc
                if rel in seen:
                    continue
                seen.add(rel)
                self.entries.append(
                    Entry(
                        key=rel,
                        rel=rel,
                        size=st.st_size,
                        kind=classify(rel),
                        mtime_ns=st.st_mtime_ns,
                    )
                )
        self.entries.sort(key=lambda e: e.rel)
        self.directories = sorted(set(self.directories))

    def fingerprint(self, entry: Entry) -> str:
        st = (self.root / Path(entry.rel)).stat()
        return f"dir:{st.st_size}:{st.st_mtime_ns}"

    @contextmanager
    def open_entry(self, entry: Entry) -> Iterator[object]:
        try:
            with open(self.root / Path(entry.rel), "rb") as f:
                yield f
        except OSError as exc:
            raise OptimizerError(f"impossibile leggere {entry.rel}: {exc}") from exc

    @contextmanager
    def materialize(self, entry: Entry, temp_dir: Path) -> Iterator[tuple[Path, str | None]]:
        path = self.root / Path(entry.rel)
        yield path, None

    def close(self) -> None:
        pass


class ZipSource:
    kind = "zip"

    def __init__(self, archive: Path):
        self.path = archive
        self.entries: list[Entry] = []
        self.directories: list[str] = []
        self.warnings: list[str] = []
        self._infos: dict[str, zipfile.ZipInfo] = {}
        self._local = threading.local()
        self._zips: list[zipfile.ZipFile] = []
        self._lock = threading.Lock()
        self._scan()

    def _zip(self) -> zipfile.ZipFile:
        zf = getattr(self._local, "zf", None)
        if zf is None:
            try:
                zf = zipfile.ZipFile(self.path, "r")
            except (OSError, zipfile.BadZipFile) as exc:
                raise OptimizerError(f"archivio ZIP non leggibile: {exc}") from exc
            self._local.zf = zf
            with self._lock:
                self._zips.append(zf)
        return zf

    def _scan(self) -> None:
        zf = self._zip()
        file_names: dict[str, int] = {}
        dir_names: set[str] = set()
        for info in zf.infolist():
            rel, is_dir = _safe_zip_rel(info.filename)
            if info.flag_bits & 0x1:
                raise OptimizerError(
                    f"archivio protetto da password: voce cifrata {rel!r}"
                )
            if is_dir:
                dir_names.add(rel)
                continue
            n = file_names.get(rel, 0) + 1
            file_names[rel] = n
            key = rel if n == 1 else f"{rel}#dup{n}"
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                self.warnings.append(
                    f"voce symlink copiata come file normale: {rel}"
                )
            self.entries.append(
                Entry(
                    key=key,
                    rel=rel,
                    size=info.file_size,
                    kind=classify(rel),
                    mtime_ns=zip_timestamp(info),
                    crc=info.CRC,
                    duplicate=n - 1,
                    info=info,
                )
            )
            self._infos[key] = info

        # A file and a directory cannot occupy the same output path.
        dir_prefixes = set(dir_names)
        for rel in file_names:
            parent = posixpath.dirname(rel)
            while parent:
                if parent in file_names:
                    raise OptimizerError(
                        f"collisione file/directory nell'archivio: {parent!r} e {rel!r}"
                    )
                parent = posixpath.dirname(parent)
            if rel in dir_prefixes:
                raise OptimizerError(
                    f"collisione file/directory nell'archivio: {rel!r}"
                )
        for rel in file_names:
            parent = posixpath.dirname(rel)
            while parent:
                dir_prefixes.add(parent)
                parent = posixpath.dirname(parent)

        self.directories = sorted(dir_prefixes)
        self.entries.sort(key=lambda e: (e.rel, e.duplicate))

    def fingerprint(self, entry: Entry) -> str:
        info = self._infos[entry.key]
        return f"zip:{info.CRC:08x}:{info.file_size}:{info.date_time}"

    @contextmanager
    def open_entry(self, entry: Entry) -> Iterator[object]:
        info = self._infos[entry.key]
        try:
            with self._zip().open(info, "r") as f:
                yield f
        except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
            raise OptimizerError(f"lettura ZIP fallita per {entry.rel}: {exc}") from exc

    @contextmanager
    def materialize(self, entry: Entry, temp_dir: Path) -> Iterator[tuple[Path, str | None]]:
        info = self._infos[entry.key]
        suffix = posixpath.splitext(entry.rel)[1][:16] or ".bin"
        with temp_source(temp_dir, suffix) as tmp:
            try:
                with self._zip().open(info, "r") as src:
                    size, digest = stream_copy(src, tmp, expected_size=info.file_size)
            except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
                raise OptimizerError(
                    f"estrazione ZIP fallita per {entry.rel} (CRC o archivio danneggiato): {exc}"
                ) from exc
            if size != entry.size:
                raise OptimizerError(f"dimensione ZIP inattesa per {entry.rel}")
            yield tmp, digest

    def close(self) -> None:
        with self._lock:
            zips = list(self._zips)
            self._zips.clear()
        for zf in zips:
            try:
                zf.close()
            except OSError:
                pass
