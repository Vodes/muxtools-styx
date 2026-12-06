from __future__ import annotations

import json
import math
import subprocess
import sys
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import numpy as np
import pytest
from muxtools import AudioFormat, ParsedFile, TimeScale, TrackInfo, TrackType, get_executable, resolve_timesource_and_scale
from muxtools.utils.log import logger as muxtools_logger
from muxtools.utils.types import VideoMeta

from muxtools_styx import cli
from muxtools_styx import mux as mux_module
from muxtools_styx import sync as sync_module
from muxtools_styx.batch import BatchPreflight, BatchValidationError, parse_episode_sync_overrides, process_batch
from muxtools_styx.mux import execute_mux_plan, plan_mux
from muxtools_styx.plan import MuxPlan, SyncPlan, TrackPlan, format_mux_plan
from muxtools_styx.preview import MuxPreviewResult, render_mux_preview
from muxtools_styx.selection import MuxOptions, SyncOptions, TrackOptions, TransformOptions, validate_options
from muxtools_styx.sync import (
    AudioCorrelation,
    SyncRejectedError,
    find_offset_between_buffers,
    match_known_offset,
    resolve_auto_sync,
    select_sync_audio_pair,
)


@dataclass
class _Track:
    index: int
    relative_index: int
    type: TrackType
    language: str
    codec_name: str = "aac"
    title: str | None = None
    is_default: bool = False
    is_forced: bool = False
    container_delay: int = 0
    flag_hearing_impaired: bool | None = None
    channels: int | None = None
    disposition: dict[str, int] = field(default_factory=dict)

    @property
    def sanitized_lang(self) -> Any:
        return SimpleNamespace(to_tag=lambda: self.language)

    @property
    def raw_ffprobe(self) -> Any:
        return SimpleNamespace(bit_rate="128000", disposition=self.disposition, channels=self.channels, channel_layout=None)

    @property
    def raw_mkvmerge(self) -> Any:
        return SimpleNamespace(id=self.index, properties=SimpleNamespace(flag_hearing_impaired=self.flag_hearing_impaired))

    def get_audio_format(self) -> AudioFormat | None:
        return {"aac": AudioFormat.AAC, "eac3": AudioFormat.EAC3, "flac": AudioFormat.FLAC}.get(self.codec_name)


def _media(source: Path, tracks: list[_Track]) -> ParsedFile:
    return cast(
        ParsedFile,
        SimpleNamespace(
            source=source.resolve(),
            tracks=tracks,
            container_info=SimpleNamespace(
                raw_ffprobe=SimpleNamespace(duration="1440.0"),
                raw_mkvmerge=SimpleNamespace(properties=SimpleNamespace(muxing_application="libebml")),
            ),
            raw_ffprobe=None,
            raw_mkvmerge=SimpleNamespace(attachments=[]),
            find_tracks=lambda *, type: [cast(TrackInfo, t) for t in tracks if t.type == type],
        ),
    )


def _cfr_timestamps() -> Any:
    return resolve_timesource_and_scale(Fraction(24000, 1001), TimeScale.MKV, allow_warn=False)


def _vfr_30_then_24_timestamps() -> Any:
    # First 24 frames are 30fps (1000 ticks @ 30000 timescale -> 33.333ms/frame -> 800ms for 24 frames),
    # followed by 24fps (1250 ticks -> 41.667ms/frame).
    pts: list[int] = []
    cur = 0
    for i in range(120):
        pts.append(cur)
        cur += 1000 if i < 24 else 1250
    meta = VideoMeta(pts, Fraction(24, 1), Fraction(30000, 1), "vfr.mkv")
    return resolve_timesource_and_scale(meta, allow_warn=False)


def _run_cli(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, str, str]:
    monkeypatch.setattr(muxtools_logger, "handlers", list(muxtools_logger.handlers))
    monkeypatch.setattr(sys, "argv", ["muxtools-styx", *argv])
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    captured = capsys.readouterr()
    assert isinstance(exc_info.value.code, int)
    return exc_info.value.code, captured.out, captured.err


def test_match_known_offset_cfr_positive_negative_and_zero() -> None:
    ts = _cfr_timestamps()

    pos = match_known_offset(1009.0, 28.5, ts)
    assert pos.status == "matched"
    assert pos.applied_frames == 24
    assert pos.applied_ms == 1001
    assert pos.nearest_known_frames == 24
    assert pos.deviation_frames is not None and pos.deviation_frames < 0.25

    neg = match_known_offset(-5072.0, 20.2, ts)
    assert neg.status == "matched"
    assert neg.applied_frames == -122
    assert neg.applied_ms == -5088
    assert neg.nearest_known_frames == -122

    in_sync = match_known_offset(12.0, 31.0, ts)
    assert in_sync.status == "matched"
    assert in_sync.applied_frames == 0
    assert in_sync.applied_ms == 0


