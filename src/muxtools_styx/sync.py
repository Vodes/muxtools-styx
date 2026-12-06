from __future__ import annotations

import math
import re
import subprocess
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import numpy as np
from muxtools import ABCTimestamps, ParsedFile, TimeType, TrackInfo, TrackType, get_executable, resolve_timesource_and_scale
from muxtools.utils.types import VideoMeta
from pydantic import BaseModel, ConfigDict
from scipy.fft import dct, rfft
from scipy.signal import fftconvolve
from scipy.signal.windows import hann
from video_timestamps import VideoTimestamps

from .selection import (
    SyncOptions,
    _disposition_flag,
    _is_attached_pic,
    canonical_language,
    languages_equivalent,
)

SyncMode = Literal["manual", "auto"]
SyncStatus = Literal["matched", "rejected", "skipped", "manual"]
SyncSource = Literal["target", "donor"]

KNOWN_FRAME_OFFSETS: dict[int, str] = {
    0: "Already in sync",
    24: "1-second black lead-in",
    48: "2-second black lead-in",
    72: "3-second intro / lead-in",
    96: "4-second intro / lead-in",
    122: "Crunchyroll Amazon intro",
    144: "6-second intro / lead-in",
    192: "8-second Crunchyroll Original intro",
    360: "15-second intro / lead-in",
}

DEFAULT_FRAME_TOLERANCE = 1.5
DEFAULT_MIN_STANDARD_SCORE = 8.0
DEFAULT_SAMPLE_RATE = 8000
DEFAULT_HOP_LENGTH = 64
DEFAULT_WIN_LENGTH = 256
DEFAULT_NFFT = 512
DEFAULT_ANALYSIS_SECONDS = 90.0
DEFAULT_CORRELATION_WINDOW_SECONDS = 30.0

_PRIORITY_LANGUAGES = ("ja", "en", "de")
_COMMENTARY_RE = re.compile(r"\b(?:commentary|audio[\s-]?description|descriptive)\b", re.IGNORECASE)


class SyncPlan(BaseModel):
    model_config = ConfigDict(frozen=True)

    mode: SyncMode
    status: SyncStatus
    synced_source: SyncSource
    reference_audio_index: int | None = None
    reference_audio_language: str | None = None
    synced_audio_index: int | None = None
    synced_audio_language: str | None = None
    measured_ms: float | None = None
    measured_frames: float | None = None
    standard_score: float | None = None
    nearest_known_frames: int | None = None
    nearest_known_label: str | None = None
    deviation_frames: float | None = None
    applied_frames: int | None = None
    applied_audio_ms: int = 0
    applied_sub_ms: int = 0
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class SyncRejectedError(RuntimeError):
    """Raised when automatic sync rejects an offset during mux execution."""

    def __init__(self, sync_plan: SyncPlan) -> None:
        self.sync_plan = sync_plan
        detail = sync_plan.reason or "automatic audio sync was rejected"
        super().__init__(f"Auto-sync rejected: {detail}")


@dataclass(frozen=True)
class AudioCorrelation:
    measured_ms: float
    raw_pcm_ms: float
    standard_score: float


@dataclass(frozen=True)
class SyncMatchDecision:
    status: Literal["matched", "rejected"]
    measured_ms: float
    standard_score: float
    measured_frames: float | None = None
    nearest_known_frames: int | None = None
    nearest_known_label: str | None = None
    deviation_frames: float | None = None
    applied_frames: int | None = None
    applied_ms: int | None = None
    reason: str | None = None


def _is_commentary_or_ad(track: TrackInfo) -> bool:
    if _disposition_flag(track, "comment") or _disposition_flag(track, "visual_impaired"):
        return True
    title = str(getattr(track, "title", None) or "")
    return bool(_COMMENTARY_RE.search(title))


def _prefer_non_commentary(tracks: list[TrackInfo]) -> TrackInfo:
    for track in tracks:
        if not _is_commentary_or_ad(track):
            return track
    return tracks[0]


