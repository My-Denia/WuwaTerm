//! Lossless SubRip (`.srt`) subtitle scanner, CPS / line-width metrics, and
//! single-pass splice exporter.
//!
//! Preserves UTF-8 BOM, per-line terminators (including mixed CRLF/LF across
//! index, timing, and body lines), optional timing coordinate suffixes,
//! empty/timing-only cues, and trailing gaps byte-for-byte.

use std::borrow::Cow;

use crate::formats::slots::{
    SlotMeta, assert_valid_raw_text, consume_resolved_slots, detect_eol, is_spec_blank,
    make_output_filename, normalize_newlines, resolve_export_slots, split_slots, strip_bom,
    trim_spec,
};
use crate::formats::{
    AlignmentItemDto, BilingualOrder, MAX_STRUCTURED_SEGMENTS, SrtCueMetric, StructuredError,
};
use crate::text_spans::segment_core_chars;

#[derive(Debug, Clone)]
pub(crate) struct SrtCue<'a> {
    pub index_line: Option<Cow<'a, str>>,
    pub index_term: Cow<'a, str>,
    pub timing_line: Cow<'a, str>,
    pub timing_term: Cow<'a, str>,
    pub start_ms: u64,
    pub end_ms: u64,
    pub original_text: String,
    pub original_body: String,
    pub body_terms: Vec<Cow<'a, str>>,
    pub translatable: bool,
    pub slot_start: Option<usize>,
    pub slot_meta: Option<SlotMeta>,
    pub leading_gap: String,
}

#[derive(Debug, Clone)]
pub(crate) struct ParsedSrt<'a> {
    pub has_bom: bool,
    pub eol: &'static str,
    pub trailing_gap: String,
    pub cues: Vec<SrtCue<'a>>,
    pub source_slots: Vec<String>,
    pub segment_count: usize,
}

impl ParsedSrt<'_> {
    /// Detach from the input buffer so the parse can be cached across calls.
    pub(crate) fn into_owned(self) -> ParsedSrt<'static> {
        ParsedSrt {
            has_bom: self.has_bom,
            eol: self.eol,
            trailing_gap: self.trailing_gap,
            cues: self
                .cues
                .into_iter()
                .map(|cue| SrtCue {
                    index_line: cue.index_line.map(|v| Cow::Owned(v.into_owned())),
                    index_term: Cow::Owned(cue.index_term.into_owned()),
                    timing_line: Cow::Owned(cue.timing_line.into_owned()),
                    timing_term: Cow::Owned(cue.timing_term.into_owned()),
                    start_ms: cue.start_ms,
                    end_ms: cue.end_ms,
                    original_text: cue.original_text,
                    original_body: cue.original_body,
                    body_terms: cue
                        .body_terms
                        .into_iter()
                        .map(|term| Cow::Owned(term.into_owned()))
                        .collect(),
                    translatable: cue.translatable,
                    slot_start: cue.slot_start,
                    slot_meta: cue.slot_meta,
                    leading_gap: cue.leading_gap,
                })
                .collect(),
            source_slots: self.source_slots,
            segment_count: self.segment_count,
        }
    }
}

#[derive(Debug, Clone)]
pub(crate) struct SrtExportOutput {
    pub filename: String,
    pub content: String,
    pub mime_type: &'static str,
    pub exported_count: usize,
    pub total_count: usize,
    pub untranslated_count: usize,
    pub srt_metrics: Option<Vec<SrtCueMetric>>,
}

fn srt_lines(body: &str) -> Vec<(&str, &str)> {
    let mut lines = Vec::new();
    let bytes = body.as_bytes();
    let mut cursor = 0usize;
    let len = bytes.len();
    while cursor < len {
        match memchr::memchr(b'\n', &bytes[cursor..]) {
            None => {
                let tail = &body[cursor..];
                if let Some(stripped) = tail.strip_suffix('\r') {
                    lines.push((stripped, "\r"));
                } else {
                    lines.push((tail, ""));
                }
                cursor = len;
            }
            Some(rel_lf) => {
                let lf = cursor + rel_lf;
                if lf > cursor && bytes[lf - 1] == b'\r' {
                    lines.push((&body[cursor..lf - 1], "\r\n"));
                } else {
                    lines.push((&body[cursor..lf], "\n"));
                }
                cursor = lf + 1;
            }
        }
    }
    lines
}

