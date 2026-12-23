//! Number pairing, max-flow over facet classes, build pairing, and excuses.

use std::collections::{HashMap, VecDeque};

use super::markup::MarkupToken;
use super::numbers::{
    BuildToken, Facets, MEASURE_PLAIN, NumberToken, PLAIN_FACETS, digit_values, facets_compatible,
    number_tokens,
};
use super::{StructureFinding, StructureSpan};

const MAX_WAYS: usize = 8;

struct Pool<'a> {
    used: Vec<bool>,
    positions: HashMap<&'a str, Vec<(Option<Facets>, VecDeque<usize>)>>,
}

impl<'a> Pool<'a> {
    fn new<I>(used: &[bool], entries: I) -> Self
    where
        I: IntoIterator<Item = (&'a [String], Option<Facets>)>,
    {
        let mut positions: HashMap<&'a str, Vec<(Option<Facets>, VecDeque<usize>)>> =
            HashMap::new();
        for (position, (values, written)) in entries.into_iter().enumerate() {
            if used[position] {
                continue;
            }
            for value in values {
                let groups = positions.entry(value.as_str()).or_default();
                if let Some((_, queue)) = groups.iter_mut().find(|(f, _)| *f == written) {
                    queue.push_back(position);
                } else {
                    groups.push((written, VecDeque::from([position])));
                }
            }
        }
        Self {
            used: used.to_vec(),
            positions,
        }
    }

    fn take(&mut self, value: &str, facets: Option<Facets>, held: &[usize]) -> Option<usize> {
        let groups = self.positions.get_mut(value)?;
        let mut best: Option<usize> = None;
        for (written, queue) in groups.iter_mut() {
            if let (Some(w), Some(f)) = (*written, facets) {
                if !facets_compatible(w, f) {
                    continue;
                }
            }
            while queue.front().is_some_and(|&front| self.used[front]) {
                queue.pop_front();
            }
            for &position in queue.iter() {
                if !self.used[position] && !held.contains(&position) {
                    if best.is_none_or(|b| position < b) {
                        best = Some(position);
                    }
                    break;
                }
            }
        }
        best
    }
}

fn claim_parts(pool: &mut Pool<'_>, s: Option<u8>, r: Option<u8>) -> Option<Vec<usize>> {
    let mut held = Vec::with_capacity(2);
    for part in [s, r].into_iter().flatten() {
        let part_buf = [b'0' + part];
        let part_str = std::str::from_utf8(&part_buf).unwrap();
        held.push(pool.take(part_str, None, &held)?);
    }
    Some(held)
}

fn claim_builds(
    builds: &[BuildToken],
    built: &mut [bool],
    pool: &mut Pool<'_>,
    mut other_used: Option<&mut [bool]>,
) {
    for (position, build) in builds.iter().enumerate() {
        if built[position] {
            continue;
        }
        if let Some(held) = claim_parts(pool, build.s, build.r) {
            built[position] = true;
            for m in held {
                pool.used[m] = true;
                if let Some(ref mut used) = other_used {
                    used[m] = true;
                }
            }
        }
    }
}

fn claim_tokens(tokens: &[NumberToken], used: &mut [bool], pool: &mut Pool<'_>) {
    for (position, token) in tokens.iter().enumerate() {
        if used[position] {
            continue;
        }
        for value in &token.values {
            if let Some(m) = pool.take(value, None, &[]) {
                pool.used[m] = true;
                used[position] = true;
                break;
            }
        }
    }
}

fn class_flow(supply_in: &[usize], demand_in: &[usize], edges: &[Vec<bool>]) -> Vec<Vec<usize>> {
    let (mut supply, mut demand) = (supply_in.to_vec(), demand_in.to_vec());
    let (lefts, rights) = (supply.len(), demand.len());
    let mut flow = vec![vec![0usize; rights]; lefts];

    loop {
        let mut from_right: Vec<Option<usize>> = vec![None; rights];
        // `Some(usize::MAX)` marks the source sentinel (`-1` in Python).
        let mut from_left: Vec<Option<usize>> = vec![None; lefts];
        let mut queue = VecDeque::new();
        for (index, &s) in supply.iter().enumerate() {
            if s > 0 {
                from_left[index] = Some(usize::MAX);
                queue.push_back(index);
            }
        }
        let mut end: Option<usize> = None;
        while let Some(index) = queue.pop_front() {
            if end.is_some() {
                break;
            }
            for other in 0..rights {
                if !edges[index][other] || from_right[other].is_some() {
                    continue;
                }
                from_right[other] = Some(index);
                if demand[other] > 0 {
                    end = Some(other);
                    break;
                }
                for back in 0..lefts {
                    if from_left[back].is_none() && flow[back][other] > 0 {
                        from_left[back] = Some(other);
                        queue.push_back(back);
                    }
                }
            }
        }
        let Some(end_idx) = end else {
            return flow;
        };
        let (mut forward, mut backward) = (Vec::new(), Vec::new());
        let mut other = end_idx;
        let start;
        loop {
            let sender = from_right[other].expect("sender set in BFS");
            forward.push((sender, other));
            let previous = from_left[sender].expect("previous set in BFS");
            if previous == usize::MAX {
                start = sender;
                break;
            }
            backward.push((sender, previous));
            other = previous;
        }
        let mut amount = supply[start].min(demand[end_idx]);
        for &(i, j) in &backward {
            amount = amount.min(flow[i][j]);
        }
        for &(i, j) in &forward {
            flow[i][j] += amount;
        }
        for &(i, j) in &backward {
            flow[i][j] -= amount;
        }
        supply[start] -= amount;
        demand[end_idx] -= amount;
    }
}

fn push_facet_class(classes: &mut Vec<(Facets, Vec<usize>)>, facets: Facets, position: usize) {
    if let Some((_, positions)) = classes.iter_mut().find(|(f, _)| *f == facets) {
        positions.push(position);
    } else {
        classes.push((facets, vec![position]));
    }
}

fn pair_same_values(
    left: &[NumberToken],
    right: &[NumberToken],
    left_used: &mut [bool],
    right_used: &mut [bool],
) {
    type SideClasses = (Vec<(Facets, Vec<usize>)>, Vec<(Facets, Vec<usize>)>);
    let mut groups: HashMap<&str, SideClasses> = HashMap::new();
    for (position, token) in left.iter().enumerate() {
        push_facet_class(&mut groups.entry(token.key.as_str()).or_default().0, token.facets, position);
    }
    for (position, token) in right.iter().enumerate() {
        push_facet_class(&mut groups.entry(token.key.as_str()).or_default().1, token.facets, position);
    }
    for (mut left_items, mut right_items) in groups.into_values() {
        if left_items.is_empty() || right_items.is_empty() {
            continue;
        }
        if left_items.len() > MAX_WAYS || right_items.len() > MAX_WAYS {
            let mut l_all: Vec<usize> = left_items.into_iter().flat_map(|(_, ps)| ps).collect();
            let mut r_all: Vec<usize> = right_items.into_iter().flat_map(|(_, ps)| ps).collect();
            l_all.sort_unstable();
            r_all.sort_unstable();
            left_items = vec![(PLAIN_FACETS, l_all)];
            right_items = vec![(PLAIN_FACETS, r_all)];
        }
        if left_items.len() == 1 && right_items.len() == 1 {
            if facets_compatible(left_items[0].0, right_items[0].0) {
                for (&pos, &m) in left_items[0].1.iter().zip(right_items[0].1.iter()) {
                    left_used[pos] = true;
                    right_used[m] = true;
                }
            }
            continue;
        }
        let supply: Vec<usize> = left_items.iter().map(|(_, ps)| ps.len()).collect();
        let demand: Vec<usize> = right_items.iter().map(|(_, ps)| ps.len()).collect();
        let edges: Vec<Vec<bool>> = left_items
            .iter()
            .map(|(w, _)| right_items.iter().map(|(o, _)| facets_compatible(*w, *o)).collect())
            .collect();
        let flow = class_flow(&supply, &demand, &edges);
        let (mut left_next, mut right_next) = (vec![0usize; left_items.len()], vec![0usize; right_items.len()]);
        for (i, row) in flow.iter().enumerate() {
            for (j, &units) in row.iter().enumerate() {
                for _ in 0..units {
                    left_used[left_items[i].1[left_next[i]]] = true;
                    right_used[right_items[j].1[right_next[j]]] = true;
                    left_next[i] += 1;
                    right_next[j] += 1;
                }
            }
        }
    }
}

fn pair_comma_grouped(
    grouped: &[NumberToken],
    other: &[NumberToken],
    grouped_used: &mut [bool],
    other_used: &mut [bool],
) {
    let mut pool = Pool::new(other_used, other.iter().map(|t| (t.values.as_slice(), Some(t.facets))));
    for (position, token) in grouped.iter().enumerate() {
        // A scaled number's folded digits are only its mantissa; never split
        // them as a comma list and drop the scale from the comparison.
        if grouped_used[position] || token.scaled || !token.folded.as_bytes().contains(&b',') {
            continue;
        }
        let mut held = Vec::new();
        let mut ok = true;
        for part in token.folded.split(',') {
            let (canon, _) = digit_values(part);
            match pool.take(&canon, Some(token.facets), &held) {
                Some(m) => held.push(m),
                None => {
                    ok = false;
                    break;
                }
            }
        }
        if ok {
            grouped_used[position] = true;
            for m in held {
                other_used[m] = true;
                pool.used[m] = true;
            }
        }
    }
}

fn pair_tokens(left: &[NumberToken], right: &[NumberToken]) -> (Vec<bool>, Vec<bool>) {
    let (mut left_used, mut right_used) = (vec![false; left.len()], vec![false; right.len()]);
    pair_same_values(left, right, &mut left_used, &mut right_used);
    pair_comma_grouped(left, right, &mut left_used, &mut right_used);
    pair_comma_grouped(right, left, &mut right_used, &mut left_used);
    (left_used, right_used)
}

fn pair_builds(left: &[BuildToken], right: &[BuildToken]) -> (Vec<bool>, Vec<bool>) {
    let (mut left_used, mut right_used) = (vec![false; left.len()], vec![false; right.len()]);
    let mut by_key: HashMap<(Option<u8>, Option<u8>), VecDeque<usize>> = HashMap::new();
    for (position, build) in right.iter().enumerate() {
        by_key.entry((build.s, build.r)).or_default().push_back(position);
    }
    for (position, build) in left.iter().enumerate() {
        if let Some(m) = by_key.get_mut(&(build.s, build.r)).and_then(VecDeque::pop_front) {
            right_used[m] = true;
            left_used[position] = true;
        }
    }
    (left_used, right_used)
}

fn builds_spelled_out(
    builds: &[BuildToken],
    built: &mut [bool],
    numbers: &[NumberToken],
    used: &mut [bool],
) {
    if built.iter().all(|&b| b) {
        return;
    }
    let mut pool = Pool::new(
        used,
        numbers.iter().map(|t| {
            let vals: &[String] = if (t.facets.measure & MEASURE_PLAIN) != 0 { &t.values } else { &[] };
            (vals, None)
        }),
    );
    claim_builds(builds, built, &mut pool, Some(used));
}

fn apply_excuses(
    tokens: &[NumberToken],
    used: &mut [bool],
    builds: &[BuildToken],
    built: &mut [bool],
    excuses: &[Vec<String>],
) {
    let empty_used = vec![false; excuses.len()];
    let mut pool = Pool::new(&empty_used, excuses.iter().map(|v| (v.as_slice(), None)));
    claim_tokens(tokens, used, &mut pool);
    claim_builds(builds, built, &mut pool, None);
}

pub(super) fn number_findings(
    source: &str,
    target: &str,
    source_markup: &[MarkupToken],
    target_markup: &[MarkupToken],
) -> Vec<StructureFinding> {
    let (source_numbers, source_builds, source_excuses, source_han) =
        number_tokens(source, source_markup);
    let (target_numbers, target_builds, target_excuses, target_han) =
        number_tokens(target, target_markup);
    let (mut source_used, mut target_used) = pair_tokens(&source_numbers, &target_numbers);
    let (mut source_built, mut target_built) = pair_builds(&source_builds, &target_builds);
    builds_spelled_out(&source_builds, &mut source_built, &target_numbers, &mut target_used);
    builds_spelled_out(&target_builds, &mut target_built, &source_numbers, &mut source_used);
    apply_excuses(&source_numbers, &mut source_used, &source_builds, &mut source_built, &target_excuses);
    apply_excuses(&target_numbers, &mut target_used, &target_builds, &mut target_built, &source_excuses);

    // English writes `a`, or nothing, for the `1` of `1个`, so a bare `1` in a
    // Chinese text checked against a text without Han characters is not
    // reported on its own. It still is when the other side has an unaccounted
    // number: `1→3` shows both.
    let quiet = |own_han: bool, other_han: bool, other_used: &[bool], other_built: &[bool]| {
        own_han && !other_han && other_used.iter().chain(other_built).all(|&used| used)
    };
    let source_quiet = quiet(source_han, target_han, &target_used, &target_built);
    let target_quiet = quiet(target_han, source_han, &source_used, &source_built);
    // `01` and `1.0` belong to a time, a date or a version, not to `1个`.
    let bare_one =
        |t: &NumberToken| t.key == "1" && t.folded == "1" && t.facets == PLAIN_FACETS;

    let mut findings = Vec::new();
    let mut push = |rule_id: &'static str, is_source: bool, span: &StructureSpan, used: bool| {
        if !used {
            findings.push(StructureFinding {
                rule_id,
                source_span: is_source.then(|| span.clone()),
                target_span: (!is_source).then(|| span.clone()),
            });
        }
    };
    for (t, &u) in source_numbers.iter().zip(&source_used) {
        push("number_missing", true, &t.span, u || (source_quiet && bare_one(t)));
    }
    for (b, &u) in source_builds.iter().zip(&source_built) {
        push("number_missing", true, &b.span, u);
    }
    for (t, &u) in target_numbers.iter().zip(&target_used) {
        push("number_unexpected", false, &t.span, u || (target_quiet && bare_one(t)));
    }
    for (b, &u) in target_builds.iter().zip(&target_built) {
        push("number_unexpected", false, &b.span, u);
    }
    findings
}
