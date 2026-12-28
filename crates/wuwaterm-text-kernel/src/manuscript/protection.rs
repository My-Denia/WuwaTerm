//! Confirmation is a decision about one translation unit. Paragraph hashes
//! exist only at the boundary of older file formats. No paragraph can give
//! a new unit its partner, its authorship, or another unit's approval.
use super::*;
use crate::text_spans::{paragraph_ranges_chars, segment_core_chars};
use sha2::{Digest, Sha256};

#[derive(Clone, Copy, Debug, Serialize, Deserialize)]
pub(super) enum Direction {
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

/// Unpaired text from a legacy file. A marker without an entry is the
/// original, unprotected text beside a protected passage. Edits retire it.
#[derive(Clone)]
pub(super) struct Detached {
    pub(super) range: Span,
    entry: Option<Entry>,
}

fn hash(body: &Rope, [a, b]: Span) -> String {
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
                let r = Arc::make_mut(&mut unit.record);
                r.confirmed = Some(direction);
                r.correction_from = None;
            }
        }
        if !ids.is_empty() {
            return Err(INVALID.into());
        }
        Ok(())
    }

    fn targets(&self) -> Vec<(Span, usize)> {
        let mut items: Vec<_> = self
            .units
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
        let targets = self.targets();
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
        let full = version.is_some() && entries.len() == 512;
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
        if by_index.is_empty() {
            return;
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
    }

    /// A conservative v6 projection. Mixed paragraphs never pretend that a
    /// single confirmation covers all their text. The v3 units keep every
    /// decision, independently of this old field's 512-entry ceiling.
    pub(super) fn projection(
        &self,
        structured: bool,
        range: Option<Span>,
        count: bool,
        listed: bool,
    ) -> Value {
        if let Some(r) = range {
            return json!(
                self.units
                    .iter()
                    .filter(|u| u.protected() && u.t.is_some_and(|t| overlap(t, r)))
                    .count()
            );
        }
        let guarded = structured
            || !self.detached.is_empty()
            || !self.orphans.is_empty()
            || self
                .units
                .iter()
                .any(|u| u.protected() || matches!(u.record.origin, Machine | Doubt));
        if !guarded || self.target.len_chars() == 0 {
            return if count { json!(0) } else { json!([]) };
        }
        let targets = self.targets();
        let mut entries = vec![];
        let mut total = 0;
        for (i, p) in paragraphs(&self.target).into_iter().enumerate() {
            let start = targets.partition_point(|(t, _)| t[1] <= p[0]);
            let hits = &targets[start..];
            let mut held = false;
            let mut at = p[0];
            let mut confirmed = None;
            for &(t, index) in hits.iter().take_while(|(t, _)| t[0] < p[1]) {
                let u = &self.units[index];
                held |= u.protected() || ink(&self.target, [at, t[0]]);
                at = t[1];
                if t == p
                    && u.trust()
                    && let Some(direction) = u.record.confirmed
                {
                    confirmed = Some((u.s, direction));
                }
            }
            if at == p[0]
                && let Ok(k) = self.detached.binary_search_by_key(&p, |a| a.range)
            {
                if let Some(entry) = &self.detached[k].entry {
                    total += 1;
                    if !count {
                        entries.push(Entry {
                            target_index: i as u64,
                            ..entry.clone()
                        });
                    }
                }
                continue;
            }
            if !held && !ink(&self.target, [at, p[1]]) {
                continue;
            }
            total += 1;
            if count {
                continue;
            }
            entries.push(Entry {
                target_index: i as u64,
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
            });
        }
        if count {
            return json!(total);
        }
        if listed && entries.len() > 512 {
            entries.sort_by_key(|e| e.origin != "confirmed");
            entries.truncate(512);
            entries.sort_unstable_by_key(|e| e.target_index);
        }
        json!(entries)
    }
}
