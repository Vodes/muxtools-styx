from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from cyclopts import App, Parameter
from muxtools import ParsedFile, Setup
from pydantic import ValidationError

from .batch import (
    BatchMatch,
    BatchPreflight,
    BatchResult,
    BatchValidationError,
    parse_episode_sync_overrides,
    process_batch,
)
from .inspect import format_inspection, inspect_file
from .matching import format_episode, parse_filename
from .mux import (
    _prepare_mux_plan,
    _resolve_setup_tokens,
    can_edit_in_place,
    composed_media,
    plan_mux,
    process_mux,
    resolve_output_template,
)
from .plan import format_mux_plan
from .preview import MuxPreviewResult, render_mux_preview
from .selection import MuxOptions, Selection, SyncOptions, TrackOptions, TransformOptions, validate_options
from .sync import DEFAULT_FRAME_TOLERANCE, DEFAULT_MIN_STANDARD_SCORE, SyncRejectedError, format_sync_plan

app = App(name="muxtools-styx")
_JSON_MODE = False
_DEFAULT_OUT_DIR = Path("premux")
_DEFAULT_OUT_NAME = "$show$ - $ep$ (premux)"
_DEFAULT_MKV_TITLE = "$show$ - $ep$"

AutoSyncOpt = Annotated[bool, Parameter(help="Detect and snap sync automatically to known canonical frame offsets.")]
AutoSyncToleranceOpt = Annotated[float, Parameter(help="Maximum deviation in frames allowed when snapping to a known offset.")]
AutoSyncMinScoreOpt = Annotated[float, Parameter(help="Minimum audio correlation standard score required to accept auto-sync.")]
AutoSyncOffsetOpt = Annotated[tuple[int, ...], Parameter(help="Additional non-negative canonical frame offsets to allow for auto-sync.")]
PreferDonorSubLangOpt = Annotated[
    tuple[str, ...],
    Parameter(help="Subtitle language(s) where donor full subtitles replace target ones when present."),
]


def _configure_json_logging() -> None:
    from muxtools.utils.log import logger as muxtools_logger

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s | %(message)s"))
    muxtools_logger.handlers = [handler]
    muxtools_logger.setLevel(logging.INFO)
    muxtools_logger.propagate = False


@dataclass(frozen=True)
class PolicyCliOptions:
    keep_video: bool = False
    keep_audio: bool = False
    fill_audio: bool = False
    best_audio: bool = False
    keep_subs: bool = False
    keep_subs_missing_languages: bool = False
    keep_non_english: bool = False
    prefer_donor_sub_language: PreferDonorSubLangOpt = ()
    discard_new_subs: bool = False
    remove_unnecessary: bool = False
    audio_language: tuple[str, ...] = ()
    sub_language: tuple[str, ...] = ()
    restyle_subs: bool = False
    restyle_language: tuple[str, ...] = ()
    fix_tags: bool = False
    normalize_track_names: bool = False
    tpp: bool = False
    audio_sync: int = 0
    sub_sync: int = 0
    auto_sync: AutoSyncOpt = False
    auto_sync_tolerance: AutoSyncToleranceOpt = DEFAULT_FRAME_TOLERANCE
    auto_sync_min_score: AutoSyncMinScoreOpt = DEFAULT_MIN_STANDARD_SCORE
    auto_sync_offset: AutoSyncOffsetOpt = ()
    treat_enm_as_english: Annotated[bool, Parameter(help="Treat enm (Honorifics) tracks as English for selection and restyling.")] = True

    def to_mux_options(self) -> MuxOptions:
        return MuxOptions(
            tracks=TrackOptions(
                keep_video=self.keep_video,
                keep_audio=self.keep_audio,
                fill_audio=self.fill_audio,
                best_audio=self.best_audio,
                keep_subs=self.keep_subs,
                keep_subs_missing_languages=self.keep_subs_missing_languages,
                keep_non_english=self.keep_non_english,
                prefer_donor_sub_languages=self.prefer_donor_sub_language,
                discard_new_subs=self.discard_new_subs,
                remove_unnecessary=self.remove_unnecessary,
                audio_languages=self.audio_language or ("ja", "en", "de"),
                sub_languages=self.sub_language or ("en", "de"),
            ),
            transforms=TransformOptions(
                restyle_subs=self.restyle_subs,
                restyle_languages=self.restyle_language or ("en", "de"),
                fix_tags=self.fix_tags,
                normalize_track_names=self.normalize_track_names,
                tpp=self.tpp,
            ),
            sync=SyncOptions(
                audio_sync=self.audio_sync,
                sub_sync=self.sub_sync,
                auto_sync=self.auto_sync,
                auto_sync_tolerance=self.auto_sync_tolerance,
                auto_sync_min_score=self.auto_sync_min_score,
                extra_known_offsets=self.auto_sync_offset,
            ),
            treat_enm_as_english=self.treat_enm_as_english,
        )