fn is_srt_index_line(line: &str) -> bool {
    let bytes = line.as_bytes();
    let mut i = 0;
    while i < bytes.len() && matches!(bytes[i], b' ' | b'\t') {
        i += 1;
    }
    let digit_start = i;
    while i < bytes.len() && bytes[i].is_ascii_digit() {
        i += 1;
    }
    if i == digit_start {
        return false;
    }
    while i < bytes.len() && matches!(bytes[i], b' ' | b'\t') {
        i += 1;
    }
    i == bytes.len()
}

fn parse_timecode(bytes: &[u8], start: usize) -> Option<(u64, usize)> {
    let mut i = start;
    let mut hours: u64 = 0;
    let h_start = i;
    while i < bytes.len() && bytes[i].is_ascii_digit() {
        hours = hours
            .checked_mul(10)?
            .checked_add((bytes[i] - b'0') as u64)?;
        i += 1;
    }
    if i == h_start {
        return None;
    }
    // Need ":MM:SS,mmm" or ":MM:SS.mmm" (10 bytes).
    if i + 10 > bytes.len() {
        return None;
    }
    if bytes[i] != b':'
        || !bytes[i + 1].is_ascii_digit()
        || !bytes[i + 2].is_ascii_digit()
        || bytes[i + 3] != b':'
        || !bytes[i + 4].is_ascii_digit()
        || !bytes[i + 5].is_ascii_digit()
        || !matches!(bytes[i + 6], b',' | b'.')
        || !bytes[i + 7].is_ascii_digit()
        || !bytes[i + 8].is_ascii_digit()
        || !bytes[i + 9].is_ascii_digit()
    {
        return None;
    }
    let minutes = ((bytes[i + 1] - b'0') as u64) * 10 + ((bytes[i + 2] - b'0') as u64);
    let seconds = ((bytes[i + 4] - b'0') as u64) * 10 + ((bytes[i + 5] - b'0') as u64);
    let millis = ((bytes[i + 7] - b'0') as u64) * 100
        + ((bytes[i + 8] - b'0') as u64) * 10
        + ((bytes[i + 9] - b'0') as u64);
    let total_seconds = hours
        .checked_mul(3600)?
        .checked_add(minutes * 60)?
        .checked_add(seconds)?;
    let total_ms = total_seconds.checked_mul(1000)?.checked_add(millis)?;
    Some((total_ms, i + 10))
}

/// Parses `^[ \t]*(\d+:\d{2}:\d{2}[,.]\d{3})[ \t]*-->[ \t]*(\d+:\d{2}:\d{2}[,.]\d{3})(.*)$`.
/// Returns `(start_ms, end_ms)` on match.
pub(crate) fn parse_timing_line(line: &str) -> Option<(u64, u64)> {
    let bytes = line.as_bytes();
    let mut i = 0;
    while i < bytes.len() && matches!(bytes[i], b' ' | b'\t') {
        i += 1;
    }
    let (start_ms, next) = parse_timecode(bytes, i)?;
    i = next;
    while i < bytes.len() && matches!(bytes[i], b' ' | b'\t') {
        i += 1;
    }
    if i + 3 > bytes.len() || &bytes[i..i + 3] != b"-->" {
        return None;
    }
    i += 3;
    while i < bytes.len() && matches!(bytes[i], b' ' | b'\t') {
        i += 1;
    }
    let (end_ms, _) = parse_timecode(bytes, i)?;
    Some((start_ms, end_ms))
}

/// Returns `true` if the translated cue text contains any blank line (such as
/// `\n\n`, `\r\n\r\n`, `\n  \n`, leading `\n`, or trailing `\n`), which would
/// split an SRT block and corrupt the subtitle file.
pub(crate) fn has_srt_blank_line(text: &str) -> bool {
    let (normalized, _) = normalize_newlines(text);
    normalized.split('\n').any(is_spec_blank)
}

