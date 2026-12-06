from __future__ import annotations

import hashlib
import subprocess
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from muxtools import (
    GJM_GANDHI_PRESET,
    ABCTimestamps,
    ASSHeader,
    FontFile,
    MKVExtract,
    OutOfBoundsMode,
    PathLike,
    SubFile,
    SubTrack,
    collect_fonts,
    edit_style,
    gandhi_default,
    get_executable,
    get_workdir,
    warn,
)

from .metadata import FixedMetadata
from .plan import AttachmentPlan, TrackPlan
from .selection import SelectedTrack, canonical_languages, is_cc_or_sdh, matches_any_language
from .sync import load_video_timestamps_from_file

_FONT_SUFFIXES = frozenset({".ttf", ".otf", ".ttc", ".otc"})
_MKV_SUFFIXES = frozenset({".mkv", ".webm", ".mka", ".mks"})
_ORIGINAL_FROM_MKV = SubFile.from_mkv


def _replace_unknown_styles(subtitle: SubFile) -> None:
    document = subtitle._read_doc()
    known = {str(style.name) for style in document.styles}
    for line in document.events:
        if line.TYPE == "Dialogue" and str(line.style) not in known:
            line.style = "Default"
    subtitle._update_doc(document)


def _repair_layout_resolution(subtitle: SubFile) -> None:
    document = subtitle._read_doc()
    section: dict[str, Any] = document.sections["Script Info"]
    missing_x = not section.get(ASSHeader.LayoutResX.name)
    missing_y = not section.get(ASSHeader.LayoutResY.name)
    if not missing_x and not missing_y:
        return
    play_x = section.get(ASSHeader.PlayResX.name)
    play_y = section.get(ASSHeader.PlayResY.name)
    if (missing_x and not play_x) or (missing_y and not play_y):
        warn("Cannot repair LayoutRes because PlayRes is missing.", _repair_layout_resolution)
        return
    headers: list[tuple[ASSHeader, int]] = []
    if missing_x:
        assert play_x is not None
        headers.append((ASSHeader.LayoutResX, int(play_x)))
    if missing_y:
        assert play_y is not None
        headers.append((ASSHeader.LayoutResY, int(play_y)))
    subtitle.set_headers(*headers)


def _extract_font_attachments(source: Path) -> list[PathLike]:
    if source.suffix.casefold() not in _MKV_SUFFIXES:
        return []
    source_key = hashlib.sha256(str(source.resolve()).encode()).hexdigest()[:12]
    destination = Path(get_workdir(), "styx-fonts", f"{source.stem}-{source_key}")
    attachments = MKVExtract(source, output=destination).attachments()
    return [attachment.file for attachment in attachments if attachment.file.suffix.casefold() in _FONT_SUFFIXES]


def _disambiguate_extracted_sub(subtitle: SubFile, source: Path, track_index: int) -> None:
    sub_file = getattr(subtitle, "file", None)
    if not isinstance(sub_file, Path) or not sub_file.exists():
        return
    source_key = hashlib.sha256(str(source.resolve()).encode()).hexdigest()[:12]
    unique = sub_file.with_name(f"{source.stem}-{source_key}_{track_index}{sub_file.suffix}")
    if unique != sub_file:
        sub_file.replace(unique)
        subtitle.file = unique


def _will_restyle(item: SelectedTrack, wanted_languages: tuple[Any, ...], *, treat_enm_as_english: bool) -> bool:
    return (
        matches_any_language(item.track, wanted_languages, treat_enm_as_english=treat_enm_as_english)
        and not is_cc_or_sdh(item.track)
        and item.track.codec_name.casefold() == "ass"
    )


