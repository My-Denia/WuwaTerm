//! Python-compatible term gating over the Aho-Corasick scanner and FST CJK lexicon.
//!
//! Ports `wuwaterm.term_matching`'s exact / NFKC / plural admission gates,
//! `wuwaterm.cjk_span`'s pinned-lexicon boundary rules, and `wuwaterm.review`'s
//! source-side mention collection. The lexicon and policy sets are data supplied
//! by the Python runtime; this module never imports a segmenter.

use std::cmp::Reverse;
use std::collections::HashSet;
use std::sync::Arc;

use fst::{Set as FstSet, SetBuilder};

use crate::aho_corasick::{CompactAhoCorasick, select_non_overlapping};
use crate::text_spans::{count_utf8_scalars, scalar_span_to_utf8, scalar_to_utf8};

pub const KIND_EXACT: u8 = 0;
pub const KIND_NFKC: u8 = 1;
pub const KIND_PLURAL: u8 = 2;
/// A folded pattern that is eligible only for its own literal source spelling.
pub const KIND_PROJECTED: u8 = 3;

/// Review-side AC pattern kind IDs matching `wuwaterm.review` (`_REVIEW_AC_*`).
/// Note that plural (1) and NFKC (2) are swapped relative to `term_matching`'s
/// `KIND_NFKC` (1) / `KIND_PLURAL` (2).
pub const REVIEW_KIND_EXACT: u8 = 0;
pub const REVIEW_KIND_PLURAL: u8 = 1;
pub const REVIEW_KIND_NFKC: u8 = 2;

pub const MENTION_ORDINARY: u8 = 0;
pub const MENTION_NAME: u8 = 1;
pub const MENTION_AMBIGUOUS: u8 = 2;

pub const ONE_CHAR_NOT_SINGLE: u8 = 0;
pub const ONE_CHAR_RESONATOR_CJK: u8 = 1;
pub const ONE_CHAR_REJECT: u8 = 2;

pub const MAX_WORD_LEN: usize = 8;

/// One emitted AC pattern plus the metadata its admission gate needs.
#[derive(Debug, Clone)]
pub struct GatePattern {
    pub surface: String,
    pub order: usize,
    pub kind: u8,
    pub match_len: usize,
    pub span_source: String,
    pub official_zh: String,
    pub official_en: String,
    /// Spelling actually found (exact/NFKC) or base source (plural).
    pub gate_text: String,
}

/// One emitted review-index pattern plus precomputed single-char eligibility mode.
#[derive(Debug, Clone)]
pub struct ReviewPattern {
    pub matched_surface: String,
    pub kind: u8,
    pub order: usize,
    pub canonical_surface: String,
    pub one_char_mode: u8,
}

fn build_fst_set<'a>(mut words: Vec<&'a str>) -> FstSet<Vec<u8>> {
    words.retain(|w| !w.is_empty());
    words.sort_unstable();
    words.dedup();
    let mut builder = SetBuilder::memory();
    for word in words {
        builder
            .insert(word.as_bytes())
            .expect("sorted deduplicated UTF-8 keys must insert into memory FST");
    }
    builder.into_set()
}

/// Step forward from the start of `slice` through `set`'s raw FST up to
/// `max_chars` Unicode scalars, invoking `on_final(char_len)` at each terminal
/// state and returning `true` on the first match accepted by `on_final`.
#[inline]
fn walk_fst_chars<F>(set: &FstSet<Vec<u8>>, slice: &str, max_chars: usize, mut on_final: F) -> bool
where
    F: FnMut(usize) -> bool,
{
    let fst = set.as_fst();
    let mut node = fst.root();
    let bytes = slice.as_bytes();
    let mut byte_pos = 0usize;
    let mut char_len = 0usize;
    for ch in slice.chars() {
        if char_len >= max_chars {
            break;
        }
        let next_byte = byte_pos + ch.len_utf8();
        for &b in &bytes[byte_pos..next_byte] {
            let Some(trans_idx) = node.find_input(b) else {
                return false;
            };
            node = fst.node(node.transition_addr(trans_idx));
        }
        byte_pos = next_byte;
        char_len += 1;
        if node.is_final() && on_final(char_len) {
            return true;
        }
    }
    false
}

/// Pinned CJK word lexicon backed by a single immutable `fst::Set<Vec<u8>>`
/// plus the small grammar sets that qualify it.
#[derive(Debug, Clone)]
pub struct Lexicon {
    words: FstSet<Vec<u8>>,
    single_name_compounds: FstSet<Vec<u8>>,
    everyday_standalone: HashSet<char>,
    honorifics: Vec<String>,
    particles: HashSet<char>,
    name_followers: Vec<String>,
}

