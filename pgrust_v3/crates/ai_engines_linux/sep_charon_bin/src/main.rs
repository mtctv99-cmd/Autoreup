//! `charon-audio 0.1.2` (`ort =rc.13`) vocal separation CLI (`htdemucs` / `tiger-dnr`).

use std::path::Path;
use std::time::Instant;

use charon_audio::{Separator, SeparatorConfig};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<String> = std::env::args().collect();
    if args.len() < 4 {
        return Err("usage: sep_charon_bin <model.onnx> <input.wav> <out_dir> [--tiger-dnr]".into());
    }
    let tiger = args.iter().any(|a| a == "--tiger-dnr");
    let cfg = if tiger {
        SeparatorConfig::tiger_music(Path::new(&args[1]))
    } else {
        SeparatorConfig::htdemucs(Path::new(&args[1]))
    }
    .with_progress(false);
    let t0 = Instant::now();
    let sep = Separator::new(cfg)?;
    let load_s = t0.elapsed().as_secs_f64();
    let t1 = Instant::now();
    let stems = sep.separate_file(Path::new(&args[2]))?;
    let infer_s = t1.elapsed().as_secs_f64();
    stems.save_all(Path::new(&args[3]))?;
    println!(
        "{}",
        serde_json::json!({
            "ok": true,
            "engine": if tiger { "charon-tiger-dnr" } else { "charon-htdemucs" },
            "load_s": (load_s * 100.0).round() / 100.0,
            "infer_s": (infer_s * 100.0).round() / 100.0,
            "out_dir": args[3]
        })
    );
    Ok(())
}
