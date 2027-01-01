//! Numeric view, exact decimal normalization, build markers, facets, and
//! digit/word/Roman numeral extraction.

use std::borrow::Cow;
use std::sync::OnceLock;

use aho_corasick::{AhoCorasick, AhoCorasickBuilder, MatchKind};
use regex::Regex;

use crate::gating::is_cjk;
use crate::text_spans::{count_utf8_scalars, is_py_isdigit};

use super::markup::MarkupToken;
use super::unicode::{
    CAT_ND, CAT_NL, CAT_NO, is_py_word_char, nd_decimal_digit, special_numeric_canonical,
    structure_category_code, structure_nfkc_into,
};
use super::{
    StructureSpan, alnum_after, alnum_before, next_char, prev_char, skip_ascii_ws, skip_back_while,
    skip_bytes,
};

const MAX_WORD_NUMBER: u128 = 100_000_000_000_000_000_000; // 10^20
const MAX_WORD_NUMBER_DIGITS: usize = 21; // len(str(10**20))

const FENCE_NONE: u8 = 0;
const FENCE_PLAIN: u8 = 1; // '\x00'
const FENCE_TAG: u8 = 2; // '\x01'

pub(super) const MEASURE_PLAIN: u8 = 0b001;
const MEASURE_PERCENT: u8 = 0b010;
const MEASURE_MULTIPLIER: u8 = 0b100;
const MEASURE_COUNT_OR_MULTIPLIER: u8 = MEASURE_PLAIN | MEASURE_MULTIPLIER;

const UNIT_SECOND: u8 = 0b000_0001;
const UNIT_MINUTE: u8 = 0b000_0010;
const UNIT_HOUR: u8 = 0b000_0100;
const UNIT_METER: u8 = 0b000_1000;
const UNIT_GRAM: u8 = 0b001_0000;
const UNIT_WATT: u8 = 0b010_0000;
const UNIT_WATT_HOUR: u8 = 0b100_0000;
const UNIT_METER_OR_MINUTE: u8 = UNIT_METER | UNIT_MINUTE;

const SIGN_NONE: u8 = 0;
const SIGN_PLUS: u8 = 1;
const SIGN_MINUS: u8 = 2;

const POLARITY_NONE: u8 = 0;
const POLARITY_GREATER: u8 = 1;
const POLARITY_LESS: u8 = 2;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub(super) struct Facets {
    pub(super) measure: u8,
    pub(super) units: u8,
    pub(super) sign: u8,
    pub(super) polarity: u8,
}

pub(super) const PLAIN_FACETS: Facets = Facets {
    measure: MEASURE_PLAIN,
    units: 0,
    sign: SIGN_NONE,
    polarity: POLARITY_NONE,
};

#[inline]
pub(super) fn facets_compatible(left: Facets, right: Facets) -> bool {
    (left.measure & right.measure) != 0
        && (left.units == 0 || right.units == 0 || (left.units & right.units) != 0)
        && (left.sign == SIGN_NONE || right.sign == SIGN_NONE || left.sign == right.sign)
        && (left.polarity == POLARITY_NONE
            || right.polarity == POLARITY_NONE
            || left.polarity == right.polarity)
}

#[derive(Clone, Debug)]
pub(super) struct NumberToken {
    pub(super) span: StructureSpan,
    pub(super) values: Vec<String>, // sorted, deduplicated
    pub(super) key: String,
    pub(super) folded: String,
    pub(super) facets: Facets,
    pub(super) scaled: bool,
}

struct ReadNumber {
    head: usize,
    tail: usize,
    facets: Facets,
    canonical: String,
    scalable: bool,
    explicit_scale: Option<usize>,
    scale_shift: Option<usize>,
    folded: String,
}

#[derive(Clone, Debug)]
pub(super) struct BuildToken {
    pub(super) span: StructureSpan,
    pub(super) s: Option<u8>,
    pub(super) r: Option<u8>,
}

// ---------------------------------------------------------------------------
// Static compiled automata & linear-time regexes (no Unicode regex tables)
// ---------------------------------------------------------------------------

macro_rules! static_regex {
    ($name:ident, $pat:expr) => {
        fn $name() -> &'static Regex {
            static RE: OnceLock<Regex> = OnceLock::new();
            RE.get_or_init(|| Regex::new($pat).expect(stringify!($name)))
        }
    };
}

static_regex!(cus_template_re, r"\{Cus:[A-Za-z]{1,16},[^{}<>\n]{0,160}\}");
static_regex!(sap_tag_re, r"</?SapTag(?:[ =/][^<>\n]{0,96})?>");

fn regex_scalar_ranges(text: &str, re: &Regex) -> Vec<(usize, usize)> {
    let bytes = text.as_bytes();
    let mut out = Vec::new();
    let (mut cursor_byte, mut cursor_scalar) = (0usize, 0usize);
    for m in re.find_iter(text) {
        cursor_scalar += count_utf8_scalars(&bytes[cursor_byte..m.start()]);
        let end_scalar = cursor_scalar + count_utf8_scalars(&bytes[m.start()..m.end()]);
        out.push((cursor_scalar, end_scalar));
        cursor_byte = m.end();
        cursor_scalar = end_scalar;
    }
    out
}

pub(crate) fn template_and_sap_scalar_ranges(text: &str) -> Vec<(usize, usize)> {
    let mut ranges = regex_scalar_ranges(text, cus_template_re());
    ranges.extend(regex_scalar_ranges(text, sap_tag_re()));
    ranges
}
static_regex!(
    cn_numeral_re,
    r"[零〇一壹二贰貳两兩三叁參四肆五伍六陆陸七柒八捌九玖十拾百佰千仟万萬亿億]+(?:点[零〇一壹二贰貳两兩三叁參四肆五伍六陆陸七柒八捌九玖]+)?"
);
static_regex!(en_word_re, r"[A-Za-z]+");
static_regex!(range_join_re, r"\A(?:[ \t]*[-–—~〜至到/][ \t]*|[ \t]+to[ \t]+)\z");
static_regex!(
    scale_range_join_re,
    r"\A(?:[ \t]*[-–—~〜至到][ \t]*|[ \t]+[Tt][Oo][ \t]+)\z"
);

struct PolarityBeforeMatcher {
    ac: AhoCorasick,
    meta: Vec<PolarityPhraseMeta>,
}

#[derive(Clone, Copy)]
struct PolarityPhraseMeta {
    polarity: u8,
    char_len: usize,
    starts_ascii_alpha: bool,
    is_gt: bool,
}

const GREATER_BEFORE: &[&str] = &[
    "大于等于", "大于", "超过", "高于", "多于", "不低于", "不少于", "不小于",
    "至少", "最少", "≥", "≧", ">=", ">",
    "at least", "more than", "greater than", "higher than", "over", "above",
    "exceeding", "exceeds", "no less than", "not less than", "no fewer than",
    "no lower than", "a minimum of",
];

const LESS_BEFORE: &[&str] = &[
    "小于等于", "小于", "低于", "少于", "不足", "未满", "不超过", "不高于",
    "不大于", "不多于", "至多", "最多", "≤", "≦", "<=", "<",
    "at most", "less than", "fewer than", "lower than", "under", "below",
    "up to", "no more than", "not more than", "no greater than", "no higher than",
    "a maximum of",
];

fn polarity_before_matcher() -> &'static PolarityBeforeMatcher {
    static MATCHER: OnceLock<PolarityBeforeMatcher> = OnceLock::new();
    MATCHER.get_or_init(|| {
        let cap = GREATER_BEFORE.len() + LESS_BEFORE.len();
        let (mut patterns, mut meta) = (Vec::with_capacity(cap), Vec::with_capacity(cap));
        for &(list, polarity) in &[(GREATER_BEFORE, POLARITY_GREATER), (LESS_BEFORE, POLARITY_LESS)]
        {
            for &phrase in list {
                let first = phrase.chars().next().unwrap();
                patterns.push(phrase);
                meta.push(PolarityPhraseMeta {
                    polarity,
                    char_len: phrase.chars().count(),
                    starts_ascii_alpha: first.is_ascii_alphabetic(),
                    is_gt: phrase == ">",
                });
            }
        }
        let ac = AhoCorasickBuilder::new()
            .ascii_case_insensitive(true)
            .match_kind(MatchKind::Standard)
            .build(&patterns)
            .expect("valid polarity_before AhoCorasick");
        PolarityBeforeMatcher { ac, meta }
    })
}

// ---------------------------------------------------------------------------
// Character, case-folding, and prefix-matching helpers
// ---------------------------------------------------------------------------

