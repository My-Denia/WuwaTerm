//! Line-local evidence shared by anchor harvesting and consistency review.
use crate::consistency_lqa::{SEGMENTS, TOTAL_TEXT_BYTES, endpoint, source_key};
use regex::Regex;
use serde::{Deserialize, Serialize};
use std::{collections::HashSet, sync::LazyLock};

pub(crate) type Pair = (String, String);

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    segments: Vec<Input>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Input {
    source_text: String,
    target_text: String,
    #[serde(default)]
    official_pairs: Vec<Pair>,
    #[serde(default)]
    already_established: Vec<Pair>,
}

#[derive(Serialize)]
struct Harvest {
    headings: Vec<(usize, String)>,
    renderings: Vec<Pair>,
    bounded: Vec<Pair>,
}

static HEADING: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^ {0,3}(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$").unwrap());
static LIST: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^(?:[-*+>]|[0-9]+[.)])[ \t]+").unwrap());
static QUOTE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"《([^《》]{1,40})》|[“「『]([^“”「」『』]{1,40})[”」』]|"([^"]{1,40})""#).unwrap()
});
static WHOLE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"^([^（）()，。；：、,.!?！？「『“”"']{1,30})[（(]([^（）()，。；：、,.!?！？「『“”"']{1,30})[）)]$"#).unwrap()
});
static ANNOTATION: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?:^|[^a-zA-Z0-9])([A-Z][A-Za-z0-9'’-]*(?:[ \t]+(?:[A-Z][A-Za-z0-9'’-]*|of|the|in|on|to|for|and)){0,5})[ \t]*[（(]([一-鿿]{1,12})[）)]").unwrap()
});

fn heading(line: &str) -> Option<(usize, &str)> {
    let bytes = line.as_bytes();
    let spaces = bytes.iter().take(3).take_while(|&&b| b == b' ').count();
    if bytes.get(spaces) != Some(&b'#') {
        return None;
    }
    let m = HEADING.captures(line)?;
    let text = m.get(2)?.as_str().trim();
    (!text.is_empty()).then_some((m[1].len(), text))
}

fn unlist(line: &str) -> &str {
    let line = line.trim();
    match line.as_bytes().first() {
        Some(b'-' | b'*' | b'+' | b'>' | b'0'..=b'9') => {
            LIST.find(line).map_or(line, |m| &line[m.end()..])
        }
        _ => line,
    }
}

fn speaker(line: &str) -> Option<&str> {
    if !line.contains([':', '：']) {
        return None;
    }
    let (label, body) = unlist(line).split_once([':', '：'])?;
    let label = label.trim();
    let label = heading(label)
        .map_or(label, |(_, title)| title)
        .trim_matches(|c: char| "“”「」『』《》\"'".contains(c))
        .trim();
    (!body.trim().is_empty()
        && (1..=30).contains(&label.chars().count())
        && !label.contains(|c: char| "，。；！？,.!?;".contains(c)))
    .then_some(label)
}

fn function_word(word: &str) -> bool {
    matches!(
        word.to_ascii_lowercase().as_str(),
        "a" | "about"
            | "across"
            | "after"
            | "again"
            | "against"
            | "all"
            | "along"
            | "also"
            | "although"
            | "among"
            | "an"
            | "and"
            | "another"
            | "any"
            | "are"
            | "around"
            | "as"
            | "at"
            | "be"
            | "because"
            | "before"
            | "behind"
            | "being"
            | "below"
            | "beside"
            | "between"
            | "beyond"
            | "both"
            | "but"
            | "by"
            | "can"
            | "could"
            | "despite"
            | "did"
            | "do"
            | "does"
            | "during"
            | "each"
            | "either"
            | "else"
            | "even"
            | "every"
            | "except"
            | "far"
            | "few"
            | "for"
            | "from"
            | "further"
            | "had"
            | "has"
            | "have"
            | "he"
            | "her"
            | "here"
            | "hers"
            | "herself"
            | "him"
            | "himself"
            | "his"
            | "how"
            | "however"
            | "i"
            | "if"
            | "in"
            | "inside"
            | "into"
            | "is"
            | "it"
            | "its"
            | "itself"
            | "just"
            | "may"
            | "me"
            | "might"
            | "more"
            | "most"
            | "much"
            | "must"
            | "my"
            | "myself"
            | "neither"
            | "no"
            | "nor"
            | "not"
            | "now"
            | "of"
            | "off"
            | "on"
            | "once"
            | "only"
            | "or"
            | "other"
            | "our"
            | "ours"
            | "ourselves"
            | "out"
            | "outside"
            | "over"
            | "own"
            | "same"
            | "she"
            | "should"
            | "since"
            | "so"
            | "some"
            | "still"
            | "such"
            | "than"
            | "that"
            | "the"
            | "their"
            | "theirs"
            | "them"
            | "themselves"
            | "then"
            | "there"
            | "these"
            | "they"
            | "this"
            | "those"
            | "though"
            | "through"
            | "thus"
            | "to"
            | "today"
            | "too"
            | "toward"
            | "towards"
            | "under"
            | "unless"
            | "until"
            | "up"
            | "upon"
            | "us"
            | "very"
            | "was"
            | "we"
            | "were"
            | "what"
            | "when"
            | "where"
            | "whether"
            | "which"
            | "while"
            | "who"
            | "whom"
            | "why"
            | "will"
            | "with"
            | "within"
            | "without"
            | "would"
            | "yet"
            | "you"
            | "your"
            | "yours"
            | "yourself"
            | "yourselves"
    )
}

