//! Conservative G6 reuse. Only repeat an actual inference for up to three
//! subsequent frames, never interpolate or propagate a reused prediction.
use super::Bbox;
use ai_engines::inpaint::RoiCrop;

#[derive(Clone, Copy)]
pub struct Stamp {
    pub frame: u64,
    pub cue: usize,
    pub target: Bbox,
}
pub struct Anchor {
    stamp: Stamp,
    last: u64,
    roi: RoiCrop,
    mask: Vec<u8>,
    rgb: Vec<u8>,
    pub pred: Vec<u8>,
    ring: Option<Vec<usize>>,
}
// Eight source pixels outside the mask. Sum rectangles in a prefix table so
// sparse glyphs and large solid logos cost the same per pixel.
fn outer_ring(mask: &[u8], w: usize, h: usize) -> Vec<usize> {
    let stride = w + 1;
    let mut table = vec![0u32; stride * (h + 1)];
    for y in 0..h {
        let mut row = 0;
        for x in 0..w {
            row += u32::from(mask[y * w + x] != 0);
            table[(y + 1) * stride + x + 1] = table[y * stride + x + 1] + row;
        }
    }
    let mut ring = Vec::new();
    for y in 0..h {
        for x in 0..w {
            if mask[y * w + x] != 0 {
                continue;
            }
            let (a, b) = (x.saturating_sub(8), (x + 9).min(w));
            let (top, bottom) = (y.saturating_sub(8) * stride, (y + 9).min(h) * stride);
            if table[bottom + b] + table[top + a] > table[bottom + a] + table[top + b] {
                ring.push((y * w + x) * 3);
            }
        }
    }
    ring
}
fn delta(a: &[u8], b: &[u8], i: usize) -> [usize; 3] {
    std::array::from_fn(|c| a[i + c].abs_diff(b[i + c]) as usize)
}
fn gray([r, g, b]: [usize; 3]) -> usize {
    (299 * r + 587 * g + 114 * b + 500) / 1000
}
impl Anchor {
    pub fn new(stamp: Stamp, roi: RoiCrop, mask: Vec<u8>, rgb: Vec<u8>, pred: Vec<u8>) -> Self {
        Self {
            stamp,
            last: stamp.frame,
            roi,
            mask,
            rgb,
            pred,
            ring: None,
        }
    }
    pub fn accepts(&mut self, stamp: Stamp, roi: RoiCrop, mask: &[u8], rgb: &[u8]) -> bool {
        if self.last + 1 != stamp.frame
            || stamp.frame - self.stamp.frame >= 4
            || self.stamp.cue != stamp.cue
            || self.stamp.target != stamp.target
            || self.roi != roi
            || self.mask != mask
        {
            return false;
        }
        let mut sums = [0usize; 3];
        let mut changed = 0;
        let mut count = 0;
        for y in (0..roi.height).step_by(4) {
            for x in (0..roi.width).step_by(4) {
                let diff = delta(&self.rgb, rgb, (y * roi.width + x) * 3);
                for c in 0..3 {
                    sums[c] += diff[c];
                }
                changed += usize::from(gray(diff) > 32);
                count += 1;
            }
        }
        if sums.iter().any(|&s| s > count * 6) || changed * 1000 > count * 18 {
            return false;
        }
        // Compute the full-resolution ring only after cheap checks pass.
        let ring = self
            .ring
            .get_or_insert_with(|| outer_ring(mask, roi.width, roi.height));
        let motion = ring
            .iter()
            .filter(|&&i| gray(delta(&self.rgb, rgb, i)) > 20)
            .count();
        if ring.is_empty() || motion * 100 > ring.len() * 3 {
            return false;
        }
        self.last = stamp.frame;
        true
    }
}
#[test]
fn reuse_requires_consecutive_frames_same_geometry_mask_cue_and_quiet_ring() {
    let roi = RoiCrop {
        x0: 0,
        y0: 0,
        width: 128,
        height: 128,
    };
    let stamp = Stamp {
        frame: 0,
        cue: 0,
        target: Bbox {
            x0: 62,
            y0: 62,
            x1: 65,
            y1: 65,
        },
    };
    let mut mask = vec![0; 128 * 128];
    mask[64 * 128 + 64] = 255;
    let rgb = vec![0; mask.len() * 3];
    let mut a = Anchor::new(stamp, roi, mask.clone(), rgb.clone(), rgb.clone());
    let next = Stamp { frame: 1, ..stamp };
    assert!(!a.accepts(Stamp { frame: 2, ..stamp }, roi, &mask, &rgb));
    assert!(!a.accepts(Stamp { cue: 1, ..next }, roi, &mask, &rgb));
    assert!(!a.accepts(next, RoiCrop { x0: 1, ..roi }, &mask, &rgb));
    assert!(!a.accepts(next, roi, &vec![0; mask.len()], &rgb));
    assert!(!a.accepts(next, roi, &mask, &vec![9; rgb.len()]));
    let mut motion = rgb.clone();
    // A thin moving line between rows sampled by the global scene check.
    motion[(61 * 128 + 56) * 3..(61 * 128 + 73) * 3].fill(25);
    assert!(!a.accepts(next, roi, &mask, &motion));
    for frame in 1..=4 {
        assert_eq!(
            a.accepts(Stamp { frame, ..stamp }, roi, &mask, &rgb),
            frame < 4
        );
    }
}