def _base_language(track: TrackInfo) -> str:
    return canonical_language(track).split("-", 1)[0]


def _primary_video_delay(parsed: ParsedFile) -> int:
    video_tracks = [track for track in parsed.find_tracks(type=TrackType.VIDEO) if not _is_attached_pic(track)]
    if not video_tracks:
        return 0
    return int(getattr(video_tracks[0], "container_delay", 0) or 0)


def select_sync_audio_pair(
    reference: ParsedFile,
    synced: ParsedFile,
    *,
    treat_enm_as_english: bool = True,
) -> tuple[TrackInfo, TrackInfo] | None:
    """Pick an equivalent audio track pair (same language) for correlation."""
    ref_audio = list(reference.find_tracks(type=TrackType.AUDIO))
    synced_audio = list(synced.find_tracks(type=TrackType.AUDIO))
    if not ref_audio or not synced_audio:
        return None

    for lang in _PRIORITY_LANGUAGES:
        ref_matches = [track for track in ref_audio if _base_language(track) == lang]
        synced_matches = [track for track in synced_audio if _base_language(track) == lang]
        if ref_matches and synced_matches:
            return _prefer_non_commentary(ref_matches), _prefer_non_commentary(synced_matches)

    for ref_track in ref_audio:
        ref_lang = canonical_language(ref_track)
        if ref_lang == "und":
            continue
        synced_matches = [
            track
            for track in synced_audio
            if canonical_language(track) != "und"
            and languages_equivalent(ref_lang, canonical_language(track), treat_enm_as_english=treat_enm_as_english)
        ]
        if synced_matches:
            ref_group = [
                track
                for track in ref_audio
                if canonical_language(track) != "und"
                and languages_equivalent(ref_lang, canonical_language(track), treat_enm_as_english=treat_enm_as_english)
            ]
            return _prefer_non_commentary(ref_group), _prefer_non_commentary(synced_matches)

    if len(ref_audio) == 1 and len(synced_audio) == 1 and ("und" in {_base_language(ref_audio[0]), _base_language(synced_audio[0])}):
        return ref_audio[0], synced_audio[0]

    return None


def load_video_timestamps_from_file(source: Path, track_index: int = 0) -> ABCTimestamps:
    """Resolve video timestamps for a specific track index via muxtools without writing workdir metadata files."""
    timestamps = VideoTimestamps.from_video_file(source, track_index)
    meta = VideoMeta(timestamps.pts_list, timestamps.fps, timestamps.time_scale, str(source.resolve()))
    return resolve_timesource_and_scale(meta, allow_warn=False, fetch_from_setup=False, caller=load_video_timestamps)


def load_video_timestamps(parsed: ParsedFile) -> ABCTimestamps | None:
    """Resolve video timestamps via muxtools without writing workdir metadata files."""
    video_tracks = [track for track in parsed.find_tracks(type=TrackType.VIDEO) if not _is_attached_pic(track)]
    if not video_tracks:
        return None
    return load_video_timestamps_from_file(parsed.source, video_tracks[0].index)


def ms_to_nearest_frames(timestamps: ABCTimestamps, offset_ms: float) -> int | None:
    """Convert a signed millisecond offset to the nearest non-zero integer frame count."""
    if offset_ms == 0.0:
        return None
    frames = round(ms_to_fractional_frames(timestamps, offset_ms))
    return frames if frames != 0 else None


