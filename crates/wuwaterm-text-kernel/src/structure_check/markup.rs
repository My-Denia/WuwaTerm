//! Linear-time markup placeholder scanner and tag-nesting validator.
//!
//! Matches Python `_MARKUP_RE` with zero backtracking and without requiring
//! `regex`'s Unicode property tables (`default-features = false`).

use std::collections::{HashMap, HashSet};
use std::sync::OnceLock;

use regex::Regex;

use crate::text_spans::{count_utf8_scalars, is_py_isspace};

use super::unicode::{CAT_ND, structure_category_code};
use super::{StructureFinding, StructureSpan, alnum_after, alnum_before};

#[derive(Clone, Debug)]
pub(crate) struct TagInfo {
    pub(crate) is_closing: bool,
    pub(crate) is_self_closing: bool,
    pub(crate) name: String,
    /// Byte range of the attribute payload inside the token text.
    ///
    /// Kept as a range so the existing `structure-check-v1` path pays no
    /// parsing or allocation for attributes it never reads; the paired-tag
    /// integrity determination reads it through `attribute_signature`.
    pub(crate) attribute_range: (usize, usize),
}

#[derive(Clone, Debug)]
pub(crate) struct MarkupToken {
    pub(super) span: StructureSpan,
    pub(super) byte_start: usize,
    pub(super) byte_end: usize,
    key: String,
    pub(crate) tag_info: Option<TagInfo>,
}

const INTERNAL_PLACEHOLDER_PATTERN: &str = r"__WUWA_(?:TERM|HTML)_[0-9a-f]{16}_[0-9]{4,}__";
const TAG_PATTERN: &str = r"</?[A-Za-z][A-Za-z0-9_-]{0,31}(?:[ =/][^<>\n]{0,96})?>";

fn internal_placeholder_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(INTERNAL_PLACEHOLDER_PATTERN).expect("valid INTERNAL_PLACEHOLDER_RE"))
}

fn tag_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(TAG_PATTERN).expect("valid TAG_RE"))
}

/// Combined linear-time candidate pattern for all six markup forms:
/// opaque WuwaTerm tokens, double braces, gender switches, single braces,
/// HTML/game tags (excluding `SapTag` below), and printf conversions.
fn markup_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        let mut pattern = String::from(INTERNAL_PLACEHOLDER_PATTERN);
        pattern.push_str(concat!(
            r"|\{\{[^{}\x09-\x0D\x1C-\x1F ]{1,64}\}\}",
            r"|\{[A-Za-z_][A-Za-z0-9_]*=[^{};<>\n]{0,64}(?:;[A-Za-z_][A-Za-z0-9_]*=[^{};<>\n]{0,64})+\}",
            r"|\{[^{}\x09-\x0D\x1C-\x1F ]{1,64}\}|",
        ));
        pattern.push_str(TAG_PATTERN);
        pattern.push_str(
            r"|%(?:(?:[0-9]|[^\x00-\x7F])+\$)?[+#-]*0*(?:[1-9](?:[0-9]|[^\x00-\x7F])*)?(?:\.(?:[0-9]|[^\x00-\x7F])+)?[diouxXeEfFgGcrs]",
        );
        Regex::new(&pattern).expect("valid MARKUP_RE")
    })
}

/// Extract every `__WUWA_(TERM|HTML)_...__` token in `text` as `(start_scalar, end_scalar, text)`.
pub fn extract_internal_placeholders(text: &str) -> Vec<(usize, usize, String)> {
    if !text.contains("__WUWA_") {
        return Vec::new();
    }
    let bytes = text.as_bytes();
    let mut out = Vec::new();
    let (mut cursor_byte, mut cursor_scalar) = (0usize, 0usize);
    for m in internal_placeholder_re().find_iter(text) {
        cursor_scalar += count_utf8_scalars(&bytes[cursor_byte..m.start()]);
        let end_scalar = cursor_scalar + count_utf8_scalars(&bytes[m.start()..m.end()]);
        out.push((cursor_scalar, end_scalar, m.as_str().to_string()));
        cursor_byte = m.end();
        cursor_scalar = end_scalar;
    }
    out
}

