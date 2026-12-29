# Archive Optimizer

A local photo and video archive optimizer. It converts JPEG and PNG to **JPEG
XL** and videos to **AV1** (SVT-AV1), but **never modifies, moves, or deletes
the originals**: it always works on a copy in a separate output directory.

The project uses only the Python 3.12+ standard library, with external media
tools (`cjxl`, `djxl`, `exiftool`, `ffmpeg`, `ffprobe`). The terminal shows a
progress bar with percentage, processed files, speed, and ETA. When output is
redirected to a file, it prints periodic progress lines without ANSI escape
codes.

There is also a local browser interface: `python3 gui.py`. It is served by
Python's standard library on `127.0.0.1`, never uploads files, and exposes the
the same conversion settings (the report path is generated per run)
with a live progress panel.

## Safety guarantees

- The input is opened read-only. It is never written, renamed, or deleted.
- A file is published to the output only after conversion and verification.
  Publishing uses a temporary file in the destination directory and an atomic
  `os.replace` or hard link.
- If conversion, verification, or the space saving is not satisfactory, **the
  original is copied unchanged** and the reason is written to the report.
- JSON and other unsupported files are copied byte-for-byte and checked with
  SHA-256.
- Name collisions do not overwrite anything silently: the file is renamed
  with a `.dupN` suffix or marked as a conflict. The only replacements are
  the ones you explicitly authorise with `--overwrite`, or a `--resume`
  replacement of an output whose size and SHA-256 still match the state
  record (a hand-edited output is a conflict, not something to destroy).
- An exclusive lock on the output directory prevents two runs from writing to
  the same destination at the same time. The lock is acquired before the
  state database is opened and before the plan is built, so a second run
  fails without creating state or planning against a changing output. The
  empty `.opt-lock` file deliberately stays in the output afterwards:
  unlinking it would reopen a race where two processes could both hold the
  lock. A source file named `.opt-lock` (or another reserved staging/temp
  name, or a name that collides only under case-folding/Unicode
  normalisation) is renamed with a `.dupN` suffix instead of colliding.
- `--report`, `--state-db`, and `--temp-dir` must live outside both the
  input and the output, must not alias them (hardlinks included), and must
  not be directories, FIFOs, or devices. An existing report is never
  overwritten silently: the run fails closed unless `--overwrite` or
  `--resume` explicitly allows replacing it. Parent directories are checked
  for writability before any conversion starts.
- `--dry-run` takes no lock and writes nothing (it does not even create the
  output directory); its plan reflects the output at scan time and can go
  stale if the output changes before the real run. `--dry-run` cannot be
  combined with `--resume`.
- Symbolic links in a directory input are skipped with a warning.

## Requirements

- Python 3.12 or newer (tested with 3.12.3 and 3.14.10).
- `cjxl` and `djxl` (libjxl) 0.7.0 or newer, with the options this program
  uses; this is checked at startup. JPEG XL effort is limited to what the
  installed `cjxl` supports: at most 9 with libjxl 0.7, up to 10 with newer
  releases.
- `exiftool` 12.23 or newer with JXL write support, also checked at startup.
  An older ExifTool, or one that cannot write JXL, disables photo conversion
  (photos are copied unchanged) instead of failing file by file.
- FFmpeg with the `libsvtav1` encoder and `-fps_mode` support, checked at
  startup; `libopus` only when using `--audio-mode opus`.
- `ffprobe`.

There is no Python package to install: clone the repository and run
`archive_optimizer.py` with Python 3.12+. Only the external media tools need to
be present.

### Ubuntu 24.04

```bash
sudo apt update
sudo apt install python3 libjxl-tools libimage-exiftool-perl ffmpeg
```

Photo conversion is verified with the Ubuntu 24.04 apt packages (libjxl
0.7.0, ExifTool 12.76, Python 3.12.3); with libjxl 0.7 the JPEG XL effort is
capped at 9. Video conversion additionally needs the distribution FFmpeg to
provide `libsvtav1` and `-fps_mode`: the startup check reports whether it
does, and videos are copied unchanged when it does not.

### Debian 13

```bash
sudo apt update
sudo apt install python3 libjxl-tools libimage-exiftool-perl ffmpeg
```

This recipe is expected to work but has not been verified on Debian 13 yet;
the startup capability check is the deciding test, and anything it rejects
falls back to copying files unchanged.