fn join_srt_lines(text: &str, terms: &[Cow<'_, str>], eol: &str) -> String {
    let (normalized, _) = normalize_newlines(text);
    let mut out = String::with_capacity(normalized.len() + 8);
    for (idx, line) in normalized.split('\n').enumerate() {
        if idx > 0 {
            let term = terms.get(idx - 1).map(|term| term.as_ref()).unwrap_or(eol);
            out.push_str(term);
        }
        out.push_str(line);
    }
    out
}

/// Matches recognized SubRip HTML formatting tags (`<i>`, `<b>`, `<u>`, `<s>`,
/// `<font ...>` and their closing tags) starting at `bytes[start] == b'<'`.
/// Returns the byte index immediately past `'>'` when matched.
fn match_srt_html_tag(bytes: &[u8], start: usize) -> Option<usize> {
    let len = bytes.len();
    if start + 2 >= len || bytes[start] != b'<' {
        return None;
    }
    let mut i = start + 1;
    let closing = bytes[i] == b'/';
    if closing {
        i += 1;
    }
    let name_start = i;
    while i < len && bytes[i].is_ascii_alphabetic() {
        i += 1;
    }
    let name = &bytes[name_start..i];
    let is_simple =
        name.len() == 1 && matches!(name[0].to_ascii_lowercase(), b'i' | b'b' | b'u' | b's');
    let is_font = name.len() == 4 && name.eq_ignore_ascii_case(b"font");
    if !is_simple && !is_font {
        return None;
    }
    if i >= len {
        return None;
    }
    if closing || is_simple {
        // Optional horizontal whitespace, optional `/` on opening simple tag, then `>`.
        while i < len && matches!(bytes[i], b' ' | b'\t') {
            i += 1;
        }
        if !closing && i < len && bytes[i] == b'/' {
            i += 1;
        }
        if i < len && bytes[i] == b'>' {
            return Some(i + 1);
        }
        return None;
    }
    // Opening `<font ...>`: must be followed by whitespace or `>`, scan to `>` without `<`.
    if !matches!(bytes[i], b' ' | b'\t' | b'>') {
        return None;
    }
    while i < len {
        if bytes[i] == b'>' {
            return Some(i + 1);
        }
        if bytes[i] == b'<' {
            return None;
        }
        i += 1;
    }
    None
}

/// Visit every scalar of a single SRT line that is not part of a recognized
/// SubRip HTML tag (`<i>`, `<b>`, `<u>`, `<s>`, `<font ...>`) or an ASS/SSA
/// override tag (`{\...}`), calling `visit` in order until it returns `false`.
/// Returns `false` when the scan stopped early, `true` when the line ended.
///
/// Non-style placeholders such as `{0}` or `{PlayerName}` are ordinary visible
/// scalars and are still visited.
pub(crate) fn visit_visible_scalars(line: &str, mut visit: impl FnMut(char) -> bool) -> bool {
    let bytes = line.as_bytes();
    let len = bytes.len();
    let mut i = 0usize;
    while i < len {
        if bytes[i] == b'{' && i + 1 < len && bytes[i + 1] == b'\\' {
            if let Some(rel_close) = memchr::memchr(b'}', &bytes[i + 2..]) {
                i = i + 2 + rel_close + 1;
                continue;
            }
        } else if bytes[i] == b'<' {
            if let Some(after) = match_srt_html_tag(bytes, i) {
                i = after;
                continue;
            }
        }
        let ch = line[i..].chars().next().expect("valid utf8 boundary");
        if !visit(ch) {
            return false;
        }
        i += ch.len_utf8();
    }
    true
}

/// Count visible Unicode scalars on a single SRT line, excluding recognized
/// SubRip HTML tags and ASS/SSA override tags, while keeping spaces and
/// non-style placeholders such as `{0}` or `{PlayerName}`.
pub(crate) fn visible_line_scalars(line: &str) -> usize {
    let mut visible = 0usize;
    visit_visible_scalars(line, |_| {
        visible += 1;
        true
    });
    visible
}

pub(crate) fn compute_cue_metric(
    cue_index: usize,
    slot_start: Option<usize>,
    slot_count: usize,
    translatable: bool,
    start_ms: u64,
    end_ms: u64,
    body_text: &str,
) -> SrtCueMetric {
    let diff = (end_ms as i128) - (start_ms as i128);
    let duration_ms = diff.clamp(i64::MIN as i128, i64::MAX as i128) as i64;
    let invalid_duration = duration_ms <= 0;

    let (line_count, visible_chars, max_line_chars) = if body_text.is_empty() {
        (0usize, 0usize, 0usize)
    } else {
        let (normalized, _) = normalize_newlines(body_text);
        let mut lines = 0usize;
        let mut total = 0usize;
        let mut max_line = 0usize;
        for line in normalized.split('\n') {
            lines += 1;
            let count = visible_line_scalars(line);
            total += count;
            if count > max_line {
                max_line = count;
            }
        }
        (lines, total, max_line)
    };

    let cps = if invalid_duration {
        None
    } else {
        Some((visible_chars as f64) * 1000.0 / (duration_ms as f64))
    };

    SrtCueMetric {
        cue_index,
        slot_start,
        slot_count,
        translatable,
        start_ms,
        end_ms,
        duration_ms,
        invalid_duration,
        line_count,
        visible_chars,
        max_line_chars,
        cps,
    }
}

pub(crate) fn parse_srt<'a>(raw: &'a str) -> Result<ParsedSrt<'a>, StructuredError> {
    assert_valid_raw_text(raw)?;
    let (has_bom, body) = strip_bom(raw);
    let eol = detect_eol(body);
    let lines = srt_lines(body);

    let mut cues: Vec<SrtCue<'a>> = Vec::new();
    let mut source_slots: Vec<String> = Vec::new();
    let mut segment_count = 0usize;
    let mut index = 0usize;
    let mut pending_gap = String::new();

    while index < lines.len() {
        if is_spec_blank(lines[index].0) {
            pending_gap.push_str(lines[index].0);
            pending_gap.push_str(lines[index].1);
            index += 1;
            continue;
        }
        let block_start = index;
        while index < lines.len() && !is_spec_blank(lines[index].0) {
            index += 1;
        }
        let block = &lines[block_start..index];

        let (index_line, index_term, timing_idx, start_ms, end_ms) =
            if let Some((s, e)) = parse_timing_line(block[0].0) {
                (None, Cow::Borrowed(""), 0usize, s, e)
            } else if block.len() >= 2 {
                if let Some((s, e)) = parse_timing_line(block[1].0) {
                    if !is_srt_index_line(block[0].0) {
                        return Err(StructuredError::new("structured_invalid_srt"));
                    }
                    (
                        Some(Cow::Borrowed(block[0].0)),
                        Cow::Borrowed(block[0].1),
                        1usize,
                        s,
                        e,
                    )
                } else {
                    return Err(StructuredError::new("structured_invalid_srt"));
                }
            } else {
                return Err(StructuredError::new("structured_invalid_srt"));
            };

        let (timing_line, timing_term) = (
            Cow::Borrowed(block[timing_idx].0),
            Cow::Borrowed(block[timing_idx].1),
        );
        let body_lines = &block[timing_idx + 1..];

        let mut raw_cue_text = String::new();
        let mut original_body = String::new();
        let mut body_terms = Vec::with_capacity(body_lines.len().saturating_sub(1));
        for (i, &(line_text, line_term)) in body_lines.iter().enumerate() {
            if i > 0 {
                raw_cue_text.push('\n');
            }
            raw_cue_text.push_str(line_text);
            original_body.push_str(line_text);
            if i + 1 < body_lines.len() {
                original_body.push_str(line_term);
                body_terms.push(Cow::Borrowed(line_term));
            }
        }

        let translatable = !is_spec_blank(&raw_cue_text);
        let (slot_start, slot_meta) = if translatable {
            let (slots, mut meta) = split_slots(&raw_cue_text);
            meta.internal_eol = eol;
            let start_idx = source_slots.len();
            if source_slots.len() + slots.len() > MAX_STRUCTURED_SEGMENTS {
                return Err(StructuredError::new("structured_too_many_segments"));
            }
            segment_count += 1;
            source_slots.extend(slots);
            (Some(start_idx), Some(meta))
        } else {
            (None, None)
        };

        let leading_gap = std::mem::take(&mut pending_gap);
        pending_gap.push_str(block[block.len() - 1].1);

        cues.push(SrtCue {
            index_line,
            index_term,
            timing_line,
            timing_term,
            start_ms,
            end_ms,
            original_text: raw_cue_text,
            original_body,
            body_terms,
            translatable,
            slot_start,
            slot_meta,
            leading_gap,
        });
    }

    if cues.is_empty() {
        return Err(StructuredError::new("structured_invalid_srt"));
    }
    if segment_count == 0 {
        return Err(StructuredError::new("structured_no_segments"));
    }

    Ok(ParsedSrt {
        has_bom,
        eol,
        trailing_gap: pending_gap,
        cues,
        source_slots,
        segment_count,
    })
}

