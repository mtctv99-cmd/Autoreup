from __future__ import annotations

import json
from pathlib import Path

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.keys import chunk_key, job_key, lang_field, segment_key
from sever.core.stage_readiness import (
    build_queue_payload_for_stage,
    check_stage_readiness,
    choose_artifact_resume_target,
)
from sever.tests.test_blackboard import _FakeRedis


@pytest.mark.asyncio
async def test_publish_readiness_allows_empty_target_channels_json(tmp_path: Path) -> None:
    redis = _FakeRedis()
    blackboard = BlackboardClient(redis)
    final_video = tmp_path / "final.mp4"
    final_video.write_bytes(b"video")
    await blackboard.set_job_fields(
        "job-empty-upload",
        {
            "final_concat_state": "done",
            "final_video_path": str(final_video),
            "target_channels": json.dumps([]),
        },
    )

    readiness = await check_stage_readiness(blackboard, "job-empty-upload", "publish")

    assert readiness.ready is True


@pytest.mark.asyncio
async def test_th_overlay_readiness_requires_th_tts_artifact(tmp_path: Path) -> None:
    redis = _FakeRedis()
    blackboard = BlackboardClient(redis)
    video = tmp_path / "source.mp4"
    vi_audio = tmp_path / "vi.mp3"
    video.write_bytes(b"video")
    vi_audio.write_bytes(b"audio")
    await redis.hset(job_key("job-1"), mapping={"total_chunks": "1", "watermark_state": StageState.DONE.value})
    await redis.hset(
        chunk_key("job-1", 0),
        mapping={"total_segments": "1", "video_chunk_path": str(video)},
    )
    await redis.hset(
        segment_key("job-1", 0, 0),
        mapping={
            "tts_state": StageState.DONE.value,
            "audio_path": str(vi_audio),
            "tts_duration_ms": "1000",
        },
    )

    readiness = await check_stage_readiness(
        blackboard, "job-1", "overlay_chunk:th", chunk_index=0,
    )

    assert not readiness.ready
    assert readiness.missing == ("chunk:0:segment:0:tts_state:th",)


@pytest.mark.asyncio
async def test_tts_segment_ready_with_translated_text_while_job_translate_not_done(tmp_path) -> None:
    """A TTS segment that already carries translated text is ready even when
    the job-level translate_state is not done — the job-scoped translate worker
    emits segments incrementally during its run."""
    redis = _FakeRedis()
    blackboard = BlackboardClient(redis)
    await redis.hset(job_key("job-1"), mapping={"output_dir": str(tmp_path)})
    await redis.hset(chunk_key("job-1", 0), mapping={"total_segments": "1"})
    await redis.hset(segment_key("job-1", 0, 0), mapping={"translated": "xin chào"})

    readiness = await check_stage_readiness(
        blackboard, "job-1", "tts", chunk_index=0, segment_index=0
    )

    assert readiness.ready is True


@pytest.mark.asyncio
async def test_tts_segment_not_ready_without_translated_text(tmp_path) -> None:
    """Without translated text the segment is not ready for TTS regardless of
    the job-level translate_state."""
    redis = _FakeRedis()
    blackboard = BlackboardClient(redis)
    await redis.hset(
        job_key("job-1"),
        mapping={"output_dir": str(tmp_path), "translate_state": StageState.DONE.value},
    )
    await redis.hset(chunk_key("job-1", 0), mapping={"total_segments": "1"})
    await redis.hset(segment_key("job-1", 0, 0), mapping={"tts_state": StageState.FAILED.value})

    readiness = await check_stage_readiness(
        blackboard, "job-1", "tts", chunk_index=0, segment_index=0
    )

    assert not readiness.ready
    assert "translated" in readiness.missing
    assert "translate_state" not in readiness.missing


