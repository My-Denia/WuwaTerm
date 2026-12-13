//! Runtime Unicode category, numeric, word-char, and NFKC delta override layer
//! for Python 3.11–3.14 parity.

use std::sync::OnceLock;

use unicode_general_category::{GeneralCategory, UNICODE_VERSION, get_general_category};
use unicode_normalization::{UNICODE_VERSION as NFKC_UNICODE_VERSION, UnicodeNormalization};

use crate::structure_unicode_data::{
    ND_ZERO_BASES, SPECIAL_NUMERIC_FRACS, SPECIAL_NUMERIC_INT_RUNS,
};

pub const STRUCTURE_UNICODE_VERSION: (u64, u64, u64) = UNICODE_VERSION;
pub const STRUCTURE_NFKC_UNICODE_VERSION: (u8, u8, u8) = NFKC_UNICODE_VERSION;

pub const CAT_OTHER: u8 = 0;
pub const CAT_CF: u8 = 1;
pub const CAT_ND: u8 = 2;
pub const CAT_NO: u8 = 3;
pub const CAT_NL: u8 = 4;

pub type StructureUnicodeRanges = (
    Vec<(u32, u32)>,
    Vec<(u32, u32)>,
    Vec<(u32, u32)>,
    Vec<(u32, u32)>,
    Vec<(u32, u32)>,
);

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
fn lookup_sorted<V>(table: &[(u32, V)], cp: u32) -> Option<&V> {
    table
        .binary_search_by_key(&cp, |(k, _)| *k)
        .ok()
        .map(|idx| &table[idx].1)
}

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
        if let Some(&cat) = lookup_sorted(&overrides.category_overrides, c as u32) {
            return cat;
        }
    }
    builtin_category_code(c)
}

/// Map every scalar in `text` to its active `CAT_*` byte (for fast parity tests).
pub fn structure_category_flags(text: &str) -> Vec<u8> {
    text.chars().map(structure_category_code).collect()
}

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
    let (mut cf, mut nd, mut no, mut nl, mut word) =
        (Vec::new(), Vec::new(), Vec::new(), Vec::new(), Vec::new());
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
        if !(chars.next() == Some(ch) && chars.next().is_none()) {
            out.push((cp, buf.clone()));
        }
    }
    out
}

#[inline]
pub(super) fn structure_nfkc_into(c: char, out: &mut String) {
    out.clear();
    if let Some(overrides) = STRUCTURE_UNICODE_OVERRIDES.get() {
        if let Some(mapped) = lookup_sorted(&overrides.nfkc_overrides, c as u32) {
            out.push_str(mapped);
            return;
        }
    }
    out.extend(c.nfkc());
}

#[inline]
pub(super) fn nd_decimal_digit(c: char) -> u8 {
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
    STRUCTURE_UNICODE_OVERRIDES
        .get()
        .and_then(|ov| lookup_sorted(&ov.extra_nd_digits, cp).copied())
        .unwrap_or(0)
}

pub(super) fn special_numeric_canonical(c: char) -> Option<String> {
    let cp = c as u32;
    if let Some(overrides) = STRUCTURE_UNICODE_OVERRIDES.get() {
        if let Some(val) = lookup_sorted(&overrides.numeric_overrides, cp) {
            return val.clone();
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
            return Some((start_val + i64::from(offset) * step).to_string());
        }
    }
    None
}

#[inline]
pub(super) fn is_py_word_char(c: char) -> bool {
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
