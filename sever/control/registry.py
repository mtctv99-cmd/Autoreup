from __future__ import annotations

from dataclasses import dataclass

from sever.config.static import get_overlay_chunk_workers


@dataclass(frozen=True)
class WorkerTypeDefinition:
    name: str
    category: str
    supports_scale: bool = True
    default_scale: int = 1
    singleton: bool = False
    """When True, the worker type may only run a single instance.

    Reconciler/API/process_manager all enforce this invariant. Used for stage
    workers whose work is racy across instances even with inflight claims —
    notably ``publish``, where two instances can simultaneously read
    ``series_episodes_key`` and both upload the same episode.
    """


WORKER_TYPE_DEFINITIONS: tuple[WorkerTypeDefinition, ...] = (
    WorkerTypeDefinition("job_init", "pipeline"),
    WorkerTypeDefinition("metadata", "pipeline"),
    WorkerTypeDefinition("download", "pipeline", default_scale=3),
    WorkerTypeDefinition("watermark", "pipeline", default_scale=3),
    WorkerTypeDefinition("audio_chunk", "pipeline", default_scale=3),
    WorkerTypeDefinition("stt", "pipeline", default_scale=3),
    WorkerTypeDefinition("translate", "pipeline", default_scale=10),
    WorkerTypeDefinition("tts", "pipeline", default_scale=8),
    WorkerTypeDefinition("overlay_chunk", "pipeline", default_scale=get_overlay_chunk_workers()),
    WorkerTypeDefinition("final_concat", "pipeline", default_scale=1),
    WorkerTypeDefinition("publish", "pipeline", supports_scale=False, default_scale=1, singleton=True),

    WorkerTypeDefinition("upload_queue", "control"),
    WorkerTypeDefinition("browser_controller", "control"),
    WorkerTypeDefinition("watcher", "control"),
    WorkerTypeDefinition("observer", "control"),
    WorkerTypeDefinition("recovery", "control", supports_scale=False, default_scale=1, singleton=True),
    WorkerTypeDefinition("telemetry_delivery", "control"),
    WorkerTypeDefinition("thumbnail", "control", default_scale=1),
)

WORKER_TYPE_NAMES: tuple[str, ...] = tuple(defn.name for defn in WORKER_TYPE_DEFINITIONS)


def get_worker_type_definition(worker_name: str) -> WorkerTypeDefinition | None:
    for definition in WORKER_TYPE_DEFINITIONS:
        if definition.name == worker_name:
            return definition
    return None


def is_singleton_worker(worker_name: str) -> bool:
    """Return True when *worker_name* must run as a single instance only."""
    defn = get_worker_type_definition(worker_name)
    return defn is not None and defn.singleton


class SingletonScaleViolation(ValueError):
    """Raised when a caller attempts to scale a singleton worker beyond 1.

    Carries the offending ``worker_name`` and ``desired_scale`` for callers
    that want to surface the values in error responses.
    """

    def __init__(self, worker_name: str, desired_scale: int) -> None:
        self.worker_name = worker_name
        self.desired_scale = desired_scale
        super().__init__(
            f"Worker {worker_name!r} is a singleton: desired_scale must be 0 or 1, got {desired_scale}"
        )


def enforce_singleton_scale(worker_name: str, desired_scale: int) -> None:
    """Raise :class:`SingletonScaleViolation` if scaling a singleton above 1."""
    if is_singleton_worker(worker_name) and desired_scale > 1:
        raise SingletonScaleViolation(worker_name, desired_scale)
