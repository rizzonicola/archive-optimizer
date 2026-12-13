#!/usr/bin/env python3
"""Ottimizzatore locale di archivi fotografici e video.

Uso tipico:
  python archive_optimizer.py --input Archivio --output Ottimizzato --profile balanced
"""

from __future__ import annotations

import argparse
import concurrent.futures as futures
import hashlib
import os
import shutil
import sqlite3
import sys
import tempfile
import time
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
)

PROFILE_DEFAULTS = {
    "archive": {"crf": 20, "photo_quality": 100, "keep_metadata": True},
    "balanced": {"crf": 28, "photo_quality": 88, "keep_metadata": False},
    "compact": {"crf": 32, "photo_quality": 82, "keep_metadata": False},
}
_JSON_EVENTS = False
_EVENT_OUT = None


def _emit(event: str, **data) -> None:
    global _EVENT_OUT
    if not _JSON_EVENTS or _EVENT_OUT is None:
        return
    import json
    try:
        _EVENT_OUT.write(json.dumps({"event": event, **data}, ensure_ascii=False) + "\n")
        _EVENT_OUT.flush()
    except OSError:
        # The event pipe disappeared (GUI closed): keep the work running.
        _EVENT_OUT = None


def _finish_state(state: State, run_id: str, status: str) -> None:
    try:
        state.finish_run(run_id, status)
    except sqlite3.Error as exc:
        print(f"ATTENZIONE: stato finale non salvato: {exc}", file=sys.stderr)