### Fedora

```bash
sudo dnf install python3 libjxl-utils perl-Image-ExifTool ffmpeg-free
```

Not verified on Fedora yet: `ffmpeg-free` must provide `ffmpeg`/`ffprobe`
with the `libsvtav1` encoder and `-fps_mode` support for video conversion.
The startup check reports what the installed tools can actually do, and
unsupported conversions fall back to copying files unchanged.

### Arch Linux and derivatives

```bash
sudo pacman -S python libjxl perl-image-exiftool ffmpeg
```

### NixOS and any Linux with Nix

```bash
nix shell nixpkgs#python3 nixpkgs#ffmpeg-full nixpkgs#libjxl nixpkgs#exiftool
```

`ffmpeg-full` is required because the reduced FFmpeg package may not include
`libsvtav1`. The same command works on any distribution with Nix installed.

### Other distributions

Install Python 3.12+, the libjxl command-line tools (`cjxl`, `djxl`) 0.7.0 or
newer, ExifTool 12.23 or newer with JXL write support, and an FFmpeg build
with `libsvtav1` and `-fps_mode`, then clone the repository and run
`python3 archive_optimizer.py`. At startup the tool prints the binaries it
found, their versions, and whether photo and video conversion are available,
based on probing the actual tool capabilities (options, JXL write support,
encoders), not just their presence. If photo or video tools are missing or
too old, the corresponding files are copied without conversion and the
reason is printed.

Versions used for testing: libjxl 0.13.0, FFmpeg 9.0.2 (with SVT-AV1 4.1.0 and
libopus), ExifTool 13.60, on NixOS 26.11; and the Ubuntu 24.04 apt packages
libjxl 0.7.0 and ExifTool 12.76 with Python 3.12.3 for photo conversion.

## Quick start

```bash
git clone https://github.com/rizzonicola/archive-optimizer.git
cd archive-optimizer
python3 archive_optimizer.py \
  --input /path/to/archive \
  --output /path/to/optimized \
  --profile balanced
```

With an explicit report, deep verification, and resume support:

```bash
python3 archive_optimizer.py \
  --input /path/to/archive.zip \
  --output /path/to/optimized \
  --profile archive \
  --state-db /path/to/state.sqlite3 \
  --report /path/to/report.csv \
  --verify
```

Preview without writing anything:

```bash
python3 archive_optimizer.py \
  --input /path/to/archive \
  --output /path/to/optimized \
  --dry-run
```

After an interruption (Ctrl-C, terminal closed, error):

```bash
python3 archive_optimizer.py \
  --input /path/to/archive \
  --output /path/to/optimized \
  --resume
```

## Graphical interface

```bash
python3 gui.py
```

The command starts a local server, prints a URL containing a per-session
token, and opens it in the default browser. The page removes the token from
the address bar and sends it as a header on API calls; the token is valid for
the life of the GUI process, so treat the printed URL as a local credential
and do not share it. Use `--port 8766` to change the port and
`--no-browser` to only print the URL.

The page exposes:

- source folder or ZIP archive, and destination folder;
- three presets: Lossless, Recommended, Compact;
- a photo quality slider (JPEG XL q60-q100) and a video CRF slider (18-40);
- the metadata retention switch;
- advanced SVT-AV1 preset, JPEG XL effort, parallelism, audio mode and Opus
  bitrate, deep verification, resume, dry-run, and overwrite;
- a live progress bar with converted/copied/skipped/failed counts, speed, ETA,
  the current file, a per-file log, errors, and a final size summary.

Parallel jobs start at a recommendation based on the machine's logical CPUs
(half, capped at 8) and can be changed before starting.

The interface is in Italian. It talks only to the local Python process: the
filesystem paths never leave the machine, and there is no upload endpoint.

## Defaults and presets

| Profile | Video CRF | Photo quality | Metadata |
|---|---:|---:|---|
| `archive` | 20 | 100 (lossless JPEG reconstruction) | preserved |
| `balanced` (default) | 28 | 88 | removed |
| `compact` | 32 | 82 | removed |

The photo quality is a JPEG XL quality value from 0 to 100. For JPEG input,
100 means `cjxl --lossless_jpeg=1` and produces a byte-identical JPEG
reconstruction; values below 100 use lossy JPEG XL and a visual check.

