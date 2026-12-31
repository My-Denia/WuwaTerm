//! A mutable editing timeline. Document supplies the existing ownership rules,
//! ropes and request state. Its flat unit list is populated only for a local
//! splice or for operations that actually require the complete manuscript.
use super::*;
use offset_index::ChunkedOffsetIndex;
use std::collections::{BTreeSet, VecDeque};
mod navigation;
mod operations;
mod windows;
pub use navigation::Focus;
use windows::ReviewTable;

const HISTORY: usize = 50;
type UnitNode = Arc<Record>;
type Entry = (u32, Span);

#[derive(Default)]
struct Slab {
    nodes: Vec<Option<UnitNode>>,
    free: Vec<u32>,
}

impl Slab {
    fn reserve(&mut self) -> u32 {
        self.free.pop().unwrap_or_else(|| {
            let slot = self.nodes.len() as u32;
            self.nodes.push(None);
            slot
        })
    }
    fn get(&self, slot: u32) -> &UnitNode {
        self.nodes[slot as usize].as_ref().unwrap()
    }
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct Splice {
    pub side: Side,
    pub start: usize,
    pub end: usize,
    pub text: String,
}

/// Relative to the last requested review partition. A structural change
/// invalidates window indices, otherwise only the listed projections changed.
#[derive(Debug, Default, Serialize)]
pub struct ReviewDelta {
    pub changed_windows: Vec<usize>,
    pub window_count: usize,
    pub window_structural_change: bool,
}

#[derive(Debug, Serialize)]
pub struct Step {
    pub step_id: u64,
    pub delta: EditDelta,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub review: Option<ReviewDelta>,
    pub splices: Vec<Splice>,
}

impl Edit {
    pub fn text(side: Side, start: usize, end: usize, text: String) -> Self {
        Self {
            side,
            start,
            end,
            text,
            transfer: None,
            pasted: false,
            inferred: false,
        }
    }
}

// A patch swaps with the current state on every undo/redo. Neither a rope
// root nor a dense snapshot is retained for a typing step.
struct IndexPatch {
    side: Side,
    start: usize,
    remove: usize,
    insert: Vec<Entry>,
    shift: isize,
}

impl IndexPatch {
    fn between(side: Side, index: &ChunkedOffsetIndex, after: &[Entry], shift: isize) -> Self {
        let start = after
            .iter()
            .enumerate()
            .take(index.len())
            .take_while(|&(i, &(slot, span))| {
                index.slot(i) == slot && index.span(slot) == Some(span)
            })
            .count();
        let mut suffix = 0;
        while suffix < index.len().min(after.len()) - start {
            let (slot, span) = after[after.len() - 1 - suffix];
            if index.slot(index.len() - 1 - suffix) != slot
                || index
                    .span(slot)
                    .unwrap()
                    .map(|x| x.checked_add_signed(shift))
                    != span.map(Some)
            {
                break;
            }
            suffix += 1;
        }
        Self {
            side,
            start,
            remove: index.len() - start - suffix,
            insert: after[start..after.len() - suffix].to_vec(),
            shift,
        }
    }
    fn swap(&mut self, index: &mut ChunkedOffsetIndex) {
        let previous = index.entries(self.start, self.start + self.remove);
        index.replace(self.start, self.remove, &self.insert, self.shift);
        self.remove = self.insert.len();
        self.insert = previous;
        self.shift = -self.shift;
    }
}

struct Metadata {
    orphans: Arc<Vec<Span>>,
    detached: Arc<Vec<Detached>>,
    cut: Option<Arc<Cut>>,
    tickets: Arc<Vec<Ticket>>,
    inferred: bool,
}
impl Metadata {
    fn of(doc: &Document) -> Self {
        Self {
            orphans: doc.orphans.clone(),
            detached: doc.detached.clone(),
            cut: doc.cut.clone(),
            tickets: doc.tickets.clone(),
            inferred: doc.inferred,
        }
    }
    fn swap(&mut self, doc: &mut Document) {
        use std::mem::swap;
        swap(&mut self.orphans, &mut doc.orphans);
        swap(&mut self.detached, &mut doc.detached);
        swap(&mut self.cut, &mut doc.cut);
        swap(&mut self.tickets, &mut doc.tickets);
        swap(&mut self.inferred, &mut doc.inferred);
    }
}

struct Patch {
    indexes: Vec<IndexPatch>,
    records: Vec<(u32, Option<UnitNode>)>,
    splice: Vec<Splice>,
    meta: Metadata,
    global: bool,
}

struct UndoRecord {
    before: u64,
    after: u64,
    patches: Vec<Patch>,
    delta: EditDelta,
    typing: Option<(Side, usize)>,
}

pub struct ManuscriptSession {
    doc: Document,
    units: Slab,
    source_index: ChunkedOffsetIndex,
    target_index: ChunkedOffsetIndex,
    linked: BTreeSet<usize>,
    crossed: Vec<bool>,
    summary: OnceLock<BTreeSet<usize>>,
    info: OnceLock<ManuscriptInfo>,
    overview: OnceLock<Overview>,
    trusted: [BTreeSet<usize>; 2],
    stats: UnitStats,
    review: Option<ReviewTable>,
    journal: VecDeque<UndoRecord>,
    redo: Vec<UndoRecord>,
    step: u64,
    next: u64,
}

fn count(text: &str) -> usize {
    text.chars().filter(|&c| !space(c)).count()
}

impl ManuscriptSession {
    pub fn open(key: &str, source: &str, target: &str) -> Result<Self> {
        Self::reopen(key, source, target, None, vec![])
    }