def _positive(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("deve essere >= 1")
    return n


def _non_negative(value: str) -> int:
    n = int(value)
    if n < 0:
        raise argparse.ArgumentTypeError("deve essere >= 0")
    return n


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Converte JPEG/PNG in JPEG XL e video in AV1 senza toccare gli originali.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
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
    p.add_argument("--jobs", type=_positive, default=recommended_jobs(),
                   help="massimo numero di lavori paralleli (consigliato: metà delle CPU, max 8)")
    p.add_argument("--video-jobs", type=_positive, default=1,
                   help="massimo numero di conversioni video simultanee")
    p.add_argument("--temp-dir", default=None, help="cartella per estrazioni temporanee")
    p.add_argument("--state-db", default=None, help="percorso del database SQLite di stato")
    p.add_argument("--dry-run", action="store_true", help="mostra il piano senza scrivere")
    p.add_argument("--sample", type=_positive, default=None, help="elabora solo N file")
    p.add_argument("--resume", action="store_true", help="riprende un'elaborazione interrotta")
    p.add_argument("--overwrite", action="store_true",
                   help="consente di sostituire file già presenti in output")
    p.add_argument("--verify", action="store_true", help="verifiche approfondite aggiuntive")
    p.add_argument("--audio-mode", choices=("copy", "opus"), default="copy")
    p.add_argument("--opus-bitrate", default="160k", help="bitrate Opus se --audio-mode=opus")
    p.add_argument("--report", default=None, help="percorso del report CSV finale")
    p.add_argument("--timeout", type=_non_negative, default=0,
                   help="timeout per singolo strumento in secondi (0 = nessun timeout)")
    p.add_argument("--jxl-effort", type=int, default=7, help="effort cjxl (1-10)")
    p.add_argument("--json-events", action="store_true", help=argparse.SUPPRESS)
    args = p.parse_args(argv)

    defaults = PROFILE_DEFAULTS[args.profile]
    if args.crf is None:
        args.crf = defaults["crf"]
    if args.photo_quality is None:
        args.photo_quality = defaults["photo_quality"]
    if args.keep_metadata is None:
        args.keep_metadata = defaults["keep_metadata"]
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
    if not (1 <= args.jxl_effort <= 10):
        p.error("--jxl-effort deve essere tra 1 e 10")
    return args


def _default_state_path(input_path: Path, output_path: Path) -> Path:
    base = os.environ.get("XDG_STATE_HOME")
    root = Path(base) if base else Path.home() / ".local" / "state"
    digest = hashlib.sha256(
        f"{input_path.resolve()}\0{output_path.resolve()}".encode()
    ).hexdigest()[:20]
    return root / "archive_optimizer" / f"{digest}.sqlite3"


def _default_report_path(output_path: Path) -> Path:
    return output_path.parent / f"{output_path.name}_report.csv"


def _print_tools(tools: Tools) -> None:
    for name in ("cjxl", "djxl", "ffmpeg", "ffprobe", "exiftool"):
        if name in tools.versions:
            print(f"{name}: {tools.versions[name]}")
    for warning in tools.warnings:
        print(f"ATTENZIONE: {warning}", file=sys.stderr)
    if not tools.photo_ready or not tools.video_ready:
        print(nix_hint(), file=sys.stderr)
    if tools.photo_ready:
        print("Fotografie: JPEG/PNG -> JPEG XL con verifica")
    else:
        print("Fotografie: nessuna conversione (copia invariata)")
    if tools.video_ready:
        print("Video: AV1 via libsvtav1 disponibile")
    else:
        print("Video: nessuna conversione (copia invariata)")
    _emit(
        "tools",
        photo_ready=tools.photo_ready,
        video_ready=tools.video_ready,
        versions=tools.versions,
        warnings=tools.warnings,
    )


def _validate_paths(args: argparse.Namespace) -> tuple[Path, Path, Path, Path, Path]:
    inp = Path(args.input).expanduser()
    out = Path(args.output).expanduser()
    if not inp.exists():
        raise OptimizerError(f"input inesistente: {inp}")
    if inp.is_dir():
        check_overlap(inp, out)
    else:
        if out.resolve() == inp.resolve():
            raise OptimizerError("l'output non può coincidere con l'archivio di input")
        if inp.resolve().is_relative_to(out.resolve()):
            raise OptimizerError(
                "l'archivio di input è contenuto nella cartella di output"
            )
    if out.exists() and not out.is_dir():
        raise OptimizerError(f"l'output esiste ma non è una cartella: {out}")

    temp = Path(args.temp_dir or tempfile.gettempdir()).expanduser()
    if temp.exists() and not temp.is_dir():
        raise OptimizerError(f"la cartella temporanea non è una cartella: {temp}")
    if inp.is_dir():
        t = temp.resolve()
        i = inp.resolve()
        if t == i or t.is_relative_to(i):
            raise OptimizerError("la cartella temporanea non può stare dentro l'input")
        if out.resolve().is_relative_to(i):
            raise OptimizerError("la cartella di output è contenuta nella cartella di input")

    state = Path(args.state_db).expanduser() if args.state_db else _default_state_path(inp, out)
    report = Path(args.report).expanduser() if args.report else _default_report_path(out)
    input_real = inp.resolve()
    for label, path in (("--state-db", state), ("--report", report)):
        real = path.resolve()
        if real == input_real or (inp.is_dir() and real.is_relative_to(input_real)):
            raise OptimizerError(f"{label} non può stare dentro l'input (originale protetto)")
        if path.exists() and path.is_dir():
            raise OptimizerError(f"{label} è una directory, serve un file")
    if state.resolve() == out.resolve():
        raise OptimizerError("--state-db non può essere la cartella di output")
    if report.resolve() == state.resolve():
        raise OptimizerError("--report e --state-db devono essere file distinti")
    return inp, out, temp, state, report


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
    print(f"\nPiano per {plan.total_entries} file ({len(plan.entries)} selezionati):")
    total = 0
    for e in plan.entries:
        total += e.size
        if e.planned_action == "convert":
            dest, action = e.primary_rel, "CONVERT"
        elif e.planned_action == "conflict":
            dest, action = e.copy_rel, "CONFLICT"
        else:
            dest, action = e.copy_rel, "COPY"
        reason = f"  [{e.plan_reason}]" if e.plan_reason else ""
        print(f"  {action:8} {e.rel} -> {dest}{reason}")
    for warning in plan.warnings:
        print(f"ATTENZIONE: {warning}", file=sys.stderr)
    print(f"Byte di input selezionati: {human_bytes(total)}")
    print("Dry run: nessun file è stato scritto.")
    return 0


def _make_dirs(output: Path, directories: list[str]) -> None:
    root = output.resolve()
    for rel in directories:
        dest = root / Path(rel)
        parent = dest.parent.resolve()
        if not parent.is_relative_to(root):
            raise OptimizerError(f"directory di destinazione non sicura: {rel!r}")
        dest.mkdir(parents=True, exist_ok=True)


def _execute(
    args: argparse.Namespace,
    source: DirSource | ZipSource,
    plan,
    tools: Tools,
    output: Path,
    temp: Path,
    state: State,
    run_id: str,
    records: dict[str, dict],
    owned: set[str],
) -> int:
    output.mkdir(parents=True, exist_ok=True)
    cleanup_stale_staging(output)
    staging = output / f".opt-staging-{run_id}"
    staging.mkdir(parents=True, exist_ok=True)
    (staging / ".opt-staging").touch()
    _make_dirs(output, plan.directories)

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
        owned_paths=owned,
    )
    processor = Processor(cfg, source, records)

    total = len(plan.entries)
    total_bytes = sum(e.size for e in plan.entries)
    _emit("start", total=total, bytes_total=total_bytes)
    done = 0
    done_bytes = 0
    converted = copied = skipped = failed = 0
    run_rows: list[dict] = []
    started = time.monotonic()
    last_print = 0.0
    tty = sys.stdout.isatty()
    interrupted = False
    pending: dict[futures.Future, Entry] = {}

    def submit(executor, iterator) -> bool:
        try:
            entry = next(iterator)
        except StopIteration:
            return False
        pending[executor.submit(processor.process, entry)] = entry
        return True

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
                "progress", done=done, total=total, converted=converted,
                copied=copied, skipped=skipped, failed=failed,
                speed=speed, eta=eta, bytes_done=done_bytes,
                bytes_total=total_bytes,
            )
            return
        line = render_progress(
            done, total, converted=converted, copied=copied,
            skipped=skipped, failed=failed, speed=speed, eta=eta, tty=tty,
        )
        if tty:
            print(f"\r{line}\x1b[K", end="", flush=True)
        else:
            print(line, flush=True)

    executor = futures.ThreadPoolExecutor(max_workers=args.jobs)
    iterator = iter(plan.entries)
    try:
        for _ in range(min(len(plan.entries), args.jobs * 2)):
            if not submit(executor, iterator):
                break
        while pending:
            if abort_requested():
                interrupted = True
                break
            finished, _ = futures.wait(
                pending, timeout=0.5, return_when=futures.FIRST_COMPLETED
            )
            if not finished:
                report_progress()
                continue
            for fut in finished:
                entry = pending.pop(fut)
                done += 1
                done_bytes += entry.size
                try:
                    result = fut.result()
                except Interrupted:
                    interrupted = True
                    continue
                except Exception as exc:  # noqa: BLE001
                    result = Result(entry.key, "", "none", "failed", error=str(exc))
                if result.status == "converted":
                    converted += 1
                elif result.status == "copied":
                    copied += 1
                elif result.status == "skipped":
                    skipped += 1
                else:
                    failed += 1
                run_rows.append({
                    "status": result.status,
                    "src_size": entry.size,
                    "dest_size": result.dest_size,
                })
                _emit(
                    "file", status=result.status, source=entry.rel,
                    destination=result.dest_rel, operation=result.operation,
                    reason=result.reason, error=result.error,
                )
                if result.status != "skipped":
                    try:
                        fingerprint = source.fingerprint(entry)
                    except OSError:
                        fingerprint = "source-non-piu-leggibile"
                    params = {} if result.operation.startswith("copy") else params_for(cfg, entry)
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
                if interrupted:
                    continue
                if not submit(executor, iterator):
                    pass
            report_progress()
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
        shutil.rmtree(staging, ignore_errors=True)
        report_progress(force=True)
        if tty:
            print()

    elapsed = time.monotonic() - started
    rows: list[dict] = []
    try:
        rows = [r for r in state.report_rows(run_id) if r["key"] in {e.key for e in plan.entries}]
        write_report(Path(args.report).expanduser(), rows)
        print(f"Report CSV: {Path(args.report).expanduser()}")
    except OSError as exc:
        print(f"ERRORE: impossibile scrivere il report: {exc}", file=sys.stderr)
        failed += 1

    summary = summarize(run_rows, elapsed)
    _emit("summary", **summary)
    print("\n" + format_summary(summary))
    if interrupted:
        state.finish_run(run_id, "interrupted")
        print("Elaborazione interrotta: usare --resume per continuare.", file=sys.stderr)
        return 130
    status = "partial" if failed else "finished"
    state.finish_run(run_id, status)
    return 2 if failed else 0


