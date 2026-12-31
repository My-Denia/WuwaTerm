//! Reference `segmentation-v1` (and gap-tolerant `segmentation-v1-gaps`)
//! implementation in pure Rust.
//!
//! Direct port of `wuwaterm.segmentation` (`docs/segmentation-v1.md`) and the
//! Web/Windows gap-tolerant pairing contract (`manuscript-v5`). All offsets are
//! Unicode scalar indices.

use std::error::Error;
use std::fmt;

use crate::text_spans::{
    is_spec_whitespace, paragraph_ranges_chars, segment_core_chars, sentence_ranges_v2_chars,
};

pub const SEGMENTATION_VERSION: &str = "segmentation-v1";
pub const GAP_SEGMENTATION_VERSION: &str = "segmentation-v1-gaps";
pub const SEGMENT_LIMIT: usize = 1800;
pub const HARD_CUT_WINDOW: usize = 200;

pub const STATUS_READY: &str = "ready";
pub const STATUS_NEEDS_MANUAL_SPLIT: &str = "needs_manual_split";
pub const STATUS_UNTRANSLATED: &str = "untranslated";
pub const STATUS_UNPAIRED_TARGET: &str = "unpaired_target";

#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize)]
#[serde(rename_all = "snake_case")]
pub enum PairStatus {
    Ready,
    NeedsManualSplit,
    Untranslated,
    UnpairedTarget,
}

impl PairStatus {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Ready => STATUS_READY,
            Self::NeedsManualSplit => STATUS_NEEDS_MANUAL_SPLIT,
            Self::Untranslated => STATUS_UNTRANSLATED,
            Self::UnpairedTarget => STATUS_UNPAIRED_TARGET,
        }
    }

    pub fn code(self) -> u8 {
        match self {
            Self::Ready => 0,
            Self::NeedsManualSplit => 1,
            Self::Untranslated => 2,
            Self::UnpairedTarget => 3,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Segment {
    pub start: usize,
    pub end: usize,
    pub core_start: usize,
    pub core_end: usize,
    pub hard_cut: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize)]
pub struct Region {
    pub start: usize,
    pub end: usize,
    pub core_start: usize,
    pub core_end: usize,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize)]