def test_match_known_offset_rejects_out_of_tolerance_low_score_and_non_finite() -> None:
    ts = _cfr_timestamps()

    unknown = match_known_offset(2784.0, 35.0, ts)
    assert unknown.status == "rejected"
    assert unknown.applied_frames is None
    assert unknown.applied_ms is None
    assert unknown.nearest_known_frames == 72
    assert unknown.reason is not None and "tolerance" in unknown.reason

    # 120 frames (~5005ms) is 2 frames away from 122 -> rejected at default 1.5-frame tolerance.
    off_by_two = match_known_offset(-5005.0, 30.0, ts)
    assert off_by_two.status == "rejected"
    assert off_by_two.nearest_known_frames == -122

    low_score = match_known_offset(1001.0, 4.2, ts)
    assert low_score.status == "rejected"
    assert low_score.reason is not None and "score" in low_score.reason

    silent = match_known_offset(math.nan, 0.0, ts)
    assert silent.status == "rejected"
    assert silent.reason is not None and "non-finite" in silent.reason


def test_match_known_offset_custom_and_ambiguity_guard() -> None:
    ts = _cfr_timestamps()

    matched = match_known_offset(-5005.0, 25.0, ts, extra_known_offsets=(120,))
    assert matched.status == "matched"
    assert matched.applied_frames == -120
    assert matched.applied_ms == -5005

    # Exactly halfway between -120 (-5005ms) and -122 (-5088ms) -> both are within 1.0 frame tolerance -> ambiguous.
    ambiguous = match_known_offset(-5046.5, 25.0, ts, tolerance_frames=1.2, extra_known_offsets=(120,))
    assert ambiguous.status == "rejected"
    assert ambiguous.reason is not None and "ambiguous" in ambiguous.reason


def test_vfr_timestamps_for_positive_and_negative_shifts(tmp_path: Path) -> None:
    ref_file = tmp_path / "target.mkv"
    donor_file = tmp_path / "donor.mkv"
    ref_file.touch()
    donor_file.touch()

    ref_info = _media(ref_file, [_Track(0, 0, TrackType.VIDEO, "und", "h264"), _Track(1, 0, TrackType.AUDIO, "jpn", "aac")])
    donor_info = _media(donor_file, [_Track(0, 0, TrackType.VIDEO, "und", "h264"), _Track(1, 0, TrackType.AUDIO, "jpn", "aac")])

    vfr_ts = _vfr_30_then_24_timestamps()
    cfr_ts = _cfr_timestamps()

    # Positive shift: extra 24 frames are on reference video (VFR 30fps -> 800ms, not CFR 1001ms).
    plan_pos = resolve_auto_sync(
        ref_info,
        donor_info,
        synced_source="donor",
        _measure=lambda *_a: AudioCorrelation(measured_ms=805.0, raw_pcm_ms=805.0, standard_score=24.0),
        _load_timestamps=lambda parsed: vfr_ts if parsed.source == ref_info.source else cfr_ts,
    )
    assert plan_pos.status == "matched"
    assert plan_pos.applied_frames == 24
    assert plan_pos.applied_audio_ms == 800
    assert plan_pos.applied_sub_ms == 800

    # Negative shift: extra 24 frames are on donor video (VFR 30fps -> -800ms, not CFR -1001ms).
    plan_neg = resolve_auto_sync(
        ref_info,
        donor_info,
        synced_source="donor",
        _measure=lambda *_a: AudioCorrelation(measured_ms=-805.0, raw_pcm_ms=-805.0, standard_score=24.0),
        _load_timestamps=lambda parsed: cfr_ts if parsed.source == ref_info.source else vfr_ts,
    )
    assert plan_neg.status == "matched"
    assert plan_neg.applied_frames == -24
    assert plan_neg.applied_audio_ms == -800
    assert plan_neg.applied_sub_ms == -800


def test_select_sync_audio_pair_priority_commentary_and_fallbacks(tmp_path: Path) -> None:
    target = tmp_path / "target.mkv"
    donor = tmp_path / "donor.mkv"
    target.touch()
    donor.touch()

    # Multi-audio donor where German is track 0 and Japanese is track 2 -> must pair Japanese!
    t_info = _media(
        target,
        [
            _Track(1, 0, TrackType.AUDIO, "jpn", title="Japanese Commentary", disposition={"comment": 1}),
            _Track(2, 1, TrackType.AUDIO, "jpn", title="Japanese 2.0"),
            _Track(3, 2, TrackType.AUDIO, "deu", title="German 2.0"),
        ],
    )
    d_info = _media(
        donor,
        [
            _Track(1, 0, TrackType.AUDIO, "deu", title="German 2.0"),
            _Track(2, 1, TrackType.AUDIO, "eng", title="English 2.0"),
            _Track(3, 2, TrackType.AUDIO, "jpn", title="Japanese 2.0"),
        ],
    )
    pair = select_sync_audio_pair(t_info, d_info)
    assert pair is not None
    assert pair[0].index == 2 and pair[1].index == 3

    # No shared language -> returns None.
    no_match = select_sync_audio_pair(
        _media(target, [_Track(1, 0, TrackType.AUDIO, "jpn")]),
        _media(donor, [_Track(1, 0, TrackType.AUDIO, "deu")]),
    )
    assert no_match is None

    # Single-track und fallback -> pairs cleanly.
    und_pair = select_sync_audio_pair(
        _media(target, [_Track(1, 0, TrackType.AUDIO, "und")]),
        _media(donor, [_Track(1, 0, TrackType.AUDIO, "jpn")]),
    )
    assert und_pair is not None


