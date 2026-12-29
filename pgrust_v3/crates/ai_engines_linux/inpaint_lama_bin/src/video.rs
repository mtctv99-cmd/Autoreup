//! Stream a chunk through a persistent LaMa backend. FFmpeg reads audio from the
//! same source interval independently; the raw pipe carries video only.
use super::{fused::Engine, paint, reuse::Stamp, Bbox, ResultBox};
use ai_engines::dialogue::OverlaySurvey;
use serde_json::{json, Value};
use std::io::{Read, Write};
use std::process::{Child, Command, Stdio};

struct Process(Child);
impl Drop for Process {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

struct Region {
    b: Bbox,
    sub: bool,
    start: u64,
    end: u64,
}
fn number(v: &Value, k: &str) -> ResultBox<u64> {
    v[k].as_u64()
        .or_else(|| match k {
            "width" => v["w"].as_u64(),
            "height" => v["h"].as_u64(),
            _ => None,
        })
        .ok_or_else(|| format!("missing integer {k}").into())
}
impl Region {
    fn parse(v: &Value, w: usize, h: usize) -> ResultBox<Self> {
        let x = number(v, "x")?;
        let y = number(v, "y")?;
        let x1 = x.saturating_add(number(v, "width")?).min(w as u64);
        let y1 = y.saturating_add(number(v, "height")?).min(h as u64);
        if x >= x1 || y >= y1 {
            return Err("empty or offscreen cleanup region".into());
        }
        Ok(Self {
            b: Bbox {
                x0: x as u32,
                y0: y as u32,
                x1: x1 as u32,
                y1: y1 as u32,
            },
            sub: match v["kind"].as_str().or_else(|| v["label"].as_str()) {
                Some("subtitle") => true,
                Some("logo" | "watermark") => false,
                _ => return Err("invalid cleanup region kind".into()),
            },
            start: v["start_ms"].as_u64().unwrap_or(0),
            end: v["end_ms"].as_u64().unwrap_or(u64::MAX),
        })
    }
}

// Detect glyph strokes, not the entire box. Reject flat highlights and isolated
// noise by requiring nearby contrast and a cluster of edge pixels. Extend past
// the detected strokes to include anti-aliasing, outlines and drop shadows.
fn glyph_mask(
    rgb: &[u8],
    mask: &mut [u8],
    w: usize,
    h: usize,
    r: &Region,
    survey: Option<&OverlaySurvey>,
    mut fade: Option<(&mut [u8], u8)>,
) -> Option<Bbox> {
    let b = r.b;
    let pad = if r.sub {
        (h / 216).clamp(2, 10)
    } else {
        (h / 270).clamp(2, 9)
    };
    let step = pad + 1;
    let tile = (h / 60).clamp(8, 36);
    let cols = (b.width() as usize).div_ceil(tile);
    let rows = (b.height() as usize).div_ceil(tile);
    let mut density = vec![0usize; cols * rows];
    let mut seeds = Vec::new();
    let light = |i: usize| -> i32 {
        (rgb[i * 3] as i32 + 2 * rgb[i * 3 + 1] as i32 + rgb[i * 3 + 2] as i32) / 4
    };
    let (left, top) = (b.x0 as usize, b.y0 as usize);
    for y in top..b.y1 as usize {
        for x in left..b.x1 as usize {
            let i = y * w + x;
            if !r.sub && survey.is_some_and(|s| s.logo_stroke(i)) {
                let cell = (y - top) / tile * cols + (x - left) / tile;
                density[cell] += 1;
                seeds.push((x, y, cell));
                continue;
            }
            let [a, g, c] = [rgb[3 * i], rgb[3 * i + 1], rgb[3 * i + 2]];
            let l = light(i);
            let white = a.max(g).max(c) - a.min(g).min(c) <= if r.sub { 48 } else { 68 };
            let yellow = a > 185 && g > 148 && c < 132;
            // A fading caption can drop below 130. Only relax thresholds at
            // coordinates with a recent strong stroke in this subtitle region.
            // Require contrast on every frame and never renew from a weak edge.
            let age = if r.sub {
                fade.as_ref().map_or(0, |(history, _)| history[i])
            } else {
                0
            };
            let strong = white && l >= if r.sub { 184 } else { 137 } || yellow;
            if !strong && !(age > 0 && white && l >= 64) {
                if age > 0 {
                    fade.as_mut().unwrap().0[i] = 0;
                }
                continue;
            }
            let contrast = [
                y * w + x.saturating_sub(step),
                y * w + (x + step).min(w - 1),
                y.saturating_sub(step) * w + x,
                (y + step).min(h - 1) * w + x,
            ]
            .iter()
            .map(|&j| l - light(j))
            .max()
            .unwrap();
            let fresh = strong && contrast >= if r.sub { 83 } else { 36 };
            let fading = age > 0 && contrast >= 32;
            if r.sub {
                if let Some((history, ttl)) = &mut fade {
                    history[i] = if fresh {
                        *ttl
                    } else if fading {
                        age - 1
                    } else {
                        0
                    };
                }
            }
            if !fresh && !fading {
                continue;
            }
            let cell = (y - top) / tile * cols + (x - left) / tile;
            density[cell] += 1;
            seeds.push((x, y, cell));
        }
    }
    if seeds.len() < tile * 2 {
        return None;
    }
    let mut bounds = Bbox {
        x0: w as u32,
        y0: h as u32,
        x1: 0,
        y1: 0,
    };
    for (x, y, k) in seeds {
        let (cx, cy) = (k % cols, k / cols);
        let clustered = (cy.saturating_sub(1)..=(cy + 1).min(rows - 1)).any(|row| {
            (cx.saturating_sub(1)..=(cx + 1).min(cols - 1))
                .any(|col| density[row * cols + col] >= tile)
        });
        if !clustered {
            continue;
        }
        let x0 = x.saturating_sub(pad);
        let x1 = (x + pad + 1).min(w);
        let y0 = y.saturating_sub(pad);
        let y1 = (y + pad + 1).min(h);
        for row in y0..y1 {
            mask[row * w + x0..row * w + x1].fill(255);
        }
        bounds.x0 = bounds.x0.min(x0 as u32);
        bounds.x1 = bounds.x1.max(x1 as u32);
        bounds.y0 = bounds.y0.min(y0 as u32);
        bounds.y1 = bounds.y1.max(y1 as u32);
    }
    (bounds.x0 < bounds.x1).then_some(bounds)
}

#[test]
fn cleanup_masks_only_clustered_strokes_inside_active_regions() {
    let (w, h) = (160, 96);
    for (region, color, subtitle) in [
        (
            json!({"x":8,"y":8,"w":128,"h":64,"label":"logo"}),
            [255; 3],
            false,
        ),
        (
            json!({"x":8,"y":8,"width":128,"height":64,"kind":"subtitle"}),
            [255, 220, 0],
            true,
        ),
    ] {
        let r = Region::parse(&region, w, h).unwrap();
        assert_eq!(r.sub, subtitle);
        let mut rgb = vec![0; w * h * 3];
        let mut mask = vec![0; w * h];
        assert!(glyph_mask(&rgb, &mut mask, w, h, &r, None, None).is_none());
        for y in 20..45 {
            for x in [18, 19, 26, 27, 148, 149] {
                let i = (y * w + x) * 3;
                rgb[i..i + 3].copy_from_slice(&color);
            }
        }
        assert!(glyph_mask(&rgb, &mut mask, w, h, &r, None, None).is_some());
        assert_eq!(mask[30 * w + 18], 255);
        assert_eq!(mask[30 * w + 75], 0);
        assert_eq!(mask[30 * w + 148], 0);
    }
}

#[test]
fn fade_only_tracks_recent_subtitle_strokes() {
    let (w, h) = (160, 96);
    let r = Region::parse(
        &json!({"x":8,"y":8,"width":128,"height":64,"kind":"subtitle"}),
        w,
        h,
    )
    .unwrap();
    let mut history = vec![0; w * h];
    for (level, expected) in [
        (130, false),
        (250, true),
        (180, true),
        (130, true),
        (95, true),
        (95, false),
        (255, true),
        (0, false),
        (130, false),
    ] {
        let mut rgb = vec![0; 3 * w * h];
        let mut mask = vec![0; w * h];
        for y in 20..45 {
            for x in [18, 19, 26, 27, 100, 101] {
                let i = 3 * (y * w + x);
                rgb[i..i + 3].fill(if x >= 100 { 130 } else { level });
            }
        }
        let found = glyph_mask(&rgb, &mut mask, w, h, &r, None, Some((&mut history, 3)));
        assert_eq!(found.is_some(), expected);
        assert_eq!(mask[30 * w + 18] != 0, expected);
        assert_eq!(mask[30 * w + 100], 0);
    }
}

// One pending crop at a time keeps memory independent of the region count.
struct MergeScratch {
    candidate: Vec<u8>,
    previous: Vec<u8>,
    ages: Vec<u8>,
}
impl MergeScratch {
    fn new(pixels: usize) -> Self {
        Self {
            candidate: vec![0; pixels],
            previous: vec![0; pixels],
            ages: vec![0; pixels],
        }
    }
}

fn compatible_union(a: Bbox, b: Bbox, w: usize, h: usize) -> ResultBox<Option<Bbox>> {
    use ai_engines::inpaint::plan_lama_context;
    let roi = plan_lama_context(a, w, h, true)?;
    let union = Bbox {
        x0: a.x0.min(b.x0),
        y0: a.y0.min(b.y0),
        x1: a.x1.max(b.x1),
        y1: a.y1.max(b.y1),
    };
    Ok(
        (roi == plan_lama_context(b, w, h, true)? && roi == plan_lama_context(union, w, h, true)?)
            .then_some(union),
    )
}

fn rows(b: Bbox, w: usize) -> impl Iterator<Item = std::ops::Range<usize>> {
    (b.y0 as usize..b.y1 as usize).map(move |y| y * w + b.x0 as usize..y * w + b.x1 as usize)
}

#[allow(clippy::too_many_arguments)]
fn paint_regions(
    frame: &mut [u8],
    mask: &mut [u8],
    w: usize,
    h: usize,
    regions: &[Region],
    t: u64,
    survey: Option<&OverlaySurvey>,
    history: &mut [u8],
    fade_frames: u8,
    mut merge: Option<&mut MergeScratch>,
    mut apply: impl FnMut(usize, &mut [u8], &[u8], Bbox) -> ResultBox<()>,
) -> ResultBox<[bool; 2]> {
    let mut painted = [false; 2];
    if let Some(s) = merge.as_deref_mut() {
        s.previous.copy_from_slice(history);
    }
    let mut active = regions
        .iter()
        .enumerate()
        .filter(|(_, r)| r.start <= t && t < r.end)
        .peekable();
    while let Some((index, r)) = active.next() {
        let fades = |r: &Region| r.sub && r.start == 0 && r.end == u64::MAX;
        let fade = fades(r).then_some((&mut *history, fade_frames));
        let Some(mut target) = glyph_mask(frame, mask, w, h, r, survey, fade) else {
            continue;
        };
        painted[r.sub as usize] = true;
        if let Some(s) = merge.as_deref_mut() {
            // Probe adjacent active regions before compositing. Do not consume an
            // incompatible candidate: detect it again on the painted frame.
            while let Some(&(_, next)) = active.peek() {
                let fade = fades(next).then(|| {
                    // Overlapping subtitles must age only once within a union.
                    for row in rows(next.b, w) {
                        s.ages[row.clone()].copy_from_slice(&s.previous[row]);
                    }
                    (s.ages.as_mut_slice(), fade_frames)
                });
                let Some(b) = glyph_mask(frame, &mut s.candidate, w, h, next, survey, fade) else {
                    break;
                };
                let Some(union) = compatible_union(target, b, w, h)? else {
                    for row in rows(b, w) {
                        s.candidate[row].fill(0);
                    }
                    break;
                };
                if fades(next) {
                    for row in rows(next.b, w) {
                        history[row.clone()].copy_from_slice(&s.ages[row]);
                    }
                }
                for row in rows(b, w) {
                    for (dst, src) in mask[row.clone()].iter_mut().zip(&mut s.candidate[row]) {
                        *dst |= *src;
                        *src = 0;
                    }
                }
                target = union;
                painted[next.sub as usize] = true;
                active.next();
            }
        }
        apply(index, frame, mask, target)?;
        for row in rows(target, w) {
            mask[row].fill(0);
        }
    }
    Ok(painted)
}

pub(super) fn run(model: Option<&str>, path: &str) -> ResultBox<()> {
    let v: Value = serde_json::from_slice(&std::fs::read(path)?)?;
    let (w, h) = (
        number(&v, "width")? as usize,
        number(&v, "height")? as usize,
    );
    if w == 0 || h == 0 || w > 16384 || h > 16384 || w * h > 36_000_000 {
        return Err("invalid video dimensions".into());
    }
    let mut regions = v["regions"]
        .as_array()
        .ok_or("missing regions")?
        .iter()
        .map(|r| Region::parse(r, w, h))
        .collect::<ResultBox<Vec<_>>>()?;

    let fps = v["fps"].as_str().ok_or("missing frame rate")?;
    let (n, d) = fps.split_once('/').ok_or("expected rational frame rate")?;
    let rate = n.parse::<u32>()? as f64 / d.parse::<u32>()? as f64;
    if !(1.0..=240.0).contains(&rate) {
        return Err("invalid frame rate".into());
    }
    let start_ms = number(&v, "start_ms")?;
    let duration_ms = number(&v, "duration_ms")?;
    let start = format!("{:.3}", start_ms as f64 / 1000.);
    let duration = format!("{:.3}", duration_ms as f64 / 1000.);
    let source = v["source"].as_str().ok_or("missing source")?;
    let ffmpeg = v["ffmpeg"].as_str().ok_or("missing ffmpeg")?;
    let common = ["-hide_banner", "-loglevel", "error", "-nostdin", "-xerror"];
    let source_args = ["-ss", &start, "-t", &duration, "-i", source];
    let cues = v["segments"]
        .as_array()
        .into_iter()
        .flatten()
        .map(|s| Ok((number(s, "start_ms")?, number(s, "end_ms")?)))
        .collect::<ResultBox<Vec<_>>>()?;
    let points = ai_engines::dialogue::sample_frames(&cues, start_ms, duration_ms, rate);
    let mut survey = ai_engines::dialogue::OverlaySurvey::new(w, h);
    if !points.is_empty() {
        // Select from the exact same seek and CFR timeline as the render pass.
        // Transfer only sampled RGB frames, consuming one frame at a time.
        let select = points
            .keys()
            .map(|n| format!("eq(n,{n})"))
            .collect::<Vec<_>>()
            .join("+");
        let mut sampler = Process(
            Command::new(ffmpeg)
                .args(common)
                .args(source_args)
                .args([
                    "-map",
                    "0:v:0",
                    "-an",
                    "-vf",
                    &format!("fps={fps}:start_time=0,select='{select}'"),
                    "-fps_mode",
                    "passthrough",
                    "-pix_fmt",
                    "rgb24",
                    "-f",
                    "rawvideo",
                    "pipe:1",
                ])
                .stdout(Stdio::piped())
                .spawn()?,
        );
        let mut reader = sampler.0.stdout.take().ok_or("missing sample stream")?;
        let mut frame = vec![0; w * h * 3];
        for (&n, ids) in &points {
            reader
                .read_exact(&mut frame)
                .map_err(|e| format!("missing survey frame {n}: {e}"))?;
            survey.observe(&frame, ids);
        }
        drop(reader);
        if !sampler.0.wait()?.success() {
            return Err("sample decoding failed".into());
        }
        survey.finish();
        if !v["explicit_regions"].as_bool().unwrap_or(false) {
            for (sub, boxes) in [
                (true, survey.envelope.into_iter().collect::<Vec<_>>()),
                (false, survey.logos()),
            ] {
                let enabled = v[if sub { "detect_sub" } else { "detect_logo" }]
                    .as_bool()
                    .unwrap_or(true);
                if !enabled
                    || boxes.is_empty()
                    || regions
                        .iter()
                        .any(|r| r.sub == sub && (r.start != 0 || r.end != u64::MAX))
                {
                    continue;
                }
                regions.retain(|r| r.sub != sub);
                regions.extend(boxes.into_iter().map(|b| Region {
                    b,
                    sub,
                    start: 0,
                    end: u64::MAX,
                }));
                if sub {
                    for (&id, &b) in &survey.shifted {
                        let (start, end) = cues[id];
                        regions.push(Region { b, sub, start, end });
                    }
                }
            }
        }
    }
    let report = json!({"segments":survey.samples/3,"samples":survey.samples,"unique_frames":points.len(),"subtitle_hits":survey.hits,"longest":survey.longest,"envelope":survey.envelope,"logos":survey.logos(),"regions":regions.iter().map(|r|json!({"bbox":r.b,"subtitle":r.sub,"start_ms":r.start,"end_ms":r.end})).collect::<Vec<_>>()});
    let Some(model) = model else {
        println!("{report}");
        return Ok(());
    };
    let encode = v["encode_args"]
        .as_array()
        .ok_or("missing encoder args")?
        .iter()
        .map(|s| s.as_str().ok_or("bad encoder arg"))
        .collect::<Result<Vec<_>, _>>()?;
    let gpu = v["gpu"].as_bool().unwrap_or(false);
    let mut session = Engine::new(model, gpu, true)?;
    let reuse = std::env::var("PGRUST_LAMA_REUSE").as_deref() == Ok("g6");
    let merge_enabled = !reuse
        && regions.len() > 1
        && std::env::var("PGRUST_LAMA_MERGE_MASKS").as_deref() == Ok("1");
    let mut merge = merge_enabled.then(|| MergeScratch::new(w * h));
    let mut boundaries: Vec<u64> = cues.iter().flat_map(|&(a, b)| [a, b]).collect();
    boundaries.sort_unstable();
    // Keep a bounded number of independent, never shared region anchors.
    let mut anchors: Vec<_> = (0..if reuse { regions.len().min(4) } else { 0 })
        .map(|_| None)
        .collect();
    let mut reused = 0u64;
    let mut dec = Process(
        Command::new(ffmpeg)
            .args(common)
            .args(source_args)
            .args([
                "-map",
                "0:v:0",
                "-an",
                "-vf",
                &format!("fps={fps}:start_time=0"),
                "-pix_fmt",
                "rgb24",
                "-f",
                "rawvideo",
                "pipe:1",
            ])
            .stdout(Stdio::piped())
            .spawn()?,
    );
    let mut enc = Process(
        Command::new(ffmpeg)
            .args(common)
            .args([
                "-f",
                "rawvideo",
                "-pixel_format",
                "rgb24",
                "-video_size",
                &format!("{w}x{h}"),
                "-framerate",
                fps,
                "-i",
                "pipe:0",
            ])
            .args(source_args)
            .args(["-t", &duration])
            .args(encode)
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .spawn()?,
    );
    let mut input = dec.0.stdout.take().ok_or("missing source pipe")?;
    let mut output = enc.0.stdin.take().ok_or("missing encoder pipe")?;
    let mut frame = vec![0u8; w * h * 3];
    let mut mask = vec![0u8; w * h];
    let mut history = vec![0u8; w * h];
    let fade_frames = (rate * 0.5).ceil() as u8;
    let mut frames = 0u64;
    let mut calls = 0u64;
    let mut infer_ms = 0.;
    let mut counts = [0u64; 2];
    let mut qa = ai_engines::cleanup_qa::CleanupQa::default();
    let samples = ai_engines::cleanup_qa::CleanupQa::sample_indices(
        &points.keys().copied().collect::<Vec<_>>(),
        (rate * duration_ms as f64 / 1000.).round() as u64,
    );
    while input.read(&mut frame[..1])? != 0 {
        input.read_exact(&mut frame[1..])?;
        let t = start_ms.saturating_add((frames as f64 * 1000. / rate).round() as u64);
        let source_sample = samples.contains(&frames).then(|| frame.clone());
        let cue = boundaries.partition_point(|&edge| edge <= t);
        let painted = paint_regions(
            &mut frame,
            &mut mask,
            w,
            h,
            &regions,
            t,
            Some(&survey),
            &mut history,
            fade_frames,
            merge.as_mut(),
            |index, frame, mask, b| {
                let cache = anchors.get_mut(index).map(|slot| {
                    (
                        slot,
                        Stamp {
                            frame: frames,
                            cue,
                            target: b,
                        },
                    )
                });
                let was_fallback = session.fallback;
                let (_, ms) = paint(&mut session, frame, mask, w, h, b, true, cache)?;
                if !was_fallback && session.fallback {
                    anchors.fill_with(|| None);
                }
                if let Some(ms) = ms {
                    calls += 1;
                    infer_ms += ms;
                } else {
                    reused += 1;
                }
                Ok(())
            },
        )?;
        for i in 0..2 {
            counts[i] += u64::from(painted[i]);
        }
        if let Some(before) = source_sample {
            for r in regions.iter().filter(|r| r.start <= t && t < r.end) {
                qa.observe(frames, &before, &frame, w, r.b, r.sub);
            }
        }
        output.write_all(&frame)?;
        frames += 1;
    }
    drop(output);
    if !dec.0.wait()?.success() || !enc.0.wait()?.success() {
        return Err("video decoder or encoder failed".into());
    }
    if frames == 0 || (frames as f64 - rate * duration_ms as f64 / 1000.).abs() > 2.0 {
        return Err(format!("unexpected decoded frame count: {frames}").into());
    }
    println!(
        "{}",
        json!({"engine":"lama","qa":qa.report(),"survey":report,"context_resize":true,"gpu":gpu,"frames":frames,"logo_frames":counts[0],"subtitle_frames":counts[1],"inferences":calls,"infer_ms":infer_ms,"backend":session.backend(),"fused_inferences":session.fused_calls,"fused_fallback":session.fallback,"reuse_mode":if reuse {"g6"}else{"off"},"reused_regions":reused,"merge_masks":merge_enabled})
    );
    Ok(())
}

#[cfg(test)]
mod merge_tests {
    use super::*;
    fn region(x: u32, sub: bool) -> Region {
        Region {
            b: Bbox {
                x0: x,
                y0: 16,
                x1: x + 64,
                y1: 96,
            },
            sub,
            start: 0,
            end: u64::MAX,
        }
    }
    fn mock(w: usize, h: usize, x: usize, enabled: bool, duplicate: bool) -> (usize, Vec<u8>) {
        let mut frame = vec![0; w * h * 3];
        for left in [32, x + 16] {
            for y in 32..72 {
                for col in left..left + 3 {
                    let i = 3 * (y * w + col);
                    frame[i..i + 3].fill(255);
                }
            }
        }
        let mut regions = vec![region(16, false), region(x as u32, true)];
        if duplicate {
            regions.push(region(x as u32, true));
        }
        let mut expired = region(16, true);
        expired.end = 100;
        regions.push(expired);
        let mut mask = vec![0; w * h];
        let mut scratch = enabled.then(|| MergeScratch::new(w * h));
        let mut calls = 0;
        let kinds = paint_regions(
            &mut frame,
            &mut mask,
            w,
            h,
            &regions,
            100,
            None,
            &mut vec![0; w * h],
            3,
            scratch.as_mut(),
            |idx, rgb, m, b| {
                assert!(idx < 2);
                calls += 1;
                for row in rows(b, w) {
                    for i in row {
                        if m[i] != 0 {
                            rgb[3 * i..3 * i + 3].fill(7);
                        }
                    }
                }
                Ok(())
            },
        )
        .unwrap();
        assert_eq!(kinds, [true, true]);
        assert!(mask.iter().all(|&p| p == 0));
        assert_eq!(frame[3 * (40 * w + 32)], 7);
        assert_eq!(frame[3 * (40 * w + x + 16)], 7);
        assert_eq!(frame[3 * (40 * w + 90)], 0);
        (calls, frame)
    }
    #[test]
    fn identical_canvas_unions_disjoint_masks_and_duplicate_strokes() {
        for (w, h, x, expected) in [
            (512, 512, 400, 1),
            (1920, 1080, 160, 1),
            (1920, 1080, 1500, 2),
        ] {
            let (calls, baseline) = mock(w, h, x, false, false);
            assert_eq!(calls, 2);
            for duplicate in [false, true] {
                let (calls, output) = mock(w, h, x, true, duplicate);
                assert_eq!(calls, expected);
                assert_eq!(output, baseline);
            }
        }
    }
    #[test]
    fn overlapping_fade_ages_once_per_frame() {
        let (w, h) = (512, 512);
        let mut history = vec![0; w * h];
        let mut scratch = MergeScratch::new(w * h);
        let regions = [region(16, true), region(20, true)];
        for (level, age, calls_expected) in [(255, 2, 1), (100, 1, 1), (100, 0, 1), (100, 0, 0)] {
            let mut frame = vec![0; w * h * 3];
            for y in 32..72 {
                let i = 3 * (y * w + 32);
                frame[i..i + 9].fill(level);
            }
            let mut calls = 0;
            paint_regions(
                &mut frame,
                &mut vec![0; w * h],
                w,
                h,
                &regions,
                0,
                None,
                &mut history,
                2,
                Some(&mut scratch),
                |_, _, _, _| {
                    calls += 1;
                    Ok(())
                },
            )
            .unwrap();
            assert_eq!(history[40 * w + 32], age);
            assert_eq!(calls, calls_expected);
        }
    }
}
