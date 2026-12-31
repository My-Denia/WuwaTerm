//! Read-only style references. A similarity hit never authorizes reuse.
use super::matching::{Freshness, Index, Query, freshness, rank};
use super::{Entry, INVALID, TmResult, casefold, normalize_source};
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Config {
    min_score: Option<f64>,
    max_total_scalars: Option<usize>,
}

#[derive(Serialize, PartialEq, Eq, PartialOrd, Ord)]
#[serde(rename_all = "snake_case")]
enum Kind {
    Normalized,
    Masked,
    Similar,
}

#[derive(Serialize)]
pub(super) struct Reference<'a> {
    source: &'a str,
    target: &'a str,
    match_kind: Kind,
}

// A third NUL identifies a bigram, since validated text cannot contain NUL.
type Gram = [char; 3];

fn grams(norm: &str) -> HashSet<Gram> {
    let chars: Vec<_> = norm.chars().collect();
    let mut set = HashSet::new();
    for pair in chars.windows(2) {
        set.insert([pair[0], pair[1], '\0']);
    }
    for triple in chars.windows(3) {
        set.insert([triple[0], triple[1], triple[2]]);
    }
    set
}

pub(super) fn select<'a>(
    entries: &'a [Entry],
    queries: &[Query],
    config: Config,
) -> TmResult<Vec<Vec<Reference<'a>>>> {
    let threshold = config.min_score.unwrap_or(0.35);
    if !(0.0..=1.0).contains(&threshold) {
        return Err(INVALID);
    }
    let mut direct = Index::default();
    // Materialize postings only for grams requested in this batch. Count
    // every distinct entry gram for the union, including those without hits.
    let mut postings = HashMap::new();
    for q in queries {
        q.validate()?;
        for gram in grams(&normalize_source(&q.source)) {
            postings.entry((q.direction, gram)).or_insert_with(Vec::new);
        }
    }
    let mut sizes = vec![0; entries.len()];
    for (i, e) in entries.iter().enumerate() {
        if e.source_text.chars().count() > 400 || e.target_text.chars().count() > 400 {
            continue;
        }
        let norm = normalize_source(&e.source_text);
        let set = grams(&norm);
        sizes[i] = set.len();
        for g in set {
            if let Some(list) = postings.get_mut(&(e.direction, g)) {
                list.push(i);
            }
        }
        direct.insert(i, e, norm);
    }
    let mut output = Vec::with_capacity(queries.len());
    for q in queries {
        let mut candidates = HashMap::new();
        for (i, masked) in direct.candidates(q) {
            candidates.entry(i).or_insert((
                if masked {
                    Kind::Masked
                } else {
                    Kind::Normalized
                },
                1.0,
            ));
        }
        let query = grams(&normalize_source(&q.source));
        let mut counts = HashMap::<usize, usize>::new();
        for g in &query {
            for &i in &postings[&(q.direction, *g)] {
                *counts.entry(i).or_default() += 1;
            }
        }
        for (i, hits) in counts {
            let score = hits as f64 / (query.len() + sizes[i] - hits) as f64;
            if score >= threshold {
                candidates.entry(i).or_insert((Kind::Similar, score));
            }
        }
        let mut ranked: Vec<_> = candidates
            .into_iter()
            .filter_map(|(i, (kind, score))| {
                let state = freshness(&entries[i], q, false).0;
                (state != Freshness::KnownStale).then_some((kind, score, state, i))
            })
            .collect();
        ranked.sort_unstable_by(|a, b| {
            a.0.cmp(&b.0)
                .then_with(|| b.1.total_cmp(&a.1))
                .then(a.2.cmp(&b.2))
                .then_with(|| rank(entries, a.3, b.3))
        });

        let mut selected = Vec::new();
        let mut seen = HashSet::new();
        let mut remaining = config.max_total_scalars.unwrap_or(1200);
        for (kind, _, _, i) in ranked {
            if selected.len() >= q.limit.unwrap_or(3).min(3) {
                break;
            }
            let source = entries[i].source_text.as_str();
            let target = entries[i].target_text.as_str();
            let cost = source.chars().count() + target.chars().count();
            if cost > remaining || !seen.insert((casefold(source.trim()), casefold(target.trim())))
            {
                continue;
            }
            remaining -= cost;
            selected.push(Reference {
                source,
                target,
                match_kind: kind,
            });
        }
        output.push(selected);
    }
    Ok(output)
}