def test_validate_options_auto_sync_guards(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="requires a donor"):
        validate_options(MuxOptions(sync=SyncOptions(auto_sync=True)), None)
    with pytest.raises(ValueError, match="cannot be combined"):
        SyncOptions(audio_sync=100, auto_sync=True)
    with pytest.raises(ValueError, match="greater than or equal to 0"):
        SyncOptions(auto_sync=True, auto_sync_tolerance=-0.5)
    with pytest.raises(ValueError, match="finite"):
        SyncOptions(auto_sync=True, auto_sync_min_score=math.nan)
    with pytest.raises(ValueError, match="non-negative"):
        SyncOptions(auto_sync=True, extra_known_offsets=(-24,))


def test_plan_and_execution_lockstep_for_auto_sync_and_keep_video(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "Show - 01 [CR].mkv"
    donor = tmp_path / "Show - 01 [AMZN].mkv"
    target.touch()
    donor.touch()

    t_info = _media(
        target,
        [
            _Track(0, 0, TrackType.VIDEO, "und", "h264"),
            _Track(1, 0, TrackType.AUDIO, "jpn", "aac", channels=2),
            _Track(2, 0, TrackType.SUB, "eng", "ass", title="English"),
        ],
    )
    d_info = _media(
        donor,
        [
            _Track(0, 0, TrackType.VIDEO, "und", "h264"),
            _Track(1, 0, TrackType.AUDIO, "deu", "eac3", channels=2),
            _Track(2, 1, TrackType.AUDIO, "jpn", "eac3", channels=2),
            _Track(3, 0, TrackType.SUB, "deu", "ass", title="German Forced", is_forced=True),
        ],
    )
    monkeypatch.setattr(ParsedFile, "from_file", lambda p, *_a, **_k: t_info if Path(p).resolve() == target.resolve() else d_info)
    monkeypatch.setattr(sync_module, "measure_audio_offset", lambda *_a, **_k: AudioCorrelation(-5070.0, -5070.0, 22.0))
    monkeypatch.setattr(sync_module, "load_video_timestamps", lambda *_a: _cfr_timestamps())

    opts = MuxOptions(tracks=TrackOptions(fill_audio=True), sync=SyncOptions(auto_sync=True))
    plan = plan_mux(target, donor=donor, options=opts, out_dir=tmp_path / "out", show_name="Show", episode="01")
    assert plan.sync is not None
    assert plan.sync.status == "matched"
    assert plan.sync.synced_source == "donor"
    assert plan.sync.applied_frames == -122
    assert plan.sync.applied_audio_ms == -5088
    assert plan.sync.applied_sub_ms == -5088
    donor_tracks = [t for t in plan.tracks if t.source == "donor"]
    assert donor_tracks and all(t.sync_ms == -5088 for t in donor_tracks)
    assert all(t.sync_ms == 0 for t in plan.tracks if t.source == "target")
    assert "Crunchyroll Amazon intro" in format_mux_plan(plan)

    # With keep_video=True, synced_source flips to "target" so target audio/subs align with donor video
    # for both auto-sync AND manual sync.
    kv_opts = MuxOptions(tracks=TrackOptions(keep_video=True), sync=SyncOptions(auto_sync=True))
    kv_plan = plan_mux(target, donor=donor, options=kv_opts, out_dir=tmp_path / "out", show_name="Show", episode="01")
    assert kv_plan.sync is not None
    assert kv_plan.sync.synced_source == "target"
    assert all(t.sync_ms == -5088 for t in kv_plan.tracks if t.source == "target" and t.kind != "video")

    kv_manual_opts = MuxOptions(tracks=TrackOptions(keep_video=True), sync=SyncOptions(audio_sync=-1001, sub_sync=-1001))
    kv_manual_plan = plan_mux(target, donor=donor, options=kv_manual_opts, out_dir=tmp_path / "out", show_name="Show", episode="01")
    assert kv_manual_plan.sync is not None
    assert kv_manual_plan.sync.mode == "manual"
    assert kv_manual_plan.sync.synced_source == "target"
    assert all(t.sync_ms == -1001 for t in kv_manual_plan.tracks if t.source == "target" and t.kind != "video")
    assert not kv_manual_plan.warnings

    # Rejected sync returns full diagnostics in plan_mux, but execute_mux_plan fails before muxing.
    monkeypatch.setattr(sync_module, "measure_audio_offset", lambda *_a, **_k: AudioCorrelation(2784.0, 2784.0, 25.0))
    rejected_plan = plan_mux(target, donor=donor, options=opts, out_dir=tmp_path / "out", show_name="Show", episode="01")
    assert rejected_plan.sync is not None and rejected_plan.sync.status == "rejected"
    assert any("Auto-sync rejected" in w for w in rejected_plan.warnings)
    monkeypatch.setattr(mux_module, "mux", lambda *_a, **_k: pytest.fail("mux() must not run on rejected auto-sync"))
    with pytest.raises(SyncRejectedError):
        execute_mux_plan(rejected_plan, opts)


def test_batch_preflight_collects_all_sync_diagnostics_and_blocks_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target_dir = tmp_path / "targets"
    donor_dir = tmp_path / "donors"
    target_dir.mkdir()
    donor_dir.mkdir()
    t1 = target_dir / "Show - 01.mkv"
    t2 = target_dir / "Show - 02.mkv"
    d1 = donor_dir / "Show - 01.mkv"
    d2 = donor_dir / "Show - 02.mkv"
    for p in (t1, t2, d1, d2):
        p.touch()

    def fake_parse(path: Path, *_a: Any, **_k: Any) -> ParsedFile:
        resolved = Path(path).resolve()
        tracks = [
            _Track(0, 0, TrackType.VIDEO, "und", "h264"),
            _Track(1, 0, TrackType.AUDIO, "jpn", "aac"),
        ]
        if resolved in {d1.resolve(), d2.resolve()}:
            tracks.append(_Track(2, 1, TrackType.AUDIO, "deu", "eac3"))
        return _media(resolved, tracks)

    def fake_measure(ref_file: Path, *_a: Any, **_k: Any) -> AudioCorrelation:
        if ref_file.resolve() == t1.resolve():
            return AudioCorrelation(1005.0, 1005.0, 28.0)
        return AudioCorrelation(2784.0, 2784.0, 25.0)

    monkeypatch.setattr(ParsedFile, "from_file", fake_parse)
    monkeypatch.setattr(sync_module, "measure_audio_offset", fake_measure)
    monkeypatch.setattr(sync_module, "load_video_timestamps", lambda *_a: _cfr_timestamps())
    monkeypatch.setattr(mux_module, "mux", lambda *_a, **_k: pytest.fail("mux() must not run when any episode fails auto-sync"))

    opts = MuxOptions(tracks=TrackOptions(fill_audio=True), sync=SyncOptions(auto_sync=True))
    with pytest.raises(BatchValidationError) as exc_info:
        process_batch(target_dir, donor_dir=donor_dir, dry_run=False, output_dir=tmp_path / "out", options=opts)
    preflight = exc_info.value.preflight
    assert preflight.sync_failures == (t2.resolve(),)
    assert len(preflight.plans) == 2
    assert preflight.plans[0].sync is not None and preflight.plans[0].sync.status == "matched"
    assert preflight.plans[1].sync is not None and preflight.plans[1].sync.status == "rejected"

    # CLI --json batch --dry-run embeds full preflight with both plans inside structured error payload.
    code, out, err = _run_cli(
        monkeypatch,
        capsys,
        [
            "--json",
            "batch",
            str(target_dir),
            "--donor-dir",
            str(donor_dir),
            "--dry-run",
            "--fill-audio",
            "--auto-sync",
            "--out-dir",
            str(tmp_path / "out"),
        ],
    )
    assert code == 1 and out == ""
    payload = json.loads(err.strip().splitlines()[-1])
    assert payload["error"]["code"] == "BatchValidationError"
    assert len(payload["error"]["preflight"]["plans"]) == 2
    assert payload["error"]["preflight"]["sync_failures"] == [str(t2.resolve())]


def _make_synthetic_mkv(path: Path, *, lead_in_seconds: float, include_german: bool, ass_path: Path | None = None) -> None:
    ffmpeg = get_executable("ffmpeg")
    mkvmerge = get_executable("mkvmerge")
    raw_mp4 = path.with_suffix(".tmp.mp4")

    # Deterministic broadband audio (sum of chirps + pulses) so MFCC correlation has a sharp, unambiguous peak.
    expr = (
        "0.25*sin(2*PI*(220+180*t)*t)"
        "+0.20*sin(2*PI*(550+90*sin(3*t))*t)"
        "+0.20*sin(2*PI*1100*t)*(gt(mod(t,0.7),0.35))"
        "+0.15*sin(2*PI*1750*t)*(lt(mod(t,1.1),0.45))"
    )
    total_dur = 12.0 + lead_in_seconds
    if lead_in_seconds > 0.0:
        audio_filter = (
            f"aevalsrc=0:s=48000:c=stereo:d={lead_in_seconds:.6f}[sil];"
            f"aevalsrc='{expr}':s=48000:c=stereo:d=12.0[main];"
            "[sil][main]concat=n=2:v=0:a=1[aout]"
        )
    else:
        audio_filter = f"aevalsrc='{expr}':s=48000:c=stereo:d=12.0[aout]"

    ff_cmd = [
        ffmpeg,
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=duration={total_dur:.6f}:size=320x180:rate=24000/1001",
        "-filter_complex",
        audio_filter,
        "-map",
        "0:v:0",
        "-map",
        "[aout]",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        str(raw_mp4),
    ]
    subprocess.run(ff_cmd, check=True, capture_output=True)

    mkv_cmd = [mkvmerge, "-o", str(path), "--language", "1:jpn", str(raw_mp4)]
    if include_german:
        de_wav = path.with_suffix(".de.aac")
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency=440:sample_rate=48000:duration={total_dur:.6f}",
                "-c:a",
                "aac",
                "-b:a",
                "96k",
                str(de_wav),
            ],
            check=True,
            capture_output=True,
        )
        # Put German track BEFORE Japanese track to verify language pairing end-to-end!
        mkv_cmd = [
            mkvmerge,
            "-o",
            str(path),
            "--video-tracks",
            "0",
            "--no-audio",
            str(raw_mp4),
            "--language",
            "0:deu",
            str(de_wav),
            "--no-video",
            "--language",
            "1:jpn",
            str(raw_mp4),
        ]
    if ass_path is not None:
        mkv_cmd.extend(("--language", "0:deu", str(ass_path)))
    proc = subprocess.run(mkv_cmd, capture_output=True, text=True, check=False)
    assert proc.returncode in (0, 1), proc.stderr or proc.stdout
    raw_mp4.unlink(missing_ok=True)
    path.with_suffix(".de.aac").unlink(missing_ok=True)


