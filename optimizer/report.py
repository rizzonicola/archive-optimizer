"""CSV report and aggregate statistics."""

from __future__ import annotations

import csv
import math
import os
import tempfile
from pathlib import Path

from .util import fsync_dir, human_bytes, human_duration

FIELDS = [
    "source", "destination", "kind", "operation", "status",
    "source_size", "dest_size", "saved_bytes", "saved_percent",
    "metadata_verification", "reason", "error",
    "source_sha256", "dest_sha256", "updated_at",
]

# Caratteri che, a inizio cella (anche dopo whitespace), possono far
# interpretare la cella come formula da Excel/LibreOffice/Sheets.
_FORMULA_STARTERS = "=+-@|%"
# Prefissi invisibili che alcuni fogli/importatori possono saltare prima
# di valutare la cella: BOM, zero-width space/joiner/non-joiner, word
# joiner.  Il whitespace Unicode (NBSP, VT, FF inclusi) è coperto da
# str.isspace().
_INVISIBLE_PREFIX = "\ufeff\u200b\u200c\u200d\u2060"


def _safe_cell(value):
    """Neutralizza la CSV formula injection nelle celle testuali.

    Solo le stringhe vengono toccate (i numeri restano numeri): se dopo
    eventuali whitespace Unicode o caratteri invisibili iniziali la cella
    inizia con un carattere da formula, o inizia direttamente con
    tab/CR/VT/FF/invisibili, viene prefissata con un apostrofo, che i
    fogli di calcolo mostrano come testo.
    """
    if not isinstance(value, str) or not value:
        return value
    stripped = value
    while stripped and (
        stripped[0].isspace() or stripped[0] in _INVISIBLE_PREFIX
    ):
        stripped = stripped[1:]
    if value[0] in "\t\r\v\f" or value[0] in _INVISIBLE_PREFIX or (
        stripped and stripped[0] in _FORMULA_STARTERS
    ):
        return "'" + value
    return value


def _safe_int(value, default=None):
    """int() che non crasha su valori malformati da DB/report vecchi."""
    if value is None or isinstance(value, bool):
        return default if value is None else int(value)
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        pass
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return int(number) if math.isfinite(number) else default


def _safe_float(value, default=0.0):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if math.isfinite(number) else default


def _row_dict(row) -> dict:
    return row if isinstance(row, dict) else {}


def write_report(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".report-", suffix=".tmp")
    tmp = Path(tmp_name)
    info = os.fstat(fd)
    identity = (info.st_dev, info.st_ino)
    try:
        try:
            os.fchmod(fd, 0o600)
        except BaseException:
            os.close(fd)
            raise
        # surrogateescape: nomi file non-UTF8 (surrogati da scandir)
        # vengono riscritti con i byte originali invece di crashare.
        with os.fdopen(
            fd, "w", newline="", encoding="utf-8", errors="surrogateescape"
        ) as f:
            writer = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
            writer.writeheader()
            for raw_row in rows or []:
                row = _row_dict(raw_row)
                src = _safe_int(row.get("src_size"), 0)
                dst = _safe_int(row.get("dest_size"), None)
                saved = (src - dst) if dst is not None else ""
                pct = f"{(saved / src * 100):.2f}" if dst is not None and src else ""
                values = {
                    "source": row.get("rel", ""),
                    "destination": row.get("dest_rel", ""),
                    "kind": row.get("kind", ""),
                    "operation": row.get("operation", ""),
                    "status": row.get("status", ""),
                    "source_size": src,
                    "dest_size": "" if dst is None else dst,
                    "saved_bytes": saved,
                    "saved_percent": pct,
                    "metadata_verification": row.get("verification", ""),
                    "reason": row.get("reason", ""),
                    "error": row.get("error", ""),
                    "source_sha256": row.get("src_sha256") or "",
                    "dest_sha256": row.get("dest_sha256") or "",
                    "updated_at": row.get("updated_at", ""),
                }
                # Solo le celle testuali: i numeri generati qui (incluso
                # un saved_percent negativo) devono restare numeri.
                for field in ("source", "destination", "kind", "operation",
                              "status", "metadata_verification", "reason",
                              "error", "source_sha256", "dest_sha256",
                              "updated_at"):
                    values[field] = _safe_cell(values[field])
                writer.writerow(values)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        fsync_dir(path.parent)
    finally:
        # Rimuovi il temp solo se è ancora l'inode creato qui (dopo un
        # replace riuscito non esiste più; un sostituto non si tocca).
        try:
            current = os.lstat(tmp)
        except OSError:
            current = None
        if current is not None and (current.st_dev, current.st_ino) == identity:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def summarize(rows: list[dict], elapsed: float) -> dict:
    rows = [_row_dict(r) for r in rows or []]
    elapsed = max(0.0, _safe_float(elapsed))
    converted = [r for r in rows if r.get("status") == "converted"]
    copied = [r for r in rows if r.get("status") == "copied"]
    skipped = [r for r in rows if r.get("status") == "skipped"]
    failed = [r for r in rows if r.get("status") == "failed"]
    done = converted + copied
    src_done = sum(_safe_int(r.get("src_size"), 0) for r in done)
    dst_done = sum(_safe_int(r.get("dest_size"), 0) for r in done)
    saved = src_done - dst_done
    src_all = sum(_safe_int(r.get("src_size"), 0) for r in rows)
    return {
        "total": len(rows),
        "converted": len(converted),
        "copied": len(copied),
        "skipped": len(skipped),
        "failed": len(failed),
        "src_done": src_done,
        "dst_done": dst_done,
        "saved": saved,
        "percent": (saved / src_done * 100) if src_done else 0.0,
        "src_all": src_all,
        "elapsed": elapsed,
        "speed": (src_done / elapsed) if elapsed > 0 else 0.0,
    }


