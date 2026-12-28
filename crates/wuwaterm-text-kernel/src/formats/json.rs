//! Iterative (zero-recursion) RFC 8259 lexical scanner and single-pass splice
//! exporter for flat/nested key-value JSON localization files.
//!
//! - Enforces `MAX_JSON_DEPTH` (64) using an explicit stack on the heap, so
//!   arbitrarily deep inputs fail cleanly with `structured_too_deep` without
//!   risking call-stack overflow.
//! - Records only UTF-8 byte spans of translatable string value literals.
//!   Numbers (including 64-bit / 30-digit integers and `1.00`), booleans,
//!   nulls, key order, indentation, and line endings stay byte-for-byte intact.
//! - Decodes `\uXXXX` and surrogate pairs directly and rejects decoded NUL
//!   (`\u0000`), lone surrogates (`U+D800..=U+DFFF`), and C0 control characters
//!   other than `\t`/`\n`/`\r` with `structured_binary_content`.
//! - Rejects prototype-polluting keys (`__proto__`, `constructor`, `prototype`)
//!   even when escape-encoded, and rejects reserved `wuwaterm-*` documents.

use std::borrow::Cow;

use crate::formats::slots::{
    SlotMeta, assert_valid_raw_text, consume_resolved_slots, detect_eol, is_spec_blank,
    make_output_filename, reassemble_slots, split_slots, strip_bom, take_resolved_slots,
};
use crate::formats::{MAX_JSON_DEPTH, MAX_STRUCTURED_SEGMENTS, StructuredError};

#[derive(Debug, Clone)]
pub(crate) struct JsonLeaf {
    pub start: usize,
    pub end: usize,
    pub original_text: String,
    pub slot_meta: SlotMeta,
}

#[derive(Debug, Clone)]
pub(crate) struct ParsedJson<'a> {
    pub has_bom: bool,
    pub eol: &'static str,
    pub raw_body: Cow<'a, str>,
    pub entries: Vec<JsonLeaf>,
    pub source_slots: Vec<String>,
}

impl ParsedJson<'_> {
    /// Detach from the input buffer so the parse can be cached across calls.
    pub(crate) fn into_owned(self) -> ParsedJson<'static> {
        ParsedJson {
            has_bom: self.has_bom,
            eol: self.eol,
            raw_body: Cow::Owned(self.raw_body.into_owned()),
            entries: self.entries,
            source_slots: self.source_slots,
        }
    }
}