    pub fn reopen(
        key: &str,
        source: &str,
        target: &str,
        alignments: Option<Vec<(Span, Option<Span>)>>,
        confirmed: Vec<Span>,
    ) -> Result<Self> {
        let mut doc = Document::empty(key.into(), source.into(), target.into())?;
        let pairs = alignments.map(|a| {
            a.into_iter()
                .map(|(s, t)| Pair {
                    source: s.into(),
                    target: t.map(Into::into),
                })
                .collect()
        });
        doc.reopen(pairs, confirmed)?;
        Ok(Self::from_document(doc))
    }

    pub fn from_v8_state(key: &str, source: &str, target: &str, state: &str) -> Result<Self> {
        let mut doc = Document::empty(key.into(), source.into(), target.into())?;
        doc.read(serde_json::from_str(state).map_err(|_| INVALID)?)?;
        Ok(Self::from_document(doc))
    }

    pub fn open_json(input: &str) -> Result<Self> {
        let action = serde_json::from_str(input).map_err(|_| INVALID)?;
        Ok(Self::from_document(Document::open(action)?))
    }

    fn from_document(mut doc: Document) -> Self {
        let mut source = vec![];
        let mut target = vec![];
        let mut units = Slab::default();
        for u in std::mem::take(&mut doc.units).iter() {
            let slot = units.reserve();
            units.nodes[slot as usize] = Some(u.record.clone());
            source.push((slot, u.s));
            if let Some(t) = u.t {
                target.push((slot, t))
            }
        }
        target.sort_unstable_by_key(|e| e.1);
        doc.invalidate_caches();
        let mut session = Self {
            doc,
            units,
            source_index: ChunkedOffsetIndex::new(&source),
            target_index: ChunkedOffsetIndex::new(&target),
            linked: BTreeSet::new(),
            crossed: vec![],
            summary: OnceLock::new(),
            info: OnceLock::new(),
            overview: OnceLock::new(),
            trusted: Default::default(),
            stats: UnitStats::default(),
            review: None,
            journal: VecDeque::new(),
            redo: vec![],
            step: 0,
            next: 1,
        };
        session.stats.source_non_ws_chars =
            session.doc.source.chars().filter(|&c| !space(c)).count();
        session.stats.target_non_ws_chars =
            session.doc.target.chars().filter(|&c| !space(c)).count();
        session.recount();
        session
    }

    fn index(&self, side: Side) -> &ChunkedOffsetIndex {
        match side {
            Source => &self.source_index,
            Target => &self.target_index,
        }
    }

    fn unit(&self, slot: u32) -> Unit {
        Unit {
            s: self.source_index.span(slot).unwrap(),
            t: self.target_index.span(slot),
            record: self.units.get(slot).clone(),
        }
    }

    pub(super) fn source_unit(&self, rank: usize) -> Unit {
        self.unit(self.source_index.slot(rank))
    }

    pub(super) fn source_range(&self, [a, b]: Span) -> std::ops::Range<usize> {
        self.source_index.partition_point(|r| r[1] <= a)
            ..self.source_index.partition_point(|r| r[0] < b)
    }

    fn projection(&self, side: Side, start: usize, end: usize) -> Document {
        let mut doc = self.doc.clone();
        doc.units = Arc::new(
            (start..end)
                .map(|i| self.unit(self.index(side).slot(i)))
                .collect(),
        );
        doc
    }

