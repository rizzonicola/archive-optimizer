"""Build a deterministic, collision-safe output plan before any writes."""

from __future__ import annotations

import os
import posixpath
import unicodedata
from collections.abc import Collection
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


def _fold(rel: str) -> str:
    """Collision key for case-insensitive / normalising filesystems.

    ``A.txt`` vs ``a.txt`` and NFC vs NFD spellings of the same name are
    distinct on ext4 but collide on exFAT/APFS/NTFS/SMB output, where the
    second write would silently replace the first under ``--overwrite``.
    """
    return unicodedata.normalize("NFC", rel).casefold()


def _is_reserved_root(component: str) -> bool:
    """Names the tool itself owns in the output root (lock/staging/temp)."""
    folded = component.casefold()
    return (
        folded == ".opt-lock"
        or folded.startswith(".opt-staging-")
        or folded.startswith(".opt-tmp-")
    )


def _unreserved(component: str) -> str:
    """Base for renaming a reserved name out of the ``.opt-`` namespace.

    ``.opt-staging-abc`` renames from ``opt-staging-abc`` so the result
    (``opt-staging-abc.dup1``) is not itself a reserved name: the plan
    must never produce names the tool owns.
    """
    return component[1:] if component.startswith(".") else component


def _long_component(rel: str) -> str | None:
    for part in rel.split("/"):
        if len(os.fsencode(part)) > 255:
            return part
    return None