pub(crate) fn compute_parsed_srt_metrics(parsed: &ParsedSrt<'_>) -> Vec<SrtCueMetric> {
    parsed
        .cues
        .iter()
        .enumerate()
        .map(|(cue_idx, cue)| {
            let slot_count = cue.slot_meta.as_ref().map_or(0, |m| m.slot_count);
            compute_cue_metric(
                cue_idx,
                cue.slot_start,
                slot_count,
                cue.translatable,
                cue.start_ms,
                cue.end_ms,
                if cue.translatable {
                    &cue.original_text
                } else {
                    ""
                },
            )
        })
        .collect()
}

/// Cue indices whose target text begins or ends with a blank line when no
/// explicit alignments are supplied.
///
/// Export consumers reject these with `structured_srt_blank_line`; the QA pass
/// reports them as `blank_line_in_target` findings instead, so a whole-file
/// boundary problem is collected rather than aborting the report.
pub(crate) fn srt_boundary_blank_lines(
    parsed: &ParsedSrt<'_>,
    target_text: &str,
) -> (Option<usize>, Option<usize>) {
    if is_spec_blank(target_text) {
        return (None, None);
    }
    let chars: Vec<char> = target_text.chars().collect();
    let (core_start, core_end) = segment_core_chars(&chars, 0, chars.len());
    let leading = chars[..core_start].iter().any(|&c| c == '\n' || c == '\r');
    let trailing = chars[core_end..].iter().any(|&c| c == '\n' || c == '\r');
    let first = parsed
        .cues
        .iter()
        .position(|cue| cue.translatable)
        .unwrap_or(0);
    let last = parsed
        .cues
        .iter()
        .rposition(|cue| cue.translatable)
        .unwrap_or(0);
    (leading.then_some(first), trailing.then_some(last))
}

