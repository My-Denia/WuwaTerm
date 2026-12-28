//! Shared paragraph-slot splitting, reassembly, alignment validation, and
//! raw/decoded text hygiene checks for `structured-formats-v1`.
//!
//! All document offsets exposed through alignments use half-open Unicode
//! scalar intervals `[start, end)`, matching `segmentation-v1`.

use crate::formats::{
    AlignmentItemDto, SlotMap, MAX_ALIGNMENT_SPAN_SCALARS, MAX_AUTO_ALIGNMENTS, MAX_STRUCTURED_FILE_BYTES,
    StructuredError,
};
use crate::text_spans::{is_spec_whitespace, paragraph_ranges_chars, segment_core_chars};

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct SlotMeta {
    pub leading: String,
    pub trailing: String,
    pub separators: Vec<String>,
    pub slot_count: usize,
    pub internal_eol: &'static str,
}

#[inline]
pub(crate) fn is_spec_blank(text: &str) -> bool {
    text.chars().all(is_spec_whitespace)
}

#[inline]
pub(crate) fn trim_spec(text: &str) -> &str {
    text.trim_matches(is_spec_whitespace)
}

#[inline]
pub(crate) fn strip_bom(text: &str) -> (bool, &str) {
    if let Some(rest) = text.strip_prefix('\u{FEFF}') {
        (true, rest)
    } else {
        (false, text)
    }
}

pub(crate) fn detect_eol(text: &str) -> &'static str {
    let crlf = text.find("\r\n");
    let lf = text.find('\n');
    match (crlf, lf) {
        (Some(c), Some(l)) if c < l => "\r\n",
        (Some(_), None) => "\r\n",
        _ => "\n",
    }
}

pub(crate) fn normalize_newlines(text: &str) -> (String, &'static str) {
    let internal_eol = if text.contains("\r\n") { "\r\n" } else { "\n" };
    if !text.contains('\r') {
        return (text.to_string(), internal_eol);
    }
    let mut out = String::with_capacity(text.len());
    let bytes = text.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'\r' {
            out.push('\n');
            if i + 1 < bytes.len() && bytes[i + 1] == b'\n' {
                i += 2;
            } else {
                i += 1;
            }
        } else {
            // Copy maximal non-CR slice in one push.
            let start = i;
            i += 1;
            while i < bytes.len() && bytes[i] != b'\r' {
                i += 1;
            }
            out.push_str(&text[start..i]);
        }
    }
    (out, internal_eol)
}

pub(crate) fn restore_newlines(text: &str, eol: &str) -> String {
    let (lf_only, _) = normalize_newlines(text);
    if eol == "\r\n" {
        lf_only.replace('\n', "\r\n")
    } else {
        lf_only
    }
}

/// Rejects NUL (`\u0000`) and all C0 control characters other than `\t`, `\n`,
/// and `\r` (`0x01..=0x08`, `0x0B..=0x0C`, `0x0E..=0x1F`).
/// (Rust `&str` is guaranteed valid UTF-8, so UTF-16 surrogates are already
/// impossible here; JSON `\uD800..=\uDFFF` escapes are checked in `json.rs`.)
pub(crate) fn assert_translatable_text(text: &str) -> Result<(), StructuredError> {
    for &b in text.as_bytes() {
        if b <= 0x1F && !matches!(b, b'\t' | b'\n' | b'\r') {
            return Err(StructuredError::new("structured_binary_content"));
        }
    }
    Ok(())
}

pub(crate) fn assert_valid_raw_text(text: &str) -> Result<(), StructuredError> {
    if text.len() > MAX_STRUCTURED_FILE_BYTES {
        return Err(StructuredError::new("structured_too_large"));
    }
    assert_translatable_text(text)?;
    let (_, body) = strip_bom(text);
    if is_spec_blank(body) {
        return Err(StructuredError::new("structured_empty_file"));
    }
    Ok(())
}

