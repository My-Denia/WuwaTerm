use super::normalize::boundary;
use super::scan::{Analysis, analyze};
use super::*;
use aho_corasick::AhoCorasick;
use std::collections::BTreeSet;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Request {
    snapshot: Snapshot,
    source: String,
    replacement: String,
    segment_indices: Vec<usize>,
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
    expected_target: String,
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
            if !analysis.applicable[index].contains(&id) {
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
        let offset = target[..start].chars().count();
        Ok(Patch {
            segment_index: index,
            expected_target: target.clone(),
            start: offset,
            end: offset + old.chars().count(),
            expected_slice: target[start..end].into(),
            replacement: self.replacement.into(),
        })
    }
}

pub(super) fn plan(req: Request) -> Result<Plan, &'static str> {
    let doc = &req.snapshot;
    if req.segment_indices.len() > SEGMENTS
        || req.source.trim().is_empty()
        || req.source.len() > 512
        || req.replacement.len() > 512
        || req.replacement.contains(['\r', '\n', '\0'])
    {
        return Err("invalid_selection");
    }
    let indices: BTreeSet<_> = req.segment_indices.into_iter().collect();
    if indices.last().is_some_and(|&i| i >= doc.segments.len()) {
        return Err("invalid_index");
    }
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
    let analysis = analyze(doc)?;
    if analysis.report.truncated {
        return Ok(truncated());
    }
    let key = source_key(&req.source);
    let rule = doc
        .terms
        .iter()
        .take(TERMS)
        .enumerate()
        .find(|(_, r)| r.direction == doc.direction && source_key(&r.source) == key);
    let live =
        match rule {
            Some((_, r)) => r.kind != Kind::Avoid && r.expected() == req.replacement,
            None => analysis.report.variants.get(&key).is_some_and(|v| {
                v.len() > 1 && v.values().any(|item| item.target == req.replacement)
            }),
        };
    // Deduplicate with the same folding as the automaton. Otherwise
    // case variants emit duplicate matches for a single occurrence.
    let protected: BTreeSet<_> = std::iter::once(req.replacement.as_str())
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
        .filter(|s| !s.is_empty() && s.len() <= 512)
        .map(str::to_ascii_lowercase)
        .collect();
    let surfaces = automaton(protected)?;
    let selection = Selection {
        key,
        replacement: &req.replacement,
        rule: rule.map(|(i, _)| i),
        official: analysis.official.contains(&collision_key(&req.source)),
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
        match selection.locate(index, &doc.segments[index], &analysis, &mut budget) {
            Err("truncated") => return Ok(truncated()),
            Ok(patch) => result.patches.push(patch),
            Err(reason) => result.skipped.push(Skip {
                segment_index: index,
                reason,
            }),
        }
    }
    Ok(result)
}