PolicyOpt = Annotated[PolicyCliOptions, Parameter(name="*")]
_DEFAULT_POLICY = PolicyCliOptions()


def _infer_episode_and_show(target: Path, episode: str | None, show_name: str | None, episode_padding: int) -> tuple[str, str]:
    parsed = parse_filename(target)
    inferred_episode = str(parsed.episode) if parsed.episode is not None else (parsed.raw_episode or "01")
    return format_episode(episode or inferred_episode, episode_padding), show_name or parsed.title or target.stem


def _setup(
    target: Path,
    *,
    episode: str | None,
    show_name: str | None,
    out_dir: Path,
    out_name: str,
    mkv_title: str,
    clean_work_dirs: bool,
    episode_padding: int = 2,
    work_dir: Path | None = None,
) -> Setup:
    formatted_episode, resolved_show = _infer_episode_and_show(target, episode, show_name, episode_padding)
    kwargs: dict[str, Any] = {
        "episode": formatted_episode,
        "show_name": resolved_show,
        "out_dir": str(out_dir),
        "out_name": out_name,
        "mkv_title_naming": mkv_title,
        "clean_work_dirs": clean_work_dirs,
    }
    if work_dir is not None:
        kwargs["work_dir"] = str(work_dir)
    return Setup(**kwargs)


def _emit(value: dict[str, Any], human: str) -> None:
    print(json.dumps(value, ensure_ascii=False, separators=(",", ":")) if _JSON_MODE else human)


def _emit_progress(event: dict[str, Any]) -> None:
    print(json.dumps({"progress": event}, ensure_ascii=False, separators=(",", ":")), file=sys.stderr, flush=True)