def ms_to_fractional_frames(timestamps: ABCTimestamps, offset_ms: float) -> float:
    """Convert a signed millisecond offset to fractional frames using muxtools timestamps."""
    if offset_ms == 0.0:
        return 0.0
    sign = 1.0 if offset_ms >= 0.0 else -1.0
    abs_us = abs(offset_ms) * 1000.0
    origin_us = float(timestamps.frame_to_time(0, TimeType.EXACT, 6))
    target_us = origin_us + abs_us

    frame = max(0, int(timestamps.time_to_frame(round(target_us), TimeType.EXACT, 6)))
    while frame > 0 and float(timestamps.frame_to_time(frame, TimeType.EXACT, 6)) > target_us:
        frame -= 1
    while True:
        cur_us = float(timestamps.frame_to_time(frame, TimeType.EXACT, 6))
        next_us = float(timestamps.frame_to_time(frame + 1, TimeType.EXACT, 6))
        if next_us <= cur_us or next_us > target_us:
            break
        frame += 1

    start_us = float(timestamps.frame_to_time(frame, TimeType.EXACT, 6))
    next_us = float(timestamps.frame_to_time(frame + 1, TimeType.EXACT, 6))
    span_us = next_us - start_us
    frac = (target_us - start_us) / span_us if span_us > 0.0 else 0.0
    return sign * (frame + max(0.0, min(1.0, frac)))


def frames_to_canonical_ms(timestamps: ABCTimestamps, signed_frames: int) -> int:
    """Convert a signed canonical frame count to milliseconds via muxtools timestamps."""
    if signed_frames == 0:
        return 0
    sign = 1 if signed_frames > 0 else -1
    origin_ms = int(timestamps.frame_to_time(0, TimeType.EXACT, 3))
    target_ms = int(timestamps.frame_to_time(abs(signed_frames), TimeType.EXACT, 3))
    return sign * (target_ms - origin_ms)


def build_known_offsets(
    known_offsets: Mapping[int, str] | None = None,
    extra_known_offsets: Iterable[int] = (),
) -> dict[int, str]:
    base = KNOWN_FRAME_OFFSETS if known_offsets is None else known_offsets
    merged: dict[int, str] = {}
    for offset, label in base.items():
        if offset < 0:
            raise ValueError("known_offsets keys must be non-negative")
        merged[int(offset)] = label
    for offset in extra_known_offsets:
        if offset < 0:
            raise ValueError("extra_known_offsets must be non-negative")
        merged.setdefault(int(offset), f"Custom {int(offset)}-frame offset")
    return merged


def match_known_offset(
    measured_ms: float,
    standard_score: float,
    timestamps: ABCTimestamps,
    *,
    tolerance_frames: float = DEFAULT_FRAME_TOLERANCE,
    min_score: float = DEFAULT_MIN_STANDARD_SCORE,
    known_offsets: Mapping[int, str] | None = None,
    extra_known_offsets: Iterable[int] = (),
) -> SyncMatchDecision:
    """Snap a measured audio offset to a canonical known frame offset if safe."""
    if not math.isfinite(measured_ms) or not math.isfinite(standard_score):
        return SyncMatchDecision(
            status="rejected",
            measured_ms=0.0 if not math.isfinite(measured_ms) else measured_ms,
            standard_score=0.0 if not math.isfinite(standard_score) else standard_score,
            reason="audio correlation produced non-finite values (possibly silent audio)",
        )

    catalog = build_known_offsets(known_offsets, extra_known_offsets)
    measured_frames = ms_to_fractional_frames(timestamps, measured_ms)
    if not catalog:
        return SyncMatchDecision(
            status="rejected",
            measured_ms=measured_ms,
            standard_score=standard_score,
            measured_frames=measured_frames,
            reason="no known canonical offsets configured",
        )

    signed_candidates: list[tuple[int, str]] = []
    for magnitude, label in sorted(catalog.items()):
        if magnitude == 0:
            signed_candidates.append((0, label))
        else:
            signed_candidates.append((magnitude, label))
            signed_candidates.append((-magnitude, label))

    ranked = sorted(signed_candidates, key=lambda item: (abs(measured_frames - item[0]), abs(item[0])))
    nearest_frames, nearest_label = ranked[0]
    deviation = abs(measured_frames - nearest_frames)

    def _reject(reason: str) -> SyncMatchDecision:
        return SyncMatchDecision(
            status="rejected",
            measured_ms=measured_ms,
            standard_score=standard_score,
            measured_frames=measured_frames,
            nearest_known_frames=nearest_frames,
            nearest_known_label=nearest_label,
            deviation_frames=deviation,
            reason=reason,
        )

    if standard_score < min_score:
        return _reject(f"correlation score {standard_score:.2f} is below minimum {min_score:.2f}")

    if deviation > tolerance_frames:
        return _reject(f"deviation {deviation:.2f} frames from {nearest_frames:+d} ({nearest_label}) exceeds tolerance {tolerance_frames:.2f}")

    if len(ranked) > 1:
        second_frames, _ = ranked[1]
        if abs(measured_frames - second_frames) <= tolerance_frames:
            return _reject(f"ambiguous offset: both {nearest_frames:+d} and {second_frames:+d} frames are within tolerance")

    applied_ms = frames_to_canonical_ms(timestamps, nearest_frames)
    return SyncMatchDecision(
        status="matched",
        measured_ms=measured_ms,
        standard_score=standard_score,
        measured_frames=measured_frames,
        nearest_known_frames=nearest_frames,
        nearest_known_label=nearest_label,
        deviation_frames=deviation,
        applied_frames=nearest_frames,
        applied_ms=applied_ms,
    )


