//! `Carve/LaMa-ONNX` (`lama_fp32.onnx`) 512x512 ROI inpainter using `ai_engines::inpaint`.

mod fused;
mod reuse;
mod video;
use std::path::Path;
use std::time::Instant;

use ai_engines::inpaint::{composite_roi_back, crop_rgb_roi, plan_lama_context};
use ai_engines::vision::Bbox;
use ort::{session::Session, value::Tensor};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<String> = std::env::args().collect();
    if args.len() == 4 && args[2] == "--video" {
        return video::run(Some(&args[1]), &args[3]);
    }
    if args.len() == 3 && args[1] == "--plan" {
        return video::run(None, &args[2]);
    }
    if args.len() != 5 && !(args.len() == 6 && args[5] == "--context-resize") {
        return Err("usage: inpaint_lama_bin <lama_fp32.onnx> <frame.png> <mask.png> <out.png> [--context-resize]".into());
    }
    let img = image::open(&args[2])?.to_rgb8();
    let (w, h) = img.dimensions();
    let mask_img = image::open(&args[3])?.to_luma8();
    if mask_img.dimensions() != (w, h) {
        return Err("mask and frame dimensions must match".into());
    }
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
        image::RgbImage::from_raw(w, h, frame)
            .unwrap()
            .save(&args[4])?;
        println!(
            "{}",
            serde_json::json!({"ok": true, "skipped": "empty_mask"})
        );
        return Ok(());
    }

    let context =
        args.len() == 6 || std::env::var("PGRUST_LAMA_CONTEXT_RESIZE").as_deref() == Ok("1");
    let mut session = fused::Engine::new(
        &args[1],
        std::env::var("PGRUST_LAMA_GPU").as_deref() == Ok("1"),
        false,
    )?;
    let (roi, infer_ms) = paint(
        &mut session,
        &mut frame,
        &full_mask,
        fw,
        fh,
        Bbox { x0, y0, x1, y1 },
        context,
        None,
    )?;
    let (rw, rh) = (roi.width, roi.height);
    image::RgbImage::from_raw(w, h, frame)
        .unwrap()
        .save(&args[4])?;
    println!(
        "{}",
        serde_json::json!({"ok": true, "engine": "inpaint-lama", "infer_ms": (infer_ms.unwrap_or_default() * 10.0).round() / 10.0, "roi": roi, "context_requested":context,"resized": rw!=512 || rh!=512})
    );
    Ok(())
}

// Map all touched pixels to the model grid. Nearest-neighbor downsampling alone
// can erase a one-pixel stroke. Upsampling fills the complete source footprint.
fn model_mask(src: &[u8], w: usize, h: usize) -> Vec<u8> {
    let mut out = vec![0; 512 * 512];
    for (i, &v) in src.iter().enumerate() {
        if v == 0 {
            continue;
        }
        let x = i % w;
        let y = i / w;
        for j in y * 512 / h..((y + 1) * 512).div_ceil(h) {
            out[j * 512 + x * 512 / w..j * 512 + ((x + 1) * 512).div_ceil(w)].fill(255);
        }
    }
    out
}

#[test]
fn preserves_thin_edges_and_scales_small_images() {
    let mut src = vec![0; 1024 * 2];
    src[0] = 1;
    src[2047] = 1;
    let m = model_mask(&src, 1024, 2);
    assert_eq!(m[0], 255);
    assert_eq!(m[512 * 512 - 1], 255);
    assert_eq!(m[511], 0);
    assert!(model_mask(&[1], 1, 1).iter().all(|&x| x == 255));
}