#[derive(Debug, Clone)]
pub(crate) struct JsonExportOutput {
    pub filename: String,
    pub content: String,
    pub mime_type: &'static str,
    pub exported_count: usize,
    pub total_count: usize,
    pub untranslated_count: usize,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ContainerFrame {
    Object { is_root: bool },
    Array,
}

#[inline]
fn is_forbidden_json_key(key: &str) -> bool {
    matches!(key, "__proto__" | "constructor" | "prototype")
}

#[inline]
fn is_reserved_wuwaterm_format(value: &str) -> bool {
    value.len() >= 9 && value.as_bytes()[..9].eq_ignore_ascii_case(b"wuwaterm-")
}

#[inline]
fn skip_json_ws(bytes: &[u8], pos: &mut usize) {
    while *pos < bytes.len() && matches!(bytes[*pos], b' ' | b'\t' | b'\n' | b'\r') {
        *pos += 1;
    }
}

#[inline]
fn hex_val(b: u8) -> Option<u16> {
    match b {
        b'0'..=b'9' => Some((b - b'0') as u16),
        b'a'..=b'f' => Some((b - b'a' + 10) as u16),
        b'A'..=b'F' => Some((b - b'A' + 10) as u16),
        _ => None,
    }
}

#[inline]
fn parse_hex4(bytes: &[u8]) -> Option<u16> {
    if bytes.len() < 4 {
        return None;
    }
    let h0 = hex_val(bytes[0])?;
    let h1 = hex_val(bytes[1])?;
    let h2 = hex_val(bytes[2])?;
    let h3 = hex_val(bytes[3])?;
    Some((h0 << 12) | (h1 << 8) | (h2 << 4) | h3)
}

/// Scans and decodes a strict RFC 8259 JSON string literal at `*pos`.
/// Returns `(start_byte, end_byte, decoded_string)`.
///
/// Escapes decoding to NUL, illegal C0 controls (anything in `0x00..=0x1F`
/// other than `\t`, `\n`, `\r`), or lone UTF-16 surrogates (`0xD800..=0xDFFF`)
/// fail with `structured_binary_content` once syntax of the literal is verified.
fn scan_json_string(
    body: &str,
    pos: &mut usize,
) -> Result<(usize, usize, String), StructuredError> {
    let bytes = body.as_bytes();
    let len = bytes.len();
    let start = *pos;
    if start >= len || bytes[start] != b'"' {
        return Err(StructuredError::new("structured_invalid_json"));
    }
    *pos += 1;

    let mut out = String::new();
    let mut chunk_start = *pos;
    let mut has_binary_content = false;

    while *pos < len {
        let b = bytes[*pos];
        if b == b'"' {
            if !has_binary_content {
                out.push_str(&body[chunk_start..*pos]);
            }
            *pos += 1;
            if has_binary_content {
                return Err(StructuredError::new("structured_binary_content"));
            }
            return Ok((start, *pos, out));
        }
        if b == b'\\' {
            if !has_binary_content {
                out.push_str(&body[chunk_start..*pos]);
            }
            *pos += 1;
            if *pos >= len {
                return Err(StructuredError::new("structured_invalid_json"));
            }
            let esc = bytes[*pos];
            *pos += 1;
            match esc {
                b'"' => {
                    if !has_binary_content {
                        out.push('"');
                    }
                }
                b'\\' => {
                    if !has_binary_content {
                        out.push('\\');
                    }
                }
                b'/' => {
                    if !has_binary_content {
                        out.push('/');
                    }
                }
                b'b' | b'f' => {
                    // \b (0x08) and \f (0x0C) are forbidden C0 control characters.
                    has_binary_content = true;
                }
                b'n' => {
                    if !has_binary_content {
                        out.push('\n');
                    }
                }
                b'r' => {
                    if !has_binary_content {
                        out.push('\r');
                    }
                }
                b't' => {
                    if !has_binary_content {
                        out.push('\t');
                    }
                }
                b'u' => {
                    if *pos + 4 > len {
                        return Err(StructuredError::new("structured_invalid_json"));
                    }
                    let Some(u1) = parse_hex4(&bytes[*pos..*pos + 4]) else {
                        return Err(StructuredError::new("structured_invalid_json"));
                    };
                    *pos += 4;
                    if (0xD800..=0xDBFF).contains(&u1) {
                        // High surrogate: valid only if immediately followed by a low surrogate.
                        let mut paired = false;
                        if *pos + 6 <= len && bytes[*pos] == b'\\' && bytes[*pos + 1] == b'u' {
                            if let Some(u2) = parse_hex4(&bytes[*pos + 2..*pos + 6]) {
                                if (0xDC00..=0xDFFF).contains(&u2) {
                                    *pos += 6;
                                    let cp = 0x10000
                                        + (((u1 as u32 - 0xD800) << 10) | (u2 as u32 - 0xDC00));
                                    if !has_binary_content {
                                        if let Some(ch) = char::from_u32(cp) {
                                            out.push(ch);
                                        }
                                    }
                                    paired = true;
                                }
                            }
                        }
                        if !paired {
                            has_binary_content = true;
                        }
                    } else if (0xDC00..=0xDFFF).contains(&u1) {
                        // Lone low surrogate.
                        has_binary_content = true;
                    } else if u1 <= 0x1F && !matches!(u1, 0x09 | 0x0A | 0x0D) {
                        has_binary_content = true;
                    } else if !has_binary_content {
                        if let Some(ch) = char::from_u32(u1 as u32) {
                            out.push(ch);
                        }
                    }
                }
                _ => return Err(StructuredError::new("structured_invalid_json")),
            }
            chunk_start = *pos;
        } else if b < 0x20 {
            // Raw unescaped control character inside a JSON string is invalid RFC 8259.
            return Err(StructuredError::new("structured_invalid_json"));
        } else {
            *pos += 1;
        }
    }

    Err(StructuredError::new("structured_invalid_json"))
}

/// Validates and advances past a strict RFC 8259 number literal without
/// converting it to a numeric type (preserving arbitrary-precision integers
/// and float formatting verbatim).
fn scan_json_number(bytes: &[u8], pos: &mut usize) -> Result<(), StructuredError> {
    let len = bytes.len();
    if *pos < len && bytes[*pos] == b'-' {
        *pos += 1;
    }
    if *pos >= len {
        return Err(StructuredError::new("structured_invalid_json"));
    }
    match bytes[*pos] {
        b'0' => {
            *pos += 1;
            // Leading zeros such as `01` are forbidden by RFC 8259.
            if *pos < len && bytes[*pos].is_ascii_digit() {
                return Err(StructuredError::new("structured_invalid_json"));
            }
        }
        b'1'..=b'9' => {
            *pos += 1;
            while *pos < len && bytes[*pos].is_ascii_digit() {
                *pos += 1;
            }
        }
        _ => return Err(StructuredError::new("structured_invalid_json")),
    }
    if *pos < len && bytes[*pos] == b'.' {
        *pos += 1;
        let frac_start = *pos;
        while *pos < len && bytes[*pos].is_ascii_digit() {
            *pos += 1;
        }
        if *pos == frac_start {
            return Err(StructuredError::new("structured_invalid_json"));
        }
    }
    if *pos < len && matches!(bytes[*pos], b'e' | b'E') {
        *pos += 1;
        if *pos < len && matches!(bytes[*pos], b'+' | b'-') {
            *pos += 1;
        }
        let exp_start = *pos;
        while *pos < len && bytes[*pos].is_ascii_digit() {
            *pos += 1;
        }
        if *pos == exp_start {
            return Err(StructuredError::new("structured_invalid_json"));
        }
    }
    Ok(())
}

fn scan_json_primitive(bytes: &[u8], pos: &mut usize) -> Result<(), StructuredError> {
    if bytes[*pos..].starts_with(b"true") {
        *pos += 4;
        return Ok(());
    }
    if bytes[*pos..].starts_with(b"false") {
        *pos += 5;
        return Ok(());
    }
    if bytes[*pos..].starts_with(b"null") {
        *pos += 4;
        return Ok(());
    }
    scan_json_number(bytes, pos)
}

pub(crate) fn parse_structured_json<'a>(raw: &'a str) -> Result<ParsedJson<'a>, StructuredError> {
    assert_valid_raw_text(raw)?;
    let (has_bom, body) = strip_bom(raw);
    let eol = detect_eol(body);
    let bytes = body.as_bytes();
    let len = bytes.len();

    let mut pos = 0usize;
    skip_json_ws(bytes, &mut pos);
    if pos >= len || !matches!(bytes[pos], b'{' | b'[') {
        return Err(StructuredError::new("structured_invalid_json"));
    }

    let mut stack: Vec<ContainerFrame> = Vec::with_capacity(16);
    let mut entries: Vec<JsonLeaf> = Vec::new();
    let mut source_slots: Vec<String> = Vec::new();
    let mut is_root_format_field = false;
    let mut has_reserved_format = false;
    let mut deferred_error: Option<StructuredError> = None;

    'parse: loop {
        let depth = stack.len();
        if depth > MAX_JSON_DEPTH {
            return Err(StructuredError::new("structured_too_deep"));
        }
        skip_json_ws(bytes, &mut pos);
        if pos >= len {
            return Err(StructuredError::new("structured_invalid_json"));
        }

        match bytes[pos] {
            b'{' => {
                if stack.len() >= MAX_JSON_DEPTH {
                    return Err(StructuredError::new("structured_too_deep"));
                }
                is_root_format_field = false;
                let is_root = stack.is_empty();
                pos += 1;
                skip_json_ws(bytes, &mut pos);
                if pos < len && bytes[pos] == b'}' {
                    pos += 1;
                    // Empty object completed as a value.
                } else {
                    stack.push(ContainerFrame::Object { is_root });
                    let (_, _, key) = scan_json_string(body, &mut pos)?;
                    if is_forbidden_json_key(&key) && deferred_error.is_none() {
                        deferred_error = Some(StructuredError::new("structured_forbidden_key"));
                    }
                    is_root_format_field = is_root && key == "format";
                    skip_json_ws(bytes, &mut pos);
                    if pos >= len || bytes[pos] != b':' {
                        return Err(StructuredError::new("structured_invalid_json"));
                    }
                    pos += 1;
                    continue 'parse;
                }
            }
            b'[' => {
                if stack.len() >= MAX_JSON_DEPTH {
                    return Err(StructuredError::new("structured_too_deep"));
                }
                is_root_format_field = false;
                pos += 1;
                skip_json_ws(bytes, &mut pos);
                if pos < len && bytes[pos] == b']' {
                    pos += 1;
                    // Empty array completed as a value.
                } else {
                    stack.push(ContainerFrame::Array);
                    continue 'parse;
                }
            }
            b'"' => {
                let (start, end, value) = scan_json_string(body, &mut pos)?;
                if is_root_format_field && is_reserved_wuwaterm_format(&value) {
                    has_reserved_format = true;
                }
                is_root_format_field = false;
                if !has_reserved_format && deferred_error.is_none() && !is_spec_blank(&value) {
                    let (slots, meta) = split_slots(&value);
                    if !slots.is_empty() {
                        if source_slots.len() + slots.len() > MAX_STRUCTURED_SEGMENTS {
                            deferred_error =
                                Some(StructuredError::new("structured_too_many_segments"));
                        } else {
                            source_slots.extend(slots);
                            entries.push(JsonLeaf {
                                start,
                                end,
                                original_text: value,
                                slot_meta: meta,
                            });
                        }
                    }
                }
            }
            _ => {
                is_root_format_field = false;
                scan_json_primitive(bytes, &mut pos)?;
            }
        }

        // Value completed: either advance to next sibling in enclosing container
        // or close completed containers.
        loop {
            let Some(&frame) = stack.last() else {
                break 'parse;
            };
            skip_json_ws(bytes, &mut pos);
            if pos >= len {
                return Err(StructuredError::new("structured_invalid_json"));
            }
            match frame {
                ContainerFrame::Object { is_root } => match bytes[pos] {
                    b',' => {
                        pos += 1;
                        skip_json_ws(bytes, &mut pos);
                        let (_, _, key) = scan_json_string(body, &mut pos)?;
                        if is_forbidden_json_key(&key) && deferred_error.is_none() {
                            deferred_error = Some(StructuredError::new("structured_forbidden_key"));
                        }
                        is_root_format_field = is_root && key == "format";
                        skip_json_ws(bytes, &mut pos);
                        if pos >= len || bytes[pos] != b':' {
                            return Err(StructuredError::new("structured_invalid_json"));
                        }
                        pos += 1;
                        continue 'parse;
                    }
                    b'}' => {
                        pos += 1;
                        stack.pop();
                    }
                    _ => return Err(StructuredError::new("structured_invalid_json")),
                },
                ContainerFrame::Array => match bytes[pos] {
                    b',' => {
                        pos += 1;
                        is_root_format_field = false;
                        continue 'parse;
                    }
                    b']' => {
                        pos += 1;
                        stack.pop();
                    }
                    _ => return Err(StructuredError::new("structured_invalid_json")),
                },
            }
        }
    }

    skip_json_ws(bytes, &mut pos);
    if pos != len {
        return Err(StructuredError::new("structured_invalid_json"));
    }

    // Syntax is 100% verified; now apply semantic rejections in deterministic priority:
    // reserved WuwaTerm schema -> forbidden key / too many segments -> no segments.
    if has_reserved_format {
        return Err(StructuredError::new("structured_reserved_wuwaterm_json"));
    }
    if let Some(err) = deferred_error {
        return Err(err);
    }

    let mut prev_end = 0usize;
    for entry in &entries {
        if entry.start < prev_end || entry.end <= entry.start || entry.end > len {
            return Err(StructuredError::new("structured_invalid_json"));
        }
        prev_end = entry.end;
    }

    if entries.is_empty() {
        return Err(StructuredError::new("structured_no_segments"));
    }

    Ok(ParsedJson {
        has_bom,
        eol,
        raw_body: Cow::Borrowed(body),
        entries,
        source_slots,
    })
}

