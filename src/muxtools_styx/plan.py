from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from muxtools import ABCTimestamps, ParsedFile, TrackInfo, TrackType
from pydantic import BaseModel, ConfigDict

from .metadata import fixed_metadata
from .naming import _track_channels, normalized_track_title
from .selection import (
    MuxOptions,
    SelectedTrack,
    Selection,
    _is_attached_pic,
    canonical_languages,
    has_hearing_impaired_flag,
    is_cc_or_sdh,
    matches_any_language,
    mkvmerge_track_id,
)
from .sync import SyncPlan, format_sync_plan, ms_to_nearest_frames

TrackKind = Literal["video", "audio", "subtitle"]
TrackSource = Literal["target", "donor"]
MuxMode = Literal["in_place", "remux"]

_MKV_SUFFIXES = frozenset({".mkv", ".webm", ".mka", ".mks"})


class TrackPlan(BaseModel):
    model_config = ConfigDict(frozen=True)

    source: TrackSource
    source_file: Path
    kind: TrackKind
    index: int
    mkvmerge_id: int
    relative_index: int
    codec: str
    channels: str | None = None
    original_language: str
    final_language: str
    original_title: str | None = None
    final_title: str | None = None
    original_default: bool
    final_default: bool
    original_forced: bool
    final_forced: bool
    original_hearing_impaired: bool
    final_hearing_impaired: bool
    sync_ms: int = 0
    sync_frames: int | None = None
    will_restyle: bool = False
    restyle_skipped_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class AttachmentPlan(BaseModel):
    model_config = ConfigDict(frozen=True)

    source: TrackSource
    source_file: Path
    keep_container_attachments: bool
    container_attachment_count: int

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class MuxPlan(BaseModel):
    model_config = ConfigDict(frozen=True)

    mode: MuxMode
    target: Path
    donor: Path | None = None
    output: Path
    will_overwrite: bool
    mkv_title: str | None = None
    chapter_source: Path
    episode: str | None = None
    show_name: str | None = None
    tracks: tuple[TrackPlan, ...] = ()
    dropped_tracks: tuple[TrackPlan, ...] = ()
    attachments: tuple[AttachmentPlan, ...] = ()
    sync: SyncPlan | None = None
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


def _track_kind(track_type: TrackType) -> TrackKind:
    if track_type == TrackType.VIDEO:
        return "video"
    if track_type == TrackType.AUDIO:
        return "audio"
    return "subtitle"


def _source_label(source_file: Path, target: Path) -> TrackSource:
    return "target" if source_file == target else "donor"


def _safe_channels(track: TrackInfo) -> str | None:
    if track.type != TrackType.AUDIO:
        return None
    if getattr(track, "raw_ffprobe", None) is None:
        return None
    return _track_channels(track)


def _attachment_count(parsed: ParsedFile | None) -> int:
    raw_mkvmerge = getattr(parsed, "raw_mkvmerge", None)
    attachments = getattr(raw_mkvmerge, "attachments", None)
    return len(attachments) if attachments else 0


def _all_media_tracks(parsed: ParsedFile | None, source_file: Path, supplemental_info: str | None) -> list[SelectedTrack]:
    find_tracks = getattr(parsed, "find_tracks", None)
    if not callable(find_tracks):
        return []
    result: list[SelectedTrack] = []
    for kind in (TrackType.VIDEO, TrackType.AUDIO, TrackType.SUB):
        for track in find_tracks(type=kind):
            if kind == TrackType.VIDEO and _is_attached_pic(track):
                continue
            result.append(SelectedTrack(track, source_file, supplemental_info))
    return result