fn gender_switch_key(slice: &str) -> Option<String> {
    let inner = slice.strip_prefix('{')?.strip_suffix('}')?;
    let mut normalized = String::from("{");
    let mut count = 0usize;
    for part in inner.split(';') {
        let (key, val) = part.split_once('=')?;
        let kb = key.as_bytes();
        let valid_key = kb.first().is_some_and(|&b| b.is_ascii_alphabetic() || b == b'_')
            && kb[1..].iter().all(|&b| b.is_ascii_alphanumeric() || b == b'_');
        let valid_val = val.chars().count() <= 64
            && !val.chars().any(|c| matches!(c, '{' | '}' | '<' | '>' | '\n'));
        if !valid_key || !valid_val {
            return None;
        }
        if count > 0 {
            normalized.push(';');
        }
        normalized.push_str(key);
        normalized.push('=');
        count += 1;
    }
    if count >= 2 {
        normalized.push('}');
        Some(normalized)
    } else {
        None
    }
}

fn parse_tag_info(slice: &str) -> Option<TagInfo> {
    let bytes = slice.as_bytes();
    let is_closing = bytes.get(1) == Some(&b'/');
    let name_start = if is_closing { 2 } else { 1 };
    let name_end = name_start
        + bytes[name_start..]
            .iter()
            .position(|&b| matches!(b, b' ' | b'=' | b'/' | b'>'))?;
    let name = &slice[name_start..name_end];
    if name == "SapTag" {
        return None;
    }
    let is_self_closing = slice.ends_with("/>");
    let body_end = slice.len() - 1; // the closing '>'
    let attributes_end = if is_self_closing {
        body_end - 1 // the '/'
    } else {
        body_end
    };
    Some(TagInfo {
        is_closing,
        is_self_closing,
        name: name.to_string(),
        attribute_range: (name_end, attributes_end),
    })
}

/// Identity of a tag's attribute text.
///
/// Everything is compared exactly as written: order, spacing and quoting are
/// part of the existing contract. The one exception is `ano`, whose payload is
/// the localizable reading of the annotated text; that reading is dropped while
/// any attribute after it stays exact.
pub fn attribute_signature(name: &str, rest: &str) -> String {
    if name != "ano" {
        return rest.to_string();
    }
    let trimmed = rest.trim_start();
    let Some(after_eq) = trimmed.strip_prefix('=') else {
        return rest.to_string();
    };
    let payload = after_eq.trim_start();
    let (_reading, tail) = split_ano_reading(payload);
    format!("ano{tail}")
}

/// Split an `ano` payload into its localizable reading and whatever follows.
/// A reading may contain whitespace (Korean and Japanese readings do), so a
/// split only happens at `name=`.
fn split_ano_reading(payload: &str) -> (&str, &str) {
    for (index, ch) in payload.char_indices() {
        if !ch.is_whitespace() {
            continue;
        }
        let after = &payload[index + ch.len_utf8()..];
        if begins_named_attribute(after) {
            return (&payload[..index], &payload[index..]);
        }
    }
    (payload, "")
}

fn begins_named_attribute(text: &str) -> bool {
    let mut chars = text.char_indices();
    let Some((_, first)) = chars.next() else {
        return false;
    };
    if !(first.is_ascii_alphabetic() || first == '_') {
        return false;
    }
    for (index, ch) in chars {
        if ch.is_ascii_alphanumeric() || matches!(ch, '_' | '-' | ':') {
            continue;
        }
        if ch.is_whitespace() {
            return text[index..].trim_start().starts_with('=');
        }
        return ch == '=';
    }
    false
}

fn is_valid_printf(text: &str, start: usize, end: usize) -> bool {
    !alnum_before(text, start)
        && !alnum_after(text, end)
        && text[start..end]
            .chars()
            .all(|c| c.is_ascii() || structure_category_code(c) == CAT_ND)
}

pub(crate) fn markup_tokens(text: &str) -> Vec<MarkupToken> {
    let re = markup_re();
    let mut tokens = Vec::new();
    let (mut search_pos, mut cursor_byte, mut cursor_scalar) = (0usize, 0usize, 0usize);

    while let Some(m) = re.find_at(text, search_pos) {
        let (start, end, slice) = (m.start(), m.end(), m.as_str());
        let accepted = match slice.as_bytes()[0] {
            b'_' => Some((None, None)),
            b'{' if slice.starts_with("{{") => {
                (!slice.chars().any(is_py_isspace)).then_some((None, None))
            }
            b'{' => gender_switch_key(slice)
                .map(|key| (Some(key), None))
                .or_else(|| (!slice.chars().any(is_py_isspace)).then_some((None, None))),
            b'<' => parse_tag_info(slice).map(|info| (None, Some(info))),
            b'%' => is_valid_printf(text, start, end).then_some((None, None)),
            _ => None,
        };

        if let Some((custom_key, tag_info)) = accepted {
            cursor_scalar += count_utf8_scalars(&text.as_bytes()[cursor_byte..start]);
            let end_scalar = cursor_scalar + count_utf8_scalars(slice.as_bytes());
            tokens.push(MarkupToken {
                span: StructureSpan {
                    start: cursor_scalar,
                    end: end_scalar,
                    text: slice.to_string(),
                },
                byte_start: start,
                byte_end: end,
                key: custom_key.unwrap_or_else(|| slice.to_string()),
                tag_info,
            });
            cursor_byte = end;
            cursor_scalar = end_scalar;
            search_pos = end;
        } else {
            // Opener (`{`, `<`, `%`) is always 1 ASCII byte; resume right after it
            // so inner tokens (e.g. `{0}` inside `<SapTag={0}>`) are never skipped.
            search_pos = start + 1;
        }
    }
    tokens
}

