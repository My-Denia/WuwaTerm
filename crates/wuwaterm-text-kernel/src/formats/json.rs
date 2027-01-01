//! Iterative, depth-bounded traversal of localization JSON. serde_json reads
//! scalar tokens. Only changed string literals are spliced back into the input.

use std::borrow::Cow;
use std::collections::HashSet;

use serde::de::IgnoredAny;

use crate::formats::slots::{
    SlotMeta, assert_translatable_text, assert_valid_raw_text, consume_resolved_slots, detect_eol, is_spec_blank,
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

enum Frame {
    Object(HashSet<String>),
    Array,
}

fn invalid_json() -> StructuredError {
    StructuredError::new("structured_invalid_json")
}

fn skip_ws(input: &str) -> &str {
    input.trim_start_matches([' ', '\n', '\r', '\t'])
}

fn consume(input: &mut &str, punctuation: char) -> bool {
    if let Some(rest) = input.strip_prefix(punctuation) {
        *input = skip_ws(rest);
        true
    } else {
        false
    }
}

// IgnoredAny checks scalar syntax without converting even very large numbers
// to floats. Containers are handled separately so depth is checked on entry.
fn scalar<'a>(input: &mut &'a str) -> Result<&'a str, StructuredError> {
    let source = *input;
    let mut stream = serde_json::Deserializer::from_str(source).into_iter::<IgnoredAny>();
    stream.next().ok_or_else(invalid_json)?.map_err(|_| invalid_json())?;
    let (literal, rest) = source.split_at(stream.byte_offset());
    *input = skip_ws(rest);
    Ok(literal)
}

fn decode_string(literal: &str) -> Result<String, StructuredError> {
    // After syntax validation, a string that cannot decode as UTF-8 contains
    // an unpaired surrogate. Never forward parser diagnostics or source text.
    let value: String = serde_json::from_str(literal)
        .map_err(|_| StructuredError::new("structured_binary_content"))?;
    assert_translatable_text(&value)?;
    Ok(value)
}

pub(crate) fn parse_structured_json(raw: &str) -> Result<ParsedJson<'_>, StructuredError> {
    assert_valid_raw_text(raw)?;
    let (has_bom, body) = strip_bom(raw);
    let eol = detect_eol(body);
    let mut input = skip_ws(body);
    if !input.starts_with(['{', '[']) {
        return Err(invalid_json());
    }

    let mut stack = Vec::new();
    let mut entries = Vec::new();
    let mut source_slots = Vec::new();
    let mut deferred_error = None;
    let mut reserved = false;

    'value: loop {
        let depth = stack.len();
        let mut format_field = false;
        if let Some(Frame::Object(keys)) = stack.last_mut() {
            if !input.starts_with('"') {
                return Err(invalid_json());
            }
            let key = decode_string(scalar(&mut input)?)?;
            if !consume(&mut input, ':') {
                return Err(invalid_json());
            }
            format_field = depth == 1 && key == "format";
            if matches!(key.as_str(), "__proto__" | "constructor" | "prototype") {
                deferred_error.get_or_insert_with(|| StructuredError::new("structured_forbidden_key"));
            }
            if !keys.insert(key) {
                deferred_error.get_or_insert_with(invalid_json);
            }
        }

        if input.starts_with(['{', '[']) {
            if depth >= MAX_JSON_DEPTH {
                return Err(StructuredError::new("structured_too_deep"));
            }
            if consume(&mut input, '{') {
                if !consume(&mut input, '}') {
                    stack.push(Frame::Object(HashSet::new()));
                    continue;
                }
            } else {
                consume(&mut input, '[');
                if !consume(&mut input, ']') {
                    stack.push(Frame::Array);
                    continue;
                }
            }
        } else {
            let start = body.len() - input.len();
            let literal = scalar(&mut input)?;
            if literal.starts_with('"') {
                let value = decode_string(literal)?;
                if format_field && value.get(..9).is_some_and(|p| p.eq_ignore_ascii_case("wuwaterm-")) {
                    reserved = true;
                }
                if !reserved && deferred_error.is_none() && !is_spec_blank(&value) {
                    let (slots, slot_meta) = split_slots(&value);
                    if source_slots.len() + slots.len() > MAX_STRUCTURED_SEGMENTS {
                        deferred_error = Some(StructuredError::new("structured_too_many_segments"));
                    } else if !slots.is_empty() {
                        source_slots.extend(slots);
                        entries.push(JsonLeaf {
                            start,
                            end: start + literal.len(),
                            original_text: value,
                            slot_meta,
                        });
                    }
                }
            }
        }

        while let Some(frame) = stack.last() {
            if consume(&mut input, ',') {
                continue 'value;
            }
            let close = match frame {
                Frame::Object(_) => '}',
                Frame::Array => ']',
            };
            if !consume(&mut input, close) {
                return Err(invalid_json());
            }
            stack.pop();
        }
        break;
    }

    if !input.is_empty() {
        return Err(invalid_json());
    }
    // Validate the entire syntax before reporting semantic errors.
    if reserved {
        return Err(StructuredError::new("structured_reserved_wuwaterm_json"));
    }
    if let Some(err) = deferred_error {
        return Err(err);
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
