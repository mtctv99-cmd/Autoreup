use std::fmt::Write as _;

use serde::{Deserialize, Serialize};

use crate::watermark::{coalesce_blur_regions, WatermarkEngine, WatermarkRegion};
use domain::AudioMode;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SubtitleCue {
    pub start_ms: u64,
    pub end_ms: u64,
    pub text: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct AssStyleConfig {
    pub font_family: String,
    pub font_size: u32,
    pub primary_color: String,
    pub outline_color: String,
    pub outline_width: u32,
    pub shadow: u32,
    pub alignment: u8, // ASS numpad alignment (2=bottom-center)
    pub margin_v: u32,
    pub margin_l: u32,
    pub margin_r: u32,
    pub bold: bool,
}

impl Default for AssStyleConfig {
    fn default() -> Self {
        Self {
            font_family: "Arial".into(),
            font_size: 32,
            primary_color: "#FFFFFF".into(),
            outline_color: "#000000".into(),
            outline_width: 2,
            shadow: 2,
            alignment: 2,
            margin_v: 50,
            margin_l: 20,
            margin_r: 20,
            bold: true,
        }
    }
}

fn html_to_ass_color(hex_color: &str) -> String {
    let hex = hex_color.trim().trim_start_matches('#');
    if hex.len() == 6 {
        let r = &hex[0..2];
        let g = &hex[2..4];
        let b = &hex[4..6];
        format!(
            "&H00{}{}{}",
            b.to_ascii_uppercase(),
            g.to_ascii_uppercase(),
            r.to_ascii_uppercase()
        )
    } else {
        "&H00FFFFFF".into()
    }
}

fn ms_to_ass_time(ms: u64) -> String {
    let total_cs = ms / 10;
    let cs = total_cs % 100;
    let total_s = total_cs / 100;
    let s = total_s % 60;
    let total_m = total_s / 60;
    let m = total_m % 60;
    let h = total_m / 60;
    format!("{h}:{m:02}:{s:02}.{cs:02}")
}

fn escape_ass_text(text: &str) -> String {
    text.replace('\\', "\\\\")
        .replace('{', "\\{")
        .replace('}', "\\}")
        .replace('\r', "")
        .replace('\n', "\\N")
}

/// Splits long subtitle cues at sentence/clause punctuation (`, ; : . ! ? …` and
/// CJK equivalents) and distributes the original interval proportionally by chars.
fn wrap_words_balanced(piece: &str, max_chars: usize) -> Vec<String> {
    let words: Vec<&str> = piece.split_whitespace().collect();
    if words.len() <= 1 {
        return piece
            .chars()
            .collect::<Vec<_>>()
            .chunks(max_chars.max(1))
            .map(|c| c.iter().collect())
            .collect();
    }
    let n = words.len();
    let lens: Vec<usize> = words.iter().map(|w| w.chars().count()).collect();
    let total: usize = lens.iter().sum::<usize>() + n - 1;
    if total <= max_chars {
        return vec![piece.to_string()];
    }
    let chunks = total.div_ceil(max_chars);
    let target = total.div_ceil(chunks);
    let mut dp = vec![usize::MAX / 4; n + 1];
    let mut prev = vec![0usize; n + 1];
    dp[0] = 0;
    for j in 1..=n {
        let mut len = 0usize;
        for i in (0..j).rev() {
            len = if i == j - 1 { lens[i] } else { lens[i] + 1 + len };
            if len > max_chars {
                break;
            }
            let diff = len.abs_diff(target);
            let cost = dp[i] + diff * diff;
            if cost < dp[j] {
                dp[j] = cost;
                prev[j] = i;
            }
        }
    }
    if dp[n] >= usize::MAX / 8 {
        return vec![piece.to_string()];
    }
    let mut ranges = Vec::new();
    let mut j = n;
    while j > 0 {
        let i = prev[j];
        ranges.push((i, j));
        j = i;
    }
    ranges.reverse();
    ranges
        .into_iter()
        .map(|(i, j)| words[i..j].join(" "))
        .collect()
}

pub fn split_subtitle_cues(cues: &[SubtitleCue], max_chars: usize) -> Vec<SubtitleCue> {
    let max_chars = max_chars.max(24);
    let mut out = Vec::new();
    for cue in cues {
        let text = cue.text.trim();
        if text.is_empty() {
            out.push(cue.clone());
            continue;
        }
        let chars: Vec<char> = text.chars().collect();
        if chars.len() <= 24 {
            out.push(cue.clone());
            continue;
        }
        let is_break = |c: char| {
            matches!(
                c,
                ',' | ';' | ':' | '.' | '!' | '?' | '…' | '。' | '，' | '、' | '；' | '：' | '！' | '？'
            )
        };
        let mut raw_pieces: Vec<String> = Vec::new();
        let mut cur = String::new();
        for (i, &c) in chars.iter().enumerate() {
            let prev = if i > 0 { Some(chars[i - 1]) } else { None };
            let next = chars.get(i + 1).copied();
            let decimal_or_thousand = matches!(c, '.' | ',')
                && prev.is_some_and(|p| p.is_ascii_digit())
                && next.is_some_and(|n| n.is_ascii_digit());
            cur.push(c);
            if is_break(c) && !decimal_or_thousand {
                let trimmed = cur.trim();
                if !trimmed.is_empty() {
                    raw_pieces.push(trimmed.to_string());
                }
                cur.clear();
            }
        }
        let trimmed = cur.trim();
        if !trimmed.is_empty() {
            raw_pieces.push(trimmed.to_string());
        }
        // Wrap any single clause longer than max_chars at word boundaries
        // (balanced so a long sentence does not end with a tiny orphan).
        let mut wrapped: Vec<String> = Vec::new();
        for piece in raw_pieces {
            let n = piece.chars().count();
            if n <= max_chars {
                wrapped.push(piece);
                continue;
            }
            if piece.split_whitespace().count() <= 1 {
                let chars: Vec<char> = piece.chars().collect();
                for chunk in chars.chunks(max_chars) {
                    wrapped.push(chunk.iter().collect());
                }
                continue;
            }
            wrapped.extend(wrap_words_balanced(&piece, max_chars));
        }
        // Every punctuation clause and wrapped piece becomes its own cue so
        // commas inside a long translation never stay buried in one line.
        let pieces: Vec<String> = wrapped;
        if pieces.len() <= 1 {
            out.push(cue.clone());
            continue;
        }
        let weights: Vec<usize> = pieces
            .iter()
            .map(|p| p.chars().filter(|c| !c.is_whitespace()).count().max(1))
            .collect();
        let total_weight: usize = weights.iter().sum();
        let total_ms = cue.end_ms.saturating_sub(cue.start_ms).max(1);
        let mut cursor = cue.start_ms;
        for (idx, (piece, weight)) in pieces.iter().zip(weights.iter()).enumerate() {
            let end_ms = if idx + 1 == pieces.len() {
                cue.end_ms
            } else {
                let raw = cue.start_ms + (total_ms * (*weight as u64) / total_weight as u64);
                raw.max(cursor + 80).min(cue.end_ms.saturating_sub(80))
            };
            if end_ms > cursor {
                out.push(SubtitleCue {
                    start_ms: cursor,
                    end_ms,
                    text: piece.clone(),
                });
                cursor = end_ms;
            }
        }
    }
    out
}

/// Generates valid UTF-8 ASS subtitle document preserving Unicode & CJK/Vietnamese glyphs.
pub fn build_ass_subtitles(
    cues: &[SubtitleCue],
    play_res_x: u32,
    play_res_y: u32,
    style: &AssStyleConfig,
) -> String {
    let mut out = String::new();
    let _ = writeln!(out, "[Script Info]");
    let _ = writeln!(out, "ScriptType: v4.00+");
    let _ = writeln!(out, "PlayResX: {play_res_x}");
    let _ = writeln!(out, "PlayResY: {play_res_y}");
    let _ = writeln!(out, "WrapStyle: 0\n");
    let _ = writeln!(out, "[V4+ Styles]");
    let _ = writeln!(
        out,
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding"
    );
    let _ = writeln!(
        out,
        "Style: Default,{},{},{},&H000000FF,{},&H00000000,{},0,0,0,100,100,0,0,1,{},{},{},{},{},{},1",
        style.font_family,
        style.font_size,
        html_to_ass_color(&style.primary_color),
        html_to_ass_color(&style.outline_color),
        if style.bold { -1 } else { 0 },
        style.outline_width,
        style.shadow,
        style.alignment,
        style.margin_l,
        style.margin_r,
        style.margin_v
    );
    let _ = writeln!(out, "\n[Events]");
    let _ = writeln!(
        out,
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"
    );
    let split_cues = split_subtitle_cues(cues, 40);
    for cue in &split_cues {
        if cue.end_ms <= cue.start_ms || cue.text.trim().is_empty() {
            continue;
        }
        let _ = writeln!(
            out,
            "Dialogue: 0,{},{},Default,,0,0,0,,{}",
            ms_to_ass_time(cue.start_ms),
            ms_to_ass_time(cue.end_ms),
            escape_ass_text(cue.text.trim())
        );
    }
    out
}

#[derive(Debug, Clone)]
pub struct OverlayChunkPlan {
    pub source_video: String,
    pub output_path: String,
    pub start_ms: u64,
    pub duration_ms: u64,
    pub video_width: u32,
    pub video_height: u32,
    pub audio_mode: AudioMode,
    pub dubbed_wav: Option<String>,
    pub vocals_wav: Option<String>,
    pub ass_path: Option<String>,
    pub blur_regions: Vec<WatermarkRegion>,
    pub watermark_engine: WatermarkEngine,
    pub video_encoder: String, // "libx264" | "h264_nvenc"
    pub threads: u8,
    pub duck_db: f32,
    pub speech_intervals_ms: Vec<(u64, u64)>,
    pub zoom: f32,
    pub flip: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RenderOutcome {
    pub used_encoder: String,
    pub fell_back_from_nvenc: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConcatOutcome {
    pub used_stream_copy: bool,
    pub fell_back_to_reencode: bool,
}

fn fmt_ms(ms: u64) -> String {
    format!("{}.{:03}", ms / 1000, ms % 1000)
}

/// Compiles typed single-pass FFmpeg filtergraph argv for `overlay_chunk` (`WORKERS.md`).
/// Preserves native frame geometry, rational timestamps, Unicode ASS subtitles,
/// boxblur region coalescing, and audio ducking under speech.
pub fn build_overlay_chunk_args(plan: &OverlayChunkPlan) -> Vec<String> {
    overlay_input_args(plan, false)
}

pub(crate) fn overlay_input_args(plan: &OverlayChunkPlan, pre_cut: bool) -> Vec<String> {
    let mut args = vec![
        "-hide_banner".into(),
        "-loglevel".into(),
        "error".into(),
        "-nostdin".into(),
        "-xerror".into(),
    ];
    if !pre_cut {
        args.extend([
            "-ss".into(),
            fmt_ms(plan.start_ms),
            "-t".into(),
            fmt_ms(plan.duration_ms.max(1)),
        ]);
    }
    args.extend(["-i".into(), plan.source_video.clone()]);

    args.extend(overlay_output_args(plan, "0:a:0?"));
    args
}

// LaMa supplies cleaned RGB on input 0 and source audio on input 1.
pub(crate) fn overlay_output_args(plan: &OverlayChunkPlan, audio_map: &str) -> Vec<String> {
    let mut args = Vec::new();
    let mut extra_audio_idx: Option<usize> = None;
    match plan.audio_mode {
        AudioMode::TtsDubbed => {
            if let Some(ref wav) = plan.dubbed_wav {
                extra_audio_idx = Some(1);
                args.extend(["-i".into(), wav.clone()]);
            }
        }
        AudioMode::OriginalVocals => {
            if let Some(ref wav) = plan.vocals_wav {
                extra_audio_idx = Some(1);
                args.extend(["-i".into(), wav.clone()]);
            }
        }
        AudioMode::SubtitleOnly => {}
    }

    let mut vfilters: Vec<String> = Vec::new();
    let mut vlabel = "0:v:0".to_string();
    let mut fc_parts: Vec<String> = Vec::new();

    if plan.watermark_engine == WatermarkEngine::Boxblur && !plan.blur_regions.is_empty() {
        let regions =
            coalesce_blur_regions(&plan.blur_regions, plan.video_width, plan.video_height, 16);
        for (i, reg) in regions.iter().enumerate() {
            let crop_lbl = format!("blurcrop{i}");
            let base_lbl = format!("vbase{i}");
            let next_lbl = format!("vblur{i}");
            let enable = match (reg.start_ms, reg.end_ms) {
                (Some(s), Some(e)) if e > s => {
                    format!(":enable='between(t,{},{})'", fmt_ms(s), fmt_ms(e))
                }
                _ => String::new(),
            };
            fc_parts.push(format!(
                "[{vlabel}]split=2[{base_lbl}][{crop_lbl}];[{crop_lbl}]crop={}:{}:{}:{},boxblur=8:2[blurred{i}];[{base_lbl}][blurred{i}]overlay={}:{}{}[{next_lbl}]",
                reg.width, reg.height, reg.x, reg.y, reg.x, reg.y, enable
            ));
            vlabel = next_lbl;
        }
    }

    if plan.flip {
        vfilters.push("hflip".into());
    }
    if plan.zoom.is_finite() && plan.zoom > 1.001 {
        let z = plan.zoom.clamp(1.0, 3.0);
        let cw = ((plan.video_width as f32 / z) as u32 / 2 * 2).max(2);
        let ch = ((plan.video_height as f32 / z) as u32 / 2 * 2).max(2);
        vfilters.push(format!(
            "crop={cw}:{ch}:(iw-{cw})/2:(ih-{ch})/2,scale={}:{}:flags=lanczos,setsar=1",
            plan.video_width, plan.video_height
        ));
    }
    if let Some(ref ass) = plan.ass_path {
        let escaped = ass.replace('\\', "/").replace(':', "\\:");
        vfilters.push(format!("subtitles='{escaped}'"));
    }
    vfilters.push("format=yuv420p".into());

    fc_parts.push(format!("[{vlabel}]{}[vout]", vfilters.join(",")));
    let final_v = "[vout]".to_string();

    // Audio routing by mode:
    // - tts_dubbed: duck original audio under speech + mix with TTS WAV (or pure TTS if no source audio)
    // - original_vocals: use extracted/preserved vocals stem
    // - subtitle_only: keep original source audio untouched
    let final_a = if let Some(idx) = extra_audio_idx {
        if plan.audio_mode == AudioMode::TtsDubbed && !plan.speech_intervals_ms.is_empty() {
            let duck_factor = 10_f32.powf(plan.duck_db / 20.0);
            let cond = plan
                .speech_intervals_ms
                .iter()
                .map(|(s, e)| format!("between(t,{},{})", fmt_ms(*s), fmt_ms(*e)))
                .collect::<Vec<_>>()
                .join("+");
            fc_parts.push(format!(
                "[0:a:0]volume='if({cond},{duck_factor:.4},0.1)':eval=frame[bg];[{idx}:a:0]aresample=48000[fg];[bg][fg]amix=inputs=2:duration=first:normalize=0[aout]"
            ));
        } else {
            fc_parts.push(format!("[{idx}:a:0]aresample=48000[aout]"));
        }
        "[aout]".to_string()
    } else {
        audio_map.to_string()
    };

    args.extend([
        "-filter_complex".into(),
        fc_parts.join(";"),
        "-map".into(),
        final_v,
        "-map".into(),
        final_a,
        "-c:v".into(),
        plan.video_encoder.clone(),
        "-threads:v".into(),
        plan.threads.max(1).to_string(),
        "-pix_fmt".into(),
        "yuv420p".into(),
        "-c:a".into(),
        "aac".into(),
        "-ar".into(),
        "48000".into(),
        "-ac".into(),
        "2".into(),
        "-movflags".into(),
        "+faststart".into(),
        "-y".into(),
        plan.output_path.clone(),
    ]);
    args
}

#[derive(Debug, Clone)]
pub struct FinalOverlayPlan {
    pub input_video: String,
    pub output_path: String,
    pub video_width: u32,
    pub video_height: u32,
    pub video_encoder: String,
    pub threads: u8,
    pub logo_path: Option<String>,
    pub logo_size_px: u32,
    pub logo_opacity: f32,
    pub logo_margin_h: u32,
    pub logo_margin_v: u32,
    pub truck_sprite_path: Option<String>,
    pub truck_count: u32,
    pub truck_spacing_secs: f32,
    pub truck_travel_secs: f32,
    pub truck_height_px: u32,
    pub truck_width_px: u32,
    pub ai_badge_enabled: bool,
    pub ai_badge_text: String,
    pub ai_badge_label: String,
    pub ai_badge_color: String,
    pub ai_badge_bar_height: u32,
    pub ai_badge_margin_x: u32,
    pub ai_badge_margin_y: u32,
    pub font_file: Option<String>,
    pub final_speed: f32,
}

fn escape_drawtext(text: &str) -> String {
    text.replace('\\', "\\\\")
        .replace(':', "\\:")
        .replace('\'', "\\'")
        .replace('%', "\\%")
}

/// Builds single-pass FFmpeg argv applying legacy final_concat overlays:
/// corner logo, garbage-truck sprites with trailing AI disclosure, and optional speed.
pub fn build_final_overlays_args(plan: &FinalOverlayPlan) -> Vec<String> {
    let mut args = vec![
        "-hide_banner".into(),
        "-loglevel".into(),
        "error".into(),
        "-nostdin".into(),
        "-xerror".into(),
        "-i".into(),
        plan.input_video.clone(),
    ];

    let mut next_input = 1usize;
    let logo_idx = plan.logo_path.as_ref().map(|p| {
        args.extend(["-i".into(), p.clone()]);
        let idx = next_input;
        next_input += 1;
        idx
    });
    let truck_idx = if plan.truck_count > 0 {
        plan.truck_sprite_path.as_ref().map(|p| {
            args.extend(["-i".into(), p.clone()]);
            let idx = next_input;
            next_input += 1;
            idx
        })
    } else {
        None
    };

    let mut fc_parts: Vec<String> = Vec::new();
    let mut vlabel = "0:v:0".to_string();

    if let Some(idx) = logo_idx {
        let logo_size = plan.logo_size_px.max(2) / 2 * 2;
        let alpha = plan.logo_opacity.clamp(0.05, 1.0);
        fc_parts.push(format!(
            "[{idx}:v]format=rgba,colorchannelmixer=aa={alpha:.2},scale={logo_size}:{logo_size}:force_original_aspect_ratio=decrease[logo]"
        ));
        fc_parts.push(format!(
            "[{vlabel}][logo]overlay={}:{}:eof_action=repeat[vlogo]",
            plan.logo_margin_h, plan.logo_margin_v
        ));
        vlabel = "vlogo".to_string();
    }

    let badge_text = if plan.ai_badge_text.trim().is_empty() {
        "16+ | Nội dung được tạo bởi AI"
    } else {
        plan.ai_badge_text.trim()
    };
    let font_opt = plan
        .font_file
        .as_deref()
        .filter(|s| !s.is_empty())
        .map(|f| format!("fontfile='{}':", f.replace('\\', "/").replace(':', "\\:")))
        .unwrap_or_default();
    if plan.ai_badge_enabled && truck_idx.is_none() {
        let bh = plan.ai_badge_bar_height.clamp(22, 64);
        let fs = ((bh as f32 * 0.52).round() as u32).max(13);
        let mx = plan.ai_badge_margin_x;
        let my = plan.ai_badge_margin_y;
        let text_esc = escape_drawtext(badge_text);
        let badge_filter = format!(
            "drawtext={font_opt}text='{text_esc}':fontcolor=white:fontsize={fs}:borderw=2:bordercolor=black@0.88:x={mx}:y=h-{my}-{bh}+({bh}-text_h)/2"
        );
        fc_parts.push(format!("[{vlabel}]{badge_filter}[vbadge]"));
        vlabel = "vbadge".to_string();
    }

    if let Some(idx) = truck_idx {
        let count = plan.truck_count.clamp(1, 8);
        let spacing = plan.truck_spacing_secs.clamp(0.1, 30.0);
        let travel = plan.truck_travel_secs.clamp(0.5, 30.0);
        let truck_h = (plan.truck_height_px.max(18) / 2 * 2).max(18);
        let truck_w = (plan.truck_width_px.max(2) / 2 * 2).max(2);
        if plan.ai_badge_enabled {
            let fs = ((truck_h as f32 * 0.42).round() as u32).max(13);
            let gap = (truck_h / 6).max(8);
            let text_esc = escape_drawtext(badge_text);
            for i in 0..count {
                let start = i as f32 * spacing;
                let x_expr = format!(
                    "min(main_w,-{truck_w}+(main_w+{truck_w})*(t-{start:.3})/{travel:.3}-text_w-{gap})"
                );
                let y_expr = format!("h-text_h-4");
                let next_lbl = format!("vb{i}");
                fc_parts.push(format!(
                    "[{vlabel}]drawtext={font_opt}text='{text_esc}':fontcolor=white:fontsize={fs}:borderw=2:bordercolor=black@0.88:x='{x_expr}':y='{y_expr}':enable='gte(t,{start:.3})'[{next_lbl}]"
                ));
                vlabel = next_lbl;
            }
        }
        let split_labels: Vec<String> = (0..count).map(|i| format!("[tk{i}]")).collect();
        fc_parts.push(format!(
            "[{idx}:v]scale=-2:{truck_h}:flags=lanczos,format=rgba,split={count}{}",
            split_labels.join("")
        ));
        for i in 0..count {
            let start = i as f32 * spacing;
            let next_lbl = format!("vtk{i}");
            fc_parts.push(format!(
                "[{vlabel}][tk{i}]overlay=x='if(lt(t,{start:.3}),-w,-w+(W+w)*(t-{start:.3})/{travel:.3})':y='H-h':enable='gte(t,{start:.3})':eof_action=repeat:eval=frame[{next_lbl}]"
            ));
            vlabel = next_lbl;
        }
    }

    let mut tail_filters: Vec<String> = Vec::new();
    let speed_changed = plan.final_speed.is_finite() && (plan.final_speed - 1.0).abs() > 0.01;
    let speed = plan.final_speed.clamp(0.5, 2.0);
    if speed_changed {
        tail_filters.push(format!("setpts=PTS/{speed:.4}"));
    }
    tail_filters.push("format=yuv420p".into());
    fc_parts.push(format!("[{vlabel}]{}[vout]", tail_filters.join(",")));

    args.extend([
        "-filter_complex".into(),
        fc_parts.join(";"),
        "-map".into(),
        "[vout]".into(),
        "-map".into(),
        "0:a:0?".into(),
        "-dn".into(),
        "-map_metadata".into(),
        "-1".into(),
        "-map_chapters".into(),
        "-1".into(),
        "-c:v".into(),
        plan.video_encoder.clone(),
        "-threads:v".into(),
        plan.threads.max(1).to_string(),
        "-pix_fmt".into(),
        "yuv420p".into(),
    ]);
    if speed_changed {
        args.extend([
            "-filter:a".into(),
            format!("atempo={speed:.4}"),
            "-c:a".into(),
            "aac".into(),
            "-ar".into(),
            "48000".into(),
            "-ac".into(),
            "2".into(),
        ]);
    } else {
        args.extend(["-c:a".into(), "copy".into()]);
    }
    args.extend([
        "-movflags".into(),
        "+faststart".into(),
        "-y".into(),
        plan.output_path.clone(),
    ]);
    args
}

/// Builds argv for final concatenation (`stream_copy=true` only when chunk streams match).
pub fn build_final_concat_args(
    concat_manifest_path: &str,
    output_path: &str,
    stream_copy: bool,
    threads: u8,
) -> Vec<String> {
    let mut args = vec![
        "-hide_banner".into(),
        "-loglevel".into(),
        "error".into(),
        "-nostdin".into(),
        "-xerror".into(),
        "-protocol_whitelist".into(),
        "file".into(),
        "-f".into(),
        "concat".into(),
        "-safe".into(),
        "1".into(),
        "-i".into(),
        concat_manifest_path.into(),
    ];
    if stream_copy {
        // Stream-copy video cleanly while re-encoding AAC across chunk boundaries
        // to avoid non-monotonic AAC DTS from 1024-sample priming overhang.
        args.extend([
            "-c:v".into(),
            "copy".into(),
            "-c:a".into(),
            "aac".into(),
            "-ar".into(),
            "48000".into(),
            "-ac".into(),
            "2".into(),
        ]);
    } else {
        args.extend([
            "-c:v".into(),
            "libx264".into(),
            "-threads:v".into(),
            threads.max(1).to_string(),
            "-preset".into(),
            "veryfast".into(),
            "-pix_fmt".into(),
            "yuv420p".into(),
            "-c:a".into(),
            "aac".into(),
            "-ar".into(),
            "48000".into(),
            "-ac".into(),
            "2".into(),
        ]);
    }
    args.extend([
        "-map_metadata".into(),
        "-1".into(),
        "-movflags".into(),
        "+faststart".into(),
        "-y".into(),
        output_path.into(),
    ]);
    args
}

pub fn build_thumbnail_frame_args(
    source_video: &str,
    output_jpg: &str,
    seek_ms: u64,
    threads: u8,
) -> Vec<String> {
    vec![
        "-hide_banner".into(),
        "-loglevel".into(),
        "error".into(),
        "-nostdin".into(),
        "-ss".into(),
        fmt_ms(seek_ms),
        "-i".into(),
        source_video.into(),
        "-map".into(),
        "0:v:0".into(),
        "-frames:v".into(),
        "1".into(),
        "-vf".into(),
        "scale=w='min(1280,iw)':h=-1".into(),
        "-c:v".into(),
        "mjpeg".into(),
        "-threads:v".into(),
        threads.max(1).to_string(),
        "-q:v".into(),
        "3".into(),
        "-f".into(),
        "image2".into(),
        "-update".into(),
        "1".into(),
        "-y".into(),
        output_jpg.into(),
    ]
}

fn run_ffmpeg_argv(ffmpeg_bin: &str, args: &[String]) -> Result<(), crate::ffprobe::ProbeError> {
    let out = std::process::Command::new(ffmpeg_bin)
        .args(args)
        .output()
        .map_err(|e| crate::ffprobe::ProbeError::Failed(format!("spawn ffmpeg: {e}")))?;
    if !out.status.success() {
        let err = String::from_utf8_lossy(&out.stderr);
        return Err(crate::ffprobe::ProbeError::Failed(
            err.chars().take(500).collect(),
        ));
    }
    Ok(())
}

/// Renders an overlay chunk, falling back cleanly from `h264_nvenc` to `libx264` on NVENC failure (`T10`).
pub fn render_chunk_with_nvenc_fallback(
    ffmpeg_bin: &str,
    plan: &OverlayChunkPlan,
) -> Result<RenderOutcome, crate::ffprobe::ProbeError> {
    if plan.video_encoder == "h264_nvenc" {
        let args = build_overlay_chunk_args(plan);
        if run_ffmpeg_argv(ffmpeg_bin, &args).is_ok() {
            return Ok(RenderOutcome {
                used_encoder: "h264_nvenc".into(),
                fell_back_from_nvenc: false,
            });
        }
        let mut cpu_plan = plan.clone();
        cpu_plan.video_encoder = "libx264".into();
        let cpu_args = build_overlay_chunk_args(&cpu_plan);
        run_ffmpeg_argv(ffmpeg_bin, &cpu_args)?;
        return Ok(RenderOutcome {
            used_encoder: "libx264".into(),
            fell_back_from_nvenc: true,
        });
    }
    let args = build_overlay_chunk_args(plan);
    run_ffmpeg_argv(ffmpeg_bin, &args)?;
    Ok(RenderOutcome {
        used_encoder: plan.video_encoder.clone(),
        fell_back_from_nvenc: false,
    })
}

/// Concatenates rendered chunks using stream-copy only when `ffprobe` confirms matching streams,
/// otherwise falling back to full validated re-encode (`T09`).
pub fn concat_chunks_with_verified_fallback(
    ffmpeg_bin: &str,
    ffprobe_bin: &str,
    chunks: &[&std::path::Path],
    manifest_path: &std::path::Path,
    output_path: &std::path::Path,
    threads: u8,
) -> Result<ConcatOutcome, crate::ffprobe::ProbeError> {
    let manifest_dir = manifest_path
        .parent()
        .unwrap_or_else(|| std::path::Path::new("."));
    let manifest_body: String = chunks
        .iter()
        .map(|p| {
            let rel = p.strip_prefix(manifest_dir).unwrap_or(p);
            let escaped = rel
                .to_string_lossy()
                .replace('\\', "/")
                .replace('\'', "'\\''");
            format!("file '{escaped}'\n")
        })
        .collect();
    std::fs::write(manifest_path, manifest_body)
        .map_err(|e| crate::ffprobe::ProbeError::Failed(format!("write concat manifest: {e}")))?;

    let compatible = crate::ffprobe::verify_stream_copy_compatible(ffprobe_bin, chunks)?;
    if compatible {
        let copy_args = build_final_concat_args(
            &manifest_path.to_string_lossy(),
            &output_path.to_string_lossy(),
            true,
            threads,
        );
        if run_ffmpeg_argv(ffmpeg_bin, &copy_args).is_ok()
            && crate::ffprobe::validate_full_decode_sync(ffmpeg_bin, output_path).is_ok()
        {
            return Ok(ConcatOutcome {
                used_stream_copy: true,
                fell_back_to_reencode: false,
            });
        }
    }

    let reencode_args = build_final_concat_args(
        &manifest_path.to_string_lossy(),
        &output_path.to_string_lossy(),
        false,
        threads,
    );
    run_ffmpeg_argv(ffmpeg_bin, &reencode_args)?;
    crate::ffprobe::validate_full_decode_sync(ffmpeg_bin, output_path)?;
    Ok(ConcatOutcome {
        used_stream_copy: false,
        fell_back_to_reencode: true,
    })
}