impl Lexicon {
    pub fn new(
        words: Vec<String>,
        single_name_compounds: Vec<String>,
        everyday_standalone: Vec<String>,
        honorifics: Vec<String>,
        particles: Vec<String>,
        name_followers: Vec<String>,
    ) -> Self {
        let word_refs: Vec<&str> = words.iter().map(String::as_str).collect();
        let compound_refs: Vec<&str> = single_name_compounds.iter().map(String::as_str).collect();
        Self::from_slices(
            word_refs,
            compound_refs,
            everyday_standalone,
            honorifics,
            particles,
            name_followers,
        )
    }

    /// Build directly from newline-delimited lexicon text without materializing
    /// tens of thousands of owned `String`s across FFI.
    pub fn from_words_text(
        words_text: &str,
        single_name_compounds: Vec<String>,
        everyday_standalone: Vec<String>,
        honorifics: Vec<String>,
        particles: Vec<String>,
        name_followers: Vec<String>,
    ) -> Self {
        let word_refs: Vec<&str> = words_text
            .lines()
            .map(|line| line.trim_end_matches('\r'))
            .filter(|line| !line.is_empty())
            .collect();
        let compound_refs: Vec<&str> = single_name_compounds.iter().map(String::as_str).collect();
        Self::from_slices(
            word_refs,
            compound_refs,
            everyday_standalone,
            honorifics,
            particles,
            name_followers,
        )
    }

    fn from_slices(
        words: Vec<&str>,
        single_name_compounds: Vec<&str>,
        everyday_standalone: Vec<String>,
        honorifics: Vec<String>,
        particles: Vec<String>,
        name_followers: Vec<String>,
    ) -> Self {
        Self {
            words: build_fst_set(words),
            single_name_compounds: build_fst_set(single_name_compounds),
            everyday_standalone: everyday_standalone
                .into_iter()
                .filter_map(|s| s.chars().next())
                .collect(),
            honorifics,
            particles: particles
                .into_iter()
                .filter_map(|s| s.chars().next())
                .collect(),
            name_followers,
        }
    }

    pub fn word_count(&self) -> usize {
        self.words.len()
    }

    pub fn fst_bytes(&self) -> usize {
        self.words.as_fst().size()
    }

    #[inline]
    pub fn contains_word(&self, word: &str) -> bool {
        !word.is_empty() && self.words.contains(word.as_bytes())
    }

    #[inline]
    fn starts_with_honorific(&self, right: &str) -> bool {
        self.honorifics
            .iter()
            .any(|candidate| right.starts_with(candidate.as_str()))
    }

    #[inline]
    fn starts_with_name_follower(&self, right: &str) -> bool {
        self.name_followers
            .iter()
            .any(|candidate| right.starts_with(candidate.as_str()))
    }
}

/// Everything a matcher or a standalone gate helper reads.
#[derive(Debug)]
pub struct GateResources {
    pub lexicon: Lexicon,
    /// Scalar `_is_latin_word_char` ranges of the running Python runtime.
    pub latin_word_ranges: Vec<(u32, u32)>,
}