def _decode_audio_pcm(
    source: Path,
    stream_index: int,
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    analysis_seconds: float = DEFAULT_ANALYSIS_SECONDS,
) -> np.ndarray[Any, np.dtype[np.float64]]:
    ffmpeg = get_executable("ffmpeg")
    command = [
        ffmpeg,
        "-v",
        "error",
        "-i",
        str(source),
        "-vn",
        "-sn",
        "-dn",
        "-map",
        f"0:{stream_index}",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-t",
        f"{analysis_seconds:.3f}",
        "-f",
        "s16le",
        "pipe:1",
    ]
    completed = subprocess.run(command, capture_output=True, check=False)
    if completed.returncode != 0:
        stderr = completed.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"ffmpeg failed decoding audio track {stream_index} of '{source.name}': {stderr}")
    return np.frombuffer(completed.stdout, dtype=np.int16).astype(np.float64)


def _hz_to_mel_slaney(freqs: np.ndarray[Any, np.dtype[np.float64]]) -> np.ndarray[Any, np.dtype[np.float64]]:
    f_sp = 200.0 / 3.0
    min_log_hz = 1000.0
    min_log_mel = min_log_hz / f_sp
    logstep = math.log(6.4) / 27.0
    mels = freqs / f_sp
    high = freqs >= min_log_hz
    mels[high] = min_log_mel + np.log(freqs[high] / min_log_hz) / logstep
    return mels


def _mel_to_hz_slaney(mels: np.ndarray[Any, np.dtype[np.float64]]) -> np.ndarray[Any, np.dtype[np.float64]]:
    f_sp = 200.0 / 3.0
    min_log_hz = 1000.0
    min_log_mel = min_log_hz / f_sp
    logstep = math.log(6.4) / 27.0
    freqs = f_sp * mels
    high = mels >= min_log_mel
    freqs[high] = min_log_hz * np.exp(logstep * (mels[high] - min_log_mel))
    return freqs


def _mel_filterbank(sample_rate: int, n_fft: int, n_mels: int = 128) -> np.ndarray[Any, np.dtype[np.float64]]:
    fftfreqs = np.fft.rfftfreq(n_fft, d=1.0 / sample_rate)
    mel_bounds = _hz_to_mel_slaney(np.array([0.0, sample_rate / 2.0], dtype=np.float64))
    mel_f = _mel_to_hz_slaney(np.linspace(mel_bounds[0], mel_bounds[1], n_mels + 2))
    fdiff = np.diff(mel_f)
    ramps = np.subtract.outer(mel_f, fftfreqs)
    lower = -ramps[:n_mels] / fdiff[:n_mels, np.newaxis]
    upper = ramps[2:] / fdiff[1:, np.newaxis]
    weights = np.maximum(0.0, np.minimum(lower, upper))
    enorm = 2.0 / (mel_f[2 : n_mels + 2] - mel_f[:n_mels])
    return weights * enorm[:, np.newaxis]


