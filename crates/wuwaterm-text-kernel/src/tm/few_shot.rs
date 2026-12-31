//! Read-only style references. A similarity hit never authorizes reuse.
use super::matching::{Freshness, Index, Query, freshness, rank};
use super::{Entry, INVALID, TmResult, normalize_source};
use serde::{Deserialize, Serialize, Serializer};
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
struct Reference<'a> {
    source: &'a str,
    target: &'a str,
    match_kind: Kind,
}

// Unicode default full folding (CaseFolding.txt C + F). Stable Rust's
// unconditional upper → lower mappings expand ligatures and final sigma.
// Dotless i, capital sharp S and Cherokee differ from that composition.
fn casefold(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for c in text.chars() {
        match c {
            'ı' => out.push(c),
            'ẞ' => out.push_str("ss"),
            '\u{13a0}'..='\u{13ff}' | '\u{ab70}'..='\u{abbf}' => out.extend(c.to_uppercase()),
            c if c.is_ascii() => out.push(c.to_ascii_lowercase()),
            _ => out.extend(c.to_uppercase().flat_map(char::to_lowercase)),
        }
    }
    out
}

// A third NUL identifies a bigram, since validated text cannot contain NUL.
type Gram = [char; 3];

fn grams(norm: &str) -> HashSet<Gram> {
    let chars: Vec<_> = casefold(norm).chars().collect();
    let mut set = HashSet::new();
    for pair in chars.windows(2) {
        set.insert([pair[0], pair[1], '\0']);
    }
    for triple in chars.windows(3) {
        set.insert([triple[0], triple[1], triple[2]]);
    }
    set
}

// Bound the inverted index independently of batch length. A query has at
// most 2,000 scalars, so this indexes at most 64,000 input scalars at once.
const CHUNK: usize = 32;

pub(super) struct Selection<'a> {
    entries: &'a [Entry],
    queries: &'a [Query],
    threshold: f64,
    budget: usize,
}

pub(super) fn select<'a>(
    entries: &'a [Entry],
    queries: &'a [Query],
    config: Config,
) -> TmResult<Selection<'a>> {
    let threshold = config.min_score.unwrap_or(0.35);
    if !(0.0..=1.0).contains(&threshold) {
        return Err(INVALID);
    }
    for q in queries {
        q.validate()?;
    }
    Ok(Selection {
        entries,
        queries,
        threshold,
        budget: config.max_total_scalars.unwrap_or(1200),
    })
}

impl Serialize for Selection<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        // Preserve one result per query without allocating empty rows or grams.
        if self.entries.is_empty() {
            return serializer.collect_seq(self.queries.iter().map(|_| [(); 0]));
        }
        serializer.collect_seq(
            self.queries
                .chunks(CHUNK)
                .flat_map(|chunk| select_chunk(self.entries, chunk, self.threshold, self.budget)),
        )
    }
}

fn select_chunk<'a>(
    entries: &'a [Entry],
    queries: &[Query],
    threshold: f64,
    budget: usize,
) -> Vec<Vec<Reference<'a>>> {
    debug_assert!(queries.len() <= CHUNK);
    let mut direct = Index::default();
    // Index query positions so even a gram shared by all 10,000 entries
    // has at most CHUNK postings.
    let mut postings = HashMap::new();
    let mut query_sizes = Vec::with_capacity(queries.len());
    for (j, q) in queries.iter().enumerate() {
        let set = grams(&normalize_source(&q.source));
        query_sizes.push(set.len());
        for gram in set {
            postings
                .entry((q.direction, gram))
                .or_insert_with(Vec::new)
                .push(j);
        }
    }
    // Each eligible side has at most 400 scalars. Even three-way case
    // expansions leave fewer than 2,400 distinct bigrams and trigrams.
    let mut hits = vec![vec![0u16; entries.len()]; queries.len()];
    let mut sizes = vec![0; entries.len()];
    for (i, e) in entries.iter().enumerate() {
        if e.source_text.chars().count() > 400 || e.target_text.chars().count() > 400 {
            continue;
        }
        let norm = normalize_source(&e.source_text);
        let set = grams(&norm);
        sizes[i] = set.len();
        for g in set {
            if let Some(list) = postings.get(&(e.direction, g)) {
                for &j in list {
                    hits[j][i] += 1;
                }
            }
        }
        direct.insert(i, e, norm);
    }
    let mut output = Vec::with_capacity(queries.len());
    for (j, q) in queries.iter().enumerate() {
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
        for (i, &count) in hits[j].iter().enumerate() {
            if count == 0 {
                continue;
            }
            let count = usize::from(count);
            let score = count as f64 / (query_sizes[j] + sizes[i] - count) as f64;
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
        let mut remaining = budget;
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
    output
}
