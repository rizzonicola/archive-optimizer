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

from .util import (
    OptimizerError,
    abort_requested,
    stream_copy,
    temp_source,
    zip_timestamp,
)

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
    # Identity captured by DirSource at scan time.  ``None`` for ZIP entries
    # and for entries constructed by hand; when set, open_entry/materialize
    # refuse to read a different file (symlink swap, replacement) than the
    # one that was scanned.
    source_dev: int | None = None
    source_ino: int | None = None
    source_ctime_ns: int | None = None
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


def _special_kind(mode: int) -> str:
    if stat.S_ISFIFO(mode):
        return "FIFO"
    if stat.S_ISSOCK(mode):
        return "socket"
    if stat.S_ISCHR(mode):
        return "device a caratteri"
    if stat.S_ISBLK(mode):
        return "device a blocchi"
    return "voce speciale"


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
        checked = 0
        while stack:
            disk_dir, rel_dir = stack.pop()
            try:
                children = list(os.scandir(disk_dir))
            except OSError as exc:
                raise OptimizerError(f"impossibile leggere {disk_dir}: {exc}") from exc
            for child in children:
                checked += 1
                if checked % 512 == 0 and abort_requested():
                    raise OptimizerError("elaborazione interrotta durante la scansione")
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
                    st = child.stat(follow_symlinks=False)
                    if not stat.S_ISREG(st.st_mode):
                        self.warnings.append(
                            f"{_special_kind(st.st_mode)} ignorato: {rel}"
                        )
                        continue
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
                        source_dev=st.st_dev,
                        source_ino=st.st_ino,
                        source_ctime_ns=st.st_ctime_ns,
                    )
                )
        self.entries.sort(key=lambda e: e.rel)
        self.directories = sorted(set(self.directories))

    def _lstat(self, entry: Entry) -> os.stat_result:
        try:
            st = os.lstat(self.root / Path(entry.rel))
        except OSError as exc:
            raise OptimizerError(f"impossibile leggere {entry.rel}: {exc}") from exc
        if not stat.S_ISREG(st.st_mode):
            raise OptimizerError(
                f"sorgente non più un file regolare (symlink o voce speciale): {entry.rel}"
            )
        return st

    def fingerprint(self, entry: Entry) -> str:
        # lstat, not stat: a symlink swapped in after the scan must not be
        # fingerprinted as if it were the scanned file.  dev+ino make a
        # same-size/same-mtime replacement produce a different fingerprint.
        st = self._lstat(entry)
        return f"dir:{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"

    def _open_verified(self, entry: Entry) -> int:
        """Open *entry* without following symlinks and verify its identity.

        Every path component below the (user-chosen) root is opened with
        O_NOFOLLOW relative to its parent directory fd, so neither the file
        nor an intermediate directory can be swapped for a symlink between
        scan and read.  When the entry carries scan identity (dev/ino), the
        opened file must match it and the scanned size.
        """
        parts = Path(entry.rel).parts
        if not parts or Path(entry.rel).is_absolute() or ".." in parts:
            raise OptimizerError(f"percorso sorgente non valido: {entry.rel!r}")
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        fds: list[int] = []
        try:
            dir_fd = os.open(self.root, flags | getattr(os, "O_DIRECTORY", 0))
            fds.append(dir_fd)
            for part in parts[:-1]:
                dir_fd = os.open(
                    part,
                    flags | nofollow | getattr(os, "O_DIRECTORY", 0),
                    dir_fd=dir_fd,
                )
                fds.append(dir_fd)
            # O_NONBLOCK so a FIFO swapped in cannot block the open before
            # the fstat check below rejects it; harmless for regular files.
            fd = os.open(
                parts[-1],
                flags | nofollow | getattr(os, "O_NONBLOCK", 0),
                dir_fd=dir_fd,
            )
            fds.append(fd)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OptimizerError(
                    f"sorgente non è un file regolare: {entry.rel}"
                )
            if entry.source_dev is not None and (
                st.st_dev != entry.source_dev
                or st.st_ino != entry.source_ino
                or st.st_size != entry.size
                # Inode numbers are reused after unlink+recreate (seen on
                # CI runners): mtime/ctime distinguish the replacement.
                or (entry.mtime_ns is not None
                    and st.st_mtime_ns != entry.mtime_ns)
                or (entry.source_ctime_ns is not None
                    and st.st_ctime_ns != entry.source_ctime_ns)
            ):
                raise OptimizerError(
                    f"sorgente cambiata dopo la scansione: {entry.rel}"
                )
            return fd
        except OptimizerError:
            for fd in fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
            raise
        except OSError as exc:
            for fd in fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
            raise OptimizerError(
                f"impossibile leggere {entry.rel}: {exc}"
            ) from exc
        finally:
            # Directory fds are only needed to reach the file; the file fd
            # itself is handed to the caller.
            for fd in fds[:-1]:
                try:
                    os.close(fd)
                except OSError:
                    pass

    @contextmanager
    def open_entry(self, entry: Entry) -> Iterator[object]:
        fd = self._open_verified(entry)
        try:
            with os.fdopen(fd, "rb") as f:
                yield f
        except OSError as exc:
            raise OptimizerError(f"impossibile leggere {entry.rel}: {exc}") from exc

    @contextmanager
    def materialize(self, entry: Entry, temp_dir: Path) -> Iterator[tuple[Path, str | None]]:
        # Verify identity/no-symlink before handing the path to external
        # tools.  A residual TOCTOU window remains while the tool reopens
        # the path by name; closing it would require copying every local
        # file to temp first.
        fd = self._open_verified(entry)
        os.close(fd)
        yield self.root / Path(entry.rel), None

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
        for index, info in enumerate(zf.infolist()):
            if index and index % 1024 == 0 and abort_requested():
                raise OptimizerError("elaborazione interrotta durante la scansione")
            rel, is_dir = _safe_zip_rel(info.filename)
            if info.flag_bits & 0x1:
                raise OptimizerError(
                    f"archivio protetto da password: voce cifrata {rel!r}"
                )
            mode = info.external_attr >> 16
            if is_dir:
                if stat.S_ISLNK(mode):
                    self.warnings.append(
                        f"voce symlink a directory ignorata: {rel}"
                    )
                    continue
                dir_names.add(rel)
                continue
            n = file_names.get(rel, 0) + 1
            file_names[rel] = n
            # The key is the entry's position in the archive, never derived
            # from its name: a name-derived key (``a.txt#dup2``) can collide
            # with a literal entry of that name and silently read the wrong
            # content.  Uniqueness is checked fail-closed.
            key = f"zip-entry:{index}"
            if key in self._infos:
                raise OptimizerError(f"chiave ZIP duplicata: {key}")
            if stat.S_ISLNK(mode):
                self.warnings.append(
                    f"voce symlink copiata come file normale: {rel}"
                )
            elif stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR):
                self.warnings.append(
                    f"voce {_special_kind(mode)} copiata come file normale: {rel}"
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