The recommended defaults come from measurements on a real Google Photos
Takeout archive. At q88, sampled JPEGs averaged about 34% of their original
size and stayed above the 0.98 SSIM floor:

| Photo quality | Average size vs source | Minimum SSIM |
|---|---:|---:|
| q80 | ~22% | 0.97585 |
| q84 | ~27% | 0.97910 |
| q88 | ~34% | 0.98238 |
| q92 | ~45% | 0.98598 |

Video CRF 28 produced files about 1.4x smaller than CRF 24 on the sampled
clips, with a negligible VMAF difference (82.39 vs 82.99 on one clip). These
are measured defaults, not theoretical labels; the sliders remain available
when a different trade-off is wanted.

## What is produced

| Type | Operation | Output |
|---|---|---|
| JPEG | JPEG XL lossless recompression (q100) or lossy JPEG XL (q<100) | same name with `.jxl` |
| PNG | Mathematically lossless JPEG XL | same name with `.jxl` |
| Video | AV1 in MKV, audio copied unless `--audio-mode opus` | same name with `.mkv` |
| JSON | Byte-for-byte copy with SHA-256 | same path |
| Other files | Byte-for-byte copy with SHA-256 | same path |

The directory structure and empty directories are reproduced. File timestamps
are carried to the output (ZIP timestamps come from the archive).

Rotated videos are baked upright during conversion: the output has the
player-visible orientation and no rotation flag to depend on.

If the result is not smaller than the original, the original is copied. This
applies to both photos and videos.

## Metadata behavior

**Metadata is not preserved by default.** The default `balanced` profile keeps
the visual result and removes personal metadata.

When metadata retention is **off**:

- Photos lose EXIF, GPS, dates, camera make/model, artist, copyright, image
  description, and XMP. The ICC profile and the EXIF orientation are kept,
  because they change how the image is displayed. The implementation runs
  `exiftool -all= --icc_profile:all` and re-adds the orientation explicitly.
- Videos keep stream-level language and title, chapter titles and times, and
  all technical/HDR fields. Global container tags such as title, artist,
  creation time, location, and date are cleared with explicit
  `-metadata key=` entries. `-map_metadata -1` is not used because it also
  drops stream tags and chapter metadata.
- Sidecar files such as JSON are always copied byte-for-byte and are never
  rewritten.

When metadata retention is **on** (`--keep-metadata` or the `archive` profile):

- Photo metadata is compared before and after conversion, with a retry through
  `exiftool -TagsFromFile` when something is missing.
- Video global tags, stream tags, and chapters are compared as well.
- JPEG quality 100 requires metadata retention, because the byte-identical
  reconstruction necessarily includes the original metadata. The CLI rejects
  `--photo-quality 100 --no-keep-metadata`.

## Verification

Photos are always verified, even without `--verify`:

- **JPEG q100:** `cjxl --lossless_jpeg=1`, then `djxl` reconstructs the JPEG
  and the SHA-256 must match the original. The reconstruction is byte-identical.
- **JPEG q<100:** `djxl` decodes to display-referred sRGB and FFmpeg computes
  SSIM (colour, alpha, per-channel minima, and a local block-difference
  check) against the source. The global result must be at least **0.98**. If it is not,
  the photo is retried at q90, q92, q94, then q96, and the first attempt that
  passes the floor and is smaller than the original is kept. If every attempt
  fails, the original is copied. The original ICC profile is extracted with
  `djxl --orig_icc_out` and must be present; libjxl may canonicalize a known
  profile while preserving its color meaning, so the rendered appearance is
  what the SSIM check proves. Orientation must survive too.
- **PNG:** `cjxl -d 0` (lossless), then `djxl` decodes to PNG and the decoded
  RGBA pixels at 8 or 16 bits must match the source pixel hash. Alpha, ICC,
  and EXIF/XMP/GPS/date metadata are compared as well.
- Missing metadata is retried with `exiftool -TagsFromFile`; if it is still
  missing, the original is kept.
- PNGs with `tEXt`, `zTXt`, or `iTXt` chunks that cannot be represented in
  JPEG XL are copied unchanged. XMP is handled separately and verified.

Videos are compared with `ffprobe` before and after:

- number and type of streams, codec, display resolution, fps, aspect ratio, bit
  depth, color/HDR, language, title, and disposition;
- chapters (count, titles, times);
- container and stream tags, symmetrically (tags added by the conversion
  fail the check too, outside a declared technical allowlist);
