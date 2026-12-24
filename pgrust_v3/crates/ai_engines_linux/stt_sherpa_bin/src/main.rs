//! Resident `sherpa-onnx 2.0.4` STT CLI:
//! `Silero-VAD (pad 300ms)` -> energy-valley split (`<= 12s`) ->
//! `Paraformer-zh 2023-09-14 int8 (us_cif_peak)` -> `CT-Transformer punc`
//! -> `ai_engines::stt::align_paraformer_tokens`.
//!
//! Pass `--resident` as 7th argument to keep models loaded and serve
//! newline-delimited JSON requests `{"wav":"..."}` on stdin/stdout.

use std::io::{self, BufRead, Write};
use std::path::Path;

use ai_engines::stt::{
    align_paraformer_tokens, pad_vad_segments, split_long_spans_on_energy, AlignedSegment,
    SentenceSplitConfig,
};
use sherpa_onnx::{
    OfflineParaformerModelConfig, OfflinePunctuation, OfflinePunctuationConfig,
    OfflinePunctuationModelConfig, OfflineRecognizer, OfflineRecognizerConfig,
    VadModelConfig, VoiceActivityDetector, Wave,
};

fn transcribe_one(
    recognizer: &OfflineRecognizer,
    punct: Option<&OfflinePunctuation>,
    vad_path: Option<&str>,
    wav_path: &Path,
) -> Result<serde_json::Value, String> {
    let wave = Wave::read(wav_path.to_str().ok_or("non-utf8 wav path")?)
        .ok_or_else(|| format!("failed to read {}", wav_path.display()))?;
    let sr = wave.sample_rate().max(1) as usize;
    let samples = wave.samples();
    let total_ms = (samples.len() as u64 * 1000) / sr as u64;

    let spans = if let Some(vp) = vad_path {
        let mut vcfg = VadModelConfig::default();
        vcfg.silero_vad.model = Some(vp.to_string());
        vcfg.silero_vad.threshold = 0.45;
        vcfg.silero_vad.min_silence_duration = 0.5;
        vcfg.silero_vad.min_speech_duration = 0.25;
        vcfg.silero_vad.max_speech_duration = 12.0;
        vcfg.silero_vad.window_size = 512;
        vcfg.sample_rate = sr as i32;
        vcfg.num_threads = 1;
        let vad =
            VoiceActivityDetector::create(&vcfg, 60.0).ok_or("failed to create Silero VAD")?;
        for chunk in samples.chunks(512) {
            vad.accept_waveform(chunk);
        }
        vad.flush();
        let mut raw = Vec::new();
        while !vad.is_empty() {
            if let Some(seg) = vad.front() {
                let lo = (seg.start() as u64 * 1000) / sr as u64;
                let hi = ((seg.start() as u64 + seg.samples().len() as u64) * 1000) / sr as u64;
                raw.push((lo, hi));
            }
            vad.pop();
        }
        let padded = if raw.is_empty() {
            vec![(0, total_ms)]
        } else {
            pad_vad_segments(&raw, total_ms, 300, 150)
        };
        split_long_spans_on_energy(&padded, samples, sr, 4_000, 12_000)
    } else {
        split_long_spans_on_energy(&[(0, total_ms)], samples, sr, 4_000, 12_000)
    };

    let mut segments: Vec<AlignedSegment> = Vec::new();
    for (lo_ms, hi_ms) in spans {
        let s0 = ((lo_ms as usize) * sr / 1000).min(samples.len());
        let s1 = ((hi_ms as usize) * sr / 1000).min(samples.len());
        if s1 <= s0 {
            continue;
        }
        let stream = recognizer.create_stream();
        stream.accept_waveform(sr as i32, &samples[s0..s1]);
        recognizer.decode(&stream);
        let Some(res) = stream.get_result() else {
            continue;
        };
        let punct_text = punct.and_then(|p| p.add_punctuation(&res.text));
        let ts = res.timestamps.unwrap_or_default();
        let aligned = if !res.tokens.is_empty() && !ts.is_empty() {
            align_paraformer_tokens(
                &res.tokens,
                &ts,
                lo_ms,
                hi_ms,
                punct_text.as_deref(),
                SentenceSplitConfig::default(),
            )
            .map_err(|e| e.to_string())?
        } else if !res.text.trim().is_empty() {
            vec![AlignedSegment {
                start_ms: lo_ms,
                end_ms: hi_ms,
                text: punct_text.unwrap_or(res.text),
            }]
        } else {
            Vec::new()
        };
        segments.extend(aligned);
    }

    Ok(serde_json::json!({
        "segments": segments,
        "n_segments": segments.len(),
        "duration_ms": total_ms
    }))
}

fn main() -> Result<(), String> {
    let args: Vec<String> = std::env::args().collect();
    if args.len() < 7 {
        return Err("usage: stt_sherpa_bin <paraformer.onnx> <tokens.txt> <punct.onnx|-> <silero_vad.onnx|-> <wav|-> <provider:cpu|cuda> [--resident]".into());
    }
    let para_path = &args[1];
    let tokens_path = &args[2];
    let punct_path = (args[3] != "-").then(|| args[3].clone());
    let vad_path = (args[4] != "-").then(|| args[4].clone());
    let wav_arg = &args[5];
    let provider = &args[6];
    let resident = args.iter().skip(7).any(|a| a == "--resident");

    let mut rcfg = OfflineRecognizerConfig::default();
    rcfg.model_config.paraformer = OfflineParaformerModelConfig {
        model: Some(para_path.clone()),
    };
    rcfg.model_config.tokens = Some(tokens_path.clone());
    rcfg.model_config.provider = Some(provider.clone());
    rcfg.model_config.num_threads = 4;
    let recognizer =
        OfflineRecognizer::create(&rcfg).ok_or("failed to load sherpa-onnx Paraformer")?;

    let punct = punct_path.as_ref().and_then(|pm| {
        OfflinePunctuation::create(&OfflinePunctuationConfig {
            model: OfflinePunctuationModelConfig {
                ct_transformer: Some(pm.clone()),
                num_threads: 4,
                provider: Some(provider.clone()),
                debug: false,
            },
        })
    });

    if !resident {
        let out = transcribe_one(&recognizer, punct.as_ref(), vad_path.as_deref(), Path::new(wav_arg))?;
        println!("{}", serde_json::to_string(&out).unwrap());
        return Ok(());
    }

    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut out_lock = io::BufWriter::new(stdout.lock());
    for line in stdin.lock().lines() {
        let line = line.map_err(|e| e.to_string())?;
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let req_wav = match serde_json::from_str::<serde_json::Value>(trimmed) {
            Ok(v) => v["wav"].as_str().unwrap_or("").to_string(),
            Err(_) => trimmed.to_string(),
        };
        let payload = if req_wav.is_empty() {
            serde_json::json!({ "error": "missing wav path" })
        } else {
            match transcribe_one(&recognizer, punct.as_ref(), vad_path.as_deref(), Path::new(&req_wav)) {
                Ok(val) => val,
                Err(err) => serde_json::json!({ "error": err }),
            }
        };
        let line_out = serde_json::to_string(&payload).unwrap();
        writeln!(out_lock, "{line_out}").map_err(|e| e.to_string())?;
        out_lock.flush().map_err(|e| e.to_string())?;
    }
    Ok(())
}
