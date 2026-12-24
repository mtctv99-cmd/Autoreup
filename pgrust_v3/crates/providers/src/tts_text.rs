//! Deterministic Vietnamese TTS text prep & non-speech effect detection.
//! Pure std (no regex dependency). Subtitles keep their original text; only
//! speech payloads sent to TTS pass through here.

const DIGITS: [&str; 10] = [
    "không", "một", "hai", "ba", "bốn", "năm", "sáu", "bảy", "tám", "chín",
];
const SCALES: [&str; 6] = ["", "nghìn", "triệu", "tỷ", "nghìn tỷ", "triệu tỷ"];

const EFFECT_WORDS: &[&str] = &[
    "tít", "tit", "hừ", "hu", "hô", "ho", "ầm", "am", "xì", "xi", "bíp", "bip", "beep", "boom",
];

/// True when `text` has no spoken words (CJK beeps, Vietnamese SFX, pure punctuation/emoji).
pub fn is_effect_text(text: &str) -> bool {
    let trimmed = text.trim();
    if trimmed.is_empty() {
        return false;
    }
    if trimmed.chars().all(|c| {
        matches!(
            c,
            '滴' | '嘀' | '哔' | '哼' | '嗯' | '啊' | '呃' | '哦' | '，' | ',' | '。' | '.' | '…' | '!' | '！' | '?' | '？' | '·' | '、'
        ) || c.is_whitespace()
    }) {
        return true;
    }
    let has_word = trimmed
        .chars()
        .any(|c| c.is_alphanumeric() || ('\u{4E00}'..='\u{9FFF}').contains(&c));
    if !has_word {
        return true;
    }
    // Check if every alphabetic word (Vietnamese/Latin) is a known SFX word.
    let mut saw_word = false;
    let mut cur = String::new();
    for ch in trimmed.chars().chain(std::iter::once(' ')) {
        if ch.is_alphabetic() {
            for lc in ch.to_lowercase() {
                cur.push(lc);
            }
        } else if !cur.is_empty() {
            saw_word = true;
            if !EFFECT_WORDS.contains(&cur.as_str()) {
                return false;
            }
            cur.clear();
        }
    }
    saw_word
}

fn read_three(value: u64, pad: bool) -> String {
    let hundreds = (value / 100) as usize;
    let rest = value % 100;
    let tens = (rest / 10) as usize;
    let units = (rest % 10) as usize;
    let mut parts = Vec::new();
    if hundreds > 0 || pad {
        parts.push(format!("{} trăm", DIGITS[hundreds]));
    }
    if tens == 0 {
        if units > 0 && (hundreds > 0 || pad) {
            parts.push("lẻ".to_string());
        }
    } else if tens == 1 {
        parts.push("mười".to_string());
    } else {
        parts.push(format!("{} mươi", DIGITS[tens]));
    }
    if units > 0 {
        let word = if units == 1 && tens > 1 {
            "mốt"
        } else if units == 5 && tens >= 1 {
            "lăm"
        } else if units == 4 && tens >= 2 {
            "tư"
        } else {
            DIGITS[units]
        };
        parts.push(word.to_string());
    }
    parts.join(" ")
}

fn read_integer(mut value: u64) -> String {
    if value == 0 {
        return DIGITS[0].to_string();
    }
    let mut groups = Vec::new();
    let mut idx = 0usize;
    while value > 0 && idx < SCALES.len() {
        let g = value % 1000;
        if g > 0 {
            groups.push((idx, g));
        }
        value /= 1000;
        idx += 1;
    }
    if groups.is_empty() {
        return DIGITS[0].to_string();
    }
    let highest = groups.last().map(|(i, _)| *i).unwrap_or(0);
    let mut parts = Vec::new();
    for (pos, g) in groups.into_iter().rev() {
        parts.push(read_three(g, g < 100 && pos < highest));
        if !SCALES[pos].is_empty() {
            parts.push(SCALES[pos].to_string());
        }
    }
    parts.join(" ")
}

/// Expands bare integers, thousands separators (`1.000`), `%`, and strips junk symbols for Vietnamese TTS.
pub fn normalize_tts_text(text: &str, language: &str) -> String {
    let stripped: String = text
        .chars()
        .map(|c| {
            if matches!(
                c,
                '~' | '@' | '#' | '^' | '&' | '*' | '_' | '+' | '=' | '<' | '>' | '|' | '\\' | '{' | '}' | '[' | ']'
            ) {
                ' '
            } else {
                c
            }
        })
        .collect();
    if !language.eq_ignore_ascii_case("vi") {
        return stripped.split_whitespace().collect::<Vec<_>>().join(" ");
    }
    let mut out = String::with_capacity(stripped.len() + 16);
    let chars: Vec<char> = stripped.chars().collect();
    let mut i = 0usize;
    while i < chars.len() {
        if chars[i] == '%' {
            out.push_str(" phần trăm");
            i += 1;
            continue;
        }
        if chars[i] == '$' {
            out.push_str(" đô la ");
            i += 1;
            continue;
        }
        if chars[i].is_ascii_digit() {
            let start = i;
            while i < chars.len()
                && (chars[i].is_ascii_digit()
                    || ((chars[i] == '.' || chars[i] == ',')
                        && i + 1 < chars.len()
                        && chars[i + 1].is_ascii_digit()))
            {
                i += 1;
            }
            let raw: String = chars[start..i].iter().collect();
            let expanded = expand_number_token(&raw);
            out.push_str(&expanded);
            continue;
        }
        out.push(chars[i]);
        i += 1;
    }
    out.split_whitespace().collect::<Vec<_>>().join(" ")
}

fn expand_number_token(raw: &str) -> String {
    let parts: Vec<&str> = raw.split(['.', ',']).collect();
    if parts.len() > 1 && parts[1..].iter().all(|p| p.len() == 3) {
        let joined: String = parts.concat();
        if let Ok(n) = joined.parse::<u64>() {
            return read_integer(n);
        }
    }
    if parts.len() == 2 {
        if let Ok(whole) = parts[0].parse::<u64>() {
            let frac = parts[1];
            let spoken_frac = if frac.starts_with('0') {
                frac.bytes()
                    .map(|b| DIGITS[(b - b'0') as usize])
                    .collect::<Vec<_>>()
                    .join(" ")
            } else if let Ok(f) = frac.parse::<u64>() {
                read_integer(f)
            } else {
                frac.to_string()
            };
            return format!("{} phẩy {}", read_integer(whole), spoken_frac);
        }
    }
    if let Ok(n) = raw.parse::<u64>() {
        return read_integer(n);
    }
    raw.to_string()
}
