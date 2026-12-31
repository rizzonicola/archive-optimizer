#!/usr/bin/env python3
"""Ottimizzatore locale di archivi fotografici e video.

Uso tipico:
  python archive_optimizer.py --input Archivio --output Ottimizzato --profile balanced
"""

from __future__ import annotations

import argparse
import concurrent.futures as futures
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
from collections import deque
from pathlib import Path

from optimizer.planner import build_plan, check_overlap
from optimizer.processor import (
    Config,
    Processor,
    Result,
    cleanup_stale_staging,
    params_for,
)
from optimizer.report import (
    format_summary,
    render_progress,
    summarize,
    write_report,
)
from optimizer.source import DirSource, Entry, ZipSource
from optimizer.state import State, new_run_id
from optimizer.tools import Tools, detect_tools, nix_hint
from optimizer.tuning import recommended_jobs
from optimizer.util import (
    Interrupted,
    OptimizerError,
    abort_requested,
    clear_abort,
    human_bytes,
    install_signal_handlers,
    output_lock,
    restore_signal_handlers,
)

PROFILE_DEFAULTS = {
    "archive": {"crf": 20, "photo_quality": 100, "keep_metadata": True},
    "balanced": {"crf": 28, "photo_quality": 88, "keep_metadata": False},
    "compact": {"crf": 32, "photo_quality": 82, "keep_metadata": False},
}
_JSON_EVENTS = False
_EVENT_OUT = None
_OPUS_BITRATE_RE = re.compile(r"\d{2,4}k")


# Bidi controls and zero-width characters: a file name containing them
# can visually reorder or hide parts of a path in terminal/log output.
_BIDI_OR_INVISIBLE = frozenset(
    list(range(0x200B, 0x2010))       # ZWSP..RLM
    + list(range(0x202A, 0x202F))     # bidi embeddings/overrides
    + list(range(0x2060, 0x2065))     # word joiner, invisible operators
    + list(range(0x2066, 0x206A))     # bidi isolates
    + [0xFEFF]                        # BOM / zero-width no-break space
)


def _safe_terminal(text: object, *, allow_newlines: bool = False) -> str:
    """Render arbitrary file names without terminal escape injection.

    Control characters, bidi/zero-width characters and lone surrogates
    (non-UTF-8 file names decoded with surrogateescape) become visible
    ``\\xNN`` / ``\\uXXXX`` escapes; ordinary Unicode text is preserved.
    Newlines are escaped too -- a name must not forge extra log lines --
    unless the caller is printing its own multi-line message
    (``allow_newlines=True``, summary only).
    """
    out: list[str] = []
    for ch in str(text):
        code = ord(ch)
        if ch == "\n" and allow_newlines:
            out.append("\n")
        elif code < 0x20 or 0x7F <= code < 0xA0:
            out.append(f"\\x{code:02x}")
        elif 0xD800 <= code <= 0xDFFF or code in _BIDI_OR_INVISIBLE:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    return "".join(out)


def _print(text: object = "", *, allow_newlines: bool = False, **kwargs) -> None:
    print(_safe_terminal(text, allow_newlines=allow_newlines), **kwargs)


def _eprint(text: object = "", *, allow_newlines: bool = False, **kwargs) -> None:
    kwargs.setdefault("file", sys.stderr)
    print(_safe_terminal(text, allow_newlines=allow_newlines), **kwargs)


def _emit(event: str, **data) -> None:
    global _EVENT_OUT
    if not _JSON_EVENTS or _EVENT_OUT is None:
        return
    try:
        # ensure_ascii=True also escapes lone surrogates from non-UTF-8
        # names, so the event stream is always plain ASCII bytes.
        _EVENT_OUT.write(
            json.dumps({"event": event, **data}, ensure_ascii=True) + "\n"
        )
        _EVENT_OUT.flush()
    except (OSError, ValueError, TypeError):
        # The event pipe disappeared (GUI closed): keep the work running.
        _EVENT_OUT = None


def _error(message: str, code: int = 1) -> int:
    _emit("error", message=message)
    _eprint(f"ERRORE: {message}")
    return code


def _finish_state(state: State, run_id: str, status: str) -> bool:
    try:
        state.finish_run(run_id, status)
        return True
    except Exception as exc:  # noqa: BLE001 - reported, never a traceback
        _eprint(f"ATTENZIONE: stato finale non salvato: {exc}")
        return False


