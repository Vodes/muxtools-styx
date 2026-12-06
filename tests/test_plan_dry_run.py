from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from muxtools import AudioFormat, ParsedFile, TrackInfo, TrackType
from muxtools.utils.log import logger as muxtools_logger

from muxtools_styx import cli
from muxtools_styx import mux as mux_module
from muxtools_styx.batch import BatchPreflight, preflight_batch, process_batch
from muxtools_styx.mux import execute_mux_plan, plan_mux
from muxtools_styx.plan import MuxPlan
from muxtools_styx.selection import MuxOptions, SyncOptions, TrackOptions, TransformOptions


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
        return {"aac": AudioFormat.AAC, "flac": AudioFormat.FLAC}.get(self.codec_name)


def _media(source: Path, tracks: list[_Track], *, attachment_count: int = 0) -> ParsedFile:
    return cast(
        ParsedFile,
        SimpleNamespace(
            source=source.resolve(),
            tracks=tracks,
            container_info=SimpleNamespace(raw_mkvmerge=SimpleNamespace(properties=SimpleNamespace(muxing_application="libebml"))),
            raw_ffprobe=None,
            raw_mkvmerge=SimpleNamespace(attachments=[object() for _ in range(attachment_count)]),
            find_tracks=lambda *, type: [cast(TrackInfo, t) for t in tracks if t.type == type],
        ),
    )


def _default_tracks() -> list[_Track]:
    return [
        _Track(0, 0, TrackType.VIDEO, "und", codec_name="h264"),
        _Track(1, 0, TrackType.AUDIO, "ja", codec_name="aac", channels=2),
        _Track(2, 0, TrackType.SUB, "en", codec_name="ass", title="Full"),
    ]


def _forbid_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("mux", "edit_metadata_in_place", "transform_planned_subtitles", "build_mux_inputs_from_plan"):
        monkeypatch.setattr(mux_module, name, lambda *_a, _name=name, **_k: pytest.fail(f"{_name}() must not run during dry-run"))


def _run_cli(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, str, str]:
    monkeypatch.setattr(muxtools_logger, "handlers", list(muxtools_logger.handlers))
    monkeypatch.setattr(sys, "argv", ["muxtools-styx", *argv])
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    captured = capsys.readouterr()
    assert isinstance(exc_info.value.code, int)
    return exc_info.value.code, captured.out, captured.err


def test_dry_run_is_zero_write_for_mux_and_batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("vof_setup", '{"sentinel":1}')
    _forbid_execution(monkeypatch)

    target_dir = tmp_path / "targets"
    target_dir.mkdir()
    ep1 = target_dir / "Show - 01.mkv"
    ep1.touch()
    out_dir = tmp_path / "never_created"
    monkeypatch.setattr(ParsedFile, "from_file", lambda path, *_a: _media(Path(path), _default_tracks()))

    code, out, err = _run_cli(
        monkeypatch,
        capsys,
        [
            "--json",
            "mux",
            str(ep1),
            "--dry-run",
            "--restyle-subs",
            "--fix-tags",
            "--normalize-track-names",
            "--remove-unnecessary",
            "--out-dir",
            str(out_dir),
        ],
    )
    assert code == 0 and err == ""
    plan = MuxPlan.model_validate(json.loads(out))
    assert plan.mode == "remux"
    assert plan.output == (out_dir / "Show - 01 (premux).mkv").resolve()

    code, out, err = _run_cli(
        monkeypatch,
        capsys,
        ["--json", "batch", str(target_dir), "--dry-run", "--restyle-subs", "--fix-tags", "--out-dir", str(out_dir)],
    )
    assert code == 0 and err == ""
    preflight = BatchPreflight.model_validate(json.loads(out))
    assert len(preflight.plans) == 1
    assert not out_dir.exists()
    assert not (tmp_path / "_workdir").exists()
    assert os.environ["vof_setup"] == '{"sentinel":1}'