/// Split one translatable value into workbench paragraph slots using the exact
/// `segmentation-v1` blank-line rule (`paragraph_ranges_chars` + `segment_core_chars`).
pub(crate) fn split_slots(raw_value: &str) -> (Vec<String>, SlotMeta) {
    let (normalized, internal_eol) = normalize_newlines(raw_value);
    let chars: Vec<char> = normalized.chars().collect();
    let ranges = paragraph_ranges_chars(&chars);
    if ranges.is_empty() {
        return (
            Vec::new(),
            SlotMeta {
                leading: String::new(),
                trailing: String::new(),
                separators: Vec::new(),
                slot_count: 0,
                internal_eol,
            },
        );
    }

    let mut slots = Vec::with_capacity(ranges.len());
    let mut separators = Vec::with_capacity(ranges.len().saturating_sub(1));
    let mut first_core_start = 0usize;
    let mut last_core_end = chars.len();

    for (idx, &(start, end)) in ranges.iter().enumerate() {
        let (cs, ce) = segment_core_chars(&chars, start, end);
        if idx == 0 {
            first_core_start = cs;
        } else {
            separators.push(chars[last_core_end..cs].iter().collect());
        }
        slots.push(chars[cs..ce].iter().collect());
        last_core_end = ce;
    }

    let meta = SlotMeta {
        leading: chars[..first_core_start].iter().collect(),
        trailing: chars[last_core_end..].iter().collect(),
        separators,
        slot_count: slots.len(),
        internal_eol,
    };
    (slots, meta)
}

pub(crate) fn reassemble_slots(slot_values: &[&str], meta: &SlotMeta) -> String {
    let mut out = String::new();
    out.push_str(&meta.leading);
    for (idx, value) in slot_values.iter().enumerate() {
        if idx > 0 {
            let sep = meta
                .separators
                .get(idx - 1)
                .map(String::as_str)
                .unwrap_or("\n\n");
            out.push_str(sep);
        }
        out.push_str(value);
    }
    out.push_str(&meta.trailing);
    restore_newlines(&out, meta.internal_eol)
}

pub(crate) fn paragraph_texts(text: &str) -> Vec<String> {
    if text.is_empty() {
        return Vec::new();
    }
    let chars: Vec<char> = text.chars().collect();
    let ranges = paragraph_ranges_chars(&chars);
    let mut out = Vec::with_capacity(ranges.len());
    for (start, end) in ranges {
        let (cs, ce) = segment_core_chars(&chars, start, end);
        out.push(chars[cs..ce].iter().collect());
    }
    out
}

pub(crate) fn scalar_to_byte_offsets(text: &str) -> Vec<usize> {
    let mut offsets = Vec::with_capacity(text.len() + 1);
    for (byte_idx, _) in text.char_indices() {
        offsets.push(byte_idx);
    }
    offsets.push(text.len());
    offsets
}

/// Verify an explicit alignment list against `(source, target)` using the exact
/// manuscript schema constraints:
/// - at most `MAX_AUTO_ALIGNMENTS` (64) entries
/// - every span non-empty (`start < end`), in bounds, `<= MAX_ALIGNMENT_SPAN_SCALARS` (2,000) scalars,
///   and slice-equal in Unicode scalar coordinates
/// - source spans and non-null target spans are each monotonically non-overlapping.
pub(crate) fn valid_alignments(
    items: &[AlignmentItemDto],
    source: &str,
    target: &str,
) -> bool {
    if items.len() > MAX_AUTO_ALIGNMENTS {
        return false;
    }
    let src_offsets = scalar_to_byte_offsets(source);
    let tgt_offsets = scalar_to_byte_offsets(target);
    let src_len = src_offsets.len() - 1;
    let tgt_len = tgt_offsets.len() - 1;

    let mut prev_src_end = 0usize;
    let mut prev_tgt_end = 0usize;

    for item in items {
        let s = &item.source;
        if s.start >= s.end
            || s.end > src_len
            || s.end - s.start > MAX_ALIGNMENT_SPAN_SCALARS
            || s.start < prev_src_end
        {
            return false;
        }
        if &source[src_offsets[s.start]..src_offsets[s.end]] != s.text.as_str() {
            return false;
        }
        prev_src_end = s.end;

        if let Some(t) = &item.target {
            if t.start >= t.end
                || t.end > tgt_len
                || t.end - t.start > MAX_ALIGNMENT_SPAN_SCALARS
                || t.start < prev_tgt_end
            {
                return false;
            }
            if &target[tgt_offsets[t.start]..tgt_offsets[t.end]] != t.text.as_str() {
                return false;
            }
            prev_tgt_end = t.end;
        }
    }
    true
}