#[inline]
fn is_facet_space(c: char) -> bool {
    matches!(c, ' ' | '\t' | '\u{3000}')
}

#[inline]
fn is_facet_space_or_tag(c: char) -> bool {
    matches!(c, ' ' | '\t' | '\u{3000}' | '\x01')
}

#[inline]
fn is_py_ci_ascii_alpha(c: char) -> bool {
    c.is_ascii_alphabetic() || matches!(c, '\u{0130}' | '\u{0131}' | '\u{017F}' | '\u{212A}')
}

#[inline]
fn py_ci_eq_ascii_lower(c: char, lower: u8) -> bool {
    if c.is_ascii() {
        (c as u8).to_ascii_lowercase() == lower
    } else {
        match c {
            '\u{0130}' | '\u{0131}' => lower == b'i',
            '\u{017F}' => lower == b's',
            '\u{212A}' => lower == b'k',
            _ => false,
        }
    }
}

fn match_ascii_ci_prefix(s: &str, target_lower: &str) -> Option<usize> {
    let mut chars = s.char_indices();
    let mut end_byte = 0usize;
    for &tb in target_lower.as_bytes() {
        let (idx, ch) = chars.next()?;
        if !py_ci_eq_ascii_lower(ch, tb) {
            return None;
        }
        end_byte = idx + ch.len_utf8();
    }
    Some(end_byte)
}

fn match_ci_groups<T: Copy>(
    s: &str,
    pos: usize,
    groups: &[(&[&str], T)],
    reject_after: impl Fn(char) -> bool,
) -> Option<(T, usize)> {
    let rest = &s[pos..];
    for &(words, val) in groups {
        for &word in words {
            if let Some(len) = match_ascii_ci_prefix(rest, word) {
                let end = pos + len;
                if !next_char(s, end).is_some_and(&reject_after) {
                    return Some((val, end));
                }
            }
        }
    }
    None
}

#[inline]
fn is_cn_digit(c: char) -> Option<u8> {
    Some(match c {
        '零' | '〇' => 0,
        '一' | '壹' => 1,
        '二' | '贰' | '貳' | '两' | '兩' => 2,
        '三' | '叁' | '參' => 3,
        '四' | '肆' => 4,
        '五' | '伍' => 5,
        '六' | '陆' | '陸' => 6,
        '七' | '柒' => 7,
        '八' | '捌' => 8,
        '九' | '玖' => 9,
        _ => return None,
    })
}

#[inline]
fn cn_multiplier_shift(c: char) -> Option<usize> {
    Some(match c {
        '十' | '拾' => 1,
        '百' | '佰' => 2,
        '千' | '仟' => 3,
        '万' | '萬' => 4,
        '亿' | '億' => 8,
        _ => return None,
    })
}

#[inline]
fn is_cn_numeral_char(c: char) -> bool {
    is_cn_digit(c).is_some() || cn_multiplier_shift(c).is_some()
}

#[inline]
fn is_stat_abbrev(word: &str) -> bool {
    matches!(word, "ATK" | "DEF" | "HP" | "DMG" | "CRIT" | "RES" | "SPD")
}

#[inline]
fn is_range_before_dash(c: char) -> bool {
    matches!(
        c,
        '%' | '秒' | '米' | '里' | '克' | '斤' | '瓦' | '时' | '倍' | '层' | '次' | '级' | '个'
            | '点' | '十' | '百' | '千' | '万' | '萬' | '亿' | '億'
    )
}

#[inline]
fn is_currency_symbol(c: char) -> bool {
    matches!(c, '$' | '€' | '£' | '¥' | '￥' | '₩')
}

/// Exact `a <= b` comparison for canonical unsigned ASCII decimals produced by
/// `canonical_decimal_shifted` (no leading zeros except `"0"`, no trailing
/// fractional zeros, no trailing `'.'`).
fn canonical_decimal_lte(a: &str, b: &str) -> bool {
    let (ai, af) = a.split_once('.').unwrap_or((a, ""));
    let (bi, bf) = b.split_once('.').unwrap_or((b, ""));
    match ai.len().cmp(&bi.len()).then_with(|| ai.cmp(bi)) {
        std::cmp::Ordering::Less => true,
        std::cmp::Ordering::Greater => false,
        std::cmp::Ordering::Equal => af <= bf,
    }
}

fn is_scale_range_join(fence: &str, left_head: usize, left_tail: usize, right_head: usize) -> bool {
    if left_tail > right_head {
        return false;
    }
    let join_re = scale_range_join_re();
    if join_re.is_match(&fence[left_tail..right_head]) {
        return true;
    }
    if let Some((sym_pos, sym)) = prev_char(fence, right_head) {
        if sym_pos >= left_tail
            && is_currency_symbol(sym)
            && prev_char(fence, left_head).is_some_and(|(_, left_sym)| left_sym == sym)
        {
            return join_re.is_match(&fence[left_tail..sym_pos]);
        }
    }
    false
}

fn is_chain_link(fence: &str, left_head: usize, left_tail: usize, right_head: usize) -> bool {
    if left_tail > right_head {
        return false;
    }
    range_join_re().is_match(&fence[left_tail..right_head])
        || is_scale_range_join(fence, left_head, left_tail, right_head)
}

fn ascii_word_before(text: &str, at: usize) -> &str {
    let bytes = text.as_bytes();
    let mut start = at;
    while start > 0 && bytes[start - 1].is_ascii_alphabetic() {
        start -= 1;
    }
    &text[start..at]
}

// ---------------------------------------------------------------------------
// Exact arbitrary-precision decimal normalization (zero float approximation)
// ---------------------------------------------------------------------------

fn canonical_ascii_int(digits: &str) -> String {
    let trimmed = digits.trim_start_matches('0');
    if trimmed.is_empty() { "0" } else { trimmed }.to_string()
}

/// Exact equivalent of Python `format(Context(prec=10_000).normalize(Decimal(plain) * 10**shift_right), "f")`
/// for any unsigned ASCII decimal string `plain` containing at most one `'.'`.
pub(super) fn canonical_decimal_shifted(plain: &str, shift_right: usize) -> String {
    let (int_raw, frac_raw) = plain.split_once('.').unwrap_or((plain, ""));
    let mut int_buf = String::with_capacity(int_raw.len() + shift_right.max(1));
    int_buf.push_str(int_raw);
    let frac_slice = if shift_right == 0 {
        frac_raw
    } else if shift_right < frac_raw.len() {
        int_buf.push_str(&frac_raw[..shift_right]);
        &frac_raw[shift_right..]
    } else {
        int_buf.push_str(frac_raw);
        int_buf.extend(std::iter::repeat_n('0', shift_right - frac_raw.len()));
        ""
    };
    let int_trimmed = int_buf.trim_start_matches('0');
    let frac_trimmed = frac_slice.trim_end_matches('0');
    let mut out = String::with_capacity(int_trimmed.len().max(1) + frac_trimmed.len() + 1);
    out.push_str(if int_trimmed.is_empty() { "0" } else { int_trimmed });
    if !frac_trimmed.is_empty() {
        out.push('.');
        out.push_str(frac_trimmed);
    }
    out
}

/// Returns `(canonical_string, single_decimal_plain)` where `single_decimal_plain`
/// is `Some(plain)` when `token` has at most one `'.'` (so scale multipliers apply).
pub(super) fn digit_values(token: &str) -> (String, Option<String>) {
    let plain: String = if token.as_bytes().contains(&b',') {
        token.bytes().filter(|&b| b != b',').map(char::from).collect()
    } else {
        token.to_string()
    };
    if plain.as_bytes().iter().filter(|&&b| b == b'.').count() > 1 {
        return (plain, None);
    }
    let canonical = canonical_decimal_shifted(&plain, 0);
    (canonical, Some(plain))
}

/// Round an ASCII digit slice (`digits.len() > prec`) to `prec` significant
/// digits using `ROUND_HALF_EVEN`. Returns `(rounded_digits, carry_overflow)`.
fn round_half_even(digits: &[u8], prec: usize) -> (Vec<u8>, bool) {
    let mut kept = digits[..prec].to_vec();
    let rem = &digits[prec..];
    let round_up = rem[0] > b'5'
        || (rem[0] == b'5'
            && (rem[1..].iter().any(|&b| b != b'0') || (kept[prec - 1] - b'0') % 2 == 1));
    if !round_up {
        return (kept, false);
    }
    for d in kept.iter_mut().rev() {
        if *d == b'9' {
            *d = b'0';
        } else {
            *d += 1;
            return (kept, false);
        }
    }
    (kept, true)
}

