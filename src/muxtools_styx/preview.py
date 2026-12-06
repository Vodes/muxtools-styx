from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from muxtools import ABCTimestamps, ParsedFile, Setup, TrackType, get_executable
from pydantic import BaseModel, ConfigDict

from .plan import MuxPlan, TrackPlan
from .selection import MKV_SUFFIXES, MuxOptions
from .subtitles import transform_planned_subtitles
from .sync import SyncPlan, SyncRejectedError, load_video_timestamps, ms_to_nearest_frames

_BITMAP_SUB_CODECS = frozenset({"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"})
_ASS_SUB_CODECS = frozenset({"ass", "ssa"})


class MuxPreviewResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    output: Path
    target: Path
    donor: Path | None = None
    start_seconds: float
    duration_seconds: float
    video: TrackPlan
    audio: TrackPlan
    audio_sync_ms: int = 0
    subtitle: TrackPlan | None = None
    sub_sync_ms: int = 0
    sub_sync_frames: int | None = None
    burned_subtitles: bool = False
    restyled_subtitles: bool = False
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
    video_source_info: ParsedFile,
    start_seconds: float | None,
    duration_seconds: float,
) -> tuple[float, float]:
    if duration_seconds <= 0.0 or duration_seconds > 120.0:
        raise ValueError("duration_seconds must be between 0 and 120 seconds")
    total_duration = _container_duration_seconds(video_source_info)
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


def _pick_planned_audio(plan: MuxPlan, audio_index: int | None) -> TrackPlan:
    audio_tracks = [track for track in plan.tracks if track.kind == "audio"]
    if not audio_tracks:
        raise ValueError("mux plan contains no audio track to preview")
    if audio_index is not None:
        if audio_index < 0 or audio_index >= len(audio_tracks):
            raise ValueError(f"audio_index {audio_index} is out of range (plan has {len(audio_tracks)} audio track(s))")
        return audio_tracks[audio_index]
    if plan.sync is not None:
        for track in audio_tracks:
            if track.source == plan.sync.synced_source:
                return track
    return audio_tracks[0]


def _pick_planned_subtitle(plan: MuxPlan, sub_index: int | None, *, burn_subs: bool) -> TrackPlan | None:
    if not burn_subs:
        return None
    sub_tracks = [track for track in plan.tracks if track.kind == "subtitle"]
    if not sub_tracks:
        if sub_index is not None:
            raise ValueError("mux plan contains no subtitle track to preview")
        return None
    if sub_index is not None:
        if sub_index < 0 or sub_index >= len(sub_tracks):
            raise ValueError(f"sub_index {sub_index} is out of range (plan has {len(sub_tracks)} subtitle track(s))")
        return sub_tracks[sub_index]
    if plan.sync is not None:
        synced_subs = [track for track in sub_tracks if track.source == plan.sync.synced_source]
        for track in synced_subs:
            if not track.final_forced:
                return track
        if synced_subs:
            return synced_subs[0]
    for track in sub_tracks:
        if not track.final_forced:
            return track
    return sub_tracks[0]


@contextmanager
def _isolated_setup_workdir(work_dir: Path):
    """Run muxtools workdir-using helpers without mutating caller Setup or creating CWD _workdir."""
    previous = os.environ.get("vof_setup")
    try:
        Setup(
            episode="preview",
            show_name="preview",
            out_dir=str(work_dir),
            work_dir=str(work_dir),
            clean_work_dirs=False,
        )
        yield
    finally:
        if previous is None:
            os.environ.pop("vof_setup", None)
        else:
            os.environ["vof_setup"] = previous


def _resolve_track_sync(
    track: TrackPlan,
    plan: MuxPlan,
    override: int | None,
    *,
    use_measured: bool,
) -> int:
    if override is not None:
        return override
    if plan.sync is not None and plan.sync.status == "rejected":
        if track.source != plan.sync.synced_source:
            return track.sync_ms
        if use_measured and plan.sync.measured_ms is not None:
            return round(plan.sync.measured_ms)
        raise SyncRejectedError(plan.sync)
    return track.sync_ms


