from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from muxtools import MKVPropEdit, TrackType, get_setup_attr

if TYPE_CHECKING:
    from .plan import TrackPlan

from .selection import (
    SelectedTrack,
    canonical_language,
    is_cc_or_sdh,
    is_dubtitle,
    is_signs_or_forced,
    languages_equivalent,
)


class FixedTrackMetadata(NamedTuple):
    language: str
    default: bool
    forced: bool
    hearing_impaired: bool = False


FixedMetadata = dict[tuple[Path, int], FixedTrackMetadata]


def fixed_metadata(tracks: tuple[SelectedTrack, ...]) -> FixedMetadata:
    result: FixedMetadata = {}
    default_audio_seen: list[str] = []
    default_sub_seen: list[str] = []
    for selected in tracks:
        track = selected.track
        language = canonical_language(track)
        if track.type == TrackType.AUDIO:
            # Default flags are per emitted MKV language tag, so enm stays distinct from en.
            default = not any(languages_equivalent(language, seen, treat_enm_as_english=False) for seen in default_audio_seen)
            if default:
                default_audio_seen.append(language)
            forced = False
            hearing_impaired = False
        elif track.type == TrackType.SUB:
            forced = is_signs_or_forced(track)
            hearing_impaired = is_cc_or_sdh(track)
            default = (
                not forced
                and not hearing_impaired
                and not is_dubtitle(track)
                and not any(languages_equivalent(language, seen, treat_enm_as_english=False) for seen in default_sub_seen)
            )
            if default:
                default_sub_seen.append(language)
        else:
            continue
        result[(selected.source_file, track.index)] = FixedTrackMetadata(language, default, forced, hearing_impaired)
    return result


def planned_metadata_arguments(
    tracks: Sequence[TrackPlan],
    *,
    normalize_names: bool,
    fix_tags: bool,
) -> list[str]:
    args: list[str] = ["--no-track-tags"] if fix_tags else []
    for track in tracks:
        if track.kind not in ("audio", "subtitle"):
            continue
        index = track.mkvmerge_id
        if normalize_names and track.final_title is not None:
            args.extend(("--track-name", f"{index}:{track.final_title}"))
        if not fix_tags:
            continue
        args.extend(("--language", f"{index}:{track.final_language}"))
        args.extend(("--default-track-flag", f"{index}:{'yes' if track.final_default else 'no'}"))
        args.extend(("--forced-display-flag", f"{index}:{'yes' if track.final_forced else 'no'}"))
        if track.kind == "subtitle":
            args.extend(("--hearing-impaired-flag", f"{index}:{'yes' if track.final_hearing_impaired else 'no'}"))
    return args


def edit_metadata_in_place(
    target: Path,
    tracks: Sequence[TrackPlan],
    *,
    normalize_names: bool,
    fix_tags: bool,
    title: str | None = None,
    muxing_application: str | None = None,
) -> Path:
    editor = MKVPropEdit(target, tags={}) if fix_tags else MKVPropEdit(target)
    if get_setup_attr("skip_mux_branding", False):
        muxing_application = None
    elif muxing_application:
        from muxtools import __version__

        if " + muxtools v" not in muxing_application:
            muxing_application += f" + muxtools v{__version__}"
    effective_title = title or None
    if effective_title is not None or muxing_application:
        editor.info(title=effective_title, muxing_application=muxing_application)

    kind_order = {"video": 0, "audio": 1, "subtitle": 2}
    tags: dict[str, str] | None = {} if fix_tags else None
    for planned in sorted(tracks, key=lambda item: (kind_order.get(item.kind, 3), item.relative_index)):
        name = planned.final_title if normalize_names else None
        language = planned.final_language if fix_tags else None
        default = planned.final_default if fix_tags else None
        forced = planned.final_forced if fix_tags else None
        if planned.kind == "video":
            if fix_tags:
                editor.video_track(tags={})
        elif planned.kind == "audio":
            editor.audio_track(name=name, language=language, default=default, forced=forced, tags=tags)
        elif planned.kind == "subtitle":
            if fix_tags:
                editor.sub_track(
                    name=name,
                    language=language,
                    default=default,
                    forced=forced,
                    tags=tags,
                    flag_hearing_impaired=planned.final_hearing_impaired,
                )
            else:
                editor.sub_track(name=name, language=language, default=default, forced=forced, tags=tags)

    result, _ = editor.run()
    if fix_tags:
        # Run after track-tag deletions because mkvpropedit executes CLI actions in order.
        result, _ = MKVPropEdit(result, track_statistics=True).run()
    return result
