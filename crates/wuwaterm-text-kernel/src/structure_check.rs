//! Layer 1 deterministic pair structure checks (`structure-check-v1`, ADR 0022).
//!
//! Direct Rust port of `wuwaterm.structural_checks.check_segment_structure`
//! with exact arbitrary-precision decimal normalization (pure ASCII digit/dot
//! shifting, zero floating-point approximation), linear-time scanning
//! (`aho-corasick`, `regex`, and single-character boundary slices with zero
//! catastrophic backtracking), and Unicode category parity with Python 3.11–3.14.

use std::collections::{HashMap, HashSet, VecDeque};
use std::sync::OnceLock;

use aho_corasick::{AhoCorasick, AhoCorasickBuilder, MatchKind};
use regex::Regex;
use unicode_general_category::{GeneralCategory, UNICODE_VERSION, get_general_category};
use unicode_normalization::{UNICODE_VERSION as NFKC_UNICODE_VERSION, UnicodeNormalization};

use crate::structure_unicode_data::{
    ND_ZERO_BASES, SPECIAL_NUMERIC_FRACS, SPECIAL_NUMERIC_INT_RUNS,
};
use crate::text_spans::{
    count_utf8_scalars, is_py_isdigit, is_py_isspace, is_spec_whitespace, paragraph_ranges,
};

pub const STRUCTURE_CHECK_VERSION: &str = "structure-check-v1";
pub const STRUCTURE_CHECKS: &[&str] = &["empty_target", "numbers", "placeholders", "paragraphs"];
pub const STRUCTURE_RULES: &[&str] = &[
    "empty_target",
    "paragraph_count_mismatch",
    "line_count_mismatch",
    "placeholder_missing",
    "placeholder_unexpected",
    "tag_unbalanced",
    "number_missing",
    "number_unexpected",
];
pub const STRUCTURE_UNICODE_VERSION: (u64, u64, u64) = UNICODE_VERSION;
pub const STRUCTURE_NFKC_UNICODE_VERSION: (u8, u8, u8) = NFKC_UNICODE_VERSION;

pub const CAT_OTHER: u8 = 0;
pub const CAT_CF: u8 = 1;
pub const CAT_ND: u8 = 2;
pub const CAT_NO: u8 = 3;
pub const CAT_NL: u8 = 4;

const MAX_WORD_NUMBER: u128 = 100_000_000_000_000_000_000; // 10^20
const MAX_WORD_NUMBER_DIGITS: usize = 21; // len(str(10**20))
const MAX_WAYS: usize = 8;

const FENCE_NONE: u8 = 0;
const FENCE_PLAIN: u8 = 1; // '\x00'
const FENCE_TAG: u8 = 2; // '\x01'

const MEASURE_PLAIN: u8 = 0b001;
const MEASURE_PERCENT: u8 = 0b010;
const MEASURE_MULTIPLIER: u8 = 0b100;
const MEASURE_COUNT_OR_MULTIPLIER: u8 = MEASURE_PLAIN | MEASURE_MULTIPLIER;

const UNIT_SECOND: u8 = 0b0001;
const UNIT_MINUTE: u8 = 0b0010;
const UNIT_HOUR: u8 = 0b0100;
const UNIT_METER: u8 = 0b1000;
const UNIT_METER_OR_MINUTE: u8 = UNIT_METER | UNIT_MINUTE;

const SIGN_NONE: u8 = 0;
const SIGN_PLUS: u8 = 1;
const SIGN_MINUS: u8 = 2;

const POLARITY_NONE: u8 = 0;
const POLARITY_GREATER: u8 = 1;
const POLARITY_LESS: u8 = 2;

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct StructureSpan {
    pub start: usize,
    pub end: usize,
    pub text: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct StructureFinding {
    pub rule_id: &'static str,
    pub source_span: Option<StructureSpan>,
    pub target_span: Option<StructureSpan>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct StructureLayout {
    pub source_paragraphs: usize,
    pub target_paragraphs: usize,
    pub source_lines: usize,
    pub target_lines: usize,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SegmentStructureReport {
    pub findings: Vec<StructureFinding>,
    pub layout: StructureLayout,
}

// ---------------------------------------------------------------------------
// Runtime Unicode category & numeric delta overrides (Python 3.11–3.14 parity)
// ---------------------------------------------------------------------------

#[derive(Debug, Default)]
struct StructureUnicodeOverrides {
    category_overrides: Vec<(u32, u8)>,
    extra_nd_digits: Vec<(u32, u8)>,
    numeric_overrides: Vec<(u32, Option<String>)>,
    word_extra: Vec<(u32, u32)>,
    word_removed: Vec<(u32, u32)>,
    nfkc_overrides: Vec<(u32, String)>,
}

static STRUCTURE_UNICODE_OVERRIDES: OnceLock<StructureUnicodeOverrides> = OnceLock::new();

#[inline]
fn in_ranges(ranges: &[(u32, u32)], cp: u32) -> bool {
    ranges
        .binary_search_by(|&(lo, hi)| {
            if cp < lo {
                std::cmp::Ordering::Greater
            } else if cp > hi {
                std::cmp::Ordering::Less
            } else {
                std::cmp::Ordering::Equal
            }
        })
        .is_ok()
}

/// Install the running Python runtime's `Cf`/`Nd`/`No`/`Nl`, `numeric`, word-char
/// (`isalnum`/`_`), and single-char NFKC deltas over the built-in Unicode tables.
/// First call wins.
pub fn set_structure_unicode_overrides(
    mut category_overrides: Vec<(u32, u8)>,
    mut extra_nd_digits: Vec<(u32, u8)>,
    mut numeric_overrides: Vec<(u32, Option<String>)>,
    mut word_extra: Vec<(u32, u32)>,
    mut word_removed: Vec<(u32, u32)>,
    mut nfkc_overrides: Vec<(u32, String)>,
) -> bool {
    category_overrides.sort_unstable_by_key(|&(cp, _)| cp);
    extra_nd_digits.sort_unstable_by_key(|&(cp, _)| cp);
    numeric_overrides.sort_unstable_by_key(|(cp, _)| *cp);
    word_extra.sort_unstable_by_key(|&(lo, _)| lo);
    word_removed.sort_unstable_by_key(|&(lo, _)| lo);
    nfkc_overrides.sort_unstable_by_key(|(cp, _)| *cp);
    STRUCTURE_UNICODE_OVERRIDES
        .set(StructureUnicodeOverrides {
            category_overrides,
            extra_nd_digits,
            numeric_overrides,
            word_extra,
            word_removed,
            nfkc_overrides,
        })
        .is_ok()
}

#[inline]
fn builtin_category_code(c: char) -> u8 {
    match get_general_category(c) {
        GeneralCategory::Format => CAT_CF,
        GeneralCategory::DecimalNumber => CAT_ND,
        GeneralCategory::OtherNumber => CAT_NO,
        GeneralCategory::LetterNumber => CAT_NL,
        _ => CAT_OTHER,
    }
}

/// Active structure category (`CAT_OTHER`/`CAT_CF`/`CAT_ND`/`CAT_NO`/`CAT_NL`),
/// honoring any runtime override installed via [`set_structure_unicode_overrides`].
#[inline]
pub fn structure_category_code(c: char) -> u8 {
    if let Some(overrides) = STRUCTURE_UNICODE_OVERRIDES.get() {
        if !overrides.category_overrides.is_empty() {
            let cp = c as u32;
            if let Ok(idx) = overrides
                .category_overrides
                .binary_search_by_key(&cp, |&(k, _)| k)
            {
                return overrides.category_overrides[idx].1;
            }
        }
    }
    builtin_category_code(c)
}

/// Map every scalar in `text` to its active `CAT_*` byte (for fast parity tests).
pub fn structure_category_flags(text: &str) -> Vec<u8> {
    text.chars().map(structure_category_code).collect()
}

pub type StructureUnicodeRanges = (
    Vec<(u32, u32)>,
    Vec<(u32, u32)>,
    Vec<(u32, u32)>,
    Vec<(u32, u32)>,
    Vec<(u32, u32)>,
);

#[inline]
fn builtin_is_word_char(c: char) -> bool {
    if c == '_' {
        return true;
    }
    if c.is_ascii() {
        return c.is_ascii_alphanumeric();
    }
    matches!(
        get_general_category(c),
        GeneralCategory::UppercaseLetter
            | GeneralCategory::LowercaseLetter
            | GeneralCategory::TitlecaseLetter
            | GeneralCategory::ModifierLetter
            | GeneralCategory::OtherLetter
            | GeneralCategory::DecimalNumber
            | GeneralCategory::OtherNumber
            | GeneralCategory::LetterNumber
    )
}

/// Return compressed inclusive `(lo, hi)` ranges for built-in Unicode 16.0
/// `(Cf, Nd, No, Nl, word)` so a host runtime can compute its exact delta once.
pub fn structure_unicode_ranges() -> StructureUnicodeRanges {
    let mut cf = Vec::new();
    let mut nd = Vec::new();
    let mut no = Vec::new();
    let mut nl = Vec::new();
    let mut word = Vec::new();
    let push_cp = |ranges: &mut Vec<(u32, u32)>, cp: u32| {
        if let Some(last) = ranges.last_mut() {
            if cp == last.1 + 1 {
                last.1 = cp;
                return;
            }
        }
        ranges.push((cp, cp));
    };
    for cp in 0u32..=0x10FFFF {
        let Some(ch) = char::from_u32(cp) else {
            continue;
        };
        match builtin_category_code(ch) {
            CAT_CF => push_cp(&mut cf, cp),
            CAT_ND => push_cp(&mut nd, cp),
            CAT_NO => push_cp(&mut no, cp),
            CAT_NL => push_cp(&mut nl, cp),
            _ => {}
        }
        if builtin_is_word_char(ch) {
            push_cp(&mut word, cp);
        }
    }
    (cf, nd, no, nl, word)
}

/// Return all non-ASCII scalars whose built-in `unicode-normalization` NFKC
/// form differs from the scalar itself, so an older Python runtime can derive
/// its exact NFKC delta in < 1 ms.
pub fn structure_nfkc_non_identity() -> Vec<(u32, String)> {
    let mut out = Vec::new();
    let mut buf = String::new();
    for cp in 0x80u32..=0x10FFFF {
        if (0xAC00..=0xD7A3).contains(&cp) {
            continue;
        }
        let Some(ch) = char::from_u32(cp) else {
            continue;
        };
        buf.clear();
        buf.extend(ch.nfkc());
        let mut chars = buf.chars();
        let is_identity = chars.next() == Some(ch) && chars.next().is_none();
        if !is_identity {
            out.push((cp, buf.clone()));
        }
    }
    out
}

#[inline]
fn structure_nfkc_into(c: char, out: &mut String) {
    out.clear();
    if let Some(overrides) = STRUCTURE_UNICODE_OVERRIDES.get() {
        if !overrides.nfkc_overrides.is_empty() {
            let cp = c as u32;
            if let Ok(pos) = overrides
                .nfkc_overrides
                .binary_search_by_key(&cp, |(k, _)| *k)
            {
                out.push_str(&overrides.nfkc_overrides[pos].1);
                return;
            }
        }
    }
    out.extend(c.nfkc());
}

#[inline]
fn nd_decimal_digit(c: char) -> u8 {
    if c.is_ascii_digit() {
        return (c as u8) - b'0';
    }
    let cp = c as u32;
    let idx = ND_ZERO_BASES.partition_point(|&base| base <= cp);
    if idx > 0 {
        let base = ND_ZERO_BASES[idx - 1];
        if cp < base + 10 {
            return (cp - base) as u8;
        }
    }
    if let Some(overrides) = STRUCTURE_UNICODE_OVERRIDES.get() {
        if let Ok(pos) = overrides
            .extra_nd_digits
            .binary_search_by_key(&cp, |&(k, _)| k)
        {
            return overrides.extra_nd_digits[pos].1;
        }
    }
    0
}

fn special_numeric_canonical(c: char) -> Option<String> {
    let cp = c as u32;
    if let Some(overrides) = STRUCTURE_UNICODE_OVERRIDES.get() {
        if !overrides.numeric_overrides.is_empty() {
            if let Ok(pos) = overrides
                .numeric_overrides
                .binary_search_by_key(&cp, |(k, _)| *k)
            {
                return overrides.numeric_overrides[pos].1.clone();
            }
        }
    }
    if let Ok(pos) = SPECIAL_NUMERIC_FRACS.binary_search_by_key(&cp, |&(k, _)| k) {
        return Some(SPECIAL_NUMERIC_FRACS[pos].1.to_string());
    }
    let idx = SPECIAL_NUMERIC_INT_RUNS.partition_point(|&(start, _, _, _)| start <= cp);
    if idx > 0 {
        let (start, len, start_val, step) = SPECIAL_NUMERIC_INT_RUNS[idx - 1];
        let offset = cp - start;
        if offset < u32::from(len) {
            let val = start_val + i64::from(offset) * step;
            return Some(val.to_string());
        }
    }
    None
}

#[inline]
fn is_py_word_char(c: char) -> bool {
    if c == '_' {
        return true;
    }
    if c.is_ascii() {
        return c.is_ascii_alphanumeric();
    }
    if let Some(overrides) = STRUCTURE_UNICODE_OVERRIDES.get() {
        let cp = c as u32;
        if in_ranges(&overrides.word_removed, cp) {
            return false;
        }
        if in_ranges(&overrides.word_extra, cp) {
            return true;
        }
    }
    builtin_is_word_char(c)
}

// ---------------------------------------------------------------------------
// Blank & Layout checks
// ---------------------------------------------------------------------------

/// No visible scalar: only `WHITESPACE` and invisible format characters (`Cf`).
pub fn is_blank(text: &str) -> bool {
    text.chars()
        .all(|c| is_spec_whitespace(c) || structure_category_code(c) == CAT_CF)
}

#[inline]
fn has_text(line: &str) -> bool {
    line.chars().any(|c| !is_spec_whitespace(c))
}

fn unify_newlines(text: &str) -> std::borrow::Cow<'_, str> {
    if memchr::memchr(b'\r', text.as_bytes()).is_none() {
        return std::borrow::Cow::Borrowed(text);
    }
    let mut out = String::with_capacity(text.len());
    let bytes = text.as_bytes();
    let mut i = 0usize;
    let mut chunk_start = 0usize;
    while i < bytes.len() {
        if bytes[i] == b'\r' {
            out.push_str(&text[chunk_start..i]);
            out.push('\n');
            if i + 1 < bytes.len() && bytes[i + 1] == b'\n' {
                i += 2;
            } else {
                i += 1;
            }
            chunk_start = i;
        } else {
            i += 1;
        }
    }
    out.push_str(&text[chunk_start..]);
    std::borrow::Cow::Owned(out)
}

fn count_paragraphs_and_lines(text: &str) -> (usize, usize) {
    let unified = unify_newlines(text);
    let paragraphs = paragraph_ranges(&unified).len();
    if paragraphs == 0 {
        return (0, 0);
    }
    let lines = unified.split('\n').filter(|line| has_text(line)).count();
    (paragraphs, lines)
}

fn compute_layout(source: &str, target: &str) -> StructureLayout {
    let (source_paragraphs, source_lines) = count_paragraphs_and_lines(source);
    let (target_paragraphs, target_lines) = count_paragraphs_and_lines(target);
    StructureLayout {
        source_paragraphs,
        target_paragraphs,
        source_lines,
        target_lines,
    }
}

// ---------------------------------------------------------------------------
// Static compiled automata & linear-time regexes
// ---------------------------------------------------------------------------

fn cus_template_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"\{Cus:[A-Za-z]{1,16},[^{}<>\n]{0,160}\}").expect("valid CUS_TEMPLATE_RE")
    })
}

