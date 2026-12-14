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
struct TagInfo {
    is_closing: bool,
    is_self_closing: bool,
    name: String,
}

#[derive(Clone, Debug)]
pub(crate) struct MarkupToken {
    pub(super) span: StructureSpan,
    pub(super) byte_start: usize,
    pub(super) byte_end: usize,
    key: String,
    tag_info: Option<TagInfo>,
}

/// Combined linear-time candidate pattern for all six markup forms:
/// opaque WuwaTerm tokens, double braces, gender switches, single braces,
/// HTML/game tags (excluding `SapTag` below), and printf conversions.
fn markup_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(concat!(
            r"__WUWA_(?:TERM|HTML)_[0-9a-f]{16}_[0-9]{4,}__",
            r"|\{\{[^{}\x09-\x0D\x1C-\x1F ]{1,64}\}\}",
            r"|\{[A-Za-z_][A-Za-z0-9_]*=[^{};<>\n]{0,64}(?:;[A-Za-z_][A-Za-z0-9_]*=[^{};<>\n]{0,64})+\}",
            r"|\{[^{}\x09-\x0D\x1C-\x1F ]{1,64}\}",
            r"|</?[A-Za-z][A-Za-z0-9_-]{0,31}(?:[ =/][^<>\n]{0,96})?>",
            r"|%(?:(?:[0-9]|[^\x00-\x7F])+\$)?[+#-]*0*(?:[1-9](?:[0-9]|[^\x00-\x7F])*)?(?:\.(?:[0-9]|[^\x00-\x7F])+)?[diouxXeEfFgGcrs]",
        ))
        .expect("valid MARKUP_RE")
    })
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
    (name != "SapTag").then(|| TagInfo {
        is_closing,
        is_self_closing: slice.ends_with("/>"),
        name: name.to_string(),
    })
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