def _file_sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _extract_planned_subtitles(planned_subs: list[TrackPlan]) -> dict[tuple[Path, int], SubFile]:
    grouped: dict[Path, list[TrackPlan]] = defaultdict(list)
    for planned in planned_subs:
        grouped[planned.source_file].append(planned)

    extracted: dict[tuple[Path, int], SubFile] = {}
    can_batch = SubFile.from_mkv == _ORIGINAL_FROM_MKV
    for source, group in grouped.items():
        if can_batch and len(group) > 1 and source.is_file() and source.suffix.casefold() in _MKV_SUFFIXES:
            workdir = Path(get_workdir())
            workdir.mkdir(parents=True, exist_ok=True)
            source_key = hashlib.sha256(str(source.resolve()).encode()).hexdigest()[:12]
            targets = [(planned, workdir / f"{source.stem}-{source_key}_{planned.index}.ass") for planned in group]
            command = [
                get_executable("mkvextract"),
                str(source),
                "tracks",
                *(f"{planned.mkvmerge_id}:{out}" for planned, out in targets),
            ]
            proc = subprocess.run(command, capture_output=True, text=True, check=False)
            if proc.returncode not in (0, 1) or any(not out.is_file() for _, out in targets):
                detail = (proc.stderr or proc.stdout).strip()
                raise RuntimeError(f"mkvextract failed extracting ASS tracks from '{source.name}': {detail}")
            for planned, out in targets:
                # mkvextract writes container timestamps into ASS events; keep container_delay=0.
                extracted[(planned.source_file, planned.index)] = SubFile(out, container_delay=0, source=source)
            continue

        for planned in group:
            # mkvextract writes the container timestamps into ASS events; carrying the
            # reported container delay into SubTrack would apply it a second time.
            subtitle = SubFile.from_mkv(planned.source_file, planned.relative_index, preserve_delay=False)
            _disambiguate_extracted_sub(subtitle, planned.source_file, planned.index)
            extracted[(planned.source_file, planned.index)] = subtitle

    return extracted


def _transform_planned_tracks(
    planned_subs: list[TrackPlan],
    kept_attachment_sources: set[Path],
    *,
    fix_tags: bool,
    video_timestamps: ABCTimestamps | None = None,
) -> tuple[list[SubTrack], list[FontFile], set[tuple[Path, int]]]:
    tracks: list[SubTrack] = []
    restyled_subs: list[SubFile] = []
    fonts_by_key: dict[str, FontFile] = {}
    transformed: set[tuple[Path, int]] = set()
    attachment_fonts: dict[Path, list[PathLike]] = {}

    has_restyle = any(planned.will_restyle for planned in planned_subs)
    kept_container_hashes: set[str] = set()
    if has_restyle:
        for kept_source in kept_attachment_sources:
            attachment_fonts[kept_source] = _extract_font_attachments(kept_source)
            for path in attachment_fonts[kept_source]:
                if path is not None and (digest := _file_sha256(Path(path))) is not None:
                    kept_container_hashes.add(digest)

    extracted = _extract_planned_subtitles(planned_subs)
    preset = [*GJM_GANDHI_PRESET, edit_style(gandhi_default, "Sign"), edit_style(gandhi_default, "Subtitle")] if has_restyle else []

    for planned in planned_subs:
        subtitle = extracted[(planned.source_file, planned.index)]
        if planned.will_restyle:
            subtitle.unfuck_cr(
                alt_styles=["overlap", "subtitle-2"],
                dialogue_styles=["main", "default", "narrator", "narration", "subtitle", "bd dx"],
            ).purge_macrons()
            subtitle.restyle(preset, clean_after=False)
            _replace_unknown_styles(subtitle)
            subtitle.clean_styles()
            _repair_layout_resolution(subtitle)
            restyled_subs.append(subtitle)
            if planned.source_file not in attachment_fonts:
                attachment_fonts[planned.source_file] = _extract_font_attachments(planned.source_file)

        if planned.sync_frames:
            if video_timestamps is None:
                raise RuntimeError("cannot shift ASS subtitles without output video timestamps")
            subtitle.shift(planned.sync_frames, timesource=video_timestamps, oob_mode=OutOfBoundsMode.MAX_TO_ZERO)

        if fix_tags:
            track_args: list[str] | None = ["--hearing-impaired-flag", f"0:{'yes' if planned.final_hearing_impaired else 'no'}"]
        elif planned.final_hearing_impaired:
            track_args = ["--hearing-impaired-flag", "0:yes"]
        else:
            track_args = None

        output_track = subtitle.to_track(
            planned.final_title or "",
            planned.final_language,
            planned.final_default,
            planned.final_forced,
            args=track_args,
        )
        if not planned.sync_frames:
            output_track.delay += planned.sync_ms
        tracks.append(output_track)
        transformed.add((planned.source_file, planned.index))

    if restyled_subs:
        all_source_fonts = [path for source_paths in attachment_fonts.values() for path in source_paths]
        for font in collect_fonts(restyled_subs, search_current_dir=False, additional_fonts=all_source_fonts):
            resolved = font.file.resolve()
            digest = _file_sha256(resolved)
            if digest is not None and digest in kept_container_hashes:
                continue
            fonts_by_key[digest or str(resolved)] = font

    return tracks, list(fonts_by_key.values()), transformed