    fn snapshot(&self) -> Document {
        self.projection(Source, 0, self.stats.total)
    }
    pub fn unit_stats(&self) -> UnitStats {
        self.stats
    }
    pub fn step_id(&self) -> u64 {
        self.step
    }
    pub fn save_state_json(&self, draft: bool) -> Result<String> {
        self.snapshot().save(draft)
    }

    pub(super) fn summary_indices(&self) -> Option<impl Iterator<Item = usize> + '_> {
        if self.stats.unlinked != 0 || !self.crossed.is_empty() || self.stats.orphans != 0 {
            return None;
        }
        let indices = self.summary.get_or_init(|| {
            (0..self.stats.total)
                .filter(|&i| {
                    let unit = self.source_unit(i);
                    self.doc.summary_candidate(&unit)
                })
                .collect()
        });
        Some(indices.iter().copied())
    }

    fn account(&mut self, slot: u32, add: bool) {
        let unit = self.unit(slot);
        self.stats.adjust(&unit, add);
        if let Some(indices) = self.summary.get_mut() {
            let i = self.source_index.rank(slot);
            if add && self.doc.summary_candidate(&unit) {
                indices.insert(i);
            } else {
                indices.remove(&i);
            }
        }
        if unit.trust() {
            for side in [Source, Target] {
                let rank = self.index(side).rank(slot);
                let set = &mut self.trusted[side as usize];
                if add {
                    set.insert(rank);
                } else {
                    set.remove(&rank);
                }
            }
        }
    }

    fn recount(&mut self) {
        self.stats = UnitStats {
            source_non_ws_chars: self.stats.source_non_ws_chars,
            target_non_ws_chars: self.stats.target_non_ws_chars,
            ..Default::default()
        };
        self.linked.clear();
        self.summary.take();
        // A link belongs to a crossed run if either adjacent cut separates
        // unequal sets of source and target occurrences. Typing preserves order.
        self.crossed.clear();
        let mut high = 0;
        let mut open = false;
        self.trusted.iter_mut().for_each(BTreeSet::clear);
        for rank in 0..self.source_index.len() {
            let slot = self.source_index.slot(rank);
            if self.target_index.span(slot).is_some() {
                high = high.max(self.target_index.rank(slot));
                let next_open = high > self.linked.len();
                if open || next_open {
                    self.crossed.resize(rank + 1, false);
                    self.crossed[rank] = true;
                }
                open = next_open;
                self.linked.insert(rank);
            }
            self.account(slot, true);
        }
        self.stats.refresh(&self.doc);
        if let Some(review) = &mut self.review {
            review.invalid = true;
        }
    }

    fn swap_patch(&mut self, patch: &mut Patch, prepared: Option<Document>) {
        self.info.take();
        self.overview.take();
        if !patch.global {
            for &(slot, _) in &patch.records {
                self.account(slot, false);
            }
        }
        for p in &mut patch.indexes {
            p.swap(if p.side == Source {
                &mut self.source_index
            } else {
                &mut self.target_index
            });
        }
        for (slot, node) in &mut patch.records {
            std::mem::swap(&mut self.units.nodes[*slot as usize], node);
        }
        if patch.global {
            self.units.free = self
                .units
                .nodes
                .iter()
                .enumerate()
                .filter_map(|(i, u)| u.is_none().then_some(i as u32))
                .collect();
        }
        patch.meta.swap(&mut self.doc);
        let replay = prepared.is_none() || patch.splice.len() > 1;
        for splice in &mut patch.splice {
            let (body, chars) = match splice.side {
                Source => (&mut self.doc.source, &mut self.stats.source_non_ws_chars),
                Target => (&mut self.doc.target, &mut self.stats.target_non_ws_chars),
            };
            let removed = body.slice(splice.start..splice.end).to_string();
            *chars = *chars - count(&removed) + count(&splice.text);
            if replay {
                body.remove(splice.start..splice.end);
                body.insert(splice.start, &splice.text);
            }
            splice.end = splice.start + splice.text.chars().count();
            splice.text = removed;
        }
        patch.splice.reverse();
        if let Some(doc) = prepared {
            self.doc.source = doc.source;
            self.doc.target = doc.target;
        }
        if patch.global {
            self.recount();
        } else {
            for &(slot, _) in &patch.records {
                self.account(slot, true);
            }
            self.stats.refresh(&self.doc);
            if let Some(review) = &mut self.review {
                let p = &patch.indexes[0];
                let edit = &patch.splice[0];
                if !review.invalid
                    && !review.edited(
                        &self.doc,
                        edit,
                        -p.shift,
                        &self.source_index,
                        &self.target_index,
                        self.stats.total == self.stats.pending,
                    )
                {
                    review.invalid = true;
                }
            }
        }
    }

