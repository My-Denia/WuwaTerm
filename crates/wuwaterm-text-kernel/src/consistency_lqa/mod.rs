//! Stateless review of an immutable, single-direction document snapshot.
mod normalize;
mod plan;
mod scan;
mod session;
#[cfg(test)]
mod tests;

use crate::anchor::Pair;
pub(crate) use normalize::source_key;
use normalize::{collision_key, target_key};
pub use session::LqaSession;
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::json;

pub(crate) const SEGMENTS: usize = 32_768;
const REQUEST_BYTES: usize = 8 * 1024 * 1024;
const TERMS: usize = 2000;
const DETAILS: usize = 65_536;
const RAW_HITS: usize = 4_194_304;

fn automaton<S: AsRef<[u8]>>(
    patterns: impl IntoIterator<Item = S>,
) -> Result<aho_corasick::AhoCorasick, &'static str> {
    aho_corasick::AhoCorasick::builder()
        .ascii_case_insensitive(true)
        .kind(Some(aho_corasick::AhoCorasickKind::ContiguousNFA))
        .build(patterns)
        .map_err(|_| "pattern_limit")
}

pub(crate) fn parse_request<I: DeserializeOwned>(input: &str) -> Result<I, &'static str> {
    if input.len() > REQUEST_BYTES {
        return Err("request_limit");
    }
    if !input.trim_start().starts_with('{') {
        return Err("invalid_request");
    }
    serde_json::from_str(input).map_err(|_| "invalid_request")
}

pub(crate) fn envelope(result: Result<impl Serialize, &'static str>) -> String {
    match result {
        Ok(data) => json!({"ok":true,"data":data}),
        Err(code) => json!({"ok":false,"error":{"code":code}}),
    }
    .to_string()
}

pub(crate) fn endpoint<I: DeserializeOwned, O: Serialize>(
    input: &str,
    run: impl FnOnce(I) -> Result<O, &'static str>,
) -> String {
    envelope(parse_request::<I>(input).and_then(run))
}

#[derive(Deserialize, Serialize, Clone, Copy, PartialEq)]
#[serde(rename_all = "lowercase")]
enum Direction {
    En,
    Zh,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Segment {
    source: String,
    target: String,
    #[serde(default)]
    protected: bool,
    #[serde(default)]
    ignored: bool,
}

#[derive(Deserialize, Clone, Copy, PartialEq)]
#[serde(rename_all = "snake_case")]
enum Kind {
    Prefer,
    Avoid,
    DoNotTranslate,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Rule {
    direction: Direction,
    source: String,
    target: String,
    kind: Kind,
}

impl Rule {
    fn expected(&self) -> &str {
        if self.kind == Kind::DoNotTranslate {
            self.source.trim()
        } else {
            self.target.trim()
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Snapshot {
    direction: Direction,
    segments: Vec<Segment>,
    #[serde(default)]
    terms: Vec<Rule>,
    #[serde(default)]
    official_pairs: Vec<Pair>,
    #[serde(default)]
    truncated: bool,
}

/// Stateless scan request: a snapshot with optional review details.
/// Kept separate from [`Snapshot`] because `flatten` cannot
/// be combined with `deny_unknown_fields`, and every other field must stay
/// strictly validated.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ScanRequest {
    direction: Direction,
    segments: Vec<Segment>,
    #[serde(default)]
    terms: Vec<Rule>,
    #[serde(default)]
    official_pairs: Vec<Pair>,
    #[serde(default)]
    truncated: bool,
    #[serde(default)]
    include_anchor_renderings: bool,
    #[serde(default)]
    include_positions: bool,
}

impl ScanRequest {
    fn into_snapshot(self) -> Snapshot {
        Snapshot {
            direction: self.direction,
            segments: self.segments,
            terms: self.terms,
            official_pairs: self.official_pairs,
            truncated: self.truncated,
        }
    }
}

/// Options accepted by a cached session scan (the snapshot lives in the session).
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ScanOptions {
    #[serde(default)]
    include_anchor_renderings: bool,
    #[serde(default)]
    include_positions: bool,
}

pub fn lqa_scan_v1_json(input: &str) -> String {
    endpoint(input, |req: ScanRequest| {
        let options = ScanOptions {
            include_anchor_renderings: req.include_anchor_renderings,
            include_positions: req.include_positions,
        };
        let doc = req.into_snapshot();
        let analysis = scan::analyze(&doc)?;
        Ok(analysis.report.details(&doc, &analysis.local, options))
    })
}

pub fn lqa_plan_v1_json(input: &str) -> String {
    endpoint(input, plan::plan)
}