fn proper(text: &str, minimum: usize) -> bool {
    let words: Vec<_> = text.split_whitespace().collect();
    (minimum..=6).contains(&words.len())
        && words.iter().enumerate().all(|(i, &w)| {
            if i > 0
                && i + 1 < words.len()
                && matches!(w, "of" | "the" | "in" | "on" | "to" | "for" | "and")
            {
                return true;
            }
            w.as_bytes()[0].is_ascii_uppercase()
                && !function_word(w)
                && w.trim_end_matches('.')
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b == b'-')
        })
}

fn quoted(line: &str) -> Option<(&str, bool)> {
    if !line.contains(['《', '“', '「', '『', '"']) {
        return None;
    }
    let mut spans = QUOTE.captures_iter(line);
    let m = spans.next()?;
    if spans.next().is_some() {
        return None;
    }
    let book = m.get(1).is_some();
    let span = m
        .get(1)
        .or_else(|| m.get(2))
        .or_else(|| m.get(3))?
        .as_str()
        .trim();
    if span.is_empty() || span.contains(|c: char| "。！？.!?".contains(c)) {
        return None;
    }
    if !book {
        let range = m.get(0)?.range();
        let mut outside = line[..range.start].chars().chain(line[range.end..].chars());
        if outside.all(|c| c.is_whitespace() || "，。；！？.!?;：:".contains(c))
            || speaker(line).is_some() && line[..range.start].contains([':', '：'])
        {
            return None;
        }
    }
    Some((span, book))
}

fn han(s: &str) -> bool {
    !s.is_empty() && s.chars().all(|c| ('一'..='鿿').contains(&c))
}

fn whole(line: &str) -> Option<(&str, &str)> {
    if !line.contains(['(', '（']) {
        return None;
    }
    let m = WHOLE.captures(unlist(line))?;
    let sides = (m.get(1)?.as_str().trim(), m.get(2)?.as_str().trim());
    [sides.0, sides.1]
        .iter()
        .all(|s| (han(s) && s.chars().count() <= 6) || proper(s, 1))
        .then_some(sides)
}

fn annotation(line: &str) -> Option<(&str, &str)> {
    if !line.contains(['(', '（']) {
        return None;
    }
    let mut matches = ANNOTATION.captures_iter(line);
    let m = matches.next()?;
    if matches.next().is_some() {
        return None;
    }
    let mut latin = m.get(1)?.as_str();
    while let Some((first, rest)) = latin.split_once(char::is_whitespace) {
        if !function_word(first) {
            break;
        }
        latin = rest.trim_start();
    }
    proper(latin, 1).then_some((latin, m.get(2)?.as_str()))
}

fn brackets(a: &str, b: &str) -> Option<Pair> {
    if !a.contains(['(', '（']) && !b.contains(['(', '（']) {
        return None;
    }
    let pair = match (whole(a), whole(b)) {
        (Some((x, y)), Some((u, v))) if x == u => (y, v),
        (Some((x, y)), Some((u, v))) if y == v || (x == v && y == u) => (x, u),
        _ => match (annotation(a), annotation(b)) {
            (Some((x, y)), Some((u, v))) if x == u => (y, v),
            (Some((x, y)), None) if b.contains(y) => (x, y),
            (Some((x, y)), None) if b.contains(x) => (y, x),
            (None, Some((x, y))) if a.contains(y) => (y, x),
            (None, Some((x, y))) if a.contains(x) => (x, y),
            _ => return None,
        },
    };
    Some((pair.0.into(), pair.1.into()))
}

fn title(line: &str) -> Option<&str> {
    let text = heading(line).map_or_else(|| unlist(line), |(_, t)| t);
    if text.ends_with('.') {
        return None;
    }
    if text.chars().nth(24).is_some()
        || text.contains(|c: char| "，。；！？,!?;:：（）()《》「」『』“”\"".contains(c))
    {
        return None;
    }
    let chapter = text.chars().any(|c| ('一'..='鿿').contains(&c))
        && text
            .chars()
            .all(|c| ('一'..='鿿').contains(&c) || c.is_numeric() || c.is_whitespace());
    // Only standalone titles admit a leading article. Quotes and
    // bracketed annotations retain their stricter name evidence.
    let latin = text.strip_prefix("The ").unwrap_or(text);
    (chapter || proper(latin, 1)).then_some(text)
}