def _positive(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("deve essere >= 1")
    return n


def _bounded(low: int, high: int):
    def parse(value: str) -> int:
        n = int(value)
        if not low <= n <= high:
            raise argparse.ArgumentTypeError(f"deve essere tra {low} e {high}")
        return n

    return parse


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Converte JPEG/PNG in JPEG XL e video in AV1 senza toccare gli originali.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        epilog=(
            "Codici di uscita: 0 = completato; 1 = errore di configurazione, "
            "strumenti, stato o report; 2 = completato con almeno un file "
            "fallito (vedere il report CSV) — attenzione: argparse usa 2 "
            "anche per errori di sintassi della riga di comando, nel qual "
            "caso stampa l'uso su stderr e nessun lavoro viene avviato né "
            "alcun report scritto; 130 = interrotto, riprendere con --resume."
        ),
    )
    p.add_argument("--input", required=True, help="cartella o archivio ZIP/ZIP64 di origine")
    p.add_argument("--output", required=True, help="cartella di destinazione distinta")
    p.add_argument("--profile", choices=sorted(PROFILE_DEFAULTS), default="balanced",
                   help="preset di qualità per foto e video")
    p.add_argument("--crf", type=int, help="CRF video (0-63), sostituisce quello del profilo")
    p.add_argument("--photo-quality", type=int,
                   help="qualità JPEG XL 0-100 (100 = lossless JPEG ricostruibile)")
    p.add_argument("--keep-metadata", action=argparse.BooleanOptionalAction, default=None,
                   help="conserva EXIF, GPS, date e tag (default: dipende dal profilo)")
    p.add_argument("--preset", type=int, default=6, help="preset SVT-AV1 (0-13)")
    p.add_argument("--jobs", type=_bounded(1, 64), default=recommended_jobs(),
                   help="massimo numero di lavori paralleli, 1-64 "
                        "(consigliato: metà delle CPU disponibili, max 8)")
    p.add_argument("--video-jobs", type=_bounded(1, 16), default=1,
                   help="massimo numero di conversioni video simultanee, 1-16 "
                        "e non più di --jobs")
    p.add_argument("--temp-dir", default=None,
                   help="cartella per estrazioni temporanee (fuori da input e output)")
    p.add_argument("--state-db", default=None,
                   help="percorso del database SQLite di stato (fuori da input e output)")
    p.add_argument("--dry-run", action="store_true",
                   help="mostra il piano senza scrivere nulla e senza lock "
                        "(il piano riflette l'output al momento della scansione "
                        "e può diventare obsoleto)")
    p.add_argument("--sample", type=_positive, default=None, help="elabora solo N file")
    p.add_argument("--resume", action="store_true", help="riprende un'elaborazione interrotta")
    p.add_argument("--overwrite", action=argparse.BooleanOptionalAction, default=False,
                   help="consente di sostituire file già presenti in output "
                        "e un report CSV già esistente")
    p.add_argument("--verify", action="store_true", help="verifiche approfondite aggiuntive")
    p.add_argument("--audio-mode", choices=("copy", "opus"), default="copy")
    p.add_argument("--opus-bitrate", default="160k",
                   help="bitrate Opus se --audio-mode=opus, formato NNk-NNNNk (es. 160k)")
    p.add_argument("--report", default=None,
                   help="percorso del report CSV finale (fuori da input e output; "
                        "se esiste già serve --overwrite o --resume)")
    p.add_argument("--timeout", type=_bounded(0, 86400), default=0,
                   help="timeout per singolo strumento in secondi, 0-86400 "
                        "(0 = nessun timeout)")
    p.add_argument("--jxl-effort", type=_bounded(1, 10), default=7,
                   help="effort cjxl (1-10; ridotto automaticamente al massimo "
                        "supportato dal cjxl installato)")
    p.add_argument("--json-events", action="store_true", help=argparse.SUPPRESS)
    args = p.parse_args(argv)

    defaults = PROFILE_DEFAULTS[args.profile]
    if args.crf is None:
        args.crf = defaults["crf"]
    if args.photo_quality is None:
        args.photo_quality = defaults["photo_quality"]
    if args.keep_metadata is None:
        args.keep_metadata = defaults["keep_metadata"]
    if args.dry_run and args.resume:
        p.error("--dry-run e --resume non possono essere combinati: "
                "il dry-run non legge né scrive lo stato")
    if not (0 <= args.crf <= 63):
        p.error("--crf deve essere tra 0 e 63")
    if not (0 <= args.photo_quality <= 100):
        p.error("--photo-quality deve essere tra 0 e 100")
    if args.photo_quality == 100 and not args.keep_metadata:
        p.error(
            "--photo-quality 100 richiede --keep-metadata: la ricostruzione JPEG "
            "byte-identica conserva anche i metadati. Usa una qualità <= 99 per "
            "rimuoverli."
        )
    if not (0 <= args.preset <= 13):
        p.error("--preset deve essere tra 0 e 13")
    if args.video_jobs > args.jobs:
        p.error("--video-jobs non può superare --jobs")
    if not _OPUS_BITRATE_RE.fullmatch(args.opus_bitrate):
        p.error("--opus-bitrate deve avere formato NNk-NNNNk (es. 160k)")
    return args


def _default_state_path(input_path: Path, output_path: Path) -> Path:
    base = os.environ.get("XDG_STATE_HOME")
    root = Path(base) if base else Path.home() / ".local" / "state"
    digest = hashlib.sha256(
        f"{input_path.resolve()}\0{output_path.resolve()}".encode(
            "utf-8", "surrogateescape"
        )
    ).hexdigest()[:20]
    return root / "archive_optimizer" / f"{digest}.sqlite3"


def _default_report_path(output_path: Path) -> Path:
    return output_path.parent / f"{output_path.name}_report.csv"


def _print_tools(tools: Tools) -> None:
    for name in ("cjxl", "djxl", "ffmpeg", "ffprobe", "exiftool"):
        if name in tools.versions:
            _print(f"{name}: {tools.versions[name]}")
    for warning in tools.warnings:
        _eprint(f"ATTENZIONE: {warning}")
    if not tools.photo_ready or not tools.video_ready:
        _eprint(nix_hint())
    if tools.photo_ready:
        _print("Fotografie: JPEG/PNG -> JPEG XL con verifica")
    else:
        _print("Fotografie: nessuna conversione (copia invariata)")
    if tools.video_ready:
        _print("Video: AV1 via libsvtav1 disponibile")
    else:
        _print("Video: nessuna conversione (copia invariata)")
    _emit(
        "tools",
        photo_ready=tools.photo_ready,
        video_ready=tools.video_ready,
        versions=tools.versions,
        warnings=tools.warnings,
    )


