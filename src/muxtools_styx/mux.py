from __future__ import annotations

import json
import os
import re
import tempfile
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from warnings import warn as python_warn

from muxtools import ABCTimestamps, ParsedFile, Premux, Setup, TrackType, apply_dynamic_tokens, get_setup_attr, get_setup_dir, mux
from muxtools.muxing.muxer import clean_name

from .metadata import edit_metadata_in_place, planned_metadata_arguments
from .plan import MuxMode, MuxPlan, TrackKind, TrackPlan, build_mux_plan
from .selection import (
    MKV_SUFFIXES,
    MuxOptions,
    Selection,
    select_tracks,
)
from .subtitles import transform_planned_subtitles
from .sync import SyncRejectedError, load_video_timestamps, resolve_sync_plan

_UNRESOLVED_TOKEN_RE = re.compile(r"\$[A-Za-z0-9_]+\$")


def _try_load_video_timestamps(parsed: ParsedFile) -> ABCTimestamps | None:
    try:
        return load_video_timestamps(parsed)
    except Exception:  # noqa: BLE001 - fall back to container delay when timestamps cannot be probed.
        return None


def _existing_file(path: Path, label: str) -> Path:
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"{label} file does not exist: {resolved}")
    return resolved


def _group_planned_by_source(tracks: tuple[TrackPlan, ...], chapter_source: Path) -> dict[Path, list[TrackPlan]]:
    grouped: dict[Path, list[TrackPlan]] = defaultdict(list)
    for planned in tracks:
        grouped[planned.source_file].append(planned)
    grouped.setdefault(chapter_source, [])
    return grouped


def _planned_track_ids(tracks: list[TrackPlan], kind: TrackKind) -> list[int] | None:
    result = [item.mkvmerge_id for item in tracks if item.kind == kind]
    return result or None


def _planned_sync_arguments(tracks: list[TrackPlan]) -> list[str]:
    arguments: list[str] = []
    for item in tracks:
        if item.sync_ms != 0:
            arguments.extend(("--sync", f"{item.mkvmerge_id}:{item.sync_ms}"))
    return arguments


def build_mux_inputs_from_plan(plan: MuxPlan, options: MuxOptions) -> list[Any]:
    grouped = _group_planned_by_source(plan.tracks, plan.chapter_source)
    attachment_keep = {att.source_file: att.keep_container_attachments for att in plan.attachments}

    transformed_tracks: list[Any] = []
    fonts: list[Any] = []
    transformed: set[tuple[Path, int]] = set()
    needs_sub_transform = options.transforms.restyle_subs or any(
        item.kind == "subtitle" and (item.will_restyle or bool(item.sync_frames)) for item in plan.tracks
    )
    if needs_sub_transform:
        transformed_tracks, fonts, transformed = transform_planned_subtitles(
            plan.tracks,
            plan.attachments,
            fix_tags=options.transforms.fix_tags,
        )

    inputs: list[Premux] = []
    source_file_ids: dict[Path, int] = {}
    for source, planned_tracks in grouped.items():
        passthrough = [item for item in planned_tracks if (item.source_file, item.index) not in transformed]
        keep_attachments = attachment_keep.get(source, False)
        if not passthrough and source != plan.chapter_source and not keep_attachments:
            continue
        arguments: list[str] = ["--no-global-tags"]
        arguments.extend(_planned_sync_arguments(passthrough))
        arguments.extend(
            planned_metadata_arguments(
                passthrough,
                normalize_names=options.transforms.normalize_track_names,
                fix_tags=options.transforms.fix_tags,
            )
        )
        source_file_ids[source] = len(inputs)
        inputs.append(
            Premux(
                source,
                video=_planned_track_ids(passthrough, "video"),
                audio=_planned_track_ids(passthrough, "audio"),
                subtitles=_planned_track_ids(passthrough, "subtitle"),
                keep_attachments=keep_attachments,
                keep_chapters=source == plan.chapter_source,
                mkvmerge_args=arguments,
                assume_absolute=True,
            )
        )

    transformed_keys = [
        (item.source_file, item.index) for item in plan.tracks if item.kind == "subtitle" and (item.source_file, item.index) in transformed
    ]
    transformed_file_ids = {key: len(inputs) + offset for offset, key in enumerate(transformed_keys)}
    track_order: list[str] = []
    for item in plan.tracks:
        key = (item.source_file, item.index)
        if key in transformed_file_ids:
            track_order.append(f"{transformed_file_ids[key]}:0")
        elif item.source_file in source_file_ids:
            track_order.append(f"{source_file_ids[item.source_file]}:{item.mkvmerge_id}")
    if inputs and track_order:
        inputs[0].args = ["--track-order", ",".join(track_order), *inputs[0].args]

    return [*inputs, *transformed_tracks, *fonts]


