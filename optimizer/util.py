"""Small, dependency-free helpers shared by the optimizer."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

CHUNK = 1024 * 1024


class OptimizerError(Exception):
    """A recoverable per-file or configuration problem."""


class Interrupted(OptimizerError):
    pass


class ToolError(OptimizerError):
    pass


class VerificationError(OptimizerError):
    pass


class DestinationExists(OptimizerError):
    pass


_abort = threading.Event()
_procs: set[subprocess.Popen] = set()
_procs_lock = threading.Lock()


def abort_requested() -> bool:
    return _abort.is_set()


def request_abort() -> None:
    _abort.set()
    terminate_children()


def clear_abort() -> None:
    _abort.clear()


def terminate_children() -> None:
    with _procs_lock:
        procs = list(_procs)
    for p in procs:
        try:
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass


def kill_children() -> None:
    with _procs_lock:
        procs = list(_procs)
    for p in procs:
        try:
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def install_signal_handlers() -> None:
    def handler(signum, _frame):
        if _abort.is_set():
            kill_children()
        request_abort()

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


def sha256_file(path: str | os.PathLike[str]) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            if abort_requested():
                raise Interrupted("interruzione richiesta")
            block = f.read(CHUNK)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def human_bytes(n: int | float) -> str:
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024.0 or unit == "TiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024.0
    return f"{n:.1f} TiB"


def human_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def free_space(path: str | os.PathLike[str]) -> int:
    p = Path(path)
    while not p.exists():
        if p.parent == p:
            break
        p = p.parent
    return shutil.disk_usage(p).free


def check_space(path: str | os.PathLike[str], needed: int) -> None:
    if needed <= 0:
        return
    free = free_space(path)
    if free < needed:
        raise OptimizerError(
            f"spazio temporaneo insufficiente in {path}: "
            f"servono {human_bytes(needed)}, disponibili {human_bytes(free)}"
        )


def run_tool(
    cmd: list[str],
    *,
    timeout: float = 0,
    text: bool = True,
) -> subprocess.CompletedProcess:
    """Run an external tool without a shell, in its own process group."""
    if abort_requested():
        raise Interrupted("interruzione richiesta")
    p = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        text=text,
    )
    with _procs_lock:
        _procs.add(p)
    try:
        try:
            out, err = p.communicate(timeout=timeout if timeout > 0 else None)
        except subprocess.TimeoutExpired:
            # Only this tool's own process group: parallel jobs must survive.
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                out, err = p.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                out, err = "", ""
            raise ToolError(
                f"timeout dopo {timeout}s: {Path(cmd[0]).name}"
            ) from None
    finally:
        with _procs_lock:
            _procs.discard(p)
    if abort_requested():
        raise Interrupted("interruzione richiesta")
    if p.returncode != 0:
        detail = (err or out or "").strip()
        if len(detail) > 4000:
            detail = "…" + detail[-4000:]
        raise ToolError(
            f"{Path(cmd[0]).name} è terminato con codice {p.returncode}"
            + (f": {detail}" if detail else "")
        )
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


@contextmanager
def temp_output(dest_dir: Path, suffix: str):
    """A temporary file on the destination filesystem, never a final name."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=dest_dir, prefix=".opt-tmp-", suffix=suffix)
    os.close(fd)
    path = Path(name)
    try:
        yield path
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


@contextmanager
def temp_source(temp_dir: Path, suffix: str):
    temp_dir.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=temp_dir, prefix="opt-src-", suffix=suffix)
    os.close(fd)
    path = Path(name)
    try:
        yield path
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def stream_copy(
    src,
    dest_path: Path,
    *,
    expected_size: int | None = None,
) -> tuple[int, str]:
    """Stream a file object to dest_path, returning (size, sha256)."""
    h = hashlib.sha256()
    size = 0
    with open(dest_path, "wb") as out:
        while True:
            if abort_requested():
                raise Interrupted("interruzione richiesta")
            block = src.read(CHUNK)
            if not block:
                break
            out.write(block)
            h.update(block)
            size += len(block)
        out.flush()
        os.fsync(out.fileno())
    if expected_size is not None and size != expected_size:
        raise OptimizerError(
            f"dimensione letta {size} diversa da quella attesa {expected_size}"
        )
    return size, h.hexdigest()


def fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def publish(temp: Path, dest: Path, *, overwrite: bool) -> None:
    """Atomically publish temp as dest. Without overwrite, never clobbers."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if overwrite:
        os.replace(temp, dest)
    else:
        try:
            os.link(temp, dest)
        except FileExistsError:
            raise DestinationExists(f"destinazione già esistente: {dest}") from None
        else:
            temp.unlink()
    fsync_dir(dest.parent)


def set_mtime_ns(path: Path, mtime_ns: int | None) -> None:
    if mtime_ns is None:
        return
    try:
        os.utime(path, ns=(mtime_ns, mtime_ns))
    except OSError:
        pass


@contextmanager
def output_lock(output_root: Path):
    """One writer per output tree; the kernel releases the lock on crash."""
    output_root.mkdir(parents=True, exist_ok=True)
    fd = os.open(output_root / ".opt-lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise OptimizerError(
                    f"un'altra elaborazione è già in corso su {output_root}"
                ) from None
            raise
    except BaseException:
        os.close(fd)
        raise
    try:
        yield
    finally:
        try:
            os.unlink(output_root / ".opt-lock")
        except OSError:
            pass
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def zip_timestamp(info) -> int:
    try:
        return int(time.mktime((*info.date_time, 0, 0, -1)) * 1_000_000_000)
    except (OverflowError, ValueError):
        return 0


def dedupe_name(rel: str, n: int) -> str:
    """Add a numeric suffix before the extension, preserving the directory."""
    head, sep, base = rel.rpartition("/")
    stem, dot, ext = base.rpartition(".")
    if not dot or not stem:
        stem, ext = base, ""
    suffix = f".dup{n}"
    name = f"{stem}{suffix}{('.' + ext) if ext else ''}"
    return f"{head}{sep}{name}"
