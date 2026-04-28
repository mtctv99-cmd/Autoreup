from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class WorkerTypeDefinition:
    name: str
    category: str
    supports_scale: bool = True


WORKER_TYPE_DEFINITIONS: tuple[WorkerTypeDefinition, ...] = (
    WorkerTypeDefinition("job_init", "pipeline"),
    WorkerTypeDefinition("metadata", "pipeline"),
    WorkerTypeDefinition("download", "pipeline"),
    WorkerTypeDefinition("audio_chunk", "pipeline"),
    WorkerTypeDefinition("stt", "pipeline"),
    WorkerTypeDefinition("translate", "pipeline"),
    WorkerTypeDefinition("tts", "pipeline"),
    WorkerTypeDefinition("qc", "pipeline"),
    WorkerTypeDefinition("video_clip", "pipeline"),
    WorkerTypeDefinition("segment_render", "pipeline"),
    WorkerTypeDefinition("merge", "pipeline"),
    WorkerTypeDefinition("publish", "pipeline"),
    WorkerTypeDefinition("watcher", "control"),
    WorkerTypeDefinition("observer", "control"),
    WorkerTypeDefinition("recovery", "control"),
)

WORKER_TYPE_NAMES: tuple[str, ...] = tuple(defn.name for defn in WORKER_TYPE_DEFINITIONS)


def get_worker_type_definition(worker_name: str) -> WorkerTypeDefinition | None:
    for definition in WORKER_TYPE_DEFINITIONS:
        if definition.name == worker_name:
            return definition
    return None