def composed_media(target: ParsedFile, selection: Selection) -> ParsedFile:
    counters: dict[TrackType, int] = defaultdict(int)
    tracks = []
    for item in (*selection.video, *selection.audio, *selection.subtitles):
        track_type = item.track.type
        tracks.append(replace(item.track, relative_index=counters[track_type]))
        counters[track_type] += 1
    return ParsedFile(target.container_info, tracks, True, target.source, target.raw_ffprobe, target.raw_mkvmerge)


def resolve_output_template(template: str, parsed: ParsedFile, out_dir: Path) -> Path:
    if "$crc32$" in template.casefold():
        raise ValueError("$crc32$ output templates cannot be preflighted safely")
    filename = apply_dynamic_tokens(template, parsed, True, caller=resolve_output_template)
    if _UNRESOLVED_TOKEN_RE.search(filename):
        raise ValueError(f"unresolved output token in template: {filename}")
    if not filename.casefold().endswith(".mkv"):
        filename = f"{filename}.mkv"
    relative = Path(filename)
    if relative.is_absolute() or relative.name != filename:
        raise ValueError(f"output template must resolve to a filename, not a path: {filename}")
    directory = out_dir.expanduser().resolve()
    output = (directory / relative).resolve()
    if not output.is_relative_to(directory):
        raise ValueError(f"output escapes the configured directory: {output}")
    return output


def resolve_setup_output(target: ParsedFile, selection: Selection) -> Path:
    template = _resolve_setup_tokens(str(get_setup_attr("out_name", "$show$ - $ep$ (premux)")))
    return resolve_output_template(template, composed_media(target, selection), Path(str(get_setup_attr("out_dir", "premux"))))


def _resolve_setup_tokens(template: str, *, show_name: str | None = None, episode: str | None = None, clean: bool = False) -> str:
    for attribute in get_setup_dir():
        if attribute in {"show_name", "episode"}:
            continue
        value = get_setup_attr(attribute, None)
        if isinstance(value, str):
            template = template.replace(f"${attribute}$", value)
    resolved_show = str(get_setup_attr("show_name", "Example")) if show_name is None else show_name
    resolved_ep = str(get_setup_attr("episode", "01")) if episode is None else episode
    if clean:
        template = template.replace("$show_name$", "$show$").replace("$episode$", "$ep$")
        template = clean_name(template)
    template = template.replace("$show_name$", resolved_show).replace("$episode$", resolved_ep)
    template = template.replace("$show$", resolved_show)
    template = template.replace("$ep$", resolved_ep)
    return template


def _resolve_explicit_output(outfile: Path, target: ParsedFile, selection: Selection) -> Path:
    resolved = outfile.expanduser().resolve()
    name = resolved.name
    if "$crc32$" in name.casefold():
        raise ValueError("$crc32$ output templates cannot be preflighted safely")
    if "$" not in name:
        return resolved
    expanded = apply_dynamic_tokens(name, composed_media(target, selection), True, caller=_resolve_explicit_output)
    if _UNRESOLVED_TOKEN_RE.search(expanded):
        raise ValueError(f"unresolved output token in path: {expanded}")
    return resolved.with_name(expanded)


def can_edit_in_place(
    options: MuxOptions,
    donor: Path | None,
    outfile: Path | None,
    target: Path,
    *,
    allow_implicit_in_place: bool = True,
) -> bool:
    tracks = options.tracks
    transforms = options.transforms
    metadata_only = transforms.fix_tags or transforms.normalize_track_names
    has_track_policy = any(
        (
            tracks.keep_video,
            tracks.keep_audio,
            tracks.fill_audio,
            tracks.best_audio,
            tracks.keep_subs,
            tracks.keep_subs_missing_languages,
            tracks.keep_non_english,
            bool(tracks.prefer_donor_sub_languages),
            tracks.discard_new_subs,
            tracks.remove_unnecessary,
        )
    )
    has_sync = options.sync.audio_sync != 0 or options.sync.sub_sync != 0 or options.sync.auto_sync
    resolved_target = target.expanduser().resolve()
    output_is_target = (outfile is None and allow_implicit_in_place) or (outfile is not None and outfile.expanduser().resolve() == resolved_target)
    return metadata_only and donor is None and not has_track_policy and not transforms.restyle_subs and not has_sync and output_is_target


