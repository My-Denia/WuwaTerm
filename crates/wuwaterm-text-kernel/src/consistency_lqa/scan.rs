use super::normalize::boundary;
use super::*;
use crate::aho_corasick::{RawMatch, TermPattern, select_longest_non_overlapping};
use crate::anchor::candidates;
use aho_corasick::{AhoCorasick, AhoCorasickKind};
use std::collections::{BTreeMap, HashSet};

#[derive(Serialize)]
pub(super) struct Variant {
    pub target: String,
    count: usize,
    first_segment: usize,
}

#[derive(Serialize)]
pub(super) struct Report {
    direction: Direction,
    pub variants: BTreeMap<String, BTreeMap<String, Variant>>,
    drifts: BTreeMap<usize, Vec<usize>>,
    collisions: Vec<usize>,
    pub truncated: bool,
}

pub(super) struct Analysis {
    pub report: Report,
    pub local: Vec<Vec<Pair>>,
    pub official: HashSet<String>,
    pub applicable: Vec<HashSet<usize>>,
}

fn automaton(patterns: &[TermPattern]) -> Result<AhoCorasick, &'static str> {
    AhoCorasick::builder()
        .ascii_case_insensitive(true)
        .kind(Some(AhoCorasickKind::ContiguousNFA))
        .build(patterns.iter().map(|p| &p.surface))
        .map_err(|_| "pattern_limit")
}

// Bound raw hits before materializing overlapping suffixes. Filtering
// boundaries after longest selection could suppress a valid shorter hit.
fn hits(
    engine: &AhoCorasick,
    patterns: &[TermPattern],
    text: &str,
    budget: &mut usize,
) -> Option<Vec<RawMatch>> {
    let mut matches = Vec::new();
    let mut scalar = 0;
    let mut previous = 0;
    for m in engine.find_overlapping_iter(text) {
        *budget = budget.checked_sub(1)?;
        if !boundary(text, m.start(), m.end()) {
            continue;
        }
        let idx = m.pattern().as_usize();
        // Standard overlapping iteration emits nondecreasing byte ends.
        scalar += text[previous..m.end()].chars().count();
        previous = m.end();
        matches.push(RawMatch {
            start: scalar - patterns[idx].scalar_len,
            end: scalar,
            order: patterns[idx].order,
            pattern_idx: idx,
        });
    }
    Some(matches)
}

pub(super) fn analyze(doc: &Snapshot) -> Result<Analysis, &'static str> {
    let mut report = Report {
        direction: doc.direction,
        variants: BTreeMap::new(),
        drifts: BTreeMap::new(),
        collisions: vec![],
        truncated: doc.truncated
            || doc.segments.len() > SEGMENTS
            || doc.terms.len() > TERMS
            || doc.official_pairs.len() > TERMS,
    };
    let official: HashSet<_> = doc
        .official_pairs
        .iter()
        .take(TERMS)
        .map(|(s, _)| collision_key(s))
        .collect();
    let mut sources = Vec::new();
    let mut targets = Vec::new();
    let mut seen = HashSet::new();
    for (i, rule) in doc.terms.iter().take(TERMS).enumerate() {
        if rule.direction != doc.direction {
            continue;
        }
        let source = rule.source.trim();
        if source.is_empty() || rule.expected().is_empty() {
            return Err("invalid_term");
        }
        if source.len() > 512 || rule.expected().len() > 512 {
            report.truncated = true;
            continue;
        }
        if official.contains(&collision_key(source)) {
            report.collisions.push(i);
            continue;
        }
        if !seen.insert(source_key(source)) {
            return Err("duplicate_term");
        }
        sources.push(TermPattern::new(source.into(), i));
        targets.push(TermPattern::new(rule.expected().into(), i));
    }
    // Include known longer source surfaces in overlap selection even if
    // the caller supplied no personal rule for them.
    for (s, t) in doc.official_pairs.iter().take(TERMS) {
        if s.len() > 512 || t.len() > 512 {
            report.truncated = true;
            continue;
        }
        if !s.trim().is_empty() {
            sources.push(TermPattern::new(s.trim().into(), usize::MAX))
        }
    }
    let source_ac = automaton(&sources)?;
    let target_ac = automaton(&targets)?;
    let mut local = Vec::new();
    let mut applicable = Vec::new();
    let mut budget = 65536usize;
    let mut details = 0;
    for (index, seg) in doc.segments.iter().take(SEGMENTS).enumerate() {
        if seg.ignored {
            local.push(vec![]);
            applicable.push(HashSet::new());
            continue;
        }
        if seg.source.len() + seg.target.len() > 65536 {
            report.truncated = true;
            break;
        }
        let Some(src) = hits(&source_ac, &sources, &seg.source, &mut budget) else {
            report.truncated = true;
            break;
        };
        let Some(tgt) = hits(&target_ac, &targets, &seg.target, &mut budget) else {
            report.truncated = true;
            break;
        };
        let present: HashSet<_> = tgt.into_iter().map(|m| m.order).collect();
        let active: HashSet<_> = select_longest_non_overlapping(src, &sources)
            .into_iter()
            .map(|m| m.order)
            .filter(|&i| i != usize::MAX)
            .collect();
        let pairs = candidates(&seg.source, &seg.target);
        details += active.len() + pairs.len();
        if details > DETAILS {
            report.truncated = true;
            break;
        }
        for &i in &active {
            if present.contains(&i) == (doc.terms[i].kind == Kind::Avoid) {
                report.drifts.entry(i).or_default().push(index);
            }
        }
        for (s, t) in &pairs {
            let variants = report.variants.entry(source_key(s)).or_default();
            let v = variants.entry(target_key(t)).or_insert_with(|| Variant {
                target: t.clone(),
                count: 0,
                first_segment: index,
            });
            v.count += 1;
        }
        local.push(pairs);
        applicable.push(active);
    }
    Ok(Analysis {
        report,
        local,
        official,
        applicable,
    })
}
