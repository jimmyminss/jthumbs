# jthumbs

**Synology DSM Thumbnail Cache Manager** — generate and clean `@eaDir` thumbnail caches for File Station and Synology Photos, directly on your NAS.

> `jthumbs.py` solves the missing-thumbnail problem for HEIC images and MP4/MOV videos on DSM 7.x, especially after Synology Photos 1.7+ moved HEIC/HEVC decoding to the client and stopped generating server-side JPEG previews.

---

## Why jthumbs?

Starting with **Synology Photos 1.7.0** (and **File Station 1.4.2** on DSM 7.2.2), Synology stopped decoding HEIC/HEVC on the NAS and shifted preview generation to the client (`Synology Image Assistant` / mobile app). Files uploaded via web, File Station, or SMB after that point often show up as blank tiles.

Both **File Station** and **Synology Photos** display thumbnails purely from pre-generated JPEG files inside `@eaDir` — they do **not** decode the original media when rendering a grid. `jthumbs` restores that server-side capability by generating those cache files yourself with ImageMagick and ffmpeg, on the NAS, with no browser or client helper required.

## Features

| # | Feature | Flag |
|---|---------|------|
| 1 | Recursively walk subfolders, or process a single file | positional `path`, `--max-depth` |
| 2 | Skip `@eaDir` cache contents; write caches to `<dir>/@eaDir/<original-filename>/` | always on (built-in) |
| 3 | Remove orphaned cache folders whose source file no longer exists | `--clean` |
| 4 | Generate **File** caches (`SYNOFILE_THUMB_*`, images only) | `--file` |
| 5 | Generate **Photo** caches (`SYNOPHOTO_THUMB_*`, images + videos) | `--photo` |

All features except #2 are opt-in via flags; by default existing caches are preserved (only missing ones are created). Use `--force` to overwrite.

### Cache layout

For a media file `<dir>/IMG_2459.HEIC`:

```
<dir>/@eaDir/IMG_2459.HEIC/
├── SYNOFILE_THUMB_S.jpg      # File Station small (images only)
├── SYNOFILE_THUMB_M.jpg      # File Station medium (images only)
├── SYNOPHOTO_THUMB_SM.jpg    # Photos small
├── SYNOPHOTO_THUMB_M.jpg     # Photos medium
└── SYNOPHOTO_THUMB_XL.jpg    # Photos large
```

On successful generation, leftover `SYNOPHOTO_THUMB_*.fail` markers are removed (`SYNOPHOTO_FILM.fail` is left untouched — it relates to compressed playback clips, not thumbnails).

### Size rules

All sizes preserve the original aspect ratio, **never upscale**, and never exceed the source resolution. Original dimensions are probed first and the exact target size is computed in Python before calling ImageMagick/ffmpeg.

| Cache | Constraint | Target (long / short edge) | Default |
|-------|------------|---------------------------|---------|
| File S | long-edge cap | long edge ≤ 160 | `--file-s 160` |
| File M | long-edge cap | long edge ≤ 360 | `--file-m 360` |
| Photo SM | short-edge cap | short edge ≤ 240 | `--photo-sm 240` |
| Photo M | short-edge cap | short edge ≤ 320 | `--photo-m 320` |
| Photo XL | short-edge cap | short edge ≤ 1280 | `--photo-xl 1280` |

Examples: a `4000x3000` landscape image → File S `160x120`; Photo SM `320x240`, M `427x320`, XL `1707x1280`. A `1920x1080` image → Photo XL stays `1920x1080` (short edge 1080 < 1280, no upscaling).

### Frame extraction & cropping (videos)

- **Seek time (`--seek auto`, default):** video longer than 10 s → frame at **2 s**; otherwise → frame at **1 s**. Unknown duration is treated as ≤ 10 s; very short clips fall back to the first frame (`0 s`). Override with a number of seconds (`--seek 3`) or `--seek mid` for the midpoint.
- **Cropping (default on):** ffmpeg is invoked with `-apply_cropping none` to keep the full uncropped coded frame (avoids iPhone / HEVC `conformance window` cropping that otherwise changes dimensions and trims edges). Enabled only when the installed ffmpeg supports it (7.1+); otherwise falls back to default cropping with a warning. Use `--no-crop` to disable.

## Requirements

- **Python 3.8+** (DSM 7.2 ships `/usr/bin/python3`; no third-party packages needed — standard library only)
- **ImageMagick** (`magick` for IM7, or IM6 `convert`) for images — must have HEIC support (e.g. SynoCommunity ImageMagick with a recent `libheif`)
- **ffmpeg / ffprobe** for videos — ffmpeg 7.1+ recommended for `-apply_cropping none` and HEVC decoding