@app.command
def mux(
    target: Path,
    *,
    donor: Path | None = None,
    supplemental_info: str | None = None,
    donor_supplemental_info: str | None = None,
    episode: str | None = None,
    episode_padding: Annotated[int, Parameter(help="Minimum digits for numeric episode identifiers (at least 2).")] = 2,
    show_name: str | None = None,
    out_dir: Annotated[Path | None, Parameter(help="Output directory (defaults to 'premux').")] = None,
    out_name: Annotated[str | None, Parameter(help="Output filename template (defaults to '$show$ - $ep$ (premux)').")] = None,
    mkv_title: Annotated[str | None, Parameter(help="MKV container title template (defaults to '$show$ - $ep$').")] = None,
    clean_work_dirs: bool = True,
    output: Annotated[Path | None, Parameter(name=["--output", "-o"])] = None,
    overwrite: bool = False,
    dry_run: bool = False,
    progress_json: bool = False,
    policy: PolicyOpt = _DEFAULT_POLICY,
) -> None:
    """Mux one target, optionally retaining selected tracks from a donor."""
    formatted_episode, resolved_show = _infer_episode_and_show(target, episode, show_name, episode_padding)
    options = policy.to_mux_options()
    validate_options(options, donor, target=target, donor_supplemental_info=donor_supplemental_info, warn_unused=not dry_run)

    allow_implicit_in_place = out_dir is None and out_name is None
    in_place = can_edit_in_place(options, donor, output, target, allow_implicit_in_place=allow_implicit_in_place)
    if dry_run:
        effective_title = (
            (_DEFAULT_MKV_TITLE if mkv_title is None else mkv_title)
            if (not in_place or mkv_title is not None or options.transforms.fix_tags)
            else None
        )
        if progress_json:
            _emit_progress({"event": "preflight_start", "total": 1})
            _emit_progress(
                {
                    "event": "preflight_episode_start",
                    "index": 1,
                    "total": 1,
                    "episode": formatted_episode,
                    "target": str(target),
                    "donor": None if donor is None else str(donor),
                }
            )
        plan = plan_mux(
            target,
            donor=donor,
            supplemental_info=supplemental_info,
            donor_supplemental_info=donor_supplemental_info,
            options=options,
            outfile=output,
            out_dir=None if (in_place or output is not None) else (_DEFAULT_OUT_DIR if out_dir is None else out_dir),
            out_name=None if (in_place or output is not None) else (_DEFAULT_OUT_NAME if out_name is None else out_name),
            mkv_title=effective_title,
            show_name=resolved_show,
            episode=formatted_episode,
            overwrite=overwrite,
            allow_implicit_in_place=allow_implicit_in_place,
            _warn_options=False,
        )
        if progress_json:
            _emit_progress(
                {
                    "event": "preflight_episode_done",
                    "index": 1,
                    "total": 1,
                    "episode": formatted_episode,
                    "target": str(plan.target),
                    "donor": None if plan.donor is None else str(plan.donor),
                    "output": str(plan.output),
                    "mode": plan.mode,
                    "sync_status": None if plan.sync is None else plan.sync.status,
                }
            )
        _emit(plan.to_dict(), format_mux_plan(plan))
        return

    explicit_title: str | None = None
    created_workdir: Path | None = None
    created_workdir_root = False
    previous_setup = os.environ.get("vof_setup")
    setup_created = False
    if in_place:
        if mkv_title is not None or options.transforms.fix_tags:
            title_template = _DEFAULT_MKV_TITLE if mkv_title is None else mkv_title
            explicit_title = (
                _resolve_setup_tokens(title_template, show_name=resolved_show, episode=formatted_episode, clean=True) if title_template else ""
            )
    else:
        workdir_root = Path.cwd() / "_workdir"
        candidate_workdir = workdir_root / formatted_episode
        created_workdir_root = not workdir_root.exists()
        existed_before = candidate_workdir.exists()
        setup = _setup(
            target,
            episode=episode,
            episode_padding=episode_padding,
            show_name=show_name,
            out_dir=_DEFAULT_OUT_DIR if out_dir is None else out_dir,
            out_name=_DEFAULT_OUT_NAME if out_name is None else out_name,
            mkv_title=_DEFAULT_MKV_TITLE if mkv_title is None else mkv_title,
            clean_work_dirs=clean_work_dirs,
        )
        setup_created = True
        if not existed_before and setup.work_dir:
            created_workdir = Path(setup.work_dir)

    try:
        preview_plan = None
        preview_target_info = None
        if progress_json:
            _emit_progress({"event": "preflight_start", "total": 1})
            _emit_progress(
                {
                    "event": "preflight_episode_start",
                    "index": 1,
                    "total": 1,
                    "episode": formatted_episode,
                    "target": str(target),
                    "donor": None if donor is None else str(donor),
                }
            )
            preview_plan, preview_target_info, _, _ = _prepare_mux_plan(
                target,
                donor=donor,
                supplemental_info=supplemental_info,
                donor_supplemental_info=donor_supplemental_info,
                options=options,
                outfile=output,
                out_dir=None if (in_place or output is not None) else (_DEFAULT_OUT_DIR if out_dir is None else out_dir),
                out_name=None if (in_place or output is not None) else (_DEFAULT_OUT_NAME if out_name is None else out_name),
                mkv_title=None if in_place else (_DEFAULT_MKV_TITLE if mkv_title is None else mkv_title),
                explicit_mkv_title=explicit_title if in_place else None,
                show_name=resolved_show,
                episode=formatted_episode,
                overwrite=overwrite,
                allow_implicit_in_place=allow_implicit_in_place,
                _warn_options=False,
                _emit_tpp_warning=False,
            )
            _emit_progress(
                {
                    "event": "preflight_episode_done",
                    "index": 1,
                    "total": 1,
                    "episode": formatted_episode,
                    "target": str(preview_plan.target),
                    "donor": None if preview_plan.donor is None else str(preview_plan.donor),
                    "output": str(preview_plan.output),
                    "mode": preview_plan.mode,
                    "sync_status": None if preview_plan.sync is None else preview_plan.sync.status,
                }
            )
            _emit_progress(
                {
                    "event": "episode_start",
                    "index": 1,
                    "total": 1,
                    "episode": formatted_episode,
                    "target": str(preview_plan.target),
                    "donor": None if preview_plan.donor is None else str(preview_plan.donor),
                    "output": str(preview_plan.output),
                    "mode": preview_plan.mode,
                }
            )
        result = process_mux(
            target,
            donor=donor,
            supplemental_info=supplemental_info,
            donor_supplemental_info=donor_supplemental_info,
            options=options,
            outfile=output,
            overwrite=overwrite,
            allow_implicit_in_place=allow_implicit_in_place,
            explicit_mkv_title=explicit_title,
            _target_info=preview_target_info,
            _plan=preview_plan,
            _warn_options=False,
        )
    except Exception as error:
        if progress_json:
            _emit_progress({"event": "episode_error", "index": 1, "total": 1, "episode": formatted_episode, "error": str(error)})
        if created_workdir is not None and created_workdir.is_dir() and not any(created_workdir.iterdir()):
            created_workdir.rmdir()
            if created_workdir_root and created_workdir.parent.is_dir() and not any(created_workdir.parent.iterdir()):
                created_workdir.parent.rmdir()
        raise
    finally:
        if setup_created:
            if previous_setup is None:
                os.environ.pop("vof_setup", None)
            else:
                os.environ["vof_setup"] = previous_setup
    if progress_json:
        _emit_progress({"event": "episode_done", "index": 1, "total": 1, "episode": formatted_episode, "output": str(result.resolve())})
    _emit({"output": str(result.resolve())}, f"Output: {result.resolve()}")