impl GateResources {
    pub fn new(lexicon: Lexicon, latin_word_ranges: Vec<(u32, u32)>) -> Self {
        Self {
            lexicon,
            latin_word_ranges,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SelectedSpan {
    pub start: usize,
    pub end: usize,
    pub order: usize,
    pub source: String,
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

#[inline]
fn is_cjk(ch: char) -> bool {
    ('\u{3400}'..='\u{9FFF}').contains(&ch)
}

#[inline]
fn ascii_alnum_edges(s: &str) -> (bool, bool) {
    let bytes = s.as_bytes();
    match (bytes.first(), bytes.last()) {
        (Some(&first), Some(&last)) => (first.is_ascii_alphanumeric(), last.is_ascii_alphanumeric()),
        _ => (false, false),
    }
}

#[inline]
fn ascii_boundaries_ok_edges(
    text: &str,
    start_byte: usize,
    end_byte: usize,
    first_is_ascii_alnum: bool,
    last_is_ascii_alnum: bool,
) -> bool {
    let bytes = text.as_bytes();
    if first_is_ascii_alnum && start_byte > 0 && bytes[start_byte - 1].is_ascii_alphanumeric() {
        return false;
    }
    if last_is_ascii_alnum && end_byte < bytes.len() && bytes[end_byte].is_ascii_alphanumeric() {
        return false;
    }
    true
}

/// Standalone gate helpers shared by `cjk_span`, `GatedMatcher`, and `ReviewScanner`.
///
/// Every predicate operates directly on UTF-8 `&str` windows without collecting
/// the document into `Vec<char>`.
pub struct Gates<'a> {
    pub resources: &'a GateResources,
}

impl<'a> Gates<'a> {
    pub fn new(resources: &'a GateResources) -> Self {
        Self { resources }
    }

    #[inline]
    fn lexicon(&self) -> &Lexicon {
        &self.resources.lexicon
    }

    #[inline]
    pub fn is_latin_word_char(&self, ch: char) -> bool {
        ch.is_ascii_alphanumeric()
            || (ch.is_alphabetic() && in_ranges(&self.resources.latin_word_ranges, ch as u32))
    }

    #[inline]
    fn has_latin_word_boundaries_bytes(
        &self,
        text: &str,
        start_byte: usize,
        end_byte: usize,
    ) -> bool {
        if start_byte > 0 {
            if let Some(prev) = text[..start_byte].chars().next_back() {
                if self.is_latin_word_char(prev) {
                    return false;
                }
            }
        }
        if end_byte < text.len() {
            if let Some(next) = text[end_byte..].chars().next() {
                if self.is_latin_word_char(next) {
                    return false;
                }
            }
        }
        true
    }

    fn single_character_name_context_ok_bytes(
        &self,
        text: &str,
        start_byte: usize,
        end_byte: usize,
    ) -> bool {
        let prev = text[..start_byte].chars().next_back();
        let right = &text[end_byte..];
        let next = right.chars().next();
        if prev == Some('·') || next == Some('·') {
            return false;
        }
        if let Some(p) = prev {
            if is_cjk(p) && !"和与让给由是用有".contains(p) {
                return false;
            }
        }
        match next {
            None => true,
            Some(n) => {
                !is_cjk(n)
                    || self.lexicon().starts_with_honorific(right)
                    || self.lexicon().starts_with_name_follower(right)
            }
        }
    }

    fn single_character_compound_at_bytes(
        &self,
        text: &str,
        start_byte: usize,
        end_byte: usize,
    ) -> bool {
        if !(start_byte < end_byte && end_byte <= text.len()) {
            return false;
        }
        let mut span_chars = text[start_byte..end_byte].chars();
        let Some(ch) = span_chars.next() else {
            return false;
        };
        if span_chars.next().is_some() || !is_cjk(ch) {
            return false;
        }
        let lexicon = self.lexicon();
        let mut left_offsets = [0usize; MAX_WORD_LEN];
        left_offsets[0] = start_byte;
        let mut left_count = 1usize;
        for (idx, _) in text[..start_byte]
            .char_indices()
            .rev()
            .take(MAX_WORD_LEN - 1)
        {
            left_offsets[left_count] = idx;
            left_count += 1;
        }
        for (d, &lo_byte) in left_offsets[..left_count].iter().enumerate() {
            let min_len = (d + 1).max(2);
            let slice = &text[lo_byte..];
            if walk_fst_chars(&lexicon.words, slice, MAX_WORD_LEN, |len| len >= min_len)
                || walk_fst_chars(&lexicon.single_name_compounds, slice, MAX_WORD_LEN, |len| {
                    len >= min_len
                })
            {
                return true;
            }
        }
        false
    }

    fn span_inside_known_word_bytes(
        &self,
        text: &str,
        start_byte: usize,
        end_byte: usize,
    ) -> bool {
        if !(start_byte < end_byte && end_byte <= text.len()) {
            return false;
        }
        let span_chars = count_utf8_scalars(&text.as_bytes()[start_byte..end_byte]);
        if span_chars >= MAX_WORD_LEN {
            return false;
        }
        let lexicon = self.lexicon();
        let max_left = MAX_WORD_LEN - span_chars;
        let mut left_offsets = [0usize; MAX_WORD_LEN];
        left_offsets[0] = start_byte;
        let mut left_count = 1usize;
        for (idx, _) in text[..start_byte].char_indices().rev().take(max_left) {
            left_offsets[left_count] = idx;
            left_count += 1;
        }
        for (d, &lo_byte) in left_offsets[..left_count].iter().enumerate() {
            let min_len = if d == 0 {
                span_chars + 1
            } else {
                d + span_chars
            };
            if walk_fst_chars(&lexicon.words, &text[lo_byte..], MAX_WORD_LEN, |len| {
                len >= min_len
            }) {
                return true;
            }
        }
        false
    }

    fn classify_single_character_mention_bytes(
        &self,
        text: &str,
        start_byte: usize,
        end_byte: usize,
    ) -> u8 {
        if !(start_byte < end_byte && end_byte <= text.len()) {
            return MENTION_ORDINARY;
        }
        let mut span_chars = text[start_byte..end_byte].chars();
        let Some(ch) = span_chars.next() else {
            return MENTION_ORDINARY;
        };
        if span_chars.next().is_some() || !is_cjk(ch) {
            return MENTION_ORDINARY;
        }
        let prev = text[..start_byte].chars().next_back();
        let right = &text[end_byte..];
        let next = right.chars().next();
        if prev == Some('·') || next == Some('·') {
            return MENTION_ORDINARY;
        }
        if self.single_character_compound_at_bytes(text, start_byte, end_byte) {
            return MENTION_ORDINARY;
        }
        let lexicon = self.lexicon();
        if lexicon.everyday_standalone.contains(&ch) {
            return if self.single_character_name_context_ok_bytes(text, start_byte, end_byte) {
                MENTION_NAME
            } else {
                MENTION_AMBIGUOUS
            };
        }
        if let Some(next_ch) = next {
            if is_cjk(next_ch) {
                if self.single_character_name_context_ok_bytes(text, start_byte, end_byte)
                    || lexicon.particles.contains(&next_ch)
                    || lexicon.starts_with_honorific(right)
                    || walk_fst_chars(&lexicon.words, right, MAX_WORD_LEN, |len| len >= 2)
                {
                    return MENTION_NAME;
                }
                return MENTION_AMBIGUOUS;
            }
        }
        MENTION_NAME
    }

    fn crosses_cjk_word_boundary_bytes(
        &self,
        text: &str,
        start_byte: usize,
        end_byte: usize,
    ) -> bool {
        if !(start_byte < end_byte && end_byte <= text.len()) {
            return false;
        }
        let mut span_chars = 0usize;
        for ch in text[start_byte..end_byte].chars() {
            if !is_cjk(ch) {
                return false;
            }
            span_chars += 1;
        }
        if span_chars < 2 {
            return false;
        }
        let words = &self.lexicon().words;

        // A word of length 2..=MAX_WORD_LEN crosses `start` iff it starts
        // `d` chars before `start` (`1 <= d < MAX_WORD_LEN`) with length > d.
        let mut left = false;
        for (i, (idx_byte, _)) in text[..start_byte]
            .char_indices()
            .rev()
            .take(MAX_WORD_LEN - 1)
            .enumerate()
        {
            let d = i + 1;
            if walk_fst_chars(words, &text[idx_byte..], MAX_WORD_LEN, |len| len > d) {
                left = true;
                break;
            }
        }
        if !left {
            return false;
        }

        // A word crosses `end` iff it starts `r` chars before `end`
        // (`1 <= r < MAX_WORD_LEN`) with length > r. Since `end >= start + 2`,
        // `end - (MAX_WORD_LEN - 1) > start - MAX_WORD_LEN` always holds.
        for (i, (idx_byte, _)) in text[..end_byte]
            .char_indices()
            .rev()
            .take(MAX_WORD_LEN - 1)
            .enumerate()
        {
            let r = i + 1;
            if walk_fst_chars(words, &text[idx_byte..], MAX_WORD_LEN, |len| len > r) {
                return true;
            }
        }
        false
    }

    // Public Rust API: always takes Unicode scalar offsets so callers can never
    // slice mid-character and trigger a UTF-8 boundary panic.

    pub fn ascii_word_boundaries_ok(
        &self,
        text: &str,
        start: usize,
        end: usize,
        source: &str,
    ) -> bool {
        let Some((sb, eb)) = scalar_span_to_utf8(text, start, end) else {
            return false;
        };
        let (first_alnum, last_alnum) = ascii_alnum_edges(source);
        ascii_boundaries_ok_edges(text, sb, eb, first_alnum, last_alnum)
    }

    pub fn has_latin_word_boundaries(&self, text: &str, start: usize, end: usize) -> bool {
        let Some((sb, eb)) = scalar_span_to_utf8(text, start, end) else {
            return false;
        };
        self.has_latin_word_boundaries_bytes(text, sb, eb)
    }

    pub fn classify_single_character_mention(&self, text: &str, start: usize, end: usize) -> u8 {
        if end <= start || end - start != 1 {
            return MENTION_ORDINARY;
        }
        let Some((sb, eb)) = scalar_span_to_utf8(text, start, end) else {
            return MENTION_ORDINARY;
        };
        self.classify_single_character_mention_bytes(text, sb, eb)
    }

    pub fn single_character_name_mention_at(&self, text: &str, start: usize, end: usize) -> bool {
        self.classify_single_character_mention(text, start, end) == MENTION_NAME
    }

    pub fn single_character_name_context_ok(&self, text: &str, start: usize, end: usize) -> bool {
        let Some((sb, eb)) = scalar_span_to_utf8(text, start, end) else {
            return false;
        };
        self.single_character_name_context_ok_bytes(text, sb, eb)
    }

    pub fn single_character_compound_at(&self, text: &str, start: usize, end: usize) -> bool {
        if end <= start || end - start != 1 {
            return false;
        }
        let Some((sb, eb)) = scalar_span_to_utf8(text, start, end) else {
            return false;
        };
        self.single_character_compound_at_bytes(text, sb, eb)
    }

    pub fn span_inside_known_word(&self, text: &str, start: usize, end: usize) -> bool {
        if start >= end {
            return false;
        }
        let Some((sb, eb)) = scalar_span_to_utf8(text, start, end) else {
            return false;
        };
        self.span_inside_known_word_bytes(text, sb, eb)
    }

    pub fn crosses_cjk_word_boundary(&self, text: &str, start: usize, end: usize) -> bool {
        if end <= start || end - start < 2 || text.is_ascii() {
            return false;
        }
        let Some((sb, eb)) = scalar_span_to_utf8(text, start, end) else {
            return false;
        };
        self.crosses_cjk_word_boundary_bytes(text, sb, eb)
    }
}

/// Query scalar boundaries mapped to original UTF-8 bytes. Interior points
/// of an expansion have no source boundary and cannot delimit a candidate.
struct Projection<'a> {
    source: &'a str,
    bytes: Vec<Option<usize>>,
    excluded: &'a HashSet<String>,
}

impl Projection<'_> {
    fn literal(&self, start: usize, end: usize) -> Option<&str> {
        let spelling = &self.source[self.bytes[start]?..self.bytes[end]?];
        (!self.excluded.contains(spelling)).then_some(spelling)
    }
}

struct CompactGatePattern {
    order: usize,
    kind: u8,
    first_is_ascii_alnum: bool,
    last_is_ascii_alnum: bool,
    is_official: bool,
    gate_is_single_char: bool,
    span_source: String,
    nfkc_gate_text: Option<String>,
}

/// Batch gated span selector: one AC scan, the Python admission rules, then the
/// shared O(h log h) / bitmap global longest non-overlapping selection.
pub struct GatedMatcher {
    ac: CompactAhoCorasick,
    patterns: Vec<CompactGatePattern>,
    resources: Arc<GateResources>,
}

impl GatedMatcher {
    pub fn build(patterns: Vec<GatePattern>, resources: Arc<GateResources>) -> Self {
        let ac = CompactAhoCorasick::build_from_iter(patterns.iter().map(|p| p.surface.as_str()));
        let compact = patterns
            .into_iter()
            .map(|pat| {
                let (ascii_str, official_str, single_str) = match pat.kind {
                    KIND_EXACT => (
                        pat.span_source.as_str(),
                        pat.span_source.as_str(),
                        pat.span_source.as_str(),
                    ),
                    KIND_PROJECTED => (
                        pat.gate_text.as_str(),
                        pat.span_source.as_str(),
                        pat.gate_text.as_str(),
                    ),
                    KIND_NFKC => (
                        pat.gate_text.as_str(),
                        pat.gate_text.as_str(),
                        pat.gate_text.as_str(),
                    ),
                    _ => (
                        pat.span_source.as_str(),
                        pat.gate_text.as_str(),
                        pat.gate_text.as_str(),
                    ),
                };
                let (first_is_ascii_alnum, last_is_ascii_alnum) = ascii_alnum_edges(ascii_str);
                let is_official = official_str == pat.official_zh || official_str == pat.official_en;
                let gate_is_single_char = count_utf8_scalars(single_str.as_bytes()) <= 1;
                let nfkc_gate_text = (pat.kind == KIND_NFKC).then_some(pat.gate_text);
                CompactGatePattern {
                    order: pat.order,
                    kind: pat.kind,
                    first_is_ascii_alnum,
                    last_is_ascii_alnum,
                    is_official,
                    gate_is_single_char,
                    span_source: pat.span_source,
                    nfkc_gate_text,
                }
            })
            .collect();
        Self {
            ac,
            patterns: compact,
            resources,
        }
    }