`jthumbs` auto-detects these tools in common Synology paths and on `PATH`. Override with `--magick`, `--ffmpeg`, `--ffprobe` if needed.

## Installation

```bash
# Copy the script to your NAS and make it executable
chmod +x /opt/xbin/jthumbs.py

# Ensure LF line endings (if transferred from Windows with CRLF)
sed -i 's/\r$//' /opt/xbin/jthumbs.py
```

## Usage

Always run a dry-run first to preview what will be changed:

```bash
# Preview orphaned caches and missing thumbnails (no writes)
python3 /opt/xbin/jthumbs.py /volume1/photo --clean --file --photo --dry-run

# Execute: clean orphans + generate File & Photo caches recursively
python3 /opt/xbin/jthumbs.py /volume1/photo --clean --file --photo

# Only generate Photo caches for a single video, at the midpoint
python3 /opt/xbin/jthumbs.py /volume1/photo/IMG_2191.MOV --photo --seek mid

# Force-rebuild all caches under a directory
python3 /opt/xbin/jthumbs.py /volume1/photo --file --photo --force

# One pass: clean + generate, limited to 2 levels deep
python3 /opt/xbin/jthumbs.py /volume1/photo --clean --file --photo --max-depth 2

# Keep ffmpeg's default cropping instead of the full uncropped frame
python3 /opt/xbin/jthumbs.py /volume1/photo --photo --no-crop
```

After generating caches, restart Photos so it re-reads them:

```bash
synopkgctl stop SynologyPhotos && synopkgctl start SynologyPhotos
```

### Scheduling (optional)

Add a scheduled user-defined script in **Control Panel → Task Scheduler** to incrementally backfill new files:

```bash
python3 /opt/xbin/jthumbs.py /volume1/photo --clean --file --photo --log /volume1/homes/admin/jthumbs.log
```

## Options

```
usage: jthumbs.py [-h] [--clean] [--file] [--photo] [--force] [--dry-run]
                  [--seek SEEK] [--no-crop] [--max-depth MAX_DEPTH]
                  [--timeout TIMEOUT] [--file-s FILE_S] [--file-m FILE_M]
                  [--photo-sm PHOTO_SM] [--photo-m PHOTO_M]
                  [--photo-xl PHOTO_XL] [--magick MAGICK] [--ffmpeg FFMPEG]
                  [--ffprobe FFPROBE] [--log LOGFILE] [-v]
                  path
```

| Option | Description |
|--------|-------------|
| `path` | Media file or directory (directories are walked recursively; `@eaDir` skipped) |
| `--clean` | Delete orphaned `@eaDir` cache folders (source missing) |
| `--file` | Generate File caches (`SYNOFILE_THUMB_*`, images only) |
| `--photo` | Generate Photo caches (`SYNOPHOTO_THUMB_*`, images + videos) |
| `--force`, `-f` | Overwrite existing caches (default: only generate missing) |
| `--dry-run`, `-n` | Preview operations without writing anything |
| `--seek` | Video frame time: `auto` (default, >10 s → 2 s, else 1 s), seconds, or `mid` |
| `--no-crop` | Disable `-apply_cropping none` (use ffmpeg default cropping) |
| `--max-depth N` | Limit recursion depth (`0` = top level only; default unlimited) |
| `--timeout N` | Per-command timeout in seconds (default 120) |
| `--file-s / --file-m` | File S / M long-edge cap (default 160 / 360) |
| `--photo-sm / --photo-m / --photo-xl` | Photo SM / M / XL short-edge cap (default 240 / 320 / 1280) |
| `--magick / --ffmpeg / --ffprobe` | Manual tool paths |
| `--log FILE` | Also write logs to a file |
| `-v`, `--verbose` | Debug-level logging |

Supported extensions: images `.png .jpg .jpeg .heic .heif .hif`; videos `.mp4 .mov`.

## Notes

- `--clean` is irreversible — always preview with `--dry-run` first and confirm the list.
- Deleting or renaming media via SSH `mv`/`rm` leaves orphaned `@eaDir` folders; `--clean` removes them safely by checking that no source file with the same name exists in the parent directory.
- Synology may regenerate some caches on its own; this tool simply fills in what is missing.
- This is an independent helper and is not affiliated with Synology.

## License

MIT — see [LICENSE](LICENSE).