pub struct SegmentPair {
    pub index: usize,
    pub status: PairStatus,
    pub hard_cut: bool,
    pub source: Region,
    pub target: Region,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AlignmentSpan {
    pub start: usize,
    pub end: usize,
    pub text: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AlignmentItem {
    pub source: AlignmentSpan,
    pub target: Option<AlignmentSpan>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SegError(pub String);

impl fmt::Display for SegError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl Error for SegError {}

#[inline]
pub fn is_boundary_punctuation(c: char) -> bool {
    matches!(c, '，' | '、' | '；' | '：' | ',' | ';' | ':')
}

#[inline]
pub fn is_natural(c: char) -> bool {
    is_spec_whitespace(c) || is_boundary_punctuation(c)
}

#[inline]
fn core_len(chars: &[char], start: usize, end: usize) -> usize {
    let (a, b) = segment_core_chars(chars, start, end);
    b - a
}

fn sentence_pieces(chars: &[char], start: usize, end: usize) -> Vec<(usize, usize)> {
    let (cs, ce) = segment_core_chars(chars, start, end);
    if cs == ce {
        return vec![(start, end)];
    }
    let mut cuts: Vec<usize> = Vec::new();
    for &(range_start, _) in sentence_ranges_v2_chars(&chars[cs..ce]).iter().skip(1) {
        let mut p = cs + range_start;
        while p < ce && is_spec_whitespace(chars[p]) {
            p += 1;
        }
        let prev = cuts.last().copied().unwrap_or(cs);
        if p < ce && p > prev {
            cuts.push(p);
        }
    }
    let mut out = Vec::with_capacity(cuts.len() + 1);
    let mut prev = start;
    for c in cuts {
        out.push((prev, c));
        prev = c;
    }
    out.push((prev, end));
    out
}

fn hard_cut_point(chars: &[char], pos: usize, limit: usize) -> usize {
    let hi = pos + limit;
    let lo = hi.saturating_sub(HARD_CUT_WINDOW).max(pos + 1);
    for p in (lo..=hi).rev() {
        if is_spec_whitespace(chars[p - 1]) {
            return p;
        }
    }
    for p in (lo..=hi).rev() {
        if is_boundary_punctuation(chars[p - 1]) {
            return p;
        }
    }
    hi
}

fn hard_cut(chars: &[char], start: usize, end: usize, limit: usize) -> Vec<(usize, usize)> {
    let (s, e) = segment_core_chars(chars, start, end);
    let mut cuts: Vec<usize> = Vec::new();
    let mut pos = s;
    while e - pos > limit {
        pos = hard_cut_point(chars, pos, limit);
        cuts.push(pos);
    }
    let mut bounds = Vec::with_capacity(cuts.len() + 2);
    bounds.push(start);
    bounds.extend_from_slice(&cuts);
    bounds.push(end);

    let mut pieces: Vec<(usize, usize)> = Vec::new();
    for w in bounds.windows(2) {
        let (a, b) = (w[0], w[1]);
        if !pieces.is_empty() && core_len(chars, a, b) == 0 {
            let last = pieces.last_mut().expect("non-empty pieces");
            last.1 = b;
        } else {
            pieces.push((a, b));
        }
    }
    pieces
}

fn check_partition(regions: &[(usize, usize)], length: usize, name: &str) {
    let mut pos = 0usize;
    for &(start, end) in regions {
        assert!(
            start == pos && end >= start,
            "{name} regions do not partition the text"
        );
        pos = end;
    }
    assert_eq!(pos, length, "{name} regions do not cover the text");
}

pub fn segment_text(text: &str, limit: usize) -> Vec<Segment> {
    let chars: Vec<char> = text.chars().collect();
    segment_chars(&chars, limit)
}

pub fn segment_chars(chars: &[char], limit: usize) -> Vec<Segment> {
    assert!(limit > 0, "limit must be positive");
    let length = chars.len();
    if length == 0 {
        return Vec::new();
    }
    let paragraphs = paragraph_ranges_chars(chars);
    if paragraphs.is_empty() {
        return vec![Segment {
            start: 0,
            end: length,
            core_start: 0,
            core_end: 0,
            hard_cut: false,
        }];
    }

    let mut units: Vec<(usize, usize, bool)> = Vec::new();
    for (p_start, p_end) in paragraphs {
        if core_len(chars, p_start, p_end) <= limit {
            units.push((p_start, p_end, false));
            continue;
        }
        for (s_start, s_end) in sentence_pieces(chars, p_start, p_end) {
            if core_len(chars, s_start, s_end) <= limit {
                units.push((s_start, s_end, false));
            } else {
                for (h_start, h_end) in hard_cut(chars, s_start, s_end, limit) {
                    units.push((h_start, h_end, true));
                }
            }
        }
    }

    let mut segments: Vec<Segment> = Vec::new();
    let mut cur: Option<Segment> = None;
    for (start, end, hard) in units {
        let (core_start, core_end) = segment_core_chars(chars, start, end);
        let nxt = Segment {
            start,
            end,
            core_start,
            core_end,
            hard_cut: hard,
        };
        match cur {
            None => cur = Some(nxt),
            Some(c) if !c.hard_cut && !nxt.hard_cut && nxt.core_end - c.core_start <= limit => {
                cur = Some(Segment {
                    start: c.start,
                    end: nxt.end,
                    core_start: c.core_start,
                    core_end: nxt.core_end,
                    hard_cut: false,
                });
            }
            Some(c) => {
                segments.push(c);
                cur = Some(nxt);
            }
        }
    }
    if let Some(c) = cur {
        segments.push(c);
    }

    let bounds: Vec<(usize, usize)> = segments.iter().map(|s| (s.start, s.end)).collect();
    check_partition(&bounds, length, "segment");
    segments
}

#[derive(Debug, Clone, Copy)]
struct RawPair {
    status: PairStatus,
    hard_cut: bool,
    s_start: usize,
    s_end: usize,
    t_start: usize,
    t_end: usize,
}

fn coerce_span(
    name: &str,
    span: &AlignmentSpan,
    chars: &[char],
) -> Result<(usize, usize), SegError> {
    if span.start >= span.end || span.end > chars.len() {
        return Err(SegError(format!("{name} span is out of bounds")));
    }
    if span
        .text
        .chars()
        .ne(chars[span.start..span.end].iter().copied())
    {
        return Err(SegError(format!(
            "{name} span text does not match the text"
        )));
    }
    Ok((span.start, span.end))
}

#[inline]
fn has_non_ws(chars: &[char], start: usize, end: usize) -> bool {
    chars[start..end].iter().any(|&ch| !is_spec_whitespace(ch))
}

type SpanBounds = (usize, usize);
type AlignmentSpanLists = (Vec<SpanBounds>, Vec<Option<SpanBounds>>);

fn alignment_spans(
    src_chars: &[char],
    tgt_chars: &[char],
    alignments: &[AlignmentItem],
) -> Result<AlignmentSpanLists, SegError> {
    let mut src_spans: Vec<SpanBounds> = Vec::with_capacity(alignments.len());
    let mut tgt_spans: Vec<Option<SpanBounds>> = Vec::with_capacity(alignments.len());
    let mut prev_s = 0usize;
    let mut prev_t = 0usize;

    for item in alignments {
        let s_span = coerce_span("source", &item.source, src_chars)?;
        let t_span = match &item.target {
            None => None,
            Some(ts) => Some(coerce_span("target", ts, tgt_chars)?),
        };
        if s_span.0 < prev_s {
            return Err(SegError(
                "source spans are out of order or overlap".to_string(),
            ));
        }
        prev_s = s_span.1;
        if let Some(ts) = t_span {
            if ts.0 < prev_t {
                return Err(SegError(
                    "target spans are out of order or overlap".to_string(),
                ));
            }
            prev_t = ts.1;
        }
        src_spans.push(s_span);
        tgt_spans.push(t_span);
    }
    Ok((src_spans, tgt_spans))
}

fn spans_leave_gaps(
    src_chars: &[char],
    tgt_chars: &[char],
    src_spans: &[SpanBounds],
    tgt_spans: &[Option<SpanBounds>],
) -> bool {
    let mut pos = 0usize;
    for &(start, end) in src_spans {
        if has_non_ws(src_chars, pos, start) {
            return true;
        }
        pos = end;
    }
    if has_non_ws(src_chars, pos, src_chars.len()) {
        return true;
    }

    pos = 0;
    for &t_span in tgt_spans {
        let Some((start, end)) = t_span else {
            continue;
        };
        if has_non_ws(tgt_chars, pos, start) {
            return true;
        }
        pos = end;
    }
    has_non_ws(tgt_chars, pos, tgt_chars.len())
}

fn build_aligned_regions(
    src_len: usize,
    tgt_len: usize,
    src_spans: &[SpanBounds],
    tgt_spans: &[Option<SpanBounds>],
) -> Vec<(usize, usize, usize, usize)> {
    let n = src_spans.len();
    let mut s_bounds = Vec::with_capacity(n + 1);
    s_bounds.push(0usize);
    for span in src_spans.iter().skip(1) {
        s_bounds.push(span.0);
    }
    s_bounds.push(src_len);

    let mut t_bounds = vec![0usize; n + 1];
    t_bounds[n] = tgt_len;
    for i in (1..n).rev() {
        t_bounds[i] = match tgt_spans[i] {
            Some((start, _)) => start,
            None => t_bounds[i + 1],
        };
    }

    (0..n)
        .map(|i| (s_bounds[i], s_bounds[i + 1], t_bounds[i], t_bounds[i + 1]))
        .collect()
}

fn alignment_region_pairs(
    src_chars: &[char],
    tgt_chars: &[char],
    alignments: &[AlignmentItem],
) -> Result<Option<Vec<(usize, usize, usize, usize)>>, SegError> {
    let (src_spans, tgt_spans) = alignment_spans(src_chars, tgt_chars, alignments)?;
    if spans_leave_gaps(src_chars, tgt_chars, &src_spans, &tgt_spans) {
        return Ok(None);
    }
    Ok(Some(build_aligned_regions(
        src_chars.len(),
        tgt_chars.len(),
        &src_spans,
        &tgt_spans,
    )))
}

fn drop_empty_pairs(
    src_chars: &[char],
    tgt_chars: &[char],
    regions: &[(usize, usize, usize, usize)],
) -> Vec<(usize, usize, usize, usize)> {
    let kept: Vec<(usize, usize, usize, usize)> = regions
        .iter()
        .copied()
        .filter(|&(ss, se, ts, te)| {
            core_len(src_chars, ss, se) > 0 || core_len(tgt_chars, ts, te) > 0
        })
        .collect();

    let mut out = Vec::with_capacity(kept.len());
    for (k, &r) in kept.iter().enumerate() {
        let s_start = if k == 0 { 0 } else { r.0 };
        let t_start = if k == 0 { 0 } else { r.2 };
        let (s_end, t_end) = if k + 1 < kept.len() {
            (kept[k + 1].0, kept[k + 1].2)
        } else {
            (src_chars.len(), tgt_chars.len())
        };
        out.push((s_start, s_end, t_start, t_end));
    }
    out
}

#[inline]
fn proportional_cut_target(a: usize, n: usize, i: usize, k: usize) -> usize {
    a + (((i as u128) * (n as u128)) / (k as u128)) as usize
}

fn fallback_cuts(chars: &[char], a: usize, b: usize, k: usize) -> Option<Vec<usize>> {
    let mut cuts = Vec::with_capacity(k.saturating_sub(1));
    let mut prev = a;
    let n = b - a;
    for i in 1..k {
        let t_i = proportional_cut_target(a, n, i, k);
        let mut found = None;
        for d in 0..=HARD_CUT_WINDOW {
            for cand in [t_i.checked_sub(d), t_i.checked_add(d)]
                .into_iter()
                .flatten()
            {
                if a < cand && cand < b && cand > prev && is_natural(chars[cand - 1]) {
                    found = Some(cand);
                    break;
                }
            }
            if found.is_some() {
                break;
            }
        }
        let p = found?;
        cuts.push(p);
        prev = p;
    }
    Some(cuts)
}

fn fallback_pairs(
    src_chars: &[char],
    tgt_chars: &[char],
    s_range: (usize, usize),
    t_range: (usize, usize),
    limit: usize,
) -> Vec<RawPair> {
    let (s_a, s_b) = segment_core_chars(src_chars, s_range.0, s_range.1);
    let (t_a, t_b) = segment_core_chars(tgt_chars, t_range.0, t_range.1);
    let k = (s_b - s_a).div_ceil(limit).max((t_b - t_a).div_ceil(limit));
    let manual = || {
        vec![RawPair {
            status: PairStatus::NeedsManualSplit,
            hard_cut: false,
            s_start: s_range.0,
            s_end: s_range.1,
            t_start: t_range.0,
            t_end: t_range.1,
        }]
    };
    let (Some(s_cuts), Some(t_cuts)) = (
        fallback_cuts(src_chars, s_a, s_b, k),
        fallback_cuts(tgt_chars, t_a, t_b, k),
    ) else {
        return manual();
    };
    let mut s_bounds = Vec::with_capacity(s_cuts.len() + 2);
    s_bounds.push(s_range.0);
    s_bounds.extend_from_slice(&s_cuts);
    s_bounds.push(s_range.1);

    let mut t_bounds = Vec::with_capacity(t_cuts.len() + 2);
    t_bounds.push(t_range.0);
    t_bounds.extend_from_slice(&t_cuts);
    t_bounds.push(t_range.1);

    let mut pairs = Vec::with_capacity(k);
    for i in 0..k {
        let s_piece = (s_bounds[i], s_bounds[i + 1]);
        let t_piece = (t_bounds[i], t_bounds[i + 1]);
        let s_len = core_len(src_chars, s_piece.0, s_piece.1);
        let t_len = core_len(tgt_chars, t_piece.0, t_piece.1);
        if !(0 < s_len && s_len <= limit && 0 < t_len && t_len <= limit) {
            return manual();
        }
        pairs.push(RawPair {
            status: PairStatus::Ready,
            hard_cut: true,
            s_start: s_piece.0,
            s_end: s_piece.1,
            t_start: t_piece.0,
            t_end: t_piece.1,
        });
    }
    pairs
}

fn classify_region_pair(
    src_chars: &[char],
    tgt_chars: &[char],
    r: (usize, usize, usize, usize),
    limit: usize,
    aligned: bool,
) -> Vec<RawPair> {
    let (s_start, s_end, t_start, t_end) = r;
    let s_len = core_len(src_chars, s_start, s_end);
    let t_len = core_len(tgt_chars, t_start, t_end);
    if s_len > 0 && t_len == 0 {
        return vec![RawPair {
            status: PairStatus::Untranslated,
            hard_cut: false,
            s_start,
            s_end,
            t_start,
            t_end,
        }];
    }
    if t_len > 0 && s_len == 0 {
        return vec![RawPair {
            status: PairStatus::UnpairedTarget,
            hard_cut: false,
            s_start,
            s_end,
            t_start,
            t_end,
        }];
    }
    if s_len <= limit && t_len <= limit {
        return vec![RawPair {
            status: PairStatus::Ready,
            hard_cut: false,
            s_start,
            s_end,
            t_start,
            t_end,
        }];
    }
    if !aligned {
        return vec![RawPair {
            status: PairStatus::NeedsManualSplit,
            hard_cut: false,
            s_start,
            s_end,
            t_start,
            t_end,
        }];
    }
    let s_sents = sentence_pieces(src_chars, s_start, s_end);
    let t_sents = sentence_pieces(tgt_chars, t_start, t_end);
    if s_sents.len() != t_sents.len() {
        return vec![RawPair {
            status: PairStatus::NeedsManualSplit,
            hard_cut: false,
            s_start,
            s_end,
            t_start,
            t_end,
        }];
    }
    let mut pairs = Vec::with_capacity(s_sents.len());
    for (s_piece, t_piece) in s_sents.into_iter().zip(t_sents.into_iter()) {
        if core_len(src_chars, s_piece.0, s_piece.1) <= limit
            && core_len(tgt_chars, t_piece.0, t_piece.1) <= limit
        {
            pairs.push(RawPair {
                status: PairStatus::Ready,
                hard_cut: false,
                s_start: s_piece.0,
                s_end: s_piece.1,
                t_start: t_piece.0,
                t_end: t_piece.1,
            });
        } else {
            pairs.extend(fallback_pairs(
                src_chars, tgt_chars, s_piece, t_piece, limit,
            ));
        }
    }
    pairs
}

fn validate_pairs(src_len: usize, tgt_len: usize, pairs: &[SegmentPair], limit: usize) {
    for pair in pairs {
        if pair.status != PairStatus::Ready {
            continue;
        }
        for region in [pair.source, pair.target] {
            let len = region.core_end - region.core_start;
            assert!(
                len > 0 && len <= limit,
                "ready pair core is empty or over the limit"
            );
        }
    }
    let s_bounds: Vec<(usize, usize)> = pairs
        .iter()
        .map(|p| (p.source.start, p.source.end))
        .collect();
    let t_bounds: Vec<(usize, usize)> = pairs
        .iter()
        .map(|p| (p.target.start, p.target.end))
        .collect();
    check_partition(&s_bounds, src_len, "source");
    check_partition(&t_bounds, tgt_len, "target");
}

fn finish_pairs(
    src_chars: &[char],
    tgt_chars: &[char],
    pairs: Vec<RawPair>,
    limit: usize,
    merge: bool,
    rows: &[SpanBounds],
) -> Vec<SegmentPair> {
    let mut merged: Vec<RawPair> = Vec::with_capacity(pairs.len());
    let mut window_end = usize::MAX;
    for pair in pairs {
        if merge
            && let Some(prev) = merged.last_mut()
            && prev.status == PairStatus::Ready
            && pair.status == PairStatus::Ready
            && !prev.hard_cut
            && !pair.hard_cut
        {
            let (s_a, _) = segment_core_chars(src_chars, prev.s_start, prev.s_end);
            let (_, s_b) = segment_core_chars(src_chars, pair.s_start, pair.s_end);
            let (t_a, _) = segment_core_chars(tgt_chars, prev.t_start, prev.t_end);
            let (_, t_b) = segment_core_chars(tgt_chars, pair.t_start, pair.t_end);
            if s_b <= window_end && s_b - s_a <= limit && t_b - t_a <= limit {
                prev.s_end = pair.s_end;
                prev.t_end = pair.t_end;
                continue;
            }
        }
        // A long unit can yield hundreds of sentence fragments. Only
        // document rows count against the API's alignment budget.
        if merge && rows.len() > crate::formats::MAX_AUTO_ALIGNMENTS {
            let first = rows.partition_point(|row| row.1 <= pair.s_start);
            window_end = rows
                .get(first + crate::formats::MAX_AUTO_ALIGNMENTS)
                .map_or(usize::MAX, |row| row.0);
        }
        merged.push(pair);
    }

    let result: Vec<SegmentPair> = merged
        .into_iter()
        .enumerate()
        .map(|(index, p)| {
            let (s_cs, s_ce) = segment_core_chars(src_chars, p.s_start, p.s_end);
            let (t_cs, t_ce) = segment_core_chars(tgt_chars, p.t_start, p.t_end);
            SegmentPair {
                index,
                status: p.status,
                hard_cut: p.hard_cut,
                source: Region {
                    start: p.s_start,
                    end: p.s_end,
                    core_start: s_cs,
                    core_end: s_ce,
                },
                target: Region {
                    start: p.t_start,
                    end: p.t_end,
                    core_start: t_cs,
                    core_end: t_ce,
                },
            }
        })
        .collect();

    validate_pairs(src_chars.len(), tgt_chars.len(), &result, limit);
    result
}

pub fn pair_segments(
    source: &str,
    target: &str,
    limit: usize,
    alignments: Option<&[AlignmentItem]>,
) -> Result<Vec<SegmentPair>, SegError> {
    let src_chars: Vec<char> = source.chars().collect();
    let tgt_chars: Vec<char> = target.chars().collect();
    pair_chars(&src_chars, &tgt_chars, limit, alignments)
}

pub fn pair_chars(
    src_chars: &[char],
    tgt_chars: &[char],
    limit: usize,
    alignments: Option<&[AlignmentItem]>,
) -> Result<Vec<SegmentPair>, SegError> {
    if limit == 0 {
        return Err(SegError("limit must be positive".to_string()));
    }
    let non_empty_alignments = alignments.filter(|a| !a.is_empty());

    if !has_non_ws(src_chars, 0, src_chars.len()) && !has_non_ws(tgt_chars, 0, tgt_chars.len()) {
        if let Some(a) = non_empty_alignments {
            let _ = alignment_region_pairs(src_chars, tgt_chars, a)?;
        }
        return Ok(Vec::new());
    }

    let whole = (0, src_chars.len(), 0, tgt_chars.len());
    let mut pairs: Vec<RawPair> = Vec::new();
    if let Some(a) = non_empty_alignments {
        match alignment_region_pairs(src_chars, tgt_chars, a)? {
            None => {
                pairs.push(RawPair {
                    status: PairStatus::NeedsManualSplit,
                    hard_cut: false,
                    s_start: whole.0,
                    s_end: whole.1,
                    t_start: whole.2,
                    t_end: whole.3,
                });
            }
            Some(regions) => {
                for r in drop_empty_pairs(src_chars, tgt_chars, &regions) {
                    pairs.extend(classify_region_pair(src_chars, tgt_chars, r, limit, true));
                }
            }
        }
    } else {
        let s_paras = paragraph_ranges_chars(src_chars);
        let t_paras = paragraph_ranges_chars(tgt_chars);
        if !s_paras.is_empty() && s_paras.len() == t_paras.len() {
            for ((a, b), (c, d)) in s_paras.into_iter().zip(t_paras.into_iter()) {
                pairs.extend(classify_region_pair(
                    src_chars,
                    tgt_chars,
                    (a, b, c, d),
                    limit,
                    true,
                ));
            }
        } else {
            pairs = classify_region_pair(src_chars, tgt_chars, whole, limit, false);
        }
    }

    Ok(finish_pairs(src_chars, tgt_chars, pairs, limit, true, &[]))
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum GapItemKind {
    Aligned,
    Gap,
}

#[derive(Debug, Clone, Copy)]
struct GapItem {
    kind: GapItemKind,
    s: Option<SpanBounds>,
    t: Option<SpanBounds>,
}

#[inline]
fn gap_extent(chars: &[char], start: usize, end: usize) -> Option<SpanBounds> {
    has_non_ws(chars, start, end).then(|| segment_core_chars(chars, start, end))
}

fn gap_items(
    src_len: usize,
    tgt_len: usize,
    source: impl Fn(usize, usize) -> Option<SpanBounds>,
    target: impl Fn(usize, usize) -> Option<SpanBounds>,
    src_spans: &[SpanBounds],
    tgt_spans: &[Option<SpanBounds>],
) -> Vec<GapItem> {
    let n = src_spans.len();
    let mut items: Vec<GapItem> = Vec::new();
    let source_gap = |k: usize| -> Option<SpanBounds> {
        let from = if k > 0 { src_spans[k - 1].1 } else { 0 };
        let to = if k < n { src_spans[k].0 } else { src_len };
        source(from, to)
    };
    let anchors: Vec<usize> = tgt_spans
        .iter()
        .enumerate()
        .filter_map(|(i, span)| span.map(|_| i))
        .collect();

    let mut prev: Option<usize> = None;
    for b in anchors.into_iter().chain(std::iter::once(n)) {
        let t_from = match prev {
            Some(p) => tgt_spans[p].expect("anchor has target").1,
            None => 0,
        };
        let t_to = if b < n {
            tgt_spans[b].expect("anchor has target").0
        } else {
            tgt_len
        };
        let t_gap = target(t_from, t_to);
        let slot_start = prev.map_or(0, |p| p + 1);
        let null_targets = b - slot_start;
        let source_gaps: Vec<usize> = (slot_start..=b)
            .filter(|&k| source_gap(k).is_some())
            .collect();

        if t_gap.is_none() {
            for k in slot_start..=b {
                if let Some(gap) = source_gap(k) {
                    items.push(GapItem {
                        kind: GapItemKind::Gap,
                        s: Some(gap),
                        t: None,
                    });
                }
                if k < b {
                    items.push(GapItem {
                        kind: GapItemKind::Aligned,
                        s: Some(src_spans[k]),
                        t: None,
                    });
                }
            }
        } else if null_targets == 0 && source_gaps.len() <= 1 {
            let s_ext = source_gaps.first().and_then(|&k| source_gap(k));
            items.push(GapItem {
                kind: GapItemKind::Gap,
                s: s_ext,
                t: t_gap,
            });
        } else {
            let s_from = match prev {
                Some(p) => src_spans[p].1,
                None => 0,
            };
            let s_to = if b < n { src_spans[b].0 } else { src_len };
            items.push(GapItem {
                kind: GapItemKind::Gap,
                s: source(s_from, s_to),
                t: t_gap,
            });
        }

        if b < n {
            items.push(GapItem {
                kind: GapItemKind::Aligned,
                s: Some(src_spans[b]),
                t: tgt_spans[b],
            });
        }
        prev = Some(b);
    }
    items
}

/// Gap-tolerant bilingual pairing (`manuscript-v5` Web & Windows contract).
///
/// Without explicit alignments, or when alignments cover every non-WS scalar,
/// returns `(pair_segments(...), SEGMENTATION_VERSION)`. When alignments leave
/// uncovered text, preserves aligned regions and turns uncovered stretches into
/// gap regions labeled `GAP_SEGMENTATION_VERSION` (`needs_manual_split`,
/// `untranslated`, or `unpaired_target`; never `ready`).
pub fn pair_segments_with_gaps(
    source: &str,
    target: &str,
    limit: usize,
    alignments: Option<&[AlignmentItem]>,
) -> Result<(Vec<SegmentPair>, &'static str), SegError> {
    let src_chars: Vec<char> = source.chars().collect();
    let tgt_chars: Vec<char> = target.chars().collect();
    pair_chars_with_gaps(&src_chars, &tgt_chars, limit, alignments)
}

pub fn pair_chars_with_gaps(
    src_chars: &[char],
    tgt_chars: &[char],
    limit: usize,
    alignments: Option<&[AlignmentItem]>,
) -> Result<(Vec<SegmentPair>, &'static str), SegError> {
    if limit == 0 {
        return Err(SegError("limit must be positive".to_string()));
    }
    let non_empty_alignments = alignments.filter(|a| !a.is_empty());
    let Some(a) = non_empty_alignments else {
        return Ok((
            pair_chars(src_chars, tgt_chars, limit, None)?,
            SEGMENTATION_VERSION,
        ));
    };
    if !has_non_ws(src_chars, 0, src_chars.len()) && !has_non_ws(tgt_chars, 0, tgt_chars.len()) {
        let _ = alignment_spans(src_chars, tgt_chars, a)?;
        return Ok((Vec::new(), SEGMENTATION_VERSION));
    }

    let (src_spans, tgt_spans) = alignment_spans(src_chars, tgt_chars, a)?;
    if !spans_leave_gaps(src_chars, tgt_chars, &src_spans, &tgt_spans) {
        let regions =
            build_aligned_regions(src_chars.len(), tgt_chars.len(), &src_spans, &tgt_spans);
        let mut pairs: Vec<RawPair> = Vec::new();
        for r in drop_empty_pairs(src_chars, tgt_chars, &regions) {
            pairs.extend(classify_region_pair(src_chars, tgt_chars, r, limit, true));
        }
        return Ok((
            finish_pairs(src_chars, tgt_chars, pairs, limit, true, &[]),
            SEGMENTATION_VERSION,
        ));
    }

    Ok(pair_regions(
        src_chars,
        tgt_chars,
        &src_spans,
        &tgt_spans,
        limit,
        true,
        &[],
    ))
}

/// A known translation unit can be larger than a single review request.
/// Prefer paragraph or line cuts with support on both sides, then the
/// ordinary sentence splitter. Approximate cuts never become unit identities.
fn review_region(
    s: &[char],
    t: &[char],
    r: (usize, usize, usize, usize),
    limit: usize,
) -> Vec<RawPair> {
    let (a, b, x, y) = r;
    let mut pairs = classify_region_pair(s, t, r, limit, true);
    if !pairs
        .iter()
        .any(|p| p.status == PairStatus::NeedsManualSplit || p.hard_cut)
    {
        return pairs;
    }
    let lines = |text: &[char]| {
        let mut out = vec![];
        let mut start = 0;
        let mut gap = false;
        for (i, &c) in text.iter().enumerate() {
            if matches!(c, '\n' | '\r') {
                gap = true
            }
            if !is_spec_whitespace(c) && gap {
                if has_non_ws(text, start, i) {
                    out.push((start, i));
                    start = i
                }
                gap = false;
            }
        }
        out.push((start, text.len()));
        out
    };
    for lines_only in [false, true] {
        let split = |chars: &[char]| {
            if lines_only {
                lines(chars)
            } else {
                paragraph_ranges_chars(chars)
            }
        };
        let left = split(&s[a..b]);
        let right = split(&t[x..y]);
        if left.len() > 1 && left.len() == right.len() {
            pairs.clear();
            for ((i, j), (k, l)) in left.into_iter().zip(right) {
                let part = (a + i, a + j, x + k, x + l);
                let more = classify_region_pair(s, t, part, limit, true);
                if more
                    .iter()
                    .any(|p| p.status == PairStatus::NeedsManualSplit)
                {
                    pairs.extend(fallback_pairs(
                        s,
                        t,
                        (part.0, part.1),
                        (part.2, part.3),
                        limit,
                    ));
                } else {
                    pairs.extend(more)
                }
            }
            return pairs;
        }
    }
    if pairs
        .iter()
        .any(|p| p.status == PairStatus::NeedsManualSplit)
    {
        return fallback_pairs(s, t, (a, b), (x, y), limit);
    }
    pairs
}

pub(crate) type ReviewBounds = (usize, usize, usize, usize);

pub(crate) fn review_bounds(
    src_len: usize,
    tgt_len: usize,
    source: impl Fn(usize, usize) -> Option<SpanBounds>,
    target: impl Fn(usize, usize) -> Option<SpanBounds>,
    src_spans: &[SpanBounds],
    tgt_spans: &[Option<SpanBounds>],
) -> (Vec<(bool, ReviewBounds)>, &'static str) {
    let items = gap_items(src_len, tgt_len, &source, &target, src_spans, tgt_spans);
    let m = items.len();
    let build_bounds = |extract: fn(&GapItem) -> Option<SpanBounds>, length: usize| -> Vec<usize> {
        let mut out = vec![0usize; m + 1];
        out[m] = length;
        for i in (1..m).rev() {
            out[i] = match extract(&items[i]) {
                Some((start, _)) => start,
                None => out[i + 1],
            };
        }
        out
    };
    let s_b = build_bounds(|it| it.s, src_len);
    let t_b = build_bounds(|it| it.t, tgt_len);

    let kept: Vec<(GapItemKind, (usize, usize, usize, usize))> = (0..m)
        .map(|i| (items[i].kind, (s_b[i], s_b[i + 1], t_b[i], t_b[i + 1])))
        .filter(|&(_, r)| source(r.0, r.1).is_some() || target(r.2, r.3).is_some())
        .collect();

    let mut regions = Vec::new();
    for (k, &(kind, r)) in kept.iter().enumerate() {
        let last = k + 1 >= kept.len();
        let region = (
            if k == 0 { 0 } else { r.0 },
            if last { src_len } else { kept[k + 1].1.0 },
            if k == 0 { 0 } else { r.2 },
            if last { tgt_len } else { kept[k + 1].1.2 },
        );
        regions.push((kind == GapItemKind::Aligned, region));
    }
    let version = if items.iter().any(|item| item.kind == GapItemKind::Gap) {
        GAP_SEGMENTATION_VERSION
    } else {
        SEGMENTATION_VERSION
    };
    (regions, version)
}

pub(crate) fn review_fragments(
    s: &[char],
    t: &[char],
    limit: usize,
    trusted: bool,
) -> Vec<SegmentPair> {
    let r = (0, s.len(), 0, t.len());
    let raw = if trusted {
        review_region(s, t, r, limit)
    } else {
        classify_region_pair(s, t, r, limit, true)
    };
    finish_pairs(s, t, raw, limit, false, &[])
}

/// Shared partition for legacy explicit alignments and live documents.
/// Known and crossed ranges are in source order. A crossed region remains
/// one unsendable block for review even when the user paired it exactly.
pub(crate) fn pair_regions(
    src_chars: &[char],
    tgt_chars: &[char],
    src_spans: &[SpanBounds],
    tgt_spans: &[Option<SpanBounds>],
    limit: usize,
    merge: bool,
    decisions: &[(bool, bool)],
) -> (Vec<SegmentPair>, &'static str) {
    if !has_non_ws(src_chars, 0, src_chars.len()) && !has_non_ws(tgt_chars, 0, tgt_chars.len()) {
        return (Vec::new(), SEGMENTATION_VERSION);
    }
    let (regions, version) = review_bounds(
        src_chars.len(),
        tgt_chars.len(),
        |a, b| gap_extent(src_chars, a, b),
        |a, b| gap_extent(tgt_chars, a, b),
        src_spans,
        tgt_spans,
    );
    let mut pairs = Vec::new();
    for (aligned, region) in regions {
        if aligned {
            let index = src_spans.partition_point(|span| span.1 <= region.0);
            match decisions.get(index) {
                Some((_, true)) => {}
                Some((true, false)) => {
                    pairs.extend(review_region(src_chars, tgt_chars, region, limit));
                    continue;
                }
                _ => {
                    pairs.extend(classify_region_pair(
                        src_chars, tgt_chars, region, limit, true,
                    ));
                    continue;
                }
            }
        }
        let s_len = core_len(src_chars, region.0, region.1);
        let t_len = core_len(tgt_chars, region.2, region.3);
        let status = if s_len > 0 && t_len > 0 {
            PairStatus::NeedsManualSplit
        } else if s_len > 0 {
            PairStatus::Untranslated
        } else {
            PairStatus::UnpairedTarget
        };
        pairs.push(RawPair {
            status,
            hard_cut: false,
            s_start: region.0,
            s_end: region.1,
            t_start: region.2,
            t_end: region.3,
        });
    }

    (
        finish_pairs(
            src_chars,
            tgt_chars,
            pairs,
            limit,
            merge,
            if decisions.is_empty() { &[] } else { src_spans },
        ),
        version,
    )
}

fn split_at(
    chars: &[char],
    start: usize,
    end: usize,
    limit: usize,
) -> impl Iterator<Item = Segment> {
    segment_chars(&chars[start..end], limit)
        .into_iter()
        .map(move |s| Segment {
            start: start + s.start,
            end: start + s.end,
            core_start: start + s.core_start,
            core_end: start + s.core_end,
            hard_cut: s.hard_cut,
        })
}

fn piece(chars: &[char], start: usize, end: usize, hard_cut: bool) -> Segment {
    let (core_start, core_end) = segment_core_chars(chars, start, end);
    // Historical blank units record the insertion point after all whitespace.
    let at = if !hard_cut && core_start == core_end {
        end
    } else {
        core_start
    };
    Segment {
        start,
        end,
        core_start: at,
        core_end: core_end.max(at),
        hard_cut,
    }
}

// A cut owns tags on its right. EOF tags belong to the final character.
fn append_scope(
    units: &mut Vec<Segment>,
    chars: &[char],
    range: std::ops::Range<usize>,
    tags: &[usize],
    limit: usize,
    cap: usize,
) {
    let mut i = tags.partition_point(|&at| at < range.start);
    let segments = split_at(chars, range.start, range.end, limit);
    if i == tags.len() {
        units.extend(segments);
        return;
    }
    for unit in segments {
        let mut start = unit.start;
        let mut used = 0;
        while i < tags.len() && (tags[i] < unit.end || unit.end == chars.len()) {
            let at = tags[i];
            let first = i;
            while i < tags.len() && tags[i] == at {
                i += 1;
            }
            let count = i - first;
            if used + count > cap {
                let cut = if count <= cap {
                    at.min(unit.end - 1)
                } else {
                    at
                };
                if start < cut && cut < unit.end {
                    units.push(piece(chars, start, cut, true));
                    start = cut;
                }
                used = 0;
            }
            if count <= cap {
                used += count;
            }
        }
        units.push(if start == unit.start {
            unit
        } else {
            piece(chars, start, unit.end, true)
        });
    }
}

/// Scalar positions are relative to the entire manuscript, even after a scope edit.
pub fn plan_document(
    source: &str,
    scopes: &[(i64, i64)],
    done: &[(i64, i64)],
    tags: &[usize],
    limit: usize,
    cap: usize,
) -> Result<(Vec<Segment>, Vec<usize>), &'static str> {
    let chars: Vec<_> = source.chars().collect();
    if limit == 0
        || cap == 0
        || !tags.is_sorted()
        || tags.last().is_some_and(|&at| at > chars.len())
    {
        return Err("invalid_structures");
    }
    let mut units = Vec::new();
    let mut cursor = 0;
    let mut prior = 0;
    for &(lo, hi) in scopes {
        let a = usize::try_from(lo).map_err(|_| "invalid_scope")?;
        let b = usize::try_from(hi).map_err(|_| "invalid_scope")?;
        if a < cursor || a >= b || b > chars.len() {
            return Err("invalid_scope");
        }

        // Starting inside a hard-cut sentence can make its last fragment
        // merge with the next paragraph. Replay just the adjoining history
        // back to the previous scope or a gap. Accept its cuts only when
        // every completed unit is reproduced exactly, including tag splits.
        while prior < done.len() && done[prior].1 <= lo {
            prior += 1;
        }
        let (mut first, mut start) = (prior, a);
        while first > 0 {
            let (x, y) = done[first - 1];
            if y != start as i64 || x < cursor as i64 || x >= y {
                break;
            }
            first -= 1;
            start = x as usize;
        }
        let old_len = units.len();
        append_scope(&mut units, &chars, start..b, tags, limit, cap);
        if start != a
            && !units[old_len..]
                .iter()
                .take(prior - first)
                .map(|u| (u.start as i64, u.end as i64))
                .eq(done[first..prior].iter().copied())
        {
            // A manual selection or an edited passage keeps its own limits.
            units.truncate(old_len);
            append_scope(&mut units, &chars, a..b, tags, limit, cap);
        }
        cursor = b;
    }

    // Merge in source order, directly from segments to the context table.
    // Only exact completed ranges can remove work from the queue.
    let mut table = Vec::with_capacity(units.len());
    let mut pending = Vec::new();
    let mut append = |unit: Segment, translate: bool| {
        let pos = table.last().map_or(0, |s: &Segment| s.end);
        if chars[pos..unit.start]
            .iter()
            .any(|&c| !is_spec_whitespace(c))
        {
            table.extend(split_at(&chars, pos, unit.start, SEGMENT_LIMIT));
        }
        if translate {
            pending.push(unit.start);
        }
        table.push(unit);
    };
    let mut queue = units.into_iter().peekable();
    cursor = 0;
    for &(lo, hi) in done {
        let start = usize::try_from(lo).map_err(|_| "done_misaligned")?;
        let end = usize::try_from(hi).map_err(|_| "done_misaligned")?;
        if start < cursor || start >= end || end > chars.len() {
            return Err("done_misaligned");
        }
        cursor = end;
        while let Some(unit) = queue.next_if(|u| u.end <= start) {
            append(unit, true);
        }
        let finished = match queue.next_if(|u| u.start < end) {
            Some(u) if (u.start, u.end) == (start, end) => u,
            Some(_) => return Err("done_misaligned"),
            None => piece(&chars, start, end, false),
        };
        append(finished, false);
    }
    for unit in queue {
        append(unit, true);
    }
    let end = table.last().map_or(0, |s| s.end);
    table.extend(split_at(&chars, end, chars.len(), SEGMENT_LIMIT));
    Ok((table, pending))
}

#[test]
fn resume_keeps_history_and_rejects_partial_ownership() {
    let run = |done: &[(i64, i64)]| {
        plan_document("abcdefghij", &[(2, 4), (4, 7), (9, 10)], done, &[], 5, 10)
    };
    let (table, pending) = run(&[(0, 2), (4, 7)]).unwrap();
    assert_eq!(pending, [2, 9]);
    assert_eq!(
        table.iter().map(|s| (s.start, s.end)).collect::<Vec<_>>(),
        [(0, 2), (2, 4), (4, 7), (7, 9), (9, 10)]
    );
    for bad in [
        vec![(-1, 1)],
        vec![(3, 4)],
        vec![(2, 4), (2, 4)],
        vec![(7, 11)],
    ] {
        assert_eq!(run(&bad), Err("done_misaligned"));
    }
}

#[cfg(test)]
mod tests {
    use super::proportional_cut_target;

    #[test]
    fn proportional_cut_target_avoids_32bit_mul_overflow() {
        // i * n = 10_000_000_000 > u32::MAX, must not wrap on wasm32.
        assert_eq!(
            proportional_cut_target(10, 100_000, 100_000, 200_000),
            50_010
        );
        // Near-u32::MAX range with large k.
        assert_eq!(
            proportional_cut_target(0, 2_000_000_000, 1_500_000_000, 2_000_000_000),
            1_500_000_000
        );
    }
}
