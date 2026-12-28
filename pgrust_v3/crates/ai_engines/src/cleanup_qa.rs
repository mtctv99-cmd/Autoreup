//! Advisory comparison of source and painted RGB pixels, before encoding.
//! Measures recurring bright edges and texture loss, not semantic OCR.
use crate::vision::Bbox;
use serde_json::{json, Value};

#[derive(Default)]
struct Scores {
    samples: usize,
    suspect: usize,
}
impl Scores {
    fn count(&mut self, suspect: bool) {
        self.samples += 1;
        self.suspect += usize::from(suspect);
    }
    fn report(&self) -> Value {
        json!({"status":status(self.samples,self.suspect),"samples":self.samples,"suspect":self.suspect})
    }
}
fn status(samples: usize, suspect: usize) -> &'static str {
    if suspect > 0 {
        "warning"
    } else if samples == 0 {
        "not_measured"
    } else {
        "ok"
    }
}

#[derive(Default)]
pub struct CleanupQa {
    frames: Vec<u64>,
    logo: Scores,
    subtitle: Scores,
    blur: Scores,
}
impl CleanupQa {
    pub fn sample_indices(cues: &[u64], frames: u64) -> Vec<u64> {
        let n = if cues.is_empty() {
            frames as usize
        } else {
            cues.len()
        };
        let size = n.min(8);
        (0..size)
            .map(|k| {
                let i = (2 * k + 1) * n / (2 * size);
                cues.get(i).copied().unwrap_or(i as u64)
            })
            .collect()
    }
    pub fn observe(
        &mut self,
        frame: u64,
        before: &[u8],
        after: &[u8],
        width: usize,
        b: Bbox,
        sub: bool,
    ) {
        if self.frames.last() != Some(&frame) {
            self.frames.push(frame);
        }
        let height = before.len() / (3 * width);
        let mut edges = 0;
        let mut retained = 0;
        let (mut texture, mut context, mut inner, mut outer) = (0u64, 0u64, 0u64, 0u64);
        let light = |rgb: &[u8], i: usize| {
            (rgb[i * 3] as i32 + 2 * rgb[i * 3 + 1] as i32 + rgb[i * 3 + 2] as i32) / 4
        };
        let (x0, x1, y0, y1) = (b.x0 as usize, b.x1 as usize, b.y0 as usize, b.y1 as usize);
        for y in y0.saturating_sub(8)..(y1 + 8).min(height.saturating_sub(1)) {
            for x in x0.saturating_sub(8)..(x1 + 8).min(width.saturating_sub(1)) {
                let i = y * width + x;
                let l = light(after, i);
                let gradient = (l - light(after, i + 1))
                    .abs()
                    .max((l - light(after, i + width)).abs()) as u64;
                if x < x0 || x >= x1 || y < y0 || y >= y1 {
                    context += gradient;
                    outer += 1;
                    continue;
                }
                texture += gradient;
                inner += 1;
                let original = light(before, i);
                if original < if sub { 180 } else { 135 } {
                    continue;
                }
                let contrast = |rgb: &[u8], l: i32| {
                    l - light(rgb, i + 1)
                        .min(light(rgb, i + width))
                        .min(light(rgb, i.saturating_sub(1).max(y * width)))
                        .min(light(rgb, i.saturating_sub(width)))
                };
                let threshold = if sub { 60 } else { 35 };
                if contrast(before, original) >= threshold {
                    edges += 1;
                    if (original - l).abs() <= 25 && contrast(after, l) >= threshold {
                        retained += 1;
                    }
                }
            }
        }
        if edges >= 16 {
            let score = if sub {
                &mut self.subtitle
            } else {
                &mut self.logo
            };
            score.count(retained * 100 >= edges * 35);
        }
        if outer > 0 && inner > 0 && context >= outer * 8 {
            self.blur
                .count((texture as f64 / inner as f64) < 0.25 * (context as f64 / outer as f64));
        }
    }
    pub fn report(&self) -> Value {
        let samples = self.logo.samples + self.subtitle.samples + self.blur.samples;
        let suspect = self.logo.suspect + self.subtitle.suspect + self.blur.suspect;
        json!({"status":status(samples,suspect),"samples":self.frames.len(),"frame_indices":self.frames,
        "subtitle":self.subtitle.report(),"logo":self.logo.report(),"blur":self.blur.report(),
        "method":"pre_encode_rgb_edges_v1","min_edges":16,"retained_pct":35,"context_min_gradient":8,"blur_below_context_pct":25})
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn bounded_samples_and_advisory_checks() {
        assert_eq!(CleanupQa::sample_indices(&[], 5000).len(), 8);
        assert_eq!(CleanupQa::sample_indices(&[20, 40], 5000), vec![20, 40]);
        let mut qa = CleanupQa::default();
        assert_eq!(qa.report()["status"], "not_measured");
        let b = Bbox {
            x0: 8,
            y0: 8,
            x1: 24,
            y1: 24,
        };
        let mut before = vec![0; 32 * 32 * 3];
        for i in (0..1024).step_by(2) {
            before[i * 3..i * 3 + 3].fill(255);
        }
        qa.observe(1, &before, &before, 32, b, true);
        assert_eq!(qa.report()["subtitle"]["status"], "warning");
        let mut after = before.clone();
        for y in 8..24 {
            after[(y * 32 + 8) * 3..(y * 32 + 24) * 3].fill(127);
        }
        qa.observe(2, &before, &after, 32, b, false);
        assert_eq!(qa.report()["logo"]["status"], "ok");
        assert_eq!(qa.report()["blur"]["status"], "warning");
    }
}