@pytest.mark.asyncio
async def test_overlay_chunk_not_ready_until_every_tts_path_exists(tmp_path) -> None:
    redis = _FakeRedis()
    blackboard = BlackboardClient(redis)
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video")
    await redis.hset(job_key("job-1"), mapping={"total_chunks": "1", "video_path": str(video), "watermark_state": StageState.DONE.value})
    await redis.hset(
        chunk_key("job-1", 0),
        mapping={"total_segments": "2", "segments": json.dumps([{}, {}]), "video_chunk_path": str(video)},
    )
    audio = tmp_path / "seg0.mp3"
    audio.write_bytes(b"audio")
    await redis.hset(
        segment_key("job-1", 0, 0),
        mapping={"tts_state": StageState.DONE.value, "audio_path": str(audio), "tts_duration_ms": "1000"},
    )
    await redis.hset(segment_key("job-1", 0, 1), mapping={"tts_state": StageState.DONE.value, "tts_duration_ms": "1000"})

    readiness = await check_stage_readiness(blackboard, "job-1", "overlay_chunk", chunk_index=0)

    assert not readiness.ready
    assert "chunk:0:segment:1:audio_path" in readiness.missing


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["vi", "en"])
@pytest.mark.parametrize("final_state", [None, "pending", "running", "retry_scheduled", "failed", "done"])
async def test_publish_requires_requested_language_final_done(tmp_path, language, final_state):
    redis = _FakeRedis()
    blackboard = BlackboardClient(redis)
    final = tmp_path / "final.mp4"
    final.write_bytes(b"final")
    sibling = "en" if language == "vi" else "vi"
    fields = {
        lang_field("final_video_path", language): str(final),
        lang_field("final_video_path", sibling): str(final),
        lang_field("final_concat_state", sibling): "done",
    }
    state_field = lang_field("final_concat_state", language)
    if final_state is not None:
        fields[state_field] = final_state
    await blackboard.set_job_fields("j", fields)

    readiness = await check_stage_readiness(blackboard, "j", f"publish:{language}")
    target = await choose_artifact_resume_target(
        redis, job_id="j", current_stage="publish", language=language,
    )

    assert readiness.ready is (final_state == "done")
    assert readiness.missing == (() if final_state == "done" else (state_field,))
    assert target.stage == ("publish" if final_state == "done" else "final_concat")
    assert target.scope == "job"


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["vi", "en"])
async def test_legacy_false_option_cannot_publish_unfinished_final(tmp_path, language):
    redis = _FakeRedis()
    final = tmp_path / "final.mp4"
    final.write_bytes(b"final")
    await BlackboardClient(redis).set_job_fields("j", {
        lang_field("final_video_path", language): str(final),
        lang_field("final_concat_state", language): "failed",
    })

    target = await choose_artifact_resume_target(
        redis, job_id="j", current_stage="final_concat", language=language,
        require_final_done_for_publish=False,
    )

    assert (target.stage, target.scope) == ("final_concat", "job")


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["vi", "en"])
@pytest.mark.parametrize("artifact", ["no_path", "missing_file", "directory"])
async def test_done_publish_requires_actual_own_final_file(tmp_path, language, artifact):
    redis = _FakeRedis()
    blackboard = BlackboardClient(redis)
    sibling = "en" if language == "vi" else "vi"
    sibling_final = tmp_path / "sibling.mp4"
    sibling_final.write_bytes(b"sibling")
    path_field = lang_field("final_video_path", language)
    fields = {
        lang_field("final_concat_state", language): "done",
        lang_field("final_concat_state", sibling): "done",
        lang_field("final_video_path", sibling): str(sibling_final),
    }
    if artifact != "no_path":
        fields[path_field] = str(tmp_path if artifact == "directory" else tmp_path / "missing.mp4")
    await blackboard.set_job_fields("j", fields)

    readiness = await check_stage_readiness(blackboard, "j", f"publish:{language}")
    target = await choose_artifact_resume_target(
        redis, job_id="j", current_stage="publish", language=language,
        require_final_done_for_publish=True,
    )

    assert not readiness.ready
    assert readiness.missing == (path_field,)
    assert (target.stage, target.scope) == ("download", "job")


@pytest.mark.asyncio
@pytest.mark.parametrize("base_ready", [True, False])
async def test_explicit_publish_vi_uses_base_fields_and_ignores_vi_suffix(tmp_path, base_ready):
    redis = _FakeRedis()
    blackboard = BlackboardClient(redis)
    final = tmp_path / "final.mp4"
    final.write_bytes(b"final")
    fields = {
        "final_concat_state:vi": "failed" if base_ready else "done",
        "final_video_path:vi": str(tmp_path / "missing.mp4") if base_ready else str(final),
    }
    if base_ready:
        fields.update({"final_concat_state": "done", "final_video_path": str(final)})
    await blackboard.set_job_fields("j", fields)

    bare = await check_stage_readiness(blackboard, "j", "publish")
    explicit = await check_stage_readiness(blackboard, "j", "publish:vi")
    target = await choose_artifact_resume_target(redis, job_id="j", current_stage="publish:vi")

    assert bare == explicit
    assert explicit.ready is base_ready
    assert explicit.missing == (() if base_ready else ("final_concat_state", "final_video_path"))
    assert target.stage == ("publish" if base_ready else "download")
    assert target.source_stage == "publish:vi"


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["vi", "en"])
@pytest.mark.parametrize("source_exists,segment_exists", [(True, True), (True, False), (False, True), (False, False)])
async def test_missing_final_never_retains_publish(tmp_path, language, source_exists, segment_exists):
    redis = _FakeRedis()
    fields = {lang_field("translate_state", language): "done"}
    if source_exists:
        source = tmp_path / "source.mp4"
        source.write_bytes(b"source")
        fields["video_path"] = str(source)
    await BlackboardClient(redis).set_job_fields("j", fields)
    if segment_exists:
        await redis.hset(segment_key("j", 0, 0), mapping={"translated": "text"})

    target = await choose_artifact_resume_target(
        redis, job_id="j", current_stage="publish", language=language,
        chunk_index=0, segment_index=0,
    )

    assert (target.stage, target.scope) == ("final_concat" if source_exists else "download", "job")
    assert target.source_stage == "publish"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage,scope", [("tts", "segment"), ("overlay_chunk", "chunk"), ("final_concat", "job")])