def build_mux_plan(
    *,
    mode: MuxMode,
    target: Path,
    donor: Path | None,
    output: Path,
    will_overwrite: bool,
    mkv_title: str | None,
    target_info: ParsedFile | None,
    donor_info: ParsedFile | None,
    selection: Selection,
    options: MuxOptions,
    episode: str | None = None,
    show_name: str | None = None,
    target_supplemental_info: str | None = None,
    donor_supplemental_info: str | None = None,
    sync_plan: SyncPlan | None = None,
    video_timestamps: ABCTimestamps | None = None,
    warnings: tuple[str, ...] = (),
) -> MuxPlan:
    all_selected = (*selection.video, *selection.audio, *selection.subtitles)
    fixed = (
        fixed_metadata((*selection.audio, *selection.subtitles), treat_enm_as_english=options.treat_enm_as_english)
        if options.transforms.fix_tags
        else {}
    )
    wanted_restyle = canonical_languages(options.transforms.restyle_languages) if options.transforms.restyle_subs else ()
    collected_warnings = list(warnings)
    effective_sync = sync_plan
    if effective_sync is None and mode == "remux" and donor is not None and (options.sync.audio_sync != 0 or options.sync.sub_sync != 0):
        effective_sync = SyncPlan(
            mode="manual",
            status="manual",
            synced_source="target" if options.tracks.keep_video else "donor",
            applied_audio_ms=options.sync.audio_sync,
            applied_sub_ms=options.sync.sub_sync,
        )

    kept_plans: list[TrackPlan] = []
    restyle_keys: set[tuple[Path, int]] = set()
    kept_keys: set[tuple[Path, int]] = set()

    for item in all_selected:
        track = item.track
        key = (item.source_file, track.index)
        kept_keys.add(key)
        kind = _track_kind(track.type)
        source = _source_label(item.source_file, target)
        orig_lang = track.sanitized_lang.to_tag() or "und"
        orig_title = track.title
        orig_default = bool(track.is_default)
        orig_forced = bool(track.is_forced)
        orig_hi = has_hearing_impaired_flag(track)

        if options.transforms.fix_tags and key in fixed:
            final_lang, final_default, final_forced, final_hi = fixed[key]
        else:
            final_lang, final_default, final_forced, final_hi = orig_lang, orig_default, orig_forced, orig_hi

        if options.transforms.normalize_track_names and track.type in (TrackType.AUDIO, TrackType.SUB):
            final_title: str | None = normalized_track_title(item, treat_enm_as_english=options.treat_enm_as_english)
        else:
            final_title = orig_title

        sync_ms = 0
        sync_frames: int | None = None
        if mode == "remux" and effective_sync is not None and source == effective_sync.synced_source:
            if track.type == TrackType.AUDIO:
                sync_ms = effective_sync.applied_audio_ms
            elif track.type == TrackType.SUB:
                sync_ms = effective_sync.applied_sub_ms
                if sync_ms != 0 and track.codec_name.casefold() == "ass" and item.source_file.suffix.casefold() in _MKV_SUFFIXES:
                    if effective_sync.applied_frames is not None and effective_sync.applied_frames != 0:
                        sync_frames = effective_sync.applied_frames
                    elif video_timestamps is not None:
                        sync_frames = ms_to_nearest_frames(video_timestamps, float(sync_ms))

        will_restyle = False
        restyle_skipped_reason: str | None = None
        if (
            mode == "remux"
            and options.transforms.restyle_subs
            and track.type == TrackType.SUB
            and matches_any_language(track, wanted_restyle, treat_enm_as_english=options.treat_enm_as_english)
            and not is_cc_or_sdh(track)
        ):
            if track.codec_name.casefold() == "ass":
                will_restyle = True
                restyle_keys.add(key)
            else:
                restyle_skipped_reason = f"unsupported codec ({track.codec_name})"
                collected_warnings.append(
                    f"Restyling is unsupported for {track.codec_name}; keeping subtitle track {track.relative_index} unchanged."
                )

        kept_plans.append(
            TrackPlan(
                source=source,
                source_file=item.source_file,
                kind=kind,
                index=track.index,
                mkvmerge_id=mkvmerge_track_id(track),
                relative_index=track.relative_index,
                codec=track.codec_name,
                channels=_safe_channels(track),
                original_language=orig_lang,
                final_language=final_lang,
                original_title=orig_title,
                final_title=final_title,
                original_default=orig_default,
                final_default=final_default,
                original_forced=orig_forced,
                final_forced=final_forced,
                original_hearing_impaired=orig_hi,
                final_hearing_impaired=final_hi,
                sync_ms=sync_ms,
                sync_frames=sync_frames,
                will_restyle=will_restyle,
                restyle_skipped_reason=restyle_skipped_reason,
            )
        )

    dropped_plans: list[TrackPlan] = []
    source_entries: list[tuple[TrackSource, Path, ParsedFile | None, str | None]] = [
        ("target", target, target_info, target_supplemental_info),
    ]
    if donor is not None:
        source_entries.append(("donor", donor, donor_info, donor_supplemental_info))

    for source, source_file, parsed, supplemental in source_entries:
        for item in _all_media_tracks(parsed, source_file, supplemental):
            track = item.track
            if (source_file, track.index) in kept_keys:
                continue
            lang = track.sanitized_lang.to_tag() or "und"
            hi = has_hearing_impaired_flag(track)
            dropped_plans.append(
                TrackPlan(
                    source=source,
                    source_file=source_file,
                    kind=_track_kind(track.type),
                    index=track.index,
                    mkvmerge_id=mkvmerge_track_id(track),
                    relative_index=track.relative_index,
                    codec=track.codec_name,
                    channels=_safe_channels(track),
                    original_language=lang,
                    final_language=lang,
                    original_title=track.title,
                    final_title=track.title,
                    original_default=bool(track.is_default),
                    final_default=bool(track.is_default),
                    original_forced=bool(track.is_forced),
                    final_forced=bool(track.is_forced),
                    original_hearing_impaired=hi,
                    final_hearing_impaired=hi,
                )
            )

    attachments: list[AttachmentPlan] = []
    for source, source_file, parsed, _ in source_entries:
        if mode == "in_place":
            keep = source == "target"
        else:
            passthrough = [
                item for item in all_selected if item.source_file == source_file and (item.source_file, item.track.index) not in restyle_keys
            ]
            keep = any(item.track.type == TrackType.SUB and item.track.codec_name.casefold() in {"ass", "ssa"} for item in passthrough)
        attachments.append(
            AttachmentPlan(
                source=source,
                source_file=source_file,
                keep_container_attachments=keep,
                container_attachment_count=_attachment_count(parsed),
            )
        )

    deduped_warnings = tuple(dict.fromkeys(collected_warnings))
    return MuxPlan(
        mode=mode,
        target=target,
        donor=donor,
        output=output,
        will_overwrite=will_overwrite,
        mkv_title=mkv_title,
        chapter_source=selection.chapter_source,
        episode=episode,
        show_name=show_name,
        tracks=tuple(kept_plans),
        dropped_tracks=tuple(dropped_plans),
        attachments=tuple(attachments),
        sync=effective_sync,
        warnings=deduped_warnings,
    )