fn sap_tag_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"</?SapTag(?:[ =/][^<>\n]{0,96})?>").expect("valid SAP_TAG_RE"))
}

fn cn_numeral_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"[零〇一壹二贰貳两兩三叁參四肆五伍六陆陸七柒八捌九玖十拾百佰千仟万萬亿億]+(?:点[零〇一壹二贰貳两兩三叁參四肆五伍六陆陸七柒八捌九玖]+)?",
        )
        .expect("valid CN_NUMERAL_RE")
    })
}

fn en_word_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"[A-Za-z]+").expect("valid EN_WORD_RE"))
}

fn range_join_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"\A(?:[ \t]*[-–—~〜至到/][ \t]*|[ \t]+to[ \t]+)\z")
            .expect("valid RANGE_JOIN_RE")
    })
}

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

const POLARITY_BEFORE_PHRASES: &[(&str, u8)] = &[
    // Greater (`>`)
    ("大于等于", POLARITY_GREATER),
    ("大于", POLARITY_GREATER),
    ("超过", POLARITY_GREATER),
    ("高于", POLARITY_GREATER),
    ("多于", POLARITY_GREATER),
    ("不低于", POLARITY_GREATER),
    ("不少于", POLARITY_GREATER),
    ("不小于", POLARITY_GREATER),
    ("至少", POLARITY_GREATER),
    ("最少", POLARITY_GREATER),
    ("≥", POLARITY_GREATER),
    ("≧", POLARITY_GREATER),
    (">=", POLARITY_GREATER),
    (">", POLARITY_GREATER),
    ("at least", POLARITY_GREATER),
    ("more than", POLARITY_GREATER),
    ("greater than", POLARITY_GREATER),
    ("higher than", POLARITY_GREATER),
    ("over", POLARITY_GREATER),
    ("above", POLARITY_GREATER),
    ("exceeding", POLARITY_GREATER),
    ("exceeds", POLARITY_GREATER),
    ("no less than", POLARITY_GREATER),
    ("not less than", POLARITY_GREATER),
    ("no fewer than", POLARITY_GREATER),
    ("no lower than", POLARITY_GREATER),
    ("a minimum of", POLARITY_GREATER),
    // Less (`<`)
    ("小于等于", POLARITY_LESS),
    ("小于", POLARITY_LESS),
    ("低于", POLARITY_LESS),
    ("少于", POLARITY_LESS),
    ("不足", POLARITY_LESS),
    ("未满", POLARITY_LESS),
    ("不超过", POLARITY_LESS),
    ("不高于", POLARITY_LESS),
    ("不大于", POLARITY_LESS),
    ("不多于", POLARITY_LESS),
    ("至多", POLARITY_LESS),
    ("最多", POLARITY_LESS),
    ("≤", POLARITY_LESS),
    ("≦", POLARITY_LESS),
    ("<=", POLARITY_LESS),
    ("<", POLARITY_LESS),
    ("at most", POLARITY_LESS),
    ("less than", POLARITY_LESS),
    ("fewer than", POLARITY_LESS),
    ("lower than", POLARITY_LESS),
    ("under", POLARITY_LESS),
    ("below", POLARITY_LESS),
    ("up to", POLARITY_LESS),
    ("no more than", POLARITY_LESS),
    ("not more than", POLARITY_LESS),
    ("no greater than", POLARITY_LESS),
    ("no higher than", POLARITY_LESS),
    ("a maximum of", POLARITY_LESS),
];

fn polarity_before_matcher() -> &'static PolarityBeforeMatcher {
    static MATCHER: OnceLock<PolarityBeforeMatcher> = OnceLock::new();
    MATCHER.get_or_init(|| {
        let patterns: Vec<&str> = POLARITY_BEFORE_PHRASES.iter().map(|&(p, _)| p).collect();
        let meta: Vec<PolarityPhraseMeta> = POLARITY_BEFORE_PHRASES
            .iter()
            .map(|&(phrase, polarity)| {
                let first = phrase.chars().next().unwrap();
                PolarityPhraseMeta {
                    polarity,
                    char_len: phrase.chars().count(),
                    starts_ascii_alpha: first.is_ascii_alphabetic(),
                    is_gt: phrase == ">",
                }
            })
            .collect();
        let ac = AhoCorasickBuilder::new()
            .ascii_case_insensitive(true)
            .match_kind(MatchKind::Standard)
            .build(&patterns)
            .expect("valid polarity_before AhoCorasick");
        PolarityBeforeMatcher { ac, meta }
    })
}

// ---------------------------------------------------------------------------
// Character helpers
// ---------------------------------------------------------------------------

#[inline]
fn prev_char(text: &str, byte_pos: usize) -> Option<(usize, char)> {
    text[..byte_pos].char_indices().next_back()
}

#[inline]
fn next_char(text: &str, byte_pos: usize) -> Option<char> {
    text[byte_pos..].chars().next()
}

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

#[inline]
fn is_cn_digit(c: char) -> Option<u8> {
    match c {
        '零' | '〇' => Some(0),
        '一' | '壹' => Some(1),
        '二' | '贰' | '貳' | '两' | '兩' => Some(2),
        '三' | '叁' | '參' => Some(3),
        '四' | '肆' => Some(4),
        '五' | '伍' => Some(5),
        '六' | '陆' | '陸' => Some(6),
        '七' | '柒' => Some(7),
        '八' | '捌' => Some(8),
        '九' | '玖' => Some(9),
        _ => None,
    }
}

#[inline]
fn cn_unit_value(c: char) -> Option<u128> {
    match c {
        '十' | '拾' => Some(10),
        '百' | '佰' => Some(100),
        '千' | '仟' => Some(1_000),
        _ => None,
    }
}

#[inline]
fn cn_myriad_value(c: char) -> Option<u128> {
    match c {
        '万' | '萬' => Some(10_000),
        '亿' | '億' => Some(100_000_000),
        _ => None,
    }
}

#[inline]
fn cn_multiplier_shift(c: char) -> Option<usize> {
    match c {
        '十' | '拾' => Some(1),
        '百' | '佰' => Some(2),
        '千' | '仟' => Some(3),
        '万' | '萬' => Some(4),
        '亿' | '億' => Some(8),
        _ => None,
    }
}

#[inline]
fn is_cn_numeral_char(c: char) -> bool {
    is_cn_digit(c).is_some() || cn_unit_value(c).is_some() || cn_myriad_value(c).is_some()
}

#[inline]
fn is_stat_abbrev(word: &str) -> bool {
    matches!(word, "ATK" | "DEF" | "HP" | "DMG" | "CRIT" | "RES" | "SPD")
}