def _lexists(path: Path) -> bool:
    return os.path.lexists(path)


def _within(path: Path, root: Path) -> bool:
    return path == root or path.is_relative_to(root)


def _same_file(a: Path, b: Path) -> bool:
    if not (_lexists(a) and _lexists(b)):
        return False
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _check_parent_writable(label: str, path: Path) -> None:
    """Verify the nearest existing ancestor can receive new files.

    Nothing is created: this is a preflight so a doomed report/state/temp
    location fails before any conversion work, not after it.
    """
    ancestor = path.absolute().parent
    while not _lexists(ancestor):
        if ancestor.parent == ancestor:
            break
        ancestor = ancestor.parent
    if not ancestor.is_dir():
        raise OptimizerError(
            f"{label}: la cartella padre non è utilizzabile: {path.parent}"
        )
    if not os.access(ancestor, os.W_OK | os.X_OK):
        raise OptimizerError(
            f"{label}: cartella padre non scrivibile: {ancestor}"
        )


def _check_regular_file_path(label: str, path: Path) -> None:
    if not _lexists(path):
        return
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode):
        raise OptimizerError(
            f"{label} è un symlink, rifiutato per sicurezza: {path}"
        )
    if stat.S_ISDIR(info.st_mode):
        raise OptimizerError(f"{label} è una directory, serve un file: {path}")
    if not stat.S_ISREG(info.st_mode):
        raise OptimizerError(
            f"{label} non è un file regolare (FIFO/device/socket): {path}"
        )


def _validate_paths(args: argparse.Namespace) -> tuple[Path, Path, Path, Path, Path]:
    inp = Path(args.input).expanduser()
    out = Path(args.output).expanduser()
    if not inp.exists():
        raise OptimizerError(f"input inesistente: {inp}")
    if not inp.is_dir():
        info = inp.stat()
        if not stat.S_ISREG(info.st_mode):
            raise OptimizerError(f"l'input non è una cartella né un file regolare: {inp}")
    if _lexists(out) and not out.is_dir():
        raise OptimizerError(f"l'output esiste ma non è una cartella: {out}")
    if inp.is_dir():
        check_overlap(inp, out)
    else:
        if _within(inp.resolve(), out.resolve()):
            raise OptimizerError(
                "l'archivio di input è contenuto nella cartella di output"
            )
    if _same_file(inp, out):
        raise OptimizerError("input e output sono lo stesso percorso")

    temp = Path(args.temp_dir or tempfile.gettempdir()).expanduser()
    if _lexists(temp) and not temp.is_dir():
        raise OptimizerError(f"la cartella temporanea non è una cartella: {temp}")
    state = Path(args.state_db).expanduser() if args.state_db else _default_state_path(inp, out)
    report = Path(args.report).expanduser() if args.report else _default_report_path(out)

    input_real = inp.resolve()
    output_real = out.resolve()
    for label, path in (
        ("--temp-dir", temp), ("--state-db", state), ("--report", report),
    ):
        real = path.resolve()
        if _within(real, input_real):
            raise OptimizerError(f"{label} non può stare dentro l'input (originale protetto)")
        if _within(real, output_real):
            raise OptimizerError(f"{label} non può stare dentro l'output")
    _check_regular_file_path("--state-db", state)
    _check_regular_file_path("--report", report)
    # SQLite sidecars live next to the state file; the report must not be
    # one of them, and report/state must be genuinely distinct files
    # (hardlink aliases included).
    sidecars = {
        Path(str(state.resolve()) + suffix)
        for suffix in ("", "-wal", "-shm", "-journal")
    }
    if report.resolve() in sidecars or _same_file(report, state):
        raise OptimizerError("--report e --state-db devono essere file distinti")
    for label, path in (
        ("--temp-dir", temp), ("--state-db", state), ("--report", report),
    ):
        if _same_file(path, inp):
            raise OptimizerError(f"{label} è lo stesso file dell'input")
        if _same_file(path, out):
            raise OptimizerError(f"{label} è lo stesso percorso dell'output")

    if args.dry_run:
        # A dry run writes nothing: locations are still validated above,
        # but an existing report or an unwritable parent must not block it.
        return inp, out, temp, state, report

    if _lexists(report) and not (args.overwrite or args.resume):
        raise OptimizerError(
            f"il report esiste già e non verrà sovrascritto: {report} "
            "(usare --overwrite, --resume o un altro percorso --report)"
        )
    if _lexists(out):
        if not os.access(out, os.W_OK | os.X_OK):
            raise OptimizerError(f"la cartella di output non è scrivibile: {out}")
    else:
        _check_parent_writable("--output", out)
    if _lexists(temp):
        if not os.access(temp, os.W_OK | os.X_OK):
            raise OptimizerError(f"la cartella temporanea non è scrivibile: {temp}")
    else:
        _check_parent_writable("--temp-dir", temp)
    _check_parent_writable("--state-db", state)
    _check_parent_writable("--report", report)
    if _lexists(state) and not os.access(state, os.W_OK):
        raise OptimizerError(f"il database di stato non è scrivibile: {state}")
    return inp, out, temp, state, report


