"""Small, dependency-free helpers shared by the optimizer."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import math
import os
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from collections import deque
from contextlib import contextmanager
from pathlib import Path

CHUNK = 1024 * 1024

# Output dei tool: stdout può contenere dati binari che servono *interi*
# (ICC/XMP, sottotitoli da confrontare), quindi non viene mai troncato in
# silenzio: oltre il cap (alto, tarabile qui) il tool viene ucciso e
# l'errore è esplicito. stderr serve solo per il dettaglio d'errore e per
# righe finali tipo SSIM: se ne conserva in streaming solo la coda.
TOOL_STDOUT_CAP_BYTES = 256 * 1024 * 1024
TOOL_STDERR_TAIL_BYTES = 16 * 1024 * 1024
# Grazia tra SIGTERM (abort) e SIGKILL automatico al gruppo dei tool.
ABORT_GRACE_SECONDS = 2.0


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
_abort_lock = threading.Lock()
_abort_generation = 0
_procs: set[subprocess.Popen] = set()
_procs_lock = threading.Lock()


def abort_requested() -> bool:
    return _abort.is_set()


def request_abort() -> None:
    """Chiedi l'interruzione: SIGTERM ai tool, SIGKILL dopo la grazia."""
    global _abort_generation
    with _abort_lock:
        first = not _abort.is_set()
        _abort.set()
        if first:
            _abort_generation += 1
            generation = _abort_generation
    if first:
        terminate_children()
        # Escalation automatica anche se nessun run_tool sta facendo
        # polling (es. tool registrato ma thread occupato altrove).
        # La generazione invalida il timer se l'abort viene azzerato.
        timer = threading.Timer(
            ABORT_GRACE_SECONDS, _kill_if_still_aborted, args=(generation,)
        )
        timer.daemon = True
        timer.start()


def _kill_if_still_aborted(generation: int) -> None:
    with _abort_lock:
        current = _abort.is_set() and generation == _abort_generation
    if current:
        kill_children()


def clear_abort() -> None:
    """Azzera l'abort (e invalida un'eventuale escalation in attesa)."""
    global _abort_generation
    with _abort_lock:
        _abort.clear()
        _abort_generation += 1


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    try:
        if proc.poll() is None:
            os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _signal_children(sig: int) -> None:
    with _procs_lock:
        procs = list(_procs)
    for proc in procs:
        _signal_group(proc, sig)


def terminate_children() -> None:
    _signal_children(signal.SIGTERM)


def kill_children() -> None:
    _signal_children(signal.SIGKILL)


def install_signal_handlers() -> dict:
    """Installa gli handler di interruzione; ritorna i precedenti.

    Primo segnale: abort + SIGTERM ai tool (con escalation automatica).
    Secondo segnale: SIGKILL immediato ai tool.
    """
    def handler(_signum, _frame):
        if _abort.is_set():
            kill_children()
        else:
            request_abort()

    previous = {
        signal.SIGINT: signal.signal(signal.SIGINT, handler),
        signal.SIGTERM: signal.signal(signal.SIGTERM, handler),
    }
    return previous


def restore_signal_handlers(previous: dict) -> None:
    """Ripristina gli handler salvati da install_signal_handlers()."""
    for signum, old in previous.items():
        signal.signal(signum, old)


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
    value = float(n)
    if not math.isfinite(value):
        return f"{value} B"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(value) < 1024.0 or unit == "TiB":
            return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    raise AssertionError("unreachable")  # pragma: no cover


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


def _drain_stdout(stream, cap: int, overflow: threading.Event,
                  out: bytearray) -> None:
    read = getattr(stream, "read1", stream.read)
    try:
        while True:
            chunk = read(64 * 1024)
            if not chunk:
                break
            if overflow.is_set():
                continue  # continua a drenare finché il kill fa effetto
            room = cap - len(out)
            if len(chunk) > room:
                if room > 0:
                    out += chunk[:room]
                overflow.set()
            else:
                out += chunk
    except (OSError, ValueError):
        pass