fn unbalanced_tags<'a>(
    tokens: &'a [MarkupToken],
    closing_names: &HashSet<&str>,
) -> Vec<&'a MarkupToken> {
    let mut stack: Vec<(&str, &'a MarkupToken)> = Vec::new();
    let mut offending: Vec<&'a MarkupToken> = Vec::new();
    for token in tokens {
        let Some(tag) = token.tag_info.as_ref() else {
            continue;
        };
        if tag.is_self_closing || !closing_names.contains(tag.name.as_str()) {
            continue;
        }
        if !tag.is_closing {
            stack.push((tag.name.as_str(), token));
        } else if stack.last().is_some_and(|&(name, _)| name == tag.name) {
            stack.pop();
        } else {
            offending.push(token);
        }
    }
    offending.extend(stack.into_iter().map(|(_, token)| token));
    offending.sort_by_key(|token| token.span.start);
    offending
}

fn collect_unmatched(
    primary: &[MarkupToken],
    other: &[MarkupToken],
    rule_id: &'static str,
    is_source: bool,
    findings: &mut Vec<StructureFinding>,
) {
    let mut counts: HashMap<&str, usize> = HashMap::new();
    for token in other {
        *counts.entry(token.key.as_str()).or_insert(0) += 1;
    }
    for token in primary {
        if let Some(cnt) = counts.get_mut(token.key.as_str()) {
            if *cnt > 0 {
                *cnt -= 1;
                continue;
            }
        }
        findings.push(StructureFinding {
            rule_id,
            source_span: is_source.then(|| token.span.clone()),
            target_span: (!is_source).then(|| token.span.clone()),
        });
    }
}

pub const MARKUP_KIND_INTERNAL_PLACEHOLDER: u8 = 0;
pub const MARKUP_KIND_TAG: u8 = 1;
pub const MARKUP_KIND_OTHER: u8 = 2;

/// Extract markup tokens in reading order as `(start_scalar, end_scalar, text, kind)`.
///
/// `kind` is `0` for internal `__WUWA_(TERM|HTML)_...__` placeholders, `1` for
/// inline tags (excluding `SapTag`), and `2` for braces, gender switches and
/// printf conversions.
pub fn extract_markup_tokens(text: &str) -> Vec<(usize, usize, String, u8)> {
    markup_tokens(text)
        .into_iter()
        .map(|token| {
            let kind = if token.tag_info.is_some() {
                MARKUP_KIND_TAG
            } else if token.span.text.as_bytes().first() == Some(&b'_') {
                MARKUP_KIND_INTERNAL_PLACEHOLDER
            } else {
                MARKUP_KIND_OTHER
            };
            (token.span.start, token.span.end, token.span.text, kind)
        })
        .collect()
}

/// Whether `text` is one `{Male=...;Female=...}` switch (accepting fullwidth `；`).
pub fn is_gender_switch(text: &str) -> bool {
    if text.contains('；') {
        gender_switch_key(&text.replace('；', ";")).is_some()
    } else {
        gender_switch_key(text).is_some()
    }
}

/// Whether `attrs` starts with a `name = value` attribute assignment.
fn begins_attr_pair(attrs: &str) -> bool {
    let mut chars = attrs.char_indices();
    let Some((_, first)) = chars.next() else {
        return false;
    };
    if !(first.is_ascii_alphabetic() || matches!(first, '_' | ':')) {
        return false;
    }
    let mut eq_start: Option<usize> = None;
    for (index, ch) in chars {
        if ch.is_ascii_alphanumeric() || matches!(ch, '_' | '.' | ':' | '-') {
            continue;
        }
        eq_start = Some(index);
        break;
    }
    let Some(idx) = eq_start else {
        return false;
    };
    let rest = attrs[idx..].trim_start_matches(is_py_isspace);
    let Some(after_eq) = rest.strip_prefix('=') else {
        return false;
    };
    let value = after_eq.trim_start_matches(is_py_isspace);
    let mut value_chars = value.chars();
    let Some(quote_or_first) = value_chars.next() else {
        return false;
    };
    match quote_or_first {
        '"' | '\'' => value_chars.any(|ch| ch == quote_or_first),
        ch => !is_py_isspace(ch) && !matches!(ch, '=' | '<' | '>' | '`'),
    }
}