def _check_alias_with_source(
    source: DirSource | ZipSource, state: Path, report: Path
) -> None:
    """Reject state/report hardlinked to a scanned input file.

    Path checks cannot see hardlink aliases; the directory scan already
    captured each entry's (dev, ino), so this is O(N) with no extra I/O.
    Writing state through such an alias would modify an original.
    """
    identities = {
        (e.source_dev, e.source_ino)
        for e in getattr(source, "entries", [])
        if getattr(e, "source_dev", None) is not None
        and getattr(e, "source_ino", None) is not None
    }
    if not identities:
        return
    for label, path in (("--state-db", state), ("--report", report)):
        if not _lexists(path):
            continue
        info = os.lstat(path)
        if (info.st_dev, info.st_ino) in identities:
            raise OptimizerError(f"{label} è lo stesso file dell'input (hardlink)")


def _open_source(inp: Path) -> DirSource | ZipSource:
    if inp.is_dir():
        return DirSource(inp)
    try:
        return ZipSource(inp)
    except OptimizerError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise OptimizerError(f"input non è una cartella né uno ZIP leggibile: {exc}") from exc


def _dry_run(plan) -> int:
    _print()
    _print(f"Piano per {plan.total_entries} file ({len(plan.entries)} selezionati):")
    total = 0
    for index, e in enumerate(plan.entries):
        if index % 1000 == 0 and abort_requested():
            _eprint("Dry run interrotto.")
            return 130
        total += e.size
        if e.planned_action == "convert":
            dest, action = e.primary_rel, "CONVERT"
        elif e.planned_action == "conflict":
            dest, action = e.copy_rel, "CONFLICT"
        else:
            dest, action = e.copy_rel, "COPY"
        reason = f"  [{e.plan_reason}]" if e.plan_reason else ""
        _print(f"  {action:8} {e.rel} -> {dest}{reason}")
    _print(f"Byte di input selezionati: {human_bytes(total)}")
    _print(
        "Dry run: nessun file è stato scritto, nessun lock acquisito e "
        "l'output non è stato creato. Il piano riflette l'output al "
        "momento della scansione e può diventare obsoleto se l'output "
        "cambia prima dell'esecuzione reale."
    )
    return 130 if abort_requested() else 0


def _make_dirs(output: Path, directories: list[str]) -> tuple[list[str], set[str]]:
    """Create planned directories; a conflict never aborts the whole run.

    Returns ``(warnings, failed)`` where ``failed`` holds the relative
    directory paths that could not be created or are blocked by a file /
    symlink / special entry.  Entries under a failed directory are marked
    failed individually by the caller.
    """
    root = output.resolve()
    warnings: list[str] = []
    failed: set[str] = set()
    ordered = sorted(directories, key=lambda rel: (rel.count("/"), rel))
    for rel in ordered:
        if abort_requested():
            break
        dest = root / Path(rel)
        try:
            parent = dest.parent.resolve()
        except OSError as exc:
            warnings.append(f"directory di destinazione non verificabile: {rel!r} ({exc})")
            failed.add(rel)
            continue
        if not _within(parent, root):
            warnings.append(f"directory di destinazione non sicura: {rel!r}")
            failed.add(rel)
            continue
        if _lexists(dest):
            info = os.lstat(dest)
            if stat.S_ISDIR(info.st_mode):
                continue
            warnings.append(
                f"directory di destinazione bloccata da un elemento esistente: {rel!r}"
            )
            failed.add(rel)
            continue
        try:
            dest.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            if dest.is_dir() and not dest.is_symlink():
                continue
            warnings.append(
                f"directory di destinazione bloccata da un elemento esistente: {rel!r}"
            )
            failed.add(rel)
        except OSError as exc:
            warnings.append(f"directory di destinazione non creata: {rel!r} ({exc})")
            failed.add(rel)
    return warnings, failed


def _needed_directories(plan, sample: int | None) -> list[str]:
    if sample is None:
        return list(plan.directories)
    # A sample must not materialise the whole empty-directory tree: only
    # the ancestors of the selected destinations are needed.
    needed: set[str] = set()
    for entry in plan.entries:
        dest = entry.primary_rel if entry.planned_action == "convert" else entry.copy_rel
        parts = (dest or "").split("/")[:-1]
        for i in range(1, len(parts) + 1):
            needed.add("/".join(parts[:i]))
    return sorted(needed)


def _current_row(entry: Entry, result: Result) -> dict:
    return {
        "key": entry.key,
        "rel": entry.rel,
        "dest_rel": result.dest_rel,
        "kind": entry.kind,
        "operation": result.operation,
        "status": result.status,
        "src_size": entry.size,
        "dest_size": result.dest_size,
        "verification": result.verification,
        "reason": result.reason,
        "error": result.error,
        "src_sha256": result.src_sha256 or None,
        "dest_sha256": result.dest_sha256 or None,
        "updated_at": "",
    }


