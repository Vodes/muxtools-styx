from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from muxtools import ParsedFile, TrackInfo, TrackType, get_executable
from pydantic import BaseModel, ConfigDict

from .selection import (
    SyncOptions,
    _is_attached_pic,
    canonical_language,
    canonical_languages,
    is_audio_companion_subtitle,
    matches_any_language,
    mkvmerge_track_id,
)
from .sync import (
    SyncPlan,
    SyncRejectedError,
    SyncSource,
    resolve_sync_plan,
)

_BITMAP_SUB_CODECS = frozenset({"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"})
_ASS_SUB_CODECS = frozenset({"ass", "ssa"})


class SyncPreviewResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    output: Path
    target: Path
    donor: Path
    synced_source: SyncSource
    start_seconds: float
    duration_seconds: float
    video_source: SyncSource
    video_track_index: int
    audio_source: SyncSource
    audio_track_index: int
    audio_language: str
    audio_sync_ms: int
    subtitle_source: SyncSource | None = None
    subtitle_track_index: int | None = None
    subtitle_language: str | None = None
    sub_sync_ms: int = 0
    burned_subtitles: bool = False
    sync: SyncPlan | None = None

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


def _format_mkvmerge_time(seconds: float) -> str:
    total_ms = max(0, round(seconds * 1000.0))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{millis:03d}"


def _container_duration_seconds(parsed: ParsedFile) -> float | None:
    raw = getattr(parsed.container_info, "raw_ffprobe", None)
    duration = getattr(raw, "duration", None)
    if duration is None:
        return None
    try:
        value = float(duration)
        return value if value > 0.0 else None
    except (TypeError, ValueError):
        return None


def _resolve_preview_window(
    reference_info: ParsedFile,
    start_seconds: float | None,
    duration_seconds: float,
) -> tuple[float, float]:
    if duration_seconds <= 0.0 or duration_seconds > 120.0:
        raise ValueError("duration_seconds must be between 0 and 120 seconds")
    total_duration = _container_duration_seconds(reference_info)
    if start_seconds is None:
        if total_duration is None or total_duration >= 180.0:
            resolved_start = 120.0
        elif total_duration > duration_seconds + 5.0:
            resolved_start = min(30.0, total_duration * 0.25)
        else:
            resolved_start = 0.0
    else:
        if start_seconds < 0.0:
            raise ValueError("start_seconds must be non-negative")
        resolved_start = start_seconds
        if total_duration is not None and resolved_start >= total_duration:
            resolved_start = max(0.0, total_duration - duration_seconds)
    effective_duration = duration_seconds
    if total_duration is not None:
        effective_duration = min(duration_seconds, max(1.0, total_duration - resolved_start))
    return round(resolved_start, 3), round(effective_duration, 3)


def _pick_preview_audio(
    synced_info: ParsedFile,
    *,
    audio_track: int | None,
    audio_language: str | None,
    preferred_index: int | None,
    treat_enm_as_english: bool,
) -> TrackInfo:
    audio_tracks = list(synced_info.find_tracks(type=TrackType.AUDIO))
    if not audio_tracks:
        raise ValueError(f"synced source has no audio track: {synced_info.source}")
    if audio_track is not None:
        for track in audio_tracks:
            if track.relative_index == audio_track:
                return track
        raise ValueError(f"audio track {audio_track} does not exist in {synced_info.source.name}")
    if audio_language is not None:
        wanted = canonical_languages((audio_language,))
        for track in audio_tracks:
            if matches_any_language(track, wanted, treat_enm_as_english=treat_enm_as_english):
                return track
        raise ValueError(f"no audio track matching language '{audio_language}' in {synced_info.source.name}")
    if preferred_index is not None:
        for track in audio_tracks:
            if track.index == preferred_index:
                return track
    return audio_tracks[0]


def _pick_preview_subtitle(
    synced_info: ParsedFile,
    *,
    sub_track: int | None,
    sub_language: str | None,
    treat_enm_as_english: bool,
) -> TrackInfo | None:
    sub_tracks = list(synced_info.find_tracks(type=TrackType.SUB))
    if not sub_tracks:
        if sub_track is not None or sub_language is not None:
            raise ValueError(f"synced source has no subtitle track: {synced_info.source}")
        return None
    if sub_track is not None:
        for track in sub_tracks:
            if track.relative_index == sub_track:
                return track
        raise ValueError(f"subtitle track {sub_track} does not exist in {synced_info.source.name}")
    if sub_language is not None:
        wanted = canonical_languages((sub_language,))
        matching = [track for track in sub_tracks if matches_any_language(track, wanted, treat_enm_as_english=treat_enm_as_english)]
        if not matching:
            raise ValueError(f"no subtitle track matching language '{sub_language}' in {synced_info.source.name}")
        for track in matching:
            if not is_audio_companion_subtitle(track):
                return track
        return matching[0]
    for track in sub_tracks:
        if not is_audio_companion_subtitle(track):
            return track
    return sub_tracks[0]