def transform_planned_subtitles(
    tracks: tuple[TrackPlan, ...],
    attachments: tuple[AttachmentPlan, ...],
    *,
    fix_tags: bool,
    video_timestamps: ABCTimestamps | None = None,
) -> tuple[list[SubTrack], list[FontFile], set[tuple[Path, int]]]:
    for track in tracks:
        if track.restyle_skipped_reason is not None:
            warn(f"Restyling is unsupported for {track.codec}; keeping subtitle track {track.relative_index} unchanged.", transform_subtitles)
    planned_subs = [track for track in tracks if track.kind == "subtitle" and (track.will_restyle or bool(track.sync_frames))]
    if not planned_subs:
        return [], [], set()

    resolved_timestamps = video_timestamps
    if any(track.sync_frames for track in planned_subs) and resolved_timestamps is None:
        video_track = next((track for track in tracks if track.kind == "video"), None)
        if video_track is None:
            raise RuntimeError("cannot shift ASS subtitles without a video track in the mux plan")
        resolved_timestamps = load_video_timestamps_from_file(video_track.source_file, video_track.index)

    kept_attachment_sources = {att.source_file for att in attachments if att.keep_container_attachments}
    return _transform_planned_tracks(planned_subs, kept_attachment_sources, fix_tags=fix_tags, video_timestamps=resolved_timestamps)


def transform_subtitles(
    selected: tuple[SelectedTrack, ...],
    languages: tuple[str, ...],
    *,
    title_for: Callable[[SelectedTrack], str],
    target_source: Path,
    donor_delay: int = 0,
    fixed: FixedMetadata | None = None,
    treat_enm_as_english: bool = True,
) -> tuple[list[SubTrack], list[FontFile], set[tuple[Path, int]]]:
    wanted_languages = canonical_languages(languages)
    planned_restyle = {
        (item.source_file, item.track.index) for item in selected if _will_restyle(item, wanted_languages, treat_enm_as_english=treat_enm_as_english)
    }
    kept_attachment_sources = {
        item.source_file
        for item in selected
        if (item.source_file, item.track.index) not in planned_restyle and item.track.codec_name.casefold() in {"ass", "ssa"}
    }

    restyle_tracks: list[TrackPlan] = []
    for item in selected:
        if not matches_any_language(item.track, wanted_languages, treat_enm_as_english=treat_enm_as_english):
            continue
        track = item.track
        if is_cc_or_sdh(track):
            continue
        if track.codec_name.casefold() != "ass":
            warn(f"Restyling is unsupported for {track.codec_name}; keeping subtitle track {track.relative_index} unchanged.", transform_subtitles)
            continue
        language = track.sanitized_lang.to_tag() or "und"
        default = bool(track.is_default)
        forced = bool(track.is_forced)
        hearing_impaired = False
        if fixed is not None:
            language, default, forced, hearing_impaired = fixed[(item.source_file, track.index)]
        restyle_tracks.append(
            TrackPlan(
                source="target" if item.source_file == target_source else "donor",
                source_file=item.source_file,
                kind="subtitle",
                index=track.index,
                mkvmerge_id=track.index,
                relative_index=track.relative_index,
                codec=track.codec_name,
                original_language=track.sanitized_lang.to_tag() or "und",
                final_language=language,
                original_title=track.title,
                final_title=title_for(item),
                original_default=bool(track.is_default),
                final_default=default,
                original_forced=bool(track.is_forced),
                final_forced=forced,
                original_hearing_impaired=False,
                final_hearing_impaired=hearing_impaired,
                sync_ms=donor_delay if item.source_file != target_source else 0,
                will_restyle=True,
            )
        )

    return _transform_planned_tracks(restyle_tracks, kept_attachment_sources, fix_tags=fixed is not None)