def _merge_report_rows(
    entries: list[Entry],
    current_by_key: dict[str, dict],
    db_rows: list[dict],
) -> list[dict]:
    """One current-run row per selected entry, in O(N).

    The current run's outcome is authoritative (a resume ``skipped`` is
    shown as ``skipped``, not as the historical ``copied``); database rows
    only fill gaps for entries the current run somehow did not record.
    """
    keys = {e.key for e in entries}
    db_by_key = {r["key"]: r for r in db_rows if r.get("key") in keys}
    rows: list[dict] = []
    for entry in entries:
        current = current_by_key.get(entry.key)
        if current is not None:
            row = dict(current)
            stored = db_by_key.get(entry.key)
            if stored:
                if not row.get("updated_at"):
                    row["updated_at"] = stored.get("updated_at", "")
                if row.get("status") == "skipped":
                    for field in ("src_sha256", "dest_sha256"):
                        if not row.get(field):
                            row[field] = stored.get(field)
            rows.append(row)
        elif entry.key in db_by_key:
            rows.append(dict(db_by_key[entry.key]))
        else:
            rows.append({
                "key": entry.key, "rel": entry.rel, "dest_rel": "",
                "kind": entry.kind, "operation": "none",
                "status": "interrupted", "src_size": entry.size,
                "dest_size": None, "verification": "",
                "reason": "non elaborato in questa esecuzione",
                "error": "", "src_sha256": None, "dest_sha256": None,
                "updated_at": "",
            })
    return rows


def _synthetic_result(entry: Entry, status: str, reason: str) -> Result:
    return Result(entry.key, "", "none", status, reason=reason)