/// Exact equivalent of Python's default 28-significant-digit `ROUND_HALF_EVEN`
/// addition `Decimal(int_str) + Decimal("0." + frac_digits)` followed by
/// `format(Context(prec=10_000).normalize(...), "f")`.
fn canonical_cn_fraction_28(int_str: &str, frac_digits: &str) -> String {
    const PREC: usize = 28;
    let i_trim = int_str.trim_start_matches('0');
    let f_trim = frac_digits.trim_end_matches('0');
    if i_trim.is_empty() && f_trim.is_empty() {
        return "0".to_string();
    }
    if i_trim.is_empty() {
        let f_nonzero = f_trim.trim_start_matches('0');
        let lz = f_trim.len() - f_nonzero.len();
        if f_nonzero.len() <= PREC {
            return format!("0.{f_trim}");
        }
        let (mut kept, carry) = round_half_even(f_nonzero.as_bytes(), PREC);
        if carry {
            return if lz == 0 { "1".to_string() } else { format!("0.{}1", "0".repeat(lz - 1)) };
        }
        while kept.last() == Some(&b'0') {
            kept.pop();
        }
        return if kept.is_empty() {
            "0".to_string()
        } else {
            format!("0.{}{}", "0".repeat(lz), std::str::from_utf8(&kept).unwrap())
        };
    }

    let mut int_len = i_trim.len();
    let total_len = int_len + f_trim.len();
    if total_len <= PREC {
        return if f_trim.is_empty() { i_trim.to_string() } else { format!("{i_trim}.{f_trim}") };
    }
    let mut combined = Vec::with_capacity(total_len);
    combined.extend_from_slice(i_trim.as_bytes());
    combined.extend_from_slice(f_trim.as_bytes());
    let (mut kept, carry) = round_half_even(&combined, PREC);
    if carry {
        kept.insert(0, b'1');
        int_len += 1;
    }
    let int_part = std::str::from_utf8(&kept[..int_len]).unwrap();
    let frac_part = std::str::from_utf8(&kept[int_len..]).unwrap().trim_end_matches('0');
    if frac_part.is_empty() { int_part.to_string() } else { format!("{int_part}.{frac_part}") }
}

// ---------------------------------------------------------------------------
// Chinese, English, and Roman numeral value parsers
// ---------------------------------------------------------------------------

pub(super) fn chinese_numeral_value(run: &str) -> Option<String> {
    let (integer, fraction) = match run.split_once('点') {
        Some((i, f)) => (i, Some(f)),
        None => (run, None),
    };
    let int_chars: Vec<char> = integer.chars().collect();
    let int_str = if int_chars.len() > 1 && int_chars.iter().all(|&c| is_cn_digit(c).is_some()) {
        if int_chars.len() > MAX_WORD_NUMBER_DIGITS {
            return None;
        }
        int_chars
            .iter()
            .map(|&c| char::from(b'0' + is_cn_digit(c).unwrap()))
            .collect::<String>()
    } else {
        let (mut total, mut section, mut number) = (0u128, 0u128, 0u128);
        for ch in int_chars {
            if let Some(d) = is_cn_digit(ch) {
                number = u128::from(d);
            } else if let Some(shift) = cn_multiplier_shift(ch) {
                let mult = 10u128.pow(shift as u32);
                match shift {
                    1..=3 => section = section.saturating_add(number.max(1).saturating_mul(mult)),
                    4 => {
                        total = total
                            .saturating_add(section.saturating_add(number).max(1).saturating_mul(mult));
                        section = 0;
                    }
                    _ => {
                        total = total
                            .saturating_add(section)
                            .saturating_add(number)
                            .max(1)
                            .saturating_mul(mult);
                        section = 0;
                    }
                }
                number = 0;
            }
            if total.max(section) > MAX_WORD_NUMBER {
                return None;
            }
        }
        total.saturating_add(section).saturating_add(number).to_string()
    };
    if let Some(frac) = fraction {
        let frac_digits: String = frac
            .chars()
            .filter_map(is_cn_digit)
            .map(|d| char::from(b'0' + d))
            .collect();
        Some(canonical_cn_fraction_28(&int_str, &frac_digits))
    } else {
        Some(canonical_ascii_int(&int_str))
    }
}

fn en_number_word(word: &str) -> Option<u128> {
    Some(match word {
        "zero" => 0,
        "one" | "first" | "once" => 1,
        "two" | "second" | "twice" | "double" => 2,
        "three" | "third" | "thrice" | "triple" => 3,
        "four" | "fourth" | "quadruple" => 4,
        "five" | "fifth" => 5,
        "six" | "sixth" => 6,
        "seven" | "seventh" => 7,
        "eight" | "eighth" => 8,
        "nine" | "ninth" => 9,
        "ten" | "tenth" => 10,
        "eleven" | "eleventh" => 11,
        "twelve" | "twelfth" | "dozen" => 12,
        "thirteen" | "thirteenth" => 13,
        "fourteen" | "fourteenth" => 14,
        "fifteen" | "fifteenth" => 15,
        "sixteen" | "sixteenth" => 16,
        "seventeen" | "seventeenth" => 17,
        "eighteen" | "eighteenth" => 18,
        "nineteen" | "nineteenth" => 19,
        "twenty" | "twentieth" => 20,
        "thirty" | "thirtieth" => 30,
        "forty" | "fortieth" => 40,
        "fifty" | "fiftieth" => 50,
        "sixty" | "sixtieth" => 60,
        "seventy" | "seventieth" => 70,
        "eighty" | "eightieth" => 80,
        "ninety" | "ninetieth" => 90,
        _ => return None,
    })
}

fn en_month_number(word: &str) -> Option<u8> {
    Some(match word {
        "january" | "jan" => 1,
        "february" | "feb" => 2,
        "march" | "mar" => 3,
        "april" | "apr" => 4,
        "may" => 5,
        "june" | "jun" => 6,
        "july" | "jul" => 7,
        "august" | "aug" => 8,
        "september" | "sep" | "sept" => 9,
        "october" | "oct" => 10,
        "november" | "nov" => 11,
        "december" | "dec" => 12,
        _ => return None,
    })
}

fn en_scale_value(word: &str) -> Option<u128> {
    Some(match word {
        "hundred" | "hundredth" => 100,
        "thousand" | "thousandth" => 1_000,
        "million" | "millionth" => 1_000_000,
        "billion" | "billionth" => 1_000_000_000,
        _ => return None,
    })
}

fn english_number_runs(text: &str) -> Vec<String> {
    let mut values = Vec::new();
    let (mut total, mut current, mut active, mut previous_end) = (0u128, 0u128, false, 0usize);
    let close = |values: &mut Vec<String>, total: &mut u128, current: &mut u128, active: &mut bool| {
        if *active && total.saturating_add(*current) <= MAX_WORD_NUMBER {
            values.push(total.saturating_add(*current).to_string());
        }
        (*total, *current, *active) = (0, 0, false);
    };

    for m in en_word_re().find_iter(text) {
        let word = m.as_str().to_ascii_lowercase();
        let joined = active
            && text[previous_end..m.start()].bytes().all(|b| matches!(b, b' ' | b'\t' | b'-'));
        if word == "and" && joined {
            previous_end = m.end();
            continue;
        }
        if let Some(month) = en_month_number(&word) {
            close(&mut values, &mut total, &mut current, &mut active);
            values.push(month.to_string());
        } else if let Some(val) = en_number_word(&word) {
            if !joined {
                close(&mut values, &mut total, &mut current, &mut active);
            }
            active = true;
            current = current.saturating_add(val);
        } else if let Some(scale) = en_scale_value(&word) {
            if !joined {
                close(&mut values, &mut total, &mut current, &mut active);
            }
            active = true;
            let mult = current.max(1);
            if scale == 100 {
                current = mult.saturating_mul(100).min(MAX_WORD_NUMBER + 1);
            } else {
                total = total.saturating_add(mult.saturating_mul(scale)).min(MAX_WORD_NUMBER + 1);
                current = 0;
            }
        } else {
            close(&mut values, &mut total, &mut current, &mut active);
        }
        previous_end = m.end();
    }
    close(&mut values, &mut total, &mut current, &mut active);
    values
}

fn parse_ascii_roman_1_to_39(token: &str) -> Option<u8> {
    const ONES: [&str; 10] = ["", "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX"];
    let (mut rest, mut tens) = (token, 0u8);
    while tens < 30 {
        let Some(r) = rest.strip_prefix('X') else {
            break;
        };
        tens += 10;
        rest = r;
    }
    let val = tens + ONES.iter().position(|&s| s == rest)? as u8;
    (val > 0).then_some(val)
}