def test_find_offset_between_buffers_positive_negative_and_silence() -> None:
    sr = 8000
    rng = np.random.default_rng(12345)
    # Broadband speech-like bursts yield a sharp MFCC cross-correlation peak.
    envelope = np.repeat(rng.uniform(0.1, 1.0, size=60), sr // 5)
    base = rng.standard_normal(len(envelope)) * envelope
    shift_samples = sr  # 1.000s shift
    delayed = np.concatenate([np.zeros(shift_samples, dtype=np.float64), base[:-shift_samples]])

    neg_offset, neg_score = find_offset_between_buffers(base, delayed, sample_rate=sr, hop_length=64, max_frames=500)
    assert abs(neg_offset - (-1.0)) <= 0.016
    assert neg_score > 10.0

    pos_offset, pos_score = find_offset_between_buffers(delayed, base, sample_rate=sr, hop_length=64, max_frames=500)
    assert abs(pos_offset - 1.0) <= 0.016
    assert pos_score > 10.0

    silence = np.zeros(sr * 6, dtype=np.float64)
    nan_offset, nan_score = find_offset_between_buffers(base, silence, sample_rate=sr, hop_length=64, max_frames=500)
    assert math.isnan(nan_offset) and math.isnan(nan_score)

    with pytest.raises(ValueError, match="Not enough audio"):
        find_offset_between_buffers(base[:100], base[:100], sample_rate=sr, hop_length=64)


def test_end_to_end_auto_sync_mux_and_preview(tmp_path: Path) -> None:
    target = tmp_path / "Show - 01 [CR].mkv"
    donor = tmp_path / "Show - 01 [NF].mkv"
    ass_file = tmp_path / "de.ass"
    ass_file.write_text(
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 320\nPlayResY: 180\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,18,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,1,0,2,10,10,10,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Comment: 0,0:00:00.00,0:00:00.00,Default,,0,0,0,,Template comment at zero\n"
        "Dialogue: 0,0:00:00.50,0:00:02.00,Default,,0,0,0,,Clamped intro line\n"
        "Dialogue: 0,0:00:02.00,0:00:09.00,Default,,0,0,0,,Sync test line\n",
        encoding="utf-8",
    )

    _make_synthetic_mkv(target, lead_in_seconds=0.0, include_german=False)
    # Donor has 24-frame (1.001s) lead-in, German track before Japanese track, plus German ASS subtitles.
    _make_synthetic_mkv(donor, lead_in_seconds=24 * 1001 / 24000, include_german=True, ass_path=ass_file)

    opts = MuxOptions(
        tracks=TrackOptions(fill_audio=True, keep_subs_missing_languages=True),
        sync=SyncOptions(auto_sync=True),
    )
    out_mkv = tmp_path / "muxed" / "Show - 01.mkv"
    plan = plan_mux(target, donor=donor, options=opts, outfile=out_mkv)
    assert isinstance(plan, MuxPlan)
    assert plan.sync is not None
    assert plan.sync.status == "matched"
    assert plan.sync.applied_frames == -24
    assert plan.sync.applied_audio_ms == -1001
    assert plan.sync.applied_sub_ms == -1001
    assert plan.sync.reference_audio_language == "ja"
    assert plan.sync.synced_audio_language == "ja"
    planned_sub = next(t for t in plan.tracks if t.kind == "subtitle")
    assert planned_sub.sync_frames == -24
    assert planned_sub.sync_ms == -1001
    assert "shift=-24f" in format_mux_plan(plan)
    assert not out_mkv.exists()

    produced = execute_mux_plan(plan, opts)
    assert produced == out_mkv.resolve() and produced.is_file()

    muxed_info = ParsedFile.from_file(produced)
    muxed_subs = muxed_info.find_tracks(type=TrackType.SUB)
    assert len(muxed_subs) == 1
    assert muxed_subs[0].container_delay == 0

    extracted_ass = tmp_path / "extracted.ass"
    subprocess.run(
        [get_executable("mkvextract"), str(produced), "tracks", f"{muxed_subs[0].index}:{extracted_ass}"],
        check=True,
        capture_output=True,
    )
    extracted_text = extracted_ass.read_text(encoding="utf-8-sig")
    # -24 frames at 24000/1001 fps snaps 0:00:02.00 (frame 48) -> frame 24 (0:00:00.98 midpoint),
    # 0:00:09.00 (frame 216) -> frame 192 (0:00:07.99 midpoint), and clamps 0:00:00.50 -> 0:00:00.00.
    assert "Dialogue: 0,0:00:00.00,0:00:00.98,Default,,0,0,0,,Clamped intro line" in extracted_text
    assert "Dialogue: 0,0:00:00.98,0:00:07.99,Default,,0,0,0,,Sync test line" in extracted_text

    preview_mp4 = tmp_path / "preview.mp4"
    preview = render_mux_preview(
        plan,
        opts,
        output=preview_mp4,
        start_seconds=2.0,
        duration_seconds=5.0,
        height=360,
    )
    assert isinstance(preview, MuxPreviewResult)
    assert preview.output == preview_mp4.resolve() and preview_mp4.is_file()
    assert preview.audio.source == "donor" and preview.audio.final_language == "de"
    assert preview.audio_sync_ms == -1001
    assert preview.sub_sync_ms == -1001
    assert preview.sub_sync_frames == -24
    assert preview.burned_subtitles is True
    assert preview.restyled_subtitles is False

    probed = ParsedFile.from_file(preview_mp4)
    v_tracks = probed.find_tracks(type=TrackType.VIDEO)
    a_tracks = probed.find_tracks(type=TrackType.AUDIO)
    assert len(v_tracks) == 1 and v_tracks[0].codec_name == "h264"
    assert v_tracks[0].raw_ffprobe.pix_fmt == "yuv420p"
    assert len(a_tracks) == 1 and a_tracks[0].codec_name == "aac"

    # Single-file preview (no donor) with subtitle restyling enabled works without mutating Setup or CWD.
    single_opts = MuxOptions(transforms=TransformOptions(restyle_subs=True, restyle_languages=("de",)))
    single_plan = plan_mux(donor, options=single_opts, outfile=tmp_path / "single.mkv")
    assert any(t.kind == "subtitle" and t.will_restyle for t in single_plan.tracks)
    single_preview_mp4 = tmp_path / "single_preview.mp4"
    single_preview = render_mux_preview(
        single_plan,
        single_opts,
        output=single_preview_mp4,
        start_seconds=2.0,
        duration_seconds=4.0,
        height=360,
    )
    assert single_preview.donor is None
    assert single_preview.output == single_preview_mp4.resolve() and single_preview_mp4.is_file()
    assert single_preview.burned_subtitles is True
    assert single_preview.restyled_subtitles is True


def test_manual_sub_sync_ass_shift_fallback_and_attachments(tmp_path: Path) -> None:
    target = tmp_path / "target.mkv"
    donor_base = tmp_path / "donor_base.mkv"
    donor = tmp_path / "donor.mkv"
    _make_synthetic_mkv(target, lead_in_seconds=0.0, include_german=False)
    _make_synthetic_mkv(donor_base, lead_in_seconds=0.0, include_german=False)

    ass_de = tmp_path / "de.ass"
    ass_en = tmp_path / "en.ass"
    ass_body = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 320\nPlayResY: 180\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,18,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,1,0,2,10,10,10,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,Manual shift line\n"
    )
    ass_de.write_text(ass_body, encoding="utf-8")
    ass_en.write_text(ass_body, encoding="utf-8")
    srt_fr = tmp_path / "fr.srt"
    srt_fr.write_text("1\n00:00:01,000 --> 00:00:03,000\nSRT line\n", encoding="utf-8")
    dummy_font = tmp_path / "DummyFont.ttf"
    dummy_font.write_bytes(b"not-a-real-font-but-valid-mkv-attachment")

    mkvmerge = get_executable("mkvmerge")
    subprocess.run(
        [
            mkvmerge,
            "-o",
            str(donor),
            str(donor_base),
            "--language",
            "0:deu",
            str(ass_de),
            "--language",
            "0:eng",
            str(ass_en),
            "--language",
            "0:fra",
            str(srt_fr),
            "--attachment-mime-type",
            "application/x-truetype-font",
            "--attach-file",
            str(dummy_font),
        ],
        check=True,
        capture_output=True,
    )

    # 1) Donor contributes ONLY shifted ASS tracks (no passthrough tracks from donor):
    #    both ASS tracks are batch-extracted & shifted by +24f, and donor's font attachment is preserved.
    ass_only_opts = MuxOptions(
        tracks=TrackOptions(keep_subs_missing_languages=True, remove_unnecessary=True, sub_languages=("de", "en")),
        sync=SyncOptions(sub_sync=1001),
    )
    ass_only_out = tmp_path / "ass_only.mkv"
    ass_only_plan = plan_mux(target, donor=donor, options=ass_only_opts, outfile=ass_only_out)
    ass_subs = [t for t in ass_only_plan.tracks if t.kind == "subtitle"]
    assert len(ass_subs) == 2
    assert all(t.sync_frames == 24 and t.sync_ms == 1001 for t in ass_subs)
    donor_att = next(a for a in ass_only_plan.attachments if a.source == "donor")
    assert donor_att.keep_container_attachments is True and donor_att.container_attachment_count == 1

    produced_ass_only = execute_mux_plan(ass_only_plan, ass_only_opts)
    probed_ass_only = ParsedFile.from_file(produced_ass_only)
    assert probed_ass_only.raw_mkvmerge is not None and len(probed_ass_only.raw_mkvmerge.attachments) == 1
    out_subs = probed_ass_only.find_tracks(type=TrackType.SUB)
    # First subtitle event is shifted to 0:00:01.98 (1980ms) with no extra +1001ms container delay on top.
    assert len(out_subs) == 2 and all(s.container_delay == 1980 for s in out_subs)

    extracted = tmp_path / "manual_shifted.ass"
    subprocess.run(
        [get_executable("mkvextract"), str(produced_ass_only), "tracks", f"{out_subs[0].index}:{extracted}"],
        check=True,
        capture_output=True,
    )
    # +24 frames at 24000/1001 fps shifts frame 24..72 -> frame 48..96 (0:00:01.98..0:00:03.98 midpoint).
    assert "Dialogue: 0,0:00:01.98,0:00:03.98,Default,,0,0,0,,Manual shift line" in extracted.read_text(encoding="utf-8-sig")

    # 2) Non-ASS (SRT) track stays on container delay while ASS tracks use frame shift.
    mixed_opts = MuxOptions(
        tracks=TrackOptions(keep_subs_missing_languages=True, keep_non_english=True),
        sync=SyncOptions(sub_sync=1001),
    )
    mixed_plan = plan_mux(target, donor=donor, options=mixed_opts, outfile=tmp_path / "mixed.mkv")
    by_codec = {t.codec: t for t in mixed_plan.tracks if t.kind == "subtitle"}
    assert by_codec["ass"].sync_frames == 24
    assert by_codec["subrip"].sync_frames is None and by_codec["subrip"].sync_ms == 1001

    # 3) Sub-half-frame manual offset (15ms at 23.976fps) rounds to 0 frames -> falls back to container delay.
    tiny_opts = MuxOptions(
        tracks=TrackOptions(keep_subs_missing_languages=True, sub_languages=("de",)),
        sync=SyncOptions(sub_sync=15),
    )
    tiny_plan = plan_mux(target, donor=donor, options=tiny_opts, outfile=tmp_path / "tiny.mkv")
    tiny_sub = next(t for t in tiny_plan.tracks if t.kind == "subtitle")
    assert tiny_sub.sync_frames is None and tiny_sub.sync_ms == 15

    # 4) Preview with manual sub_sync_override on an ASS track also uses frame shifting.
    preview_out = tmp_path / "override_preview.mp4"
    preview_res = render_mux_preview(
        tiny_plan,
        tiny_opts,
        output=preview_out,
        start_seconds=2.0,
        duration_seconds=4.0,
        sub_sync_override=1001,
        height=360,
    )
    assert preview_res.burned_subtitles is True
    assert preview_res.sub_sync_frames == 24
    assert preview_res.sub_sync_ms == 1001


