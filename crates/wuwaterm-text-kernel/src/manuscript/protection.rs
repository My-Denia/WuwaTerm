//! Confirmation is a decision about one translation unit. Paragraph hashes
//! exist only at the boundary of older file formats. No paragraph can give
//! a new unit its partner, its authorship, or another unit's approval.
use super::*;
use crate::text_spans::{paragraph_ranges_chars, segment_core_chars};
use sha2::{Digest, Sha256};

#[derive(Clone, Copy, Debug, Serialize, Deserialize)]
pub enum Direction {
    #[serde(rename = "zh-en")]
    ToEnglish,
    #[serde(rename = "en-zh")]
    ToChinese,
}

#[derive(Clone, Serialize, Deserialize)]
pub(super) struct Entry {
    target_index: u64,
    target_hash: String,
    origin: String,
    source_hash: Option<String>,
    direction: Option<Direction>,
}

const LIST_LIMIT: usize = 512;

#[derive(Serialize)]
#[serde(untagged)]
pub(super) enum Projection {
    Count(usize),
    Entries(Vec<Entry>),
}

/// Unpaired text from a legacy file. A marker without an entry is the
/// original, unprotected text beside a protected passage. Edits retire it.
#[derive(Clone)]
pub(super) struct Detached {
    pub(super) range: Span,
    entry: Option<Entry>,
}

pub(super) fn hash(body: &Rope, [a, b]: Span) -> String {
    let mut digest = Sha256::new();
    for chunk in body.slice(a..b).chunks() {
        digest.update(chunk.as_bytes());
    }
    format!("{:x}", digest.finalize())
}

fn paragraphs(body: &Rope) -> Vec<Span> {
    let chars: Vec<_> = body.chars().collect();
    paragraph_ranges_chars(&chars)
        .into_iter()
        .map(|(a, b)| {
            let (x, y) = segment_core_chars(&chars, a, b);
            [x, y]
        })
        .collect()
}

impl Document {
    pub(super) fn approve(&mut self, ids: Vec<String>, direction: Direction) -> Result<()> {
        let mut ids: HashSet<_> = ids.into_iter().collect();
        for unit in Arc::make_mut(&mut self.units) {
            if ids.remove(&*unit.record.id) {
                if !unit.trust() {
                    return Err(INVALID.into());
                }
                if let [ticket] = self.tickets.as_slice()
                    && ticket.over.is_some()
                    && overlap(ticket.at, unit.s)
                {
                    self.tickets = Arc::default();
                }
                let r = Arc::make_mut(&mut unit.record);
                r.confirmed = Some(direction);
                r.correction_from = None;
            }
        }
        if !ids.is_empty() {
            return Err(INVALID.into());
        }
        self.invalidate_progress();
        Ok(())
    }

    fn targets(&self, units: Units) -> Vec<(Span, usize)> {
        let mut items: Vec<_> = units
            .iter()
            .enumerate()
            .filter_map(|(i, u)| u.t.map(|t| (t, i)))
            .collect();
        items.sort_unstable();
        items
    }

    /// Only v6/v7 and the obsolete tape state need a hash lookup. First
    /// accept the saved position. Relocate only a unique old target. The
    /// result can protect a passage but cannot introduce a bilingual link.
    pub(super) fn restore_protection(&mut self, entries: Vec<Entry>, version: Option<u8>) {
        if entries.is_empty() {
            return;
        }
        let targets = self.targets(Units::Flat(&self.units));
        if version == Some(3) {
            // Current units already carry every confirmation, including siblings
            // on one line. Only loose text can need the old top-level field.
            let mut at = 0;
            if targets.iter().all(|&([x, y], _)| {
                let gap = ink(&self.target, [at, x]);
                at = y;
                !gap
            }) && !ink(&self.target, [at, self.target.len_chars()])
            {
                return;
            }
        }
        let full = version.is_some() && entries.len() == LIST_LIMIT;
        let parts = paragraphs(&self.target);
        let mut by_index = HashMap::<usize, Entry>::new();
        let mut positions = None;
        for mut e in entries {
            let position = usize::try_from(e.target_index).unwrap_or(usize::MAX);
            let current = parts.get(position).map(|&p| hash(&self.target, p));
            if current.as_ref() != Some(&e.target_hash) {
                let table = positions.get_or_insert_with(|| {
                    let mut table = HashMap::new();
                    for (i, &p) in parts.iter().enumerate() {
                        table
                            .entry(hash(&self.target, p))
                            .and_modify(|v| *v = None)
                            .or_insert(Some(i));
                    }
                    table
                });
                if let Some(&Some(i)) = table.get(&e.target_hash) {
                    e.target_index = i as u64;
                } else if let Some(actual) = current {
                    e.target_hash = actual;
                    e.origin = "manual".into();
                    e.source_hash = None;
                    e.direction = None;
                } else {
                    continue;
                }
            }
            by_index
                .entry(e.target_index as usize)
                .and_modify(|old| {
                    if e.origin == "confirmed" {
                        *old = e.clone()
                    }
                })
                .or_insert(e);
        }
        let mut loose = Vec::new();
        for (i, p) in parts.into_iter().enumerate() {
            let e = by_index.remove(&i);
            let start = targets.partition_point(|(r, _)| r[1] <= p[0]);
            let hits = &targets[start..];
            if hits.first().is_none_or(|(t, _)| t[0] >= p[1]) {
                if !full || e.is_some() {
                    loose.push(Detached { range: p, entry: e });
                }
            } else if version != Some(3)
                && let Some(entry) = e
            {
                for &(t, idx) in hits.iter().take_while(|(t, _)| t[0] < p[1]) {
                    let u = &mut Arc::make_mut(&mut self.units)[idx];
                    let exact = t == p
                        && u.trust()
                        && entry.origin == "confirmed"
                        && entry.source_hash
                            == Some(hash(&self.source, core(&self.source, u.s).unwrap()));
                    let r = Arc::make_mut(&mut u.record);
                    if exact {
                        r.confirmed = entry.direction
                    } else {
                        r.origin = Hand
                    }
                }
            }
        }
        self.detached = Arc::new(loose);
        self.invalidate_progress();
    }