/// Resolves SRT target slots without the export-only boundary guard, shared by
/// `formats_export_v1`/`formats_validate_slots_v1` (which add the guard through
/// `resolve_srt_target_slots`) and `subtitle-qa-v1` (which reports the same
/// boundaries as findings).
pub(crate) fn resolve_srt_slots(
    parsed: &ParsedSrt<'_>,
    target_text: &str,
    source_text: Option<&str>,
    alignments: Option<&[AlignmentItemDto]>,
) -> Result<Vec<Option<String>>, StructuredError> {
    resolve_export_slots(&parsed.source_slots, target_text, source_text, alignments)
}

/// Resolves SRT target slots and enforces pre-trim leading/trailing newline
/// boundaries when no explicit alignments are provided, shared identically by
/// `formats_export_v1` and `formats_validate_slots_v1`.
pub(crate) fn resolve_srt_target_slots(
    parsed: &ParsedSrt<'_>,
    target_text: &str,
    source_text: Option<&str>,
    alignments: Option<&[AlignmentItemDto]>,
) -> Result<Vec<Option<String>>, StructuredError> {
    let resolved = resolve_srt_slots(parsed, target_text, source_text, alignments)?;

    if alignments.is_none() {
        let (leading_cue, trailing_cue) = srt_boundary_blank_lines(parsed, target_text);
        if let Some(cue_index) = leading_cue {
            return Err(StructuredError::with_cue_and_slot(
                "structured_srt_blank_line",
                cue_index,
                0,
            ));
        }
        if let Some(cue_index) = trailing_cue {
            let last_slot = parsed.source_slots.len().saturating_sub(1);
            return Err(StructuredError::with_cue_and_slot(
                "structured_srt_blank_line",
                cue_index,
                last_slot,
            ));
        }
    }

    Ok(resolved)
}