/// Map trusted occurrences to the original cells, never to the nth
/// translation. No target ink may be silently dropped. A link covering
/// several slots is only usable *inside* one cell, never across rows.
fn resolve_units(
    units: &[[[usize; 2]; 2]],
    source: &str,
    target: &str,
    counts: impl Iterator<Item = usize>,
) -> Option<Vec<Option<String>>> {
    let src: Vec<char> = source.chars().collect();
    let tgt: Vec<char> = target.chars().collect();
    let spans = paragraph_ranges_chars(&src);
    let mut covered = units.iter().map(|p| p[1]).collect::<Vec<_>>();
    covered.sort_unstable();
    let blank = |cs: &[char]| cs.iter().all(|&c| is_spec_whitespace(c));
    let mut at = 0;
    for [x, y] in covered {
        if x >= y || y > tgt.len() || !blank(tgt.get(at..x)?) || blank(&tgt[x..y]) {
            return None;
        }
        at = y;
    }
    if !blank(&tgt[at..]) {
        return None;
    }

    let mut links = units.iter().copied().peekable();
    let mut result = Vec::with_capacity(spans.len());
    let mut boundary = 0;
    for count in counts {
        boundary += count;
        while result.len() < boundary {
            let (a, b) = spans.get(result.len()).copied()?;
            let (start, end) = segment_core_chars(&src, a, b);
            if links.peek().is_none_or(|p| p[0][0] >= end) {
                result.push(None);
                continue;
            }
            let [[s, mut e], [left, mut right]] = links.next()?;
            if s != start || e <= s {
                return None;
            }
            // A split inside a slot is representable when both sides are
            // complete and contiguous. Do not bridge an unpaired fragment.
            while e < end {
                let [[x, y], [l, r]] = links.next()?;
                if x >= y || y > end || !blank(src.get(e..x)?) || !blank(tgt.get(right..l)?) {
                    return None;
                }
                e = y;
                right = r;
            }
            let text: String = tgt[left..right].iter().collect();
            if e == end {
                result.push(Some(text));
            } else {
                let parts = paragraph_texts(&text);
                let next = result.len() + parts.len();
                if next > boundary {
                    return None;
                }
                let (a, b) = *spans.get(next.checked_sub(1)?)?;
                if segment_core_chars(&src, a, b).1 != e {
                    return None;
                }
                result.extend(parts.into_iter().map(Some));
            }
        }
    }
    (result.len() == spans.len() && links.next().is_none()).then_some(result)
}