    pub fn pattern_count(&self) -> usize {
        self.patterns.len()
    }

    pub fn state_count(&self) -> usize {
        self.ac.state_count()
    }

    pub fn memory_usage(&self) -> usize {
        self.ac.memory_usage()
    }

    fn select_spans_with_ctx_base(
        &self,
        text: &str,
        context_text: &str,
        context_offset: usize,
        ctx_base_byte: usize,
        projection: Option<&Projection<'_>>,
        allow_plural_inflection: bool,
        want_nfkc: bool,
        nfkc_filter: Option<&HashSet<String>>,
    ) -> Vec<SelectedSpan> {
        if text.is_empty() || self.ac.is_empty() {
            return Vec::new();
        }
        let gates = Gates::new(&self.resources);
        let direct_slice = context_text
            .as_bytes()
            .get(ctx_base_byte..ctx_base_byte.saturating_add(text.len()))
            == Some(text.as_bytes());

        let resolve_ctx_bytes = |sb: usize, eb: usize, ss: usize, es: usize| -> (usize, usize) {
            if direct_slice {
                (ctx_base_byte + sb, ctx_base_byte + eb)
            } else {
                (
                    scalar_to_utf8(context_text, context_offset + ss),
                    scalar_to_utf8(context_text, context_offset + es),
                )
            }
        };

        // Priority breaks ties only at identical intervals. All other
        // candidates compete in the same longest-first selection below.
        let mut hits = [Vec::new(), Vec::new(), Vec::new(), Vec::new()];
        self.ac.for_each_match(text, |m| {
            let pat = &self.patterns[m.pattern_idx];
            let literal = if let Some(view) = projection {
                let Some(raw) = view.literal(
                    context_offset + m.start_scalar,
                    context_offset + m.end_scalar,
                ) else {
                    return;
                };
                Some(raw)
            } else {
                None
            };
            let tier = match pat.kind {
                KIND_PROJECTED if literal == Some(pat.span_source.as_str()) => 0,
                KIND_EXACT => 1,
                KIND_NFKC if want_nfkc => {
                    if let (Some(filter), Some(gt)) = (nfkc_filter, pat.nfkc_gate_text.as_deref()) {
                        if !filter.contains(gt) {
                            return;
                        }
                    }
                    2
                }
                KIND_PLURAL if allow_plural_inflection => 3,
                _ => return,
            };
            hits[tier].push((m, pat));
        });

        let check_pattern_gate = |ctx_sb: usize, ctx_eb: usize, pat: &CompactGatePattern| -> bool {
            ascii_boundaries_ok_edges(
                context_text,
                ctx_sb,
                ctx_eb,
                pat.first_is_ascii_alnum,
                pat.last_is_ascii_alnum,
            ) && (pat.is_official
                || gates.has_latin_word_boundaries_bytes(context_text, ctx_sb, ctx_eb))
                && (!pat.gate_is_single_char
                    || gates.single_character_name_context_ok_bytes(context_text, ctx_sb, ctx_eb))
                && !gates.crosses_cjk_word_boundary_bytes(context_text, ctx_sb, ctx_eb)
        };

        let mut spans: Vec<SelectedSpan> = Vec::new();
        for tier in hits {
            if tier.is_empty() {
                continue;
            }
            let occupied: HashSet<_> = spans.iter().map(|s| (s.start, s.end)).collect();
            for (m, pat) in tier {
                let (start, end) = (m.start_scalar, m.end_scalar);
                if occupied.contains(&(start, end)) {
                    continue;
                }
                let (sb, eb) = resolve_ctx_bytes(m.start_byte, m.end_byte, start, end);
                if check_pattern_gate(sb, eb, pat) {
                    spans.push(SelectedSpan {
                        start,
                        end,
                        order: pat.order,
                        source: pat.span_source.clone(),
                    });
                }
            }
        }
        select_selected_spans(spans)
    }

