"""CSV report and aggregate statistics."""

from __future__ import annotations

import csv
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


def write_report(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".report-", suffix=".tmp")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                src = int(row.get("src_size") or 0)
                dst = row.get("dest_size")
                saved = (src - int(dst)) if dst is not None else ""
                pct = f"{(saved / src * 100):.2f}" if dst is not None and src else ""
                writer.writerow({
                    "source": row.get("rel", ""),
                    "destination": row.get("dest_rel", ""),
                    "kind": row.get("kind", ""),
                    "operation": row.get("operation", ""),
                    "status": row.get("status", ""),
                    "source_size": src,
                    "dest_size": "" if dst is None else int(dst),
                    "saved_bytes": saved,
                    "saved_percent": pct,
                    "metadata_verification": row.get("verification", ""),
                    "reason": row.get("reason", ""),
                    "error": row.get("error", ""),
                    "source_sha256": row.get("src_sha256") or "",
                    "dest_sha256": row.get("dest_sha256") or "",
                    "updated_at": row.get("updated_at", ""),
                })
        with open(tmp, "rb") as f:
            os.fsync(f.fileno())
        os.replace(tmp, path)
        fsync_dir(path.parent)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def summarize(rows: list[dict], elapsed: float) -> dict:
    converted = [r for r in rows if r.get("status") == "converted"]
    copied = [r for r in rows if r.get("status") == "copied"]
    skipped = [r for r in rows if r.get("status") == "skipped"]
    failed = [r for r in rows if r.get("status") == "failed"]
    done = converted + copied
    src_done = sum(int(r.get("src_size") or 0) for r in done)
    dst_done = sum(int(r.get("dest_size") or 0) for r in done)
    saved = src_done - dst_done
    src_all = sum(int(r.get("src_size") or 0) for r in rows)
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
    if not tty:
        return (
            f"[{done}/{total}] convertiti={converted} copiati={copied} "
            f"già_fatti={skipped} falliti={failed} | "
            f"{human_bytes(speed)}/s | ETA {human_duration(eta)}"
        )
    fraction = 1.0 if total <= 0 else min(1.0, done / total)
    filled = int(width * fraction)
    bar = "#" * filled + "-" * (width - filled)
    return (
        f"[{bar}] {fraction * 100:3.0f}% | {done}/{total} | "
        f"conv={converted} cop={copied} skip={skipped} fail={failed} | "
        f"{human_bytes(speed)}/s | ETA {human_duration(eta)}"
    )


def format_summary(s: dict) -> str:
    lines = [
        f"File considerati: {s['total']}",
        f"Convertiti: {s['converted']}  copiati: {s['copied']}  "
        f"già completati: {s['skipped']}  falliti: {s['failed']}",
        f"Dimensione originale elaborata: {human_bytes(s['src_done'])}",
        f"Dimensione risultante: {human_bytes(s['dst_done'])}",
        f"Spazio risparmiato: {human_bytes(s['saved'])} ({s['percent']:.2f}%)",
        f"Tempo: {human_duration(s['elapsed'])}  "
        f"velocità media: {human_bytes(s['speed'])}/s",
    ]
    if s["failed"]:
        lines.append("Alcuni file non sono stati elaborati: vedere il report CSV.")
    return "\n".join(lines)
