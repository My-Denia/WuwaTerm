//! Aho–Corasick multi-pattern term scanner (`aho-corasick` ContiguousNFA) and
//! shared longest non-overlapping interval selector.
//!
//! Operates in one linear pass over UTF-8 bytes with streaming UTF-8 scalar
//! tracking (zero heap allocation on miss, zero full-text byte-to-scalar table)
//! and projects byte spans back to exact Unicode scalar `[start, end)` half-open
//! intervals matching `wuwaterm.term_matching`.

use std::cmp::{Ordering, Reverse};
use std::collections::{BTreeMap, HashMap};

use aho_corasick::{AhoCorasick as AcEngine, AhoCorasickBuilder, AhoCorasickKind, MatchKind};

use crate::text_spans::{build_byte_to_scalar_map, count_utf8_scalars};

/// Maximum end scalar offset served by the zero-allocation stack bitmap
/// (`64 * 64 = 4096` bits = 512 bytes on stack). Texts up to `65536` scalars
/// use a compact heap bitmap (at most 8 KiB); larger texts use `BTreeMap`.
const BITMAP_WORDS: usize = 64;
const BITMAP_MAX_END: usize = BITMAP_WORDS * 64;
const HEAP_BITMAP_MAX_END: usize = 65536;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TermPattern {
    pub surface: String,
    pub order: usize,
    pub byte_len: usize,
    pub scalar_len: usize,
}