pub(crate) fn validate_json_slots(
    parsed: &ParsedJson<'_>,
    resolved: &[Option<String>],
) -> Result<(usize, usize), StructuredError> {
    let mut cursor = 0usize;
    let mut translated_count = 0usize;
    let mut untranslated_count = 0usize;
    for entry in &parsed.entries {
        let translated = consume_resolved_slots(resolved, cursor, &entry.slot_meta)?;
        cursor += entry.slot_meta.slot_count;
        match translated {
            None => untranslated_count += 1,
            Some(_) => translated_count += 1,
        }
    }
    Ok((translated_count, untranslated_count))
}

pub(crate) fn export_json(
    parsed: &ParsedJson<'_>,
    filename: &str,
    resolved: &[Option<String>],
) -> Result<JsonExportOutput, StructuredError> {
    let mut replacements: Vec<(usize, usize, String)> = Vec::new();
    let mut cursor = 0usize;
    let mut exported = 0usize;
    let mut untranslated = 0usize;

    for entry in &parsed.entries {
        let slot_start = cursor;
        let slot_count = entry.slot_meta.slot_count;
        let taken = take_resolved_slots(resolved, slot_start, slot_count)?;
        cursor += slot_count;
        match taken {
            None => untranslated += 1,
            Some(slots) => {
                exported += 1;
                let unchanged = slots
                    .iter()
                    .zip(&parsed.source_slots[slot_start..slot_start + slot_count])
                    .all(|(a, b)| *a == b.as_str());
                if unchanged {
                    // Unchanged slots keep original JSON literal bytes verbatim (including
                    // mixed LF/CRLF newlines and escape sequences).
                    continue;
                }
                let translated = reassemble_slots(&slots, &entry.slot_meta);
                if translated != entry.original_text {
                    let literal = serde_json::to_string(&translated)
                        .map_err(|_| StructuredError::new("structured_invalid_json"))?;
                    replacements.push((entry.start, entry.end, literal));
                }
            }
        }
    }

    let mut out = String::with_capacity(parsed.raw_body.len() + 64);
    if parsed.has_bom {
        out.push('\u{FEFF}');
    }
    let mut position = 0usize;
    for (start, end, literal) in replacements {
        out.push_str(&parsed.raw_body[position..start]);
        out.push_str(&literal);
        position = end;
    }
    out.push_str(&parsed.raw_body[position..]);

    Ok(JsonExportOutput {
        filename: make_output_filename(filename, ".json", "-translated"),
        content: out,
        mime_type: "application/json;charset=utf-8",
        exported_count: exported,
        total_count: parsed.entries.len(),
        untranslated_count: untranslated,
    })
}