@app.command
def inspect(file: Path) -> None:
    """Inspect filename elements and local media tracks."""
    result = inspect_file(file)
    _emit(result, format_inspection(result))


def _resolve_batch_output(
    match: BatchMatch,
    target_info: ParsedFile,
    selection: Selection,
    out_dir: Path,
    out_name: str,
    show_name: str | None,
    episode_padding: int = 2,
) -> Path:
    info = parse_filename(match.target)
    formatted_episode = format_episode(match.episode.number, episode_padding)
    resolved_show = show_name or info.title or match.target.stem
    template = _resolve_setup_tokens(out_name, show_name=resolved_show, episode=formatted_episode)
    return resolve_output_template(template, composed_media(target_info, selection), out_dir)


@app.command
def batch(
    target_dir: Path,
    *,
    donor_dir: Path | None = None,
    donor_season: Annotated[int | None, Parameter(help="Override the season for every donor file when matching (0 allows specials).")] = None,
    target_season: Annotated[int | None, Parameter(help="Override the season for every target file when matching (0 allows specials).")] = None,
    ignore_season: Annotated[bool, Parameter(help="Match by episode number only, ignoring season numbers on both sides.")] = False,
    supplemental_info: str | None = None,
    donor_supplemental_info: str | None = None,
    episode_offset: int = 0,
    skip_unmatched: bool = False,
    dry_run: bool = False,
    in_place: bool = False,
    progress_json: bool = False,
    episode_padding: Annotated[int, Parameter(help="Minimum digits for numeric episode identifiers (at least 2).")] = 2,
    show_name: str | None = None,
    out_dir: Annotated[Path | None, Parameter(help="Output directory (defaults to 'premux').")] = None,
    out_name: Annotated[str | None, Parameter(help="Output filename template (defaults to '$show$ - $ep$ (premux)').")] = None,
    mkv_title: Annotated[str | None, Parameter(help="MKV container title template (defaults to '$show$ - $ep$').")] = None,
    clean_work_dirs: bool = True,
    overwrite: bool = False,
    episode_sync: Annotated[
        tuple[str, ...],
        Parameter(help="Per-episode manual sync override: EP:AUDIO_MS[,SUB_MS] (e.g. 04:-1128 or S01E04:-1128,-1001)."),
    ] = (),
    policy: PolicyOpt = _DEFAULT_POLICY,
) -> None:
    """Preflight and sequentially process an episode directory."""
    if in_place and (out_dir is not None or out_name is not None):
        raise ValueError("--in-place cannot be combined with --out-dir or --out-name")
    resolved_out_dir = _DEFAULT_OUT_DIR if out_dir is None else out_dir
    resolved_out_name = _DEFAULT_OUT_NAME if out_name is None else out_name
    resolved_mkv_title = _DEFAULT_MKV_TITLE if mkv_title is None else mkv_title
    options = policy.to_mux_options()
    episode_sync_overrides = parse_episode_sync_overrides(episode_sync) if episode_sync else None
    resolver = (
        None
        if in_place
        else lambda match, target_info, selection: _resolve_batch_output(
            match,
            target_info,
            selection,
            resolved_out_dir,
            resolved_out_name,
            show_name,
            episode_padding,
        )
    )

    def setup_match(match: BatchMatch, outfile: Path) -> None:
        ep_str = format_episode(match.episode.number, episode_padding)
        workdir_name = match.episode.label() if match.episode.season is not None else ep_str
        _setup(
            match.target,
            episode=str(match.episode.number),
            episode_padding=episode_padding,
            show_name=show_name,
            out_dir=outfile.parent,
            out_name=outfile.name,
            mkv_title=resolved_mkv_title,
            clean_work_dirs=clean_work_dirs,
            work_dir=Path.cwd() / "_workdir" / workdir_name,
        )

    effective_mkv_title = resolved_mkv_title if (not in_place or mkv_title is not None or options.transforms.fix_tags) else None
    result = process_batch(
        target_dir,
        donor_dir=donor_dir,
        donor_season=donor_season,
        target_season=target_season,
        ignore_season=ignore_season,
        supplemental_info=supplemental_info,
        donor_supplemental_info=donor_supplemental_info,
        episode_offset=episode_offset,
        episode_padding=episode_padding,
        skip_unmatched=skip_unmatched,
        dry_run=dry_run,
        in_place=in_place,
        show_name=show_name,
        mkv_title=effective_mkv_title,
        output_resolver=resolver,
        overwrite=overwrite,
        options=options,
        episode_sync_overrides=episode_sync_overrides,
        setup_factory=setup_match,
        on_progress=_emit_progress if progress_json else None,
    )
    if isinstance(result, BatchPreflight):
        _emit(result.to_dict(), _format_preflight(result))
        return
    assert isinstance(result, BatchResult)
    _emit(result.to_dict(), "\n".join(f"Output: {path.resolve()}" for path in result.outputs))


