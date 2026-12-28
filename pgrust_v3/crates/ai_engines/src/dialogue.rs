//! Streaming analysis of native-resolution source frames before subtitle burn-in.
use crate::vision::Bbox;
use std::collections::{BTreeMap, BTreeSet};

/// Keys are local to the decoded chunk, timestamps are absolute source ms.
/// A short cue can map multiple sample points to the same source frame.
pub fn sample_frames(
    cues: &[(u64, u64)],
    start: u64,
    duration: u64,
    rate: f64,
) -> BTreeMap<u64, Vec<usize>> {
    let end = start.saturating_add(duration);
    let last = ((duration as f64 * rate / 1000.).round() as u64).saturating_sub(1);
    let mut points = BTreeMap::<_, Vec<usize>>::new();
    for (cue, &(a, b)) in cues.iter().enumerate() {
        let (a, b) = (a.max(start), b.min(end));
        if b <= a {
            continue;
        }
        for pct in [1, 5, 9] {
            let local = a - start + (b - a) * pct / 10;
            let n = (local as f64 * rate / 1000.).floor() as u64;
            points.entry(n.min(last)).or_default().push(cue);
        }
    }
    points
}

pub struct OverlaySurvey {
    w: usize,
    h: usize,
    tile: usize,
    cols: usize,
    votes: Vec<usize>,
    strokes: Vec<u32>,
    lines: Vec<(Bbox, Vec<usize>)>,
    pub shifted: BTreeMap<usize, Bbox>,
    pub samples: usize,
    pub hits: usize,
    pub longest: Option<Bbox>,
    pub envelope: Option<Bbox>,
}

