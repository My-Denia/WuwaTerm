//! Stateless review of an immutable, single-direction document snapshot.
mod normalize;
mod plan;
mod scan;
#[cfg(test)]
mod tests;

use crate::anchor::Pair;
pub(crate) use normalize::source_key;
use normalize::{collision_key, target_key};
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::json;

const SEGMENTS: usize = 512;
const TERMS: usize = 2000;
const DETAILS: usize = 4096;
const RAW_HITS: usize = 65_536;

fn automaton<S: AsRef<[u8]>>(
    patterns: impl IntoIterator<Item = S>,
) -> Result<aho_corasick::AhoCorasick, &'static str> {
    aho_corasick::AhoCorasick::builder()
        .ascii_case_insensitive(true)
        .kind(Some(aho_corasick::AhoCorasickKind::ContiguousNFA))
        .build(patterns)
        .map_err(|_| "pattern_limit")
}

pub(crate) fn endpoint<I: DeserializeOwned, O: Serialize>(
    input: &str,
    run: impl FnOnce(I) -> Result<O, &'static str>,
) -> String {
    let result = if input.len() > 8 * 1024 * 1024 {
        Err("request_limit")
    } else if !input.trim_start().starts_with('{') {
        Err("invalid_request")
    } else {
        serde_json::from_str(input)
            .map_err(|_| "invalid_request")
            .and_then(run)
    };
    match result {
        Ok(data) => json!({"ok":true,"data":data}),
        Err(code) => json!({"ok":false,"error":{"code":code}}),
    }
    .to_string()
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

pub fn lqa_scan_v1_json(input: &str) -> String {
    endpoint(input, |doc: Snapshot| Ok(scan::analyze(&doc)?.report))
}

pub fn lqa_plan_v1_json(input: &str) -> String {
    endpoint(input, plan::plan)
}