async def test_segment_record_does_not_change_selected_stage_scope(tmp_path, stage, scope):
    redis = _FakeRedis()
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    await BlackboardClient(redis).set_job_fields("j", {
        "video_path": str(source), "translate_state:en": "done",
    })
    await redis.hset(segment_key("j", 0, 0), mapping={"translated_en": "text"})

    target = await choose_artifact_resume_target(
        redis, job_id="j", current_stage=stage, language="en", chunk_index=0, segment_index=0,
    )

    assert (target.stage, target.scope) == (stage, scope)


@pytest.mark.asyncio
async def test_stt_resume_selects_job_translate_and_discards_stale_granular_identity(tmp_path):
    redis = _FakeRedis()
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    await BlackboardClient(redis).set_job_fields("j", {"video_path": str(source)})
    await redis.hset(chunk_key("j", 0), mapping={"stt_state": "done"})

    target = await choose_artifact_resume_target(
        redis, job_id="j", current_stage="publish", language="en", chunk_index=0, segment_index=2,
    )
    payload = build_queue_payload_for_stage(
        target.stage, job_id="j", chunk_index=0, segment_index=2,
        item_id=f"{segment_key('j', 0, 2)}:en", language="en",
    )

    assert (target.stage, target.scope) == ("translate", "job")
    assert payload == {"job_id": "j", "item_id": "j:translate", "language": "vi"}


@pytest.mark.parametrize("stage", ["tts", "overlay_chunk", "final_concat", "publish"])
@pytest.mark.parametrize("language", ["vi", " EN "])
def test_queue_payload_rebuilds_identity_once_from_stage_scope(stage, language):
    lang = language.strip().lower()
    expected = {"job_id": "j", "item_id": f"j:{lang}", "language": lang}
    if stage in {"tts", "overlay_chunk"}:
        expected.update({"chunk_index": 2, "item_id": f"{chunk_key('j', 2)}:{lang}"})
    if stage == "tts":
        expected.update({"segment_index": 3, "item_id": f"{segment_key('j', 2, 3)}:{lang}"})

    payload = build_queue_payload_for_stage(
        stage, job_id="j", chunk_index=2, segment_index=3,
        item_id=f"stale:chunk:99:segment:99:{lang}:{lang}", language=language,
    )

    assert payload == expected
    assert build_queue_payload_for_stage(stage, **payload) == expected


@pytest.mark.parametrize("stage", ["translate", "translate:th"])
@pytest.mark.parametrize("language", [None, "en"])
def test_translate_payload_is_canonical_job_scope(stage, language):
    payload = build_queue_payload_for_stage(
        stage, job_id="j", chunk_index=2, segment_index=3,
        item_id=f"{segment_key('j', 2, 3)}:en:en", language=language,
    )

    assert payload == {"job_id": "j", "item_id": "j:translate", "language": "vi"}
    assert build_queue_payload_for_stage(stage, **payload) == payload


@pytest.mark.parametrize("stage,kwargs,expected", [
    ("download", {"chunk_index": 2, "segment_index": 3, "language": "en"}, {"job_id": "j", "item_id": "j"}),
    ("stt", {"chunk_index": "2", "segment_index": 3}, {"job_id": "j", "item_id": chunk_key("j", 2), "chunk_index": 2}),
    ("publish: EN ", {}, {"job_id": "j", "item_id": "j:en", "language": "en"}),
    ("publish:th", {"language": "en"}, {"job_id": "j", "item_id": "j:en", "language": "en"}),
])
def test_payload_uses_stage_language_and_canonical_scope_fields(stage, kwargs, expected):
    assert build_queue_payload_for_stage(stage, job_id="j", item_id="stale", **kwargs) == expected