@app.command(name="preview")
def preview(
    target: Path,
    *,
    donor: Path | None = None,
    supplemental_info: str | None = None,
    donor_supplemental_info: str | None = None,
    output: Annotated[Path, Parameter(name=["--output", "-o"])],
    overwrite: bool = False,
    start: Annotated[float | None, Parameter(help="Start time in seconds for the preview window.")] = None,
    duration: Annotated[float, Parameter(help="Duration in seconds of the preview clip (1-120).")] = 20.0,
    audio_index: Annotated[int | None, Parameter(help="0-based index among kept audio tracks in the mux plan.")] = None,
    sub_index: Annotated[int | None, Parameter(help="0-based index among kept subtitle tracks in the mux plan.")] = None,
    burn_subs: Annotated[bool, Parameter(help="Burn the selected kept subtitle track into the preview video.")] = True,
    audio_sync_override: Annotated[int | None, Parameter(help="Override audio sync in milliseconds for this preview clip.")] = None,
    sub_sync_override: Annotated[int | None, Parameter(help="Override subtitle sync in milliseconds for this preview clip.")] = None,
    use_measured: Annotated[bool, Parameter(help="When --auto-sync rejects an offset, preview the raw measured offset instead of failing.")] = False,
    height: Annotated[int, Parameter(help="Output video height in pixels (144-2160).")] = 720,
    policy: PolicyOpt = _DEFAULT_POLICY,
) -> None:
    """Render a short browser-playable MP4 clip previewing a planned mux (tracks, restyling, and sync)."""
    if use_measured and not policy.auto_sync:
        raise ValueError("use_measured requires auto_sync")
    options = policy.to_mux_options()
    validate_options(options, donor, target=target, donor_supplemental_info=donor_supplemental_info, warn_unused=False)
    plan = plan_mux(
        target,
        donor=donor,
        supplemental_info=supplemental_info,
        donor_supplemental_info=donor_supplemental_info,
        options=options,
        out_dir=_DEFAULT_OUT_DIR,
        out_name=_DEFAULT_OUT_NAME,
        mkv_title=_DEFAULT_MKV_TITLE,
        allow_implicit_in_place=False,
        check_output_conflicts=False,
        _warn_options=False,
    )
    result = render_mux_preview(
        plan,
        options,
        output=output,
        start_seconds=start,
        duration_seconds=duration,
        audio_index=audio_index,
        sub_index=sub_index,
        burn_subs=burn_subs,
        audio_sync_override=audio_sync_override,
        sub_sync_override=sub_sync_override,
        use_measured=use_measured,
        height=height,
        overwrite=overwrite,
    )
    _emit(result.to_dict(), _format_mux_preview(result))