    fn local(&mut self, e: &Edit) -> Option<(Patch, Vec<usize>)> {
        if e.transfer.is_some()
            || e.pasted
            || e.inferred
            || e.start > e.end
            || e.end > self.doc.body(e.side).len_chars()
        {
            return None;
        }
        let idx = self.index(e.side);
        let start = idx.partition_point(|s| s[1] < e.start);
        let end = idx.partition_point(|s| s[0] <= e.end);
        if end - start > 3 {
            return None;
        }
        if e.side == Target
            && e.start < e.end
            && (self.stats.doubt != 0 || self.doc.inferred)
            && count(&e.text) == 0
            && self
                .doc
                .target
                .slice(e.start..e.end)
                .chars()
                .filter(|&c| !space(c))
                .count()
                == self.stats.target_non_ws_chars
        {
            return None;
        }
        let mut doc = self.projection(e.side, start, end);
        let changed = doc.local_edit(e, self.stats.linked != 0)?;
        let mut ranks: Vec<_> = changed
            .into_iter()
            .map(|i| self.source_index.rank(idx.slot(start + i)))
            .collect();
        ranks.sort_unstable();
        let mut records = vec![];
        let mut insert = vec![];
        for (i, u) in doc.units.iter().enumerate() {
            let slot = idx.slot(start + i);
            if !Arc::ptr_eq(self.units.get(slot), &u.record) {
                records.push((slot, Some(u.record.clone())));
            }
            insert.push((slot, u.range(e.side)?));
        }
        let shift = e.text.chars().count() as isize - (e.end - e.start) as isize;
        let mut patch = Patch {
            indexes: vec![IndexPatch {
                side: e.side,
                start,
                remove: end - start,
                insert,
                shift,
            }],
            records,
            splice: vec![Splice::from(e)],
            meta: Metadata::of(&doc),
            global: false,
        };
        self.swap_patch(&mut patch, Some(doc));
        Some((patch, ranks))
    }

    // Structural operations use the same validated transaction as snapshots.
    // Persist only changed records, index runs and inverse editor splices.
    fn install(&mut self, doc: Document, splice: Vec<Splice>) -> Patch {
        let mut by_id: HashMap<_, _> = self
            .units
            .nodes
            .iter()
            .enumerate()
            .filter_map(|(i, r)| r.as_ref().map(|r| (r.id.clone(), i as u32)))
            .collect();
        let mut records = vec![];
        let mut source = vec![];
        let mut target = vec![];
        for u in doc.units.iter() {
            let slot = by_id
                .remove(&u.record.id)
                .unwrap_or_else(|| self.units.reserve());
            if self.units.nodes[slot as usize]
                .as_ref()
                .is_none_or(|r| !Arc::ptr_eq(r, &u.record))
            {
                records.push((slot, Some(u.record.clone())));
            }
            source.push((slot, u.s));
            if let Some(t) = u.t {
                target.push((slot, t));
            }
        }
        records.extend(by_id.into_values().map(|slot| (slot, None)));
        target.sort_unstable_by_key(|e| e.1);
        let indexes = [(Source, source), (Target, target)]
            .into_iter()
            .map(|(side, rows)| {
                let shift =
                    doc.body(side).len_chars() as isize - self.doc.body(side).len_chars() as isize;
                IndexPatch::between(side, self.index(side), &rows, shift)
            })
            .collect();
        let mut patch = Patch {
            indexes,
            records,
            splice,
            meta: Metadata::of(&doc),
            global: true,
        };
        self.swap_patch(&mut patch, Some(doc));
        patch
    }

    pub fn edit(&mut self, edit: Edit, coalesce: bool) -> Result<Step> {
        self.edit_batch(vec![edit], coalesce)
    }

    pub fn edit_batch(&mut self, edits: Vec<Edit>, coalesce: bool) -> Result<Step> {
        if edits.is_empty() {
            return Err(INVALID.into());
        }
        let mut patches = vec![];
        let mut delta = EditDelta {
            unit_count: self.stats.total,
            ..Default::default()
        };
        for e in &edits {
            if let Some((patch, changed)) = self.local(e) {
                patches.push(patch);
                delta.changed_units.extend(changed);
            } else {
                for patch in patches.iter_mut().rev() {
                    self.swap_patch(patch, None);
                }
                let mut doc = self.snapshot();
                let prior = doc.units.clone();
                let splices = edits.iter().map(Splice::from).collect();
                let delta = doc.edits(edits, &prior).inspect_err(|_| {
                    // Discard speculative invalidations after rolling back the batch.
                    self.finish_review();
                })?;
                let patch = self.install(doc, splices);
                return Ok(self.commit(vec![patch], delta, None, false));
            }
        }
        delta.changed_units.sort_unstable();
        delta.changed_units.dedup();
        let typing = match edits.as_slice() {
            [e] if e.start == e.end
                && e.text.chars().count() == 1
                && !e.text.contains(['\r', '\n']) =>
            {
                Some((e.side, e.start))
            }
            _ => None,
        };
        Ok(self.commit(patches, delta, typing, coalesce))
    }

