//! Media time is always absolute integer milliseconds. A shared boundary belongs to
//! the following interval. The final endpoint is the actual probed duration.
pub const MAX_CHUNKS: usize = 128;
const TARGET: u64 = 300_000;
const RADIUS: u64 = 30_000;
const MIN_TAIL: u64 = 30_000;

/// Use a fixed grid to avoid accumulating drift from preceding silence adjustments.
/// For very long inputs widen the grid instead of leaving one enormous last chunk.
pub fn automatic_boundaries(duration: u64, silence: &[(u64, u64)]) -> Vec<u64> {
    let mut bounds = vec![0];
    for i in 1..MAX_CHUNKS as u64 {
        let center = if duration > TARGET * MAX_CHUNKS as u64 {
            (u128::from(duration) * u128::from(i) / MAX_CHUNKS as u128) as u64
        } else {
            TARGET * i
        };
        if center + MIN_TAIL > duration {
            break;
        }
        // Keep 200 ms of quiet on either side for speech recognition.
        let cut = silence
            .iter()
            .filter(|(lo, hi)| hi.saturating_sub(*lo) >= 500)
            .map(|&(lo, hi)| center.clamp(lo + 200, hi - 200))
            .filter(|&t| t.abs_diff(center) <= RADIUS && t <= duration - MIN_TAIL)
            .min_by_key(|&t| (t.abs_diff(center), t))
            .unwrap_or(center);
        bounds.push(cut);
    }
    bounds.push(duration);
    bounds
}

pub fn valid_automatic_boundaries(duration: u64, bounds: &[u64]) -> bool {
    if !(1..=86_400_000).contains(&duration)
        || !(2..=MAX_CHUNKS + 1).contains(&bounds.len())
        || bounds.first() != Some(&0)
        || bounds.last() != Some(&duration)
        || !bounds.windows(2).all(|w| w[0] < w[1])
        || (bounds.len() > 2 && duration - bounds[bounds.len() - 2] < MIN_TAIL)
    {
        return false;
    }
    let grid = automatic_boundaries(duration, &[]);
    grid.len() == bounds.len()
        && grid
            .iter()
            .zip(bounds)
            .all(|(a, b)| a.abs_diff(*b) <= RADIUS)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn cuts_and_tail() {
        assert_eq!(
            automatic_boundaries(340_000, &[(298_000, 300_000)]),
            [0, 299_800, 340_000]
        );
        assert_eq!(automatic_boundaries(329_999, &[]), [0, 329_999]);
        assert_eq!(automatic_boundaries(330_000, &[]), [0, 300_000, 330_000]);
        assert_eq!(
            automatic_boundaries(
                620_000,
                &[(280_000, 281_000), (299_801, 300_200), (304_000, 305_000)]
            ),
            [0, 304_200, 620_000]
        );
        assert_eq!(
            automatic_boundaries(630_000, &[(0, 630_000)]),
            [0, 300_000, 600_000, 630_000]
        );
        assert_eq!(automatic_boundaries(86_400_000, &[]).len(), 129);
        assert!(!valid_automatic_boundaries(600_000, &[0, 100_000, 600_000]));
        assert!(!valid_automatic_boundaries(330_000, &[0, 310_000, 330_000]));
        assert!(valid_automatic_boundaries(600_000, &[0, 280_000, 600_000]));
    }
}