def test_plan_captures_track_diffs_restyle_attachments_overwrite_and_warnings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "Show - 01 [CR].mkv"
    donor = tmp_path / "Show - 01 [AMZN].mkv"
    existing_out = tmp_path / "out.mkv"
    for p in (target, donor, existing_out):
        p.touch()

    media_map = {
        target.resolve(): _media(
            target,
            [
                _Track(0, 0, TrackType.VIDEO, "und", codec_name="h264"),
                _Track(1, 0, TrackType.AUDIO, "jpn", codec_name="aac", channels=2),
                _Track(2, 0, TrackType.SUB, "eng", codec_name="ass", title="Full Subtitles"),
                _Track(3, 1, TrackType.SUB, "deu", codec_name="subrip", title="German"),
                _Track(4, 2, TrackType.SUB, "fra", codec_name="ass", title="French"),
            ],
            attachment_count=3,
        ),
        donor.resolve(): _media(
            donor,
            [
                _Track(0, 0, TrackType.VIDEO, "und", codec_name="h264"),
                _Track(1, 0, TrackType.AUDIO, "eng", codec_name="aac", channels=2),
                _Track(2, 0, TrackType.SUB, "eng", codec_name="ass", title="Signs & Songs", is_forced=True),
            ],
            attachment_count=2,
        ),
    }
    monkeypatch.setattr(ParsedFile, "from_file", lambda path, *_a: media_map[Path(path).resolve()])

    options = MuxOptions(
        tracks=TrackOptions(fill_audio=True, remove_unnecessary=True, audio_languages=("ja", "en"), sub_languages=("en", "de")),
        transforms=TransformOptions(restyle_subs=True, restyle_languages=("en", "de"), fix_tags=True, normalize_track_names=True, tpp=True),
        sync=SyncOptions(audio_sync=150, sub_sync=-25),
    )
    plan = plan_mux(
        target, donor=donor, options=options, outfile=existing_out, mkv_title="$show$ - $ep$", show_name="Show", episode="01", overwrite=True
    )

    assert plan.mode == "remux" and plan.will_overwrite and plan.mkv_title == "Show - 01"
    by_key = {(t.source, t.index): t for t in plan.tracks}
    assert by_key[("donor", 1)].final_title == "English 2.0 (Amazon)" and by_key[("donor", 1)].sync_ms == 150
    assert by_key[("target", 2)].will_restyle and by_key[("target", 2)].final_language == "en"
    assert not by_key[("target", 3)].will_restyle and by_key[("target", 3)].restyle_skipped_reason == "unsupported codec (subrip)"
    assert by_key[("donor", 2)].will_restyle and by_key[("donor", 2)].final_forced and by_key[("donor", 2)].sync_ms == -25
    assert ("target", 4) in {(t.source, t.index) for t in plan.dropped_tracks}
    assert {(a.source, a.container_attachment_count, a.keep_container_attachments) for a in plan.attachments} == {
        ("target", 3, False),
        ("donor", 2, False),
    }
    assert any("TPP is not implemented" in w for w in plan.warnings)
    assert any("Restyling is unsupported for subrip" in w for w in plan.warnings)
    assert MuxPlan.model_validate(plan.to_dict()) == plan

    # execute_mux_plan respects overwrite=False even when output exists.
    with pytest.raises(FileExistsError):
        execute_mux_plan(plan.model_copy(update={"will_overwrite": False}), options)


def test_batch_in_place_and_invalid_combinations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.chdir(tmp_path)
    target_dir = tmp_path / "targets"
    donor_dir = tmp_path / "donors"
    target_dir.mkdir()
    donor_dir.mkdir()
    ep1 = target_dir / "Show - 01.mkv"
    ep1.touch()
    monkeypatch.setattr(ParsedFile, "from_file", lambda path, *_a: _media(Path(path), _default_tracks()))

    assert preflight_batch(target_dir, in_place=True).ok

    code, out, _ = _run_cli(monkeypatch, capsys, ["--json", "batch", str(target_dir), "--in-place", "--fix-tags", "--dry-run"])
    assert code == 0
    preflight = BatchPreflight.model_validate(json.loads(out))
    assert preflight.outputs == (ep1,) and preflight.plans[0].mode == "in_place"

    edited: list[Path] = []
    monkeypatch.setattr(mux_module, "edit_metadata_in_place", lambda path, *_a, **_k: edited.append(path) or path)
    result = process_batch(target_dir, in_place=True, options=MuxOptions(transforms=TransformOptions(fix_tags=True)))
    assert not isinstance(result, BatchPreflight) and edited == [ep1.resolve()]
    assert not (tmp_path / "_workdir").exists()

    for bad_args in (
        ["batch", str(target_dir), "--in-place", "--fix-tags", "--out-dir", str(tmp_path / "out")],
        ["batch", str(target_dir), "--in-place", "--fix-tags", "--donor-dir", str(donor_dir)],
        ["batch", str(target_dir), "--in-place", "--fix-tags", "--restyle-subs"],
    ):
        code, _, err = _run_cli(monkeypatch, capsys, ["--json", *bad_args])
        assert code == 1 and json.loads(err)["error"]["code"] == "ValueError"


def test_batch_validation_error_json_embeds_preflight_and_plans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target_dir = tmp_path / "targets"
    out_dir = tmp_path / "out"
    target_dir.mkdir()
    out_dir.mkdir()
    ep1 = target_dir / "Show - 01.mkv"
    ncop = target_dir / "NCOP.mkv"
    ep1.touch()
    ncop.touch()
    monkeypatch.setattr(ParsedFile, "from_file", lambda path, *_a: _media(Path(path), _default_tracks()))

    code, _, err = _run_cli(monkeypatch, capsys, ["--json", "batch", str(target_dir), "--dry-run", "--out-dir", str(out_dir)])
    assert code == 1
    payload = json.loads(err)["error"]
    assert payload["code"] == "BatchValidationError"
    assert payload["preflight"]["parse_failures"] == [str(ncop)]

    ncop.unlink()
    (out_dir / "Show - 01 (premux).mkv").touch()
    code, _, err = _run_cli(monkeypatch, capsys, ["--json", "batch", str(target_dir), "--dry-run", "--out-dir", str(out_dir)])
    assert code == 1
    payload = json.loads(err)["error"]
    assert payload["preflight"]["output_collisions"] == [str((out_dir / "Show - 01 (premux).mkv").resolve())]
    assert len(payload["preflight"]["plans"]) == 1


