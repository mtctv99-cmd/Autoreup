pub mod audio;
pub mod ffprobe;
pub mod filter_graph;
pub mod stt_timeline;
pub mod watermark;
pub mod worker;

pub use audio::{build_audio_chunk_args, AudioChunkPlan, AudioSegmentSpec};
pub use ffprobe::{
    probe_media_sync, validate_full_decode_sync, verify_stream_copy_compatible, MediaProbe,
    MediaStreamInfo, ProbeError,
};
pub use filter_graph::{
    build_ass_subtitles, build_final_concat_args, build_final_overlays_args,
    build_overlay_chunk_args, build_thumbnail_frame_args, concat_chunks_with_verified_fallback,
    render_chunk_with_nvenc_fallback, split_subtitle_cues, AssStyleConfig, ConcatOutcome,
    FinalOverlayPlan, OverlayChunkPlan, RenderOutcome, SubtitleCue,
};
pub use stt_timeline::{merge_overlap_segments, SttSegment};
pub use watermark::{coalesce_blur_regions, WatermarkEngine, WatermarkPlan, WatermarkRegion};
pub use worker::{MediaWorkerConfig, MediaWorkerExecutor, TranslateTierSpec, WorkerExecError};