    /// Scan each query segment once. The map is ordered (query, source)
    /// scalar pairs supplied by the normalizer that produced the query.
    pub fn select_projected_spans_batch(
        &self,
        context: &str,
        source: &str,
        boundaries: &[(usize, usize)],
        segments: &[(usize, usize)],
        excluded: &HashSet<String>,
        allow_plural_inflection: bool,
        want_nfkc: bool,
        nfkc_filter: Option<&HashSet<String>>,
    ) -> Result<Vec<Vec<SelectedSpan>>, &'static str> {
        let byte_offsets = |text: &str| {
            text.char_indices()
                .map(|(i, _)| i)
                .chain([text.len()])
                .collect::<Vec<_>>()
        };
        let query_bytes = byte_offsets(context);
        let source_bytes = byte_offsets(source);
        if boundaries.first() != Some(&(0, 0))
            || boundaries.last() != Some(&(query_bytes.len() - 1, source_bytes.len() - 1))
            || boundaries
                .windows(2)
                .any(|w| w[0].0 >= w[1].0 || w[0].1 >= w[1].1)
        {
            return Err("invalid query-to-source boundary map");
        }
        let mut bytes = vec![None; query_bytes.len()];
        for &(query, raw) in boundaries {
            bytes[query] = Some(source_bytes[raw]);
        }
        let view = Projection {
            source,
            bytes,
            excluded,
        };
        let mut results = Vec::with_capacity(segments.len());
        for &(start, end) in segments {
            if start > end
                || end >= query_bytes.len()
                || view.bytes[start].is_none()
                || view.bytes[end].is_none()
            {
                return Err("unaligned query segment");
            }
            results.push(self.select_spans_with_ctx_base(
                &context[query_bytes[start]..query_bytes[end]],
                context,
                start,
                query_bytes[start],
                Some(&view),
                allow_plural_inflection,
                want_nfkc,
                nfkc_filter,
            ));
        }
        Ok(results)
    }

