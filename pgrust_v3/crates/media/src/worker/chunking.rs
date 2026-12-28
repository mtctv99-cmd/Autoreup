/// Emit only silence events, without unrelated source metadata or diagnostic text.
pub(super) const DETECT: &str =
    "ametadata=mode=delete,silencedetect=noise=-35dB:d=0.5,ametadata=mode=print:file=-";

pub(super) fn intervals(bytes: &[u8], duration: u64) -> Vec<(u64, u64)> {
    let mut start = None;
    let mut intervals = Vec::new();
    for line in String::from_utf8_lossy(bytes).lines() {
        let Some((key, value)) = line.split_once('=') else {
            continue;
        };
        let Ok(seconds) = value.parse::<f64>() else {
            continue;
        };
        if !seconds.is_finite() {
            continue;
        }
        let time = ((seconds * 1000.0).round() as u64).min(duration);
        match key {
            "lavfi.silence_start" => start = Some(time),
            "lavfi.silence_end" => {
                if let Some(lo) = start.take() {
                    intervals.push((lo, time))
                }
            }
            _ => {}
        }
    }
    if let Some(lo) = start {
        intervals.push((lo, duration));
    }
    intervals
}

#[cfg(test)]
mod tests {
    #[test]
    fn detector_metadata() {
        let data = b"frame:0
lavfi.silence_start=1.501
lavfi.silence_end=2.75
lavfi.silence_start=4
";
        assert_eq!(super::intervals(data, 5500), [(1501, 2750), (4000, 5500)]);
    }
}