fn pronoun_i_after(view: &str, after_pos: usize) -> bool {
    next_char(view, skip_ascii_ws(view, after_pos))
        .is_some_and(|c| c.is_ascii_alphabetic() || matches!(c, '\'' | '’'))
}

// ---------------------------------------------------------------------------
// Numeric view construction
// ---------------------------------------------------------------------------

struct NumericView {
    view: String,
    fence: String,
    byte_to_orig_scalar: Vec<usize>,
    orig_scalar_to_byte: Vec<usize>,
    specials: Vec<Vec<String>>,
}

impl NumericView {
    fn orig_span(&self, text: &str, head_byte: usize, tail_byte: usize) -> StructureSpan {
        let start = self.byte_to_orig_scalar[head_byte];
        let vbytes = self.view.as_bytes();
        let mut last_char_start = tail_byte - 1;
        while (vbytes[last_char_start] & 0xC0) == 0x80 {
            last_char_start -= 1;
        }
        let end = self.byte_to_orig_scalar[last_char_start] + 1;
        let b_start = self.orig_scalar_to_byte[start];
        let b_end = self.orig_scalar_to_byte[end];
        StructureSpan {
            start,
            end,
            text: text[b_start..b_end].to_string(),
        }
    }
}

fn extract_ascii_digit_runs(s: &str) -> Vec<String> {
    let bytes = s.as_bytes();
    let mut runs = Vec::new();
    let mut i = 0usize;
    while i < bytes.len() {
        if bytes[i].is_ascii_digit() {
            let start = i;
            i = skip_bytes(s, i + 1, |b| b.is_ascii_digit());
            runs.push(canonical_ascii_int(&s[start..i]));
        } else {
            i += 1;
        }
    }
    runs
}

fn build_numeric_view(text: &str, markup: &[MarkupToken]) -> NumericView {
    let mut hidden_by_byte = vec![FENCE_NONE; text.len()];
    for token in markup {
        let f = if text.as_bytes()[token.byte_start] == b'<' { FENCE_TAG } else { FENCE_PLAIN };
        hidden_by_byte[token.byte_start..token.byte_end].fill(f);
    }
    for m in cus_template_re().find_iter(text) {
        hidden_by_byte[m.start()..m.end()].fill(FENCE_PLAIN);
    }
    for m in sap_tag_re().find_iter(text) {
        hidden_by_byte[m.start()..m.end()].fill(FENCE_TAG);
    }

    let mut view = String::with_capacity(text.len());
    let mut fence = String::with_capacity(text.len());
    let mut byte_to_orig_scalar = Vec::with_capacity(text.len());
    let mut orig_scalar_to_byte = Vec::with_capacity(text.len() + 1);
    let mut specials: Vec<Vec<String>> = Vec::new();
    let mut folded_buf = String::new();

    let mut push = |vch: char, fch: char, orig_scalar: usize| {
        let len = vch.len_utf8();
        debug_assert_eq!(len, fch.len_utf8());
        let start_b = view.len();
        view.push(vch);
        fence.push(fch);
        byte_to_orig_scalar.resize(start_b + len, orig_scalar);
    };

    for (orig_scalar, (byte_idx, ch)) in text.char_indices().enumerate() {
        orig_scalar_to_byte.push(byte_idx);
        let h = hidden_by_byte[byte_idx];
        if h != FENCE_NONE {
            push(' ', if h == FENCE_TAG { '\x01' } else { '\x00' }, orig_scalar);
            continue;
        }
        if ch == '，' || is_cn_numeral_char(ch) {
            push(ch, ch, orig_scalar);
            continue;
        }
        let cat = structure_category_code(ch);
        if cat == CAT_ND {
            let d = char::from(b'0' + nd_decimal_digit(ch));
            push(d, d, orig_scalar);
            continue;
        }
        if ch.is_ascii() {
            push(ch, ch, orig_scalar);
            continue;
        }
        structure_nfkc_into(ch, &mut folded_buf);
        let digits = extract_ascii_digit_runs(&folded_buf);
        if matches!(cat, CAT_NO | CAT_NL) || !digits.is_empty() {
            let mut vals = digits;
            if let Some(num_str) = special_numeric_canonical(ch) {
                vals.push(num_str);
            }
            if !vals.is_empty() {
                vals.sort();
                vals.dedup();
                specials.push(vals);
            }
            push(' ', ' ', orig_scalar);
            continue;
        }
        for piece in folded_buf.chars() {
            push(piece, piece, orig_scalar);
        }
    }
    orig_scalar_to_byte.push(text.len());

    NumericView {
        view,
        fence,
        byte_to_orig_scalar,
        orig_scalar_to_byte,
        specials,
    }
}

// ---------------------------------------------------------------------------
// Build, digit, unit, sign, and polarity scanners
// ---------------------------------------------------------------------------

fn is_build_arith_boundary(c: char) -> bool {
    c.is_ascii_digit()
        || matches!(c, '.' | '+' | '-' | '\u{2212}' | '\u{2013}' | '\u{00D7}' | '*' | '/' | '=' | '<' | '>')
}

fn is_build_arith_after_boundary(c: char) -> bool {
    is_build_arith_boundary(c) || matches!(c, '%' | '倍' | 'x' | 'X')
}

fn try_match_build(fence: &str, pos: usize) -> Option<(usize, Option<u8>, Option<u8>)> {
    let bytes = fence.as_bytes();
    let b = bytes[pos];
    // Branch 1: `(?<![A-Za-z0-9])[SsCc][0-9](?:[ \t]?[Rr][0-9])?(?![A-Za-z0-9])`
    if matches!(b, b'S' | b's' | b'C' | b'c')
        && bytes.get(pos + 1).is_some_and(u8::is_ascii_digit)
        && !alnum_before(fence, pos)
    {
        let (s1, after_s) = (bytes[pos + 1] - b'0', pos + 2);
        let r_start = after_s + usize::from(bytes.get(after_s).is_some_and(|&c| matches!(c, b' ' | b'\t')));
        if bytes.get(r_start).is_some_and(|&c| matches!(c, b'R' | b'r'))
            && bytes.get(r_start + 1).is_some_and(u8::is_ascii_digit)
            && !alnum_after(fence, r_start + 2)
        {
            return Some((r_start + 2, Some(s1), Some(bytes[r_start + 1] - b'0')));
        }
        if !alnum_after(fence, after_s) {
            return Some((after_s, Some(s1), None));
        }
    }
    // Branch 2: `(?<![A-Za-z0-9])[Rr][0-9](?![A-Za-z0-9])`
    if matches!(b, b'R' | b'r')
        && bytes.get(pos + 1).is_some_and(u8::is_ascii_digit)
        && !alnum_before(fence, pos)
        && !alnum_after(fence, pos + 2)
    {
        return Some((pos + 2, None, Some(bytes[pos + 1] - b'0')));
    }
    // Branch 3: `(?<![0-9.+\-−–×*/=<>])[0-6]\+[1-5](?![0-9.+\-−–×*/=<>%倍xX])`
    if (b'0'..=b'6').contains(&b)
        && bytes.get(pos + 1) == Some(&b'+')
        && bytes.get(pos + 2).is_some_and(|c| (b'1'..=b'5').contains(c))
        && !prev_char(fence, pos).is_some_and(|(_, c)| is_build_arith_boundary(c))
        && !next_char(fence, pos + 3).is_some_and(is_build_arith_after_boundary)
    {
        return Some((pos + 3, Some(b - b'0'), Some(bytes[pos + 2] - b'0')));
    }
    // Read both positions as one build. The same digits in reverse order
    // are different investments, even when all the numbers are present.
    if (b'0'..=b'6').contains(&b)
        && let Some(chain @ ('链' | '鏈')) = next_char(fence, pos + 1)
        && !prev_char(fence, pos).is_some_and(|(_, c)| c.is_ascii_digit() || c == '.')
    {
        let after = pos + 1 + chain.len_utf8();
        let sequence = Some(b - b'0');
        if let Some(rank @ b'0'..=b'9') = bytes.get(after).copied()
            && let Some(suffix @ ('精' | '专' | '專')) = next_char(fence, after + 1)
        {
            let end = after + 1 + suffix.len_utf8();
            if !matches!(next_char(fence, end), Some('接' | '条' | '條')) {
                return Some((end, sequence, Some(rank - b'0')));
            }
        }
        if !matches!(next_char(fence, after), Some('接' | '条' | '條')) {
            return Some((after, sequence, None));
        }
    }
    None
}

fn scan_builds(fence: &str) -> Vec<(usize, usize, Option<u8>, Option<u8>)> {
    let mut out = Vec::new();
    let mut pos = 0usize;
    while pos < fence.len() {
        if let Some((end, s, r)) = try_match_build(fence, pos) {
            out.push((pos, end, s, r));
            pos = end;
        } else {
            pos += fence[pos..].chars().next().unwrap().len_utf8();
        }
    }
    out
}