    pub fn select_spans(
        &self,
        text: &str,
        context_text: &str,
        context_offset: usize,
        allow_plural_inflection: bool,
        want_nfkc: bool,
        nfkc_filter: Option<&HashSet<String>>,
    ) -> Vec<SelectedSpan> {
        if text.is_empty() || self.ac.is_empty() {
            return Vec::new();
        }
        let ctx_base_byte = if context_offset == 0 {
            0
        } else {
            scalar_to_utf8(context_text, context_offset)
        };
        self.select_spans_with_ctx_base(
            text,
            context_text,
            context_offset,
            ctx_base_byte,
            None,
            allow_plural_inflection,
            want_nfkc,
            nfkc_filter,
        )
    }

    /// Batch variant for multi-segment documents sharing one `context_text`:
    /// crosses FFI once and advances a single UTF-8 cursor across monotonic
    /// segment offsets without allocating `Vec<char>`.
    pub fn select_spans_batch(
        &self,
        context_text: &str,
        segments: &[(&str, usize)],
        allow_plural_inflection: bool,
        want_nfkc: bool,
        nfkc_filter: Option<&HashSet<String>>,
    ) -> Vec<Vec<SelectedSpan>> {
        if segments.is_empty() {
            return Vec::new();
        }
        if self.ac.is_empty() {
            return vec![Vec::new(); segments.len()];
        }
        let ctx_is_ascii = context_text.is_ascii();
        let mut cursor_scalar = 0usize;
        let mut cursor_byte = 0usize;
        let mut results = Vec::with_capacity(segments.len());

        for &(seg_text, context_offset) in segments {
            if seg_text.is_empty() {
                results.push(Vec::new());
                continue;
            }
            let ctx_base_byte = if context_offset == 0 {
                0
            } else if ctx_is_ascii {
                context_offset.min(context_text.len())
            } else if context_offset >= cursor_scalar {
                let delta = context_offset - cursor_scalar;
                if delta > 0 {
                    let rel = scalar_to_utf8(&context_text[cursor_byte..], delta);
                    cursor_byte += rel;
                    cursor_scalar = context_offset;
                }
                cursor_byte
            } else {
                let b = scalar_to_utf8(context_text, context_offset);
                cursor_scalar = context_offset;
                cursor_byte = b;
                b
            };
            results.push(self.select_spans_with_ctx_base(
                seg_text,
                context_text,
                context_offset,
                ctx_base_byte,
                None,
                allow_plural_inflection,
                want_nfkc,
                nfkc_filter,
            ));
        }
        results
    }
}