def _resolve_plan_title(
    *,
    mode: MuxMode,
    options: MuxOptions,
    explicit_mkv_title: str | None,
    mkv_title: str | None,
    show_name: str | None,
    episode: str | None,
) -> str | None:
    if explicit_mkv_title is not None:
        return explicit_mkv_title or None
    if mkv_title is not None:
        return _resolve_setup_tokens(mkv_title, show_name=show_name, episode=episode, clean=True) or None
    if mode == "in_place" and not options.transforms.fix_tags:
        return None
    setup_title = str(get_setup_attr("mkv_title_naming", ""))
    return (_resolve_setup_tokens(setup_title, show_name=show_name, episode=episode, clean=True) or None) if setup_title else None


def _prepare_mux_plan(
    target: Path,
    *,
    donor: Path | None = None,
    supplemental_info: str | None = None,
    donor_supplemental_info: str | None = None,
    options: MuxOptions | None = None,
    outfile: Path | None = None,
    out_dir: Path | None = None,
    out_name: str | None = None,
    mkv_title: str | None = None,
    show_name: str | None = None,
    episode: str | None = None,
    overwrite: bool = False,
    allow_implicit_in_place: bool = True,
    explicit_mkv_title: str | None = None,
    check_output_conflicts: bool = True,
    _target_info: ParsedFile | None = None,
    _donor_info: ParsedFile | None = None,
    _selection: Selection | None = None,
    _warn_options: bool = True,
    _emit_tpp_warning: bool = True,
) -> tuple[MuxPlan, ParsedFile, ParsedFile | None, Selection]:
    options = options or MuxOptions()
    target = _existing_file(target, "target")
    donor = _existing_file(donor, "donor") if donor is not None else None
    warnings: list[str] = []
    if options.transforms.tpp:
        message = "TPP is not implemented; the option is currently a no-op."
        warnings.append(message)
        if _emit_tpp_warning:
            python_warn(message, stacklevel=2)

    target_info = _target_info if _target_info is not None else ParsedFile.from_file(target, process_mux)
    donor_info = _donor_info if _donor_info is not None else (ParsedFile.from_file(donor, process_mux) if donor is not None else None)
    selection = (
        _selection
        if _selection is not None
        else select_tracks(
            target_info,
            donor_info,
            options,
            target_supplemental_info=supplemental_info,
            donor_supplemental_info=donor_supplemental_info,
            warn_unused=_warn_options,
            warnings_out=warnings,
        )
    )

    if can_edit_in_place(options, donor, outfile, target, allow_implicit_in_place=allow_implicit_in_place):
        if target.suffix.casefold() != ".mkv":
            raise ValueError("in-place metadata editing requires an MKV input")
        resolved_title = _resolve_plan_title(
            mode="in_place",
            options=options,
            explicit_mkv_title=explicit_mkv_title,
            mkv_title=mkv_title,
            show_name=show_name,
            episode=episode,
        )
        plan = build_mux_plan(
            mode="in_place",
            target=target,
            donor=donor,
            output=target,
            will_overwrite=False,
            mkv_title=resolved_title,
            target_info=target_info,
            donor_info=donor_info,
            selection=selection,
            options=options,
            episode=episode,
            show_name=show_name,
            target_supplemental_info=supplemental_info,
            donor_supplemental_info=donor_supplemental_info,
            warnings=tuple(warnings),
        )
        return plan, target_info, donor_info, selection

    if outfile is not None:
        resolved_outfile = _resolve_explicit_output(outfile, target_info, selection)
    elif out_dir is not None or out_name is not None:
        template = _resolve_setup_tokens(
            "$show$ - $ep$ (premux)" if out_name is None else out_name,
            show_name=show_name,
            episode=episode,
        )
        resolved_outfile = resolve_output_template(
            template,
            composed_media(target_info, selection),
            Path("premux") if out_dir is None else out_dir,
        )
    else:
        resolved_outfile = resolve_setup_output(target_info, selection)

    if check_output_conflicts:
        if resolved_outfile == target:
            if can_edit_in_place(options, donor, target, target, allow_implicit_in_place=False):
                raise ValueError("output resolves to the input file; omit --out-dir/--out-name or pass -o matching the input to edit in place")
            raise ValueError("output may equal the input only when using fix_tags and/or normalize_track_names without other policies")
        if donor is not None and resolved_outfile == donor:
            raise ValueError("output cannot overwrite the donor file")
        if resolved_outfile.exists() and not overwrite:
            raise FileExistsError(f"output already exists: {resolved_outfile}")

    resolved_title = _resolve_plan_title(
        mode="remux",
        options=options,
        explicit_mkv_title=explicit_mkv_title,
        mkv_title=mkv_title,
        show_name=show_name,
        episode=episode,
    )
    synced_file = target if options.tracks.keep_video else donor
    has_synced_audio = synced_file is not None and any(item.source_file == synced_file for item in selection.audio)
    has_synced_subs = synced_file is not None and any(item.source_file == synced_file for item in selection.subtitles)
    sync_plan = resolve_sync_plan(
        target_info,
        donor_info,
        options.sync,
        keep_video=options.tracks.keep_video,
        apply_to_audio=has_synced_audio,
        apply_to_subs=has_synced_subs,
        treat_enm_as_english=options.treat_enm_as_english,
    )
    if sync_plan is not None and sync_plan.status == "rejected":
        warnings.append(f"Auto-sync rejected: {sync_plan.reason or 'offset did not match a known canonical shift'}")

    manual_ass_sub_sync = (
        sync_plan is not None
        and sync_plan.mode == "manual"
        and sync_plan.applied_sub_ms != 0
        and synced_file is not None
        and any(
            item.source_file == synced_file and item.track.codec_name.casefold() == "ass" and item.source_file.suffix.casefold() in MKV_SUFFIXES
            for item in selection.subtitles
        )
    )
    video_timestamps: ABCTimestamps | None = None
    if manual_ass_sub_sync:
        video_source_info = donor_info if options.tracks.keep_video else target_info
        if video_source_info is not None:
            video_timestamps = _try_load_video_timestamps(video_source_info)

    plan = build_mux_plan(
        mode="remux",
        target=target,
        donor=donor,
        output=resolved_outfile,
        will_overwrite=resolved_outfile.exists() and overwrite,
        mkv_title=resolved_title,
        target_info=target_info,
        donor_info=donor_info,
        selection=selection,
        options=options,
        episode=episode,
        show_name=show_name,
        target_supplemental_info=supplemental_info,
        donor_supplemental_info=donor_supplemental_info,
        sync_plan=sync_plan,
        video_timestamps=video_timestamps,
        warnings=tuple(warnings),
    )
    return plan, target_info, donor_info, selection