def format_mux_plan(plan: MuxPlan) -> str:
    lines = [
        f"Mode: {plan.mode}",
        f"Target: {plan.target}",
    ]
    if plan.donor is not None:
        lines.append(f"Donor: {plan.donor}")
    overwrite = " (overwrite)" if plan.will_overwrite else ""
    lines.append(f"Output: {plan.output}{overwrite}")
    if plan.mkv_title is not None:
        lines.append(f"Title: {plan.mkv_title}")
    if plan.sync is not None:
        lines.extend(format_sync_plan(plan.sync))
    lines.append(f"Tracks ({len(plan.tracks)} kept, {len(plan.dropped_tracks)} dropped):")
    for idx, track in enumerate(plan.tracks):
        lang = track.final_language if track.original_language == track.final_language else f"{track.original_language}->{track.final_language}"
        title = ""
        if track.final_title or track.original_title:
            if track.original_title == track.final_title:
                title = f" '{track.final_title}'"
            else:
                title = f" '{track.original_title or ''}'->'{track.final_title or ''}'"
        extras: list[str] = []
        if track.final_default:
            extras.append("default")
        if track.final_forced:
            extras.append("forced")
        if track.final_hearing_impaired:
            extras.append("hi")
        if track.sync_frames:
            extras.append(f"shift={track.sync_frames:+d}f")
        elif track.sync_ms:
            extras.append(f"sync={track.sync_ms:+d}ms")
        if track.will_restyle:
            extras.append("restyle")
        suffix = f" [{', '.join(extras)}]" if extras else ""
        lines.append(f"  {idx}: [{track.source}] {track.kind} {track.codec} ({lang}){title}{suffix}")
    if plan.warnings:
        lines.append("Warnings:")
        lines.extend(f"  - {warning}" for warning in plan.warnings)
    return "\n".join(lines)


__all__ = [
    "AttachmentPlan",
    "MuxMode",
    "MuxPlan",
    "SyncPlan",
    "TrackKind",
    "TrackPlan",
    "TrackSource",
    "build_mux_plan",
    "format_mux_plan",
]