struct CompactReviewPattern {
    kind: u8,
    order: usize,
    one_char_mode: u8,
    first_is_ascii_alnum: bool,
    last_is_ascii_alnum: bool,
    canonical_surface: String,
    nfkc_matched: Option<String>,
}

/// Batch source-side mention scanner for `wuwaterm.review`.
///
/// Executes the full source AC scan, ASCII word boundary checks, v2 single-char
/// resonator classification, CJK word-boundary veto, `exact_bounds` priority,
/// and longest non-overlapping selection in one native call.
pub struct ReviewMatcher {
    ac: CompactAhoCorasick,
    patterns: Vec<CompactReviewPattern>,
    resources: Arc<GateResources>,
}

impl ReviewMatcher {
    pub fn build(patterns: Vec<ReviewPattern>, resources: Arc<GateResources>) -> Self {
        let ac = CompactAhoCorasick::build_from_iter(
            patterns.iter().map(|p| p.matched_surface.as_str()),
        );
        let compact = patterns
            .into_iter()
            .map(|pat| {
                let (first_is_ascii_alnum, last_is_ascii_alnum) = if pat.kind == KIND_EXACT {
                    ascii_alnum_edges(&pat.canonical_surface)
                } else {
                    ascii_alnum_edges(&pat.matched_surface)
                };
                let nfkc_matched = (pat.kind == KIND_NFKC).then_some(pat.matched_surface);
                CompactReviewPattern {
                    kind: pat.kind,
                    order: pat.order,
                    one_char_mode: pat.one_char_mode,
                    first_is_ascii_alnum,
                    last_is_ascii_alnum,
                    canonical_surface: pat.canonical_surface,
                    nfkc_matched,
                }
            })
            .collect();
        Self {
            ac,
            patterns: compact,
            resources,
        }
    }