/// Validates resolved slots against every translatable SRT cue (catching
/// partial multi-slot fills and illegal SRT blank lines `\n\n` before export).
pub(crate) fn validate_srt_slots(
    parsed: &ParsedSrt<'_>,
    resolved: &[Option<String>],
) -> Result<(usize, usize), StructuredError> {
    let mut cursor = 0usize;
    let mut translated_count = 0usize;
    let mut untranslated_count = 0usize;
    for (cue_idx, cue) in parsed.cues.iter().enumerate() {
        let Some(meta) = &cue.slot_meta else {
            continue;
        };
        if !cue.translatable {
            continue;
        }
        let translated = consume_resolved_slots(resolved, cursor, meta)?;
        match translated {
            None => untranslated_count += 1,
            Some(t) => {
                if has_srt_blank_line(&t) {
                    return Err(StructuredError::with_cue_and_slot(
                        "structured_srt_blank_line",
                        cue_idx,
                        cursor,
                    ));
                }
                translated_count += 1;
            }
        }
        cursor += meta.slot_count;
    }
    Ok((translated_count, untranslated_count))
}

pub(crate) fn export_srt(
    parsed: &ParsedSrt<'_>,
    filename: &str,
    resolved: &[Option<String>],
    bilingual: bool,
    bilingual_order: BilingualOrder,
    include_metrics: bool,
) -> Result<SrtExportOutput, StructuredError> {
    let mut out = String::new();
    if parsed.has_bom {
        out.push('\u{FEFF}');
    }
    let mut cursor = 0usize;
    let mut exported = 0usize;
    let mut untranslated = 0usize;
    let mut metrics = include_metrics.then(|| Vec::with_capacity(parsed.cues.len()));

    for (cue_idx, cue) in parsed.cues.iter().enumerate() {
        out.push_str(&cue.leading_gap);
        if let Some(idx_line) = &cue.index_line {
            out.push_str(idx_line.as_ref());
            out.push_str(cue.index_term.as_ref());
        }
        out.push_str(cue.timing_line.as_ref());

        if !cue.translatable {
            if let Some(list) = &mut metrics {
                list.push(compute_cue_metric(
                    cue_idx,
                    None,
                    0,
                    false,
                    cue.start_ms,
                    cue.end_ms,
                    "",
                ));
            }
            continue;
        }
        let Some(meta) = &cue.slot_meta else {
            continue;
        };

        let translated = consume_resolved_slots(resolved, cursor, meta)?;
        let slot_start = cursor;
        cursor += meta.slot_count;

        let body_cow: Cow<'_, str> = match translated {
            None => {
                untranslated += 1;
                Cow::Borrowed(&cue.original_body)
            }
            Some(t) => {
                if has_srt_blank_line(&t) {
                    return Err(StructuredError::with_cue_and_slot(
                        "structured_srt_blank_line",
                        cue_idx,
                        slot_start,
                    ));
                }
                exported += 1;
                if bilingual && trim_spec(&t) != trim_spec(&cue.original_text) {
                    let translated_fmt = join_srt_lines(&t, &cue.body_terms, parsed.eol);
                    let combined = match bilingual_order {
                        BilingualOrder::SourceFirst => {
                            format!("{}{}{}", cue.original_body, parsed.eol, translated_fmt)
                        }
                        BilingualOrder::TargetFirst => {
                            format!("{}{}{}", translated_fmt, parsed.eol, cue.original_body)
                        }
                    };
                    Cow::Owned(combined)
                } else {
                    Cow::Owned(join_srt_lines(&t, &cue.body_terms, parsed.eol))
                }
            }
        };

        out.push_str(cue.timing_term.as_ref());
        out.push_str(&body_cow);

        if let Some(list) = &mut metrics {
            list.push(compute_cue_metric(
                cue_idx,
                cue.slot_start,
                meta.slot_count,
                true,
                cue.start_ms,
                cue.end_ms,
                &body_cow,
            ));
        }
    }

    out.push_str(&parsed.trailing_gap);

    Ok(SrtExportOutput {
        filename: make_output_filename(
            filename,
            ".srt",
            if bilingual {
                "-bilingual"
            } else {
                "-translated"
            },
        ),
        content: out,
        mime_type: "application/x-subrip;charset=utf-8",
        exported_count: exported,
        total_count: parsed.segment_count,
        untranslated_count: untranslated,
        srt_metrics: metrics,
    })
}
