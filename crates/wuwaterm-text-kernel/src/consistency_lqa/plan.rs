use super::normalize::boundary;
use super::scan::{Analysis, analyze};
use super::*;
use crate::text_spans::count_utf8_scalars;
use aho_corasick::AhoCorasick;
use std::collections::{BTreeSet, HashSet};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Request {
    snapshot: Snapshot,
    source: String,
    replacement: String,
    segment_indices: Vec<usize>,
    #[serde(default)]
    omit_expected_target: bool,
}

/// Plan request for an already-opened session: the snapshot is cached.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct SessionRequest {
    source: String,
    replacement: String,
    segment_indices: Vec<usize>,
    #[serde(default)]
    omit_expected_target: bool,
}

#[derive(Serialize)]
pub(super) struct Plan {
    truncated: bool,
    patches: Vec<Patch>,
    skipped: Vec<Skip>,
}

#[derive(Serialize)]
struct Skip {
    segment_index: usize,
    reason: &'static str,
}

#[derive(Serialize)]
struct Patch {
    segment_index: usize,
    #[serde(skip_serializing_if = "Option::is_none")]
    expected_target: Option<String>,
    start: usize,
    end: usize,
    expected_slice: String,
    replacement: String,
}

struct Selection<'a> {
    key: String,
    replacement: &'a str,
    rule: Option<usize>,
    official: bool,
    live: bool,
    surfaces: AhoCorasick,
}

impl Selection<'_> {
    fn locate(
        &self,
        index: usize,
        seg: &Segment,
        analysis: &Analysis,
        budget: &mut usize,
    ) -> Result<Patch, &'static str> {
        if seg.ignored {
            return Err("ignored");
        }
        if seg.protected {
            return Err("protected");
        }
        if self.official {
            return Err("official_collision");
        }
        if self.replacement.trim().is_empty() {
            return Err("empty_replacement");
        }
        if !self.live {
            return Err("stale_selection");
        }
        if let Some(id) = self.rule {
            if analysis.applicable[index].binary_search(&id).is_err() {
                return Err("not_applicable");
            }
        }

        // A term hit alone cannot identify its translation. Require an
        // aligned observation from this segment, even for a DNT violation.
        let mut observed = analysis.local[index]
            .iter()
            .filter(|(s, _)| source_key(s) == self.key);
        let Some((_, old)) = observed.next() else {
            return Err("not_found");
        };
        if observed.next().is_some() {
            return Err("ambiguous");
        }
        let target = &seg.target;
        if old.eq_ignore_ascii_case(self.replacement)
            || (self.rule.is_none() && target_key(old) == target_key(self.replacement))
        {
            return Err("already_matches");
        }

        // The same overlapping automaton covers all observed and chosen
        // surfaces. Count exact hits before classifying intersections.
        let mut found: Option<std::ops::Range<usize>> = None;
        let mut satisfied = false;
        let mut overlaps = false;
        let mut furthest_end = 0;
        for hit in self.surfaces.find_overlapping_iter(target) {
            *budget = budget.checked_sub(1).ok_or("truncated")?;
            if !boundary(target, hit.start(), hit.end()) {
                continue;
            }
            let surface = &target[hit.range()];
            if surface.eq_ignore_ascii_case(old) {
                if found.is_some() {
                    return Err("ambiguous");
                }
                found = Some(hit.range());
                overlaps |= furthest_end > hit.start();
                continue;
            }
            // Matches are emitted in end order. Earlier hits intersect
            // the old span iff one extends past its start.
            furthest_end = hit.end();
            overlaps |= found.as_ref().is_some_and(|span| hit.start() < span.end);
            if surface.eq_ignore_ascii_case(self.replacement) {
                satisfied = true;
            }
        }
        let std::ops::Range { start, end } = found.ok_or("not_found")?;
        if overlaps {
            return Err("overlap");
        }
        if satisfied {
            return Err("already_matches");
        }
        let offset = count_utf8_scalars(&target.as_bytes()[..start]);
        Ok(Patch {
            segment_index: index,
            expected_target: Some(target.clone()),
            start: offset,
            end: offset + count_utf8_scalars(old.as_bytes()),
            expected_slice: target[start..end].into(),
            replacement: self.replacement.into(),
        })
    }
}