fn scan_tags(text: &str) -> Vec<(usize, usize, TagInfo)> {
    if !text.contains('<') {
        return Vec::new();
    }
    let re = tag_re();
    let mut out = Vec::new();
    let mut search_pos = 0usize;
    while let Some(m) = re.find_at(text, search_pos) {
        if let Some(info) = parse_tag_info(m.as_str()) {
            out.push((m.start(), m.end(), info));
            search_pos = m.end();
        } else {
            // Excluded `<SapTag...>` wrapper: advance past `<` so inner tags are never skipped.
            search_pos = m.start() + 1;
        }
    }
    out
}

/// Extract inline tag tokens in reading order (excluding `SapTag`), scanning
/// tags independently of brace placeholders so tags nested inside `{...}`
/// (e.g. `{<b>x}`) are still detected.
pub fn extract_tags(text: &str) -> Vec<String> {
    scan_tags(text)
        .into_iter()
        .map(|(start, end, _)| text[start..end].to_string())
        .collect()
}

/// Compare prose in order, allowing tag edits and whitespace regrouping.
///
/// A lone angle-bracket word or phrase can be prose (e.g. `<Traveler>`).
/// A mismatched opener may lack its own closer, but an explicit attribute
/// assignment still identifies markup (e.g. `<color=Red>text</te>`).
pub fn same_tag_repair_body(source: &str, draft: &str, retry: &str) -> bool {
    fn closing_names(tags: &[(usize, usize, TagInfo)]) -> HashSet<&str> {
        tags.iter()
            .filter_map(|(_, _, tag)| tag.is_closing.then_some(tag.name.as_str()))
            .collect()
    }

    fn strip_tags(text: &str, tags: &[(usize, usize, TagInfo)], names: &HashSet<&str>) -> String {
        let mut out = String::with_capacity(text.len());
        let mut cursor = 0usize;
        for (start, end, tag) in tags {
            let (start, end) = (*start, *end);
            let is_markup = if names.contains(tag.name.as_str()) || tag.is_self_closing {
                true
            } else {
                let raw = &text[start..end];
                let rest = &raw[1 + tag.name.len()..raw.len() - 1];
                let attrs = if rest.starts_with('=') {
                    &raw[1..raw.len() - 1]
                } else {
                    rest.trim_start_matches(is_py_isspace)
                };
                begins_attr_pair(attrs)
            };
            if is_markup {
                out.push_str(&text[cursor..start]);
                cursor = end;
            }
        }
        out.push_str(&text[cursor..]);
        out
    }

    let source_tags = scan_tags(source);
    let source_names = closing_names(&source_tags);

    let draft_tags = scan_tags(draft);
    let mut draft_names = closing_names(&draft_tags);
    draft_names.extend(source_names.iter().copied());
    let draft_body = strip_tags(draft, &draft_tags, &draft_names);

    let retry_tags = scan_tags(retry);
    let mut retry_names = closing_names(&retry_tags);
    retry_names.extend(source_names.iter().copied());
    let retry_body = strip_tags(retry, &retry_tags, &retry_names);

    draft_body
        .split(is_py_isspace)
        .filter(|s| !s.is_empty())
        .eq(retry_body.split(is_py_isspace).filter(|s| !s.is_empty()))
}

pub(crate) fn markup_findings(
    source_tokens: &[MarkupToken],
    target_tokens: &[MarkupToken],
) -> Vec<StructureFinding> {
    let mut findings = Vec::new();
    collect_unmatched(source_tokens, target_tokens, "placeholder_missing", true, &mut findings);
    collect_unmatched(target_tokens, source_tokens, "placeholder_unexpected", false, &mut findings);
    if !findings.is_empty() {
        return findings;
    }
    let closing: HashSet<&str> = source_tokens
        .iter()
        .filter_map(|token| {
            token.tag_info.as_ref().filter(|t| t.is_closing).map(|t| t.name.as_str())
        })
        .collect();
    if !unbalanced_tags(source_tokens, &closing).is_empty() {
        return Vec::new();
    }
    unbalanced_tags(target_tokens, &closing)
        .into_iter()
        .map(|token| StructureFinding {
            rule_id: "tag_unbalanced",
            source_span: None,
            target_span: Some(token.span.clone()),
        })
        .collect()
}
