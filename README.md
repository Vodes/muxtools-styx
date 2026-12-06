# muxtools-styx

The Python muxing CLI and library behind Styx, built on top of [muxtools](https://github.com/Jaded-Encoding-Thaumaturgy/muxtools).

It handles cleaning up single MKVs, combining a new release with audio/subtitle tracks from a donor file, auto-syncing shifted releases, rendering short preview clips, inspecting media and parsed filenames, and batch-processing episode folders.

Requires Python 3.12+ along with MKVToolNix and FFmpeg (either on `PATH` or managed via `muxtools binaries`).
Prebuilt wheels are published for Linux x86_64/ARM64, Windows x86_64/ARM64, and macOS ARM64.

## Target vs. Donor

When combining two releases of the same episode:

- **Target**: the base (usually newer) file you're building the output from — its video, chapters, and tracks are kept by default.
- **Donor**: an optional second (usually older/original) file that donates selected tracks into the target — for example, pulling a dub or missing subtitles from an older release into a new one.

Sync offsets are applied to whichever side isn't providing the video (normally the donor, or the target when `--keep-video` is set).

## CLI

The CLI is installed as `muxtools-styx`, with `mt-styx` and `mts` as shorthands. Run `--help` on any command for the full list of options.

```console
muxtools-styx mux target.mkv -o finished.mkv
muxtools-styx mux target.mkv --donor previous.mkv --fill-audio --keep-subs-missing-languages --auto-sync
muxtools-styx batch downloads/ --donor-dir previous/ --out-dir muxed --dry-run
muxtools-styx preview target.mkv --donor previous.mkv --fill-audio --auto-sync -o preview.mp4
muxtools-styx --json inspect '[Group] Show - 03 [1080p CR].mkv'
```

### Main track & cleanup flags

- `--keep-video`: use the donor's video track instead of the target's.
- `--keep-audio`: append all donor audio tracks.
- `--fill-audio`: append donor audio languages missing from the target, along with matching forced/signs, CC, SDH, and dubtitle tracks (cannot be combined with `--keep-audio`).
- `--keep-subs`: append all donor subtitles.
- `--keep-subs-missing-languages`: append donor subtitle languages missing from the target.
- `--keep-non-english`: append non-English donor subtitles.
- `--prefer-donor-sub-language`: replace target full subtitles for the given language(s) with the donor's when available.
- `--discard-new-subs`: drop target subtitles before applying donor subtitle flags.
- `--best-audio`: keep a single Japanese audio track using a simple web-audio quality preference.
- `--remove-unnecessary`: drop audio/subtitle languages outside the configured keep list.

### Sync, restyling, and metadata

- **Syncing**: pass `--auto-sync` to measure the audio offset via MFCC correlation and snap it to known frame shifts (1s/2s/etc. lead-ins, Crunchyroll intros), or pass manual `--audio-sync` / `--sub-sync` offsets in milliseconds.
- **Restyling & tags**: `--restyle-subs` runs the Styx Gandhi-family ASS cleanup on selected subtitles. `--fix-tags` repairs technical track flags/metadata, and `--normalize-track-names` cleans up track titles.
  `enm` (Honorifics) tracks are treated as English by default; pass `--no-treat-enm-as-english` to turn that off.
- **In-place edits**: a single-file `mux` that only uses `--fix-tags` and/or `--normalize-track-names` edits the MKV in place with `mkvpropedit` when no separate output path is specified.
- **Metadata & naming**: `--supplemental-info` / `--donor-supplemental-info` let you pass extra release tags when the filename itself doesn't include a recognizable streaming service.
  Numeric episode numbers are zero-padded to at least 2 digits (`--episode-padding 3` for 3 digits) and never truncated.
- **Batch matching**: `batch` pairs target and donor folders by season/episode, runs a full preflight before muxing anything, and processes matched episodes sequentially.
  Use `--donor-season` if donor filenames have a missing or different season (`0` for specials), and `--episode-offset` if episode numbering is shifted.
- **Work dirs & JSON**: muxtools work directories are cleaned up after a successful mux unless you pass `--no-clean-work-dirs`.
  With `--json`, diagnostics go to stderr and stdout emits a single JSON payload (dry-run plans, `{"output": "..."}`, or batch results). The deferred `$crc32$` token isn't allowed in `--out-name` since filenames are collision-checked during preflight.

## Python API

Create your `muxtools.Setup` as usual and pass it implicitly to `process_mux` (or `plan_mux` / `execute_mux_plan` if you want to inspect the plan first):

```python
from pathlib import Path

from muxtools import Setup
from muxtools_styx import MuxOptions, TrackOptions, process_mux

Setup(
    episode="03",
    show_name="Sousou no Frieren",
    out_dir="muxed",
    out_name="[Group] $show$ - $ep$ [$res$]",
)

output = process_mux(
    Path("target.mkv"),
    donor=Path("previous.mkv"),
    options=MuxOptions(tracks=TrackOptions(fill_audio=True, keep_subs_missing_languages=True)),
)
```

Batch functions (`plan_batch`, `process_batch`) accept the same options, plus `donor_season`, `episode_offset`, and `episode_padding`.

## Development

Clone with submodules (Anitomy lives under `subprojects/anitomy` and is bound via nanobind) and full Git history for `versioningit`:

```console
git submodule update --init --recursive
uv sync
uv run muxtools binaries sync
uv run ruff format
uv run ruff check .
uv run pyrefly check
uv run pytest
uv build
```