def render_sync_preview(
    target: Path,
    *,
    donor: Path,
    output: Path,
    sync: SyncOptions | None = None,
    start_seconds: float | None = None,
    duration_seconds: float = 20.0,
    use_measured: bool = False,
    keep_video: bool = False,
    audio_track: int | None = None,
    audio_language: str | None = None,
    burn_subs: bool = True,
    sub_track: int | None = None,
    sub_language: str | None = None,
    height: int = 720,
    overwrite: bool = False,
    treat_enm_as_english: bool = True,
) -> SyncPreviewResult:
    """Render a short browser-playable MP4 preview using mkvmerge's exact --sync semantics."""
    sync_options = sync or SyncOptions()
    if use_measured and not sync_options.auto_sync:
        raise ValueError("use_measured requires auto_sync")
    if height < 144 or height > 2160:
        raise ValueError("height must be between 144 and 2160")

    target_path = target.expanduser().resolve()
    donor_path = donor.expanduser().resolve()
    output_path = output.expanduser().resolve()
    if not target_path.is_file():
        raise FileNotFoundError(f"target file does not exist: {target_path}")
    if not donor_path.is_file():
        raise FileNotFoundError(f"donor file does not exist: {donor_path}")
    if target_path == donor_path:
        raise ValueError("donor file cannot be the same as target file")
    if output_path.exists() and not overwrite:
        raise FileExistsError(f"output already exists: {output_path}")

    target_info = ParsedFile.from_file(target_path, render_sync_preview)
    donor_info = ParsedFile.from_file(donor_path, render_sync_preview)

    video_source: SyncSource = "donor" if keep_video else "target"
    synced_source: SyncSource = "target" if keep_video else "donor"
    reference_info = donor_info if keep_video else target_info
    synced_info = target_info if keep_video else donor_info

    video_tracks = [track for track in reference_info.find_tracks(type=TrackType.VIDEO) if not _is_attached_pic(track)]
    if not video_tracks:
        raise ValueError(f"video source has no video track: {reference_info.source}")
    video_track = video_tracks[0]

    sync_plan = resolve_sync_plan(
        target_info,
        donor_info,
        sync_options,
        keep_video=keep_video,
        apply_to_audio=True,
        apply_to_subs=True,
        treat_enm_as_english=treat_enm_as_english,
    )
    preferred_audio_idx = sync_plan.synced_audio_index if sync_plan is not None else None
    effective_audio_sync = 0
    effective_sub_sync = 0
    if sync_plan is not None:
        if sync_plan.status in {"matched", "manual"}:
            effective_audio_sync = sync_plan.applied_audio_ms
            effective_sub_sync = sync_plan.applied_sub_ms
        elif sync_plan.status == "rejected":
            if use_measured and sync_plan.measured_ms is not None:
                measured_int = round(sync_plan.measured_ms)
                effective_audio_sync = measured_int
                effective_sub_sync = measured_int
            else:
                raise SyncRejectedError(sync_plan)

    chosen_audio = _pick_preview_audio(
        synced_info,
        audio_track=audio_track,
        audio_language=audio_language,
        preferred_index=preferred_audio_idx,
        treat_enm_as_english=treat_enm_as_english,
    )
    chosen_sub = (
        _pick_preview_subtitle(
            synced_info,
            sub_track=sub_track,
            sub_language=sub_language,
            treat_enm_as_english=treat_enm_as_english,
        )
        if burn_subs
        else None
    )

    resolved_start, resolved_duration = _resolve_preview_window(reference_info, start_seconds, duration_seconds)
    end_seconds = resolved_start + resolved_duration

    mkvmerge = get_executable("mkvmerge")
    ffmpeg = get_executable("ffmpeg")
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="muxtools-styx-preview-") as tmp_str:
        tmp_dir = Path(tmp_str)
        clip_mkv = tmp_dir / "clip.mkv"

        ref_vid_id = mkvmerge_track_id(video_track)
        sync_aud_id = mkvmerge_track_id(chosen_audio)
        mkv_cmd: list[str] = [
            mkvmerge,
            "-o",
            str(clip_mkv),
            "--split",
            f"parts:{_format_mkvmerge_time(resolved_start)}-{_format_mkvmerge_time(end_seconds)}",
            "--no-chapters",
            "--no-global-tags",
            "--video-tracks",
            str(ref_vid_id),
            "--no-audio",
            "--no-subtitles",
            "--no-attachments",
            str(reference_info.source),
            "--no-video",
            "--audio-tracks",
            str(sync_aud_id),
        ]
        if effective_audio_sync != 0:
            mkv_cmd.extend(("--sync", f"{sync_aud_id}:{effective_audio_sync}"))
        if chosen_sub is not None:
            sync_sub_id = mkvmerge_track_id(chosen_sub)
            mkv_cmd.extend(("--subtitle-tracks", str(sync_sub_id)))
            if effective_sub_sync != 0:
                mkv_cmd.extend(("--sync", f"{sync_sub_id}:{effective_sub_sync}"))
            if chosen_sub.codec_name.casefold() not in _ASS_SUB_CODECS:
                mkv_cmd.append("--no-attachments")
        else:
            mkv_cmd.extend(("--no-subtitles", "--no-attachments"))
        mkv_cmd.extend(("--no-chapters", "--no-global-tags", str(synced_info.source)))

        mkv_proc = subprocess.run(mkv_cmd, capture_output=True, text=True, check=False)
        # mkvmerge returns 1 for non-fatal warnings (such as trimmed negative timestamps) and 2 for errors.
        if mkv_proc.returncode not in (0, 1) or not clip_mkv.is_file():
            detail = (mkv_proc.stderr or mkv_proc.stdout).strip()
            raise RuntimeError(f"mkvmerge failed creating sync preview clip (exit {mkv_proc.returncode}): {detail}")

        clip_info = ParsedFile.from_file(clip_mkv, render_sync_preview, allow_mkvmerge_warning=False)
        if not clip_info.find_tracks(type=TrackType.AUDIO):
            raise ValueError("preview window contains no audio after applying sync offset; try a later start time")
        has_clip_subs = chosen_sub is not None and bool(clip_info.find_tracks(type=TrackType.SUB))

        tmp_mp4 = tmp_dir / "preview.mp4"
        ff_cmd: list[str] = [ffmpeg, "-y", "-v", "error", "-i", "clip.mkv"]
        burned = False
        if chosen_sub is not None and has_clip_subs:
            codec = chosen_sub.codec_name.casefold()
            if codec in _BITMAP_SUB_CODECS:
                ff_cmd.extend(
                    (
                        "-filter_complex",
                        f"[0:v:0]scale=-2:{height}[v];[0:s:0]scale=-2:{height}[s];[v][s]overlay=eof_action=pass,format=yuv420p[out]",
                        "-map",
                        "[out]",
                        "-map",
                        "0:a:0",
                    )
                )
            else:
                ff_cmd.extend(
                    (
                        "-vf",
                        f"scale=-2:{height},subtitles=clip.mkv:si=0,format=yuv420p",
                        "-map",
                        "0:v:0",
                        "-map",
                        "0:a:0",
                    )
                )
            burned = True
        else:
            ff_cmd.extend(("-vf", f"scale=-2:{height},format=yuv420p", "-map", "0:v:0", "-map", "0:a:0"))

        ff_cmd.extend(
            (
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-crf",
                "26",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-ac",
                "2",
                "-movflags",
                "+faststart",
                str(tmp_mp4),
            )
        )
        ff_proc = subprocess.run(ff_cmd, cwd=tmp_dir, capture_output=True, text=True, check=False)
        if ff_proc.returncode != 0 or not tmp_mp4.is_file():
            detail = (ff_proc.stderr or ff_proc.stdout).strip()
            raise RuntimeError(f"ffmpeg failed rendering sync preview (exit {ff_proc.returncode}): {detail}")

        shutil.copyfile(tmp_mp4, output_path)

    return SyncPreviewResult(
        output=output_path,
        target=target_path,
        donor=donor_path,
        synced_source=synced_source,
        start_seconds=resolved_start,
        duration_seconds=resolved_duration,
        video_source=video_source,
        video_track_index=video_track.index,
        audio_source=synced_source,
        audio_track_index=chosen_audio.index,
        audio_language=canonical_language(chosen_audio),
        audio_sync_ms=effective_audio_sync,
        subtitle_source=synced_source if burned and chosen_sub is not None else None,
        subtitle_track_index=chosen_sub.index if burned and chosen_sub is not None else None,
        subtitle_language=canonical_language(chosen_sub) if burned and chosen_sub is not None else None,
        sub_sync_ms=effective_sub_sync if burned and chosen_sub is not None else 0,
        burned_subtitles=burned,
        sync=sync_plan,
    )


__all__ = ["SyncPreviewResult", "render_sync_preview"]