/// Scan grouped integers, decimals (including omitted integer parts), and dotted versions.
fn scan_digit_numbers(view: &str) -> Vec<(usize, usize)> {
    let bytes = view.as_bytes();
    let mut out = Vec::new();
    let mut pos = 0usize;
    while pos < bytes.len() {
        if !bytes[pos].is_ascii_digit() {
            pos += 1;
            continue;
        }
        let d0_end = skip_bytes(view, pos + 1, |b| b.is_ascii_digit());
        let mut int_end = d0_end;
        if (1..=3).contains(&(d0_end - pos)) {
            let mut cur = d0_end;
            while cur + 4 <= bytes.len()
                && bytes[cur] == b','
                && bytes[cur + 1..cur + 4].iter().all(u8::is_ascii_digit)
                && !bytes.get(cur + 4).is_some_and(u8::is_ascii_digit)
            {
                cur += 4;
                int_end = cur;
            }
        }
        let mut end = int_end;
        while bytes.get(end) == Some(&b'.') && bytes.get(end + 1).is_some_and(u8::is_ascii_digit) {
            end = skip_bytes(view, end + 2, |b| b.is_ascii_digit());
        }
        // Only a single digit run can be a fraction. Keep dots in identifiers
        // and repeated punctuation outside the number, but allow adjacent Han text.
        let start = if end == d0_end
            && pos > 0
            && bytes[pos - 1] == b'.'
            && prev_char(view, pos - 1).is_none_or(|(_, c)| {
                c != '.' && (!is_py_word_char(c) || is_cjk(c))
            }) {
            pos - 1
        } else {
            pos
        };
        out.push((start, end));
        pos = end;
    }
    out
}

fn match_cn_multiplier_after(fence: &str, pos: usize) -> Option<(usize, usize, usize)> {
    let start = skip_ascii_ws(fence, pos);
    let rest = &fence[start..];
    // `百分之` opens the next number's percentage facet (`5 百分之10`), not `×100`.
    if rest.starts_with("百分之") {
        return None;
    }
    let first = rest.chars().next()?;
    let shift1 = cn_multiplier_shift(first)?;
    let end1 = start + first.len_utf8();
    let after1 = next_char(fence, end1);
    if let Some(second) = after1 {
        if let Some(shift2) = cn_multiplier_shift(second) {
            if (shift1 < 4 && shift2 == 4) || (shift1 <= 4 && shift2 == 8) {
                return Some((shift1 + shift2, start, end1 + second.len_utf8()));
            }
        }
    }
    // Bare `十`/`拾` before a Chinese digit (`2025 十一月`) or `月`/`分`
    // (`5 十月`, `5 十分`) opens a separate date or word, not `×10`.
    if shift1 == 1
        && after1.is_some_and(|c| is_cn_digit(c).is_some() || matches!(c, '月' | '分'))
    {
        return None;
    }
    Some((shift1, start, end1))
}

fn match_en_scale_after(fence: &str, pos: usize) -> Option<(usize, usize, usize)> {
    const SCALES: &[(&[&str], usize)] = &[(&["thousand"], 3), (&["million"], 6), (&["billion"], 9)];
    let start = skip_ascii_ws(fence, pos);
    // Han text may touch the word, as in `120 million下载`.
    let glued = |c| is_py_word_char(c) && !is_cjk(c);
    match_ci_groups(fence, start, SCALES, glued).map(|(shift, end)| (shift, start, end))
}

fn is_list_label(view: &str, start: usize, end: usize, token: &str) -> bool {
    if token.len() > 3 || !token.bytes().all(|b| b.is_ascii_digit()) {
        return false;
    }
    let line_start = view[..start].rfind('\n').map_or(0, |nl| nl + 1);
    if !matches!(view[line_start..start].trim_matches(is_facet_space), "" | "(" | "[" | "【") {
        return false;
    }
    let Some(closer) = next_char(view, end).filter(|c| matches!(c, '.' | ')' | ']' | '、' | '】'))
    else {
        return false;
    };
    !view[end + closer.len_utf8()..]
        .trim_start_matches(is_facet_space)
        .chars()
        .next()
        .is_some_and(is_py_isdigit)
}

#[derive(Clone, Copy)]
enum UnitFacet {
    Measure(u8),
    Unit(u8),
    ScaledUnit(u8, usize),
}

#[derive(Clone, Copy)]
enum UnitMatch {
    Literal,
    AttachedSymbol,
    SymbolCaseSensitive,
    SymbolAsciiCi,
    WordAsciiCi,
}

