//! One ordered manuscript, with a bounded timeline of user actions.
use super::*;
use std::{collections::VecDeque, mem::swap};
mod operations;
mod windows;
use windows::ReviewTable;

const HISTORY: usize = 50;

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct Splice {
    pub side: Side,
    pub start: usize,
    pub end: usize,
    pub text: String,
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct Utf16Splice {
    pub side: Side,
    pub from_u16: usize,
    pub to_u16: usize,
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
    pub tx_id: u64,
    pub evicted_tx_ids: Vec<u64>,
    pub truncated_tx_ids: Vec<u64>,
    pub can_undo: bool,
    pub can_redo: bool,
    pub delta: EditDelta,
    pub stats: UnitStats,
    pub info: ManuscriptInfo,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub review: Option<ReviewDelta>,
    pub splices: Vec<Splice>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub utf16_splices: Vec<Utf16Splice>,
}

pub(super) fn compute_utf16_splices(
    mut bodies: [Rope; 2],
    splices: &[Splice],
) -> Vec<Utf16Splice> {
    if splices.is_empty() {
        return vec![];
    }
    let last = splices.len() - 1;
    let mut out = Vec::with_capacity(splices.len());
    for (idx, e) in splices.iter().enumerate() {
        let body = &mut bodies[e.side as usize];
        let (from_u16, to_u16) = if body.len_chars() == body.len_utf16_cu() {
            (e.start, e.end)
        } else {
            (body.char_to_utf16_cu(e.start), body.char_to_utf16_cu(e.end))
        };
        out.push(Utf16Splice {
            side: e.side,
            from_u16,
            to_u16,
            text: e.text.clone(),
        });
        if idx < last {
            e.apply(body);
        }
    }
    out
}

pub(super) fn resolve_utf16_offset(body: &Rope, utf16: usize) -> Result<usize> {
    let total_u16 = body.len_utf16_cu();
    if utf16 > total_u16 {
        return Err(INVALID.into());
    }
    if body.len_chars() == total_u16 {
        return Ok(utf16);
    }
    let scalar = body.utf16_cu_to_char(utf16);
    if body.char_to_utf16_cu(scalar) != utf16 {
        return Err("utf16 offset splits surrogate pair".into());
    }
    Ok(scalar)
}

pub(super) fn resolve_utf16_edits(doc: &Document, mut edits: Vec<Edit>) -> Result<Vec<Edit>> {
    if edits.is_empty() {
        return Err(INVALID.into());
    }
    if edits.len() == 1 {
        let e = &mut edits[0];
        if e.start > e.end {
            return Err(INVALID.into());
        }
        let body = doc.body(e.side);
        e.start = resolve_utf16_offset(body, e.start)?;
        e.end = resolve_utf16_offset(body, e.end)?;
        return Ok(edits);
    }
    let mut bodies = [doc.source.clone(), doc.target.clone()];
    let last = edits.len() - 1;
    for (idx, e) in edits.iter_mut().enumerate() {
        if e.start > e.end {
            return Err(INVALID.into());
        }
        let body = &mut bodies[e.side as usize];
        e.start = resolve_utf16_offset(body, e.start)?;
        e.end = resolve_utf16_offset(body, e.end)?;
        if idx < last {
            if e.start != e.end {
                body.remove(e.start..e.end);
            }
            if !e.text.is_empty() {
                body.insert(e.start, &e.text);
            }
        }
    }
    Ok(edits)
}

impl Edit {
    fn is_keystroke(&self, doc: &Document) -> bool {
        if self.transfer.is_some() || self.pasted || self.inferred {
            return false;
        }
        match self.end.checked_sub(self.start) {
            Some(0) => self.text.chars().count() == 1 && !self.text.contains(line_break),
            Some(1) if self.text.is_empty() => doc
                .body(self.side)
                .get_char(self.start)
                .is_some_and(|c| !line_break(c)),
            _ => false,
        }
    }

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

#[derive(Clone)]
enum UndoEntry {
    Local {
        gap: usize,
        unit: Option<(usize, Unit)>,
        tickets: Arc<Vec<Ticket>>,
        cut: Option<Arc<Cut>>,
        insertion: Option<edit::Insertion>,
    },
    Snapshot(Box<Document>, OnceLock<Vec<usize>>),
}

#[derive(Clone)]
struct Transaction {
    before: u64,
    after: u64,
    // Empty for a decision. A typing run can cross ownership boundaries.
    changes: Vec<Change>,
    typing: bool,
}

#[derive(Clone)]
struct Change {
    entry: UndoEntry,
    stats: UnitStats,
    // In reverse playback order so a streamed reply can append in place.
    splices: Vec<Splice>,
    delta: EditDelta,
}

impl Change {
    // The end of the inverse splice is the current caret. Keep an exact
    // replacement there, even when the old and new letters are identical.
    fn extend_typing(&mut self, entry: &UndoEntry, delta: &EditDelta, edit: &Splice) -> bool {
        if self.delta.structural_change || &self.delta != delta {
            return false;
        }
        match (&self.entry, entry) {
            (UndoEntry::Local { gap: a, .. }, UndoEntry::Local { gap: b, .. }) if a == b => {}
            (UndoEntry::Snapshot(..), _) => {}
            _ => return false,
        }
        let prior = &mut self.splices[0];
        if edit.start != edit.end {
            prior.end += 1;
        } else if edit.start == prior.end {
            prior.text.push_str(&edit.text);
        } else {
            prior.end -= 1;
            if prior.end < prior.start {
                prior.start = prior.end;
                prior.text.insert_str(0, &edit.text);
            }
        }
        true
    }
}

#[derive(Clone)]
pub struct ManuscriptSession {
    doc: Document,
    summary: OnceLock<Vec<usize>>,
    info: OnceLock<ManuscriptInfo>,
    overview: OnceLock<Overview>,
    state_digest: OnceLock<String>,
    stats: UnitStats,
    review: Option<ReviewTable>,
    journal: VecDeque<Transaction>,
    redo: VecDeque<Transaction>,
    group: Option<(u64, HashSet<Arc<str>>)>,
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
        let pairs = alignments.map(|v| v.into_iter().map(Pair::from).collect());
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

    pub(super) fn from_document(doc: Document) -> Self {
        doc.target_index();
        let session = Self {
            stats: doc.unit_stats(),
            doc,
            summary: OnceLock::new(),
            info: OnceLock::new(),
            overview: OnceLock::new(),
            state_digest: OnceLock::new(),
            review: None,
            journal: VecDeque::new(),
            redo: VecDeque::new(),
            group: None,
            step: 0,
            next: 1,
        };
        session.info();
        session
    }

    pub fn fork(&self) -> Self {
        self.clone()
    }
    pub fn unit_stats(&self) -> UnitStats {
        self.stats
    }
    pub fn step_id(&self) -> u64 {
        self.step
    }
    pub fn state_digest(&self) -> &str {
        self.state_digest.get_or_init(|| self.doc.state_digest())
    }
    pub fn text_len(&self, side: Side) -> usize {
        self.doc.body(side).len_chars()
    }
    pub fn text_len_utf16(&self, side: Side) -> usize {
        self.doc.body(side).len_utf16_cu()
    }
    pub fn read_text(&self, side: Side) -> String {
        self.doc.body(side).to_string()
    }
    pub fn read_slice(&self, side: Side, start_scalar: usize, end_scalar: usize) -> Result<String> {
        let body = self.doc.body(side);
        if start_scalar > end_scalar || end_scalar > body.len_chars() {
            return Err(INVALID.into());
        }
        Ok(body.slice(start_scalar..end_scalar).to_string())
    }
    pub fn write_slice_utf8(
        &self,
        side: Side,
        start_scalar: usize,
        end_scalar: usize,
        out: &mut Vec<u8>,
    ) -> Result<()> {
        let body = self.doc.body(side);
        if start_scalar > end_scalar || end_scalar > body.len_chars() {
            return Err(INVALID.into());
        }
        let slice = body.slice(start_scalar..end_scalar);
        out.clear();
        out.reserve(slice.len_bytes());
        for chunk in slice.chunks() {
            out.extend_from_slice(chunk.as_bytes());
        }
        Ok(())
    }
    pub fn utf16_to_scalar(&self, side: Side, utf16: usize) -> Result<usize> {
        resolve_utf16_offset(self.doc.body(side), utf16)
    }
    pub fn scalar_to_utf16(&self, side: Side, scalar: usize) -> Result<usize> {
        let body = self.doc.body(side);
        let total_chars = body.len_chars();
        if scalar > total_chars {
            return Err(INVALID.into());
        }
        if total_chars == body.len_utf16_cu() {
            return Ok(scalar);
        }
        Ok(body.char_to_utf16_cu(scalar))
    }
    pub fn save_state_json(&self, draft: bool) -> Result<String> {
        self.doc.materialized().save(draft)
    }

    pub fn begin_group(&mut self) -> Result<()> {
        if self.group.is_some() {
            return Err("group already open".into());
        }
        self.group = Some((self.step, HashSet::new()));
        Ok(())
    }
    pub fn end_group(&mut self) -> Result<()> {
        let (start, ids) = self.group.take().ok_or("no open group")?;
        if self.step != start {
            let last = &mut self.journal.back_mut().unwrap().changes[0];
            let UndoEntry::Snapshot(before, _) = &last.entry else {
                unreachable!()
            };
            last.delta = edit::structural_delta(&before.units, &self.doc.units, &ids);
        }
        Ok(())
    }

    // The same ownership rules run on the touching rows. At most one row
    // can own this edit. Everything after it moves with the gap.
    fn local(&self, e: &Edit) -> Option<(UndoEntry, EditDelta)> {
        if e.transfer.is_some()
            || e.pasted
            || e.inferred
            || e.start > e.end
            || e.end > self.doc.body(e.side).len_chars()
            || e.side == Target
                && (!self.doc.detached.is_empty()
                    || !self.doc.orphans.is_empty()
                    || e.start < e.end
                        && (self.stats.doubt != 0 || self.doc.inferred)
                        && count(&e.text) == 0)
        {
            return None;
        }
        let start = self.doc.partition(e.side, |r| r[1] < e.start);
        let end = self.doc.partition(e.side, |r| r[0] <= e.end);
        // Filling a file slot also changes a pending source outside the
        // local projection. Restoring a prefix's neighbour needs no slot.
        if end - start > 3
            || e.side == Target
                && e.start == e.end
                && self.stats.pending != 0
                && self.stats.linked != 0
                && self.doc.may_fill_slot(e.start, &e.text, start == end)
        {
            return None;
        }
        let mut doc = self.doc.clone();
        doc.units = Arc::new(
            (start..end)
                .map(|i| self.doc.at(self.doc.index(e.side, i)))
                .collect(),
        );
        doc.gaps = Default::default();
        doc.invalidate_caches();
        let changed = doc.local_edit(e, self.stats.linked != 0)?;
        let (gap, unit) = match changed.as_slice() {
            [] => (self.doc.partition(e.side, |r| r[1] <= e.start), None),
            &[i] => (
                start + i + 1,
                Some((self.doc.index(e.side, start + i), doc.units[i].clone())),
            ),
            _ => return None,
        };
        let delta = EditDelta {
            unit_count: self.stats.total,
            changed_units: unit.iter().map(|p| p.0).collect(),
            ..Default::default()
        };
        Some((
            UndoEntry::Local {
                gap,
                unit,
                tickets: doc.tickets,
                cut: doc.cut,
                insertion: doc.insertion,
            },
            delta,
        ))
    }

    // Applying a transaction turns it into its own inverse. Snapshots restore
    // both ropes directly. Only a batch needs intermediate text for splices.
    fn exchange(
        &mut self,
        entry: &mut UndoEntry,
        splices: &mut [Splice],
        restore: Option<UnitStats>,
    ) {
        self.info.take();
        self.overview.take();
        self.state_digest.take();
        let mut scratch =
            (splices.len() > 1).then(|| [self.doc.source.clone(), self.doc.target.clone()]);
        for e in splices.iter_mut().rev() {
            let prior = scratch
                .as_ref()
                .map_or_else(|| self.doc.body(e.side), |b| &b[e.side as usize]);
            let removed = prior.slice(e.start..e.end).to_string();
            let n = e.text.chars().count();
            if let UndoEntry::Local {
                gap,
                unit,
                tickets,
                cut,
                insertion,
            } = entry
            {
                let doc = &mut self.doc;
                swap(tickets, &mut doc.tickets);
                swap(cut, &mut doc.cut);
                swap(insertion, &mut doc.insertion);
                doc.move_gap(e.side, *gap);
                doc.gaps[e.side as usize].1 += n as isize - (e.end - e.start) as isize;
                if let Some((i, other)) = unit {
                    let u = &mut Arc::make_mut(&mut doc.units)[*i];
                    self.stats.adjust(u, false);
                    swap(&mut u.record, &mut other.record);
                    match e.side {
                        Source => swap(&mut u.s, &mut other.s),
                        Target => swap(&mut u.t, &mut other.t),
                    }
                    self.stats.adjust(u, true);
                }
                if e.start != e.end || !e.text.is_empty() {
                    doc.invalidate_body_digest();
                }
                let (body, chars) = match e.side {
                    Source => (&mut doc.source, &mut self.stats.source_non_ws_chars),
                    Target => (&mut doc.target, &mut self.stats.target_non_ws_chars),
                };
                *chars = *chars - count(&removed) + count(&e.text);
                e.apply(body);
                self.stats.refresh(doc);
                if let Some((i, _)) = unit
                    && let Some(indices) = self.summary.get_mut()
                {
                    let include = doc.summary_candidate(&doc.at(*i));
                    match indices.binary_search(i) {
                        Ok(j) if !include => {
                            indices.remove(j);
                        }
                        Err(j) if include => indices.insert(j, *i),
                        _ => {}
                    }
                }
            } else if let Some(bodies) = &mut scratch {
                e.apply(&mut bodies[e.side as usize]);
            }
            e.end = e.start + n;
            e.text = removed;
        }
        splices.reverse();
        if let UndoEntry::Snapshot(other, summary) = entry {
            swap(&mut self.doc, other);
            swap(&mut self.summary, summary);
            self.stats = restore.unwrap_or_else(|| self.doc.unit_stats());
        }
    }

    pub fn edit(&mut self, edit: Edit, coalesce: bool) -> Result<Step> {
        self.edit_batch(vec![edit], coalesce)
    }
    pub fn edit_utf16(
        &mut self,
        side: Side,
        from_u16: usize,
        to_u16: usize,
        text: String,
        coalesce: bool,
    ) -> Result<Step> {
        self.edit_utf16_with_flags(side, from_u16, to_u16, text, coalesce, false, false)
    }
    pub fn edit_utf16_with_flags(
        &mut self,
        side: Side,
        from_u16: usize,
        to_u16: usize,
        text: String,
        coalesce: bool,
        pasted: bool,
        inferred: bool,
    ) -> Result<Step> {
        if from_u16 > to_u16 {
            return Err(INVALID.into());
        }
        let start = self.utf16_to_scalar(side, from_u16)?;
        let end = self.utf16_to_scalar(side, to_u16)?;
        self.edit(
            Edit {
                side,
                start,
                end,
                text,
                transfer: None,
                pasted,
                inferred,
            },
            coalesce,
        )
    }
    pub fn edit_batch_utf16(&mut self, edits: Vec<Edit>, coalesce: bool) -> Result<Step> {
        let resolved = resolve_utf16_edits(&self.doc, edits)?;
        self.edit_batch(resolved, coalesce)
    }
    pub fn edit_batch(&mut self, edits: Vec<Edit>, coalesce: bool) -> Result<Step> {
        if edits.is_empty() {
            return Err(INVALID.into());
        }
        let typing = self.group.is_none()
            && matches!(edits.as_slice(), [e] if e.is_keystroke(&self.doc));
        let splices = edits
            .iter()
            .map(|e| Splice {
                side: e.side,
                start: e.start,
                end: e.end,
                text: e.text.clone(),
            })
            .collect();
        if let [e] = edits.as_slice()
            && self.group.as_ref().is_none_or(|g| g.0 != self.step)
            && let Some((entry, delta)) = self.local(e)
        {
            return Ok(self.commit(entry, splices, delta, typing, coalesce));
        }
        let mut doc = self.doc.materialized();
        let delta = doc.edits(edits, &self.doc.units)?;
        Ok(self.commit(
            UndoEntry::Snapshot(Box::new(doc), OnceLock::new()),
            splices,
            delta,
            typing,
            coalesce,
        ))
    }

    fn commit(
        &mut self,
        mut entry: UndoEntry,
        mut splices: Vec<Splice>,
        delta: EditDelta,
        typing: bool,
        coalesce: bool,
    ) -> Step {
        let join = typing
            && coalesce
            && self.redo.is_empty()
            && self.journal.back().is_some_and(|last| {
                if !last.typing {
                    return false;
                }
                let prev = &last.changes.last().unwrap().splices[0];
                let e = &splices[0];
                prev.side == e.side && (prev.end == e.start || prev.end == e.end)
            });
        let stats = self.stats;
        splices.reverse();
        self.exchange(&mut entry, &mut splices, None);
        let review = self.refresh_review(&delta, &splices, None);
        if let Some((start, ids)) = &mut self.group {
            delta.record_ids(&self.doc, ids);
            if *start != self.step {
                let first = &mut self.journal.back_mut().unwrap().changes[0];
                first.splices.extend(splices);
                return self.finish(self.step, delta, review, vec![], vec![]);
            }
        }
        let change = |entry, splices| Change {
            entry,
            stats,
            splices,
            delta: delta.clone(),
        };
        if !join {
            return self.record(vec![change(entry, splices)], typing, delta, review);
        }
        let changes = &mut self.journal.back_mut().unwrap().changes;
        let last = changes.last_mut().unwrap();
        if !last.extend_typing(&entry, &delta, &splices[0]) {
            changes.push(change(entry, splices));
        }
        self.finish(self.step, delta, review, vec![], vec![])
    }

    /// Reserve a transaction for client metadata without touching the manuscript.
    pub fn mark_step(&mut self) -> Step {
        let delta = EditDelta {
            unit_count: self.stats.total,
            ..Default::default()
        };
        let review = self.unchanged_review();
        let mut changes = vec![];
        if let Some((start, _)) = &self.group {
            if *start != self.step {
                return self.finish(self.step, delta, review, vec![], vec![]);
            }
            // Reserve the group's receipt before a legacy void write such
            // as mark(). Subsequent edits use the normal group snapshot.
            changes.push(Change {
                entry: UndoEntry::Snapshot(Box::new(self.doc.clone()), OnceLock::new()),
                stats: self.stats,
                splices: vec![],
                delta: delta.clone(),
            });
        }
        self.record(changes, false, delta, review)
    }

    fn unchanged_review(&self) -> Option<ReviewDelta> {
        self.review.as_ref().map(|t| ReviewDelta {
            window_count: t.count(),
            ..Default::default()
        })
    }

    fn record(
        &mut self,
        changes: Vec<Change>,
        typing: bool,
        delta: EditDelta,
        review: Option<ReviewDelta>,
    ) -> Step {
        self.journal.push_back(Transaction {
            before: self.step,
            after: self.next,
            changes,
            typing,
        });
        self.step = self.next;
        self.next += 1;
        let evicted =
            (self.journal.len() > HISTORY).then(|| self.journal.pop_front().unwrap().after);
        let truncated = self.redo.drain(..).rev().map(|r| r.after).collect();
        let mut step = self.finish(self.step, delta, review, vec![], vec![]);
        step.evicted_tx_ids.extend(evicted);
        step.truncated_tx_ids = truncated;
        step
    }

    fn finish(
        &self,
        tx_id: u64,
        delta: EditDelta,
        review: Option<ReviewDelta>,
        splices: Vec<Splice>,
        utf16_splices: Vec<Utf16Splice>,
    ) -> Step {
        Step {
            step_id: self.step,
            tx_id,
            evicted_tx_ids: vec![],
            truncated_tx_ids: vec![],
            can_undo: !self.journal.is_empty(),
            can_redo: !self.redo.is_empty(),
            stats: self.stats,
            info: self.info().clone(),
            delta,
            review,
            splices,
            utf16_splices,
        }
    }

    pub fn undo(&mut self) -> Result<Step> {
        self.undo_to(self.journal.back().ok_or("nothing to undo")?.before)
    }
    pub fn redo(&mut self) -> Result<Step> {
        self.redo_to(self.redo.back().ok_or("nothing to redo")?.after)
    }
    pub fn undo_to(&mut self, id: u64) -> Result<Step> {
        self.seek(id, false)
    }
    pub fn redo_to(&mut self, id: u64) -> Result<Step> {
        self.seek(id, true)
    }

    fn seek(&mut self, id: u64, forward: bool) -> Result<Step> {
        if self.group.is_some() {
            return Err("group still open".into());
        }
        let stack = if forward { &self.redo } else { &self.journal };
        let dest = |r: &Transaction| if forward { r.after } else { r.before };
        let mut path = stack.iter().rev();
        let (mut structural, mut reindex) = (false, false);
        let mut at = self.step;
        while at != id {
            let r = path.next().ok_or(if forward {
                "unknown redo step"
            } else {
                "unknown undo step"
            })?;
            for c in &r.changes {
                structural |= c.delta.structural_change;
                reindex |= c.delta.removed_range.is_some() || c.delta.inserted_count != 0;
            }
            at = dest(r);
        }
        let before = reindex.then(|| self.doc.units.clone());
        let before_bodies = [self.doc.source.clone(), self.doc.target.clone()];
        let mut touched = HashSet::new();
        let mut changed = vec![];
        let mut splices: Vec<Splice> = vec![];
        let mut review = self.unchanged_review();
        let mut tx_id = self.step;
        while self.step != id {
            let mut r = if forward {
                self.redo.pop_back().unwrap()
            } else {
                self.journal.pop_back().unwrap()
            };
            tx_id = r.after;
            r.changes.reverse();
            let start = splices.len();
            for c in &mut r.changes {
                if reindex && !forward {
                    c.delta.record_ids(&self.doc, &mut touched)
                }
                // Editors expect a single deletion when undoing a continuous
                // insertion, even if the first character created a unit.
                if r.typing && !forward && splices.len() > start
                    && let Some(prev) = splices.last_mut()
                    && let [e] = c.splices.as_slice()
                    && prev.text.is_empty() && e.text.is_empty() && e.end == prev.start
                {
                    prev.start = e.start;
                } else {
                    splices.extend(c.splices.iter().rev().cloned());
                }
                let stats = self.stats;
                self.exchange(&mut c.entry, &mut c.splices, Some(c.stats));
                c.stats = stats;
                if reindex && forward {
                    c.delta.record_ids(&self.doc, &mut touched)
                }
                review = self.refresh_review(&c.delta, &c.splices, review);
                changed.extend_from_slice(&c.delta.changed_units);
            }
            if forward {
                self.step = r.after;
                self.journal.push_back(r)
            } else {
                self.step = r.before;
                self.redo.push_back(r)
            }
        }
        let delta = if let Some(before) = before {
            edit::structural_delta(&before, &self.doc.units, &touched)
        } else {
            changed.sort_unstable();
            changed.dedup();
            EditDelta {
                unit_count: self.stats.total,
                structural_change: structural,
                changed_units: changed,
                ..Default::default()
            }
        };
        let utf16_splices = compute_utf16_splices(before_bodies, &splices);
        Ok(self.finish(tx_id, delta, review, splices, utf16_splices))
    }
}

impl EditDelta {
    fn record_ids(&self, doc: &Document, ids: &mut HashSet<Arc<str>>) {
        for &i in &self.changed_units {
            ids.insert(doc.units[i].record.id.clone());
        }
    }
}

impl Splice {
    fn apply(&self, body: &mut Rope) {
        if self.start != self.end {
            body.remove(self.start..self.end)
        }
        if !self.text.is_empty() {
            body.insert(self.start, &self.text)
        }
    }
}
#[derive(Serialize)]
#[serde(untagged)]
pub enum Focus {
    Loose {
        #[serde(serialize_with = "span_list")]
        loose: Span,
    },
    Unit {
        index: usize,
        anchor: Option<usize>,
        row: MemoryRow,
        #[serde(serialize_with = "span_list")]
        prev: Option<Span>,
        #[serde(serialize_with = "span_list")]
        next: Option<Span>,
    },
}

#[derive(Serialize)]
pub struct UnitPosition {
    pub index: usize,
    pub count: usize,
    pub source_start: usize,
    pub source_end: usize,
    pub target_start: Option<usize>,
    pub target_end: Option<usize>,
}

impl ManuscriptSession {
    fn count_on(&self, side: Side) -> usize {
        match side {
            Source => self.stats.total,
            Target => self.stats.linked,
        }
    }

    fn rank_at(&self, side: Side, at: usize) -> usize {
        let d = &self.doc;
        let i = d.partition(side, |r| r[0] <= at).saturating_sub(1);
        if i > 0 && core(d.body(side), d.at(d.index(side, i)).range(side).unwrap()).unwrap()[0] > at
        {
            i - 1
        } else {
            i
        }
    }

    pub fn step_unit(&self, side: Side, at: usize, delta: isize) -> Option<UnitPosition> {
        let count = self.count_on(side);
        let index = self.rank_at(side, at).checked_add_signed(delta)?;
        if index >= count {
            return None;
        }
        let u = self.doc.at(self.doc.index(side, index));
        let [source_start, source_end] = core(&self.doc.source, u.s)?;
        let t = u.t.and_then(|r| core(&self.doc.target, r));
        Some(UnitPosition {
            index,
            count,
            source_start,
            source_end,
            target_start: t.map(|r| r[0]),
            target_end: t.map(|r| r[1]),
        })
    }

    pub fn reading(&self, side: Side, at: usize) -> Option<[Span; 2]> {
        if self.stats.trusted == 0 {
            return None;
        }
        let d = &self.doc;
        let i = d.partition(side, |r| r[0] <= at);
        let n = self.count_on(side);
        let trusted = |&j: &usize| d.units[d.index(side, j)].trust();
        let u = (0..i)
            .rev()
            .find(trusted)
            .into_iter()
            .chain((i..n).find(trusted))
            .map(|j| d.at(d.index(side, j)))
            .min_by_key(|u| {
                let [a, b] = u.range(side).unwrap();
                (at.abs_diff(at.clamp(a, b)), a != at, a > at)
            })?;
        let s = core(&d.source, u.s)?;
        let t = core(&d.target, u.t?)?;
        Some(if side == Source { [s, t] } else { [t, s] })
    }

    pub fn focus(&self, side: Option<Side>, at: usize) -> Option<Focus> {
        let d = &self.doc;
        let index = match side {
            None => at.min(self.stats.total.checked_sub(1)?),
            Some(Source) => self.rank_at(Source, at),
            Some(Target) if d.target.len_chars() == 0 => 0,
            Some(Target) => {
                let pos = d.partition(Target, |r| r[1] < at);
                let mut free = whole(&d.target);
                if pos > 0 {
                    free[0] = d.at(d.index(Target, pos - 1)).t?[1]
                }
                let mut found = None;
                for &i in &d.target_index().order[pos..] {
                    let u = d.at(i);
                    let t = core(&d.target, u.t?)?;
                    if t[0] > at {
                        free[1] = t[0];
                        break;
                    }
                    if t[1] < at {
                        free[0] = t[1]
                    } else {
                        found = Some((i, t));
                        if at < t[1] {
                            break;
                        }
                    }
                }
                let Some((i, t)) = found else {
                    let loose = core(&d.target, free)?;
                    return (loose[0] <= at && at <= loose[1]).then_some(Focus::Loose { loose });
                };
                if !d.units[i].trust() {
                    return Some(Focus::Loose { loose: t });
                }
                i
            }
        };
        let source = |i| {
            (i < self.stats.total)
                .then(|| d.at(i))
                .and_then(|u| core(&d.source, u.s))
        };
        if index >= self.stats.total {
            return None;
        }
        let u = d.at(index);
        let anchor = u.t.is_none().then(|| {
            (0..index)
                .rev()
                .find_map(|i| core(&d.target, d.at(i).t?))
                .map_or(0, |r| r[1])
        });
        Some(Focus::Unit {
            index,
            anchor,
            row: d.memory_row(&u, &mut None),
            prev: index.checked_sub(1).and_then(source),
            next: source(index + 1),
        })
    }
}