    /// A conservative v6 projection. Mixed paragraphs never pretend that a
    /// single confirmation covers all their text. The v3 units keep every
    /// decision, independently of this old field's 512-entry ceiling.
    pub(super) fn projection(
        &self,
        items: Units,
        range: Option<Span>,
        count: bool,
        listed: bool,
    ) -> Projection {
        if let Some(r) = range {
            return Projection::Count(
                items
                    .iter()
                    .filter(|u| u.protected() && u.t.is_some_and(|t| overlap(t, r)))
                    .count(),
            );
        }
        // Older clients have no pending-pair state. Protect loose ink in
        // that projection without treating it as a known translation.
        if self.target.len_chars() == 0 {
            return if count {
                Projection::Count(0)
            } else {
                Projection::Entries(vec![])
            };
        }
        let targets = self.targets(items);
        let mut remaining = targets.as_slice();
        let mut entries = vec![];
        let mut manual = vec![];
        let mut total = 0;
        for (i, p) in paragraphs(&self.target).into_iter().enumerate() {
            while remaining.first().is_some_and(|(t, _)| t[1] <= p[0]) {
                remaining = &remaining[1..];
            }
            let mut held = false;
            let mut at = p[0];
            let mut confirmed = None;
            for &(t, index) in remaining.iter().take_while(|(t, _)| t[0] < p[1]) {
                let u = items.at(index);
                held |= u.protected() || ink(&self.target, [at, t[0]]);
                at = t[1];
                if t == p
                    && u.trust()
                    && let Some(direction) = u.record.confirmed
                {
                    confirmed = Some((u.s, direction));
                }
            }
            let detached = if at == p[0]
                && let Ok(k) = self.detached.binary_search_by_key(&p, |a| a.range)
            {
                let Some(entry) = &self.detached[k].entry else {
                    continue;
                };
                Some(entry)
            } else {
                if !held && !ink(&self.target, [at, p[1]]) {
                    continue;
                }
                None
            };
            total += 1;
            if count {
                continue;
            }

            // Defer manual hashes until we know which slots remain after
            // confirmations, including those on unpaired legacy paragraphs.
            let row = (i as u64, p, confirmed, detached);
            if listed && confirmed.is_none() && detached.is_none_or(|e| e.origin != "confirmed") {
                if manual.len() + entries.len() < LIST_LIMIT {
                    manual.push(row);
                }
            } else {
                entries.push(row);
                if listed && entries.len() == LIST_LIMIT {
                    break;
                }
            }
        }
        if count {
            return Projection::Count(total);
        }
        if !manual.is_empty() {
            entries.extend(manual.into_iter().take(LIST_LIMIT - entries.len()));
            entries.sort_unstable_by_key(|row| row.0);
        }
        Projection::Entries(
            entries
                .into_iter()
                .map(|(target_index, p, confirmed, detached)| match detached {
                    Some(entry) => Entry {
                        target_index,
                        ..entry.clone()
                    },
                    None => Entry {
                        target_index,
                        target_hash: hash(&self.target, p),
                        origin: if confirmed.is_some() {
                            "confirmed"
                        } else {
                            "manual"
                        }
                        .into(),
                        source_hash: confirmed
                            .map(|(s, _)| hash(&self.source, core(&self.source, s).unwrap())),
                        direction: confirmed.map(|(_, d)| d),
                    },
                })
                .collect(),
        )
    }
}