// Keep all local observations for review. Only the ledger applies first-wins.
pub(crate) fn candidates(source: &str, target: &str) -> Vec<Pair> {
    if !source.bytes().any(|b| b == b'\n' || b == b'\r')
        && !target.bytes().any(|b| b == b'\n' || b == b'\r')
    {
        if source.is_empty() || target.is_empty() {
            return vec![];
        }
        let mut pairs = Vec::new();
        if let (Some(x), Some(y)) = (speaker(source), speaker(target)) {
            pairs.push((x.into(), y.into()));
        }
        if let (Some((x, p)), Some((y, q))) = (quoted(source), quoted(target)) {
            if p || q || proper(x, 2) || proper(y, 2) {
                pairs.push((x.into(), y.into()));
            }
        }
        if let Some(pair) = brackets(source, target) {
            pairs.push(pair);
        }
        if let (Some(x), Some(y)) = (title(source), title(target)) {
            pairs.push((x.into(), y.into()));
        }
        return pairs;
    }
    if source.lines().count() != target.lines().count() {
        return vec![];
    }
    let mut pairs = Vec::new();
    let aligned = source.lines().zip(target.lines());
    for (a, b) in aligned.clone() {
        if let (Some(x), Some(y)) = (speaker(a), speaker(b)) {
            pairs.push((x.into(), y.into()))
        }
    }
    for (a, b) in aligned.clone() {
        if let (Some((x, p)), Some((y, q))) = (quoted(a), quoted(b)) {
            if p || q || proper(x, 2) || proper(y, 2) {
                pairs.push((x.into(), y.into()))
            }
        }
    }
    pairs.extend(aligned.clone().filter_map(|(a, b)| brackets(a, b)));
    for (a, b) in aligned {
        if let (Some(x), Some(y)) = (title(a), title(b)) {
            pairs.push((x.into(), y.into()))
        }
    }
    pairs
}

fn strip_nul_and_cr(text: String) -> String {
    if !text.bytes().any(|b| b == b'\0' || b == b'\r') {
        return text;
    }
    text.replace('\0', "")
        .replace("\r\n", "\n")
        .replace('\r', "\n")
}

fn harvest(input: Input) -> Result<Harvest, &'static str> {
    let Input {
        source_text,
        target_text,
        official_pairs,
        already_established,
    } = input;
    if official_pairs.len() > 2000
        || already_established.len() > 2000
        || source_text.len() + target_text.len() > 65536
    {
        return Err("anchor_limit");
    }
    let source_text = strip_nul_and_cr(source_text);
    let target_text = strip_nul_and_cr(target_text);
    let headings = source_text
        .lines()
        .filter_map(heading)
        .map(|(d, t)| (d, t.into()))
        .collect();
    let mut seen: HashSet<_> = already_established
        .iter()
        .map(|(s, _)| source_key(s))
        .collect();
    let verified = official_pairs
        .into_iter()
        .filter(|(s, t)| source_text.contains(s) && target_text.contains(t));
    let side = |s: String| {
        s.trim()
            .chars()
            .take(60)
            .collect::<String>()
            .trim()
            .to_owned()
    };
    let renderings: Vec<_> = verified
        .chain(candidates(&source_text, &target_text))
        .map(|(s, t)| (side(s), side(t)))
        .filter(|(s, t)| !s.is_empty() && !t.is_empty() && s != t && seen.insert(source_key(s)))
        .collect();
    let mut used = 0;
    let bounded = renderings
        .iter()
        .take(12)
        .take_while(|(s, t)| {
            used += s.chars().count() + t.chars().count();
            used <= 720
        })
        .cloned()
        .collect();
    Ok(Harvest {
        headings,
        renderings,
        bounded,
    })
}

pub fn anchor_extract_v1_json(input: &str) -> String {
    endpoint(input, |req: Request| {
        if req.segments.len() > SEGMENTS {
            return Err("anchor_limit");
        }
        let mut total_text_bytes = 0usize;
        for seg in &req.segments {
            total_text_bytes = total_text_bytes
                .saturating_add(seg.source_text.len().saturating_add(seg.target_text.len()));
            if total_text_bytes > TOTAL_TEXT_BYTES {
                return Err("anchor_limit");
            }
        }
        req.segments
            .into_iter()
            .map(harvest)
            .collect::<Result<Vec<_>, _>>()
    })
}
