from .batch import BatchMatch, BatchPreflight, BatchResult, preflight_batch, process_batch
from .cli import main
from .mux import execute_mux_plan, plan_mux, process_mux
from .plan import AttachmentPlan, MuxPlan, SyncPlan, TrackPlan
from .preview import MuxPreviewResult, render_mux_preview
from .selection import MuxOptions, SyncOptions, TrackOptions, TransformOptions
from .sync import KNOWN_FRAME_OFFSETS, SyncRejectedError, resolve_auto_sync, resolve_sync_plan

__version__: str
__version_tuple__: tuple[int | str, ...]

try:
    from ._version import __version__, __version_tuple__
except ImportError:
    __version__ = "0.0.0+unknown"
    __version_tuple__ = (0, 0, 0, "+unknown")

__all__ = [
    "KNOWN_FRAME_OFFSETS",
    "AttachmentPlan",
    "BatchMatch",
    "BatchPreflight",
    "BatchResult",
    "MuxOptions",
    "MuxPlan",
    "MuxPreviewResult",
    "SyncOptions",
    "SyncPlan",
    "SyncRejectedError",
    "TrackOptions",
    "TrackPlan",
    "TransformOptions",
    "execute_mux_plan",
    "main",
    "plan_mux",
    "preflight_batch",
    "process_batch",
    "process_mux",
    "render_mux_preview",
    "resolve_auto_sync",
    "resolve_sync_plan",
]