def render_mux_preview(
    plan: MuxPlan,
    options: MuxOptions | None = None,
    *,
    output: Path,
    start_seconds: float | None = None,
    duration_seconds: float = 20.0,
    audio_index: int | None = None,
    sub_index: int | None = None,
    burn_subs: bool = True,
    audio_sync_override: int | None = None,
    sub_sync_override: int | None = None,
    use_measured: bool = False,
    height: int = 720,
    overwrite: bool = False,
) -> MuxPreviewResult:
    """Render a short browser-playable MP4 preview directly from a planned ``MuxPlan``."""
    mux_options = options or MuxOptions()
    if height < 144 or height > 2160:
        raise ValueError("height must be between 144 and 2160")

    output_path = output.expanduser().resolve()
    if output_path == plan.target.expanduser().resolve():
        raise ValueError("preview output cannot overwrite the target file")
    if plan.donor is not None and output_path == plan.donor.expanduser().resolve():
        raise ValueError("preview output cannot overwrite the donor file")
    if output_path.exists() and not overwrite:
        raise FileExistsError(f"output already exists: {output_path}")

    video_tracks = [track for track in plan.tracks if track.kind == "video"]
    if not video_tracks:
        raise ValueError("mux plan contains no video track to preview")
    chosen_video = video_tracks[0]
    chosen_audio = _pick_planned_audio(plan, audio_index)
    chosen_sub = _pick_planned_subtitle(plan, sub_index, burn_subs=burn_subs)

    if plan.sync is not None and plan.sync.status == "rejected":
        has_override = audio_sync_override is not None or sub_sync_override is not None
        if not has_override and not (use_measured and plan.sync.measured_ms is not None):
            raise SyncRejectedError(plan.sync)

    effective_audio_sync = _resolve_track_sync(chosen_audio, plan, audio_sync_override, use_measured=use_measured)
    effective_sub_sync = _resolve_track_sync(chosen_sub, plan, sub_sync_override, use_measured=use_measured) if chosen_sub is not None else 0

    video_info = ParsedFile.from_file(chosen_video.source_file, render_mux_preview, allow_mkvmerge_warning=False)
    resolved_start, resolved_duration = _resolve_preview_window(video_info, start_seconds, duration_seconds)
    end_seconds = resolved_start + resolved_duration

    preview_video_ts: ABCTimestamps | None = None
    effective_sub_frames: int | None = None
    if chosen_sub is not None and chosen_sub.codec.casefold() == "ass" and chosen_sub.source_file.suffix.casefold() in MKV_SUFFIXES:
        if sub_sync_override is not None:
            if sub_sync_override != 0:
                preview_video_ts = load_video_timestamps(video_info)
                if preview_video_ts is not None:
                    effective_sub_frames = ms_to_nearest_frames(preview_video_ts, float(sub_sync_override))
        elif plan.sync is not None and plan.sync.status == "rejected":
            if effective_sub_sync != 0:
                preview_video_ts = load_video_timestamps(video_info)
                if preview_video_ts is not None:
                    effective_sub_frames = ms_to_nearest_frames(preview_video_ts, float(effective_sub_sync))
        else:
            effective_sub_frames = chosen_sub.sync_frames

    mkvmerge = get_executable("mkvmerge")
    ffmpeg = get_executable("ffmpeg")
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="muxtools-styx-preview-") as tmp_str:
        tmp_dir = Path(tmp_str)
        clip_mkv = tmp_dir / "clip.mkv"

        transformed_sub_file: Path | None = None
        transformed_fonts: list[Path] = []
        restyled = False
        shifted_sub = False
        source_keep_attachments: set[Path] = set()
        if chosen_sub is not None and (chosen_sub.will_restyle or bool(effective_sub_frames)):
            work_dir = tmp_dir / "subs"
            work_dir.mkdir(parents=True, exist_ok=True)
            preview_sub_plan = chosen_sub.model_copy(
                update={
                    "sync_ms": effective_sub_sync,
                    "sync_frames": effective_sub_frames,
                }
            )
            if effective_sub_frames and preview_video_ts is None:
                preview_video_ts = load_video_timestamps(video_info)
            with _isolated_setup_workdir(work_dir):
                # Passing empty attachments makes transform_planned_subtitles collect all required fonts
                # (system/Gandhi + source container fonts) when restyling so the preview MKV stays self-contained.
                sub_tracks, font_files, _ = transform_planned_subtitles(
                    (chosen_video, preview_sub_plan),
                    (),
                    fix_tags=mux_options.transforms.fix_tags,
                    video_timestamps=preview_video_ts,
                )
            if sub_tracks:
                transformed_sub_file = Path(sub_tracks[0].file)
                restyled = chosen_sub.will_restyle
                shifted_sub = bool(effective_sub_frames)
                if restyled:
                    transformed_fonts = [Path(font.file) for font in font_files if Path(font.file).is_file()]
                else:
                    source_keep_attachments.add(chosen_sub.source_file)

        # Group passthrough selections by source file so single-file previews pass the input once.
        source_order: list[Path] = []
        source_video: dict[Path, list[int]] = defaultdict(list)
        source_audio: dict[Path, list[tuple[int, int]]] = defaultdict(list)
        source_sub: dict[Path, list[tuple[int, int, str]]] = defaultdict(list)

        def _register_source(path: Path) -> None:
            if path not in source_order:
                source_order.append(path)

        _register_source(chosen_video.source_file)
        source_video[chosen_video.source_file].append(chosen_video.mkvmerge_id)

        _register_source(chosen_audio.source_file)
        source_audio[chosen_audio.source_file].append((chosen_audio.mkvmerge_id, effective_audio_sync))

        if chosen_sub is not None and transformed_sub_file is None:
            _register_source(chosen_sub.source_file)
            source_sub[chosen_sub.source_file].append((chosen_sub.mkvmerge_id, effective_sub_sync, chosen_sub.codec))
        for attachment_source in source_keep_attachments:
            _register_source(attachment_source)

        mkv_cmd: list[str] = [
            mkvmerge,
            "-o",
            str(clip_mkv),
            "--split",
            f"parts:{_format_mkvmerge_time(resolved_start)}-{_format_mkvmerge_time(end_seconds)}",
        ]

        for source_path in source_order:
            v_ids = source_video.get(source_path, [])
            a_entries = source_audio.get(source_path, [])
            s_entries = source_sub.get(source_path, [])

            if v_ids:
                mkv_cmd.extend(("--video-tracks", ",".join(str(tid) for tid in v_ids)))
            else:
                mkv_cmd.append("--no-video")

            if a_entries:
                mkv_cmd.extend(("--audio-tracks", ",".join(str(tid) for tid, _ in a_entries)))
                for tid, sync_ms in a_entries:
                    if sync_ms != 0:
                        mkv_cmd.extend(("--sync", f"{tid}:{sync_ms}"))
            else:
                mkv_cmd.append("--no-audio")

            keep_source_attachments = source_path in source_keep_attachments
            if s_entries:
                mkv_cmd.extend(("--subtitle-tracks", ",".join(str(tid) for tid, _, _ in s_entries)))
                for tid, sync_ms, codec in s_entries:
                    if sync_ms != 0:
                        mkv_cmd.extend(("--sync", f"{tid}:{sync_ms}"))
                    if codec.casefold() in _ASS_SUB_CODECS:
                        keep_source_attachments = True
            else:
                mkv_cmd.append("--no-subtitles")

            if not keep_source_attachments:
                mkv_cmd.append("--no-attachments")
            mkv_cmd.extend(("--no-chapters", "--no-global-tags", str(source_path)))

        if transformed_sub_file is not None:
            if not shifted_sub and effective_sub_sync != 0:
                mkv_cmd.extend(("--sync", f"0:{effective_sub_sync}"))
            mkv_cmd.append(str(transformed_sub_file))
            for font_path in transformed_fonts:
                mkv_cmd.extend(("--attach-file", str(font_path)))

        mkv_proc = subprocess.run(mkv_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        # mkvmerge returns 1 for non-fatal warnings (such as trimmed negative timestamps) and 2 for errors.
        if mkv_proc.returncode not in (0, 1) or not clip_mkv.is_file():
            detail = (mkv_proc.stderr or mkv_proc.stdout).strip()
            raise RuntimeError(f"mkvmerge failed creating preview clip (exit {mkv_proc.returncode}): {detail}")

        clip_info = ParsedFile.from_file(clip_mkv, render_mux_preview, allow_mkvmerge_warning=False)
        if not clip_info.find_tracks(type=TrackType.AUDIO):
            raise ValueError("preview window contains no audio after applying sync offset; try a later start time")
        has_clip_subs = chosen_sub is not None and bool(clip_info.find_tracks(type=TrackType.SUB))

        tmp_mp4 = tmp_dir / "preview.mp4"
        ff_cmd: list[str] = [ffmpeg, "-y", "-v", "error", "-i", "clip.mkv"]
        burned = False
        if chosen_sub is not None and has_clip_subs:
            codec = chosen_sub.codec.casefold()
            if codec in _BITMAP_SUB_CODECS and not restyled:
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
        ff_proc = subprocess.run(ff_cmd, cwd=tmp_dir, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        if ff_proc.returncode != 0 or not tmp_mp4.is_file():
            detail = (ff_proc.stderr or ff_proc.stdout).strip()
            raise RuntimeError(f"ffmpeg failed rendering preview (exit {ff_proc.returncode}): {detail}")

        shutil.copyfile(tmp_mp4, output_path)

    return MuxPreviewResult(
        output=output_path,
        target=plan.target,
        donor=plan.donor,
        start_seconds=resolved_start,
        duration_seconds=resolved_duration,
        video=chosen_video,
        audio=chosen_audio,
        audio_sync_ms=effective_audio_sync,
        subtitle=chosen_sub if burned else None,
        sub_sync_ms=effective_sub_sync if burned and chosen_sub is not None else 0,
        sub_sync_frames=effective_sub_frames if burned and chosen_sub is not None else None,
        burned_subtitles=burned,
        restyled_subtitles=burned and restyled,
        sync=plan.sync,
    )


__all__ = ["MuxPreviewResult", "render_mux_preview"]