/// Single unified unit table mapping each supported unit spelling to its base
/// facet and decimal scale shift, shared by attached, spaced, and post-scale
/// unit recognition. Longer prefixes precede shorter ones.
const UNIT_TABLE: &[(&str, UnitMatch, UnitFacet)] = &[
    // Percentages & multipliers
    ("%", UnitMatch::Literal, UnitFacet::Measure(MEASURE_PERCENT)),
    ("个百分点", UnitMatch::Literal, UnitFacet::Measure(MEASURE_PERCENT)),
    ("百分点", UnitMatch::Literal, UnitFacet::Measure(MEASURE_PERCENT)),
    ("percentage points", UnitMatch::WordAsciiCi, UnitFacet::Measure(MEASURE_PERCENT)),
    ("percentage point", UnitMatch::WordAsciiCi, UnitFacet::Measure(MEASURE_PERCENT)),
    ("percent", UnitMatch::WordAsciiCi, UnitFacet::Measure(MEASURE_PERCENT)),
    ("per cent", UnitMatch::WordAsciiCi, UnitFacet::Measure(MEASURE_PERCENT)),
    ("pct", UnitMatch::WordAsciiCi, UnitFacet::Measure(MEASURE_PERCENT)),
    ("倍", UnitMatch::Literal, UnitFacet::Measure(MEASURE_MULTIPLIER)),
    ("times", UnitMatch::WordAsciiCi, UnitFacet::Measure(MEASURE_COUNT_OR_MULTIPLIER)),
    ("-fold", UnitMatch::WordAsciiCi, UnitFacet::Measure(MEASURE_MULTIPLIER)),
    ("fold", UnitMatch::WordAsciiCi, UnitFacet::Measure(MEASURE_MULTIPLIER)),
    ("x", UnitMatch::AttachedSymbol, UnitFacet::Measure(MEASURE_MULTIPLIER)),
    ("X", UnitMatch::AttachedSymbol, UnitFacet::Measure(MEASURE_MULTIPLIER)),
    ("×", UnitMatch::AttachedSymbol, UnitFacet::Measure(MEASURE_MULTIPLIER)),
    // Time
    ("秒", UnitMatch::Literal, UnitFacet::Unit(UNIT_SECOND)),
    ("分钟", UnitMatch::Literal, UnitFacet::Unit(UNIT_MINUTE)),
    ("小时", UnitMatch::Literal, UnitFacet::Unit(UNIT_HOUR)),
    ("seconds", UnitMatch::WordAsciiCi, UnitFacet::Unit(UNIT_SECOND)),
    ("second", UnitMatch::WordAsciiCi, UnitFacet::Unit(UNIT_SECOND)),
    ("secs", UnitMatch::WordAsciiCi, UnitFacet::Unit(UNIT_SECOND)),
    ("sec", UnitMatch::WordAsciiCi, UnitFacet::Unit(UNIT_SECOND)),
    ("minutes", UnitMatch::WordAsciiCi, UnitFacet::Unit(UNIT_MINUTE)),
    ("minute", UnitMatch::WordAsciiCi, UnitFacet::Unit(UNIT_MINUTE)),
    ("mins", UnitMatch::WordAsciiCi, UnitFacet::Unit(UNIT_MINUTE)),
    ("min", UnitMatch::WordAsciiCi, UnitFacet::Unit(UNIT_MINUTE)),
    ("hours", UnitMatch::WordAsciiCi, UnitFacet::Unit(UNIT_HOUR)),
    ("hour", UnitMatch::WordAsciiCi, UnitFacet::Unit(UNIT_HOUR)),
    ("hrs", UnitMatch::WordAsciiCi, UnitFacet::Unit(UNIT_HOUR)),
    ("hr", UnitMatch::WordAsciiCi, UnitFacet::Unit(UNIT_HOUR)),
    ("s", UnitMatch::AttachedSymbol, UnitFacet::Unit(UNIT_SECOND)),
    ("h", UnitMatch::AttachedSymbol, UnitFacet::Unit(UNIT_HOUR)),
    // Distance (base: metre)
    ("千米", UnitMatch::Literal, UnitFacet::ScaledUnit(UNIT_METER, 3)),
    ("公里", UnitMatch::Literal, UnitFacet::ScaledUnit(UNIT_METER, 3)),
    ("米", UnitMatch::Literal, UnitFacet::Unit(UNIT_METER)),
    ("kilometers", UnitMatch::WordAsciiCi, UnitFacet::ScaledUnit(UNIT_METER, 3)),
    ("kilometer", UnitMatch::WordAsciiCi, UnitFacet::ScaledUnit(UNIT_METER, 3)),
    ("kilometres", UnitMatch::WordAsciiCi, UnitFacet::ScaledUnit(UNIT_METER, 3)),
    ("kilometre", UnitMatch::WordAsciiCi, UnitFacet::ScaledUnit(UNIT_METER, 3)),
    ("km", UnitMatch::SymbolAsciiCi, UnitFacet::ScaledUnit(UNIT_METER, 3)),
    ("meters", UnitMatch::WordAsciiCi, UnitFacet::Unit(UNIT_METER)),
    ("meter", UnitMatch::WordAsciiCi, UnitFacet::Unit(UNIT_METER)),
    ("metres", UnitMatch::WordAsciiCi, UnitFacet::Unit(UNIT_METER)),
    ("metre", UnitMatch::WordAsciiCi, UnitFacet::Unit(UNIT_METER)),
    ("m", UnitMatch::AttachedSymbol, UnitFacet::Unit(UNIT_METER_OR_MINUTE)),
    // Mass (base: gram)
    ("千克", UnitMatch::Literal, UnitFacet::ScaledUnit(UNIT_GRAM, 3)),
    ("公斤", UnitMatch::Literal, UnitFacet::ScaledUnit(UNIT_GRAM, 3)),
    ("克", UnitMatch::Literal, UnitFacet::Unit(UNIT_GRAM)),
    ("kilograms", UnitMatch::WordAsciiCi, UnitFacet::ScaledUnit(UNIT_GRAM, 3)),
    ("kilogram", UnitMatch::WordAsciiCi, UnitFacet::ScaledUnit(UNIT_GRAM, 3)),
    ("kg", UnitMatch::SymbolAsciiCi, UnitFacet::ScaledUnit(UNIT_GRAM, 3)),
    ("grams", UnitMatch::WordAsciiCi, UnitFacet::Unit(UNIT_GRAM)),
    ("gram", UnitMatch::WordAsciiCi, UnitFacet::Unit(UNIT_GRAM)),
    ("g", UnitMatch::SymbolCaseSensitive, UnitFacet::Unit(UNIT_GRAM)),
    // Energy (base: watt-hour) & power (base: watt)
    ("千瓦时", UnitMatch::Literal, UnitFacet::ScaledUnit(UNIT_WATT_HOUR, 3)),
    ("千瓦", UnitMatch::Literal, UnitFacet::ScaledUnit(UNIT_WATT, 3)),
    ("瓦时", UnitMatch::Literal, UnitFacet::Unit(UNIT_WATT_HOUR)),
    ("瓦", UnitMatch::Literal, UnitFacet::Unit(UNIT_WATT)),
    ("kilowatts", UnitMatch::WordAsciiCi, UnitFacet::ScaledUnit(UNIT_WATT, 3)),
    ("kilowatt", UnitMatch::WordAsciiCi, UnitFacet::ScaledUnit(UNIT_WATT, 3)),
    ("kwh", UnitMatch::SymbolAsciiCi, UnitFacet::ScaledUnit(UNIT_WATT_HOUR, 3)),
    ("kw", UnitMatch::SymbolAsciiCi, UnitFacet::ScaledUnit(UNIT_WATT, 3)),
    ("watts", UnitMatch::WordAsciiCi, UnitFacet::Unit(UNIT_WATT)),
    ("watt", UnitMatch::WordAsciiCi, UnitFacet::Unit(UNIT_WATT)),
    ("wh", UnitMatch::SymbolAsciiCi, UnitFacet::Unit(UNIT_WATT_HOUR)),
    ("W", UnitMatch::SymbolCaseSensitive, UnitFacet::Unit(UNIT_WATT)),
];

fn match_unit(fence: &str, pos: usize, allow_ws: bool) -> Option<(UnitFacet, usize, usize)> {
    let start = if allow_ws { skip_ascii_ws(fence, pos) } else { pos };
    let has_ws = start > pos;
    let rest = &fence[start..];
    if rest.is_empty() {
        return None;
    }
    for &(pat, kind, facet) in UNIT_TABLE {
        match kind {
            UnitMatch::Literal => {
                if rest.starts_with(pat) {
                    return Some((facet, start, start + pat.len()));
                }
            }
            UnitMatch::AttachedSymbol => {
                if !has_ws && rest.starts_with(pat) {
                    let end = start + pat.len();
                    if !alnum_after(fence, end) {
                        return Some((facet, start, end));
                    }
                }
            }
            UnitMatch::SymbolCaseSensitive => {
                if rest.starts_with(pat) {
                    let end = start + pat.len();
                    if !alnum_after(fence, end) {
                        return Some((facet, start, end));
                    }
                }
            }
            UnitMatch::SymbolAsciiCi => {
                if let Some(len) = match_ascii_ci_prefix(rest, pat) {
                    let end = start + len;
                    if !alnum_after(fence, end) {
                        return Some((facet, start, end));
                    }
                }
            }
            UnitMatch::WordAsciiCi => {
                if allow_ws {
                    if let Some(len) = match_ascii_ci_prefix(rest, pat) {
                        let end = start + len;
                        if !next_char(fence, end).is_some_and(is_py_ci_ascii_alpha) {
                            return Some((facet, start, end));
                        }
                    }
                }
            }
        }
    }
    None
}

fn explicit_sign(fence: &str, at: usize) -> u8 {
    let ch = fence[at..].chars().next().unwrap();
    let sign = match ch {
        '+' => SIGN_PLUS,
        '-' | '\u{2212}' | '\u{2013}' => SIGN_MINUS,
        _ => return SIGN_NONE,
    };
    let Some((before_pos, before)) = prev_char(fence, at) else {
        return sign;
    };
    if is_py_isdigit(before) {
        return SIGN_NONE;
    }
    if sign == SIGN_PLUS || ch == '\u{2212}' {
        return sign;
    }
    if is_range_before_dash(before) {
        return SIGN_NONE;
    }
    if before.is_ascii_alphabetic() {
        return if is_stat_abbrev(ascii_word_before(fence, at)) { sign } else { SIGN_NONE };
    }
    if is_facet_space(before) {
        let prev_pos = skip_back_while(fence, before_pos, is_facet_space);
        if prev_char(fence, prev_pos)
            .is_some_and(|(_, c)| is_py_isdigit(c) || is_range_before_dash(c))
        {
            return SIGN_NONE;
        }
    }
    sign
}