def _execute(
    args: argparse.Namespace,
    source: DirSource | ZipSource,
    plan,
    tools: Tools,
    output: Path,
    temp: Path,
    report_path: Path,
    state: State,
    run_id: str,
    records: dict[str, dict],
    owned_records: dict[str, dict],
) -> int:
    """Run the plan.  The caller holds ``output_lock`` for the whole call."""
    started = time.monotonic()
    interrupted = abort_requested()
    staging = output / f".opt-staging-{run_id}"
    failed_dirs: set[str] = set()

    if not interrupted:
        try:
            removed_staging = cleanup_stale_staging(output, run_id)
        except Exception as exc:  # noqa: BLE001 - stale staging is not fatal
            _eprint(f"ATTENZIONE: pulizia staging obsoleto non riuscita: {exc}")
        else:
            for removed in removed_staging:
                _eprint(f"Staging obsoleto rimosso: {removed}")
        try:
            staging.mkdir(parents=True, exist_ok=True)
            if staging.is_symlink() or not staging.is_dir():
                raise OptimizerError(f"staging non è una cartella sicura: {staging}")
            (staging / ".opt-staging").write_text(run_id + "\n", encoding="ascii")
        except OSError as exc:
            raise OptimizerError(f"impossibile creare lo staging: {exc}") from exc
        dir_warnings, failed_dirs = _make_dirs(
            output, _needed_directories(plan, args.sample)
        )
        for warning in dir_warnings:
            _eprint(f"ATTENZIONE: {warning}")
            _emit("warning", message=warning)
        interrupted = abort_requested()

    cfg = Config(
        output_root=output,
        staging_dir=staging,
        temp_dir=temp,
        tools=tools,
        state=state,
        run_id=run_id,
        overwrite=args.overwrite,
        verify=args.verify,
        audio_mode=args.audio_mode,
        opus_bitrate=args.opus_bitrate,
        crf=args.crf,
        preset=args.preset,
        photo_quality=args.photo_quality,
        keep_metadata=args.keep_metadata,
        jxl_effort=args.jxl_effort,
        timeout=args.timeout,
        video_jobs=args.video_jobs,
        owned_records=owned_records,
    )
    processor = Processor(cfg, source, records)

    total = len(plan.entries)
    total_bytes = sum(e.size for e in plan.entries)
    _emit("start", total=total, bytes_total=total_bytes)
    counts = {"converted": 0, "copied": 0, "skipped": 0, "failed": 0,
              "interrupted": 0}
    done = 0
    done_bytes = 0
    current_by_key: dict[str, dict] = {}
    state_failures = 0
    last_print = 0.0
    tty = sys.stdout.isatty()

    def report_progress(force: bool = False) -> None:
        nonlocal last_print
        now = time.monotonic()
        interval = 0.5 if _JSON_EVENTS else (0.2 if tty else 3.0)
        if not force and now - last_print < interval:
            return
        last_print = now
        elapsed = max(now - started, 0.001)
        speed = done_bytes / elapsed
        remaining_bytes = max(total_bytes - done_bytes, 0)
        eta = remaining_bytes / speed if speed > 0 else 0
        if _JSON_EVENTS:
            _emit(
                "progress", done=done, total=total,
                converted=counts["converted"], copied=counts["copied"],
                skipped=counts["skipped"], failed=counts["failed"],
                interrupted=counts["interrupted"],
                speed=speed, eta=eta, bytes_done=done_bytes,
                bytes_total=total_bytes,
            )
            return
        line = render_progress(
            done, total, converted=counts["converted"],
            copied=counts["copied"], skipped=counts["skipped"],
            failed=counts["failed"], speed=speed, eta=eta, tty=tty,
        )
        if tty:
            print(f"\r{line}\x1b[K", end="", flush=True)
        else:
            print(line, flush=True)

    def record(entry: Entry, result: Result, *, save_state: bool = True) -> None:
        nonlocal done, done_bytes, state_failures
        if result.status not in counts:
            result.status = "failed"
        counts[result.status] += 1
        done += 1
        done_bytes += entry.size
        row = _current_row(entry, result)
        current_by_key[entry.key] = row
        _emit(
            "file", status=result.status, source=entry.rel,
            destination=result.dest_rel, operation=result.operation,
            reason=result.reason, error=result.error,
        )
        # Skipped/interrupted rows are current-run report facts only:
        # persisting them would overwrite the historical converted/copied
        # record that a later --resume relies on.
        if not save_state or result.status in ("skipped", "interrupted"):
            return
        try:
            fingerprint = result.src_fingerprint
            if not fingerprint:
                try:
                    fingerprint = source.fingerprint(entry)
                except Exception:  # noqa: BLE001
                    fingerprint = "source-non-piu-leggibile"
            params = (
                {} if result.operation.startswith("copy")
                else params_for(cfg, entry)
            )
            state.save(
                run_id, entry,
                src_fingerprint=fingerprint,
                dest_rel=result.dest_rel,
                operation=result.operation,
                status=result.status,
                src_sha256=result.src_sha256 or None,
                dest_size=result.dest_size,
                dest_sha256=result.dest_sha256 or None,
                params=params,
                verification=result.verification,
                reason=result.reason,
                error=result.error,
            )
        except Exception as exc:  # noqa: BLE001 - keep collecting results
            state_failures += 1
            note = f"stato non salvato per questo file: {exc}"
            row["error"] = f"{row['error']}; {note}" if row["error"] else note
            _eprint(f"ATTENZIONE: {note} ({entry.rel})")

    def record_interrupted(entry: Entry, reason: str) -> None:
        record(
            entry, _synthetic_result(entry, "interrupted", reason),
            save_state=False,
        )

    def is_video(entry: Entry) -> bool:
        return entry.kind == "video" and entry.planned_action == "convert"

    # Entries whose destination directory is blocked fail individually;
    # the rest of the run proceeds.  Two queues (videos / everything else,
    # each in plan order) keep anti head-of-line scheduling O(N) even
    # with tens of thousands of queued videos.
    video_queue: deque[tuple[int, Entry]] = deque()
    other_queue: deque[tuple[int, Entry]] = deque()
    for seq, entry in enumerate(plan.entries):
        dest = entry.primary_rel if entry.planned_action == "convert" else entry.copy_rel
        parts = (dest or "").split("/")[:-1]
        ancestors = {"/".join(parts[:i]) for i in range(1, len(parts) + 1)}
        if ancestors & failed_dirs:
            blocked = _synthetic_result(
                entry, "failed",
                "directory di destinazione bloccata da un elemento esistente",
            )
            blocked.dest_rel = dest or ""
            record(entry, blocked)
        elif is_video(entry):
            video_queue.append((seq, entry))
        else:
            other_queue.append((seq, entry))

    # The temp directory is created only when a conversion can need it
    # (ZIP materialisation); a creation failure degrades per-file through
    # the processor's copy fallback instead of aborting copies too.
    if not interrupted and (
        video_queue
        or any(
            e.planned_action == "convert" and e.kind in ("jpeg", "png")
            for _seq, e in other_queue
        )
    ):
        try:
            temp.mkdir(parents=True, exist_ok=True)
            if not temp.is_dir() or _within(temp.resolve(), output.resolve()):
                raise OptimizerError(f"cartella temporanea non sicura: {temp}")
        except (OSError, OptimizerError) as exc:
            _eprint(f"ATTENZIONE: cartella temporanea non creata: {exc}")

    pending: dict[futures.Future, tuple[Entry, bool]] = {}
    video_inflight = 0

    def collect(fut: futures.Future, entry: Entry, was_video: bool) -> None:
        nonlocal interrupted, video_inflight
        if was_video:
            video_inflight -= 1
        try:
            result = fut.result()
        except futures.CancelledError:
            interrupted = True
            record_interrupted(entry, "interruzione richiesta prima dell'avvio")
            return
        except Interrupted:
            interrupted = True
            record_interrupted(entry, "interruzione richiesta durante l'elaborazione")
            return
        except Exception as exc:  # noqa: BLE001 - per-file failure, reported
            result = _synthetic_result(entry, "failed", "")
            result.error = str(exc)
        record(entry, result)

    executor = futures.ThreadPoolExecutor(max_workers=args.jobs)
    try:
        while video_queue or other_queue or pending:
            if abort_requested() and not interrupted:
                interrupted = True
                for fut in list(pending):
                    fut.cancel()
            if not interrupted:
                # Bounded submission with anti head-of-line scheduling: at
                # most ``video_jobs`` videos in flight; photos and copies
                # behind a queued video are submitted around it.  Between
                # the two queue heads the earlier plan entry wins.
                while len(pending) < args.jobs and (video_queue or other_queue):
                    video_ready = (
                        bool(video_queue) and video_inflight < args.video_jobs
                    )
                    if video_ready and (
                        not other_queue
                        or video_queue[0][0] < other_queue[0][0]
                    ):
                        _seq, entry = video_queue.popleft()
                        was_video = True
                    elif other_queue:
                        _seq, entry = other_queue.popleft()
                        was_video = False
                    else:
                        break
                    fut = executor.submit(processor.process, entry)
                    pending[fut] = (entry, was_video)
                    if was_video:
                        video_inflight += 1
            if not pending:
                break
            finished, _ = futures.wait(
                pending, timeout=0.5, return_when=futures.FIRST_COMPLETED
            )
            for fut in finished:
                entry, was_video = pending.pop(fut)
                collect(fut, entry, was_video)
            report_progress()
    finally:
        # Whatever the workers finished during shutdown is collected and
        # recorded below: a published output must not be orphaned from
        # state/report just because the run was interrupted.
        executor.shutdown(wait=True, cancel_futures=True)
        for fut, (entry, was_video) in list(pending.items()):
            pending.pop(fut)
            collect(fut, entry, was_video)
        for _seq, entry in sorted(
            [*video_queue, *other_queue], key=lambda item: item[0]
        ):
            record_interrupted(
                entry, "interruzione richiesta prima dell'elaborazione",
            )
        video_queue.clear()
        other_queue.clear()
        if staging.is_dir() and not staging.is_symlink():
            try:
                shutil.rmtree(staging)
            except OSError as exc:
                _eprint(f"ATTENZIONE: staging non rimosso ({staging}): {exc}")
        report_progress(force=True)
        if tty:
            print()

    if abort_requested():
        interrupted = True
    elapsed = time.monotonic() - started

    report_failed = False
    try:
        db_rows = state.report_rows(run_id)
    except Exception as exc:  # noqa: BLE001 - report from current rows
        db_rows = []
        state_failures += 1
        _eprint(f"ATTENZIONE: righe di stato non leggibili per il report: {exc}")
    rows = _merge_report_rows(plan.entries, current_by_key, db_rows)
    try:
        write_report(report_path, rows)
        _print(f"Report CSV: {report_path}")
    except Exception as exc:  # noqa: BLE001 - summary/exit must tell the truth
        report_failed = True
        _eprint(f"ERRORE: impossibile scrivere il report: {exc}")
    if abort_requested():
        interrupted = True

    summary = summarize(
        [current_by_key[e.key] for e in plan.entries if e.key in current_by_key],
        elapsed,
    )
    summary["interrupted"] = counts["interrupted"]
    summary["state_failures"] = state_failures
    summary["report_failed"] = report_failed
    summary["failed"] += state_failures + (1 if report_failed else 0)

    if interrupted:
        finish_status = "interrupted"
    elif counts["failed"] or state_failures or report_failed:
        finish_status = "partial"
    else:
        finish_status = "finished"
    finish_failed = not _finish_state(state, run_id, finish_status)
    if finish_failed:
        summary["failed"] += 1
        summary["state_failures"] = state_failures + 1

    _emit("summary", **summary)
    _print()
    _print(format_summary(summary), allow_newlines=True)
    if counts["interrupted"]:
        _print(f"Interrotti/non elaborati: {counts['interrupted']}")
    if state_failures or finish_failed:
        _eprint(
            "ATTENZIONE: alcuni salvataggi di stato sono falliti; "
            "il report resta la fonte dell'esito di questa esecuzione."
        )
    if report_failed:
        _eprint("ATTENZIONE: report CSV non scritto.")
    if interrupted:
        _eprint("Elaborazione interrotta: usare --resume per continuare.")
        return 130
    if report_failed or state_failures or finish_failed:
        return 1
    return 2 if counts["failed"] else 0