/// Resolve each imported paragraph slot to its verified target string (or `None`
/// when intentionally untranslated). Fails closed whenever source/target
/// paragraphs or explicit alignments cannot be uniquely mapped onto the skeleton.
pub(crate) fn resolve_export_slots(
    source_slots: &[String],
    counts: impl Iterator<Item = usize>,
    target_text: &str,
    source_text: Option<&str>,
    alignments: Option<&SlotMap>,
) -> Result<Vec<Option<String>>, StructuredError> {
    assert_translatable_text(target_text)?;
    if let Some(src) = source_text {
        assert_translatable_text(src)?;
    }

    let expected = source_slots.len();

    if let Some(src) = source_text {
        let live = paragraph_texts(src);
        if live.len() != expected {
            return Err(StructuredError::new("structured_export_alignment_mismatch"));
        }
        for (idx, (a, b)) in live.iter().zip(source_slots.iter()).enumerate() {
            if a != b {
                return Err(StructuredError::with_slot(
                    "structured_export_alignment_mismatch",
                    idx,
                ));
            }
        }
    }

    if let Some(SlotMap::Units { units }) = alignments {
        return source_text
            .and_then(|s| resolve_units(units, s, target_text, counts))
            .ok_or_else(|| StructuredError::new("structured_export_alignment_mismatch"));
    }
    if let Some(SlotMap::Legacy(items)) = alignments {
        if items.is_empty() {
            if is_spec_blank(target_text) {
                return Ok(vec![None; expected]);
            }
            return Err(StructuredError::new("structured_export_alignment_mismatch"));
        }
        if items.len() != expected {
            return Err(StructuredError::new("structured_export_alignment_mismatch"));
        }
        let owned_joined;
        let check_source = match source_text {
            Some(s) => s,
            None => {
                owned_joined = source_slots.join("\n\n");
                &owned_joined
            }
        };
        if !valid_alignments(items, check_source, target_text) {
            return Err(StructuredError::new("structured_export_alignment_mismatch"));
        }
        let src_chars: Vec<char> = check_source.chars().collect();
        let src_ranges = paragraph_ranges_chars(&src_chars);
        if src_ranges.len() != expected {
            return Err(StructuredError::new("structured_export_alignment_mismatch"));
        }

        let mut resolved = Vec::with_capacity(expected);
        let mut target_spans: Vec<(usize, usize)> = Vec::new();
        for (idx, item) in items.iter().enumerate() {
            let (p_start, p_end) = src_ranges[idx];
            let (core_start, core_end) = segment_core_chars(&src_chars, p_start, p_end);
            if item.source.start != core_start
                || item.source.end != core_end
                || item.source.text != source_slots[idx]
            {
                return Err(StructuredError::with_slot(
                    "structured_export_alignment_mismatch",
                    idx,
                ));
            }
            match &item.target {
                Some(t) if !is_spec_blank(&t.text) => {
                    target_spans.push((t.start, t.end));
                    resolved.push(Some(t.text.clone()));
                }
                _ => resolved.push(None),
            }
        }

        // Fail closed if any non-whitespace target text sits outside the aligned spans.
        // `valid_alignments` already enforces monotonically non-overlapping target spans.
        let tgt_offsets = scalar_to_byte_offsets(target_text);
        let mut covered = 0usize;
        for (start, end) in target_spans {
            if start < covered || !is_spec_blank(&target_text[tgt_offsets[covered]..tgt_offsets[start]]) {
                return Err(StructuredError::new("structured_export_alignment_mismatch"));
            }
            covered = end;
        }
        if !is_spec_blank(&target_text[tgt_offsets[covered]..]) {
            return Err(StructuredError::new("structured_export_alignment_mismatch"));
        }
        return Ok(resolved);
    }

    if is_spec_blank(target_text) {
        return Ok(vec![None; expected]);
    }
    let target_slots = paragraph_texts(target_text);
    if target_slots.len() != expected {
        return Err(StructuredError::new("structured_export_alignment_mismatch"));
    }
    Ok(target_slots.into_iter().map(Some).collect())
}

pub(crate) fn take_resolved_slots<'a>(
    resolved: &'a [Option<String>],
    cursor: usize,
    needed: usize,
) -> Result<Option<Vec<&'a str>>, StructuredError> {
    let mut taken = Vec::with_capacity(needed);
    let mut missing = 0usize;
    for offset in 0..needed {
        match resolved.get(cursor + offset).and_then(Option::as_deref) {
            Some(val) => taken.push(val),
            None => missing += 1,
        }
    }
    if missing == needed {
        return Ok(None);
    }
    if missing > 0 {
        return Err(StructuredError::with_slot(
            "structured_export_alignment_mismatch",
            cursor,
        ));
    }
    Ok(Some(taken))
}

pub(crate) fn consume_resolved_slots(
    resolved: &[Option<String>],
    cursor: usize,
    meta: &SlotMeta,
) -> Result<Option<String>, StructuredError> {
    match take_resolved_slots(resolved, cursor, meta.slot_count)? {
        None => Ok(None),
        Some(taken) => Ok(Some(reassemble_slots(&taken, meta))),
    }
}

pub(crate) fn basename(filename: &str) -> &str {
    filename
        .rsplit(['/', '\\'])
        .next()
        .unwrap_or(filename)
}

pub(crate) fn make_output_filename(input_name: &str, ext: &str, suffix: &str) -> String {
    let name = basename(input_name);
    let stem = match name.rfind('.') {
        Some(dot) if dot > 0 => &name[..dot],
        _ => name,
    };
    let trimmed = stem.trim();
    let base = if trimmed.is_empty() {
        "wuwaterm-export"
    } else {
        trimmed
    };
    format!("{base}{suffix}{ext}")
}