#[inline]
fn is_range_before_dash(c: char) -> bool {
    matches!(c, '%' | '秒' | '米' | '倍' | '层' | '次' | '级' | '个' | '点')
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

/// Strip leading zeros from an ASCII integer string, preserving `"0"`.
fn canonical_ascii_int(digits: &str) -> String {
    let trimmed = digits.trim_start_matches('0');
    if trimmed.is_empty() {
        "0".to_string()
    } else {
        trimmed.to_string()
    }
}

/// Exact equivalent of Python `format(Context(prec=10_000).normalize(Decimal(plain) * 10**shift_right), "f")`
/// for any unsigned ASCII decimal string `plain` containing at most one `'.'`.
fn canonical_decimal_shifted(plain: &str, shift_right: usize) -> String {
    let (int_raw, frac_raw) = match plain.split_once('.') {
        Some((i, f)) => (i, f),
        None => (plain, ""),
    };
    let mut int_buf = String::with_capacity(int_raw.len() + shift_right.max(1));
    let frac_slice: &str;
    if shift_right == 0 {
        int_buf.push_str(int_raw);
        frac_slice = frac_raw;
    } else if shift_right < frac_raw.len() {
        int_buf.push_str(int_raw);
        int_buf.push_str(&frac_raw[..shift_right]);
        frac_slice = &frac_raw[shift_right..];
    } else {
        int_buf.push_str(int_raw);
        int_buf.push_str(frac_raw);
        for _ in 0..(shift_right - frac_raw.len()) {
            int_buf.push('0');
        }
        frac_slice = "";
    }
    let int_trimmed = int_buf.trim_start_matches('0');
    let frac_trimmed = frac_slice.trim_end_matches('0');
    let mut out = String::with_capacity(int_trimmed.len().max(1) + frac_trimmed.len() + 1);
    if int_trimmed.is_empty() {
        out.push('0');
    } else {
        out.push_str(int_trimmed);
    }
    if !frac_trimmed.is_empty() {
        out.push('.');
        out.push_str(frac_trimmed);
    }
    out
}

/// Returns `(canonical_string, single_decimal_plain)` where `single_decimal_plain`
/// is `Some(plain)` when `token` has at most one `'.'` (so scale multipliers apply).
fn digit_values(token: &str) -> (String, Option<String>) {
    let plain: String = if token.as_bytes().contains(&b',') {
        token.bytes().filter(|&b| b != b',').map(char::from).collect()
    } else {
        token.to_string()
    };
    let dot_count = plain.as_bytes().iter().filter(|&&b| b == b'.').count();
    if dot_count > 1 {
        return (plain, None);
    }
    let canonical = canonical_decimal_shifted(&plain, 0);
    (canonical, Some(plain))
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
    let should_round_up = |kept_last: u8, rem: &[u8]| -> bool {
        if rem[0] > b'5' {
            return true;
        }
        if rem[0] < b'5' {
            return false;
        }
        rem[1..].iter().any(|&b| b != b'0') || ((kept_last - b'0') % 2 == 1)
    };
    if i_trim.is_empty() {
        let f_nonzero = f_trim.trim_start_matches('0');
        let mut lz = f_trim.len() - f_nonzero.len();
        if f_nonzero.len() <= PREC {
            let mut out = String::with_capacity(2 + f_trim.len());
            out.push_str("0.");
            out.push_str(f_trim);
            return out;
        }
        let mut kept: Vec<u8> = f_nonzero.as_bytes()[..PREC].to_vec();
        let rem = &f_nonzero.as_bytes()[PREC..];
        if should_round_up(kept[PREC - 1], rem) {
            let mut carry = true;
            for d in kept.iter_mut().rev() {
                if *d == b'9' {
                    *d = b'0';
                } else {
                    *d += 1;
                    carry = false;
                    break;
                }
            }
            if carry {
                if lz > 0 {
                    lz -= 1;
                    kept.pop();
                    kept.insert(0, b'1');
                } else {
                    return "1".to_string();
                }
            }
        }
        while kept.last() == Some(&b'0') {
            kept.pop();
        }
        if kept.is_empty() {
            return "0".to_string();
        }
        let mut out = String::with_capacity(2 + lz + kept.len());
        out.push_str("0.");
        for _ in 0..lz {
            out.push('0');
        }
        out.push_str(std::str::from_utf8(&kept).unwrap());
        return out;
    }

    let mut int_len = i_trim.len();
    let total_len = int_len + f_trim.len();
    if total_len <= PREC {
        if f_trim.is_empty() {
            return i_trim.to_string();
        }
        let mut out = String::with_capacity(total_len + 1);
        out.push_str(i_trim);
        out.push('.');
        out.push_str(f_trim);
        return out;
    }
    let mut combined = Vec::with_capacity(total_len);
    combined.extend_from_slice(i_trim.as_bytes());
    combined.extend_from_slice(f_trim.as_bytes());
    let mut kept: Vec<u8> = combined[..PREC].to_vec();
    let rem = &combined[PREC..];
    if should_round_up(kept[PREC - 1], rem) {
        let mut carry = true;
        for d in kept.iter_mut().rev() {
            if *d == b'9' {
                *d = b'0';
            } else {
                *d += 1;
                carry = false;
                break;
            }
        }
        if carry {
            kept.insert(0, b'1');
            int_len += 1;
        }
    }
    let int_part = std::str::from_utf8(&kept[..int_len]).unwrap();
    let frac_part = std::str::from_utf8(&kept[int_len..])
        .unwrap()
        .trim_end_matches('0');
    if frac_part.is_empty() {
        int_part.to_string()
    } else {
        let mut out = String::with_capacity(int_part.len() + 1 + frac_part.len());
        out.push_str(int_part);
        out.push('.');
        out.push_str(frac_part);
        out
    }
}

fn chinese_numeral_value(run: &str) -> Option<String> {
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
        let mut total: u128 = 0;
        let mut section: u128 = 0;
        let mut number: u128 = 0;
        for ch in int_chars {
            if let Some(d) = is_cn_digit(ch) {
                number = u128::from(d);
            } else if let Some(unit) = cn_unit_value(ch) {
                let factor = if number == 0 { 1 } else { number };
                section = section.saturating_add(factor.saturating_mul(unit));
                number = 0;
            } else if matches!(ch, '万' | '萬') {
                let chunk = section.saturating_add(number);
                let factor = if chunk == 0 { 1 } else { chunk };
                total = total.saturating_add(factor.saturating_mul(10_000));
                section = 0;
                number = 0;
            } else if let Some(myriad) = cn_myriad_value(ch) {
                let chunk = total.saturating_add(section).saturating_add(number);
                let factor = if chunk == 0 { 1 } else { chunk };
                total = factor.saturating_mul(myriad);
                section = 0;
                number = 0;
            }
            if total.max(section) > MAX_WORD_NUMBER {
                return None;
            }
        }
        total.saturating_add(section).saturating_add(number).to_string()
    };
    if let Some(frac) = fraction {
        let mut frac_digits = String::with_capacity(frac.len());
        for ch in frac.chars() {
            if let Some(d) = is_cn_digit(ch) {
                frac_digits.push(char::from(b'0' + d));
            }
        }
        Some(canonical_cn_fraction_28(&int_str, &frac_digits))
    } else {
        Some(canonical_ascii_int(&int_str))
    }
}

fn en_number_word(word: &str) -> Option<u128> {
    match word {
        "zero" => Some(0),
        "one" | "first" | "once" => Some(1),
        "two" | "second" | "twice" | "double" => Some(2),
        "three" | "third" | "thrice" | "triple" => Some(3),
        "four" | "fourth" | "quadruple" => Some(4),
        "five" | "fifth" => Some(5),
        "six" | "sixth" => Some(6),
        "seven" | "seventh" => Some(7),
        "eight" | "eighth" => Some(8),
        "nine" | "ninth" => Some(9),
        "ten" | "tenth" => Some(10),
        "eleven" | "eleventh" => Some(11),
        "twelve" | "twelfth" | "dozen" => Some(12),
        "thirteen" | "thirteenth" => Some(13),
        "fourteen" | "fourteenth" => Some(14),
        "fifteen" | "fifteenth" => Some(15),
        "sixteen" | "sixteenth" => Some(16),
        "seventeen" | "seventeenth" => Some(17),
        "eighteen" | "eighteenth" => Some(18),
        "nineteen" | "nineteenth" => Some(19),
        "twenty" | "twentieth" => Some(20),
        "thirty" | "thirtieth" => Some(30),
        "forty" | "fortieth" => Some(40),
        "fifty" | "fiftieth" => Some(50),
        "sixty" | "sixtieth" => Some(60),
        "seventy" | "seventieth" => Some(70),
        "eighty" | "eightieth" => Some(80),
        "ninety" | "ninetieth" => Some(90),
        _ => None,
    }
}

fn en_month_number(word: &str) -> Option<u8> {
    match word {
        "january" | "jan" => Some(1),
        "february" | "feb" => Some(2),
        "march" | "mar" => Some(3),
        "april" | "apr" => Some(4),
        "may" => Some(5),
        "june" | "jun" => Some(6),
        "july" | "jul" => Some(7),
        "august" | "aug" => Some(8),
        "september" | "sep" | "sept" => Some(9),
        "october" | "oct" => Some(10),
        "november" | "nov" => Some(11),
        "december" | "dec" => Some(12),
        _ => None,
    }
}

fn en_scale_value(word: &str) -> Option<u128> {
    match word {
        "hundred" | "hundredth" => Some(100),
        "thousand" | "thousandth" => Some(1_000),
        "million" | "millionth" => Some(1_000_000),
        "billion" | "billionth" => Some(1_000_000_000),
        _ => None,
    }
}