impl TermPattern {
    pub fn new(surface: String, order: usize) -> Self {
        let byte_len = surface.len();
        let scalar_len = count_utf8_scalars(surface.as_bytes());
        Self {
            surface,
            order,
            byte_len,
            scalar_len,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct RawMatch {
    pub start: usize,
    pub end: usize,
    pub order: usize,
    pub pattern_idx: usize,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct ByteScalarMatch {
    pub start_byte: usize,
    pub end_byte: usize,
    pub start_scalar: usize,
    pub end_scalar: usize,
    pub pattern_idx: usize,
}

/// Compact deduplicated `aho-corasick` ContiguousNFA wrapper with a flat CSR
/// payload table mapping each unique surface back to all original pattern
/// indices in insertion order.
#[derive(Debug, Clone)]
pub(crate) struct CompactAhoCorasick {
    engine: Option<AcEngine>,
    surface_scalar_lens: Vec<u32>,
    payload_offsets: Vec<u32>,
    payload_indices: Vec<u32>,
    non_empty_count: usize,
    trie_state_count: usize,
}

fn exact_utf8_trie_state_count(unique_surfaces: &[&str]) -> usize {
    if unique_surfaces.is_empty() {
        return 1;
    }
    let mut sorted: Vec<&[u8]> = unique_surfaces.iter().map(|s| s.as_bytes()).collect();
    sorted.sort_unstable();
    let mut states = 1usize + sorted[0].len();
    for pair in sorted.windows(2) {
        let prev = pair[0];
        let curr = pair[1];
        let lcp = prev
            .iter()
            .zip(curr.iter())
            .take_while(|(a, b)| a == b)
            .count();
        states += curr.len() - lcp;
    }
    states
}

impl CompactAhoCorasick {
    pub(crate) fn build_from_iter<'a, I>(surfaces: I) -> Self
    where
        I: IntoIterator<Item = &'a str>,
    {
        let mut unique_surfaces: Vec<&'a str> = Vec::new();
        let mut unique_map: HashMap<&'a str, usize> = HashMap::new();
        let mut buckets: Vec<Vec<u32>> = Vec::new();
        let mut non_empty_count = 0usize;

        for (pat_idx, surface) in surfaces.into_iter().enumerate() {
            if surface.is_empty() {
                continue;
            }
            non_empty_count += 1;
            if let Some(&uid) = unique_map.get(surface) {
                buckets[uid].push(pat_idx as u32);
            } else {
                let uid = unique_surfaces.len();
                unique_surfaces.push(surface);
                unique_map.insert(surface, uid);
                buckets.push(vec![pat_idx as u32]);
            }
        }

        if unique_surfaces.is_empty() {
            return Self {
                engine: None,
                surface_scalar_lens: Vec::new(),
                payload_offsets: Vec::new(),
                payload_indices: Vec::new(),
                non_empty_count: 0,
                trie_state_count: 1,
            };
        }

        let trie_state_count = exact_utf8_trie_state_count(&unique_surfaces);

        let surface_scalar_lens: Vec<u32> = unique_surfaces
            .iter()
            .map(|s| count_utf8_scalars(s.as_bytes()) as u32)
            .collect();

        let mut payload_offsets = Vec::with_capacity(unique_surfaces.len() + 1);
        let mut payload_indices = Vec::with_capacity(non_empty_count);
        payload_offsets.push(0u32);
        for bucket in buckets {
            payload_indices.extend(bucket);
            payload_offsets.push(payload_indices.len() as u32);
        }

        // MatchKind::Standard + ContiguousNFA preserves exact overlapping and
        // suffix emission order (direct match then failure-chain suffixes).
        // Fall back to default Standard NFA only if a huge pattern table
        // exceeds ContiguousNFA state-ID capacity.
        let engine = AhoCorasickBuilder::new()
            .match_kind(MatchKind::Standard)
            .kind(Some(AhoCorasickKind::ContiguousNFA))
            .build(&unique_surfaces)
            .or_else(|_| {
                AhoCorasickBuilder::new()
                    .match_kind(MatchKind::Standard)
                    .build(&unique_surfaces)
            })
            .expect("aho-corasick Standard NFA build failed");

        Self {
            engine: Some(engine),
            surface_scalar_lens,
            payload_offsets,
            payload_indices,
            non_empty_count,
            trie_state_count,
        }
    }

    #[inline]
    pub(crate) fn is_empty(&self) -> bool {
        self.engine.is_none()
    }

    #[inline]
    pub(crate) fn non_empty_count(&self) -> usize {
        self.non_empty_count
    }

    #[inline]
    pub(crate) fn state_count(&self) -> usize {
        self.trie_state_count
    }

    #[inline]
    pub(crate) fn memory_usage(&self) -> usize {
        self.engine.as_ref().map_or(0, AcEngine::memory_usage)
    }

    /// Stream every overlapping occurrence in `text` with exact UTF-8 byte and
    /// Unicode scalar coordinates, allocating nothing on the heap.
    pub(crate) fn for_each_match<F>(&self, text: &str, mut on_match: F)
    where
        F: FnMut(ByteScalarMatch),
    {
        let Some(engine) = &self.engine else {
            return;
        };
        if text.is_empty() {
            return;
        }
        let bytes = text.as_bytes();
        let mut cursor_byte = 0usize;
        let mut cursor_scalar = 0usize;

        for mat in engine.find_overlapping_iter(text) {
            let end_byte = mat.end();
            let start_byte = mat.start();
            if end_byte > cursor_byte {
                cursor_scalar += count_utf8_scalars(&bytes[cursor_byte..end_byte]);
                cursor_byte = end_byte;
            } else if end_byte < cursor_byte {
                cursor_scalar = count_utf8_scalars(&bytes[..end_byte]);
                cursor_byte = end_byte;
            }
            let uid = mat.pattern().as_usize();
            let end_scalar = cursor_scalar;
            let start_scalar = end_scalar - self.surface_scalar_lens[uid] as usize;
            let lo = self.payload_offsets[uid] as usize;
            let hi = self.payload_offsets[uid + 1] as usize;
            for &pat_idx in &self.payload_indices[lo..hi] {
                on_match(ByteScalarMatch {
                    start_byte,
                    end_byte,
                    start_scalar,
                    end_scalar,
                    pattern_idx: pat_idx as usize,
                });
            }
        }
    }
}

#[derive(Debug, Clone)]
pub struct AhoCorasick {
    patterns: Vec<TermPattern>,
    inner: CompactAhoCorasick,
}

impl AhoCorasick {
    pub fn build(patterns: Vec<TermPattern>) -> Self {
        let inner =
            CompactAhoCorasick::build_from_iter(patterns.iter().map(|p| p.surface.as_str()));
        Self { patterns, inner }
    }

    pub fn from_surfaces<I, S>(surfaces: I) -> Self
    where
        I: IntoIterator<Item = S>,
        S: Into<String>,
    {
        let patterns = surfaces
            .into_iter()
            .enumerate()
            .map(|(order, surface)| TermPattern::new(surface.into(), order))
            .collect();
        Self::build(patterns)
    }

    pub fn patterns(&self) -> &[TermPattern] {
        &self.patterns
    }

    pub fn state_count(&self) -> usize {
        self.inner.state_count()
    }

    pub fn memory_usage(&self) -> usize {
        self.inner.memory_usage()
    }

    /// Find every exact occurrence in `text` (including all overlaps and suffixes),
    /// returning Unicode scalar `[start, end)` spans.
    pub fn find_all_matches(&self, text: &str) -> Vec<RawMatch> {
        if text.is_empty() || self.inner.is_empty() {
            return Vec::new();
        }
        let mut matches = Vec::new();
        self.inner.for_each_match(text, |m| {
            matches.push(RawMatch {
                start: m.start_scalar,
                end: m.end_scalar,
                order: self.patterns[m.pattern_idx].order,
                pattern_idx: m.pattern_idx,
            });
        });
        matches
    }

    /// Scan `text` for all exact occurrences and apply WuwaTerm global longest
    /// non-overlapping interval selection.
    pub fn scan_and_select(&self, text: &str) -> Vec<RawMatch> {
        select_longest_non_overlapping(self.find_all_matches(text), &self.patterns)
    }
}

/// Direct `str::find` per-pattern scan equivalent to `term_matching.py`'s naive baseline.
pub fn find_all_naive(patterns: &[TermPattern], text: &str) -> Vec<RawMatch> {
    let byte_to_scalar = build_byte_to_scalar_map(text);
    let mut matches = Vec::new();
    for (pat_idx, pat) in patterns.iter().enumerate() {
        if pat.surface.is_empty() {
            continue;
        }
        let mut pos = 0usize;
        while let Some(rel) = text[pos..].find(&pat.surface) {
            let start_byte = pos + rel;
            let end_byte = start_byte + pat.byte_len;
            matches.push(RawMatch {
                start: byte_to_scalar[start_byte],
                end: byte_to_scalar[end_byte],
                order: pat.order,
                pattern_idx: pat_idx,
            });
            match text[start_byte..].chars().next() {
                Some(ch) => pos = start_byte + ch.len_utf8(),
                None => break,
            }
        }
    }
    matches
}

#[inline]
fn bitmap_overlaps(words: &[u64], start: usize, end: usize) -> bool {
    debug_assert!(start < end && end <= words.len() * 64);
    let first_word = start >> 6;
    let last_word = (end - 1) >> 6;
    let first_mask = !0u64 << (start & 63);
    let last_mask = !0u64 >> ((64 - (end & 63)) & 63);
    if first_word == last_word {
        return (words[first_word] & first_mask & last_mask) != 0;
    }
    if (words[first_word] & first_mask) != 0 {
        return true;
    }
    for &w in &words[(first_word + 1)..last_word] {
        if w != 0 {
            return true;
        }
    }
    (words[last_word] & last_mask) != 0
}

#[inline]
fn bitmap_mark(words: &mut [u64], start: usize, end: usize) {
    debug_assert!(start < end && end <= words.len() * 64);
    let first_word = start >> 6;
    let last_word = (end - 1) >> 6;
    let first_mask = !0u64 << (start & 63);
    let last_mask = !0u64 >> ((64 - (end & 63)) & 63);
    if first_word == last_word {
        words[first_word] |= first_mask & last_mask;
        return;
    }
    words[first_word] |= first_mask;
    for w in &mut words[(first_word + 1)..last_word] {
        *w = !0u64;
    }
    words[last_word] |= last_mask;
}

/// Shared O(h log h) / stack-and-heap-bitmap greedy non-overlapping interval selector.
///
/// Sorts candidates with `cmp` (preserving WuwaTerm's global priority: length
/// descending -> dictionary order -> start -> surface), accepts each candidate
/// disjoint from previously accepted intervals, and returns selected items
/// ordered by `start`.
pub(crate) fn select_non_overlapping<T, FBounds, FCmp>(
    mut items: Vec<T>,
    bounds: FBounds,
    cmp: FCmp,
) -> Vec<T>
where
    FBounds: Fn(&T) -> (usize, usize),
    FCmp: FnMut(&T, &T) -> Ordering,
{
    if items.is_empty() {
        return items;
    }
    items.sort_by(cmp);
    if items.len() == 1 {
        return items;
    }

    let mut max_end = 0usize;
    let mut has_degenerate = false;
    for item in &items {
        let (start, end) = bounds(item);
        if start >= end {
            has_degenerate = true;
            break;
        }
        if end > max_end {
            max_end = end;
        }
    }

    let mut selected: Vec<T> = Vec::new();
    if !has_degenerate && max_end <= BITMAP_MAX_END {
        let mut words = [0u64; BITMAP_WORDS];
        for item in items {
            let (start, end) = bounds(&item);
            if bitmap_overlaps(&words, start, end) {
                continue;
            }
            bitmap_mark(&mut words, start, end);
            selected.push(item);
        }
    } else if !has_degenerate && max_end <= HEAP_BITMAP_MAX_END {
        let mut words = vec![0u64; (max_end + 63) >> 6];
        for item in items {
            let (start, end) = bounds(&item);
            if bitmap_overlaps(&words, start, end) {
                continue;
            }
            bitmap_mark(&mut words, start, end);
            selected.push(item);
        }
    } else if !has_degenerate {
        let mut occupied: BTreeMap<usize, usize> = BTreeMap::new();
        for item in items {
            let (start, end) = bounds(&item);
            let overlaps_prev = occupied
                .range(..=start)
                .next_back()
                .is_some_and(|(_, &oe)| oe > start);
            if overlaps_prev {
                continue;
            }
            let overlaps_next = occupied
                .range(start..)
                .next()
                .is_some_and(|(&os, _)| os < end);
            if overlaps_next {
                continue;
            }
            occupied.insert(start, end);
            selected.push(item);
        }
    } else {
        let mut occupied: Vec<(usize, usize)> = Vec::new();
        for item in items {
            let (start, end) = bounds(&item);
            if occupied.iter().any(|&(os, oe)| start < oe && os < end) {
                continue;
            }
            occupied.push((start, end));
            selected.push(item);
        }
    }

    selected.sort_by_key(|item| bounds(item).0);
    selected
}

/// Global longest non-overlapping interval selection matching `term_matching.py`.
pub fn select_longest_non_overlapping(
    matches: Vec<RawMatch>,
    patterns: &[TermPattern],
) -> Vec<RawMatch> {
    select_non_overlapping(
        matches,
        |m| (m.start, m.end),
        |a, b| {
            let len_a = a.end.saturating_sub(a.start);
            let len_b = b.end.saturating_sub(b.start);
            Reverse(len_a)
                .cmp(&Reverse(len_b))
                .then_with(|| a.order.cmp(&b.order))
                .then_with(|| a.start.cmp(&b.start))
                .then_with(|| {
                    patterns[a.pattern_idx]
                        .surface
                        .cmp(&patterns[b.pattern_idx].surface)
                })
        },
    )
}
