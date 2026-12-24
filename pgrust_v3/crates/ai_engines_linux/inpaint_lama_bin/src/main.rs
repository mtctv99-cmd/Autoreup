//! `Carve/LaMa-ONNX` (`lama_fp32.onnx`) 512x512 ROI inpainter using `ai_engines::inpaint`.

use std::path::Path;
use std::time::Instant;

use ai_engines::inpaint::{composite_roi_back, crop_rgb_roi, plan_lama_roi};
use ai_engines::vision::Bbox;
use ort::{session::Session, value::Tensor};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<String> = std::env::args().collect();
    if args.len() < 5 {
        return Err("usage: inpaint_lama_bin <lama_fp32.onnx> <frame.png> <mask.png> <out.png>".into());
    }
    let img = image::open(&args[2])?.to_rgb8();
    let (w, h) = img.dimensions();
    let mask_img = image::open(&args[3])?.to_luma8();
    let (fw, fh) = (w as usize, h as usize);
    let mut frame = img.into_raw();
    let full_mask = mask_img.into_raw();

    // Bounding box of active mask pixels.
    let (mut x0, mut y0, mut x1, mut y1) = (w, h, 0u32, 0u32);
    for y in 0..fh {
        for x in 0..fw {
            if full_mask[y * fw + x] > 0 {
                x0 = x0.min(x as u32);
                y0 = y0.min(y as u32);
                x1 = x1.max(x as u32 + 1);
                y1 = y1.max(y as u32 + 1);
            }
        }
    }
    if x1 <= x0 || y1 <= y0 {
        image::RgbImage::from_raw(w, h, frame).unwrap().save(&args[4])?;
        println!("{}", serde_json::json!({"ok": true, "skipped": "empty_mask"}));
        return Ok(());
    }

    let roi = plan_lama_roi(Bbox { x0, y0, x1, y1 }, fw, fh, 512)?;
    let crop_rgb = crop_rgb_roi(&frame, fw, fh, roi)?;
    let mut crop_msk = Vec::with_capacity(roi.width * roi.height);
    for y in roi.y0..roi.y0 + roi.height {
        let s = y * fw + roi.x0;
        crop_msk.extend_from_slice(&full_mask[s..s + roi.width]);
    }

    let env = ort::init().with_name("inpaint_lama_bin").build()?;
    let mut session = Session::builder(&env)?.commit_from_file(Path::new(&args[1]))?;
    let s = 512usize;
    let mut img_t = vec![0.0f32; 3 * s * s];
    let mut msk_t = vec![0.0f32; s * s];
    for i in 0..s * s {
        img_t[i] = crop_rgb[i * 3] as f32 / 255.0;
        img_t[s * s + i] = crop_rgb[i * 3 + 1] as f32 / 255.0;
        img_t[2 * s * s + i] = crop_rgb[i * 3 + 2] as f32 / 255.0;
        msk_t[i] = if crop_msk[i] > 0 { 1.0 } else { 0.0 };
    }
    let t0 = Instant::now();
    let img_val = Tensor::from_array(([1usize, 3, s, s], img_t))?;
    let msk_val = Tensor::from_array(([1usize, 1, s, s], msk_t))?;
    let outputs = session.run(ort::inputs!["image" => img_val, "mask" => msk_val])?;
    let infer_ms = t0.elapsed().as_secs_f64() * 1000.0;
    let (_, data) = outputs[0].try_extract_tensor::<f32>()?;
    let scale = if data.iter().copied().fold(0.0f32, f32::max) <= 1.01 { 255.0 } else { 1.0 };
    let mut pred = vec![0u8; s * s * 3];
    for i in 0..s * s {
        pred[i * 3] = (data[i] * scale).round().clamp(0.0, 255.0) as u8;
        pred[i * 3 + 1] = (data[s * s + i] * scale).round().clamp(0.0, 255.0) as u8;
        pred[i * 3 + 2] = (data[2 * s * s + i] * scale).round().clamp(0.0, 255.0) as u8;
    }
    composite_roi_back(&mut frame, fw, fh, roi, &pred, &crop_msk)?;
    image::RgbImage::from_raw(w, h, frame).unwrap().save(&args[4])?;
    println!("{}", serde_json::json!({"ok": true, "engine": "inpaint-lama", "infer_ms": (infer_ms * 10.0).round() / 10.0, "roi": roi}));
    Ok(())
}