def _format_mux_preview(result: MuxPreviewResult) -> str:
    audio_title = f" '{result.audio.final_title}'" if result.audio.final_title else ""
    lines = [
        f"Preview: {result.output}",
        f"Window: {result.start_seconds:.1f}s + {result.duration_seconds:.1f}s",
        f"Video: [{result.video.source}] #{result.video.index} {result.video.codec}",
        f"Audio: [{result.audio.source}] #{result.audio.index} ({result.audio.final_language}){audio_title} sync={result.audio_sync_ms:+d}ms",
    ]
    if result.burned_subtitles and result.subtitle is not None:
        sub_title = f" '{result.subtitle.final_title}'" if result.subtitle.final_title else ""
        restyle_part = ", restyled" if result.restyled_subtitles else ""
        sync_part = f"shift={result.sub_sync_frames:+d}f" if result.sub_sync_frames else f"sync={result.sub_sync_ms:+d}ms"
        lines.append(
            f"Subtitles: [{result.subtitle.source}] #{result.subtitle.index} ({result.subtitle.final_language}){sub_title}"
            f" {sync_part} (burned{restyle_part})"
        )
    if result.sync is not None:
        lines.extend(format_sync_plan(result.sync))
    return "\n".join(lines)


def _format_preflight(preflight: BatchPreflight) -> str:
    lines = [f"Matches: {len(preflight.matches)}"]
    for idx, match in enumerate(preflight.matches):
        donor = f" <- {match.donor.name}" if match.donor else ""
        output = f" -> {preflight.outputs[idx]}" if idx < len(preflight.outputs) else ""
        plan_suffix = ""
        if idx < len(preflight.plans):
            plan = preflight.plans[idx]
            sync_part = ""
            if plan.sync is not None:
                if plan.sync.status == "matched":
                    applied_ms = plan.sync.applied_audio_ms or plan.sync.applied_sub_ms
                    sync_part = f", sync={plan.sync.applied_frames or 0:+d}f ({applied_ms:+d}ms)"
                elif plan.sync.status == "rejected":
                    measured = f" ({plan.sync.measured_frames:+.2f}f)" if plan.sync.measured_frames is not None else ""
                    reason = f": {plan.sync.reason}" if plan.sync.reason else ""
                    sync_part = f", sync=REJECTED{measured}{reason}"
                elif plan.sync.status == "manual":
                    sync_part = f", sync=A:{plan.sync.applied_audio_ms:+d}ms/S:{plan.sync.applied_sub_ms:+d}ms"
            plan_suffix = f" [{plan.mode}, {len(plan.tracks)} kept/{len(plan.dropped_tracks)} dropped{sync_part}]"
        lines.append(f"  {match.episode}: {match.target.name}{donor}{output}{plan_suffix}")
    if preflight.sync_failures:
        lines.append("Sync failures: " + ", ".join(path.name for path in preflight.sync_failures))
    if preflight.skipped:
        lines.append("Skipped: " + ", ".join(path.name for path in preflight.skipped))
    if preflight.unused_donors:
        lines.append("Unused donors: " + ", ".join(path.name for path in preflight.unused_donors))
    return "\n".join(lines)


def _format_cli_error(error: Exception) -> tuple[str, str]:
    if isinstance(error, ValidationError):
        messages: list[str] = []
        for entry in error.errors():
            msg = str(entry.get("msg", "")).removeprefix("Value error, ")
            loc = ".".join(str(part) for part in entry.get("loc", ()))
            messages.append(f"{loc}: {msg}" if loc and loc not in msg else msg)
        return "ValueError", "; ".join(messages) or "invalid options"
    return error.__class__.__name__, str(error)


def main() -> None:
    global _JSON_MODE
    arguments = sys.argv[1:]
    _JSON_MODE = "--json" in arguments
    arguments = [argument for argument in arguments if argument != "--json"]
    if _JSON_MODE:
        _configure_json_logging()
    try:
        app(arguments)
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except Exception as error:  # noqa: BLE001 - the CLI boundary emits stable errors.
        code, message = _format_cli_error(error)
        if _JSON_MODE:
            payload: dict[str, Any] = {"code": code, "message": message}
            if isinstance(error, BatchValidationError):
                payload["preflight"] = error.preflight.to_dict()
            elif isinstance(error, SyncRejectedError):
                payload["sync"] = error.sync_plan.to_dict()
            print(json.dumps({"error": payload}, ensure_ascii=False, separators=(",", ":")), file=sys.stderr)
        else:
            if isinstance(error, BatchValidationError) and error.preflight.plans:
                print(_format_preflight(error.preflight), file=sys.stderr)
            print(f"error: {message}", file=sys.stderr)
        raise SystemExit(1) from None