def test_preview_rejected_sync_allows_reference_sub_and_blocks_source_overwrite(tmp_path: Path) -> None:
    target = tmp_path / "target.mkv"
    donor = tmp_path / "donor.mkv"
    target.touch()
    donor.touch()
    plan = MuxPlan(
        mode="remux",
        target=target,
        donor=donor,
        output=tmp_path / "out.mkv",
        will_overwrite=False,
        chapter_source=target,
        tracks=(
            TrackPlan(
                source="target",
                source_file=target,
                kind="video",
                index=0,
                mkvmerge_id=0,
                relative_index=0,
                codec="h264",
                original_language="und",
                final_language="und",
                original_default=True,
                final_default=True,
                original_forced=False,
                final_forced=False,
                original_hearing_impaired=False,
                final_hearing_impaired=False,
            ),
            TrackPlan(
                source="donor",
                source_file=donor,
                kind="audio",
                index=1,
                mkvmerge_id=1,
                relative_index=0,
                codec="aac",
                original_language="de",
                final_language="de",
                original_default=False,
                final_default=False,
                original_forced=False,
                final_forced=False,
                original_hearing_impaired=False,
                final_hearing_impaired=False,
            ),
            TrackPlan(
                source="target",
                source_file=target,
                kind="subtitle",
                index=2,
                mkvmerge_id=2,
                relative_index=0,
                codec="ass",
                original_language="en",
                final_language="en",
                original_default=True,
                final_default=True,
                original_forced=False,
                final_forced=False,
                original_hearing_impaired=False,
                final_hearing_impaired=False,
            ),
        ),
        sync=SyncPlan(
            mode="auto",
            status="rejected",
            synced_source="donor",
            measured_ms=1001.0,
            standard_score=22.0,
            reason="rejected",
        ),
    )

    from muxtools_styx.preview import _resolve_track_sync

    donor_audio = plan.tracks[1]
    target_sub = plan.tracks[2]
    assert _resolve_track_sync(donor_audio, plan, None, use_measured=True) == 1001
    assert _resolve_track_sync(target_sub, plan, None, use_measured=True) == 0
    assert _resolve_track_sync(donor_audio, plan, 500, use_measured=False) == 500
    assert _resolve_track_sync(target_sub, plan, None, use_measured=False) == 0

    with pytest.raises(ValueError, match="target file"):
        render_mux_preview(plan, output=target, overwrite=True, use_measured=True)
    with pytest.raises(ValueError, match="donor file"):
        render_mux_preview(plan, output=donor, overwrite=True, use_measured=True)


