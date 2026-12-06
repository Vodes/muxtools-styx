"""Batch discovery, preflight, and sequential mux dispatch.

Preflight is intentionally a value-producing operation.  It does not inspect
media tracks or invoke extraction, and therefore remains safe for ``--dry-run``
and for callers that want to review all collisions before starting a batch.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from muxtools import warn
from pydantic import BaseModel, ConfigDict, Field, field_serializer

from .matching import EpisodeKey, _index_episode_paths, format_episode, match_episode_paths, parse_episode_key, parse_filename, scan_media_files
from .plan import MuxPlan

if TYPE_CHECKING:
    from muxtools import ParsedFile

    from .selection import MuxOptions, Selection


class BatchValidationError(RuntimeError):
    """Raised when preflight finds an unsafe or ambiguous batch."""

    def __init__(self, preflight: BatchPreflight) -> None:
        self.preflight = preflight
        super().__init__(preflight.error_message())


class BatchMatch(BaseModel):
    """One accepted target and optional donor input."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    episode: EpisodeKey
    target: Path
    donor: Path | None = None

    @field_serializer("episode", when_used="json")
    def _serialize_episode(self, episode: EpisodeKey) -> dict[str, int | str | None]:
        return episode.to_dict()

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class BatchPreflight(BaseModel):
    """All match and safety diagnostics collected before muxing starts."""

    model_config = ConfigDict(frozen=True)

    matches: tuple[BatchMatch, ...] = ()
    unmatched_targets: tuple[Path, ...] = ()
    unused_donors: tuple[Path, ...] = ()
    ambiguous_targets: dict[str, tuple[Path, ...]] = Field(default_factory=dict)
    ambiguous_donors: dict[str, tuple[Path, ...]] = Field(default_factory=dict)
    skipped: tuple[Path, ...] = ()
    outputs: tuple[Path, ...] = ()
    output_collisions: tuple[Path, ...] = ()
    parse_failures: tuple[Path, ...] = ()
    sync_failures: tuple[Path, ...] = ()
    plans: tuple[MuxPlan, ...] = ()

    @property
    def ok(self) -> bool:
        unskipped_parse_failures = set(self.parse_failures) - set(self.skipped)
        unskipped_unmatched = set(self.unmatched_targets) - set(self.skipped)
        return not (
            self.ambiguous_targets
            or self.ambiguous_donors
            or self.output_collisions
            or self.sync_failures
            or unskipped_parse_failures
            or unskipped_unmatched
        )

    def error_message(self) -> str:
        problems: list[str] = []
        if self.ambiguous_targets:
            problems.append(f"ambiguous target episodes: {', '.join(sorted(self.ambiguous_targets))}")
        if self.ambiguous_donors:
            problems.append(f"ambiguous donor episodes: {', '.join(sorted(self.ambiguous_donors))}")
        unskipped_parse_failures = [path for path in self.parse_failures if path not in self.skipped]
        if unskipped_parse_failures:
            problems.append(f"unparseable media files: {', '.join(path.name for path in unskipped_parse_failures)}")
        unskipped_unmatched = [path for path in self.unmatched_targets if path not in self.skipped]
        if unskipped_unmatched:
            problems.append(f"unmatched targets: {', '.join(path.name for path in unskipped_unmatched)}")
        if self.output_collisions:
            problems.append(f"output collisions: {', '.join(str(path) for path in self.output_collisions)}")
        if self.sync_failures:
            problems.append(f"auto-sync rejected: {', '.join(path.name for path in self.sync_failures)}")
        return "; ".join(problems) or "batch preflight failed"

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class BatchResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    outputs: tuple[Path, ...] = ()
    skipped: tuple[Path, ...] = ()
    preflight: BatchPreflight | None = Field(default=None, exclude=True)

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


def _as_tuple_map(value: dict[str, list[Path]]) -> dict[str, tuple[Path, ...]]:
    return {key: tuple(paths) for key, paths in value.items()}


def _default_output_path(target: Path, output_dir: Path | None) -> Path:
    return (output_dir / f"{target.stem}.mkv") if output_dir is not None else target.with_suffix(".mkv")