def plan_mux(
    target: Path,
    *,
    donor: Path | None = None,
    supplemental_info: str | None = None,
    donor_supplemental_info: str | None = None,
    options: MuxOptions | None = None,
    outfile: Path | None = None,
    out_dir: Path | None = None,
    out_name: str | None = None,
    mkv_title: str | None = None,
    show_name: str | None = None,
    episode: str | None = None,
    overwrite: bool = False,
    allow_implicit_in_place: bool = True,
    explicit_mkv_title: str | None = None,
    check_output_conflicts: bool = True,
    _target_info: ParsedFile | None = None,
    _donor_info: ParsedFile | None = None,
    _selection: Selection | None = None,
    _warn_options: bool = False,
) -> MuxPlan:
    """Validate, probe, and plan one mux operation without writing to disk or mutating Setup."""
    plan, _, _, _ = _prepare_mux_plan(
        target,
        donor=donor,
        supplemental_info=supplemental_info,
        donor_supplemental_info=donor_supplemental_info,
        options=options,
        outfile=outfile,
        out_dir=out_dir,
        out_name=out_name,
        mkv_title=mkv_title,
        show_name=show_name,
        episode=episode,
        overwrite=overwrite,
        allow_implicit_in_place=allow_implicit_in_place,
        explicit_mkv_title=explicit_mkv_title,
        check_output_conflicts=check_output_conflicts,
        _target_info=_target_info,
        _donor_info=_donor_info,
        _selection=_selection,
        _warn_options=_warn_options,
        _emit_tpp_warning=False,
    )
    return plan


