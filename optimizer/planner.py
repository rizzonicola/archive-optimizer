"""Build a deterministic, collision-safe output plan before any writes."""

from __future__ import annotations

import posixpath
from dataclasses import dataclass, field
from pathlib import Path

from .source import DirSource, Entry, ZipSource
from .tools import Tools
from .util import OptimizerError, dedupe_name


@dataclass
class Plan:
    entries: list[Entry]
    directories: list[str]
    warnings: list[str] = field(default_factory=list)
    total_entries: int = 0


def _target(rel: str, ext: str) -> str:
    base, _ = posixpath.splitext(rel)
    return base + ext


def build_plan(
    source: DirSource | ZipSource,
    output_root: Path,
    tools: Tools,
    *,
    overwrite: bool,
    owned_paths: set[str],
    sample: int | None,
    audio_mode: str,
) -> Plan:
    entries = list(source.entries)
    all_rels = {e.rel for e in entries}
    dir_rels = set(source.directories)
    used: set[str] = set()
    copy_rels: set[str] = set()

    for entry in entries:
        if entry.rel not in used:
            entry.copy_rel = entry.rel
        else:
            n = 1
            while True:
                candidate = dedupe_name(entry.rel, n)
                if (candidate not in all_rels and candidate not in used
                        and candidate not in dir_rels):
                    entry.copy_rel = candidate
                    break
                n += 1
        used.add(entry.copy_rel)
        copy_rels.add(entry.copy_rel)

    primary_count: dict[str, int] = {}
    for entry in entries:
        if entry.duplicate:
            entry.planned_action = "copy"
            entry.plan_reason = "nome duplicato nell'archivio"
            continue
        if entry.kind in ("jpeg", "png"):
            if not tools.photo_ready:
                entry.planned_action = "copy"
                entry.plan_reason = tools.photo_disabled_reason()
                continue
            if entry.kind == "png" and not tools.ffmpeg:
                entry.planned_action = "copy"
                entry.plan_reason = "FFmpeg mancante: verifica pixel PNG impossibile"
                continue
            entry.primary_rel = _target(entry.rel, ".jxl")
        elif entry.kind == "video":
            if not tools.video_ready:
                entry.planned_action = "copy"
                entry.plan_reason = tools.video_disabled_reason()
                continue
            entry.primary_rel = _target(entry.rel, ".mkv")
        else:
            entry.planned_action = "copy"
            continue
        entry.planned_action = "convert"
        primary_count[entry.primary_rel] = primary_count.get(entry.primary_rel, 0) + 1

    for entry in entries:
        if entry.planned_action != "convert" or not entry.primary_rel:
            continue
        reason = ""
        if primary_count.get(entry.primary_rel, 0) > 1:
            reason = "collisione tra più file convertiti sullo stesso nome"
        elif entry.primary_rel in copy_rels and entry.primary_rel != entry.copy_rel:
            reason = "il nome di destinazione è occupato da un altro file originale"
        elif entry.primary_rel in dir_rels:
            reason = "il nome di destinazione è una directory dell'archivio"
        elif (
            (output_root / Path(entry.primary_rel)).exists()
            and not overwrite
            and entry.primary_rel not in owned_paths
        ):
            reason = "destinazione già esistente (usare --overwrite o --resume)"
        if reason:
            entry.planned_action = "copy"
            entry.plan_reason = reason

    if sample is not None:
        entries = entries[:sample]

    for entry in entries:
        if entry.planned_action == "copy":
            dest = output_root / Path(entry.copy_rel)
            if entry.copy_rel in dir_rels:
                entry.planned_action = "conflict"
                entry.plan_reason = "il nome di destinazione è una directory"
            elif dest.exists() and not overwrite and entry.copy_rel not in owned_paths:
                entry.planned_action = "conflict"
                entry.plan_reason = "destinazione già esistente (usare --overwrite)"

    return Plan(
        entries=entries,
        directories=list(source.directories),
        warnings=list(source.warnings),
        total_entries=len(source.entries),
    )


def check_overlap(input_path: Path, output_path: Path) -> None:
    inp = input_path.resolve()
    out = output_path.resolve()
    if out == inp:
        raise OptimizerError("input e output coincidono")
    if out.is_relative_to(inp):
        raise OptimizerError("la cartella di output è contenuta nella cartella di input")
    if inp.is_relative_to(out):
        raise OptimizerError("la cartella di input è contenuta nella cartella di output")