def main(argv: list[str] | None = None) -> int:
    global _JSON_EVENTS, _EVENT_OUT
    install_signal_handlers()
    args = parse_args(argv)
    if args.json_events:
        _JSON_EVENTS = True
        _EVENT_OUT = sys.stdout
        sys.stdout = sys.stderr
    tools = detect_tools()
    try:
        inp, out, temp, state_path, report_path = _validate_paths(args)
    except OptimizerError as exc:
        _emit("error", message=str(exc))
        print(f"ERRORE: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        message = f"errore di I/O sui percorsi: {exc}"
        _emit("error", message=message)
        print(f"ERRORE: {message}", file=sys.stderr)
        return 1
    if args.resume and not args.dry_run and not state_path.exists():
        message = "--resume richiesto ma il database di stato non esiste"
        _emit("error", message=message)
        print(f"ERRORE: {message}", file=sys.stderr)
        return 1

    print("Strumenti rilevati:")
    _print_tools(tools)
    print(
        f"Profilo: {args.profile}  CRF video: {args.crf}  preset: {args.preset}  "
        f"qualità foto: {args.photo_quality}  metadati: "
        f"{'conservati' if args.keep_metadata else 'rimossi'}"
    )

    try:
        source = _open_source(inp)
    except OptimizerError as exc:
        _emit("error", message=str(exc))
        print(f"ERRORE: {exc}", file=sys.stderr)
        return 1
    state = None
    records: dict[str, dict] = {}
    owned: set[str] = set()
    run_id = new_run_id()
    try:
        if args.dry_run:
            pass
        elif args.resume:
            state = State(state_path)
            run = state.find_resume_run(str(inp.resolve()), str(out.resolve()))
            if not run:
                message = "nessuna elaborazione precedente da riprendere per questo input/output"
                _emit("error", message=message)
                print(f"ERRORE: {message}", file=sys.stderr)
                return 1
            run_id = run["run_id"]
            records = state.records(run_id)
            owned = state.owned_paths(run_id)
            clear_abort()
            state.set_run_params(run_id, vars(args))
        else:
            state = State(state_path)
            state.start_run(run_id, str(inp.resolve()), str(out.resolve()), vars(args))
    except (OptimizerError, OSError, sqlite3.Error) as exc:
        message = f"impossibile aprire il database di stato: {exc}"
        _emit("error", message=message)
        print(f"ERRORE: {message}", file=sys.stderr)
        source.close()
        return 1

    try:
        plan = build_plan(
            source, out, tools,
            overwrite=args.overwrite,
            owned_paths=owned,
            sample=args.sample,
            audio_mode=args.audio_mode,
        )
    except (OptimizerError, OSError) as exc:
        message = f"impossibile analizzare l'archivio: {exc}"
        _emit("error", message=message)
        print(f"ERRORE: {message}", file=sys.stderr)
        source.close()
        if state is not None:
            _finish_state(state, run_id, "failed")
            state.close()
        return 1
    for warning in plan.warnings:
        print(f"ATTENZIONE: {warning}", file=sys.stderr)
    _emit(
        "plan", total=plan.total_entries, selected=len(plan.entries),
        bytes_total=sum(e.size for e in plan.entries),
    )

    if args.dry_run:
        code = _dry_run(plan)
        source.close()
        if state is not None:
            state.close()
        _emit("finished", code=code)
        return code
    assert state is not None

    args.report = str(report_path)
    try:
        with output_lock(out):
            rc = _execute(args, source, plan, tools, out, temp, state, run_id, records, owned)
    except Interrupted:
        _finish_state(state, run_id, "interrupted")
        _emit("error", message="elaborazione interrotta", interrupted=True)
        print("\nInterrotto. Il lavoro può essere ripreso con --resume.", file=sys.stderr)
        rc = 130
    except sqlite3.Error as exc:
        _finish_state(state, run_id, "failed")
        _emit("error", message=f"errore del database di stato: {exc}")
        print(f"ERRORE del database di stato: {exc}", file=sys.stderr)
        rc = 1
    except OptimizerError as exc:
        _finish_state(state, run_id, "failed")
        _emit("error", message=str(exc))
        print(f"ERRORE: {exc}", file=sys.stderr)
        rc = 1
    except OSError as exc:
        _finish_state(state, run_id, "failed")
        _emit("error", message=f"errore di I/O: {exc}")
        print(f"ERRORE di I/O: {exc}", file=sys.stderr)
        rc = 1
    finally:
        source.close()
        state.close()
    _emit("finished", code=rc)
    return rc


if __name__ == "__main__":
    sys.exit(main())