def _discover_batch(
    target_dir: str | Path,
    *,
    donor_dir: str | Path | None = None,
    donor_season: int | None = None,
    target_season: int | None = None,
    ignore_season: bool = False,
    episode_offset: int = 0,
    skip_unmatched: bool = False,
) -> BatchPreflight:
    if donor_season is not None and donor_dir is None:
        raise ValueError("donor_season requires a donor directory")
    if ignore_season and (donor_season is not None or target_season is not None):
        raise ValueError("ignore_season cannot be combined with donor_season or target_season")
    if target_season is not None and target_season < 0:
        raise ValueError("target_season must be non-negative")
    if episode_offset != 0 and donor_dir is None:
        warn("episode_offset is ignored without a donor directory.", preflight_batch)

    target_root = Path(target_dir)
    targets = scan_media_files(target_root)
    donor_root = Path(donor_dir) if donor_dir is not None else None
    donors = scan_media_files(donor_root) if donor_root is not None else []

    if donor_root is None:
        target_index, unknown_targets = _index_episode_paths(targets, season_override=target_season, ignore_season=ignore_season)
        parse_failures = tuple(unknown_targets)
        ambiguous_targets = {key.label(): tuple(paths) for key, paths in target_index.items() if len(paths) > 1}
        matches = tuple(BatchMatch(episode=key, target=paths[0]) for key, paths in target_index.items() if len(paths) == 1)
        unmatched_targets = parse_failures
        ambiguous_donors: dict[str, tuple[Path, ...]] = {}
        unused_donors: tuple[Path, ...] = ()
    else:
        pairs, unused_donor, unmatched_target, ambiguous_donor, ambiguous_target = match_episode_paths(
            donors,
            targets,
            episode_offset,
            donor_season=donor_season,
            target_season=target_season,
            ignore_season=ignore_season,
        )
        matches = tuple(BatchMatch(episode=pair.episode, target=pair.target, donor=pair.donor) for pair in pairs)
        unmatched_targets = tuple(unmatched_target)
        unused_donors = tuple(unused_donor)
        ambiguous_targets = _as_tuple_map(ambiguous_target)
        ambiguous_donors = _as_tuple_map(ambiguous_donor)
        parse_failures = tuple(path for path in unmatched_target if not _has_episode(path))

    skipped = unmatched_targets if skip_unmatched else ()
    return BatchPreflight(
        matches=matches,
        unmatched_targets=unmatched_targets,
        unused_donors=unused_donors,
        ambiguous_targets=ambiguous_targets,
        ambiguous_donors=ambiguous_donors,
        skipped=skipped,
        parse_failures=parse_failures,
    )


def _check_output_collisions(
    matches: tuple[BatchMatch, ...],
    outputs: list[Path],
    *,
    overwrite: bool,
    options: MuxOptions | None = None,
    allow_in_place: bool = False,
) -> tuple[Path, ...]:
    from .mux import can_edit_in_place

    collisions: list[Path] = []
    seen: set[Path] = set()
    for match, output in zip(matches, outputs, strict=True):
        resolved = output.expanduser().resolve()
        target_resolved = match.target.expanduser().resolve()
        donor_resolved = match.donor.expanduser().resolve() if match.donor is not None else None
        in_place = match.target.suffix.casefold() == ".mkv" and (
            (allow_in_place and match.donor is None and resolved == target_resolved)
            or (options is not None and can_edit_in_place(options, match.donor, output, match.target, allow_implicit_in_place=False))
        )
        hits_donor = donor_resolved is not None and resolved == donor_resolved
        hits_target_illegally = resolved == target_resolved and not in_place
        exists_blocked = resolved.exists() and not overwrite and not in_place
        if resolved in seen or hits_donor or hits_target_illegally or exists_blocked:
            collisions.append(output)
        seen.add(resolved)
    return tuple(collisions)


def preflight_batch(
    target_dir: str | Path,
    *,
    donor_dir: str | Path | None = None,
    donor_season: int | None = None,
    target_season: int | None = None,
    ignore_season: bool = False,
    episode_offset: int = 0,
    skip_unmatched: bool = False,
    output_dir: str | Path | None = None,
    output_resolver: Callable[[BatchMatch], Path] | None = None,
    overwrite: bool = False,
    in_place: bool = False,
    options: MuxOptions | None = None,
) -> BatchPreflight:
    """Discover files and validate every match before expensive mux work."""

    if in_place and donor_dir is not None:
        raise ValueError("in_place cannot be used with a donor directory")
    if not in_place and output_dir is not None and output_resolver is not None:
        warn("output_dir is ignored when output_resolver is provided.", preflight_batch)
    preflight = _discover_batch(
        target_dir,
        donor_dir=donor_dir,
        donor_season=donor_season,
        target_season=target_season,
        ignore_season=ignore_season,
        episode_offset=episode_offset,
        skip_unmatched=skip_unmatched,
    )
    if in_place:
        outputs = [match.target for match in preflight.matches]
    else:
        outputs = [
            Path(output_resolver(match))
            if output_resolver is not None
            else _default_output_path(match.target, Path(output_dir) if output_dir is not None else None)
            for match in preflight.matches
        ]
    collisions = _check_output_collisions(preflight.matches, outputs, overwrite=overwrite, options=options, allow_in_place=in_place)
    return preflight.model_copy(update={"outputs": tuple(outputs), "output_collisions": collisions})