fn polarity_before(fence: &str, head: usize) -> (u8, usize) {
    let near = skip_back_while(fence, head, is_facet_space);
    let far = skip_back_while(fence, near, is_facet_space_or_tag);
    if far == 0 {
        return (POLARITY_NONE, head);
    }
    let matcher = polarity_before_matcher();
    // Longest phrase is 15 ASCII bytes ("no greater than"); 24 bytes guarantees
    // coverage even with multi-byte Turkish İ/ı substitutions.
    let mut win_start = far.saturating_sub(24);
    while !fence.is_char_boundary(win_start) {
        win_start += 1;
    }
    let window = &fence[win_start..far];
    let (haystack, norm_to_orig): (Cow<'_, str>, Vec<usize>) =
        if !window.chars().any(|c| matches!(c, '\u{0130}' | '\u{0131}')) {
            (Cow::Borrowed(window), Vec::new())
        } else {
            let mut norm = String::with_capacity(window.len());
            let mut map = Vec::with_capacity(window.len() + 1);
            for (rel, ch) in window.char_indices() {
                let mapped = if matches!(ch, '\u{0130}' | '\u{0131}') { 'i' } else { ch };
                let start_n = norm.len();
                norm.push(mapped);
                map.resize(start_n + mapped.len_utf8(), win_start + rel);
            }
            (Cow::Owned(norm), map)
        };

    let mut best: Option<(usize, u8, usize)> = None;
    for m in matcher.ac.find_overlapping_iter(haystack.as_ref()) {
        if m.end() != haystack.len() {
            continue;
        }
        let abs_start = if norm_to_orig.is_empty() {
            win_start + m.start()
        } else {
            norm_to_orig[m.start()]
        };
        let meta = matcher.meta[m.pattern().as_usize()];
        if meta.starts_ascii_alpha
            && prev_char(fence, abs_start).is_some_and(|(_, c)| is_py_ci_ascii_alpha(c))
        {
            continue;
        }
        if meta.is_gt && matches!(prev_char(fence, abs_start), Some((_, '-' | '='))) {
            continue;
        }
        if best.is_none_or(|(best_len, _, _)| meta.char_len > best_len) {
            best = Some((meta.char_len, meta.polarity, abs_start));
        }
    }

    match best {
        Some((_, pol, abs_start)) => (pol, if far == near { abs_start } else { head }),
        None => (POLARITY_NONE, head),
    }
}

#[inline]
fn past_tags(fence: &str, pos: usize) -> usize {
    skip_bytes(fence, pos, |b| b == b'\x01')
}

fn match_cn_polarity_after_at(fence: &str, pos: usize) -> Option<(u8, usize)> {
    let mut cur = pos;
    if let Some(c) = next_char(fence, cur).filter(|c| matches!(c, '及' | '或')) {
        cur += c.len_utf8();
    }
    if !fence[cur..].starts_with('以') {
        return None;
    }
    cur += '以'.len_utf8();
    let dir = next_char(fence, cur)?;
    let pol = match dir {
        '上' => POLARITY_GREATER,
        '下' | '内' => POLARITY_LESS,
        _ => return None,
    };
    Some((pol, cur + dir.len_utf8()))
}

fn match_en_polarity_after_at(fence: &str, pos: usize) -> Option<(u8, usize)> {
    const GROUPS: &[(&[&str], u8)] = &[
        (&["more", "above", "higher", "greater", "over", "up"], POLARITY_GREATER),
        (&["less", "below", "lower", "fewer", "under"], POLARITY_LESS),
    ];
    let rest = &fence[pos..];
    let conj_len =
        match_ascii_ci_prefix(rest, "or").or_else(|| match_ascii_ci_prefix(rest, "and"))?;
    let ws_start = pos + conj_len;
    let cur = skip_ascii_ws(fence, ws_start);
    if cur == ws_start {
        return None;
    }
    let (pol, end) = match_ci_groups(fence, cur, GROUPS, is_py_ci_ascii_alpha)?;
    // Negative lookahead `(?![ \t\x01]*[+\-−–]?[0-9])`
    let mut look = skip_bytes(fence, end, |b| matches!(b, b' ' | b'\t' | b'\x01'));
    if let Some(c) = next_char(fence, look).filter(|c| matches!(c, '+' | '-' | '\u{2212}' | '\u{2013}')) {
        look += c.len_utf8();
    }
    (!fence.as_bytes().get(look).is_some_and(u8::is_ascii_digit)).then_some((pol, end))
}

fn match_polarity_after(fence: &str, pos: usize) -> Option<(u8, usize)> {
    let p0 = skip_ascii_ws(fence, pos);
    // Branch 1 (CN): `[ \t]*(?:[\u3400-\u9fff][ \t]*)?(?P<cn>[及或]?以[上下内])`
    if let Some(c) = next_char(fence, p0).filter(|&c| is_cjk(c)) {
        let p1 = skip_ascii_ws(fence, p0 + c.len_utf8());
        if let Some(hit) = match_cn_polarity_after_at(fence, p1) {
            return Some(hit);
        }
    }
    if let Some(hit) = match_cn_polarity_after_at(fence, p0) {
        return Some(hit);
    }
    // Branch 2 (EN): `[ \t]+(?:[A-Za-z]{1,16}[ \t]+)?(?P<en>...)`
    if p0 == pos {
        return None;
    }
    let (mut word_end, mut word_len) = (p0, 0usize);
    while word_len < 16 {
        let Some(c) = next_char(fence, word_end).filter(|&c| is_py_ci_ascii_alpha(c)) else {
            break;
        };
        word_end += c.len_utf8();
        word_len += 1;
    }
    if word_len >= 1 {
        let p1 = skip_ascii_ws(fence, word_end);
        if p1 > word_end {
            if let Some(hit) = match_en_polarity_after_at(fence, p1) {
                return Some(hit);
            }
        }
    }
    match_en_polarity_after_at(fence, p0)
}

#[inline]
fn merge_measure(current: u8, written: u8) -> u8 {
    if current == MEASURE_PLAIN {
        written
    } else {
        let inter = current & written;
        if inter != 0 { inter } else { written }
    }
}

struct FacetRead {
    facets: Facets,
    head: usize,
    tail: usize,
    scale_shift: Option<usize>,
    masked_ranges: [(usize, usize); 2],
    masked_len: usize,
}

impl FacetRead {
    fn push_masked(&mut self, s: usize, e: usize) {
        if self.masked_len < self.masked_ranges.len() && s < e {
            self.masked_ranges[self.masked_len] = (s, e);
            self.masked_len += 1;
        }
    }

    fn apply_unit(
        &mut self,
        fence: &str,
        facet: UnitFacet,
        unit_start: usize,
        unit_end: usize,
        scale_allowed: bool,
    ) {
        match facet {
            UnitFacet::Measure(written) => {
                self.facets.measure = merge_measure(self.facets.measure, written);
            }
            UnitFacet::Unit(u) => self.facets.units = u,
            UnitFacet::ScaledUnit(u, shift) => {
                self.facets.units = u;
                if scale_allowed {
                    self.scale_shift = Some(self.scale_shift.map_or(shift, |prev| prev + shift));
                }
            }
        }
        if fence[unit_start..unit_end].contains(['百', '千']) {
            self.push_masked(unit_start, unit_end);
        }
    }
}

fn read_facets(fence: &str, start: usize, end: usize, scale_allowed: bool) -> FacetRead {
    let mut out = FacetRead {
        facets: PLAIN_FACETS,
        head: start,
        tail: end,
        scale_shift: None,
        masked_ranges: [(0, 0); 2],
        masked_len: 0,
    };
    if let Some((before_pos, before)) = prev_char(fence, start) {
        if matches!(before, '+' | '-' | '\u{2212}' | '\u{2013}') {
            out.facets.sign = explicit_sign(fence, before_pos);
            if out.facets.sign != SIGN_NONE {
                out.head = before_pos;
            }
        } else if matches!(before, 'x' | 'X' | '×') && !alnum_before(fence, before_pos) {
            out.facets.measure = MEASURE_COUNT_OR_MULTIPLIER;
            out.head = before_pos;
        } else if fence[..start].ends_with("百分之") {
            out.facets.measure = MEASURE_PERCENT;
            out.head = start - "百分之".len();
        }
    }

    let (polarity, new_head) = polarity_before(fence, out.head);
    out.facets.polarity = polarity;
    out.head = new_head;

    let mut reach = past_tags(fence, end);
    let mut contiguous = reach == end;

    // Resolve unit words before bare scale multipliers so scaled units
    // (`5千米`/`5 km`, `5千克`/`5 kg`, `5千瓦`/`5 kW`, `5百分点`) bind on
    // unit boundaries using the single unified unit table.
    if let Some((facet, unit_start, unit_end)) = match_unit(fence, reach, true) {
        out.apply_unit(fence, facet, unit_start, unit_end, scale_allowed);
        reach = unit_end;
        if contiguous {
            out.tail = reach;
        }
    } else if scale_allowed {
        if let Some((shift, s_start, s_end)) =
            match_cn_multiplier_after(fence, reach).or_else(|| match_en_scale_after(fence, reach))
        {
            out.scale_shift = Some(shift);
            out.push_masked(s_start, s_end);
            reach = s_end;
            if contiguous {
                out.tail = reach;
            }
            let after_scale = past_tags(fence, reach);
            contiguous = contiguous && after_scale == reach;
            reach = after_scale;

            if let Some((facet, unit_start, unit_end)) = match_unit(fence, reach, true) {
                out.apply_unit(fence, facet, unit_start, unit_end, scale_allowed);
                reach = unit_end;
                if contiguous {
                    out.tail = reach;
                }
            }
        }
    }

    let following = past_tags(fence, reach);
    contiguous = contiguous && following == reach;
    if let Some((after_pol, after_end)) = match_polarity_after(fence, following) {
        if out.facets.polarity == POLARITY_NONE {
            out.facets.polarity = after_pol;
        }
        if contiguous {
            out.tail = after_end;
        }
    }

    out
}

// ---------------------------------------------------------------------------
// Top-level number token extractor
// ---------------------------------------------------------------------------

pub(super) fn number_tokens(
    text: &str,
    markup: &[MarkupToken],
) -> (Vec<NumberToken>, Vec<BuildToken>, Vec<Vec<String>>, bool) {
    let mut nv = build_numeric_view(text, markup);
    let mut builds = Vec::new();
    let mut in_build = vec![false; nv.view.len()];
    for (start_b, end_b, s, r) in scan_builds(&nv.fence) {
        builds.push(BuildToken {
            span: nv.orig_span(text, start_b, end_b),
            s,
            r,
        });
        in_build[start_b..end_b].fill(true);
    }

    let mut excuses = std::mem::take(&mut nv.specials);
    let mut read: Vec<ReadNumber> = Vec::new();
    let mut consumed_scales: Vec<(usize, usize)> = Vec::new();
    let view_bytes = nv.view.as_bytes();

    for (start, end) in scan_digit_numbers(&nv.view) {
        if in_build[start] {
            continue;
        }
        let token = &nv.view[start..end];
        let (canonical, single_plain) = digit_values(token);

        let label = is_list_label(&nv.view, start, end, token);
        // Only the minutes of a clock can disappear in "6:00" → "6 AM".
        // A label followed by a colon still owns its zero.
        let clock_zero = token == "00"
            && start >= 2
            && view_bytes[start - 1] == b':'
            && view_bytes[start - 2].is_ascii_digit();
        let hyphen_word = if start >= 2
            && view_bytes[start - 1] == b'-'
            && view_bytes[start - 2].is_ascii_alphabetic()
        {
            ascii_word_before(&nv.view, start - 1)
        } else {
            ""
        };
        let glued_direct = match prev_char(&nv.view, start) {
            Some((p1_pos, p1)) if p1.is_ascii_alphabetic() => {
                !(matches!(p1, 'x' | 'X') && !alnum_before(&nv.fence, p1_pos))
            }
            _ => false,
        };
        let glued_hyphen = !hyphen_word.is_empty()
            && hyphen_word.as_bytes()[0].is_ascii_uppercase()
            && !is_stat_abbrev(hyphen_word);
        let letter_glued =
            (glued_direct || glued_hyphen) && match_unit(&nv.fence, end, false).is_none();

        if label || clock_zero || letter_glued {
            excuses.push(vec![canonical]);
            continue;
        }
        let fr = read_facets(&nv.fence, start, end, single_plain.is_some());
        for &(s_start, s_end) in &fr.masked_ranges[..fr.masked_len] {
            consumed_scales.push((s_start, s_end));
        }
        read.push(ReadNumber {
            head: fr.head,
            tail: fr.tail,
            facets: fr.facets,
            canonical,
            scalable: single_plain.is_some(),
            explicit_scale: fr.scale_shift,
            scale_shift: fr.scale_shift,
            folded: token.to_string(),
        });
    }

    // Propagate an explicit trailing scale and unit together across unambiguous
    // 2-endpoint non-descending ranges (e.g. `550–600 million`, `$550–$600 million`,
    // `5–6万`, `5–10 km`, `5–10 kg`), without overwriting an existing explicit
    // unit/scale on the left endpoint and excluding `/` ratios, 3+ part chains
    // on either side (`1–2–3 million`, `1–2万–3万`, `1/2–3 million`), and
    // cross-scale pairs such as `8000–1.5万`.
    for idx in 0..read.len().saturating_sub(1) {
        let following_scale = read[idx + 1].explicit_scale;
        let following_units = read[idx + 1].facets.units;
        if following_scale.is_none() && following_units == 0 {
            continue;
        }
        if read[idx].scale_shift.is_some()
            || read[idx].facets.measure != MEASURE_PLAIN
            || read[idx].facets.units != 0
        {
            continue;
        }
        if following_scale.is_some() && !read[idx].scalable {
            continue;
        }
        if (idx > 0
            && is_chain_link(
                &nv.fence,
                read[idx - 1].head,
                read[idx - 1].tail,
                read[idx].head,
            ))
            || (idx + 2 < read.len()
                && is_chain_link(
                    &nv.fence,
                    read[idx + 1].head,
                    read[idx + 1].tail,
                    read[idx + 2].head,
                ))
        {
            continue;
        }
        let ascending = match (read[idx].facets.sign, read[idx + 1].facets.sign) {
            (SIGN_MINUS, SIGN_MINUS) => {
                canonical_decimal_lte(&read[idx + 1].canonical, &read[idx].canonical)
            }
            (SIGN_MINUS, _) => true,
            (_, SIGN_MINUS) => false,
            _ => canonical_decimal_lte(&read[idx].canonical, &read[idx + 1].canonical),
        };
        if ascending
            && is_scale_range_join(
                &nv.fence,
                read[idx].head,
                read[idx].tail,
                read[idx + 1].head,
            )
        {
            if let Some(shift) = following_scale {
                read[idx].scale_shift = Some(shift);
            }
            if following_units != 0 {
                read[idx].facets.units = following_units;
            }
        }
    }

    let join_re = range_join_re();
    for idx in (0..read.len().saturating_sub(1)).rev() {
        let (following_head, following_measure) =
            (read[idx + 1].head, read[idx + 1].facets.measure);
        let tail = read[idx].tail;
        if read[idx].facets.measure == MEASURE_PLAIN
            && matches!(following_measure, MEASURE_PERCENT | MEASURE_MULTIPLIER)
            && tail <= following_head
            && join_re.is_match(&nv.fence[tail..following_head])
        {
            read[idx].facets.measure = following_measure;
        }
    }

    let reportable: Vec<NumberToken> = read
        .into_iter()
        .map(|number| {
            let scaled = number.scale_shift.is_some();
            let value = match number.scale_shift {
                Some(shift) => canonical_decimal_shifted(&number.canonical, shift),
                None => number.canonical,
            };
            NumberToken {
                span: nv.orig_span(text, number.head, number.tail),
                values: vec![value.clone()],
                key: value,
                folded: number.folded,
                facets: number.facets,
                scaled,
            }
        })
        .collect();

    // Scale words already bound to a digit number (`million` in `5 million`,
    // `万` in `500万`) must not also be emitted as standalone word excuses
    // (`1000000`, `10000`).
    let excuse_view: Cow<'_, str> = if consumed_scales.is_empty() {
        Cow::Borrowed(&nv.view)
    } else {
        let mut masked = nv.view.clone().into_bytes();
        for (s_start, s_end) in consumed_scales {
            masked[s_start..s_end].fill(b' ');
        }
        Cow::Owned(String::from_utf8(masked).expect("valid UTF-8 after ASCII space masking"))
    };

    for m in cn_numeral_re().find_iter(excuse_view.as_ref()) {
        if let Some(val) = chinese_numeral_value(m.as_str()) {
            excuses.push(vec![val]);
        }
    }
    excuses.extend(english_number_runs(excuse_view.as_ref()).into_iter().map(|v| vec![v]));
    // The halves of a schedule are `Phase 1` and `Phase 2`.
    for (half, value) in [("上半", "1"), ("下半", "2")] {
        excuses.extend(excuse_view.matches(half).map(|_| vec![value.to_string()]));
    }

    // Scan maximal `[A-Za-z0-9]+` runs for standalone uppercase ASCII Roman numerals (1–39)
    let excuse_bytes = excuse_view.as_bytes();
    let mut rpos = 0usize;
    while rpos < excuse_bytes.len() {
        if excuse_bytes[rpos].is_ascii_alphanumeric() {
            let rstart = rpos;
            rpos = skip_bytes(excuse_view.as_ref(), rpos + 1, |b| b.is_ascii_alphanumeric());
            let run = &excuse_view[rstart..rpos];
            if let Some(roman_val) = parse_ascii_roman_1_to_39(run) {
                if !(run == "I" && pronoun_i_after(excuse_view.as_ref(), rpos)) {
                    excuses.push(vec![roman_val.to_string()]);
                }
            }
        } else {
            rpos += 1;
        }
    }

    excuses.retain(|vals| !vals.is_empty());
    // The view has markup blanked, so this asks about the visible text only.
    let has_han = nv.view.chars().any(is_cjk);
    (reportable, builds, excuses, has_han)
}

#[cfg(test)]
mod tests {
    use super::scan_digit_numbers;

    #[test]
    fn leading_decimal_boundaries() {
        let view = ".25–.5 持续.5秒 End. 5 1. item v1.2.3 id.5 a_.5 1..5 .5.6";
        let tokens: Vec<_> = scan_digit_numbers(view)
            .into_iter()
            .map(|(start, end)| &view[start..end])
            .collect();
        assert_eq!(
            tokens,
            [
                ".25", ".5", ".5", "5", "1", "1.2.3", "5", "5", "1", "5", "5.6"
            ]
        );
    }
}