def _drain_stderr(stream, tail_cap: int, chunks: deque) -> None:
    read = getattr(stream, "read1", stream.read)
    total = 0
    try:
        while True:
            chunk = read(64 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            while total > tail_cap and chunks:
                excess = total - tail_cap
                first = chunks[0]
                if len(first) <= excess:
                    chunks.popleft()
                    total -= len(first)
                else:
                    chunks[0] = first[excess:]
                    total -= excess
    except (OSError, ValueError):
        pass


def run_tool(
    cmd: list[str],
    *,
    timeout: float = 0,
    text: bool = True,
) -> subprocess.CompletedProcess:
    """Run an external tool without a shell, in its own process group.

    Abort e timeout terminano l'intero gruppo e il processo viene sempre
    raccolto con wait(): niente figli abbandonati. Vedi le costanti
    TOOL_* per i cap sull'output raccolto.
    """
    if not cmd:
        raise ToolError("comando vuoto")
    if abort_requested():
        raise Interrupted("interruzione richiesta")
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    with _procs_lock:
        _procs.add(proc)
    stdout_buf = bytearray()
    stderr_chunks: deque = deque()
    overflow = threading.Event()
    readers = [
        threading.Thread(
            target=_drain_stdout,
            args=(proc.stdout, TOOL_STDOUT_CAP_BYTES, overflow, stdout_buf),
            daemon=True,
        ),
        threading.Thread(
            target=_drain_stderr,
            args=(proc.stderr, TOOL_STDERR_TAIL_BYTES, stderr_chunks),
            daemon=True,
        ),
    ]
    for reader in readers:
        reader.start()
    timed_out = False
    try:
        deadline = time.monotonic() + timeout if timeout > 0 else None
        term_deadline: float | None = None
        kill_sent = False
        # Ricontrollo abort subito dopo la registrazione: un segnale
        # arrivato tra il controllo iniziale e Popen non deve lasciare
        # questo tool fuori dalla terminazione.
        if abort_requested():
            _signal_group(proc, signal.SIGTERM)
            term_deadline = time.monotonic() + ABORT_GRACE_SECONDS
        while True:
            try:
                proc.wait(timeout=0.02)
                break
            except subprocess.TimeoutExpired:
                pass
            now = time.monotonic()
            if overflow.is_set() and not kill_sent:
                _signal_group(proc, signal.SIGKILL)
                kill_sent = True
            if abort_requested() and term_deadline is None:
                _signal_group(proc, signal.SIGTERM)
                term_deadline = now + ABORT_GRACE_SECONDS
            if term_deadline is not None and now >= term_deadline \
                    and not kill_sent:
                _signal_group(proc, signal.SIGKILL)
                kill_sent = True
            if deadline is not None and now >= deadline and not timed_out:
                # Solo il gruppo di questo tool: i job paralleli sopravvivono.
                timed_out = True
                _signal_group(proc, signal.SIGKILL)
                kill_sent = True
    except BaseException:
        # Mai abbandonare un figlio vivo (KeyboardInterrupt inclusa):
        # kill del gruppo e wait di raccolta prima di propagare.
        _signal_group(proc, signal.SIGKILL)
        try:
            proc.wait()
        except Exception:
            pass
        raise
    finally:
        with _procs_lock:
            _procs.discard(proc)
    for reader in readers:
        reader.join(timeout=2)
    if not any(reader.is_alive() for reader in readers):
        for stream in (proc.stdout, proc.stderr):
            try:
                stream.close()
            except (OSError, ValueError):
                pass
    out_bytes = bytes(stdout_buf)
    err_bytes = b"".join(stderr_chunks)
    if text:
        out: str | bytes = out_bytes.decode("utf-8", errors="replace")
        err: str | bytes = err_bytes.decode("utf-8", errors="replace")
    else:
        out, err = out_bytes, err_bytes
    name = Path(cmd[0]).name
    if overflow.is_set():
        raise ToolError(
            f"output di {name} oltre il limite di "
            f"{human_bytes(TOOL_STDOUT_CAP_BYTES)}: interrotto"
        )
    if timed_out:
        raise ToolError(f"timeout dopo {timeout}s: {name}")
    if abort_requested():
        raise Interrupted("interruzione richiesta")
    if proc.returncode != 0:
        detail = (err or out or b"")
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", errors="replace")
        detail = detail.strip()
        if len(detail) > 4000:
            detail = "…" + detail[-4000:]
        raise ToolError(
            f"{name} è terminato con codice {proc.returncode}"
            + (f": {detail}" if detail else "")
        )
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def verify_temp_identity(
    path: Path, expected: tuple[int, int] | None = None
) -> tuple[int, int]:
    """Verifica che path sia un file regolare (non symlink) e, se dato,
    che sia proprio l'inode atteso. Ritorna (st_dev, st_ino)."""
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise OptimizerError(f"file temporaneo non regolare: {path}")
    identity = (info.st_dev, info.st_ino)
    if expected is not None and identity != expected:
        raise OptimizerError(f"file temporaneo sostituito: {path}")
    return identity


def _unlink_if_same(path: Path, identity: tuple[int, int] | None) -> bool:
    """Unlink solo se al path c'è ancora l'inode atteso; mai un sostituto."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if identity is not None and (info.st_dev, info.st_ino) != identity:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return False
    try:
        os.unlink(path)
    except OSError:
        return False
    return True


@contextmanager
def _temp_file(directory: Path, prefix: str, suffix: str):
    directory.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=directory, prefix=prefix, suffix=suffix)
    path = Path(name)
    try:
        os.fchmod(fd, 0o600)
        info = os.fstat(fd)
        identity = (info.st_dev, info.st_ino)
    finally:
        os.close(fd)
    try:
        # L'API è per path (i tool esterni non prendono fd): almeno
        # verifichiamo identità e assenza di symlink prima di consegnarlo.
        verify_temp_identity(path, identity)
        yield path
    finally:
        # Se il path è stato sostituito (symlink o altro inode) non lo
        # tocchiamo: cancellare un sostituto potrebbe distruggere dati
        # altrui. Un temp residuo è il male minore.
        _unlink_if_same(path, identity)


@contextmanager
def temp_output(dest_dir: Path, suffix: str):
    """A temporary file on the destination filesystem, never a final name."""
    with _temp_file(dest_dir, ".opt-tmp-", suffix) as path:
        yield path


@contextmanager
def temp_source(temp_dir: Path, suffix: str):
    with _temp_file(temp_dir, "opt-src-", suffix) as path:
        yield path


def stream_copy(
    src,
    dest_path: Path,
    *,
    expected_size: int | None = None,
) -> tuple[int, str]:
    """Stream a file object to dest_path, returning (size, sha256).

    Se la sorgente supera expected_size ci si ferma subito, senza scrivere
    oltre il limite (il blocco in eccesso viene troncato). La destinazione
    è aperta con O_NOFOLLOW: un symlink sostituito al temp non viene seguito.
    """
    if expected_size is not None and expected_size < 0:
        raise OptimizerError(f"dimensione attesa negativa: {expected_size}")
    if abort_requested():
        raise Interrupted("interruzione richiesta")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(dest_path, flags, 0o600)
    h = hashlib.sha256()
    size = 0
    with os.fdopen(fd, "wb") as out:
        os.fchmod(out.fileno(), 0o600)
        while True:
            if abort_requested():
                raise Interrupted("interruzione richiesta")
            block = src.read(CHUNK)
            if not block:
                break
            if abort_requested():
                raise Interrupted("interruzione richiesta")
            if expected_size is not None and size + len(block) > expected_size:
                allowed = expected_size - size
                if allowed > 0:
                    out.write(block[:allowed])
                    h.update(block[:allowed])
                    size += allowed
                out.flush()
                os.fsync(out.fileno())
                raise OptimizerError(
                    f"dimensione letta oltre quella attesa {expected_size} "
                    f"(interrotta a {size} byte scritti)"
                )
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


def _fsync_regular_file(path: Path) -> tuple[int, int]:
    """fsync di un file regolare senza seguire symlink; ritorna l'identità."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OptimizerError(f"file non regolare: {path}")
        os.fsync(fd)
        return (info.st_dev, info.st_ino)
    finally:
        os.close(fd)


def _copy_between_fds(src_fd: int, dst_fd: int) -> None:
    while True:
        if abort_requested():
            raise Interrupted("interruzione richiesta")
        block = os.read(src_fd, CHUNK)
        if not block:
            break
        view = memoryview(block)
        while view:
            written = os.write(dst_fd, view)
            view = view[written:]


def _copy_exclusive(temp: Path, dest: Path) -> None:
    """Copia temp su dest con O_CREAT|O_EXCL: no-clobber anche senza link.

    La destinazione è visibile mentre viene copiata (inevitabile tra
    filesystem diversi o senza hardlink); in caso di errore la copia
    parziale viene rimossa solo se è ancora l'inode creato qui.
    """
    src_fd = os.open(temp, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= getattr(os, "O_NOFOLLOW", 0)
        try:
            dst_fd = os.open(dest, flags, 0o600)
        except FileExistsError:
            raise DestinationExists(
                f"destinazione già esistente: {dest}") from None
        info = os.fstat(dst_fd)
        identity = (info.st_dev, info.st_ino)
        try:
            os.fchmod(dst_fd, 0o600)
            _copy_between_fds(src_fd, dst_fd)
            os.fsync(dst_fd)
        except BaseException:
            os.close(dst_fd)
            _unlink_if_same(dest, identity)
            raise
        os.close(dst_fd)
    finally:
        os.close(src_fd)


def _copy_to_staging(temp: Path, dest_dir: Path) -> tuple[Path, tuple[int, int]]:
    """Copia temp in un nuovo temp dentro dest_dir (stesso filesystem)."""
    fd, name = tempfile.mkstemp(dir=dest_dir, prefix=".opt-publish-")
    staging = Path(name)
    info = os.fstat(fd)
    identity = (info.st_dev, info.st_ino)
    try:
        os.fchmod(fd, 0o600)
        src_fd = os.open(temp, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            _copy_between_fds(src_fd, fd)
        finally:
            os.close(src_fd)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        _unlink_if_same(staging, identity)
        raise
    os.close(fd)
    return staging, identity


# Errori per cui link(2) non è utilizzabile e serve il fallback a copia.
_LINK_FALLBACK_ERRNOS = {
    errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP,
    getattr(errno, "ENOTSUP", errno.EOPNOTSUPP), errno.ENOSYS,
}


def publish(temp: Path, dest: Path, *, overwrite: bool) -> None:
    """Atomically publish temp as dest. Without overwrite, never clobbers.

    Il temp viene fsyncato prima di link/replace, così un crash non lascia
    un nome presente con dati tronchi. Se link/replace non sono possibili
    (EXDEV tra filesystem, EPERM/EOPNOTSUPP su fs senza hardlink) si ripiega
    su una copia: via staging nella directory di destinazione quando basta
    cambiare filesystem, altrimenti O_CREAT|O_EXCL diretto (no-clobber).
    Un unlink del temp fallito dopo un link riuscito è un successo.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    identity = _fsync_regular_file(temp)
    if overwrite:
        try:
            os.replace(temp, dest)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            staging, staging_identity = _copy_to_staging(temp, dest.parent)
            try:
                os.replace(staging, dest)
            except BaseException:
                _unlink_if_same(staging, staging_identity)
                raise
            _unlink_if_same(temp, identity)
    else:
        try:
            os.link(temp, dest)
        except FileExistsError:
            raise DestinationExists(
                f"destinazione già esistente: {dest}") from None
        except OSError as exc:
            if exc.errno not in _LINK_FALLBACK_ERRNOS:
                raise
            if exc.errno == errno.EXDEV:
                staging, staging_identity = _copy_to_staging(
                    temp, dest.parent)
                try:
                    try:
                        os.link(staging, dest)
                    except FileExistsError:
                        raise DestinationExists(
                            f"destinazione già esistente: {dest}") from None
                    except OSError as link_exc:
                        if link_exc.errno not in _LINK_FALLBACK_ERRNOS:
                            raise
                        _copy_exclusive(staging, dest)
                finally:
                    _unlink_if_same(staging, staging_identity)
            else:
                _copy_exclusive(temp, dest)
            _unlink_if_same(temp, identity)
        else:
            # Pubblicato: se l'unlink del temp fallisce resta un hardlink
            # in staging, non un errore per l'utente.
            _unlink_if_same(temp, identity)
    fsync_dir(dest.parent)


def set_mtime_ns(path: Path, mtime_ns: int | None) -> None:
    if mtime_ns is None:
        return
    try:
        # Mai seguire un symlink sostituito dopo il publish: al più si
        # tocca il mtime del link stesso, non del file puntato.
        if os.utime in os.supports_follow_symlinks:
            os.utime(path, ns=(mtime_ns, mtime_ns), follow_symlinks=False)
        else:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            try:
                os.utime(fd, ns=(mtime_ns, mtime_ns))
            finally:
                os.close(fd)
    except OSError:
        pass


@contextmanager
def output_lock(output_root: Path):
    """One writer per output tree; the kernel releases the lock on crash.

    Il file di lock non viene mai rimosso: unlinkarlo mentre un altro
    processo lo sta aprendo crea due inode e due detentori. Resta in
    output, vuoto e 0600, ed è innocuo. Un symlink preesistente non
    viene seguito e dopo flock si verifica che l'inode al path sia
    quello lockato (se è cambiato si riprova).
    """
    output_root.mkdir(parents=True, exist_ok=True)
    lock_path = output_root / ".opt-lock"
    fd = None
    for _attempt in range(10):
        try:
            candidate = os.open(
                lock_path,
                os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise OptimizerError(
                    f"il file di lock è un symlink, rifiutato: {lock_path}"
                ) from None
            raise
        try:
            os.fchmod(candidate, 0o600)
            info = os.fstat(candidate)
            if not stat.S_ISREG(info.st_mode):
                raise OptimizerError(
                    f"il file di lock non è un file regolare: {lock_path}")
            try:
                fcntl.flock(candidate, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN):
                    raise OptimizerError(
                        f"un'altra elaborazione è già in corso su {output_root}"
                    ) from None
                raise
            try:
                at_path = os.lstat(lock_path)
            except OSError:
                at_path = None
            if at_path is not None and (
                (at_path.st_dev, at_path.st_ino) == (info.st_dev, info.st_ino)
            ):
                fd = candidate
                break
            # Il path punta a un altro inode (rimozione/sostituzione
            # esterna): questo lock non protegge il nome, si riprova.
            fcntl.flock(candidate, fcntl.LOCK_UN)
            os.close(candidate)
        except BaseException:
            if fd is None:
                try:
                    os.close(candidate)
                except OSError:
                    pass
            raise
    if fd is None:
        raise OptimizerError(
            f"file di lock instabile, impossibile acquisirlo: {lock_path}")
    try:
        yield
    finally:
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