@contextmanager
def _ensure_setup_workdir(plan: MuxPlan):
    previous = os.environ.get("vof_setup")
    existing_live = False
    existing_data: dict[str, Any] | None = None
    if previous is not None:
        try:
            parsed = json.loads(previous)
            if isinstance(parsed, dict):
                work_dir = parsed.get("work_dir")
                if isinstance(work_dir, str) and Path(work_dir).is_dir():
                    existing_live = True
                    existing_data = parsed
        except ValueError:
            existing_live = False

    if existing_live and existing_data is not None and previous is not None:
        if plan.mkv_title is not None and existing_data.get("mkv_title_naming") != plan.mkv_title:
            updated = {**existing_data, "mkv_title_naming": plan.mkv_title}
            os.environ["vof_setup"] = json.dumps(updated)
        try:
            yield
        finally:
            os.environ["vof_setup"] = previous
        return

    with tempfile.TemporaryDirectory(prefix="muxtools-styx-work-") as tmp_str:
        try:
            Setup(
                episode=plan.episode or "01",
                show_name=plan.show_name or "Show",
                out_dir=str(plan.output.parent),
                work_dir=tmp_str,
                mkv_title_naming=plan.mkv_title or "",
                clean_work_dirs=False,
            )
            yield
        finally:
            if previous is None:
                os.environ.pop("vof_setup", None)
            else:
                os.environ["vof_setup"] = previous


def execute_mux_plan(
    plan: MuxPlan,
    options: MuxOptions | None = None,
    *,
    overwrite: bool | None = None,
    muxing_application: str | None = None,
) -> Path:
    """Execute a previously built ``MuxPlan``."""
    options = options or MuxOptions()
    if plan.sync is not None and plan.sync.status == "rejected":
        raise SyncRejectedError(plan.sync)
    if plan.mode == "in_place":
        return edit_metadata_in_place(
            plan.target,
            plan.tracks,
            normalize_names=options.transforms.normalize_track_names,
            fix_tags=options.transforms.fix_tags,
            title=plan.mkv_title,
            muxing_application=muxing_application,
        )

    resolved_outfile = plan.output
    allow_overwrite = plan.will_overwrite if overwrite is None else overwrite
    if resolved_outfile.exists() and not allow_overwrite:
        raise FileExistsError(f"output already exists: {resolved_outfile}")
    resolved_outfile.parent.mkdir(parents=True, exist_ok=True)
    mux_outfile = resolved_outfile
    replace_output = False
    if resolved_outfile.exists():
        mux_outfile = resolved_outfile.with_name(f".{resolved_outfile.stem}.muxtools-styx-tmp{resolved_outfile.suffix}")
        if mux_outfile.exists():
            raise FileExistsError(f"temporary output already exists: {mux_outfile}")
        replace_output = True

    try:
        with _ensure_setup_workdir(plan):
            inputs = build_mux_inputs_from_plan(plan, options)
            result = Path(mux(*inputs, outfile=mux_outfile))
        if replace_output:
            return result.replace(resolved_outfile)
        return result
    except BaseException:
        if replace_output:
            mux_outfile.unlink(missing_ok=True)
        raise


def _muxing_application(target_info: ParsedFile | None) -> str | None:
    if target_info is None:
        return None
    container_info = getattr(target_info, "container_info", None)
    container = getattr(container_info, "raw_mkvmerge", None)
    return container.properties.muxing_application if container and container.properties else None


def process_mux(
    target: Path,
    *,
    donor: Path | None = None,
    supplemental_info: str | None = None,
    donor_supplemental_info: str | None = None,
    options: MuxOptions | None = None,
    outfile: Path | None = None,
    overwrite: bool = False,
    allow_implicit_in_place: bool = True,
    explicit_mkv_title: str | None = None,
    _target_info: ParsedFile | None = None,
    _donor_info: ParsedFile | None = None,
    _selection: Selection | None = None,
    _plan: MuxPlan | None = None,
    _warn_options: bool = True,
) -> Path:
    options = options or MuxOptions()
    if _plan is not None:
        plan = _plan
        target_info = _target_info
        if options.transforms.tpp:
            python_warn("TPP is not implemented; the option is currently a no-op.", stacklevel=2)
    else:
        plan, target_info, _, _ = _prepare_mux_plan(
            target,
            donor=donor,
            supplemental_info=supplemental_info,
            donor_supplemental_info=donor_supplemental_info,
            options=options,
            outfile=outfile,
            overwrite=overwrite,
            allow_implicit_in_place=allow_implicit_in_place,
            explicit_mkv_title=explicit_mkv_title,
            check_output_conflicts=True,
            _target_info=_target_info,
            _donor_info=_donor_info,
            _selection=_selection,
            _warn_options=_warn_options,
            _emit_tpp_warning=True,
        )
    muxing_application = _muxing_application(target_info) if plan.mode == "in_place" else None
    return execute_mux_plan(plan, options, overwrite=overwrite, muxing_application=muxing_application)