def render_progress(
    done: int,
    total: int,
    *,
    converted: int,
    copied: int,
    skipped: int,
    failed: int,
    speed: float,
    eta: float,
    width: int = 24,
    tty: bool = True,
) -> str:
    done = _safe_int(done, 0)
    total = _safe_int(total, 0)
    converted = _safe_int(converted, 0)
    copied = _safe_int(copied, 0)
    skipped = _safe_int(skipped, 0)
    failed = _safe_int(failed, 0)
    speed = _safe_float(speed)
    eta = _safe_float(eta)
    width = max(1, _safe_int(width, 24))
    if not tty:
        return (
            f"[{done}/{total}] convertiti={converted} copiati={copied} "
            f"già_fatti={skipped} falliti={failed} | "
            f"{human_bytes(speed)}/s | ETA {human_duration(eta)}"
        )
    fraction = 1.0 if total <= 0 else min(1.0, max(0.0, done / total))
    filled = int(width * fraction)
    bar = "#" * filled + "-" * (width - filled)
    return (
        f"[{bar}] {fraction * 100:3.0f}% | {done}/{total} | "
        f"conv={converted} cop={copied} skip={skipped} fail={failed} | "
        f"{human_bytes(speed)}/s | ETA {human_duration(eta)}"
    )


def format_summary(s: dict) -> str:
    s = _row_dict(s)
    total = _safe_int(s.get("total"), 0)
    converted = _safe_int(s.get("converted"), 0)
    copied = _safe_int(s.get("copied"), 0)
    skipped = _safe_int(s.get("skipped"), 0)
    failed = _safe_int(s.get("failed"), 0)
    src_done = _safe_int(s.get("src_done"), 0)
    dst_done = _safe_int(s.get("dst_done"), 0)
    saved = _safe_int(s.get("saved"), 0)
    percent = _safe_float(s.get("percent"))
    elapsed = _safe_float(s.get("elapsed"))
    speed = _safe_float(s.get("speed"))
    lines = [
        f"File considerati: {total}",
        f"Convertiti: {converted}  copiati: {copied}  "
        f"già completati: {skipped}  falliti: {failed}",
        f"Dimensione originale elaborata: {human_bytes(src_done)}",
        f"Dimensione risultante: {human_bytes(dst_done)}",
        f"Spazio risparmiato: {human_bytes(saved)} ({percent:.2f}%)",
        f"Tempo: {human_duration(elapsed)}  "
        f"velocità media: {human_bytes(speed)}/s",
    ]
    if failed:
        lines.append("Alcuni file non sono stati elaborati: vedere il report CSV.")
    return "\n".join(lines)
