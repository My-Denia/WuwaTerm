//! Python-compatible term gating over the Aho-Corasick scanner.
//!
//! Ports `wuwaterm.term_matching`'s exact / NFKC / plural admission gates and
//! `wuwaterm.cjk_span`'s pinned-lexicon boundary rules. The lexicon and policy
//! sets are data supplied by the Python runtime; this module never imports a
//! segmenter.

use std::collections::HashSet;
use std::sync::Arc;

use crate::aho_corasick::{AhoCorasick, TermPattern};

pub const KIND_EXACT: u8 = 0;
pub const KIND_NFKC: u8 = 1;
pub const KIND_PLURAL: u8 = 2;

pub const MENTION_ORDINARY: u8 = 0;
pub const MENTION_NAME: u8 = 1;
pub const MENTION_AMBIGUOUS: u8 = 2;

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

/// Character trie over the pinned CJK words: prefix walks replace repeated
/// string hashing for the 2..8-scalar window scans.
#[derive(Debug, Clone, Default)]
struct TrieNode {
    children: Vec<(char, u32)>,
    terminal: bool,
}

#[derive(Debug, Clone, Default)]
struct WordTrie {
    nodes: Vec<TrieNode>,
}

struct TrieWalk<'t, 'c> {
    trie: &'t WordTrie,
    chars: &'c [char],
    pos: usize,
    node: u32,
    max: usize,
}

impl Iterator for TrieWalk<'_, '_> {
    type Item = (usize, bool);

    fn next(&mut self) -> Option<(usize, bool)> {
        if self.pos >= self.chars.len() || self.pos >= self.max {
            return None;
        }
        let node = &self.trie.nodes[self.node as usize];
        let child = node
            .children
            .binary_search_by_key(&self.chars[self.pos], |&(ch, _)| ch)
            .ok()
            .map(|idx| node.children[idx].1)?;
        self.node = child;
        self.pos += 1;
        Some((self.pos, self.trie.nodes[child as usize].terminal))
    }
}

impl WordTrie {
    fn build<I: IntoIterator<Item = String>>(words: I) -> Self {
        let mut trie = Self {
            nodes: vec![TrieNode::default()],
        };
        for word in words {
            let mut cur = 0usize;
            for ch in word.chars() {
                let next = trie.nodes[cur]
                    .children
                    .binary_search_by_key(&ch, |&(c, _)| c)
                    .ok()
                    .map(|idx| trie.nodes[cur].children[idx].1 as usize);
                let idx = match next {
                    Some(idx) => idx,
                    None => {
                        let idx = trie.nodes.len();
                        let pos = trie.nodes[cur]
                            .children
                            .partition_point(|&(c, _)| c < ch);
                        trie.nodes[cur].children.insert(pos, (ch, idx as u32));
                        trie.nodes.push(TrieNode::default());
                        idx
                    }
                };
                cur = idx;
            }
            trie.nodes[cur].terminal = true;
        }
        trie
    }

    fn walk<'t, 'c>(&'t self, chars: &'c [char], max: usize) -> TrieWalk<'t, 'c> {
        TrieWalk {
            trie: self,
            chars,
            pos: 0,
            node: 0,
            max,
        }
    }

    fn contains(&self, chars: &[char]) -> bool {
        self.walk(chars, chars.len())
            .last()
            .is_some_and(|(length, terminal)| terminal && length == chars.len())
    }
}

/// Pinned CJK word lexicon and the small grammar sets that qualify it.
#[derive(Debug, Clone)]
pub struct Lexicon {
    words: WordTrie,
    single_name_compounds: WordTrie,
    word_count: usize,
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
        let word_count = words.len();
        Self {
            words: WordTrie::build(words),
            single_name_compounds: WordTrie::build(single_name_compounds),
            word_count,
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
        self.word_count
    }