def test_resolve_auto_sync_handles_timestamp_loader_exceptions() -> None:
    ref = _media(Path("target.mkv"), [_Track(0, 0, TrackType.VIDEO, "und", "h264"), _Track(1, 0, TrackType.AUDIO, "jpn", "aac")])
    synced = _media(Path("donor.mkv"), [_Track(0, 0, TrackType.VIDEO, "und", "h264"), _Track(1, 0, TrackType.AUDIO, "jpn", "aac")])

    def synced_fails(parsed: ParsedFile) -> Any:
        if parsed is synced:
            raise RuntimeError("corrupt timestamps")
        return _cfr_timestamps()

    plan = resolve_auto_sync(
        ref,
        synced,
        synced_source="donor",
        _measure=lambda *_a: AudioCorrelation(-1001.0, -1001.0, 20.0),
        _load_timestamps=synced_fails,
    )
    assert plan.status == "matched" and plan.applied_frames == -24

    def both_fail(_parsed: ParsedFile) -> Any:
        raise RuntimeError("unreadable")

    rejected = resolve_auto_sync(
        ref,
        synced,
        synced_source="donor",
        _measure=lambda *_a: AudioCorrelation(-1001.0, -1001.0, 20.0),
        _load_timestamps=both_fail,
    )
    assert rejected.status == "rejected" and "video timestamps" in (rejected.reason or "")


