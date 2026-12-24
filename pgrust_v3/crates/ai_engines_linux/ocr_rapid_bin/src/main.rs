//! `rapidocr-core 0.3.1` (`ort =rc.15`, `ppocrv6-tiny` / `ppocrv6-small`) + pure-Rust `inpaint` Telea CLI.

use std::path::Path;

use ai_engines::vision::Bbox;
use rapidocr_core::{
    config::PipelineConfig,
    model::{model_set_by_name, ModelCache, ModelDownloadMode},
    RapidOcr,
};

fn main() -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
    let args: Vec<String> = std::env::args().collect();
    match args.get(1).map(String::as_str).unwrap_or("ocr") {
        "ocr" => {
            let cache_dir = &args[2];
            let model_set_name = args.get(3).map(String::as_str).unwrap_or("ppocrv6-tiny");
            let img_path = Path::new(&args[4]);
            let model_set = model_set_by_name(model_set_name).ok_or("unknown model set")?;
            let cache = ModelCache::new(cache_dir);
            let pipeline = PipelineConfig::without_cls();
            cache.ensure_model_set_for_pipeline(model_set, pipeline, ModelDownloadMode::Missing)?;
            let mut ocr = RapidOcr::from_config(cache.config_for(model_set).with_pipeline(pipeline))?;
            let out = ocr.run_path(img_path)?;
            let lines: Vec<_> = out
                .lines
                .into_iter()
                .map(|l| {
                    let (mut x0, mut y0, mut x1, mut y1) = (u32::MAX, u32::MAX, 0u32, 0u32);
                    for pt in l.bbox.points {
                        x0 = x0.min(pt[0].max(0.0) as u32);
                        y0 = y0.min(pt[1].max(0.0) as u32);
                        x1 = x1.max(pt[0].max(0.0) as u32);
                        y1 = y1.max(pt[1].max(0.0) as u32);
                    }
                    serde_json::json!({
                        "text": l.text,
                        "score": (l.score * 1000.0).round() / 1000.0,
                        "bbox": Bbox { x0, y0, x1, y1 }
                    })
                })
                .collect();
            println!("{}", serde_json::json!({"model_set": model_set_name, "lines": lines}));
        }
        "telea" => {
            let img = image::open(&args[2])?.to_rgb8();
            let (w, h) = img.dimensions();
            let mask = image::open(&args[3])?.to_luma8();
            let mut arr = ndarray::Array3::<f32>::zeros((h as usize, w as usize, 3));
            let mut msk = ndarray::Array2::<f32>::zeros((h as usize, w as usize));
            for y in 0..h as usize {
                for x in 0..w as usize {
                    let p = img.get_pixel(x as u32, y as u32);
                    arr[[y, x, 0]] = p[0] as f32;
                    arr[[y, x, 1]] = p[1] as f32;
                    arr[[y, x, 2]] = p[2] as f32;
                    msk[[y, x]] = if mask.get_pixel(x as u32, y as u32)[0] > 0 { 1.0 } else { 0.0 };
                }
            }
            inpaint::telea_inpaint(&mut arr.view_mut(), &msk.view(), 4)
                .map_err(|e| format!("{e:?}"))?;
            let mut out = image::RgbImage::new(w, h);
            for y in 0..h as usize {
                for x in 0..w as usize {
                    out.put_pixel(
                        x as u32,
                        y as u32,
                        image::Rgb([
                            arr[[y, x, 0]].round().clamp(0.0, 255.0) as u8,
                            arr[[y, x, 1]].round().clamp(0.0, 255.0) as u8,
                            arr[[y, x, 2]].round().clamp(0.0, 255.0) as u8,
                        ]),
                    );
                }
            }
            out.save(&args[4])?;
            println!("{}", serde_json::json!({"ok": true, "engine": "inpaint-telea", "out": args[4]}));
        }
        other => return Err(format!("unknown subcommand: {other}").into()),
    }
    Ok(())
}