- duration, start offset, and the video packet timestamp sequence;
- copied audio, subtitle, attachment, and data streams by content hash;
  subtitle cue text and timing; Opus sample rate, channels, and bitrate.

With `--verify`, photo metadata comparison becomes strict (full EXIF, XMP
content, IPTC/Photoshop) and every stream of both source and output is fully
decoded with errors treated as failures. Without `--verify`, canonical photo
fields and XMP content are still compared, and metadata stripping fails if
any embedded tag survives outside orientation/ICC.

## State, resume, and report

The SQLite database contains one row per run and one row per file, with source
fingerprint, hash, sizes, parameters, status, and verification. The CSV report
is written atomically and contains:

`source, destination, kind, operation, status, source_size, dest_size,
saved_bytes, saved_percent, metadata_verification, reason, error,
source_sha256, dest_sha256, updated_at`

A sample is in [`examples/report.csv`](examples/report.csv).

Resume treats a file as unchanged only when its source fingerprint (device,
inode, size, and mtime for directory input; CRC and size for ZIP entries),
its recorded source SHA-256, its conversion parameters, and the output size
and SHA-256 all still match the state record. A changed source is
reprocessed, and a file that was merely copied because tools were missing is
converted once conversion becomes possible. Changed parameters invalidate old
records. Note the cost: `--resume` re-reads and re-hashes every recorded
source and destination, so resuming a large archive costs a full read of
both.

The report describes the current run: every selected file gets exactly one
row, unchanged files resumed from state are shown as `skipped` (not as the
historical `copied`/`converted`), and failed, conflicting, and
interrupted/not-yet-processed files are rows too. Results finished by
workers during an interruption shutdown are collected and recorded before
the report and summary are written. If writing the report or saving state
fails, that failure is counted in the summary and reflected in the exit code
instead of being hidden behind a clean-looking summary.

Exit codes:

- `0`: completed;
- `1`: configuration, path-validation, tool, state, or report error (the
  run did not complete cleanly; a report may be missing);
- `2`: completed with at least one failed file (see the report);
- `130`: interrupted; use `--resume`.

One ambiguity is kept for compatibility: `argparse` also exits with `2` for
command-line syntax errors. The two cases are distinguishable — a syntax
error prints the usage message to stderr and starts no work and writes no
report, while exit `2` after a run prints a summary and writes the CSV
report listing the failed files.

## ZIP behavior

- Streaming reads; the archive is never fully extracted.
- ZIP64, Unicode names, empty directories, and duplicate entries are supported.
- Duplicate entries are copied with `.dupN` so no data is lost.
- An encrypted archive is rejected before writing the output.
- A corrupt entry is reported as `failed`; the other entries are still
  processed.
- Zip Slip, absolute paths, and file/directory collisions are rejected.
- Photos and videos are extracted one at a time to `--temp-dir` and removed
  afterwards.

## Limits and safe fallbacks

In all of these cases the file is copied unchanged, not converted:

- animated PNGs;
- PNGs with non-XMP text metadata;
- videos with interlacing, multiple video streams, a cover-art stream, or
  Dolby Vision;
- videos already in AV1, HEVC, or VP9 (to avoid unnecessary re-encoding);
- videos with HDR mastering-display or content-light metadata that does not
  survive verification;
- an output that is not smaller than the original;
- streams or containers that FFmpeg cannot remux into MKV without loss;
- Opus audio with more than 8 channels;
- conversion or verification errors.

Other known limits:

- RAW, HEIC, and unlisted formats are not converted: they are copied.
- XMP metadata is compared by parsed content, not byte-for-byte; properties
  ExifTool cannot parse fall back to an exact packet hash, which can cause a
  conservative copy.
- Video AV1 conversion is lossy at the profile CRFs; it is not intended for
  intermediate masters. Use `--crf 0` for a lossless encode, knowing it may be
  larger than the original (in which case the original is kept).
- Non-AV1/HEVC/VP9 videos are re-encoded; HDR side data may not be reproducible
  by SVT-AV1, so the run falls back to a copy.
- Photos whose ICC profile is not close to sRGB may be copied unchanged rather
  than converted, because the visual check compares display-referred sRGB.
  This is a safe, conservative fallback.
- If the process is killed between the atomic publish of an output and the
  SQLite state write, an orphan output can remain. `--resume` sees it as a
  conflict: use `--overwrite` or remove the orphan.