def test_batch_episode_sync_overrides_unblock_rejected_episode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert parse_episode_sync_overrides(["04:-1128", "s01e05:-500,-1001"]) == {
        "04": (-1128, -1128),
        "S01E05": (-500, -1001),
    }
    with pytest.raises(ValueError, match="expected EP:AUDIO_MS"):
        parse_episode_sync_overrides(["04"])
    with pytest.raises(ValueError, match="duplicate"):
        parse_episode_sync_overrides(["04:-100", "04:-200"])

    target_dir = tmp_path / "targets"
    donor_dir = tmp_path / "donors"
    target_dir.mkdir()
    donor_dir.mkdir()
    t1 = target_dir / "Show - 01.mkv"
    t2 = target_dir / "Show - 02.mkv"
    d1 = donor_dir / "Show - 01.mkv"
    d2 = donor_dir / "Show - 02.mkv"
    for p in (t1, t2, d1, d2):
        p.touch()

    def fake_parse(path: Path, *_a: Any, **_k: Any) -> ParsedFile:
        resolved = Path(path).resolve()
        tracks = [_Track(0, 0, TrackType.VIDEO, "und", "h264"), _Track(1, 0, TrackType.AUDIO, "jpn", "aac")]
        if resolved in {d1.resolve(), d2.resolve()}:
            tracks.append(_Track(2, 1, TrackType.AUDIO, "deu", "eac3"))
            tracks.append(_Track(3, 0, TrackType.SUB, "deu", "ass"))
        return _media(resolved, tracks)

    def fake_measure(ref_file: Path, *_a: Any, **_k: Any) -> AudioCorrelation:
        if ref_file.resolve() == t1.resolve():
            return AudioCorrelation(1001.0, 1001.0, 28.0)
        return AudioCorrelation(-1128.0, -1128.0, 30.0)  # -27.05f -> rejected by auto-sync

    monkeypatch.setattr(ParsedFile, "from_file", fake_parse)
    monkeypatch.setattr(sync_module, "measure_audio_offset", fake_measure)
    monkeypatch.setattr(sync_module, "load_video_timestamps", lambda *_a: _cfr_timestamps())
    monkeypatch.setattr(mux_module, "load_video_timestamps", lambda *_a: _cfr_timestamps())

    # Without override, ep 02 is rejected.
    code, out, err = _run_cli(
        monkeypatch,
        capsys,
        [
            "--json",
            "batch",
            str(target_dir),
            "--donor-dir",
            str(donor_dir),
            "--dry-run",
            "--fill-audio",
            "--keep-subs-missing-languages",
            "--auto-sync",
            "--episode-sync=02:-1128,-1128",
            "--out-dir",
            str(tmp_path / "out"),
        ],
    )
    assert code == 0 and err == ""
    preflight = json.loads(out)
    assert preflight["sync_failures"] == []
    assert len(preflight["plans"]) == 2
    ep1_plan, ep2_plan = preflight["plans"]
    assert ep1_plan["sync"]["mode"] == "auto" and ep1_plan["sync"]["status"] == "matched"
    assert ep2_plan["sync"]["mode"] == "manual" and ep2_plan["sync"]["applied_audio_ms"] == -1128
    ep2_sub = next(t for t in ep2_plan["tracks"] if t["kind"] == "subtitle")
    assert ep2_sub["sync_frames"] == -27 and ep2_sub["sync_ms"] == -1128

    # Overriding a rejected episode to 0,0 disables auto-sync for that episode cleanly.
    zero_preflight = process_batch(
        target_dir,
        donor_dir=donor_dir,
        dry_run=True,
        output_dir=tmp_path / "out",
        options=MuxOptions(tracks=TrackOptions(fill_audio=True), sync=SyncOptions(auto_sync=True)),
        episode_sync_overrides={"02": (0, 0)},
    )
    assert isinstance(zero_preflight, BatchPreflight) and zero_preflight.ok
    assert zero_preflight.plans[1].sync is None

    # Unmatched override key fails fast.
    with pytest.raises(ValueError, match="did not match any episode"):
        process_batch(
            target_dir,
            donor_dir=donor_dir,
            dry_run=True,
            output_dir=tmp_path / "out",
            options=MuxOptions(tracks=TrackOptions(fill_audio=True), sync=SyncOptions(auto_sync=True)),
            episode_sync_overrides={"99": (-1128, -1128)},
        )