    pub fn contains_word(&self, word: &str) -> bool {
        let chars: Vec<char> = word.chars().collect();
        self.words.contains(&chars)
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

#[derive(Debug, Clone, Copy)]
pub struct BatchItem<'a> {
    pub text: &'a str,
    pub context_text: &'a str,
    pub context_offset: usize,
}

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
fn is_ascii_word_char(ch: char) -> bool {
    ch.is_ascii_alphanumeric()
}

fn starts_with_any(chars: &[char], pos: usize, candidates: &[String]) -> bool {
    candidates.iter().any(|candidate| {
        let mut expected = candidate.chars();
        let mut actual = chars[pos..].iter().copied();
        loop {
            match (expected.next(), actual.next()) {
                (None, _) => return true,
                (Some(want), Some(got)) if want == got => continue,
                _ => return false,
            }
        }
    })
}

/// Standalone gate helpers shared by `cjk_span` and the matcher.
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
        is_ascii_word_char(ch)
            || (ch.is_alphabetic() && in_ranges(&self.resources.latin_word_ranges, ch as u32))
    }

    pub fn ascii_word_boundaries_ok(
        &self,
        text: &[char],
        start: usize,
        end: usize,
        source: &str,
    ) -> bool {
        let mut chars = source.chars();
        let Some(first) = chars.next() else {
            return true;
        };
        let last = source.chars().next_back().unwrap_or(first);
        if is_ascii_word_char(first) && start > 0 && is_ascii_word_char(text[start - 1]) {
            return false;
        }
        if is_ascii_word_char(last) && end < text.len() && is_ascii_word_char(text[end]) {
            return false;
        }
        true
    }

    pub fn has_latin_word_boundaries(&self, text: &[char], start: usize, end: usize) -> bool {
        if start > 0 && self.is_latin_word_char(text[start - 1]) {
            return false;
        }
        if end < text.len() && self.is_latin_word_char(text[end]) {
            return false;
        }
        true
    }

    pub fn single_character_name_context_ok(
        &self,
        text: &[char],
        start: usize,
        end: usize,
    ) -> bool {
        if (start > 0 && text[start - 1] == '·') || (end < text.len() && text[end] == '·') {
            return false;
        }
        if start > 0 && is_cjk(text[start - 1]) && !"和与让给由是用有".contains(text[start - 1])
        {
            return false;
        }
        end == text.len()
            || !is_cjk(text[end])
            || starts_with_any(text, end, &self.lexicon().honorifics)
            || starts_with_any(text, end, &self.lexicon().name_followers)
    }

    pub fn single_character_compound_at(&self, text: &[char], start: usize, end: usize) -> bool {
        if !(start < end && end <= text.len() && end - start == 1) {
            return false;
        }
        if !is_cjk(text[start]) {
            return false;
        }
        let lexicon = self.lexicon();
        for lo in start.saturating_sub(MAX_WORD_LEN)..=start {
            let hi_start = (lo + 2).max(end);
            let hi_end = (lo + MAX_WORD_LEN).min(text.len());
            if hi_start > hi_end {
                continue;
            }
            for (length, terminal) in lexicon.words.walk(&text[lo..], MAX_WORD_LEN) {
                if terminal && lo + length >= hi_start && lo + length <= hi_end {
                    return true;
                }
            }
            for (length, terminal) in lexicon.single_name_compounds.walk(&text[lo..], MAX_WORD_LEN)
            {
                if terminal && lo + length >= hi_start && lo + length <= hi_end {
                    return true;
                }
            }
        }
        false
    }

    pub fn span_inside_known_word(&self, text: &[char], start: usize, end: usize) -> bool {
        if !(start < end && end <= text.len()) {
            return false;
        }
        let lexicon = self.lexicon();
        for left in start.saturating_sub(MAX_WORD_LEN - 1)..=start {
            let right_max = (left + MAX_WORD_LEN).min(text.len());
            if right_max < end {
                continue;
            }
            for (length, terminal) in lexicon.words.walk(&text[left..], MAX_WORD_LEN) {
                let right = left + length;
                if terminal
                    && right >= end
                    && right <= right_max
                    && (left < start || right > end)
                {
                    return true;
                }
            }
        }
        false
    }

    pub fn classify_single_character_mention(
        &self,
        text: &[char],
        start: usize,
        end: usize,
    ) -> u8 {
        if start >= end
            || end - start != 1
            || end > text.len()
            || !is_cjk(text[start])
            || (start > 0 && text[start - 1] == '·')
            || (end < text.len() && text[end] == '·')
        {
            return MENTION_ORDINARY;
        }
        if self.single_character_compound_at(text, start, end) {
            return MENTION_ORDINARY;
        }
        let lexicon = self.lexicon();
        if lexicon.everyday_standalone.contains(&text[start]) {
            return if self.single_character_name_context_ok(text, start, end) {
                MENTION_NAME
            } else {
                MENTION_AMBIGUOUS
            };
        }
        if end < text.len() && is_cjk(text[end]) {
            let right_word = lexicon
                .words
                .walk(&text[end..], MAX_WORD_LEN)
                .any(|(length, terminal)| terminal && length >= 2);
            if self.single_character_name_context_ok(text, start, end)
                || lexicon.particles.contains(&text[end])
                || starts_with_any(text, end, &lexicon.honorifics)
                || right_word
            {
                return MENTION_NAME;
            }
            return MENTION_AMBIGUOUS;
        }
        MENTION_NAME
    }

    pub fn single_character_name_mention_at(
        &self,
        text: &[char],
        start: usize,
        end: usize,
    ) -> bool {
        self.classify_single_character_mention(text, start, end) == MENTION_NAME
    }

    pub fn crosses_cjk_word_boundary(&self, text: &[char], start: usize, end: usize) -> bool {
        if end > text.len() || start >= end || end - start < 2 {
            return false;
        }
        if !text[start..end].iter().all(|&ch| is_cjk(ch)) {
            return false;
        }
        let words = &self.lexicon().words;
        let window_lo = start.saturating_sub(MAX_WORD_LEN);
        let window_hi = (end + MAX_WORD_LEN).min(text.len());
        let mut left = false;
        let mut right = false;
        for index in window_lo..end {
            let limit = MAX_WORD_LEN.min(window_hi - index);
            for (length, terminal) in words.walk(&text[index..], limit) {
                if length < 2 || !terminal {
                    continue;
                }
                let bound = index + length;
                if index < start && start < bound {
                    left = true;
                }
                if index < end && end < bound {
                    right = true;
                }
                if left && right {
                    return true;
                }
            }
        }
        false
    }
}