def _has_episode(path: Path) -> bool:
    return parse_episode_key(path) is not None


def parse_episode_sync_overrides(specs: Sequence[str]) -> dict[str, tuple[int, int]]:
    """Parse repeatable CLI ``EP:AUDIO_MS[,SUB_MS]`` per-episode sync override strings."""
    parsed: dict[str, tuple[int, int]] = {}
    for raw in specs:
        text = raw.strip()
        if ":" not in text:
            raise ValueError(f"invalid --episode-sync '{raw}': expected EP:AUDIO_MS or EP:AUDIO_MS,SUB_MS")
        ep_part, offset_part = text.split(":", 1)
        key = ep_part.strip().upper()
        if not key:
            raise ValueError(f"invalid --episode-sync '{raw}': episode identifier cannot be empty")
        pieces = [piece.strip() for piece in offset_part.split(",")]
        if len(pieces) == 1:
            try:
                audio_ms = int(pieces[0])
            except ValueError as err:
                raise ValueError(f"invalid --episode-sync '{raw}': sync offset must be an integer (ms)") from err
            sub_ms = audio_ms
        elif len(pieces) == 2:
            try:
                audio_ms = int(pieces[0])
                sub_ms = int(pieces[1])
            except ValueError as err:
                raise ValueError(f"invalid --episode-sync '{raw}': sync offsets must be integers (ms)") from err
        else:
            raise ValueError(f"invalid --episode-sync '{raw}': expected EP:AUDIO_MS or EP:AUDIO_MS,SUB_MS")
        if key in parsed:
            raise ValueError(f"duplicate --episode-sync override for episode '{ep_part.strip()}'")
        parsed[key] = (audio_ms, sub_ms)
    return parsed


def _resolve_episode_sync_overrides(
    matches: tuple[BatchMatch, ...],
    overrides: Mapping[str, tuple[int, int]],
    *,
    episode_padding: int,
) -> dict[Path, tuple[int, int]]:
    resolved: dict[Path, tuple[int, int]] = {}
    for raw_key, offset in overrides.items():
        key = raw_key.strip().upper()
        if not key:
            raise ValueError("episode sync override key cannot be empty")
        hits = [match for match in matches if match.episode.label().upper() == key]
        if not hits:
            hits = [match for match in matches if key in {format_episode(match.episode.number, episode_padding).upper(), str(match.episode.number)}]
        if not hits:
            raise ValueError(f"episode sync override '{raw_key}' did not match any episode in batch")
        if len(hits) > 1:
            labels = ", ".join(match.episode.label() for match in hits)
            raise ValueError(
                f"ambiguous episode sync override '{raw_key}' matched multiple episodes ({labels}); "
                f"include the season (e.g. {hits[0].episode.label()})"
            )
        target = hits[0].target
        if target in resolved:
            raise ValueError(f"multiple episode sync overrides matched episode '{hits[0].episode.label()}'")
        resolved[target] = offset
    return resolved