type ResultBox<T> = Result<T, Box<dyn std::error::Error>>;
fn new_session(model: &str, gpu: bool) -> ResultBox<Session> {
    let env = ort::init().with_name("inpaint_lama_bin").build()?;
    let mut builder = Session::builder(&env)?;
    #[cfg(not(feature = "cuda-runtime"))]
    if gpu {
        return Err("GPU requested but build lacks cuda-runtime feature".into());
    }
    #[cfg(feature = "cuda-runtime")]
    if gpu {
        let device = std::env::var("PGRUST_LAMA_DEVICE")
            .unwrap_or_else(|_| "0".into())
            .parse::<i32>()?;
        builder = builder.with_execution_providers([ort::ep::CUDA::default()
            .with_device_id(device)
            .build()
            .error_on_failure()])?;
    }
    Ok(builder.commit_from_file(Path::new(model))?)
}
fn paint(
    session: &mut fused::Engine,
    frame: &mut [u8],
    full_mask: &[u8],
    fw: usize,
    fh: usize,
    target: Bbox,
    context: bool,
    mut cache: Option<(&mut Option<reuse::Anchor>, reuse::Stamp)>,
) -> ResultBox<(ai_engines::inpaint::RoiCrop, Option<f64>)> {
    let Bbox { x0, y0, x1, y1 } = target;
    let roi = plan_lama_context(Bbox { x0, y0, x1, y1 }, fw, fh, context)?;
    let crop_rgb = crop_rgb_roi(frame, fw, fh, roi)?;
    let mut crop_msk = Vec::with_capacity(roi.width * roi.height);
    for y in roi.y0..roi.y0 + roi.height {
        let s = y * fw + roi.x0;
        crop_msk.extend_from_slice(&full_mask[s..s + roi.width]);
    }

    // Limit memory on UHD and unusually wide subtitle boxes.
    if roi.width * roi.height > 1024 * 1024 {
        cache = None;
    }
    if let Some((slot, stamp)) = &mut cache {
        if let Some(anchor) = slot.as_mut() {
            if anchor.accepts(*stamp, roi, &crop_msk, &crop_rgb) {
                composite_roi_back(frame, fw, fh, roi, &anchor.pred, &crop_msk)?;
                return Ok((roi, None));
            }
        }
    }
    let rw = roi.width as u32;
    let rh = roi.height as u32;
    let crop_rgb = image::RgbImage::from_raw(rw, rh, crop_rgb).ok_or("bad RGB crop")?;
    let input_rgb =
        image::imageops::resize(&crop_rgb, 512, 512, image::imageops::FilterType::Triangle)
            .into_raw();
    let input_mask = model_mask(&crop_msk, roi.width, roi.height);
    let (pred, infer_ms) = session.predict(&input_rgb, &input_mask)?;
    let pred = image::RgbImage::from_raw(512, 512, pred).ok_or("bad prediction")?;
    let pred =
        image::imageops::resize(&pred, rw, rh, image::imageops::FilterType::CatmullRom).into_raw();
    composite_roi_back(frame, fw, fh, roi, &pred, &crop_msk)?;
    if let Some((slot, stamp)) = cache {
        *slot = Some(reuse::Anchor::new(
            stamp,
            roi,
            crop_msk,
            crop_rgb.into_raw(),
            pred,
        ));
    }
    Ok((roi, Some(infer_ms)))
}
fn ort_predict(
    session: &mut Session,
    input_rgb: &[u8],
    input_mask: &[u8],
) -> ResultBox<(Vec<u8>, f64)> {
    let s = 512usize;
    let mut img_t = vec![0.0f32; 3 * s * s];
    let mut msk_t = vec![0.0f32; s * s];
    for i in 0..s * s {
        img_t[i] = input_rgb[i * 3] as f32 / 255.0;
        img_t[s * s + i] = input_rgb[i * 3 + 1] as f32 / 255.0;
        img_t[2 * s * s + i] = input_rgb[i * 3 + 2] as f32 / 255.0;
        msk_t[i] = if input_mask[i] > 0 { 1.0 } else { 0.0 };
    }
    let t0 = Instant::now();
    let img_val = Tensor::from_array(([1usize, 3, s, s], img_t))?;
    let msk_val = Tensor::from_array(([1usize, 1, s, s], msk_t))?;
    let outputs = session.run(ort::inputs!["image" => img_val, "mask" => msk_val])?;
    let infer_ms = t0.elapsed().as_secs_f64() * 1000.0;
    let (_, data) = outputs[0].try_extract_tensor::<f32>()?;
    if data.len() != 3 * s * s {
        return Err("unexpected LaMa output size".into());
    }
    if data.iter().any(|v| !v.is_finite()) {
        return Err("nonfinite LaMa prediction".into());
    }
    let scale = if data.iter().copied().fold(0.0f32, f32::max) <= 1.01 {
        255.0
    } else {
        1.0
    };
    let mut pred = vec![0u8; s * s * 3];
    for i in 0..s * s {
        pred[i * 3] = (data[i] * scale).round().clamp(0.0, 255.0) as u8;
        pred[i * 3 + 1] = (data[s * s + i] * scale).round().clamp(0.0, 255.0) as u8;
        pred[i * 3 + 2] = (data[2 * s * s + i] * scale).round().clamp(0.0, 255.0) as u8;
    }
    Ok((pred, infer_ms))
}