def _compute_mfcc(
    audio: np.ndarray[Any, np.dtype[np.float64]],
    *,
    sample_rate: int,
    n_fft: int,
    win_length: int,
    hop_length: int,
    n_mfcc: int = 26,
    n_mels: int = 128,
) -> np.ndarray[Any, np.dtype[np.float64]]:
    if win_length > n_fft:
        raise ValueError(f"win_length ({win_length}) cannot exceed n_fft ({n_fft})")
    pad = n_fft // 2
    padded = np.pad(np.asarray(audio, dtype=np.float64), (pad, pad), mode="constant")
    n_frames = 1 + (len(padded) - n_fft) // hop_length
    frames = np.lib.stride_tricks.sliding_window_view(padded, n_fft)[::hop_length][:n_frames]
    window = np.asarray(hann(win_length, sym=False), dtype=np.float64)
    lpad = (n_fft - win_length) // 2
    window_padded = np.pad(window, (lpad, n_fft - win_length - lpad), mode="constant")
    power_spec = np.abs(rfft(frames * window_padded, n=n_fft, axis=1)) ** 2
    mel_spec = power_spec @ _mel_filterbank(sample_rate, n_fft, n_mels=n_mels).T
    log_spec = 10.0 * np.log10(np.maximum(1e-10, mel_spec))
    log_spec = np.maximum(log_spec, float(np.max(log_spec)) - 80.0)
    cepstra = np.asarray(dct(log_spec, type=2, axis=1, norm="ortho"), dtype=np.float64)
    return cepstra[:, :n_mfcc]