    pub fn pattern_count(&self) -> usize {
        self.ac.non_empty_count()
    }

    pub fn state_count(&self) -> usize {
        self.ac.state_count()
    }

    pub fn memory_usage(&self) -> usize {
        self.ac.memory_usage()
    }

    pub fn collect_mentions(
        &self,
        source: &str,
        apply_v2_gates: bool,
        allow_plural_inflection: bool,
        allow_nfkc_spelling: bool,
        excluded_sources: Option<&HashSet<String>>,
    ) -> Vec<SelectedSpan> {
        if source.is_empty() || self.ac.is_empty() {
            return Vec::new();
        }
        let gates = Gates::new(&self.resources);
        let is_excluded = |s: &str| excluded_sources.is_some_and(|set| set.contains(s));

        let mut exact_hits: Vec<(usize, usize, usize, usize, &CompactReviewPattern)> = Vec::new();
        let mut variant_hits: Vec<(usize, usize, usize, usize, &CompactReviewPattern)> = Vec::new();

        self.ac.for_each_match(source, |m| {
            let pat = &self.patterns[m.pattern_idx];
            match pat.kind {
                KIND_EXACT => {
                    exact_hits.push((m.start_byte, m.end_byte, m.start_scalar, m.end_scalar, pat));
                }
                KIND_NFKC => {
                    if allow_nfkc_spelling
                        && !pat
                            .nfkc_matched
                            .as_deref()
                            .is_some_and(is_excluded)
                        && !is_excluded(&pat.canonical_surface)
                    {
                        variant_hits.push((
                            m.start_byte,
                            m.end_byte,
                            m.start_scalar,
                            m.end_scalar,
                            pat,
                        ));
                    }
                }
                KIND_PLURAL => {
                    if allow_plural_inflection {
                        variant_hits.push((
                            m.start_byte,
                            m.end_byte,
                            m.start_scalar,
                            m.end_scalar,
                            pat,
                        ));
                    }
                }
                _ => {}
            }
        });

        let v2_eligible = |sb: usize, eb: usize, pat: &CompactReviewPattern| -> bool {
            if !apply_v2_gates {
                return true;
            }
            let one_char_ok = match pat.one_char_mode {
                ONE_CHAR_NOT_SINGLE => true,
                ONE_CHAR_RESONATOR_CJK => {
                    gates.classify_single_character_mention_bytes(source, sb, eb) == MENTION_NAME
                }
                _ => false,
            };
            one_char_ok && !gates.crosses_cjk_word_boundary_bytes(source, sb, eb)
        };

        let mut spans: Vec<SelectedSpan> = Vec::with_capacity(exact_hits.len());
        for (sb, eb, ss, es, pat) in exact_hits {
            if ascii_boundaries_ok_edges(
                source,
                sb,
                eb,
                pat.first_is_ascii_alnum,
                pat.last_is_ascii_alnum,
            ) && v2_eligible(sb, eb, pat)
            {
                spans.push(SelectedSpan {
                    start: ss,
                    end: es,
                    order: pat.order,
                    source: pat.canonical_surface.clone(),
                });
            }
        }

        if !variant_hits.is_empty() {
            let exact_bounds: HashSet<(usize, usize)> =
                spans.iter().map(|span| (span.start, span.end)).collect();
            for (sb, eb, ss, es, pat) in variant_hits {
                if exact_bounds.contains(&(ss, es))
                    || is_excluded(&pat.canonical_surface)
                    || !ascii_boundaries_ok_edges(
                        source,
                        sb,
                        eb,
                        pat.first_is_ascii_alnum,
                        pat.last_is_ascii_alnum,
                    )
                    || !v2_eligible(sb, eb, pat)
                {
                    continue;
                }
                spans.push(SelectedSpan {
                    start: ss,
                    end: es,
                    order: pat.order,
                    source: pat.canonical_surface.clone(),
                });
            }
        }

        select_selected_spans(spans)
    }
}

fn select_selected_spans(spans: Vec<SelectedSpan>) -> Vec<SelectedSpan> {
    select_non_overlapping(
        spans,
        |span| (span.start, span.end),
        |a, b| {
            Reverse(a.end.saturating_sub(a.start))
                .cmp(&Reverse(b.end.saturating_sub(b.start)))
                .then_with(|| a.order.cmp(&b.order))
                .then_with(|| a.start.cmp(&b.start))
                .then_with(|| a.source.cmp(&b.source))
        },
    )
}