- There is no parity check and no output encryption.
- Directories do not keep their mtime; files do.
- File permissions (mode), ownership, ACLs, and extended attributes are not
  preserved: outputs are created with restrictive permissions and directory
  permissions follow the process umask. An executable input file therefore
  does not stay executable in the output.
- Symbolic links in a directory input are ignored (skipped with a warning,
  not reproduced in the output). Symlink entries inside a ZIP are treated as
  normal files (the link content).
- The empty `.opt-lock` file remains in the output directory after every
  run; see the safety section for why it is not removed.
- Not tested on Windows, macOS, or network filesystems.

## Programmatic events

`--json-events` writes newline-delimited JSON to the original stdout while the
human-readable log goes to stderr. Event types:

`tools`, `plan`, `start`, `progress`, `file`, `summary`, `error`, `finished`.

Progress events carry `done`, `total`, `converted`, `copied`, `skipped`,
`failed`, `speed`, `eta`, `bytes_done`, and `bytes_total`. The local GUI is
built on this stream.

## Tests

The integration tests use real tools, not mocked conversions. On NixOS:

```bash
nix shell nixpkgs#python3 nixpkgs#ffmpeg-full nixpkgs#libjxl nixpkgs#exiftool \
  --command python3 -m unittest discover -s tests -v
```

If the tools are not on `PATH`, the photo/video conversion tests are skipped
automatically and the logic, ZIP, CLI, and GUI tests still run.

Result in the development environment (libjxl 0.7.0, ExifTool 12.76,
FFmpeg 9.1): **194 tests, all passing** (about 97 seconds), including real
photo conversion with the Ubuntu 24.04 apt tool versions. Coverage includes:

- byte-identical JPEG reconstruction and EXIF/GPS/date/XMP metadata;
- default metadata removal with orientation and ICC preservation;
- PNG 8-bit and 16-bit with alpha, ICC, pixel hash, and fallback for text
  chunks;
- mixed directories, Unicode ZIPs, empty directories, duplicates, ZIP64 with
  65,536 entries, corrupt entries, encrypted archives, Zip Slip, and temp
  cleanup;
- videos with video/audio/subtitles/chapters/languages/tags/location,
  `mov_text` to SRT conversion, fallback when AV1 is larger, copying existing
  AV1, explicit Opus, 10-bit HDR color, full decode with `--verify`, and
  default removal of global tags while preserving stream and chapter data;
- the GUI command builder, token protection, and a dry-run event stream;
- resume, conflicts without `--resume`, symlinks, dry-run, missing tools, lock
  behavior, and path safety.

Not covered by the automated suite:

- very large real archives and single files over 4 GiB (ZIP64 is tested with
  many entries, not with entries over 4 GiB);
- real RAW/HEIC files, Dolby Vision, and HDR10+ (the fallback paths are
  implemented but have no dedicated fixture);
- interlaced or multi-video-stream real files;
- SIGINT in the middle of a conversion (verified manually during development,
  not automated);
- network filesystems, machine suspend/resume, and Windows/macOS.

## Project structure

| Path | Content |
|---|---|
| `archive_optimizer.py` | CLI, orchestration, lock, resume, report |
| `optimizer/source.py` | directory scan, streaming ZIP reader |
| `optimizer/planner.py` | collision-safe plan and path protection |
| `optimizer/processor.py` | conversion, fallback, verification, publish |
| `optimizer/verify.py` | photo metadata, pixel hash, ffprobe, video compare |
| `optimizer/state.py` | SQLite and resume |
| `optimizer/report.py` | CSV and console summary |
| `optimizer/tools.py` | tool detection and capabilities |
| `optimizer/util.py` | processes, hashing, copying, lock, atomic publish |
| `gui.py` | local HTTP server and optimizer process supervisor |
| `gui/index.html` | interface markup |
| `gui/style.css` | visual system and responsive layout |
| `gui/app.js` | settings, progress polling, log rendering |
| `tests/` | unit and integration tests with real tools |
| `examples/report.csv` | sample report |
| `PRODUCT.md` | product truth and constraints |
| `DESIGN.md` | durable visual system and component rules |

## License

Archive Optimizer is free software licensed under the GNU General Public
License v3.0. See [`LICENSE`](LICENSE) for the full text.
