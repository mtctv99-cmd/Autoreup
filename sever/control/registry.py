from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class WorkerTypeDefinition:
    name: str
    category: str
    supports_scale: bool = True
    default_scale: int = 1


WORKER_TYPE_DEFINITIONS: tuple[WorkerTypeDefinition, ...] = (
    WorkerTypeDefinition("job_init", "pipeline"),
    WorkerTypeDefinition("metadata", "pipeline"),
    WorkerTypeDefinition("download", "pipeline", default_scale=2),
    WorkerTypeDefinition("audio_chunk", "pipeline", default_scale=2),
    WorkerTypeDefinition("stt", "pipeline", default_scale=2),
    WorkerTypeDefinition("translate", "pipeline", default_scale=3),
    WorkerTypeDefinition("tts", "pipeline", default_scale=3),
    WorkerTypeDefinition("overlay_chunk", "pipeline", default_scale=2),
    WorkerTypeDefinition("final_concat", "pipeline"),
    WorkerTypeDefinition("publish", "pipeline", default_scale=2),

    WorkerTypeDefinition("upload_queue", "control"),
    WorkerTypeDefinition("browser_controller", "control"),
    WorkerTypeDefinition("watcher", "control"),
    WorkerTypeDefinition("observer", "control"),
    WorkerTypeDefinition("recovery", "control"),
    WorkerTypeDefinition("telemetry_delivery", "control"),
)

WORKER_TYPE_NAMES: tuple[str, ...] = tuple(defn.name for defn in WORKER_TYPE_DEFINITIONS)


def get_worker_type_definition(worker_name: str) -> WorkerTypeDefinition | None:
    for definition in WORKER_TYPE_DEFINITIONS:
        if definition.name == worker_name:
            return definition
    return None