    fn commit(
        &mut self,
        patches: Vec<Patch>,
        delta: EditDelta,
        typing: Option<(Side, usize)>,
        coalesce: bool,
    ) -> Step {
        if coalesce
            && self.redo.is_empty()
            && let Some(last) = self.journal.back_mut()
            && typing.is_some()
            && last.typing == typing
            && last.delta.changed_units == delta.changed_units
        {
            // An uninterrupted insertion is undone with one deletion.
            // A seam can change the neighbour set, in which case keep
            // the two local index patches in the same transaction.
            let prev = last.patches.last_mut().unwrap();
            let next = patches.into_iter().next().unwrap();
            if prev.indexes[0].start == next.indexes[0].start
                && prev.indexes[0].remove == next.indexes[0].remove
            {
                prev.splice[0].end += 1;
                prev.indexes[0].shift += next.indexes[0].shift;
                for entry in next.records {
                    if !prev.records.iter().any(|r| r.0 == entry.0) {
                        prev.records.push(entry);
                    }
                }
            } else {
                last.patches.push(next);
            }
            last.typing = typing.map(|(s, p)| (s, p + 1));
        } else {
            self.journal.push_back(UndoRecord {
                before: self.step,
                after: self.next,
                patches,
                delta: delta.clone(),
                typing: typing.map(|(s, p)| (s, p + 1)),
            });
            self.step = self.next;
            self.next += 1;
            if self.journal.len() > HISTORY {
                self.journal.pop_front();
            }
        }
        self.redo.clear();
        Step {
            step_id: self.step,
            review: self.finish_review(),
            delta,
            splices: vec![],
        }
    }

    pub fn undo(&mut self) -> Result<Step> {
        self.undo_to(self.journal.back().ok_or("nothing to undo")?.before)
    }

    pub fn undo_to(&mut self, id: u64) -> Result<Step> {
        if id != self.step && !self.journal.iter().any(|r| r.before == id) {
            return Err("unknown undo step".into());
        }
        let structural = self
            .journal
            .iter()
            .rev()
            .take_while(|r| r.after != id)
            .any(|r| r.delta.structural_change);
        let before = structural.then(|| self.snapshot());
        let mut touched = HashSet::new();
        let mut changed = vec![];
        let mut splices = vec![];
        while self.step != id {
            let mut record = self.journal.pop_back().unwrap();
            if structural {
                touched.extend(
                    record
                        .delta
                        .changed_units
                        .iter()
                        .map(|&i| self.units.get(self.source_index.slot(i)).id.clone()),
                );
            }
            for patch in record.patches.iter_mut().rev() {
                splices.extend(patch.splice.iter().cloned());
                self.swap_patch(patch, None);
            }
            changed.extend_from_slice(&record.delta.changed_units);
            self.step = record.before;
            self.redo.push(record);
        }
        changed.sort_unstable();
        changed.dedup();
        let delta = if let Some(before) = before {
            edit::structural_delta(Units::Flat(&before.units), Units::Indexed(self), &touched)
        } else {
            EditDelta {
                changed_units: changed,
                unit_count: self.stats.total,
                ..Default::default()
            }
        };
        Ok(Step {
            step_id: self.step,
            review: self.finish_review(),
            delta,
            splices,
        })
    }

    pub fn redo(&mut self) -> Result<Step> {
        let mut record = self.redo.pop().ok_or("nothing to redo")?;
        let mut splices = vec![];
        for patch in &mut record.patches {
            splices.extend(patch.splice.iter().cloned());
            self.swap_patch(patch, None);
        }
        self.step = record.after;
        let delta = record.delta.clone();
        self.journal.push_back(record);
        Ok(Step {
            step_id: self.step,
            review: self.finish_review(),
            delta,
            splices,
        })
    }
}

impl From<&Edit> for Splice {
    fn from(e: &Edit) -> Self {
        Self {
            side: e.side,
            start: e.start,
            end: e.end,
            text: e.text.clone(),
        }
    }
}
