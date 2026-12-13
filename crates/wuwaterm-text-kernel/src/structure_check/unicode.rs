//! Built-in Unicode 16.0 category, numeric, word-char, and NFKC helpers for
//! `structure-check-v1`.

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

/// Built-in Unicode 16.0 structure category (`CAT_OTHER`/`CAT_CF`/`CAT_ND`/`CAT_NO`/`CAT_NL`).
#[inline]
pub fn structure_category_code(c: char) -> u8 {
    match get_general_category(c) {
        GeneralCategory::Format => CAT_CF,
        GeneralCategory::DecimalNumber => CAT_ND,
        GeneralCategory::OtherNumber => CAT_NO,
        GeneralCategory::LetterNumber => CAT_NL,
        _ => CAT_OTHER,
    }
}

#[inline]
pub(super) fn structure_nfkc_into(c: char, out: &mut String) {
    out.clear();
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
    0
}

pub(super) fn special_numeric_canonical(c: char) -> Option<String> {
    let cp = c as u32;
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