@pytest.mark.parametrize("stage,kwargs", [
    ("stt", {}), ("overlay_chunk", {}), ("tts", {"chunk_index": 0}), ("tts", {"segment_index": 0}),
])
def test_queue_payload_rejects_missing_required_scope_indexes(stage, kwargs):
    with pytest.raises(ValueError):
        build_queue_payload_for_stage(stage, job_id="j", **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["overlay_chunk:vi", "final_concat:vi"])
@pytest.mark.parametrize("base_done", [True, False])
async def test_explicit_vi_upstream_readiness_uses_base_artifacts(tmp_path, stage, base_done):
    redis = _FakeRedis()
    blackboard = BlackboardClient(redis)
    video = tmp_path / "video.mp4"
    audio = tmp_path / "audio.mp3"
    video.write_bytes(b"video")
    audio.write_bytes(b"audio")
    await blackboard.set_job_fields("j", {"num_chunks": "1", "watermark_state": "done"})
    await redis.hset(chunk_key("j", 0), mapping={
        "total_segments": "1", "video_chunk_path": str(video),
        "overlay_chunk_state": "done" if base_done else "running",
        "overlay_chunk_path": str(video), "overlay_chunk_state:vi": "done",
    })
    await redis.hset(segment_key("j", 0, 0), mapping={
        "tts_state": "done" if base_done else "running", "audio_path": str(audio),
        "tts_duration_ms": "1000", "tts_state:vi": "done",
    })

    readiness = await check_stage_readiness(blackboard, "j", stage, chunk_index=0)

    assert readiness.ready is base_done
    if not base_done:
        field = "chunk:0:segment:0:tts_state" if stage.startswith("overlay_chunk:") else "chunk:0:overlay_chunk_state"
        assert readiness.missing == (field,)


@pytest.mark.asyncio
async def test_cached_audio_chunks_reroute_through_job_init(tmp_path):
    redis = _FakeRedis()
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    audio = tmp_path / "audio_chunk_0.wav"
    audio.write_bytes(b"audio")
    await BlackboardClient(redis).set_job_fields("j", {
        "video_path": str(source),
        "num_chunks": "1",
        "translate_state": "done",
    })
    await redis.hset(chunk_key("j", 0), mapping={
        "audio_segment_path": str(audio),
        "stt_state": "done",
        "segments": "[{\"text\": \"x\"}]",
    })

    target = await choose_artifact_resume_target(redis, job_id="j", current_stage="audio_chunk")

    assert (target.stage, target.scope) == ("job_init", "job")


@pytest.mark.asyncio
async def test_done_audio_chunk_with_cached_chunks_resumes_via_job_init(tmp_path):
    redis = _FakeRedis()
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    audio = tmp_path / "audio_chunk_0.wav"
    audio.write_bytes(b"audio")
    await BlackboardClient(redis).set_job_fields("j", {
        "video_path": str(source),
        "watermark_state": "done",
        "audio_chunk_state": "done",
        "num_chunks": "1",
        "translate_state": "done",
        "final_concat_state": "retry_scheduled",
    })
    await redis.hset(chunk_key("j", 0), mapping={
        "audio_segment_path": str(audio),
        "stt_state": "done",
        "segments": "[{\"text\": \"x\"}]",
    })

    target = await choose_artifact_resume_target(redis, job_id="j", current_stage="job_init")

    assert (target.stage, target.scope) == ("job_init", "job")


@pytest.mark.asyncio
async def test_overlay_readiness_allows_missing_video_chunk_when_source_exists(tmp_path):
    redis = _FakeRedis()
    blackboard = BlackboardClient(redis)
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    segment_audio = tmp_path / "seg.mp3"
    segment_audio.write_bytes(b"audio")
    await blackboard.set_job_fields("j", {
        "output_dir": str(tmp_path),
        "video_path": str(source),
        "watermark_state": "done",
    })
    await redis.hset(chunk_key("j", 0), mapping={
        "video_chunk_path": str(tmp_path / "missing_chunk.mp4"),
        "total_segments": "1",
    })
    await redis.hset(segment_key("j", 0, 0), mapping={
        "tts_state": "done",
        "audio_path": str(segment_audio),
        "tts_duration_ms": "1000",
    })

    readiness = await check_stage_readiness(blackboard, "j", "overlay_chunk", chunk_index=0)

    assert readiness.ready