def _main(argv: list[str] | None = None) -> int:
    global _JSON_EVENTS, _EVENT_OUT
    args = parse_args(argv)
    if args.json_events:
        _JSON_EVENTS = True
        _EVENT_OUT = sys.stdout
        sys.stdout = sys.stderr

    try:
        inp, out, temp, state_path, report_path = _validate_paths(args)
    except OptimizerError as exc:
        return _error(str(exc))
    except OSError as exc:
        return _error(f"errore di I/O sui percorsi: {exc}")
    if args.resume and not state_path.exists():
        return _error("--resume richiesto ma il database di stato non esiste")

    try:
        tools = detect_tools()
    except Exception as exc:  # noqa: BLE001 - clean error, no traceback
        return _error(f"rilevamento strumenti fallito: {exc}")
    max_effort = getattr(tools, "jxl_max_effort", None)
    if max_effort is not None and args.jxl_effort > max_effort:
        clamped = max(1, int(max_effort))
        _eprint(
            f"ATTENZIONE: --jxl-effort {args.jxl_effort} supera il massimo "
            f"supportato dal cjxl installato ({clamped}); uso {clamped}."
        )
        _emit("warning", message=f"jxl-effort ridotto a {clamped}")
        args.jxl_effort = clamped
    max_preset = getattr(tools, "svt_max_preset", None)
    if max_preset is not None and args.preset > max_preset:
        clamped = max(0, int(max_preset))
        _eprint(
            f"ATTENZIONE: --preset {args.preset} supera il massimo "
            f"supportato dal libsvtav1 installato ({clamped}); uso {clamped}."
        )
        _emit("warning", message=f"preset SVT-AV1 ridotto a {clamped}")
        args.preset = clamped

    _print("Strumenti rilevati:")
    _print_tools(tools)
    _print(
        f"Profilo: {args.profile}  CRF video: {args.crf}  preset: {args.preset}  "
        f"qualità foto: {args.photo_quality}  metadati: "
        f"{'conservati' if args.keep_metadata else 'rimossi'}"
    )

    try:
        source = _open_source(inp)
    except OptimizerError as exc:
        return _error(str(exc))
    except OSError as exc:
        return _error(f"errore di I/O sull'input: {exc}")
    if abort_requested():
        source.close()
        return _error("elaborazione interrotta durante la scansione", 130)
    try:
        _check_alias_with_source(source, state_path, report_path)
    except OptimizerError as exc:
        source.close()
        return _error(str(exc))

    args.report = str(report_path)
    args.state_db = str(state_path)

    if args.dry_run:
        try:
            plan = build_plan(
                source, out, tools,
                overwrite=args.overwrite,
                owned_paths=set(),
                sample=args.sample,
                audio_mode=args.audio_mode,
            )
        except (OptimizerError, OSError) as exc:
            source.close()
            return _error(f"impossibile analizzare l'archivio: {exc}")
        for warning in plan.warnings:
            _eprint(f"ATTENZIONE: {warning}")
        _emit(
            "plan", total=plan.total_entries, selected=len(plan.entries),
            bytes_total=sum(e.size for e in plan.entries), dry_run=True,
        )
        code = _dry_run(plan)
        source.close()
        _emit("finished", code=code, dry_run=True)
        return code

    # The output lock comes before opening/creating state and before
    # building the plan: a second process must fail here without creating
    # an empty run, touching resume records, or planning against an
    # output tree another run is changing.  output_lock creates the
    # output directory (and leaves the empty .opt-lock file in place).
    state: State | None = None
    run_id = new_run_id()
    run_created = False
    try:
        with output_lock(out):
            if abort_requested():
                return _error("elaborazione interrotta prima dell'avvio", 130)
            # Re-validate under the lock: a report created while waiting
            # for the lock must still fail closed.
            inp, out, temp, state_path, report_path = _validate_paths(args)
            args.report = str(report_path)
            args.state_db = str(state_path)
            try:
                state = State(state_path)
                if args.resume:
                    run = state.find_resume_run(
                        str(inp.resolve()), str(out.resolve())
                    )
                    if not run:
                        return _error(
                            "nessuna elaborazione precedente da riprendere "
                            "per questo input/output"
                        )
                    run_id = run["run_id"]
                    records = state.records(run_id)
                    owned_records = state.owned_records(run_id)
                    state.set_run_params(run_id, vars(args))
                else:
                    records = {}
                    owned_records = {}
                    state.start_run(
                        run_id, str(inp.resolve()), str(out.resolve()),
                        vars(args),
                    )
                run_created = True
            except (OptimizerError, OSError, sqlite3.Error) as exc:
                return _error(f"impossibile aprire il database di stato: {exc}")

            try:
                plan = build_plan(
                    source, out, tools,
                    overwrite=args.overwrite,
                    owned_paths=set(owned_records),
                    sample=args.sample,
                    audio_mode=args.audio_mode,
                )
            except (OptimizerError, OSError) as exc:
                _finish_state(state, run_id, "failed")
                return _error(f"impossibile analizzare l'archivio: {exc}")
            for warning in plan.warnings:
                _eprint(f"ATTENZIONE: {warning}")
            _emit(
                "plan", total=plan.total_entries, selected=len(plan.entries),
                bytes_total=sum(e.size for e in plan.entries),
            )
            rc = _execute(
                args, source, plan, tools, out, temp, report_path,
                state, run_id, records, owned_records,
            )
    except Interrupted:
        if state is not None and run_created:
            _finish_state(state, run_id, "interrupted")
        _emit("error", message="elaborazione interrotta", interrupted=True)
        _eprint()
        _eprint("Interrotto. Il lavoro può essere ripreso con --resume.")
        rc = 130
    except sqlite3.Error as exc:
        if state is not None and run_created:
            _finish_state(state, run_id, "failed")
        rc = _error(f"errore del database di stato: {exc}")
    except OptimizerError as exc:
        if state is not None and run_created:
            _finish_state(state, run_id, "failed")
        rc = _error(str(exc))
    except OSError as exc:
        if state is not None and run_created:
            _finish_state(state, run_id, "failed")
        rc = _error(f"errore di I/O: {exc}")
    except Exception as exc:  # noqa: BLE001 - GUI/CLI get a clean error
        if state is not None and run_created:
            _finish_state(state, run_id, "failed")
        rc = _error(f"errore imprevisto ({type(exc).__name__}): {exc}")
    finally:
        source.close()
        if state is not None:
            try:
                state.close()
            except Exception:  # noqa: BLE001
                pass
    _emit("finished", code=rc)
    return rc


def main(argv: list[str] | None = None) -> int:
    """CLI entry point; safe to call again in the same process.

    Stdout, signal handlers, the JSON-event stream and the abort flag are
    all restored/reset on exit, including on argparse ``SystemExit``.
    """
    global _JSON_EVENTS, _EVENT_OUT
    original_stdout = sys.stdout
    clear_abort()
    try:
        previous_handlers = install_signal_handlers()
    except (ValueError, OSError):
        # Not the main thread: signals stay with the caller.
        previous_handlers = {}
    try:
        return _main(argv)
    except KeyboardInterrupt:
        _emit("error", message="elaborazione interrotta", interrupted=True)
        _eprint()
        _eprint("Interrotto. Il lavoro può essere ripreso con --resume.")
        return 130
    finally:
        sys.stdout = original_stdout
        _JSON_EVENTS = False
        _EVENT_OUT = None
        clear_abort()
        if previous_handlers:
            try:
                restore_signal_handlers(previous_handlers)
            except (ValueError, OSError):
                pass


if __name__ == "__main__":
    sys.exit(main())