fn english_number_runs(text: &str) -> Vec<String> {
    let mut values = Vec::new();
    let mut total: u128 = 0;
    let mut current: u128 = 0;
    let mut active = false;
    let mut previous_end = 0usize;

    let close = |values: &mut Vec<String>,
                 total: &mut u128,
                 current: &mut u128,
                 active: &mut bool| {
        if *active && total.saturating_add(*current) <= MAX_WORD_NUMBER {
            values.push(total.saturating_add(*current).to_string());
        }
        *total = 0;
        *current = 0;
        *active = false;
    };

    for m in en_word_re().find_iter(text) {
        let word = m.as_str().to_ascii_lowercase();
        let gap = &text[previous_end..m.start()];
        let joined = active && gap.bytes().all(|b| matches!(b, b' ' | b'\t' | b'-'));
        if word == "and" && joined {
            previous_end = m.end();
            continue;
        }
        if let Some(month) = en_month_number(&word) {
            close(&mut values, &mut total, &mut current, &mut active);
            values.push(month.to_string());
            previous_end = m.end();
            continue;
        }
        if let Some(val) = en_number_word(&word) {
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
            let mult = if current == 0 { 1 } else { current };
            if scale == 100 {
                current = mult.saturating_mul(100).min(MAX_WORD_NUMBER + 1);
            } else {
                total = total
                    .saturating_add(mult.saturating_mul(scale))
                    .min(MAX_WORD_NUMBER + 1);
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
    if token.is_empty() {
        return None;
    }
    let bytes = token.as_bytes();
    let mut i = 0usize;
    let mut val = 0u8;
    // X{0,3}
    let mut x_count = 0u8;
    while i < bytes.len() && bytes[i] == b'X' && x_count < 3 {
        i += 1;
        x_count += 1;
        val += 10;
    }
    // (?:IX|IV|V?I{0,3})
    if i + 1 < bytes.len() && bytes[i] == b'I' && bytes[i + 1] == b'X' {
        i += 2;
        val += 9;
    } else if i + 1 < bytes.len() && bytes[i] == b'I' && bytes[i + 1] == b'V' {
        i += 2;
        val += 4;
    } else {
        if i < bytes.len() && bytes[i] == b'V' {
            i += 1;
            val += 5;
        }
        let mut i_count = 0u8;
        while i < bytes.len() && bytes[i] == b'I' && i_count < 3 {
            i += 1;
            i_count += 1;
            val += 1;
        }
    }
    if i == bytes.len() && val > 0 {
        Some(val)
    } else {
        None
    }
}

fn pronoun_i_after(view: &str, after_pos: usize) -> bool {
    let mut rest = &view[after_pos..];
    while let Some(b) = rest.as_bytes().first() {
        if *b == b' ' || *b == b'\t' {
            rest = &rest[1..];
        } else {
            break;
        }
    }
    matches!(rest.chars().next(), Some(c) if c.is_ascii_alphabetic() || c == '\'' || c == '’')
}

// ---------------------------------------------------------------------------
// Markup scanner (exact `_MARKUP_RE` linear-time scanner, zero backtracking)
// ---------------------------------------------------------------------------

#[derive(Clone, Debug)]
struct TagInfo {
    is_closing: bool,
    is_self_closing: bool,
    name: String,
}

#[derive(Clone, Debug)]
struct MarkupToken {
    span: StructureSpan,
    byte_start: usize,
    byte_end: usize,
    key: String,
    tag_info: Option<TagInfo>,
}

fn try_match_wuwa_opaque(bytes: &[u8], pos: usize) -> Option<usize> {
    // `__WUWA_(?:TERM|HTML)_[0-9a-f]{16}_[0-9]{4,}__`
    let rest = &bytes[pos..];
    if rest.len() < 12 + 16 + 1 + 4 + 2 {
        return None;
    }
    if !(rest.starts_with(b"__WUWA_TERM_") || rest.starts_with(b"__WUWA_HTML_")) {
        return None;
    }
    let mut i = 12usize;
    for _ in 0..16 {
        let b = rest[i];
        if !(b.is_ascii_digit() || (b'a'..=b'f').contains(&b)) {
            return None;
        }
        i += 1;
    }
    if rest[i] != b'_' {
        return None;
    }
    i += 1;
    let digit_start = i;
    while i < rest.len() && rest[i].is_ascii_digit() {
        i += 1;
    }
    if i - digit_start < 4 {
        return None;
    }
    if i + 2 <= rest.len() && rest[i] == b'_' && rest[i + 1] == b'_' {
        Some(pos + i + 2)
    } else {
        None
    }
}

fn try_match_double_brace(text: &str, pos: usize) -> Option<usize> {
    // `\{\{[^{}\s]{1,64}\}\}`
    let rest = &text[pos..];
    if !rest.starts_with("{{") {
        return None;
    }
    let inner = &rest[2..];
    let mut count = 0usize;
    for (rel, ch) in inner.char_indices() {
        if ch == '}' {
            if count >= 1 && inner[rel..].starts_with("}}") {
                return Some(pos + 2 + rel + 2);
            }
            return None;
        }
        if ch == '{' || is_py_isspace(ch) {
            return None;
        }
        count += 1;
        if count > 64 {
            return None;
        }
    }
    None
}

fn try_match_gender_switch(text: &str, pos: usize) -> Option<(usize, String)> {
    // `\{[A-Za-z_][A-Za-z0-9_]*=[^{};<>\n]{0,64}(?:;[A-Za-z_][A-Za-z0-9_]*=[^{};<>\n]{0,64})+\}`
    let bytes = text.as_bytes();
    if bytes[pos] != b'{' {
        return None;
    }
    let mut cur = pos + 1;
    let mut keys: Vec<&str> = Vec::with_capacity(2);
    loop {
        if cur >= bytes.len() {
            return None;
        }
        let b0 = bytes[cur];
        if !(b0.is_ascii_alphabetic() || b0 == b'_') {
            return None;
        }
        let key_start = cur;
        cur += 1;
        while cur < bytes.len() && (bytes[cur].is_ascii_alphanumeric() || bytes[cur] == b'_') {
            cur += 1;
        }
        let key = &text[key_start..cur];
        if cur >= bytes.len() || bytes[cur] != b'=' {
            return None;
        }
        keys.push(key);
        cur += 1;
        // Value: `[^{};<>\n]{0,64}`
        let mut val_scalars = 0usize;
        let mut delim = None;
        for (rel, ch) in text[cur..].char_indices() {
            match ch {
                ';' | '}' => {
                    cur += rel;
                    delim = Some(ch);
                    break;
                }
                '{' | '<' | '>' | '\n' => return None,
                _ => {
                    val_scalars += 1;
                    if val_scalars > 64 {
                        return None;
                    }
                }
            }
        }
        match delim {
            Some(';') => {
                cur += 1;
            }
            Some('}') => {
                if keys.len() >= 2 {
                    let mut normalized = String::from("{");
                    for (idx, k) in keys.iter().enumerate() {
                        if idx > 0 {
                            normalized.push(';');
                        }
                        normalized.push_str(k);
                        normalized.push('=');
                    }
                    normalized.push('}');
                    return Some((cur + 1, normalized));
                }
                return None;
            }
            _ => return None,
        }
    }
}

fn try_match_single_brace(text: &str, pos: usize) -> Option<usize> {
    // `\{[^{}\s]{1,64}\}`
    let bytes = text.as_bytes();
    if bytes[pos] != b'{' {
        return None;
    }
    let inner = &text[pos + 1..];
    let mut count = 0usize;
    for (rel, ch) in inner.char_indices() {
        if ch == '}' {
            return (count >= 1).then_some(pos + 1 + rel + 1);
        }
        if ch == '{' || is_py_isspace(ch) {
            return None;
        }
        count += 1;
        if count > 64 {
            return None;
        }
    }
    None
}

fn try_match_tag(text: &str, pos: usize) -> Option<(usize, TagInfo)> {
    // `<(/?)(?!SapTag(?=[=>/\s]))([A-Za-z][A-Za-z0-9_-]{0,31})(?:[ =/][^<>\n]{0,96})?>`
    let bytes = text.as_bytes();
    if bytes[pos] != b'<' {
        return None;
    }
    let mut cur = pos + 1;
    let is_closing = if cur < bytes.len() && bytes[cur] == b'/' {
        cur += 1;
        true
    } else {
        false
    };
    if text[cur..].starts_with("SapTag") {
        if let Some(after) = next_char(text, cur + 6) {
            if matches!(after, '=' | '>' | '/') || is_py_isspace(after) {
                return None;
            }
        }
    }
    if cur >= bytes.len() || !bytes[cur].is_ascii_alphabetic() {
        return None;
    }
    let name_start = cur;
    cur += 1;
    let mut name_len = 1usize;
    while cur < bytes.len()
        && name_len < 32
        && (bytes[cur].is_ascii_alphanumeric() || bytes[cur] == b'_' || bytes[cur] == b'-')
    {
        cur += 1;
        name_len += 1;
    }
    let name = &text[name_start..cur];
    if cur >= bytes.len() {
        return None;
    }
    if bytes[cur] == b'>' {
        let end = cur + 1;
        return Some((
            end,
            TagInfo {
                is_closing,
                is_self_closing: false,
                name: name.to_string(),
            },
        ));
    }
    if !matches!(bytes[cur], b' ' | b'=' | b'/') {
        return None;
    }
    cur += 1;
    let mut attr_scalars = 0usize;
    for (rel, ch) in text[cur..].char_indices() {
        if ch == '>' {
            let end = cur + rel + 1;
            let is_self_closing = text[pos..end].ends_with("/>");
            return Some((
                end,
                TagInfo {
                    is_closing,
                    is_self_closing,
                    name: name.to_string(),
                },
            ));
        }
        if ch == '<' || ch == '\n' {
            return None;
        }
        attr_scalars += 1;
        if attr_scalars > 96 {
            return None;
        }
    }
    None
}

fn try_match_printf(text: &str, pos: usize) -> Option<usize> {
    // `(?<![A-Za-z0-9])%(?:\d+\$)?[+\-#]*0*(?:[1-9]\d*)?(?:\.\d+)?[diouxXeEfFgGcrs](?![A-Za-z0-9])`
    let bytes = text.as_bytes();
    if bytes[pos] != b'%' {
        return None;
    }
    if prev_char(text, pos).is_some_and(|(_, prev)| prev.is_ascii_alphanumeric()) {
        return None;
    }
    let mut cur = pos + 1;
    // Optional `(?:\d+\$)?` where `\d` is Unicode `Nd`
    let mut p = cur;
    let mut saw_d = false;
    while let Some(ch) = next_char(text, p) {
        if structure_category_code(ch) == CAT_ND {
            saw_d = true;
            p += ch.len_utf8();
        } else {
            break;
        }
    }
    if saw_d && p < bytes.len() && bytes[p] == b'$' {
        cur = p + 1;
    }
    // `[+\-#]*`
    while cur < bytes.len() && matches!(bytes[cur], b'+' | b'-' | b'#') {
        cur += 1;
    }
    // `0*`
    while cur < bytes.len() && bytes[cur] == b'0' {
        cur += 1;
    }
    // `(?:[1-9]\d*)?`
    if cur < bytes.len() && (b'1'..=b'9').contains(&bytes[cur]) {
        cur += 1;
        while let Some(ch) = next_char(text, cur) {
            if structure_category_code(ch) == CAT_ND {
                cur += ch.len_utf8();
            } else {
                break;
            }
        }
    }
    // `(?:\.\d+)?`
    if cur < bytes.len() && bytes[cur] == b'.' {
        let mut dot_p = cur + 1;
        let mut saw_frac_d = false;
        while let Some(ch) = next_char(text, dot_p) {
            if structure_category_code(ch) == CAT_ND {
                saw_frac_d = true;
                dot_p += ch.len_utf8();
            } else {
                break;
            }
        }
        if !saw_frac_d {
            return None;
        }
        cur = dot_p;
    }
    // `[diouxXeEfFgGcrs](?![A-Za-z0-9])`
    if cur >= bytes.len() {
        return None;
    }
    if !matches!(
        bytes[cur],
        b'd' | b'i'
            | b'o'
            | b'u'
            | b'x'
            | b'X'
            | b'e'
            | b'E'
            | b'f'
            | b'F'
            | b'g'
            | b'G'
            | b'c'
            | b'r'
            | b's'
    ) {
        return None;
    }
    let end = cur + 1;
    if next_char(text, end).is_some_and(|after| after.is_ascii_alphanumeric()) {
        return None;
    }
    Some(end)
}

fn markup_tokens(text: &str) -> Vec<MarkupToken> {
    let bytes = text.as_bytes();
    let mut tokens = Vec::new();
    let mut pos = 0usize;
    let mut scalar_idx = 0usize;
    while pos < bytes.len() {
        let matched: Option<(usize, Option<String>, Option<TagInfo>)> = match bytes[pos] {
            b'_' => try_match_wuwa_opaque(bytes, pos).map(|end| (end, None, None)),
            b'{' => {
                if let Some(end) = try_match_double_brace(text, pos) {
                    Some((end, None, None))
                } else if let Some((end, key)) = try_match_gender_switch(text, pos) {
                    Some((end, Some(key), None))
                } else {
                    try_match_single_brace(text, pos).map(|end| (end, None, None))
                }
            }
            b'<' => try_match_tag(text, pos).map(|(end, info)| (end, None, Some(info))),
            b'%' => try_match_printf(text, pos).map(|end| (end, None, None)),
            _ => None,
        };
        if let Some((end, custom_key, tag_info)) = matched {
            let slice = &text[pos..end];
            let end_scalar = scalar_idx + count_utf8_scalars(slice.as_bytes());
            let key = custom_key.unwrap_or_else(|| slice.to_string());
            tokens.push(MarkupToken {
                span: StructureSpan {
                    start: scalar_idx,
                    end: end_scalar,
                    text: slice.to_string(),
                },
                byte_start: pos,
                byte_end: end,
                key,
                tag_info,
            });
            pos = end;
            scalar_idx = end_scalar;
        } else {
            let ch = text[pos..].chars().next().unwrap();
            pos += ch.len_utf8();
            scalar_idx += 1;
        }
    }
    tokens
}

fn unbalanced_tags<'a>(
    tokens: &'a [MarkupToken],
    closing_names: &HashSet<&str>,
) -> Vec<&'a MarkupToken> {
    let mut stack: Vec<(&str, &'a MarkupToken)> = Vec::new();
    let mut offending: Vec<&'a MarkupToken> = Vec::new();
    for token in tokens {
        let Some(tag) = token.tag_info.as_ref() else {
            continue;
        };
        if tag.is_self_closing || !closing_names.contains(tag.name.as_str()) {
            continue;
        }
        if !tag.is_closing {
            stack.push((tag.name.as_str(), token));
        } else if stack.last().is_some_and(|&(name, _)| name == tag.name) {
            stack.pop();
        } else {
            offending.push(token);
        }
    }
    for (_, token) in stack {
        offending.push(token);
    }
    offending.sort_by_key(|token| token.span.start);
    offending
}

fn markup_findings(
    source_tokens: &[MarkupToken],
    target_tokens: &[MarkupToken],
) -> Vec<StructureFinding> {
    let mut available: HashMap<&str, usize> = HashMap::new();
    for token in target_tokens {
        *available.entry(token.key.as_str()).or_insert(0) += 1;
    }
    let mut findings = Vec::new();
    for token in source_tokens {
        if let Some(cnt) = available.get_mut(token.key.as_str()) {
            if *cnt > 0 {
                *cnt -= 1;
                continue;
            }
        }
        findings.push(StructureFinding {
            rule_id: "placeholder_missing",
            source_span: Some(token.span.clone()),
            target_span: None,
        });
    }
    let mut expected: HashMap<&str, usize> = HashMap::new();
    for token in source_tokens {
        *expected.entry(token.key.as_str()).or_insert(0) += 1;
    }
    for token in target_tokens {
        if let Some(cnt) = expected.get_mut(token.key.as_str()) {
            if *cnt > 0 {
                *cnt -= 1;
                continue;
            }
        }
        findings.push(StructureFinding {
            rule_id: "placeholder_unexpected",
            source_span: None,
            target_span: Some(token.span.clone()),
        });
    }
    if !findings.is_empty() {
        return findings;
    }
    let closing: HashSet<&str> = source_tokens
        .iter()
        .filter_map(|token| {
            token
                .tag_info
                .as_ref()
                .filter(|t| t.is_closing)
                .map(|t| t.name.as_str())
        })
        .collect();
    if !unbalanced_tags(source_tokens, &closing).is_empty() {
        return Vec::new();
    }
    unbalanced_tags(target_tokens, &closing)
        .into_iter()
        .map(|token| StructureFinding {
            rule_id: "tag_unbalanced",
            source_span: None,
            target_span: Some(token.span.clone()),
        })
        .collect()
}

// ---------------------------------------------------------------------------
// Numeric view, facets, build markers, and digit/word extraction
// ---------------------------------------------------------------------------

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
struct Facets {
    measure: u8,
    units: u8,
    sign: u8,
    polarity: u8,
}

const PLAIN_FACETS: Facets = Facets {
    measure: MEASURE_PLAIN,
    units: 0,
    sign: SIGN_NONE,
    polarity: POLARITY_NONE,
};

#[inline]
fn facets_compatible(left: Facets, right: Facets) -> bool {
    (left.measure & right.measure) != 0
        && (left.units == 0 || right.units == 0 || (left.units & right.units) != 0)
        && (left.sign == SIGN_NONE || right.sign == SIGN_NONE || left.sign == right.sign)
        && (left.polarity == POLARITY_NONE
            || right.polarity == POLARITY_NONE
            || left.polarity == right.polarity)
}

#[derive(Clone, Debug)]
struct NumberToken {
    span: StructureSpan,
    values: Vec<String>, // sorted, deduplicated
    key: String,
    folded: String,
    facets: Facets,
}

#[derive(Clone, Debug)]
struct BuildToken {
    span: StructureSpan,
    s: Option<u8>,
    r: Option<u8>,
}

struct NumericView {
    view: String,
    fence: String,
    /// Maps every UTF-8 char start byte in `view`/`fence` to its original scalar index in `text`.
    byte_to_orig_scalar: Vec<usize>,
    /// Maps every original scalar index `0..=scalar_len` in `text` to its UTF-8 byte offset.
    orig_scalar_to_byte: Vec<usize>,
    specials: Vec<Vec<String>>,
}

impl NumericView {
    fn orig_span(&self, text: &str, head_byte: usize, tail_byte: usize) -> StructureSpan {
        let start = self.byte_to_orig_scalar[head_byte];
        // Find start byte of last char before `tail_byte`.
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
            i += 1;
            while i < bytes.len() && bytes[i].is_ascii_digit() {
                i += 1;
            }
            runs.push(canonical_ascii_int(&s[start..i]));
        } else {
            i += 1;
        }
    }
    runs
}

fn build_numeric_view(text: &str, markup: &[MarkupToken]) -> NumericView {
    let mut hidden_by_byte = vec![FENCE_NONE; text.len()];
    let mut mark_range = |start_b: usize, end_b: usize, fence: u8| {
        for slot in &mut hidden_by_byte[start_b..end_b] {
            *slot = fence;
        }
    };
    for token in markup {
        let fence = if text.as_bytes()[token.byte_start] == b'<' {
            FENCE_TAG
        } else {
            FENCE_PLAIN
        };
        mark_range(token.byte_start, token.byte_end, fence);
    }
    for m in cus_template_re().find_iter(text) {
        mark_range(m.start(), m.end(), FENCE_PLAIN);
    }
    for m in sap_tag_re().find_iter(text) {
        mark_range(m.start(), m.end(), FENCE_TAG);
    }

    let mut view = String::with_capacity(text.len());
    let mut fence = String::with_capacity(text.len());
    let mut byte_to_orig_scalar = Vec::with_capacity(text.len());
    let mut orig_scalar_to_byte = Vec::with_capacity(text.len() + 1);
    let mut specials: Vec<Vec<String>> = Vec::new();
    let mut folded_buf = String::new();

    let push_pair = |view: &mut String,
                     fence: &mut String,
                     b2o: &mut Vec<usize>,
                     vch: char,
                     fch: char,
                     orig_scalar: usize| {
        let len = vch.len_utf8();
        debug_assert_eq!(len, fch.len_utf8());
        let start_b = view.len();
        view.push(vch);
        fence.push(fch);
        b2o.resize(start_b + len, orig_scalar);
    };

    for (orig_scalar, (byte_idx, ch)) in text.char_indices().enumerate() {
        orig_scalar_to_byte.push(byte_idx);
        let h = hidden_by_byte[byte_idx];
        if h != FENCE_NONE {
            let fch = if h == FENCE_TAG { '\x01' } else { '\x00' };
            push_pair(&mut view, &mut fence, &mut byte_to_orig_scalar, ' ', fch, orig_scalar);
            continue;
        }
        if ch == '，' || is_cn_numeral_char(ch) {
            push_pair(&mut view, &mut fence, &mut byte_to_orig_scalar, ch, ch, orig_scalar);
            continue;
        }
        let cat = structure_category_code(ch);
        if cat == CAT_ND {
            let d = char::from(b'0' + nd_decimal_digit(ch));
            push_pair(&mut view, &mut fence, &mut byte_to_orig_scalar, d, d, orig_scalar);
            continue;
        }
        if ch.is_ascii() {
            push_pair(&mut view, &mut fence, &mut byte_to_orig_scalar, ch, ch, orig_scalar);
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
            push_pair(&mut view, &mut fence, &mut byte_to_orig_scalar, ' ', ' ', orig_scalar);
            continue;
        }
        for piece in folded_buf.chars() {
            push_pair(
                &mut view,
                &mut fence,
                &mut byte_to_orig_scalar,
                piece,
                piece,
                orig_scalar,
            );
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

fn is_build_arith_boundary(c: char) -> bool {
    c.is_ascii_digit()
        || matches!(
            c,
            '.' | '+' | '-' | '\u{2212}' | '\u{2013}' | '\u{00D7}' | '*' | '/' | '=' | '<' | '>'
        )
}

fn is_build_arith_after_boundary(c: char) -> bool {
    is_build_arith_boundary(c) || matches!(c, '%' | '倍' | 'x' | 'X')
}

fn scan_builds(fence: &str) -> Vec<(usize, usize, Option<u8>, Option<u8>)> {
    let bytes = fence.as_bytes();
    let mut out = Vec::new();
    let mut pos = 0usize;
    while pos < bytes.len() {
        let b = bytes[pos];
        // Branch 1: `(?<![A-Za-z0-9])[SsCc](?P<s1>[0-9])(?:[ \t]?[Rr](?P<r1>[0-9]))?(?![A-Za-z0-9])`
        if matches!(b, b'S' | b's' | b'C' | b'c')
            && pos + 1 < bytes.len()
            && bytes[pos + 1].is_ascii_digit()
            && !prev_char(fence, pos).is_some_and(|(_, c)| c.is_ascii_alphanumeric())
        {
            let s1 = bytes[pos + 1] - b'0';
            let after_s = pos + 2;
            // Try greedy optional `[ \t]?[Rr][0-9]` first
            let r_start = if after_s < bytes.len() && matches!(bytes[after_s], b' ' | b'\t') {
                after_s + 1
            } else {
                after_s
            };
            if r_start + 1 < bytes.len()
                && matches!(bytes[r_start], b'R' | b'r')
                && bytes[r_start + 1].is_ascii_digit()
            {
                let end_with_r = r_start + 2;
                if !next_char(fence, end_with_r).is_some_and(|c| c.is_ascii_alphanumeric()) {
                    let r1 = bytes[r_start + 1] - b'0';
                    out.push((pos, end_with_r, Some(s1), Some(r1)));
                    pos = end_with_r;
                    continue;
                }
            }
            // Backtrack optional R group
            if !next_char(fence, after_s).is_some_and(|c| c.is_ascii_alphanumeric()) {
                out.push((pos, after_s, Some(s1), None));
                pos = after_s;
                continue;
            }
        }
        // Branch 2: `(?<![A-Za-z0-9])[Rr](?P<r2>[0-9])(?![A-Za-z0-9])`
        if matches!(b, b'R' | b'r')
            && pos + 1 < bytes.len()
            && bytes[pos + 1].is_ascii_digit()
            && !prev_char(fence, pos).is_some_and(|(_, c)| c.is_ascii_alphanumeric())
            && !next_char(fence, pos + 2).is_some_and(|c| c.is_ascii_alphanumeric())
        {
            let r2 = bytes[pos + 1] - b'0';
            out.push((pos, pos + 2, None, Some(r2)));
            pos += 2;
            continue;
        }
        // Branch 3: `(?<![0-9.+\-−–×*/=<>])(?P<s3>[0-6])\+(?P<r3>[1-5])(?![0-9.+\-−–×*/=<>%倍xX])`
        if (b'0'..=b'6').contains(&b)
            && pos + 2 < bytes.len()
            && bytes[pos + 1] == b'+'
            && (b'1'..=b'5').contains(&bytes[pos + 2])
            && !prev_char(fence, pos).is_some_and(|(_, c)| is_build_arith_boundary(c))
            && !next_char(fence, pos + 3).is_some_and(is_build_arith_after_boundary)
        {
            let s3 = b - b'0';
            let r3 = bytes[pos + 2] - b'0';
            out.push((pos, pos + 3, Some(s3), Some(r3)));
            pos += 3;
            continue;
        }
        // Branch 4: `(?<![0-9.])(?P<s4>[0-6])链(?:(?P<r4>[0-9])精)?(?![接条])`
        if (b'0'..=b'6').contains(&b)
            && fence[pos + 1..].starts_with('链')
            && !prev_char(fence, pos).is_some_and(|(_, c)| c.is_ascii_digit() || c == '.')
        {
            let s4 = b - b'0';
            let after_chain = pos + 1 + '链'.len_utf8();
            // Try greedy optional `[0-9]精` first
            if after_chain < bytes.len()
                && bytes[after_chain].is_ascii_digit()
                && fence[after_chain + 1..].starts_with('精')
            {
                let end_with_r = after_chain + 1 + '精'.len_utf8();
                if !matches!(next_char(fence, end_with_r), Some('接' | '条')) {
                    let r4 = bytes[after_chain] - b'0';
                    out.push((pos, end_with_r, Some(s4), Some(r4)));
                    pos = end_with_r;
                    continue;
                }
            }
            // Backtrack optional `[0-9]精`
            if !matches!(next_char(fence, after_chain), Some('接' | '条')) {
                out.push((pos, after_chain, Some(s4), None));
                pos = after_chain;
                continue;
            }
        }
        let ch = fence[pos..].chars().next().unwrap();
        pos += ch.len_utf8();
    }
    out
}

/// Exact linear scanner for `_DIGIT_NUMBER_RE = (?:[0-9]{1,3}(?:,[0-9]{3})+(?![0-9])|[0-9]+)(?:\.[0-9]+)*`.
fn scan_digit_numbers(view: &str) -> Vec<(usize, usize)> {
    let bytes = view.as_bytes();
    let mut out = Vec::new();
    let mut pos = 0usize;
    while pos < bytes.len() {
        if !bytes[pos].is_ascii_digit() {
            pos += 1;
            continue;
        }
        let mut d0_end = pos + 1;
        while d0_end < bytes.len() && bytes[d0_end].is_ascii_digit() {
            d0_end += 1;
        }
        let d0_len = d0_end - pos;
        let mut int_end = d0_end;
        if (1..=3).contains(&d0_len) {
            let mut cur = d0_end;
            let mut best_grouped: Option<usize> = None;
            while cur + 4 <= bytes.len()
                && bytes[cur] == b','
                && bytes[cur + 1].is_ascii_digit()
                && bytes[cur + 2].is_ascii_digit()
                && bytes[cur + 3].is_ascii_digit()
            {
                let after = cur + 4;
                if after < bytes.len() && bytes[after].is_ascii_digit() {
                    break;
                }
                best_grouped = Some(after);
                cur = after;
            }
            if let Some(g) = best_grouped {
                int_end = g;
            }
        }
        let mut end = int_end;
        while end + 1 < bytes.len() && bytes[end] == b'.' && bytes[end + 1].is_ascii_digit() {
            end += 2;
            while end < bytes.len() && bytes[end].is_ascii_digit() {
                end += 1;
            }
        }
        out.push((pos, end));
        pos = end;
    }
    out
}

fn match_cn_multiplier_after(view: &str, pos: usize) -> Option<usize> {
    let bytes = view.as_bytes();
    let mut cur = pos;
    while cur < bytes.len() && matches!(bytes[cur], b' ' | b'\t') {
        cur += 1;
    }
    let ch = next_char(view, cur)?;
    cn_multiplier_shift(ch)
}

fn match_en_scale_after(view: &str, pos: usize) -> Option<usize> {
    let bytes = view.as_bytes();
    let mut cur = pos;
    while cur < bytes.len() && matches!(bytes[cur], b' ' | b'\t') {
        cur += 1;
    }
    let rest = &view[cur..];
    for &(word, shift) in &[("thousand", 3usize), ("million", 6usize), ("billion", 9usize)] {
        if let Some(matched_len) = match_ascii_ci_prefix(rest, word) {
            let after = cur + matched_len;
            if !next_char(view, after).is_some_and(is_py_word_char) {
                return Some(shift);
            }
        }
    }
    None
}

fn is_list_label(view: &str, start: usize, end: usize, token: &str) -> bool {
    if token.len() > 3 || !token.bytes().all(|b| b.is_ascii_digit()) {
        return false;
    }
    let line_start = match view[..start].rfind('\n') {
        Some(nl) => nl + 1,
        None => 0,
    };
    let prefix = view[line_start..start].trim_matches(|c| matches!(c, ' ' | '\t' | '\u{3000}'));
    if !matches!(prefix, "" | "(" | "[" | "【") {
        return false;
    }
    let Some(closer) = next_char(view, end) else {
        return false;
    };
    if !matches!(closer, '.' | ')' | ']' | '、' | '】') {
        return false;
    }
    let after_closer = &view[end + closer.len_utf8()..];
    let trimmed = after_closer.trim_start_matches(|c| matches!(c, ' ' | '\t' | '\u{3000}'));
    !trimmed.chars().next().is_some_and(is_py_isdigit)
}

#[derive(Clone, Copy)]
enum UnitKind {
    Percent,
    Multiplier,
    Times,
    Second,
    Minute,
    Hour,
    Meter,
    MeterOrMinute,
}

fn match_unit_attached(fence: &str, pos: usize) -> Option<(UnitKind, usize)> {
    let rest = &fence[pos..];
    if rest.is_empty() {
        return None;
    }
    if rest.starts_with('%') {
        return Some((UnitKind::Percent, pos + 1));
    }
    if rest.starts_with("个百分点") {
        return Some((UnitKind::Percent, pos + "个百分点".len()));
    }
    if rest.starts_with("百分点") {
        return Some((UnitKind::Percent, pos + "百分点".len()));
    }
    if rest.starts_with('倍') {
        return Some((UnitKind::Multiplier, pos + '倍'.len_utf8()));
    }
    let first = rest.chars().next().unwrap();
    let after_first = pos + first.len_utf8();
    if matches!(first, 'x' | 'X' | '×') {
        if !next_char(fence, after_first).is_some_and(|c| c.is_ascii_alphanumeric()) {
            return Some((UnitKind::Multiplier, after_first));
        }
        return None;
    }
    if first == '秒' {
        return Some((UnitKind::Second, after_first));
    }
    if first == 's' {
        if !next_char(fence, after_first).is_some_and(|c| c.is_ascii_alphanumeric()) {
            return Some((UnitKind::Second, after_first));
        }
        return None;
    }
    if rest.starts_with("分钟") {
        return Some((UnitKind::Minute, pos + "分钟".len()));
    }
    if rest.starts_with("小时") {
        return Some((UnitKind::Hour, pos + "小时".len()));
    }
    if first == 'h' {
        if !next_char(fence, after_first).is_some_and(|c| c.is_ascii_alphanumeric()) {
            return Some((UnitKind::Hour, after_first));
        }
        return None;
    }
    if first == '米' {
        return Some((UnitKind::Meter, after_first));
    }
    if first == 'm' {
        if !next_char(fence, after_first).is_some_and(|c| c.is_ascii_alphanumeric()) {
            return Some((UnitKind::MeterOrMinute, after_first));
        }
        return None;
    }
    None
}

fn match_unit_word(fence: &str, pos: usize) -> Option<(UnitKind, usize)> {
    let bytes = fence.as_bytes();
    let mut cur = pos;
    while cur < bytes.len() && matches!(bytes[cur], b' ' | b'\t') {
        cur += 1;
    }
    let rest = &fence[cur..];
    if rest.is_empty() {
        return None;
    }
    const CANDIDATES: &[(&str, UnitKind)] = &[
        ("%", UnitKind::Percent),
        ("percentage points", UnitKind::Percent),
        ("percentage point", UnitKind::Percent),
        ("percent", UnitKind::Percent),
        ("per cent", UnitKind::Percent),
        ("pct", UnitKind::Percent),
        ("times", UnitKind::Times),
        ("-fold", UnitKind::Multiplier),
        ("fold", UnitKind::Multiplier),
        ("secs", UnitKind::Second),
        ("sec", UnitKind::Second),
        ("seconds", UnitKind::Second),
        ("second", UnitKind::Second),
        ("mins", UnitKind::Minute),
        ("min", UnitKind::Minute),
        ("minutes", UnitKind::Minute),
        ("minute", UnitKind::Minute),
        ("hrs", UnitKind::Hour),
        ("hr", UnitKind::Hour),
        ("hours", UnitKind::Hour),
        ("hour", UnitKind::Hour),
        ("meters", UnitKind::Meter),
        ("meter", UnitKind::Meter),
        ("metres", UnitKind::Meter),
        ("metre", UnitKind::Meter),
    ];
    for &(word, kind) in CANDIDATES {
        if let Some(mlen) = match_ascii_ci_prefix(rest, word) {
            let end = cur + mlen;
            if !next_char(fence, end).is_some_and(is_py_ci_ascii_alpha) {
                return Some((kind, end));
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
        return if is_stat_abbrev(ascii_word_before(fence, at)) {
            sign
        } else {
            SIGN_NONE
        };
    }
    if is_facet_space(before) {
        let mut prev_pos = before_pos;
        while let Some((p, c)) = prev_char(fence, prev_pos) {
            if is_facet_space(c) {
                prev_pos = p;
            } else {
                if is_py_isdigit(c) || is_range_before_dash(c) {
                    return SIGN_NONE;
                }
                break;
            }
        }
    }
    sign
}

fn polarity_before(fence: &str, head: usize) -> (u8, usize) {
    let mut near = head;
    while let Some((p, c)) = prev_char(fence, near) {
        if is_facet_space(c) {
            near = p;
        } else {
            break;
        }
    }
    let mut far = near;
    while let Some((p, c)) = prev_char(fence, far) {
        if is_facet_space_or_tag(c) {
            far = p;
        } else {
            break;
        }
    }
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
    let has_non_ascii_i = window
        .chars()
        .any(|c| matches!(c, '\u{0130}' | '\u{0131}'));

    let mut best: Option<(usize, u8, usize)> = None; // (char_len, polarity, abs_start)
    let mut consider = |pat_idx: usize, abs_start: usize| {
        let meta = matcher.meta[pat_idx];
        if meta.starts_ascii_alpha
            && prev_char(fence, abs_start).is_some_and(|(_, c)| is_py_ci_ascii_alpha(c))
        {
            return;
        }
        if meta.is_gt && matches!(prev_char(fence, abs_start), Some((_, '-' | '='))) {
            return;
        }
        if best.is_none_or(|(best_len, _, _)| meta.char_len > best_len) {
            best = Some((meta.char_len, meta.polarity, abs_start));
        }
    };

    if !has_non_ascii_i {
        for m in matcher.ac.find_overlapping_iter(window) {
            if m.end() == window.len() {
                consider(m.pattern().as_usize(), win_start + m.start());
            }
        }
    } else {
        let mut norm = String::with_capacity(window.len());
        let mut norm_to_orig: Vec<usize> = Vec::with_capacity(window.len() + 1);
        for (rel, ch) in window.char_indices() {
            let mapped = if matches!(ch, '\u{0130}' | '\u{0131}') {
                'i'
            } else {
                ch
            };
            let start_n = norm.len();
            norm.push(mapped);
            norm_to_orig.resize(start_n + mapped.len_utf8(), win_start + rel);
        }
        norm_to_orig.push(far);
        for m in matcher.ac.find_overlapping_iter(&norm) {
            if m.end() == norm.len() {
                consider(m.pattern().as_usize(), norm_to_orig[m.start()]);
            }
        }
    }

    match best {
        Some((_, pol, abs_start)) => (pol, if far == near { abs_start } else { head }),
        None => (POLARITY_NONE, head),
    }
}

fn past_tags(fence: &str, mut pos: usize) -> usize {
    let bytes = fence.as_bytes();
    while pos < bytes.len() && bytes[pos] == b'\x01' {
        pos += 1;
    }
    pos
}

fn match_cn_polarity_after_at(fence: &str, pos: usize) -> Option<(u8, usize)> {
    // `[及或]?以[上下内]`
    let mut cur = pos;
    if let Some(c) = next_char(fence, cur) {
        if matches!(c, '及' | '或') {
            cur += c.len_utf8();
        }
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
    // `(?:or|and)[ \t]+(?:more|above|higher|greater|over|up|less|below|lower|fewer|under)(?![A-Za-z])(?![ \t\x01]*[+\-−–]?[0-9])`
    let rest = &fence[pos..];
    let conj_len = match_ascii_ci_prefix(rest, "or")
        .or_else(|| match_ascii_ci_prefix(rest, "and"))?;
    let mut cur = pos + conj_len;
    let bytes = fence.as_bytes();
    let ws_start = cur;
    while cur < bytes.len() && matches!(bytes[cur], b' ' | b'\t') {
        cur += 1;
    }
    if cur == ws_start {
        return None;
    }
    let after_ws = &fence[cur..];
    const WORDS: &[(&str, u8)] = &[
        ("more", POLARITY_GREATER),
        ("above", POLARITY_GREATER),
        ("higher", POLARITY_GREATER),
        ("greater", POLARITY_GREATER),
        ("over", POLARITY_GREATER),
        ("up", POLARITY_GREATER),
        ("less", POLARITY_LESS),
        ("below", POLARITY_LESS),
        ("lower", POLARITY_LESS),
        ("fewer", POLARITY_LESS),
        ("under", POLARITY_LESS),
    ];
    for &(word, pol) in WORDS {
        if let Some(wlen) = match_ascii_ci_prefix(after_ws, word) {
            let end = cur + wlen;
            if next_char(fence, end).is_some_and(is_py_ci_ascii_alpha) {
                continue;
            }
            // Negative lookahead `(?![ \t\x01]*[+\-−–]?[0-9])`
            let mut look = end;
            while look < bytes.len() && matches!(bytes[look], b' ' | b'\t' | b'\x01') {
                look += 1;
            }
            if let Some(c) = next_char(fence, look) {
                if matches!(c, '+' | '-' | '\u{2212}' | '\u{2013}') {
                    look += c.len_utf8();
                }
            }
            if look < bytes.len() && bytes[look].is_ascii_digit() {
                return None;
            }
            return Some((pol, end));
        }
    }
    None
}

fn match_polarity_after(fence: &str, pos: usize) -> Option<(u8, usize)> {
    let bytes = fence.as_bytes();
    // Branch 1 (CN): `[ \t]*(?:[\u3400-\u9fff][ \t]*)?(?P<cn>[及或]?以[上下内])`
    let mut p0 = pos;
    while p0 < bytes.len() && matches!(bytes[p0], b' ' | b'\t') {
        p0 += 1;
    }
    if let Some(c) = next_char(fence, p0) {
        if ('\u{3400}'..='\u{9FFF}').contains(&c) {
            let mut p1 = p0 + c.len_utf8();
            while p1 < bytes.len() && matches!(bytes[p1], b' ' | b'\t') {
                p1 += 1;
            }
            if let Some(hit) = match_cn_polarity_after_at(fence, p1) {
                return Some(hit);
            }
        }
    }
    if let Some(hit) = match_cn_polarity_after_at(fence, p0) {
        return Some(hit);
    }

    // Branch 2 (EN): `[ \t]+(?:[A-Za-z]{1,16}[ \t]+)?(?P<en>...)`
    if p0 == pos {
        return None;
    }
    // Try greedy optional `[A-Za-z]{1,16}[ \t]+` first (case-insensitive)
    let mut word_end = p0;
    let mut word_len = 0usize;
    while word_len < 16 {
        let Some(c) = next_char(fence, word_end) else {
            break;
        };
        if is_py_ci_ascii_alpha(c) {
            word_end += c.len_utf8();
            word_len += 1;
        } else {
            break;
        }
    }
    if word_len >= 1 {
        let mut p1 = word_end;
        while p1 < bytes.len() && matches!(bytes[p1], b' ' | b'\t') {
            p1 += 1;
        }
        if p1 > word_end {
            if let Some(hit) = match_en_polarity_after_at(fence, p1) {
                return Some(hit);
            }
        }
    }
    // Backtrack optional word
    match_en_polarity_after_at(fence, p0)
}

fn read_facets(fence: &str, start: usize, end: usize) -> (Facets, usize, usize) {
    let mut measure = MEASURE_PLAIN;
    let mut units = 0u8;
    let mut sign = SIGN_NONE;
    let mut head = start;

    if let Some((before_pos, before)) = prev_char(fence, start) {
        if matches!(before, '+' | '-' | '\u{2212}' | '\u{2013}') {
            sign = explicit_sign(fence, before_pos);
            if sign != SIGN_NONE {
                head = before_pos;
            }
        } else if matches!(before, 'x' | 'X' | '×')
            && !prev_char(fence, before_pos).is_some_and(|(_, c)| c.is_ascii_alphanumeric())
        {
            measure = MEASURE_COUNT_OR_MULTIPLIER;
            head = before_pos;
        } else if fence[..start].ends_with("百分之") {
            measure = MEASURE_PERCENT;
            head = start - "百分之".len();
        }
    }

    let (mut polarity, new_head) = polarity_before(fence, head);
    head = new_head;

    let mut tail = end;
    let mut reach = past_tags(fence, end);
    let mut contiguous = reach == end;

    if let Some((kind, unit_end)) =
        match_unit_attached(fence, reach).or_else(|| match_unit_word(fence, reach))
    {
        match kind {
            UnitKind::Percent => {
                measure = if measure == MEASURE_PLAIN {
                    MEASURE_PERCENT
                } else {
                    let inter = measure & MEASURE_PERCENT;
                    if inter != 0 { inter } else { MEASURE_PERCENT }
                };
            }
            UnitKind::Multiplier => {
                measure = if measure == MEASURE_PLAIN {
                    MEASURE_MULTIPLIER
                } else {
                    let inter = measure & MEASURE_MULTIPLIER;
                    if inter != 0 { inter } else { MEASURE_MULTIPLIER }
                };
            }
            UnitKind::Times => {
                measure = if measure == MEASURE_PLAIN {
                    MEASURE_COUNT_OR_MULTIPLIER
                } else {
                    let inter = measure & MEASURE_COUNT_OR_MULTIPLIER;
                    if inter != 0 {
                        inter
                    } else {
                        MEASURE_COUNT_OR_MULTIPLIER
                    }
                };
            }
            UnitKind::Second => units = UNIT_SECOND,
            UnitKind::Minute => units = UNIT_MINUTE,
            UnitKind::Hour => units = UNIT_HOUR,
            UnitKind::Meter => units = UNIT_METER,
            UnitKind::MeterOrMinute => units = UNIT_METER_OR_MINUTE,
        }
        reach = unit_end;
        if contiguous {
            tail = reach;
        }
    }

    let following = past_tags(fence, reach);
    contiguous = contiguous && following == reach;
    if let Some((after_pol, after_end)) = match_polarity_after(fence, following) {
        if polarity == POLARITY_NONE {
            polarity = after_pol;
        }
        if contiguous {
            tail = after_end;
        }
    }

    (
        Facets {
            measure,
            units,
            sign,
            polarity,
        },
        head,
        tail,
    )
}

fn number_tokens(
    text: &str,
    markup: &[MarkupToken],
) -> (Vec<NumberToken>, Vec<BuildToken>, Vec<Vec<String>>) {
    let mut nv = build_numeric_view(text, markup);
    let mut builds = Vec::new();
    let mut in_build = vec![false; nv.view.len()];
    for (start_b, end_b, s, r) in scan_builds(&nv.fence) {
        builds.push(BuildToken {
            span: nv.orig_span(text, start_b, end_b),
            s,
            r,
        });
        for flag in &mut in_build[start_b..end_b] {
            *flag = true;
        }
    }

    let mut excuses = std::mem::take(&mut nv.specials);
    let mut read: Vec<(usize, usize, Facets, String, Vec<String>, String)> = Vec::new();
    let view_bytes = nv.view.as_bytes();

    for (start, end) in scan_digit_numbers(&nv.view) {
        if in_build[start] {
            continue;
        }
        let token = &nv.view[start..end];
        let (canonical, single_plain) = digit_values(token);
        let mut values = vec![canonical.clone()];
        if let Some(ref plain) = single_plain {
            if let Some(shift) = match_cn_multiplier_after(&nv.view, end) {
                values.push(canonical_decimal_shifted(plain, shift));
            }
            if let Some(shift) = match_en_scale_after(&nv.view, end) {
                values.push(canonical_decimal_shifted(plain, shift));
            }
        }
        values.sort();
        values.dedup();

        let label = is_list_label(&nv.view, start, end, token);
        let clock_zero = start > 0
            && view_bytes[start - 1] == b':'
            && token.bytes().all(|b| b == b'0');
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
                let standalone_x = matches!(p1, 'x' | 'X')
                    && !prev_char(&nv.fence, p1_pos)
                        .is_some_and(|(_, c)| c.is_ascii_alphanumeric());
                !standalone_x
            }
            _ => false,
        };
        let glued_hyphen = !hyphen_word.is_empty()
            && hyphen_word.as_bytes()[0].is_ascii_uppercase()
            && !is_stat_abbrev(hyphen_word);
        let letter_glued =
            (glued_direct || glued_hyphen) && match_unit_attached(&nv.fence, end).is_none();

        if label || clock_zero || letter_glued {
            excuses.push(values);
            continue;
        }
        let (facets, head, tail) = read_facets(&nv.fence, start, end);
        read.push((head, tail, facets, canonical, values, token.to_string()));
    }

    let join_re = range_join_re();
    for idx in (0..read.len().saturating_sub(1)).rev() {
        let following_measure = read[idx + 1].2.measure;
        let following_head = read[idx + 1].0;
        let tail = read[idx].1;
        if read[idx].2.measure == MEASURE_PLAIN
            && (following_measure == MEASURE_PERCENT || following_measure == MEASURE_MULTIPLIER)
            && tail <= following_head
            && join_re.is_match(&nv.fence[tail..following_head])
        {
            read[idx].2.measure = following_measure;
        }
    }

    let reportable: Vec<NumberToken> = read
        .into_iter()
        .map(|(head, tail, facets, canonical, values, folded)| NumberToken {
            span: nv.orig_span(text, head, tail),
            values,
            key: canonical,
            folded,
            facets,
        })
        .collect();

    for m in cn_numeral_re().find_iter(&nv.view) {
        if let Some(val) = chinese_numeral_value(m.as_str()) {
            excuses.push(vec![val]);
        }
    }
    for val in english_number_runs(&nv.view) {
        excuses.push(vec![val]);
    }
    // Scan maximal `[A-Za-z0-9]+` runs for standalone uppercase ASCII Roman numerals (1–39)
    let mut rpos = 0usize;
    while rpos < view_bytes.len() {
        if view_bytes[rpos].is_ascii_alphanumeric() {
            let rstart = rpos;
            rpos += 1;
            while rpos < view_bytes.len() && view_bytes[rpos].is_ascii_alphanumeric() {
                rpos += 1;
            }
            let run = &nv.view[rstart..rpos];
            if let Some(roman_val) = parse_ascii_roman_1_to_39(run) {
                if run == "I" && pronoun_i_after(&nv.view, rpos) {
                    continue;
                }
                excuses.push(vec![roman_val.to_string()]);
            }
        } else {
            rpos += 1;
        }
    }

    excuses.retain(|vals| !vals.is_empty());
    (reportable, builds, excuses)
}

// ---------------------------------------------------------------------------
// Matching, max-flow over facet classes, build pairing, and excuses
// ---------------------------------------------------------------------------

struct Pool<'a> {
    used: Vec<bool>,
    positions: HashMap<&'a str, Vec<(Option<Facets>, VecDeque<usize>)>>,
}

impl<'a> Pool<'a> {
    fn new(entries: &'a [Vec<String>], used: &[bool], facets: Option<&[Facets]>) -> Self {
        let mut positions: HashMap<&'a str, Vec<(Option<Facets>, VecDeque<usize>)>> =
            HashMap::new();
        for (position, values) in entries.iter().enumerate() {
            if used[position] {
                continue;
            }
            let written = facets.map(|f| f[position]);
            for value in values {
                let groups = positions.entry(value.as_str()).or_default();
                if let Some((_, queue)) = groups.iter_mut().find(|(f, _)| *f == written) {
                    queue.push_back(position);
                } else {
                    let mut q = VecDeque::new();
                    q.push_back(position);
                    groups.push((written, q));
                }
            }
        }
        Self {
            used: used.to_vec(),
            positions,
        }
    }

    fn take(&mut self, value: &str, facets: Option<Facets>, held: &[usize]) -> Option<usize> {
        let groups = self.positions.get_mut(value)?;
        let mut best: Option<usize> = None;
        for (written, queue) in groups.iter_mut() {
            if let (Some(w), Some(f)) = (*written, facets) {
                if !facets_compatible(w, f) {
                    continue;
                }
            }
            while let Some(&front) = queue.front() {
                if self.used[front] {
                    queue.pop_front();
                } else {
                    break;
                }
            }
            for &position in queue.iter() {
                if !self.used[position] && !held.contains(&position) {
                    if best.is_none_or(|b| position < b) {
                        best = Some(position);
                    }
                    break;
                }
            }
        }
        best
    }
}

fn claim_parts(pool: &mut Pool<'_>, s: Option<u8>, r: Option<u8>) -> Option<Vec<usize>> {
    let mut held = Vec::with_capacity(2);
    for part in [s, r].into_iter().flatten() {
        let part_buf = [b'0' + part];
        let part_str = std::str::from_utf8(&part_buf).unwrap();
        let m = pool.take(part_str, None, &held)?;
        held.push(m);
    }
    Some(held)
}

fn class_flow(supply_in: &[usize], demand_in: &[usize], edges: &[Vec<bool>]) -> Vec<Vec<usize>> {
    let mut supply = supply_in.to_vec();
    let mut demand = demand_in.to_vec();
    let lefts = supply.len();
    let rights = demand.len();
    let mut flow = vec![vec![0usize; rights]; lefts];

    loop {
        let mut from_right: Vec<Option<usize>> = vec![None; rights];
        // `Some(usize::MAX)` marks the source sentinel (`-1` in Python).
        let mut from_left: Vec<Option<usize>> = vec![None; lefts];
        let mut queue = VecDeque::new();
        for index in 0..lefts {
            if supply[index] > 0 {
                from_left[index] = Some(usize::MAX);
                queue.push_back(index);
            }
        }
        let mut end: Option<usize> = None;
        while let Some(index) = queue.pop_front() {
            if end.is_some() {
                break;
            }
            for other in 0..rights {
                if !edges[index][other] || from_right[other].is_some() {
                    continue;
                }
                from_right[other] = Some(index);
                if demand[other] > 0 {
                    end = Some(other);
                    break;
                }
                for back in 0..lefts {
                    if from_left[back].is_none() && flow[back][other] > 0 {
                        from_left[back] = Some(other);
                        queue.push_back(back);
                    }
                }
            }
        }
        let Some(end_idx) = end else {
            return flow;
        };
        let mut forward: Vec<(usize, usize)> = Vec::new();
        let mut backward: Vec<(usize, usize)> = Vec::new();
        let mut other = end_idx;
        let start;
        loop {
            let sender = from_right[other].expect("sender set in BFS");
            forward.push((sender, other));
            let previous = from_left[sender].expect("previous set in BFS");
            if previous == usize::MAX {
                start = sender;
                break;
            }
            backward.push((sender, previous));
            other = previous;
        }
        let mut amount = supply[start].min(demand[end_idx]);
        for &(i, j) in &backward {
            amount = amount.min(flow[i][j]);
        }
        for &(i, j) in &forward {
            flow[i][j] += amount;
        }
        for &(i, j) in &backward {
            flow[i][j] -= amount;
        }
        supply[start] -= amount;
        demand[end_idx] -= amount;
    }
}

fn push_facet_class(classes: &mut Vec<(Facets, Vec<usize>)>, facets: Facets, position: usize) {
    if let Some((_, positions)) = classes.iter_mut().find(|(f, _)| *f == facets) {
        positions.push(position);
    } else {
        classes.push((facets, vec![position]));
    }
}

fn pair_same_values(
    left: &[NumberToken],
    right: &[NumberToken],
    left_used: &mut [bool],
    right_used: &mut [bool],
) {
    type SideClasses = (Vec<(Facets, Vec<usize>)>, Vec<(Facets, Vec<usize>)>);
    let mut groups: HashMap<&str, SideClasses> = HashMap::new();
    for (position, token) in left.iter().enumerate() {
        let entry = groups.entry(token.key.as_str()).or_default();
        push_facet_class(&mut entry.0, token.facets, position);
    }
    for (position, token) in right.iter().enumerate() {
        let entry = groups.entry(token.key.as_str()).or_default();
        push_facet_class(&mut entry.1, token.facets, position);
    }
    for (mut left_items, mut right_items) in groups.into_values() {
        if left_items.is_empty() || right_items.is_empty() {
            continue;
        }
        if left_items.len() > MAX_WAYS || right_items.len() > MAX_WAYS {
            let mut l_all: Vec<usize> = left_items.into_iter().flat_map(|(_, ps)| ps).collect();
            let mut r_all: Vec<usize> = right_items.into_iter().flat_map(|(_, ps)| ps).collect();
            l_all.sort_unstable();
            r_all.sort_unstable();
            left_items = vec![(PLAIN_FACETS, l_all)];
            right_items = vec![(PLAIN_FACETS, r_all)];
        }
        if left_items.len() == 1 && right_items.len() == 1 {
            let (written, lefts) = &left_items[0];
            let (other, rights) = &right_items[0];
            if facets_compatible(*written, *other) {
                for (&pos, &m) in lefts.iter().zip(rights.iter()) {
                    left_used[pos] = true;
                    right_used[m] = true;
                }
            }
            continue;
        }
        let supply: Vec<usize> = left_items.iter().map(|(_, ps)| ps.len()).collect();
        let demand: Vec<usize> = right_items.iter().map(|(_, ps)| ps.len()).collect();
        let edges: Vec<Vec<bool>> = left_items
            .iter()
            .map(|(w, _)| {
                right_items
                    .iter()
                    .map(|(o, _)| facets_compatible(*w, *o))
                    .collect()
            })
            .collect();
        let flow = class_flow(&supply, &demand, &edges);
        let mut left_next = vec![0usize; left_items.len()];
        let mut right_next = vec![0usize; right_items.len()];
        for (i, row) in flow.iter().enumerate() {
            for (j, &units) in row.iter().enumerate() {
                for _ in 0..units {
                    left_used[left_items[i].1[left_next[i]]] = true;
                    right_used[right_items[j].1[right_next[j]]] = true;
                    left_next[i] += 1;
                    right_next[j] += 1;
                }
            }
        }
    }
}

fn pair_comma_grouped(
    grouped: &[NumberToken],
    other: &[NumberToken],
    grouped_used: &mut [bool],
    other_used: &mut [bool],
) {
    let other_values: Vec<Vec<String>> = other.iter().map(|t| t.values.clone()).collect();
    let other_facets: Vec<Facets> = other.iter().map(|t| t.facets).collect();
    let mut pool = Pool::new(&other_values, other_used, Some(&other_facets));
    for (position, token) in grouped.iter().enumerate() {
        if grouped_used[position] || !token.folded.as_bytes().contains(&b',') {
            continue;
        }
        let mut held = Vec::new();
        let mut ok = true;
        for part in token.folded.split(',') {
            let (canon, _) = digit_values(part);
            match pool.take(&canon, Some(token.facets), &held) {
                Some(m) => held.push(m),
                None => {
                    ok = false;
                    break;
                }
            }
        }
        if ok {
            grouped_used[position] = true;
            for m in held {
                other_used[m] = true;
                pool.used[m] = true;
            }
        }
    }
}

fn pair_tokens(left: &[NumberToken], right: &[NumberToken]) -> (Vec<bool>, Vec<bool>) {
    let mut left_used = vec![false; left.len()];
    let mut right_used = vec![false; right.len()];
    pair_same_values(left, right, &mut left_used, &mut right_used);

    let right_values: Vec<Vec<String>> = right.iter().map(|t| t.values.clone()).collect();
    let right_facets: Vec<Facets> = right.iter().map(|t| t.facets).collect();
    let mut pool = Pool::new(&right_values, &right_used, Some(&right_facets));
    for (position, token) in left.iter().enumerate() {
        if left_used[position] {
            continue;
        }
        for value in &token.values {
            if let Some(m) = pool.take(value, Some(token.facets), &[]) {
                right_used[m] = true;
                pool.used[m] = true;
                left_used[position] = true;
                break;
            }
        }
    }

    pair_comma_grouped(left, right, &mut left_used, &mut right_used);
    pair_comma_grouped(right, left, &mut right_used, &mut left_used);
    (left_used, right_used)
}

fn pair_builds(left: &[BuildToken], right: &[BuildToken]) -> (Vec<bool>, Vec<bool>) {
    let mut left_used = vec![false; left.len()];
    let mut right_used = vec![false; right.len()];
    let mut by_key: HashMap<(Option<u8>, Option<u8>), VecDeque<usize>> = HashMap::new();
    for (position, build) in right.iter().enumerate() {
        by_key
            .entry((build.s, build.r))
            .or_default()
            .push_back(position);
    }
    for (position, build) in left.iter().enumerate() {
        if let Some(queue) = by_key.get_mut(&(build.s, build.r)) {
            if let Some(m) = queue.pop_front() {
                right_used[m] = true;
                left_used[position] = true;
            }
        }
    }
    (left_used, right_used)
}

fn builds_spelled_out(
    builds: &[BuildToken],
    built: &mut [bool],
    numbers: &[NumberToken],
    used: &mut [bool],
) {
    if built.iter().all(|&b| b) {
        return;
    }
    let entries: Vec<Vec<String>> = numbers
        .iter()
        .map(|t| {
            if (t.facets.measure & MEASURE_PLAIN) != 0 {
                t.values.clone()
            } else {
                Vec::new()
            }
        })
        .collect();
    let mut pool = Pool::new(&entries, used, None);
    for (position, build) in builds.iter().enumerate() {
        if built[position] {
            continue;
        }
        if let Some(held) = claim_parts(&mut pool, build.s, build.r) {
            built[position] = true;
            for m in held {
                used[m] = true;
                pool.used[m] = true;
            }
        }
    }
}

fn apply_excuses(
    tokens: &[NumberToken],
    used: &mut [bool],
    builds: &[BuildToken],
    built: &mut [bool],
    excuses: &[Vec<String>],
) {
    let empty_used = vec![false; excuses.len()];
    let mut pool = Pool::new(excuses, &empty_used, None);
    for (position, token) in tokens.iter().enumerate() {
        if used[position] {
            continue;
        }
        for value in &token.values {
            if let Some(m) = pool.take(value, None, &[]) {
                pool.used[m] = true;
                used[position] = true;
                break;
            }
        }
    }
    for (position, build) in builds.iter().enumerate() {
        if built[position] {
            continue;
        }
        if let Some(held) = claim_parts(&mut pool, build.s, build.r) {
            built[position] = true;
            for m in held {
                pool.used[m] = true;
            }
        }
    }
}

fn number_findings(
    source: &str,
    target: &str,
    source_markup: &[MarkupToken],
    target_markup: &[MarkupToken],
) -> Vec<StructureFinding> {
    let (source_numbers, source_builds, source_excuses) = number_tokens(source, source_markup);
    let (target_numbers, target_builds, target_excuses) = number_tokens(target, target_markup);
    let (mut source_used, mut target_used) = pair_tokens(&source_numbers, &target_numbers);
    let (mut source_built, mut target_built) = pair_builds(&source_builds, &target_builds);
    builds_spelled_out(
        &source_builds,
        &mut source_built,
        &target_numbers,
        &mut target_used,
    );
    builds_spelled_out(
        &target_builds,
        &mut target_built,
        &source_numbers,
        &mut source_used,
    );
    apply_excuses(
        &source_numbers,
        &mut source_used,
        &source_builds,
        &mut source_built,
        &target_excuses,
    );
    apply_excuses(
        &target_numbers,
        &mut target_used,
        &target_builds,
        &mut target_built,
        &source_excuses,
    );

    let mut findings = Vec::new();
    for (token, &u) in source_numbers.iter().zip(source_used.iter()) {
        if !u {
            findings.push(StructureFinding {
                rule_id: "number_missing",
                source_span: Some(token.span.clone()),
                target_span: None,
            });
        }
    }
    for (build, &u) in source_builds.iter().zip(source_built.iter()) {
        if !u {
            findings.push(StructureFinding {
                rule_id: "number_missing",
                source_span: Some(build.span.clone()),
                target_span: None,
            });
        }
    }
    for (token, &u) in target_numbers.iter().zip(target_used.iter()) {
        if !u {
            findings.push(StructureFinding {
                rule_id: "number_unexpected",
                source_span: None,
                target_span: Some(token.span.clone()),
            });
        }
    }
    for (build, &u) in target_builds.iter().zip(target_built.iter()) {
        if !u {
            findings.push(StructureFinding {
                rule_id: "number_unexpected",
                source_span: None,
                target_span: Some(build.span.clone()),
            });
        }
    }
    findings
}

#[inline]
fn rule_order(rule_id: &str) -> usize {
    match rule_id {
        "empty_target" => 0,
        "paragraph_count_mismatch" => 1,
        "line_count_mismatch" => 2,
        "placeholder_missing" => 3,
        "placeholder_unexpected" => 4,
        "tag_unbalanced" => 5,
        "number_missing" => 6,
        "number_unexpected" => 7,
        _ => usize::MAX,
    }
}

// ---------------------------------------------------------------------------
// Public Entrypoints
// ---------------------------------------------------------------------------

/// Layer 1 deterministic checks for one paired segment (`structure-check-v1`).
pub fn check_segment_structure(source: &str, target: &str) -> SegmentStructureReport {
    let layout = compute_layout(source, target);
    if is_blank(source) {
        return SegmentStructureReport {
            findings: Vec::new(),
            layout,
        };
    }
    if is_blank(target) {
        return SegmentStructureReport {
            findings: vec![StructureFinding {
                rule_id: "empty_target",
                source_span: None,
                target_span: None,
            }],
            layout,
        };
    }
    let mut findings = Vec::new();
    if layout.source_paragraphs != layout.target_paragraphs {
        findings.push(StructureFinding {
            rule_id: "paragraph_count_mismatch",
            source_span: None,
            target_span: None,
        });
    } else if layout.source_lines != layout.target_lines {
        findings.push(StructureFinding {
            rule_id: "line_count_mismatch",
            source_span: None,
            target_span: None,
        });
    }
    let source_markup = markup_tokens(source);
    let target_markup = markup_tokens(target);
    findings.extend(markup_findings(&source_markup, &target_markup));
    findings.extend(number_findings(
        source,
        target,
        &source_markup,
        &target_markup,
    ));
    findings.sort_by_key(|f| {
        let span_key: isize = match f.source_span.as_ref().or(f.target_span.as_ref()) {
            Some(span) => span.start as isize,
            None => -1,
        };
        (rule_order(f.rule_id), span_key)
    });
    SegmentStructureReport { findings, layout }
}

/// Batch Layer 1 deterministic checks for multiple `(source, target)` segments.
pub fn check_segments_batch(segments: &[(&str, &str)]) -> Vec<SegmentStructureReport> {
    segments
        .iter()
        .map(|&(source, target)| check_segment_structure(source, target))
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn finding_pairs(source: &str, target: &str) -> Vec<(&'static str, Option<String>)> {
        let report = check_segment_structure(source, target);
        report
            .findings
            .into_iter()
            .map(|f| {
                let text = f
                    .source_span
                    .or(f.target_span)
                    .map(|span| span.text);
                (f.rule_id, text)
            })
            .collect()
    }

    #[test]
    fn exact_decimal_shift_has_zero_float_loss() {
        assert_eq!(canonical_decimal_shifted("0", 0), "0");
        assert_eq!(canonical_decimal_shifted("000.000", 0), "0");
        assert_eq!(canonical_decimal_shifted("1.5", 4), "15000");
        assert_eq!(canonical_decimal_shifted("0.0000001", 0), "0.0000001");
        assert_eq!(canonical_decimal_shifted("12.345", 2), "1234.5");
        let huge = "9".repeat(2000);
        assert_eq!(canonical_decimal_shifted(&huge, 0), huge);
        // Chinese decimal fraction follows Python's 28-significant-digit ROUND_HALF_EVEN
        let ones28 = "一".repeat(28);
        let cn_one_28 = format!("一点{ones28}");
        let ar_one_28 = format!("1.{}", "1".repeat(28));
        assert_eq!(
            chinese_numeral_value(&cn_one_28),
            Some(format!("1.{}", "1".repeat(27)))
        );
        assert_eq!(
            finding_pairs(&cn_one_28, &ar_one_28),
            vec![("number_unexpected", Some(ar_one_28.clone()))]
        );
        let nines28 = "九".repeat(28);
        assert_eq!(chinese_numeral_value(&format!("一点{nines28}")), Some("2".to_string()));
        assert!(finding_pairs(&format!("一点{nines28}"), "2").is_empty());
    }

    #[test]
    fn core_structure_rules_and_batch_work() {
        assert!(finding_pairs("获得1.5万星声", "Obtain 15,000 Astrite").is_empty());
        assert!(finding_pairs("攻击提升30%-45%", "ATK +30-45%").is_empty());
        assert!(finding_pairs("C0R1的椿", "An S0R1 Camellya").is_empty());
        assert!(
            finding_pairs(
                "生命值低于<color=Red>50%</color>时",
                "When HP is <color=Red>below 50%</color>"
            )
            .is_empty()
        );
        assert_eq!(
            finding_pairs("暴击率 +20%", "CRIT Rate −20%"),
            vec![
                ("number_missing", Some("+20%".into())),
                ("number_unexpected", Some("−20%".into())),
            ]
        );
        assert_eq!(
            finding_pairs("<b><i>x</i></b>", "<b><i>x</b></i>"),
            vec![
                ("tag_unbalanced", Some("<b>".into())),
                ("tag_unbalanced", Some("</b>".into())),
            ]
        );
        assert_eq!(
            finding_pairs("原文 5 {0}", " \u{200b}\u{3000}"),
            vec![("empty_target", None)]
        );
        let batch = check_segments_batch(&[
            ("今汐S0R1即可毕业", "Jinhsi is complete at S0R5"),
            ("持续20秒", "Lasts 20m"),
        ]);
        assert_eq!(batch.len(), 2);
        assert_eq!(batch[0].findings.len(), 2);
        assert_eq!(batch[1].findings.len(), 2);
    }
}