def find_offset_between_buffers(
    reference_buffer: np.ndarray[Any, np.dtype[np.float64]],
    synced_buffer: np.ndarray[Any, np.dtype[np.float64]],
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    hop_length: int = DEFAULT_HOP_LENGTH,
    win_length: int = DEFAULT_WIN_LENGTH,
    nfft: int = DEFAULT_NFFT,
    max_frames: int = 2000,
) -> tuple[float, float]:
    """Return (offset_seconds, standard_score) of synced_buffer relative to reference_buffer."""
    mfcc1 = _compute_mfcc(reference_buffer, sample_rate=sample_rate, n_fft=nfft, win_length=win_length, hop_length=hop_length)
    mfcc2 = _compute_mfcc(synced_buffer, sample_rate=sample_rate, n_fft=nfft, win_length=win_length, hop_length=hop_length)

    std1 = np.std(mfcc1, axis=0)
    std2 = np.std(mfcc2, axis=0)
    if bool(np.any(std1 < 1e-12)) or bool(np.any(std2 < 1e-12)):
        return math.nan, math.nan

    mfcc1 = (mfcc1 - np.mean(mfcc1, axis=0)) / std1
    mfcc2 = (mfcc2 - np.mean(mfcc2, axis=0)) / std2

    correl_nframes = min(len(mfcc1) // 3, len(mfcc2), max_frames)
    if correl_nframes < 10:
        raise ValueError("Not enough audio to analyse - audio track is too short for correlation.")

    n1 = len(mfcc1)
    n2 = len(mfcc2)
    o_min = correl_nframes - n2
    o_max = n1 - correl_nframes + 1
    c = np.zeros(o_max - o_min, dtype=np.float64)
    ccs_neg = np.asarray(fftconvolve(mfcc2, mfcc1[:correl_nframes][::-1], mode="valid", axes=0), dtype=np.float64)
    c[o_max:] = np.linalg.norm(ccs_neg[:0:-1], axis=1)
    ccs_pos = np.asarray(fftconvolve(mfcc1, mfcc2[:correl_nframes][::-1], mode="valid", axes=0), dtype=np.float64)
    c[:o_max] = np.linalg.norm(ccs_pos, axis=1)

    max_k = int(np.argmax(c))
    offset_frames = max_k - len(c) if max_k >= o_max else max_k
    c_std = float(np.std(c))
    score = math.inf if c_std < 1e-10 else float((c[max_k] - float(np.mean(c))) / c_std)
    return offset_frames * (hop_length / sample_rate), score


def measure_audio_offset(
    reference_file: Path,
    reference_track: TrackInfo,
    synced_file: Path,
    synced_track: TrackInfo,
    *,
    reference_video_delay: int = 0,
    synced_video_delay: int = 0,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    hop_length: int = DEFAULT_HOP_LENGTH,
    win_length: int = DEFAULT_WIN_LENGTH,
    nfft: int = DEFAULT_NFFT,
    analysis_seconds: float = DEFAULT_ANALYSIS_SECONDS,
    correlation_window_seconds: float = DEFAULT_CORRELATION_WINDOW_SECONDS,
) -> AudioCorrelation:
    """Measure the timeline offset of synced_file relative to reference_file via MFCC correlation."""
    ref_buf = _decode_audio_pcm(reference_file, reference_track.index, sample_rate=sample_rate, analysis_seconds=analysis_seconds)
    synced_buf = _decode_audio_pcm(synced_file, synced_track.index, sample_rate=sample_rate, analysis_seconds=analysis_seconds)
    max_frames = max(10, round(correlation_window_seconds * sample_rate / hop_length))
    offset_seconds, score = find_offset_between_buffers(
        ref_buf,
        synced_buf,
        sample_rate=sample_rate,
        hop_length=hop_length,
        win_length=win_length,
        nfft=nfft,
        max_frames=max_frames,
    )
    raw_pcm_ms = offset_seconds * 1000.0
    # Account for container audio & video delays because ffmpeg raw PCM starts at the first decoded packet,
    # whereas mkvmerge --sync shifts relative to existing container timestamps.
    ref_rel_delay = int(getattr(reference_track, "container_delay", 0) or 0) - reference_video_delay
    synced_rel_delay = int(getattr(synced_track, "container_delay", 0) or 0) - synced_video_delay
    return AudioCorrelation(
        measured_ms=raw_pcm_ms + (ref_rel_delay - synced_rel_delay),
        raw_pcm_ms=raw_pcm_ms,
        standard_score=score,
    )


def resolve_auto_sync(
    reference_info: ParsedFile,
    synced_info: ParsedFile,
    *,
    synced_source: SyncSource,
    sync_options: SyncOptions | None = None,
    tolerance_frames: float | None = None,
    min_score: float | None = None,
    extra_known_offsets: Iterable[int] | None = None,
    treat_enm_as_english: bool = True,
    apply_to_audio: bool = True,
    apply_to_subs: bool = True,
    _measure: Callable[..., AudioCorrelation] | None = None,
    _load_timestamps: Callable[[ParsedFile], ABCTimestamps | None] | None = None,
) -> SyncPlan:
    """Run conservative audio correlation and canonical frame snapping."""
    effective_opts = sync_options or SyncOptions(auto_sync=True)
    effective_tol = effective_opts.auto_sync_tolerance if tolerance_frames is None else tolerance_frames
    effective_min = effective_opts.auto_sync_min_score if min_score is None else min_score
    effective_extra = effective_opts.extra_known_offsets if extra_known_offsets is None else extra_known_offsets

    pair = select_sync_audio_pair(reference_info, synced_info, treat_enm_as_english=treat_enm_as_english)
    if pair is None:
        return SyncPlan(
            mode="auto",
            status="rejected",
            synced_source=synced_source,
            reason="no shared audio language between target and donor",
        )

    ref_audio, synced_audio = pair
    ref_lang = ref_audio.sanitized_lang.to_tag() or "und"
    synced_lang = synced_audio.sanitized_lang.to_tag() or "und"

    try:
        if _measure is not None:
            correlation = _measure(reference_info.source, ref_audio, synced_info.source, synced_audio)
        else:
            correlation = measure_audio_offset(
                reference_info.source,
                ref_audio,
                synced_info.source,
                synced_audio,
                reference_video_delay=_primary_video_delay(reference_info),
                synced_video_delay=_primary_video_delay(synced_info),
            )
    except Exception as error:  # noqa: BLE001 - capture correlation failures cleanly into SyncPlan.
        return SyncPlan(
            mode="auto",
            status="rejected",
            synced_source=synced_source,
            reference_audio_index=ref_audio.index,
            reference_audio_language=ref_lang,
            synced_audio_index=synced_audio.index,
            synced_audio_language=synced_lang,
            reason=str(error),
        )

    ts_loader = _load_timestamps or load_video_timestamps
    # Positive offset means extra lead-in frames live at the start of the reference video;
    # negative offset means extra lead-in frames live at the start of the synced source's video.
    timestamps: ABCTimestamps | None = None
    if correlation.measured_ms < 0.0:
        try:
            timestamps = ts_loader(synced_info)
        except Exception:  # noqa: BLE001 - fall back to reference video timestamps if synced probe fails.
            timestamps = None
    if timestamps is None:
        try:
            timestamps = ts_loader(reference_info)
        except Exception:  # noqa: BLE001 - report timestamp probe failure cleanly as rejected SyncPlan.
            timestamps = None
    if timestamps is None:
        return SyncPlan(
            mode="auto",
            status="rejected",
            synced_source=synced_source,
            reference_audio_index=ref_audio.index,
            reference_audio_language=ref_lang,
            synced_audio_index=synced_audio.index,
            synced_audio_language=synced_lang,
            measured_ms=correlation.measured_ms,
            standard_score=correlation.standard_score,
            reason="could not load video timestamps for frame conversion",
        )

    decision = match_known_offset(
        correlation.measured_ms,
        correlation.standard_score,
        timestamps,
        tolerance_frames=effective_tol,
        min_score=effective_min,
        extra_known_offsets=effective_extra,
    )
    applied_ms = decision.applied_ms or 0
    return SyncPlan(
        mode="auto",
        status=decision.status,
        synced_source=synced_source,
        reference_audio_index=ref_audio.index,
        reference_audio_language=ref_lang,
        synced_audio_index=synced_audio.index,
        synced_audio_language=synced_lang,
        measured_ms=round(decision.measured_ms, 2),
        measured_frames=None if decision.measured_frames is None else round(decision.measured_frames, 3),
        standard_score=round(decision.standard_score, 2),
        nearest_known_frames=decision.nearest_known_frames,
        nearest_known_label=decision.nearest_known_label,
        deviation_frames=None if decision.deviation_frames is None else round(decision.deviation_frames, 3),
        applied_frames=decision.applied_frames,
        applied_audio_ms=applied_ms if (decision.status == "matched" and apply_to_audio) else 0,
        applied_sub_ms=applied_ms if (decision.status == "matched" and apply_to_subs) else 0,
        reason=decision.reason,
    )


def resolve_sync_plan(
    target_info: ParsedFile,
    donor_info: ParsedFile | None,
    sync_options: SyncOptions,
    *,
    keep_video: bool = False,
    apply_to_audio: bool = True,
    apply_to_subs: bool = True,
    treat_enm_as_english: bool = True,
) -> SyncPlan | None:
    """Resolve either automatic or manual SyncPlan consistently across muxing and previewing."""
    if donor_info is None:
        return None
    synced_source: SyncSource = "target" if keep_video else "donor"
    if sync_options.auto_sync:
        if not apply_to_audio and not apply_to_subs:
            return SyncPlan(
                mode="auto",
                status="skipped",
                synced_source=synced_source,
                reason="no tracks selected from synced source",
            )
        reference_info = donor_info if keep_video else target_info
        synced_info = target_info if keep_video else donor_info
        return resolve_auto_sync(
            reference_info,
            synced_info,
            synced_source=synced_source,
            sync_options=sync_options,
            treat_enm_as_english=treat_enm_as_english,
            apply_to_audio=apply_to_audio,
            apply_to_subs=apply_to_subs,
        )
    if sync_options.audio_sync != 0 or sync_options.sub_sync != 0:
        return SyncPlan(
            mode="manual",
            status="manual",
            synced_source=synced_source,
            applied_audio_ms=sync_options.audio_sync,
            applied_sub_ms=sync_options.sub_sync,
        )
    return None


def format_sync_plan(sync: SyncPlan) -> list[str]:
    """Render an explainable multi-line diagnostic block for human CLI output."""
    if sync.mode == "manual":
        return [
            f"Audio sync (manual -> {sync.synced_source}): audio={sync.applied_audio_ms:+d}ms, sub={sync.applied_sub_ms:+d}ms",
        ]

    lines = [f"Audio sync (auto -> {sync.synced_source}):"]
    if sync.reference_audio_index is not None and sync.synced_audio_index is not None:
        ref_source = "donor" if sync.synced_source == "target" else "target"
        lines.append(
            f"  tracks:         {ref_source} audio #{sync.reference_audio_index} ({sync.reference_audio_language or 'und'})"
            f" <-> {sync.synced_source} audio #{sync.synced_audio_index} ({sync.synced_audio_language or 'und'})"
        )
    if sync.measured_ms is not None:
        frames_part = f" ({sync.measured_frames:+.2f} frames)" if sync.measured_frames is not None else ""
        lines.append(f"  measured:       {sync.measured_ms:+.1f} ms{frames_part}")
    if sync.standard_score is not None:
        lines.append(f"  confidence:     score {sync.standard_score:.2f}")
    if sync.nearest_known_frames is not None:
        label = f" ({sync.nearest_known_label})" if sync.nearest_known_label else ""
        lines.append(f"  nearest known:  {sync.nearest_known_frames:+d} frames{label}")
    if sync.deviation_frames is not None:
        lines.append(f"  deviation:      {sync.deviation_frames:.2f} frames")

    if sync.status == "matched":
        applied_ms = sync.applied_audio_ms or sync.applied_sub_ms
        applied_frames = sync.applied_frames or 0
        lines.append(f"  result:         matched -> applied {applied_frames:+d} frames ({applied_ms:+d} ms)")
    elif sync.status == "skipped":
        reason = f" ({sync.reason})" if sync.reason else ""
        lines.append(f"  result:         skipped{reason}")
    else:
        reason = f" ({sync.reason})" if sync.reason else ""
        lines.append(f"  result:         rejected{reason}")
    return lines


__all__ = [
    "DEFAULT_ANALYSIS_SECONDS",
    "DEFAULT_CORRELATION_WINDOW_SECONDS",
    "DEFAULT_FRAME_TOLERANCE",
    "DEFAULT_HOP_LENGTH",
    "DEFAULT_MIN_STANDARD_SCORE",
    "DEFAULT_NFFT",
    "DEFAULT_SAMPLE_RATE",
    "DEFAULT_WIN_LENGTH",
    "KNOWN_FRAME_OFFSETS",
    "AudioCorrelation",
    "SyncMatchDecision",
    "SyncMode",
    "SyncPlan",
    "SyncRejectedError",
    "SyncSource",
    "SyncStatus",
    "build_known_offsets",
    "format_sync_plan",
    "frames_to_canonical_ms",
    "load_video_timestamps",
    "load_video_timestamps_from_file",
    "match_known_offset",
    "measure_audio_offset",
    "ms_to_fractional_frames",
    "ms_to_nearest_frames",
    "resolve_auto_sync",
    "resolve_sync_plan",
    "select_sync_audio_pair",
]
