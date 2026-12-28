use super::normalize::boundary;
use super::*;
use crate::aho_corasick::{RawMatch, TermPattern, select_longest_non_overlapping};
use crate::anchor::candidates;
use aho_corasick::AhoCorasick;
use std::collections::{BTreeMap, HashSet};
use std::ops::Range;

#[derive(Serialize, Clone)]
pub(super) struct Variant {
    pub target: String,
    count: usize,
    first_segment: usize,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    positions: Vec<[usize; 5]>,
}

#[derive(Serialize, Clone)]
pub(super) struct Report {
    direction: Direction,
    pub variants: BTreeMap<String, BTreeMap<String, Variant>>,
    drifts: BTreeMap<usize, Vec<usize>>,
    collisions: Vec<usize>,
    pub truncated: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    anchor_renderings: Option<AnchorRenderings>,
}

/// Display renderings observed for source keys that have more than one target
/// variant. `bounded` mirrors the anchor ledger budget (12 pairs, 720 scalars)
/// so a client can replace its second cross-boundary `anchorExtract` call.
#[derive(Serialize, Clone)]
pub(super) struct AnchorRenderings {
    renderings: Vec<Pair>,
    bounded: Vec<Pair>,
    truncated: bool,
}

const ANCHOR_RENDERINGS: usize = 512;
const ANCHOR_BOUNDED_PAIRS: usize = 12;
const ANCHOR_BOUNDED_SCALARS: usize = 720;

// Keep the matched slices in the immutable snapshot. The translation
// ledger intentionally discards repeat mentions, so it cannot locate them.
type Observation = (Range<usize>, Range<usize>);

pub(super) struct Analysis {
    pub report: Report,
    pub local: Vec<Vec<Observation>>,
    pub official: HashSet<String>,
    pub applicable: Vec<HashSet<usize>>,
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
            || doc.terms.len() > TERMS
            || doc.official_pairs.len() > TERMS,
        anchor_renderings: None,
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
    let source_ac = automaton(sources.iter().map(|p| &p.surface))?;
    let target_ac = automaton(targets.iter().map(|p| &p.surface))?;
    let mut local = Vec::new();
    let mut applicable = Vec::new();
    let mut budget = RAW_HITS;
    let mut details = 0;
    for (index, seg) in doc.segments.iter().take(SEGMENTS).enumerate() {
        if seg.ignored {
            local.push(vec![]);
            applicable.push(HashSet::new());
            continue;
        }
        if seg.source.len() + seg.target.len() > 65536 {
            break;
        }
        let Some(src) = hits(&source_ac, &sources, &seg.source, &mut budget) else {
            break;
        };
        let Some(tgt) = hits(&target_ac, &targets, &seg.target, &mut budget) else {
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
            break;
        }
        for &i in &active {
            if present.contains(&i) == (doc.terms[i].kind == Kind::Avoid) {
                report.drifts.entry(i).or_default().push(index);
            }
        }
        let span = |body: &str, part: &str| {
            let r = body
                .substr_range(part)
                .expect("candidate must borrow its own text");
            r.start..r.end
        };
        let mut places = Vec::with_capacity(pairs.len());
        for (s, t) in pairs {
            let variants = report.variants.entry(source_key(s)).or_default();
            let v = variants.entry(target_key(t)).or_insert_with(|| Variant {
                target: t.to_owned(),
                count: 0,
                first_segment: index,
                positions: Vec::new(),
            });
            v.count += 1;
            places.push((span(&seg.source, s), span(&seg.target, t)));
        }
        local.push(places);
        applicable.push(active);
    }
    // Every early stop leaves segments unread.
    report.truncated |= local.len() < doc.segments.len();
    Ok(Analysis {
        report,
        local,
        official,
        applicable,
    })
}

impl Report {
    /// Only conflicts need locations. Use the exact matches of this
    /// analysis, including repeated speakers within a single segment.
    pub(super) fn details(
        mut self,
        doc: &Snapshot,
        local: &[Vec<Observation>],
        options: ScanOptions,
    ) -> Self {
        if options.include_positions && self.variants.values().any(|v| v.len() > 1) {
            for (index, (seg, pairs)) in doc.segments.iter().zip(local).enumerate() {
                let mut maps = None;
                for (s, t) in pairs {
                    let Some(variants) = self.variants.get_mut(&source_key(&seg.source[s.clone()]))
                    else {
                        continue;
                    };
                    if variants.len() < 2 {
                        continue;
                    }
                    let key = target_key(&seg.target[t.clone()]);
                    let v = variants.get_mut(&key).unwrap();
                    let (a, b) = maps.get_or_insert_with(|| {
                        (
                            crate::text_spans::build_byte_to_scalar_map(&seg.source),
                            crate::text_spans::build_byte_to_scalar_map(&seg.target),
                        )
                    });
                    v.positions
                        .push([index, a[s.start], a[s.end], b[t.start], b[t.end]]);
                }
            }
        }
        if options.include_anchor_renderings {
            self.anchor_renderings = Some(conflict_renderings(doc, local, &self));
        }
        self
    }
}

fn conflict_renderings(
    doc: &Snapshot,
    local: &[Vec<Observation>],
    report: &Report,
) -> AnchorRenderings {
    let mut seen = HashSet::new();
    let mut renderings: Vec<Pair> = Vec::new();
    let mut truncated = false;
    for (seg, pairs) in doc.segments.iter().zip(local) {
        for (s, t) in pairs {
            let source = &seg.source[s.clone()];
            let target = &seg.target[t.clone()];
            let key = source_key(source);
            let Some(variants) = report.variants.get(&key) else {
                continue;
            };
            if variants.len() < 2 || !seen.insert((key, target_key(target))) {
                continue;
            }
            if renderings.len() >= ANCHOR_RENDERINGS {
                truncated = true;
                break;
            }
            renderings.push((source.to_owned(), target.to_owned()));
        }
        if truncated {
            break;
        }
    }
    let mut used = 0usize;
    let bounded = renderings
        .iter()
        .take(ANCHOR_BOUNDED_PAIRS)
        .take_while(|(source, target)| {
            used += source.chars().count() + target.chars().count();
            used <= ANCHOR_BOUNDED_SCALARS
        })
        .cloned()
        .collect();
    AnchorRenderings {
        renderings,
        bounded,
        truncated,
    }
}
