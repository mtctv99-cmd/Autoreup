//! `stem-splitter-core 1.3.0` (`ort =rc.11`, CUDA auto on Linux) vocal separation CLI.

use std::time::Instant;

use stem_splitter_core::{prepare_model, split_file, SplitOptions};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<String> = std::env::args().collect();
    if args.len() < 3 {
        return Err("usage: sep_stem_bin <input.wav> <out_dir> [model_name]".into());
    }
    let model = args.get(3).map(String::as_str).unwrap_or("htdemucs_ort_v1");
    std::fs::create_dir_all(&args[2])?;
    let t0 = Instant::now();
    prepare_model(model, None)?;
    let load_s = t0.elapsed().as_secs_f64();
    let t1 = Instant::now();
    let res = split_file(
        &args[1],
        SplitOptions {
            output_dir: args[2].clone(),
            model_name: model.into(),
            manifest_url_override: None,
        },
    )?;
    let infer_s = t1.elapsed().as_secs_f64();
    println!(
        "{}",
        serde_json::json!({
            "ok": true,
            "engine": "stem-splitter-core",
            "load_s": (load_s * 100.0).round() / 100.0,
            "infer_s": (infer_s * 100.0).round() / 100.0,
            "vocals": res.vocals_path
        })
    );
    Ok(())
}
