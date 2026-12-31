use super::schema::{instant, revision, segment, text};
use super::{Direction, Entry, INVALID, TmResult, context_hash, normalize_source, numeric_mask};
use serde::{Deserialize, Serialize};
use std::cmp::Ordering;
use std::collections::HashMap;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Query {
    pub direction: Direction,
    pub source: String,
    prev_source: Option<String>,
    next_source: Option<String>,
    #[serde(default)]
    prev_unhashable: bool,
    #[serde(default)]
    next_unhashable: bool,
    current_terms_db_revision: Option<String>,
    current_game_version: Option<String>,
    pub limit: Option<usize>,
}

impl Query {
    pub fn validate(&self) -> TmResult<()> {
        if !segment(&self.source)
            || !revision(&self.current_terms_db_revision)
            || !revision(&self.current_game_version)
        {
            return Err(INVALID);
        }
        Ok(())
    }

    fn context(&self) -> Option<(Option<String>, Option<String>)> {
        let prev = self.prev_source.as_deref();
        let next = self.next_source.as_deref();
        if self.prev_unhashable
            || self.next_unhashable
            || [prev, next].into_iter().flatten().any(|s| !text(s, 2000))
        {
            return None;
        }
        let pair = (context_hash(prev), context_hash(next));
        (pair.0.is_some() || pair.1.is_some()).then_some(pair)
    }
}

#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq, PartialOrd, Ord)]
#[serde(rename_all = "snake_case")]
enum Kind {
    ContextExact,
    Exact,
    NumericVariant,
    NormalizedExact,
}

#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq, PartialOrd, Ord)]
#[serde(rename_all = "snake_case")]
pub(super) enum Freshness {
    VerifiedFresh,
    ProvenanceUnknown,
    KnownStale,
}

#[derive(Serialize)]
pub(super) struct Match {
    entry_index: usize,
    match_kind: Kind,
    freshness: Freshness,
    stale_reasons: Vec<&'static str>,
    numeric_changed: bool,
    needs_recheck: bool,
}

pub(super) fn freshness(
    entry: &Entry,
    query: &Query,
    numeric: bool,
) -> (Freshness, Vec<&'static str>) {
    let mut reasons = Vec::new();
    let terms = query
        .current_terms_db_revision
        .as_ref()
        .zip(entry.terms_db_revision.as_ref());
    let game = query
        .current_game_version
        .as_ref()
        .zip(entry.game_version.as_ref());
    if terms.is_some_and(|(a, b)| a != b) {
        reasons.push("terms_revision_changed");
    }
    if game.is_some_and(|(a, b)| a != b) {
        reasons.push("game_version_changed");
    }
    if numeric {
        reasons.push("numeric_changed");
    }
    let stale = !reasons.is_empty();
    let unknown =
        terms.is_none() || query.current_game_version.is_some() != entry.game_version.is_some();
    if unknown {
        reasons.push("provenance_unknown");
    }
    let state = if stale {
        Freshness::KnownStale
    } else if unknown {
        Freshness::ProvenanceUnknown
    } else {
        Freshness::VerifiedFresh
    };
    (state, reasons)
}

pub(super) fn rank(entries: &[Entry], a: usize, b: usize) -> Ordering {
    entries[b]
        .use_count
        .cmp(&entries[a].use_count)
        .then_with(|| instant(&entries[b].updated_at).cmp(instant(&entries[a].updated_at)))
        .then(a.cmp(&b))
}

/// The normalized bucket includes exact text. Only digit-bearing sources
/// need a mask, and identical raw sources keep their stronger match.
#[derive(Default)]
pub(super) struct Index {
    normalized: HashMap<(Direction, String), Vec<usize>>,
    masked: HashMap<(Direction, String), Vec<usize>>,
}

impl Index {
    pub fn insert(&mut self, i: usize, entry: &Entry, norm: String) {
        self.normalized
            .entry((entry.direction, norm))
            .or_default()
            .push(i);
        if entry.source_text.bytes().any(|b| b.is_ascii_digit()) {
            self.masked
                .entry((entry.direction, numeric_mask(&entry.source_text)))
                .or_default()
                .push(i);
        }
    }

    pub fn candidates(&self, q: &Query) -> impl Iterator<Item = (usize, bool)> + '_ {
        let norm = self
            .normalized
            .get(&(q.direction, normalize_source(&q.source)));
        let masked = self.masked.get(&(q.direction, numeric_mask(&q.source)));
        norm.into_iter()
            .flatten()
            .map(|&i| (i, false))
            .chain(masked.into_iter().flatten().map(|&i| (i, true)))
    }
}

pub(super) fn lookup(entries: &[Entry], queries: &[Query]) -> TmResult<Vec<Vec<Match>>> {
    let mut index = Index::default();
    for (i, e) in entries.iter().enumerate() {
        index.insert(i, e, normalize_source(&e.source_text));
    }
    queries
        .iter()
        .map(|q| {
            q.validate()?;
            let context = q.context();
            let mut hits: Vec<_> = index
                .candidates(q)
                .filter_map(|(i, masked)| {
                    let e = &entries[i];
                    let kind = if masked {
                        if e.source_text == q.source {
                            return None;
                        }
                        Kind::NumericVariant
                    } else if e.source_text != q.source {
                        Kind::NormalizedExact
                    } else if context.as_ref().is_some_and(|(prev, next)| {
                        prev == &e.prev_source_hash && next == &e.next_source_hash
                    }) {
                        Kind::ContextExact
                    } else {
                        Kind::Exact
                    };
                    Some((kind, i))
                })
                .collect();
            let limit = q.limit.unwrap_or(5).min(50);
            let order = |(ka, a): &(Kind, usize), (kb, b): &(Kind, usize)| {
                ka.cmp(kb).then_with(|| rank(entries, *a, *b))
            };
            if hits.len() > limit {
                hits.select_nth_unstable_by(limit, order);
                hits.truncate(limit);
            }
            hits.sort_unstable_by(order);
            Ok(hits
                .into_iter()
                .map(|(kind, i)| {
                    let numeric = kind == Kind::NumericVariant;
                    let (state, reasons) = freshness(&entries[i], q, numeric);
                    Match {
                        entry_index: i,
                        match_kind: kind,
                        freshness: state,
                        stale_reasons: reasons,
                        numeric_changed: numeric,
                        needs_recheck: state != Freshness::VerifiedFresh,
                    }
                })
                .collect())
        })
        .collect()
}