/// Batch gated span selector: one AC scan, the Python admission rules, then the
/// global longest non-overlapping selection.
pub struct GatedMatcher {
    ac: AhoCorasick,
    patterns: Vec<GatePattern>,
    resources: Arc<GateResources>,
}

impl GatedMatcher {
    pub fn build(patterns: Vec<GatePattern>, resources: Arc<GateResources>) -> Self {
        let ac_patterns = patterns
            .iter()
            .map(|pat| TermPattern::new(pat.surface.clone(), pat.order))
            .collect();
        Self {
            ac: AhoCorasick::build(ac_patterns),
            patterns,
            resources,
        }
    }

    pub fn pattern_count(&self) -> usize {
        self.patterns.len()
    }

    pub fn state_count(&self) -> usize {
        self.ac.state_count()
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
        if text.is_empty() || self.patterns.is_empty() {
            return Vec::new();
        }
        let context: Vec<char> = context_text.chars().collect();
        let gates = Gates::new(&self.resources);

        let want_plural = allow_plural_inflection;

        let mut exact_hits: Vec<(usize, usize, &GatePattern)> = Vec::new();
        let mut nfkc_hits: Vec<(usize, usize, &GatePattern)> = Vec::new();
        let mut plural_hits: Vec<(usize, usize, &GatePattern)> = Vec::new();

        for raw in self.ac.find_all_matches(text) {
            let pat = &self.patterns[raw.pattern_idx];
            match pat.kind {
                KIND_EXACT => exact_hits.push((raw.start, raw.end, pat)),
                KIND_NFKC => {
                    if want_nfkc {
                        match nfkc_filter {
                            Some(filter) if !filter.contains(&pat.gate_text) => {}
                            _ => nfkc_hits.push((raw.start, raw.end, pat)),
                        }
                    }
                }
                KIND_PLURAL => {
                    if want_plural {
                        plural_hits.push((raw.start, raw.end, pat));
                    }
                }
                _ => {}
            }
        }

        let mut spans: Vec<SelectedSpan> = Vec::new();
        for (start, end, pat) in exact_hits {
            if gates.ascii_word_boundaries_ok(&context, context_offset + start, context_offset + end, &pat.span_source)
                && (pat.span_source == pat.official_zh
                    || pat.span_source == pat.official_en
                    || gates.has_latin_word_boundaries(&context, context_offset + start, context_offset + end))
                && (pat.span_source.chars().count() > 1
                    || gates.single_character_name_context_ok(&context, context_offset + start, context_offset + end))
                && !gates.crosses_cjk_word_boundary(&context, context_offset + start, context_offset + end)
            {
                spans.push(SelectedSpan {
                    start,
                    end,
                    order: pat.order,
                    source: pat.span_source.clone(),
                });
            }
        }

        if !nfkc_hits.is_empty() {
            let exact_bounds: HashSet<(usize, usize)> =
                spans.iter().map(|span| (span.start, span.end)).collect();
            for (start, end, pat) in nfkc_hits {
                if exact_bounds.contains(&(start, end)) {
                    continue;
                }
                if gates.ascii_word_boundaries_ok(&context, context_offset + start, context_offset + end, &pat.gate_text)
                    && (pat.gate_text == pat.official_zh
                        || pat.gate_text == pat.official_en
                        || gates.has_latin_word_boundaries(&context, context_offset + start, context_offset + end))
                    && (pat.gate_text.chars().count() > 1
                        || gates.single_character_name_context_ok(&context, context_offset + start, context_offset + end))
                    && !gates.crosses_cjk_word_boundary(&context, context_offset + start, context_offset + end)
                {
                    spans.push(SelectedSpan {
                        start,
                        end,
                        order: pat.order,
                        source: pat.span_source.clone(),
                    });
                }
            }
        }

        if !plural_hits.is_empty() {
            let exact_bounds: HashSet<(usize, usize)> =
                spans.iter().map(|span| (span.start, span.end)).collect();
            for (start, end, pat) in plural_hits {
                if exact_bounds.contains(&(start, end)) {
                    continue;
                }
                if gates.ascii_word_boundaries_ok(&context, context_offset + start, context_offset + end, &pat.span_source)
                    && (pat.gate_text == pat.official_zh
                        || pat.gate_text == pat.official_en
                        || gates.has_latin_word_boundaries(&context, context_offset + start, context_offset + end))
                    && (pat.gate_text.chars().count() > 1
                        || gates.single_character_name_context_ok(&context, context_offset + start, context_offset + end))
                    && !gates.crosses_cjk_word_boundary(&context, context_offset + start, context_offset + end)
                {
                    spans.push(SelectedSpan {
                        start,
                        end,
                        order: pat.order,
                        source: pat.span_source.clone(),
                    });
                }
            }
        }

        if spans.is_empty() {
            return Vec::new();
        }
        spans.sort_by(|a, b| {
            (b.end - b.start)
                .cmp(&(a.end - a.start))
                .then_with(|| a.order.cmp(&b.order))
                .then_with(|| a.start.cmp(&b.start))
                .then_with(|| a.source.cmp(&b.source))
        });
        let mut selected: Vec<SelectedSpan> = Vec::new();
        let mut occupied: Vec<(usize, usize)> = Vec::new();
        for span in spans {
            if occupied
                .iter()
                .any(|&(os, oe)| span.start < oe && os < span.end)
            {
                continue;
            }
            occupied.push((span.start, span.end));
            selected.push(span);
        }
        selected.sort_by_key(|span| span.start);
        selected
    }

    pub fn select_spans_batch(
        &self,
        items: &[BatchItem<'_>],
        allow_plural_inflection: bool,
        want_nfkc: bool,
        nfkc_filter: Option<&HashSet<String>>,
    ) -> Vec<Vec<SelectedSpan>> {
        items
            .iter()
            .map(|item| {
                self.select_spans(
                    item.text,
                    item.context_text,
                    item.context_offset,
                    allow_plural_inflection,
                    want_nfkc,
                    nfkc_filter,
                )
            })
            .collect()
    }
}