def build_plan(
    source: DirSource | ZipSource,
    output_root: Path,
    tools: Tools,
    *,
    overwrite: bool,
    owned_paths: Collection[str],
    sample: int | None,
    audio_mode: str,
) -> Plan:
    entries = list(source.entries)
    notes: dict[int, list[str]] = {}

    def note(entry: Entry, text: str) -> None:
        notes.setdefault(id(entry), []).append(text)

    # --- Reserved root directories -------------------------------------
    # A source directory called e.g. ``.opt-staging-x`` would be created in
    # the output root where staging cleanup looks; rename the whole prefix
    # consistently for the directory and everything below it.  Root files
    # with reserved names are renamed during copy allocation below.
    reserved_dirs: dict[str, str] = {}
    source_dir_set = set(source.directories)
    root_components = {
        rel.split("/", 1)[0]
        for rel in [e.rel for e in entries] + list(source.directories)
    }
    taken_root_folds = {_fold(c) for c in root_components}
    for rel in list(source.directories) + [e.rel for e in entries]:
        head, sep, _ = rel.partition("/")
        is_directory = sep or rel in source_dir_set
        if not is_directory or not _is_reserved_root(head) or head in reserved_dirs:
            continue
        n = 1
        while True:
            candidate = dedupe_name(_unreserved(head), n)
            if _fold(candidate) not in taken_root_folds \
                    and not _is_reserved_root(candidate):
                break
            n += 1
        reserved_dirs[head] = candidate
        taken_root_folds.add(_fold(candidate))

    def with_reserved_prefix(rel: str) -> str:
        if rel in reserved_dirs:
            return reserved_dirs[rel]
        head, sep, rest = rel.partition("/")
        if sep and head in reserved_dirs:
            return f"{reserved_dirs[head]}/{rest}"
        return rel

    dir_rels = {with_reserved_prefix(d) for d in source.directories}
    dir_folds = {_fold(d) for d in dir_rels}
    base_rels = [with_reserved_prefix(e.rel) for e in entries]
    all_base_folds = {_fold(rel) for rel in base_rels}

    # --- Copy destinations ---------------------------------------------
    # Linear in the number of duplicates: a per-name counter remembers the
    # next ``.dupN`` to try instead of restarting from 1 every time.
    used_exact: set[str] = set()
    used_folds: set[str] = set()
    copy_folds: set[str] = set()
    dup_counters: dict[str, int] = {}

    def allocate_dup(base: str, blocked_folds: set[str]) -> str:
        head, sep, rest = base.partition("/")
        if _is_reserved_root(head):
            base = _unreserved(head) + (sep + rest if sep else "")
        counter_key = _fold(base)
        n = dup_counters.get(counter_key, 1)
        while True:
            candidate = dedupe_name(base, n)
            n += 1
            folded = _fold(candidate)
            if (
                folded not in blocked_folds
                and folded not in used_folds
                and folded not in dir_folds
                and folded not in all_base_folds
                and not _is_reserved_root(candidate.split("/", 1)[0])
            ):
                dup_counters[counter_key] = n
                return candidate

    for entry, base in zip(entries, base_rels):
        reasons: list[str] = []
        if base != entry.rel:
            # Reserved root directory prefix already renamed above; the
            # file name itself stays as-is.
            note(entry, f"nome riservato rinominato: {entry.rel} -> {base}")
        folded = _fold(base)
        if "/" not in base and _is_reserved_root(base):
            reasons.append("nome riservato rinominato")
        elif base in used_exact:
            reasons.append("nome duplicato rinominato")
        elif folded in used_folds:
            reasons.append("collisione case/Unicode rinominata")
        elif folded in dir_folds:
            reasons.append("collisione con una directory rinominata")
        if reasons:
            rename_base = (
                _unreserved(base)
                if "/" not in base and _is_reserved_root(base)
                else base
            )
            entry.copy_rel = allocate_dup(rename_base, set())
            for reason in reasons:
                note(entry, f"{reason}: {entry.rel} -> {entry.copy_rel}")
        else:
            entry.copy_rel = base
        used_exact.add(entry.copy_rel)
        used_folds.add(_fold(entry.copy_rel))
        copy_folds.add(_fold(entry.copy_rel))

    # --- Converted (primary) destinations ------------------------------
    for entry in entries:
        entry.primary_rel = None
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
            ext = ".jxl"
        elif entry.kind == "video":
            if not tools.video_ready:
                entry.planned_action = "copy"
                entry.plan_reason = tools.video_disabled_reason()
                continue
            ext = ".mkv"
        else:
            entry.planned_action = "copy"
            entry.plan_reason = ""
            continue
        entry.planned_action = "convert"
        entry.plan_reason = ""
        # Derive from copy_rel so a reserved/case-renamed source does not
        # produce a reserved or colliding primary name.
        entry.primary_rel = _target(entry.copy_rel, ext)

    primary_folds: set[str] = set()
    for entry in entries:
        if entry.planned_action != "convert" or not entry.primary_rel:
            continue
        primary = entry.primary_rel
        folded = _fold(primary)
        reason = ""
        if _long_component(primary) is not None:
            reason = "componente del nome troppo lungo (>255 byte)"
        elif folded in copy_folds and folded != _fold(entry.copy_rel):
            # A video already named .mkv converts onto its own copy name;
            # that is the same file, not a collision with another original.
            reason = "il nome di destinazione è occupato da un altro file originale"
        elif folded in dir_folds:
            reason = "il nome di destinazione è una directory dell'archivio"
        elif (
            os.path.lexists(output_root / Path(primary))
            and not overwrite
            and primary not in owned_paths
        ):
            reason = "destinazione già esistente (usare --overwrite o --resume)"
        elif folded in primary_folds:
            # Another conversion already claimed a name that collides on
            # case-insensitive/normalising filesystems: rename this one.
            while True:
                candidate = allocate_dup(primary, primary_folds | copy_folds)
                if _long_component(candidate) is not None:
                    reason = "componente del nome troppo lungo (>255 byte)"
                    break
                if (
                    os.path.lexists(output_root / Path(candidate))
                    and not overwrite
                    and candidate not in owned_paths
                ):
                    continue
                note(
                    entry,
                    f"collisione case/Unicode rinominata: {primary} -> {candidate}",
                )
                entry.primary_rel = candidate
                primary = candidate
                folded = _fold(primary)
                break
        if reason:
            entry.planned_action = "copy"
            entry.plan_reason = reason
        else:
            primary_folds.add(folded)

    # --- Sample ---------------------------------------------------------
    total = len(entries)
    if sample is not None:
        entries = entries[:sample]

    for entry in entries:
        if entry.planned_action != "copy":
            continue
        if _long_component(entry.copy_rel) is not None:
            entry.planned_action = "conflict"
            entry.plan_reason = "componente del nome troppo lungo (>255 byte)"
        elif _fold(entry.copy_rel) in dir_folds:
            entry.planned_action = "conflict"
            entry.plan_reason = "il nome di destinazione è una directory"
        elif (
            os.path.lexists(output_root / Path(entry.copy_rel))
            and not overwrite
            and entry.copy_rel not in owned_paths
        ):
            entry.planned_action = "conflict"
            entry.plan_reason = "destinazione già esistente (usare --overwrite)"

    # Merge rename notes into the visible reason without hiding the
    # action-specific reason already chosen above.
    warnings = list(source.warnings)
    for head, renamed in sorted(reserved_dirs.items()):
        warnings.append(f"directory riservata rinominata: {head} -> {renamed}")
    for entry in entries:
        for text in notes.get(id(entry), []):
            warnings.append(text)
            if text not in entry.plan_reason:
                entry.plan_reason = (
                    f"{entry.plan_reason}; {text}" if entry.plan_reason else text
                )

    # A sample run must not create the whole directory tree: only the
    # ancestors of the selected destinations.  A sample covering every
    # entry is a full run and keeps empty directories too.
    if sample is not None and len(entries) < total:
        directories: set[str] = set()
        for entry in entries:
            for rel in (entry.copy_rel, entry.primary_rel):
                if not rel:
                    continue
                parent = posixpath.dirname(rel)
                while parent:
                    directories.add(parent)
                    parent = posixpath.dirname(parent)
        plan_directories = sorted(directories)
    else:
        plan_directories = sorted(dir_rels)

    # A directory whose name cannot exist on the output filesystem must not
    # abort the whole run at mkdir time; entries below it are conflicts.
    kept_directories = []
    for directory in plan_directories:
        if _long_component(directory) is not None:
            warnings.append(
                f"directory con componente troppo lungo (>255 byte) ignorata: {directory}"
            )
        else:
            kept_directories.append(directory)

    return Plan(
        entries=entries,
        directories=kept_directories,
        warnings=warnings,
        total_entries=total,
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