fn selected_indices(
    doc: &Snapshot,
    source: &str,
    replacement: &str,
    segment_indices: Vec<usize>,
) -> Result<BTreeSet<usize>, &'static str> {
    if segment_indices.len() > SEGMENTS
        || source.trim().is_empty()
        || source.len() > 512
        || replacement.len() > 512
        || replacement.contains(['\r', '\n', '\0'])
    {
        return Err("invalid_selection");
    }
    let indices: BTreeSet<_> = segment_indices.into_iter().collect();
    if indices.last().is_some_and(|&i| i >= doc.segments.len()) {
        return Err("invalid_index");
    }
    Ok(indices)
}

pub(super) fn plan(req: Request) -> Result<Plan, &'static str> {
    let indices = selected_indices(
        &req.snapshot,
        &req.source,
        &req.replacement,
        req.segment_indices,
    )?;
    let analysis = analyze(&req.snapshot)?;
    plan_analyzed(
        &req.snapshot,
        &analysis,
        &req.source,
        &req.replacement,
        indices,
        req.omit_expected_target,
    )
}

/// Plan against a cached analysis: no snapshot re-transfer or re-analysis.
pub(super) fn plan_session(
    doc: &Snapshot,
    analysis: &Analysis,
    req: SessionRequest,
) -> Result<Plan, &'static str> {
    let indices = selected_indices(doc, &req.source, &req.replacement, req.segment_indices)?;
    plan_analyzed(
        doc,
        analysis,
        &req.source,
        &req.replacement,
        indices,
        req.omit_expected_target,
    )
}

fn plan_analyzed(
    doc: &Snapshot,
    analysis: &Analysis,
    source: &str,
    replacement: &str,
    indices: BTreeSet<usize>,
    omit_expected_target: bool,
) -> Result<Plan, &'static str> {
    let truncated = || Plan {
        truncated: true,
        patches: vec![],
        skipped: indices
            .iter()
            .map(|&segment_index| Skip {
                segment_index,
                reason: "truncated",
            })
            .collect(),
    };
    if analysis.report.truncated {
        return Ok(truncated());
    }
    let key = source_key(source);
    let rule = doc
        .terms
        .iter()
        .take(TERMS)
        .enumerate()
        .find(|(_, r)| r.direction == doc.direction && source_key(&r.source) == key);
    let live =
        match rule {
            Some((_, r)) => r.kind != Kind::Avoid && r.expected() == replacement,
            None => analysis.report.variants.get(&key).is_some_and(|v| {
                v.len() > 1 && v.values().any(|item| item.target == replacement)
            }),
        };
    // Deduplicate with the same folding as the automaton. Otherwise
    // case variants emit duplicate matches for a single occurrence.
    // Pre-deduplicate raw slices before lowercasing so repeated speaker
    // renderings across thousands of segments allocate once.
    let mut seen_raw = HashSet::new();
    let mut protected = BTreeSet::new();
    for surface in std::iter::once(replacement)
        .chain(
            doc.official_pairs
                .iter()
                .take(TERMS)
                .map(|(_, t)| t.as_str()),
        )
        .chain(
            doc.terms
                .iter()
                .take(TERMS)
                .filter(|r| r.direction == doc.direction)
                .map(Rule::expected),
        )
        .chain(analysis.local.iter().flatten().map(|(_, t)| t.as_str()))
    {
        if !surface.is_empty() && surface.len() <= 512 && seen_raw.insert(surface) {
            protected.insert(surface.to_ascii_lowercase());
        }
    }
    let surfaces = automaton(protected)?;
    let selection = Selection {
        key,
        replacement,
        rule: rule.map(|(i, _)| i),
        official: analysis.official.contains(&collision_key(source)),
        live,
        surfaces,
    };
    let mut result = Plan {
        truncated: false,
        patches: vec![],
        skipped: vec![],
    };
    let mut budget = RAW_HITS;
    for &index in &indices {
        match selection.locate(index, &doc.segments[index], analysis, &mut budget) {
            Err("truncated") => return Ok(truncated()),
            Ok(patch) => result.patches.push(patch),
            Err(reason) => result.skipped.push(Skip {
                segment_index: index,
                reason,
            }),
        }
    }
    if omit_expected_target {
        for patch in &mut result.patches {
            patch.expected_target = None;
        }
    }
    Ok(result)
}