def process_batch(
    target_dir: str | Path,
    *,
    donor_dir: str | Path | None = None,
    donor_season: int | None = None,
    target_season: int | None = None,
    ignore_season: bool = False,
    supplemental_info: str | None = None,
    donor_supplemental_info: str | None = None,
    episode_offset: int = 0,
    episode_padding: int = 2,
    skip_unmatched: bool = False,
    dry_run: bool = False,
    in_place: bool = False,
    show_name: str | None = None,
    mkv_title: str | None = None,
    output_dir: str | Path | None = None,
    output_resolver: Callable[[BatchMatch, ParsedFile, Selection], Path] | None = None,
    overwrite: bool = False,
    options: MuxOptions | None = None,
    episode_sync_overrides: Mapping[str, tuple[int, int]] | None = None,
    setup_factory: Callable[[BatchMatch, Path], None] | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> BatchResult | BatchPreflight:
    """Preflight and then process accepted pairs sequentially.

    No worker pool is used because muxtools' ``Setup`` is process-wide state.
    """
    from muxtools import ParsedFile

    from .mux import _resolve_setup_tokens, can_edit_in_place, plan_mux, process_mux
    from .selection import MuxOptions, SyncOptions, select_tracks, validate_options

    if episode_padding < 2:
        raise ValueError("episode_padding must be at least 2")
    if in_place and donor_dir is not None:
        raise ValueError("in_place cannot be used with a donor directory")
    if episode_sync_overrides and donor_dir is None:
        raise ValueError("episode_sync_overrides require a donor directory")
    if not in_place and output_dir is not None and output_resolver is not None:
        warn("output_dir is ignored when output_resolver is provided.", process_batch)
    mux_options = options or MuxOptions()
    if in_place and not can_edit_in_place(mux_options, None, Path("dummy.mkv"), Path("dummy.mkv"), allow_implicit_in_place=False):
        raise ValueError("in_place requires fix_tags and/or normalize_track_names without track selection, restyle, or sync policies")
    validate_options(
        mux_options,
        Path(donor_dir) if donor_dir is not None else None,
        donor_supplemental_info=donor_supplemental_info,
        warn_unused=not dry_run,
    )

    preflight = _discover_batch(
        target_dir,
        donor_dir=donor_dir,
        donor_season=donor_season,
        target_season=target_season,
        ignore_season=ignore_season,
        episode_offset=episode_offset,
        skip_unmatched=skip_unmatched,
    )
    if not preflight.ok:
        raise BatchValidationError(preflight)

    resolved_overrides = (
        _resolve_episode_sync_overrides(preflight.matches, episode_sync_overrides, episode_padding=episode_padding) if episode_sync_overrides else {}
    )

    parsed_cache: dict[Path, tuple[ParsedFile, ParsedFile | None, Selection]] = {}
    episode_options: dict[Path, MuxOptions] = {}
    outputs: list[Path] = []
    plans: list[MuxPlan] = []
    total_matches = len(preflight.matches)
    if on_progress is not None:
        on_progress({"event": "preflight_start", "total": total_matches})
    for idx, match in enumerate(preflight.matches, start=1):
        if on_progress is not None:
            on_progress(
                {
                    "event": "preflight_episode_start",
                    "index": idx,
                    "total": total_matches,
                    "episode": match.episode.label(),
                    "target": str(match.target),
                    "donor": None if match.donor is None else str(match.donor),
                }
            )
        override = resolved_overrides.get(match.target)
        match_options = (
            replace(mux_options, sync=SyncOptions(audio_sync=override[0], sub_sync=override[1], auto_sync=False))
            if override is not None
            else mux_options
        )
        episode_options[match.target] = match_options
        target_info = ParsedFile.from_file(match.target, process_batch)
        donor_info = ParsedFile.from_file(match.donor, process_batch) if match.donor else None
        match_warnings: list[str] = []
        selection = select_tracks(
            target_info,
            donor_info,
            match_options,
            target_supplemental_info=supplemental_info,
            donor_supplemental_info=donor_supplemental_info,
            warn_unused=False,
            warnings_out=match_warnings,
        )
        parsed_cache[match.target] = (target_info, donor_info, selection)
        if in_place:
            output = match.target
        elif output_resolver is None:
            output = _default_output_path(match.target, Path(output_dir) if output_dir is not None else None)
        else:
            output = Path(output_resolver(match, target_info, selection))
        outputs.append(output)

        info = parse_filename(match.target)
        ep_str = format_episode(match.episode.number, episode_padding)
        resolved_show = show_name or info.title or match.target.stem
        match_in_place = can_edit_in_place(match_options, match.donor, output, match.target, allow_implicit_in_place=False)
        resolved_title: str | None = None
        if mkv_title is not None:
            resolved_title = _resolve_setup_tokens(mkv_title, show_name=resolved_show, episode=ep_str, clean=True) or None
        elif not match_in_place or match_options.transforms.fix_tags:
            resolved_title = _resolve_setup_tokens("$show$ - $ep$", show_name=resolved_show, episode=ep_str, clean=True) or None

        plan = plan_mux(
            match.target,
            donor=match.donor,
            supplemental_info=supplemental_info,
            donor_supplemental_info=donor_supplemental_info,
            options=match_options,
            outfile=output,
            show_name=resolved_show,
            episode=ep_str,
            overwrite=overwrite,
            allow_implicit_in_place=False,
            explicit_mkv_title=resolved_title,
            check_output_conflicts=False,
            _target_info=target_info,
            _donor_info=donor_info,
            _selection=selection,
            _warn_options=False,
        )
        if match_warnings:
            plan = plan.model_copy(update={"warnings": tuple(dict.fromkeys((*match_warnings, *plan.warnings)))})
        plans.append(plan)
        if on_progress is not None:
            on_progress(
                {
                    "event": "preflight_episode_done",
                    "index": idx,
                    "total": total_matches,
                    "episode": match.episode.label(),
                    "target": str(plan.target),
                    "donor": None if plan.donor is None else str(plan.donor),
                    "output": str(plan.output),
                    "mode": plan.mode,
                    "sync_status": None if plan.sync is None else plan.sync.status,
                }
            )

    collisions = _check_output_collisions(preflight.matches, outputs, overwrite=overwrite, options=mux_options)
    sync_failures = tuple(plan.target for plan in plans if plan.sync is not None and plan.sync.status == "rejected")
    preflight = preflight.model_copy(
        update={
            "outputs": tuple(outputs),
            "output_collisions": collisions,
            "sync_failures": sync_failures,
            "plans": tuple(plans),
        }
    )
    if not preflight.ok:
        raise BatchValidationError(preflight)
    if dry_run:
        return preflight

    multi_season = len({match.episode.season for match in preflight.matches}) > 1
    total = len(preflight.matches)
    if on_progress is not None:
        on_progress({"event": "batch_start", "total": total})
    results: list[Path] = []
    previous_setup = os.environ.get("vof_setup")
    try:
        for idx, (match, plan) in enumerate(zip(preflight.matches, preflight.plans, strict=True), start=1):
            match_in_place = plan.mode == "in_place"
            if not match_in_place:
                if setup_factory is not None:
                    setup_factory(match, plan.output)
                else:
                    from muxtools import Setup

                    ep_str = plan.episode or format_episode(match.episode.number, episode_padding)
                    workdir_name = match.episode.label() if multi_season else ep_str
                    Setup(
                        episode=ep_str,
                        show_name=plan.show_name or match.target.stem,
                        out_dir=str(plan.output.parent),
                        out_name=plan.output.name,
                        mkv_title_naming=mkv_title if mkv_title is not None else "$show$ - $ep$",
                        clean_work_dirs=True,
                        work_dir=str(Path.cwd() / "_workdir" / workdir_name),
                    )
            if on_progress is not None:
                on_progress(
                    {
                        "event": "episode_start",
                        "index": idx,
                        "total": total,
                        "episode": match.episode.label(),
                        "target": str(plan.target),
                        "donor": None if plan.donor is None else str(plan.donor),
                        "output": str(plan.output),
                        "mode": plan.mode,
                    }
                )
            cached = parsed_cache.get(match.target)
            try:
                result = process_mux(
                    plan.target,
                    options=episode_options.get(match.target, mux_options),
                    outfile=plan.output,
                    overwrite=overwrite,
                    _target_info=cached[0] if cached else None,
                    _plan=plan,
                )
            except Exception as error:
                if on_progress is not None:
                    on_progress(
                        {
                            "event": "episode_error",
                            "index": idx,
                            "total": total,
                            "episode": match.episode.label(),
                            "error": str(error),
                        }
                    )
                raise
            resolved_result = Path(result)
            results.append(resolved_result)
            if on_progress is not None:
                on_progress(
                    {
                        "event": "episode_done",
                        "index": idx,
                        "total": total,
                        "episode": match.episode.label(),
                        "output": str(resolved_result.resolve()),
                    }
                )
    finally:
        if previous_setup is None:
            os.environ.pop("vof_setup", None)
        else:
            os.environ["vof_setup"] = previous_setup
    if on_progress is not None:
        on_progress({"event": "batch_done", "total": total, "outputs": [str(path.resolve()) for path in results]})
    return BatchResult(outputs=tuple(results), skipped=preflight.skipped, preflight=preflight)


__all__ = [
    "BatchMatch",
    "BatchPreflight",
    "BatchResult",
    "BatchValidationError",
    "parse_episode_sync_overrides",
    "preflight_batch",
    "process_batch",
]