def test_progress_json_streams_resolved_events_without_polluting_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    target_dir = tmp_path / "targets"
    target_dir.mkdir()
    ep1 = target_dir / "Show - 01.mkv"
    ep1.touch()
    monkeypatch.setattr(ParsedFile, "from_file", lambda path, *_a: _media(Path(path), _default_tracks()))
    monkeypatch.setattr(mux_module, "edit_metadata_in_place", lambda path, *_a, **_k: path)

    code, out, err = _run_cli(monkeypatch, capsys, ["--json", "batch", str(target_dir), "--in-place", "--fix-tags", "--dry-run", "--progress-json"])
    assert code == 0
    assert BatchPreflight.model_validate(json.loads(out)).ok
    dry_batch_events = [json.loads(line)["progress"] for line in err.splitlines() if line.strip().startswith('{"progress":')]
    assert [e["event"] for e in dry_batch_events] == ["preflight_start", "preflight_episode_start", "preflight_episode_done"]
    assert dry_batch_events[1]["index"] == 1 and dry_batch_events[1]["total"] == 1
    assert dry_batch_events[2]["output"] == str(ep1.resolve()) and dry_batch_events[2]["mode"] == "in_place"

    code, out, err = _run_cli(monkeypatch, capsys, ["--json", "mux", str(ep1), "--fix-tags", "--dry-run", "--progress-json"])
    assert code == 0
    assert MuxPlan.model_validate(json.loads(out)).mode == "in_place"
    dry_single_events = [json.loads(line)["progress"] for line in err.splitlines() if line.strip().startswith('{"progress":')]
    assert [e["event"] for e in dry_single_events] == ["preflight_start", "preflight_episode_start", "preflight_episode_done"]

    code, out, err = _run_cli(monkeypatch, capsys, ["--json", "batch", str(target_dir), "--in-place", "--fix-tags", "--progress-json"])
    assert code == 0
    assert json.loads(out) == {"outputs": [str(ep1.resolve())], "skipped": []}
    events = [json.loads(line)["progress"] for line in err.splitlines() if line.strip().startswith('{"progress":')]
    assert [e["event"] for e in events] == [
        "preflight_start",
        "preflight_episode_start",
        "preflight_episode_done",
        "batch_start",
        "episode_start",
        "episode_done",
        "batch_done",
    ]

    code, out, err = _run_cli(monkeypatch, capsys, ["--json", "mux", str(ep1), "--fix-tags", "--progress-json"])
    assert code == 0
    assert json.loads(out) == {"output": str(ep1.resolve())}
    events = [json.loads(line)["progress"] for line in err.splitlines() if line.strip().startswith('{"progress":')]
    assert [e["event"] for e in events] == [
        "preflight_start",
        "preflight_episode_start",
        "preflight_episode_done",
        "episode_start",
        "episode_done",
    ]
    assert events[3]["output"] == str(ep1.resolve()) and events[3]["mode"] == "in_place"


def test_audit_regressions_preflight_unskipped_unmatched_and_overwrite_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ep1 = tmp_path / "ep01.mkv"
    ep2 = tmp_path / "ep02.mkv"
    bad = tmp_path / "bad.mkv"
    preflight = BatchPreflight(unmatched_targets=(ep1, ep2), skipped=(bad,))
    assert not preflight.ok
    assert "ep01.mkv" in preflight.error_message() and "ep02.mkv" in preflight.error_message()

    target = tmp_path / "target.mkv"
    out = tmp_path / "out.mkv"
    target.touch()
    out.write_bytes(b"original")
    monkeypatch.setattr(ParsedFile, "from_file", lambda path, *_a: _media(Path(path), _default_tracks()))
    plan = plan_mux(target, options=MuxOptions(transforms=TransformOptions(fix_tags=True)), outfile=out, overwrite=True)

    def failing_mux(*_args: Any, outfile: Path, **_kwargs: Any) -> Path:
        outfile.write_bytes(b"partial")
        raise RuntimeError("mkvmerge failed")

    monkeypatch.setattr(mux_module, "mux", failing_mux)
    monkeypatch.setenv("vof_setup", '{"sentinel":1}')
    with pytest.raises(RuntimeError, match="mkvmerge failed"):
        execute_mux_plan(plan, MuxOptions(transforms=TransformOptions(fix_tags=True)))

    tmp_out = out.with_name(f".{out.stem}.muxtools-styx-tmp{out.suffix}")
    assert not tmp_out.exists()
    assert out.read_bytes() == b"original"
    assert os.environ.get("vof_setup") == '{"sentinel":1}'