fn union(a: Bbox, b: Bbox) -> Bbox {
    Bbox {
        x0: a.x0.min(b.x0),
        y0: a.y0.min(b.y0),
        x1: a.x1.max(b.x1),
        y1: a.y1.max(b.y1),
    }
}
impl OverlaySurvey {
    pub fn new(w: usize, h: usize) -> Self {
        let tile = (h / 54).clamp(5, 48);
        let cols = w.div_ceil(tile);
        Self {
            w,
            h,
            tile,
            cols,
            votes: vec![0; cols * (h / 5).div_ceil(tile)],
            strokes: vec![0; w * (h / 5)],
            lines: Vec::new(),
            shifted: BTreeMap::new(),
            samples: 0,
            hits: 0,
            longest: None,
            envelope: None,
        }
    }
    fn pad(&self, b: Bbox, dx: usize, dy: usize) -> Bbox {
        Bbox {
            x0: b.x0.saturating_sub(dx as u32),
            y0: b.y0.saturating_sub(dy as u32),
            x1: (b.x1 + dx as u32).min(self.w as u32),
            y1: (b.y1 + dy as u32).min(self.h as u32),
        }
    }
    pub fn observe(&mut self, rgb: &[u8], cues: &[usize]) {
        let weight = cues.len();
        let (w, h, t, cols) = (self.w, self.h, self.tile, self.cols);
        assert_eq!(rgb.len(), 3 * w * h);
        self.samples += weight;
        let gray =
            |i: usize| (rgb[3 * i] as u16 + 2 * rgb[3 * i + 1] as u16 + rgb[3 * i + 2] as u16) / 4;
        let step = (h / 180).max(2);
        let strokes = |x: usize, y: usize, sub: bool| {
            let i = y * w + x;
            let (r, g, b) = (rgb[i * 3], rgb[i * 3 + 1], rgb[i * 3 + 2]);
            let l = gray(i);
            let neutral = r.max(g).max(b) - r.min(g).min(b) <= 60;
            if !(neutral && l >= if sub { 190 } else { 137 }
                || (sub && r > 185 && g > 148 && b < 132))
            {
                return false;
            }
            [
                y * w + x.saturating_sub(step),
                y * w + (x + step).min(w - 1),
                y.saturating_sub(step) * w + x,
                (y + step).min(h - 1) * w + x,
            ]
            .iter()
            .any(|&j| {
                if sub {
                    gray(j) < 110
                } else {
                    gray(j) + 36 <= l
                }
            })
        };
        let mut local = vec![0usize; self.votes.len()];
        for y in 0..h / 5 {
            for x in (0..w / 3).chain(2 * w / 3..w) {
                if strokes(x, y, false) {
                    local[y / t * cols + x / t] += 1;
                    self.strokes[y * w + x] += weight as u32;
                }
            }
        }
        for (vote, n) in self.votes.iter_mut().zip(local) {
            if n >= t {
                *vote += weight;
            }
        }
        // Group neighboring columns of outlined text in overlapping line-height windows.
        let mut best = 0;
        let mut line = None;
        let mut rows = vec![vec![0usize; cols]; h.div_ceil(t)];
        for y in h * 3 / 5..h * 98 / 100 {
            for x in w / 20..w - w / 20 {
                if strokes(x, y, true) {
                    rows[y / t][x / t] += 1;
                }
            }
        }
        for row in h * 3 / 5 / t..rows.len() {
            let mut density = vec![0; cols];
            for band in rows.iter().skip(row).take(4) {
                for (n, v) in density.iter_mut().zip(band) {
                    *n += v;
                }
            }
            let active: Vec<_> = (0..cols)
                .filter(|&x| density[x] >= (t * t * 12 / 100).max(3))
                .collect();
            let mut start = 0;
            while start < active.len() {
                let mut end = start;
                while end + 1 < active.len() && active[end + 1] - active[end] <= 4 {
                    end += 1;
                }
                let (left, right) = (active[start], active[end] + 1);
                let offset = ((left + right) * t).abs_diff(w);
                if offset <= w / 3 && end > start {
                    // Favor centered dialogue over dense chart labels without discarding
                    // a longer translated or off-center line at a recurring height.
                    let score = density[left..right].iter().sum::<usize>() * (w - 2 * offset) / w;
                    if score > best {
                        best = score;
                        line = Some(Bbox {
                            x0: (left * t) as u32,
                            x1: (right * t).min(w) as u32,
                            y0: (row * t) as u32,
                            y1: ((row + 4) * t).min(h) as u32,
                        });
                    }
                }
                start = end + 1;
            }
        }
        if let Some(mut b) = line {
            // Measure the ink centroid. Overlapping windows otherwise choose the
            // first tied window and bias the estimated baseline upward.
            let (mut count, mut sum) = (0usize, 0usize);
            for y in b.y0 as usize..b.y1 as usize {
                for x in b.x0 as usize..b.x1 as usize {
                    if strokes(x, y, true) {
                        count += 1;
                        sum += y;
                    }
                }
            }
            let center = sum / count.max(1);
            b.y0 = center.saturating_sub(t * 3 / 2) as u32;
            b.y1 = (center + t * 3 / 2).min(h) as u32;
            self.lines.push((b, cues.to_vec()));
        }
    }
    /// Require support from distinct source frames, not repeated sample points.
    /// Keep secondary subtitle heights after a layout change, but do not let
    /// isolated charts expand either the longest line or the search envelope.
    pub fn finish(&mut self) {
        let t = self.tile;
        let mut support = vec![0usize; self.h];
        let mut segments = vec![BTreeSet::<usize>::new(); self.h];
        let center = |b: Bbox| ((b.y0 + b.y1) / 2) as usize;
        for (b, ids) in &self.lines {
            let y = center(*b);
            for row in y.saturating_sub(t / 2)..(y + t / 2 + 1).min(self.h) {
                support[row] += 1;
                segments[row].extend(ids);
            }
        }
        let minimum = if self.lines.len() <= 3 {
            1
        } else {
            self.lines.len().div_ceil(8).max(2)
        };
        self.hits = 0;
        self.longest = None;
        self.envelope = None;
        self.shifted.clear();
        let recurring = |y: usize| support[y] >= minimum && segments[y].len() >= 2;
        let anchors: Vec<_> = self
            .lines
            .iter()
            .map(|(b, _)| center(*b))
            .filter(|&y| recurring(y))
            .collect();
        for &(b, ref ids) in &self.lines {
            let y = center(b);
            if support[y] < minimum {
                continue;
            }
            let padded = self.pad(b, t * 5 / 2, t / 2 + 2);
            // Three frames of one chart cannot establish a whole-chunk row.
            // A centered line shifted by up to two text heights can still be
            // cleaned in its own cue if all three distinct frames agree.
            if !anchors.is_empty() && !recurring(y) {
                if support[y] != 3
                    || (b.x0 + b.x1).abs_diff(self.w as u32) > self.w as u32 / 10
                    || !anchors
                        .iter()
                        .any(|&a| a.abs_diff(y) <= 2 * b.height() as usize)
                {
                    continue;
                }
                self.shifted
                    .entry(ids[0])
                    .and_modify(|old| *old = union(*old, padded))
                    .or_insert(padded);
            } else {
                self.envelope = Some(self.envelope.map_or(padded, |old| union(old, padded)));
            }
            self.hits += ids.len();
            if self.longest.is_none_or(|old| old.width() < b.width()) {
                self.longest = Some(b);
            }
        }
    }
    /// Reuse persistent edges even when a white background hides the logo.
    pub fn logo_stroke(&self, index: usize) -> bool {
        self.strokes
            .get(index)
            .is_some_and(|&n| n >= 2 && n as usize * 3 >= self.samples)
    }
    /// Vote per tile so that a brief moving graphic cannot expand the logo mask.
    pub fn logos(&self) -> Vec<Bbox> {
        let mut out = Vec::new();
        for right in [false, true] {
            let mut cells = Vec::new();
            for (i, &n) in self.votes.iter().enumerate() {
                let x = i % self.cols * self.tile;
                let y = i / self.cols * self.tile;
                if n >= 2 && n * 2 >= self.samples && (x >= self.w / 2) == right {
                    cells.push(Bbox {
                        x0: x as u32,
                        y0: y as u32,
                        x1: (x + self.tile).min(self.w) as u32,
                        y1: (y + self.tile).min(self.h) as u32,
                    });
                }
            }
            if cells.len() >= 3 {
                let b = cells.into_iter().reduce(union).unwrap();
                out.push(self.pad(b, self.tile, self.tile));
            }
        }
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn samples_three_inside_each_clipped_absolute_cue() {
        let cues: Vec<_> = (0..10)
            .map(|i| (300000 + i * 1000, 301000 + i * 1000))
            .collect();
        let points = sample_frames(&cues, 300000, 10000, 30.);
        assert_eq!(points.len(), 30);
        assert_eq!(
            points.keys().copied().take(4).collect::<Vec<_>>(),
            [3, 15, 27, 33]
        );
        assert_eq!(points.keys().last(), Some(&297));
        let tiny = sample_frames(&[(0, 100), (999, 1001), (1010, 1050)], 1000, 10, 30.);
        assert_eq!(tiny[&0], [1, 1, 1]);
    }
    #[test]
    fn shifted_lines_and_recurring_logo() {
        let mut survey = OverlaySurvey::new(1920, 1080);
        for (x0, y0) in [(680, 852), (510, 950), (750, 950)] {
            let mut rgb = vec![0; 1920 * 1080 * 3];
            for (x, y, width) in [(x0, y0, 1920 - 2 * x0), (1500, 32, 380)] {
                for row in y..y + 52 {
                    for col in x..x + width {
                        if col % 10 < 4 {
                            let i = 3 * (row * 1920 + col);
                            rgb[i..i + 3].fill(255);
                        }
                    }
                }
            }
            survey.observe(&rgb, &[0]);
        }
        survey.finish();
        let b = survey.envelope.unwrap();
        assert!(b.x0 < 510 && b.x1 > 1410 && b.y0 < 852 && b.y1 > 1002);
        assert!(survey.longest.unwrap().width() >= 900);
        assert_eq!(survey.logos().len(), 1);
        assert!(survey.logo_stroke(40 * 1920 + 1500));
        assert!(!survey.logo_stroke(40 * 1920 + 1400));
        assert!(survey.logos()[0].x0 <= 1500 && survey.logos()[0].x1 >= 1880);
    }
    #[test]
    fn ignore_wide_chart_but_keep_both_recurring_rows_and_off_center_longest() {
        let mut survey = OverlaySurvey::new(1920, 1080);
        for y in [
            680, 790, 878, 875, 879, 977, 976, 975, 976, 977, 974, 976, 976, 976, 976, 976,
        ] {
            let (x0, x1) = match y {
                680 | 790 => (100, 1820),
                875 => (240, 1460),
                _ => (500, 1420),
            };
            survey.lines.push((
                Bbox {
                    x0,
                    x1,
                    y0: y - 30,
                    y1: y + 30,
                },
                vec![survey.lines.len()],
            ));
        }
        survey.finish();
        assert_eq!(survey.hits, 14);
        assert_eq!(survey.longest.unwrap().width(), 1220);
        let b = survey.envelope.unwrap();
        assert_eq!((b.x0, b.x1), (190, 1510));
        assert!(b.y0 > 820 && b.y0 < 852 && b.y1 > 1005 && b.y1 < 1030);
    }
    #[test]
    fn three_views_of_one_chart_do_not_establish_a_row() {
        let mut survey = OverlaySurvey::new(1920, 1080);
        for cue in 0..8 {
            for sample in 0..3 {
                let y = match cue {
                    0 => 878,
                    6 => 664,
                    _ => 976,
                };
                let x = match (cue, sample) {
                    (6, _) => 220,
                    (4, 1) => 320,
                    _ => 560,
                };
                survey.lines.push((
                    Bbox {
                        x0: x,
                        x1: 1920 - x,
                        y0: y - 30,
                        y1: y + 30,
                    },
                    vec![cue],
                ));
            }
        }
        survey.finish();
        assert_eq!(survey.hits, 21);
        assert_eq!(survey.longest.unwrap().width(), 1280);
        assert_eq!(survey.envelope.unwrap().y0, 934);
        assert_eq!(survey.shifted.len(), 1);
        assert_eq!(survey.shifted[&0].y0, 836);
    }
}
