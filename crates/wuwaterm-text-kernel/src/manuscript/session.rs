//! One ordered manuscript, with a bounded timeline of user actions.
use super::*;
use std::{collections::VecDeque, mem::swap, ops::Range};
mod operations;
mod windows;
use windows::{ReviewTable, ReviewUpdates};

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

pub(super) fn compute_utf16_splices(mut bodies: [Rope; 2], splices: &[Splice]) -> Vec<Utf16Splice> {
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
    Patch {
        gap: usize,
        range: Range<usize>,
        units: Vec<Unit>,
        reindex: bool,
        orphans: Arc<Vec<Span>>,
        detached: Arc<Vec<Detached>>,
        inferred: bool,
        tickets: Arc<Vec<Ticket>>,
        cut: Option<Arc<Cut>>,
        insertion: Option<edit::Insertion>,
    },
    Snapshot(Box<Document>, OnceLock<plan::Summary>),
}

#[derive(Clone)]
struct Transaction {
    before: u64,
    after: u64,
    before_state_rev: u64,
    after_state_rev: u64,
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

// Keep the original rows of disjoint edits in current coordinates. Holding
// an Arc to the entire directory would force a copy on the next gap move.
#[derive(Default)]
struct Replacements(Vec<(Range<usize>, Vec<Unit>)>);

impl Replacements {
    fn capture(&mut self, doc: &Document, entry: &UndoEntry) {
        let (range, len) = match entry {
            UndoEntry::Patch { range, units, .. } => (range.clone(), units.len()),
            UndoEntry::Snapshot(next, _) => (0..doc.units.len(), next.units.len()),
        };
        let shift = len as isize - range.len() as isize;
        let first = self.0.partition_point(|(r, _)| r.end < range.start);
        let last = self.0.partition_point(|(r, _)| r.start <= range.end);
        let mut span = range;
        let mut original = vec![];
        if first < last {
            span.start = span.start.min(self.0[first].0.start);
            span.end = span.end.max(self.0[last - 1].0.end);
        }
        let mut at = span.start;
        for (r, old) in self.0.drain(first..last) {
            original.extend_from_slice(&doc.units[at..r.start]);
            original.extend(old);
            at = r.end;
        }
        original.extend_from_slice(&doc.units[at..span.end]);
        span.end = span.end.checked_add_signed(shift).unwrap();
        if shift != 0 {
            for (r, _) in &mut self.0[first..] {
                r.start = r.start.checked_add_signed(shift).unwrap();
                r.end = r.end.checked_add_signed(shift).unwrap();
            }
        }
        self.0.insert(first, (span, original));
    }

    fn delta(&self, doc: &Document, ids: &HashSet<Arc<str>>) -> EditDelta {
        edit::structural_runs(
            self.0.iter().map(|(r, u)| (r.clone(), u.as_slice())),
            &doc.units,
            ids,
        )
    }
}

impl Change {
    // The end of the inverse splice is the current caret. Keep an exact
    // replacement there, even when the old and new letters are identical.
    fn extend_typing(&mut self, entry: &UndoEntry, delta: &EditDelta, edit: &Splice) -> bool {
        if self.delta.structural_change || &self.delta != delta {
            return false;
        }
        match (&self.entry, entry) {
            (UndoEntry::Patch { gap: a, .. }, UndoEntry::Patch { gap: b, .. }) if a == b => {}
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
    summary: OnceLock<plan::Summary>,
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
    state_rev: u64,
    next_state_rev: u64,
    saved_state_rev: Option<u64>,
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
            state_rev: 0,
            next_state_rev: 1,
            saved_state_rev: None,
        };
        session.info();
        session
    }

    #[cfg(test)]
    pub(super) fn materialized_doc(&self) -> Document {
        self.doc.materialized()
    }
    #[cfg(test)]
    pub(super) fn last_transaction_snapshot_count(&self) -> usize {
        self.journal.back().map_or(0, |tx| {
            tx.changes
                .iter()
                .filter(|c| matches!(c.entry, UndoEntry::Snapshot(..)))
                .count()
        })
    }
    #[cfg(test)]
    pub(super) fn last_transaction_change_count(&self) -> usize {
        self.journal.back().map_or(0, |tx| tx.changes.len())
    }

    fn advance_state_rev(&mut self) {
        self.state_rev = self.next_state_rev;
        self.next_state_rev += 1;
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
    pub fn state_rev(&self) -> u64 {
        self.state_rev
    }
    pub fn mark_saved(&mut self) {
        self.saved_state_rev = Some(self.state_rev);
        if let Some(last) = self.journal.back_mut() {
            last.typing = false;
        }
    }
    pub fn clear_saved(&mut self) {
        self.saved_state_rev = None;
    }
    pub fn is_dirty(&self) -> bool {
        self.saved_state_rev != Some(self.state_rev)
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
        if self.step != start
            && let Some(last) = self.journal.back_mut().and_then(|tx| tx.changes.last_mut())
            && let UndoEntry::Snapshot(before, _) = &last.entry
        {
            last.delta = edit::structural_delta(&before.units, &self.doc.units, &ids);
        }
        Ok(())
    }

    // Multiple target ranks can share a patch only when their source
    // indices are contiguous and in the same order.
    fn local(&self, e: &Edit) -> Option<(UndoEntry, EditDelta)> {
        if e.transfer.is_some()
            || e.inferred
            || e.start > e.end
            || e.end > self.doc.body(e.side).len_chars()
            || e.pasted && e.start == 0 && e.end == self.doc.body(e.side).len_chars()
            || e.side == Target
                && e.start < e.end
                && (self.stats.doubt != 0 || self.doc.inferred)
                && count(&e.text) == 0
                && self.stats.target_non_ws_chars
                    == self
                        .doc
                        .target
                        .slice(e.start..e.end)
                        .chars()
                        .filter(|&c| !space(c))
                        .count()
        {
            return None;
        }
        let start = self.doc.partition(e.side, |r| r[1] < e.start);
        let end = self.doc.partition(e.side, |r| r[0] <= e.end);
        if e.side == Target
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
        let (changed, structural) =
            doc.local_edit(e, self.stats.linked != 0, self.stats.pending)?;
        let indices: Vec<_> = changed
            .iter()
            .map(|&i| self.doc.index(e.side, start + i))
            .collect();
        let (range, units, gap) = match indices.as_slice() {
            _ if e.side == Source && (structural || indices.len() > 1) => {
                (start..end, Arc::unwrap_or_clone(doc.units), end)
            }
            _ if e.side == Target && (structural || indices.len() > 1) && start < end => {
                let index = self.doc.target_index();
                let first = index.order[start];
                if !index.ranks.is_empty() || index.order[end - 1] - first != end - start - 1 {
                    return None;
                }
                (
                    first..first + end - start,
                    Arc::unwrap_or_clone(doc.units),
                    end,
                )
            }
            [] => (
                0..0,
                vec![],
                self.doc.partition(e.side, |r| r[1] <= e.start),
            ),
            &[i] => (
                i..i + 1,
                vec![doc.units[changed[0]].clone()],
                start + changed[0] + 1,
            ),
            _ => return None,
        };
        let old = &self.doc.units[range.clone()];
        let reindex = old.len() != units.len()
            || old
                .iter()
                .zip(&units)
                .any(|(a, b)| a.t.is_some() != b.t.is_some());
        let delta = if structural {
            let ids = indices
                .iter()
                .map(|&i| self.doc.units[i].record.id.clone())
                .collect();
            let mut delta = edit::structural_delta(old, &units, &ids);
            delta.offset(range.start, self.stats.total - old.len());
            delta
        } else {
            EditDelta {
                unit_count: self.stats.total,
                changed_units: indices,
                ..Default::default()
            }
        };
        Some((
            UndoEntry::Patch {
                gap,
                range,
                units,
                reindex,
                orphans: doc.orphans,
                detached: doc.detached,
                inferred: doc.inferred,
                tickets: doc.tickets,
                cut: doc.cut,
                insertion: doc.insertion,
            },
            delta,
        ))
    }

    // Applying a transaction turns it into its own inverse. Snapshots restore
    // both ropes directly. Only a batch needs intermediate text for splices.
    // Returns whether persisted v3 state changed (computed on forward edits,
    // when `restore` is `None`).
    fn exchange(
        &mut self,
        entry: &mut UndoEntry,
        splices: &mut [Splice],
        restore: Option<UnitStats>,
    ) -> bool {
        let check_persisted = restore.is_none();
        let mut persisted_changed = false;
        let mut any_splice_diff = false;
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
            let splice_diff = removed != e.text;
            any_splice_diff |= splice_diff;
            let n = e.text.chars().count();
            if let UndoEntry::Patch {
                gap,
                range,
                units,
                reindex,
                orphans,
                detached,
                inferred,
                tickets,
                cut,
                insertion,
            } = entry
            {
                let doc = &mut self.doc;
                if check_persisted && !persisted_changed {
                    persisted_changed = splice_diff
                        || *inferred != doc.inferred
                        || (!Arc::ptr_eq(orphans, &doc.orphans) && **orphans != *doc.orphans)
                        || range.len() != units.len()
                        || *reindex;
                }
                swap(tickets, &mut doc.tickets);
                swap(cut, &mut doc.cut);
                swap(insertion, &mut doc.insertion);
                swap(orphans, &mut doc.orphans);
                swap(detached, &mut doc.detached);
                swap(inferred, &mut doc.inferred);
                doc.move_gap(e.side, *gap);
                if *reindex && e.side == Target {
                    // Ordered target edits can drop and restore links without
                    // rebuilding the permutation from raw, gap-relative spans.
                    doc.target_index();
                    let index = doc.target_index.get_mut().unwrap();
                    if Arc::get_mut(index).is_none() {
                        *index = Arc::new(TargetIndex {
                            order: index.order.clone(),
                            ranks: vec![],
                            source_order: vec![],
                            crossed: vec![],
                        });
                    }
                    let order = &mut Arc::get_mut(index).unwrap().order;
                    let first = *gap
                        - doc.units[range.clone()]
                            .iter()
                            .filter(|u| u.t.is_some())
                            .count();
                    let links = range
                        .clone()
                        .zip(units.iter())
                        .filter_map(|(i, u)| u.t.map(|_| i));
                    order.splice(first..*gap, links);
                    *gap = first + units.iter().filter(|u| u.t.is_some()).count();
                    self.summary.take();
                } else if *reindex {
                    // A changed source directory may renumber target ranks.
                    if doc.gaps[Target as usize].1 != 0 {
                        doc.move_gap(Target, self.stats.linked);
                    }
                    doc.gaps[Target as usize] = (0, 0);
                    if self.stats.linked != 0 || units.iter().any(|u| u.t.is_some()) {
                        doc.invalidate_caches();
                    }
                    self.summary.take();
                }
                let shift = units.len() as isize - range.len() as isize;
                *gap = gap.checked_add_signed(shift).unwrap();
                let boundary = &mut doc.gaps[e.side as usize];
                boundary.0 = *gap;
                boundary.1 += n as isize - (e.end - e.start) as isize;
                if !range.is_empty() || !units.is_empty() {
                    let rows = Arc::make_mut(&mut doc.units);
                    // The other rope's gap can move between undo and redo.
                    // Preserve its current raw representation.
                    if !*reindex || e.side == Target {
                        for (new, old) in units.iter_mut().zip(&rows[range.clone()]) {
                            match e.side {
                                Source => new.t = old.t,
                                Target => new.s = old.s,
                            }
                        }
                    }
                    if check_persisted && !persisted_changed {
                        persisted_changed = rows[range.clone()]
                            .iter()
                            .zip(units.iter())
                            .any(|(old, new)| !state::unit_persisted_eq(old, new));
                    }
                    if !*reindex
                        && rows[range.clone()]
                            .iter()
                            .zip(units.iter())
                            .any(|(old, new)| {
                                old.t.is_none() && old.record.origin != new.record.origin
                            })
                    {
                        self.summary.take();
                    }
                    for u in &rows[range.clone()] {
                        self.stats.adjust(u, false);
                    }
                    for u in units.iter() {
                        self.stats.adjust(u, true);
                    }
                    let end = range.start + units.len();
                    *units = rows.splice(range.clone(), std::mem::take(units)).collect();
                    range.end = end;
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
                if let Some(summary) = self.summary.get_mut() {
                    for i in range.clone() {
                        let include = doc.summary_candidate(&doc.at(i));
                        match summary.candidates.binary_search(&i) {
                            Ok(j) if !include => {
                                summary.candidates.remove(j);
                            }
                            Err(j) if include => summary.candidates.insert(j, i),
                            _ => {}
                        }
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
            if check_persisted {
                persisted_changed = (splices.len() == 1 && any_splice_diff)
                    || !self.doc.persisted_eq(other.as_ref(), !any_splice_diff);
            }
            swap(&mut self.doc, other);
            swap(&mut self.summary, summary);
            self.stats = restore.unwrap_or_else(|| self.doc.unit_stats());
        }
        persisted_changed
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
        if edits.len() > 1
            && self.group.is_none()
            && edits
                .iter()
                .all(|e| !e.pasted && !e.inferred && e.transfer.is_none())
        {
            // Validate sequential editor coordinates before allocating IDs or
            // mutating the journal. Clearing loose target text is a decision
            // about the final batch, never an intermediate deletion.
            let mut lengths = [self.stats.source_chars, self.stats.target_chars];
            let mut target = self.doc.target.clone();
            let mut removed = false;
            for e in &edits {
                let len = &mut lengths[e.side as usize];
                if e.start > e.end || e.end > *len {
                    return Err(INVALID.into());
                }
                *len = *len - (e.end - e.start) + e.text.chars().count();
                if e.side == Target {
                    removed |= e.start < e.end;
                    target.remove(e.start..e.end);
                    target.insert(e.start, &e.text);
                }
            }
            if !removed || ink(&target, whole(&target)) {
                return self.patch_batch(edits);
            }
        }
        let typing =
            self.group.is_none() && matches!(edits.as_slice(), [e] if e.is_keystroke(&self.doc));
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

    fn patch_batch(&mut self, edits: Vec<Edit>) -> Result<Step> {
        let before_state_rev = self.state_rev;
        let mut persisted_changed = false;
        let mut changes = Vec::with_capacity(edits.len());
        let mut before = Replacements::default();
        let mut touched = HashSet::new();
        let mut delta = EditDelta::default();
        let mut review = ReviewUpdates::default();
        let mut remaining = edits.into_iter();
        while let Some(e) = remaining.next() {
            let (mut entry, local, mut splices) = if let Some((entry, local)) = self.local(&e) {
                (
                    entry,
                    local,
                    vec![Splice {
                        side: e.side,
                        start: e.start,
                        end: e.end,
                        text: e.text,
                    }],
                )
            } else {
                // Global ownership checks must see all remaining splices,
                // including any paste that follows a cut.
                let tail: Vec<_> = std::iter::once(e).chain(remaining.by_ref()).collect();
                let splices = tail
                    .iter()
                    .rev()
                    .map(|e| Splice {
                        side: e.side,
                        start: e.start,
                        end: e.end,
                        text: e.text.clone(),
                    })
                    .collect();
                let mut doc = self.doc.materialized();
                let local = doc.edits(tail, &self.doc.units)?;
                (
                    UndoEntry::Snapshot(Box::new(doc), OnceLock::new()),
                    local,
                    splices,
                )
            };
            let stats = self.stats;
            before.capture(&self.doc, &entry);
            persisted_changed |= self.exchange(&mut entry, &mut splices, None);
            local.record_ids(&self.doc, &mut touched);
            delta.structural_change |= local.structural_change;
            delta.changed_units.extend_from_slice(&local.changed_units);
            review.push(self, &local, &splices);
            changes.push(Change {
                entry,
                stats,
                splices,
                delta: local,
            });
        }
        if persisted_changed {
            self.advance_state_rev();
        }
        if delta.structural_change {
            delta = before.delta(&self.doc, &touched);
        } else {
            delta.unit_count = self.stats.total;
            delta.changed_units.sort_unstable();
            delta.changed_units.dedup();
        }
        let review = review.finish(self);
        Ok(self.record(before_state_rev, changes, false, delta, review))
    }

    fn commit(
        &mut self,
        mut entry: UndoEntry,
        mut splices: Vec<Splice>,
        delta: EditDelta,
        typing: bool,
        coalesce: bool,
    ) -> Step {
        let before_state_rev = self.state_rev;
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
        let persisted_changed = self.exchange(&mut entry, &mut splices, None);
        if persisted_changed {
            self.advance_state_rev();
        }
        let mut review = ReviewUpdates::default();
        review.push(self, &delta, &splices);
        let review = review.finish(self);
        if let Some((start, ids)) = &mut self.group {
            if *start != self.step {
                let tx = self.journal.back_mut().unwrap();
                tx.after_state_rev = self.state_rev;
                if let Some(last) = tx.changes.last_mut()
                    && matches!(last.entry, UndoEntry::Snapshot(..))
                {
                    delta.record_ids(&self.doc, ids);
                    last.splices.extend(splices);
                } else {
                    if matches!(entry, UndoEntry::Snapshot(..)) {
                        ids.clear();
                        delta.record_ids(&self.doc, ids);
                    }
                    tx.changes.push(Change {
                        entry,
                        stats,
                        splices,
                        delta: delta.clone(),
                    });
                }
                return self.finish(self.step, delta, review, vec![], vec![]);
            }
            if matches!(entry, UndoEntry::Snapshot(..)) {
                delta.record_ids(&self.doc, ids);
            }
        }
        let change = |entry, splices| Change {
            entry,
            stats,
            splices,
            delta: delta.clone(),
        };
        if !join {
            return self.record(
                before_state_rev,
                vec![change(entry, splices)],
                typing,
                delta,
                review,
            );
        }
        let tx = self.journal.back_mut().unwrap();
        tx.after_state_rev = self.state_rev;
        let changes = &mut tx.changes;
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
        let review = ReviewUpdates::default().finish(self);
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
        self.record(self.state_rev, changes, false, delta, review)
    }

    fn record(
        &mut self,
        before_state_rev: u64,
        changes: Vec<Change>,
        typing: bool,
        delta: EditDelta,
        review: Option<ReviewDelta>,
    ) -> Step {
        self.journal.push_back(Transaction {
            before: self.step,
            after: self.next,
            before_state_rev,
            after_state_rev: self.state_rev,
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
        let mut before = Replacements::default();
        let before_bodies = [self.doc.source.clone(), self.doc.target.clone()];
        let mut touched = HashSet::new();
        let mut changed = vec![];
        let mut splices: Vec<Splice> = vec![];
        let mut review = ReviewUpdates::default();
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
                if reindex {
                    before.capture(&self.doc, &c.entry);
                }
                if reindex && !forward {
                    c.delta.record_ids(&self.doc, &mut touched)
                }
                // Editors expect a single deletion when undoing a continuous
                // insertion, even if the first character created a unit.
                if r.typing
                    && !forward
                    && splices.len() > start
                    && let Some(prev) = splices.last_mut()
                    && let [e] = c.splices.as_slice()
                    && prev.text.is_empty()
                    && e.text.is_empty()
                    && e.end == prev.start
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
                review.push(self, &c.delta, &c.splices);
                changed.extend_from_slice(&c.delta.changed_units);
            }
            if forward {
                self.step = r.after;
                self.state_rev = r.after_state_rev;
                self.journal.push_back(r)
            } else {
                self.step = r.before;
                self.state_rev = r.before_state_rev;
                self.redo.push_back(r)
            }
        }
        let delta = if reindex {
            before.delta(&self.doc, &touched)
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
        let review = review.finish(self);
        let utf16_splices = compute_utf16_splices(before_bodies, &splices);
        Ok(self.finish(tx_id, delta, review, splices, utf16_splices))
    }
}

impl EditDelta {
    fn offset(&mut self, start: usize, outside: usize) {
        self.unit_count += outside;
        for i in &mut self.changed_units {
            *i += start;
        }
        if let Some(span) = &mut self.removed_range {
            *span = span.map(|i| i + start);
        }
    }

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
        let (anchor, fillable) = if u.t.is_none() {
            let linked = d.linked_source_order();
            let pos = linked.partition_point(|&i| i < index);
            let prev_linked = pos.checked_sub(1).map(|p| linked[p]);
            let next_linked = linked.get(pos).copied();
            let anchor = prev_linked
                .and_then(|i| core(&d.target, d.at(i).t?))
                .map_or(0, |r| r[1]);
            (
                Some(anchor),
                d.unit_fillable(index, prev_linked, next_linked),
            )
        } else {
            (None, false)
        };
        Some(Focus::Unit {
            index,
            anchor,
            row: d.memory_row_with(&u, fillable),
            prev: index.checked_sub(1).and_then(source),
            next: source(index + 1),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn assert_info_matches_fresh(s: &ManuscriptSession) {
        let actual = json!(s.info());
        let fresh = ManuscriptSession::from_document(s.doc.materialized());
        let expected = json!(fresh.info());
        let reference = json!(s.doc.info_for(
            s.stats.segmented,
            s.stats.linked != 0,
            s.doc.progress(),
        ));
        assert_eq!(actual, expected);
        assert_eq!(actual, reference);
    }

    #[test]
    fn half_translated_info_updates_incrementally_without_full_work_scan() {
        let long_orig = "A".repeat(36);
        let source =
            format!("{long_orig}\n\n第二段原文\n\n跳过段\n\n疑点段\n\n未译段一\n\n未译段二");
        // Unit offsets in `source`:
        // 0: 0..36 (Machine, Original delivery check)
        // 1: 38..43 (Hand)
        // 2: 45..48 (Omitted)
        // 3: 50..53 (Doubt)
        // 4: 55..59 (Pending)
        // 5: 61..65 (Pending)
        let target = format!("{long_orig}\n\nSecond line\n\nLoose target text");
        let mut s = ManuscriptSession::open_json(
            &json!({
                "op": "open",
                "key": "1".repeat(32),
                "source": source,
                "target": target,
                "units": [
                    {"start": 0, "end": 36, "left": 0, "right": 36, "drafted": true},
                    {"start": 38, "end": 43, "left": 38, "right": 49, "human": true}
                ]
            })
            .to_string(),
        )
        .unwrap();
        s.request_json(
            &json!({
                "op": "align",
                "action": "omit",
                "pairs": [{"source": {"start": 45, "end": 48}, "target": null}]
            })
            .to_string(),
        )
        .unwrap();
        s.request_json(
            &json!({
                "op": "align",
                "action": "release",
                "pairs": [{"source": {"start": 50, "end": 53}, "target": null}]
            })
            .to_string(),
        )
        .unwrap();

        // Warm summary and verify initial state: resumable is false (loose target blocks Pending)
        // and delivery_check surfaces unit 0.
        assert!(s.stats.unlinked > 0 && s.stats.unlinked < s.stats.total);
        assert!(!s.info().resumable);
        assert!(s.info().pending);
        assert_eq!(s.info().delivery.unchanged.as_ref().unwrap().index, 0);
        assert_info_matches_fresh(&s);

        let check_no_scan = |s: &ManuscriptSession| {
            assert_eq!(plan::FULL_WORK_SCANS.with(|n| n.get()), 0);
            assert_eq!(plan::SUMMARY_BUILDS.with(|n| n.get()), 0);
            let _ = s.info();
            assert_eq!(plan::FULL_WORK_SCANS.with(|n| n.get()), 0);
            assert_eq!(plan::SUMMARY_BUILDS.with(|n| n.get()), 0);
            assert_info_matches_fresh(s);
            plan::FULL_WORK_SCANS.with(|n| n.set(0));
            plan::SUMMARY_BUILDS.with(|n| n.set(0));
        };

        plan::FULL_WORK_SCANS.with(|n| n.set(0));
        plan::SUMMARY_BUILDS.with(|n| n.set(0));

        // 1. Edit Hand target (stays non-stale)
        let t1 = s.doc.at(1).t.unwrap()[0] + 2;
        s.edit(Edit::text(Target, t1, t1, "!".into()), false)
            .unwrap();
        check_no_scan(&s);

        // 2. Edit Hand source (becomes stale -> Review("rewrite"))
        let s1 = s.doc.at(1).s[0] + 1;
        s.edit(Edit::text(Source, s1, s1, "改".into()), false)
            .unwrap();
        check_no_scan(&s);

        // 3. Edit Machine source (becomes stale -> Work::Replace -> resumable = true, no delivery check)
        let s0 = s.doc.at(0).s[0] + 2;
        s.edit(Edit::text(Source, s0, s0, "B".into()), false)
            .unwrap();
        assert!(s.info().resumable);
        assert!(s.info().delivery.unchanged.is_none());
        check_no_scan(&s);

        // 4. Edit Pending source (unlinked unit)
        let s4 = s.doc.at(4).s[0] + 1;
        s.edit(Edit::text(Source, s4, s4, "增".into()), false)
            .unwrap();
        check_no_scan(&s);

        // 5. Edit Doubt source (unlinked unit)
        let s3 = s.doc.at(3).s[0] + 1;
        s.edit(Edit::text(Source, s3, s3, "疑".into()), false)
            .unwrap();
        check_no_scan(&s);

        // 6. Undo all 5 edits and redo all 5 edits with zero full scans.
        for _ in 0..5 {
            s.undo().unwrap();
            check_no_scan(&s);
        }
        assert!(!s.info().resumable);
        assert_eq!(s.info().delivery.unchanged.as_ref().unwrap().index, 0);
        for _ in 0..5 {
            s.redo().unwrap();
            check_no_scan(&s);
        }

        // 7. Also test deleting the loose target text (empty range patch) so Pending flips to Insert!
        s.undo().unwrap(); // undo doubt edit
        s.undo().unwrap(); // undo pending edit
        s.undo().unwrap(); // undo machine edit (now resumable == false)
        let loose_start = s.doc.at(1).t.unwrap()[1];
        let loose_end = s.text_len(Target);
        plan::FULL_WORK_SCANS.with(|n| n.set(0));
        plan::SUMMARY_BUILDS.with(|n| n.set(0));
        assert!(!s.info().resumable);
        s.edit(
            Edit::text(Target, loose_start, loose_end, String::new()),
            false,
        )
        .unwrap();
        assert!(s.info().resumable);
        check_no_scan(&s);
        s.undo().unwrap();
        assert!(!s.info().resumable);
        check_no_scan(&s);
    }

    #[test]
    fn focus_matches_plan_and_anchor_without_full_work_scan() {
        let verify_all_offsets = |s: &ManuscriptSession| {
            let expected_rows = s.doc.memory();
            let check_focus = |side: Option<Side>, at: usize| {
                plan::FULL_WORK_SCANS.with(|n| n.set(0));
                let actual = s.focus(side, at);
                assert_eq!(
                    plan::FULL_WORK_SCANS.with(|n| n.get()),
                    0,
                    "focus({side:?}, {at}) triggered full work scan"
                );
                if let Some(Focus::Unit {
                    index, anchor, row, ..
                }) = actual
                {
                    let u = s.doc.at(index);
                    let expected_anchor = u.t.is_none().then(|| {
                        (0..index)
                            .rev()
                            .find_map(|i| core(&s.doc.target, s.doc.at(i).t?))
                            .map_or(0, |r| r[1])
                    });
                    assert_eq!(anchor, expected_anchor, "anchor mismatch at {side:?}:{at}");
                    assert_eq!(
                        json!(row),
                        json!(expected_rows[index]),
                        "row mismatch at {side:?}:{at}"
                    );
                }
            };
            for idx in 0..=s.stats.total {
                check_focus(None, idx);
            }
            for at in 0..=s.text_len(Source) {
                check_focus(Some(Source), at);
            }
            for at in 0..=s.text_len(Target) {
                check_focus(Some(Target), at);
            }
        };

        // Case 1: Mixed linked, leading/trailing Pending, Omitted, Ready, Doubt, and loose target.
        let src1 = "首段\n\n二段\n\n三段\n\n四段\n\n五段\n\n六段\n\n七段\n\n八段\n\n九段";
        let tgt1 = "Two\n\nFive\n\nLoose\n\nSeven";
        let mut s1 = ManuscriptSession::reopen(
            &"1".repeat(32),
            src1,
            tgt1,
            Some(vec![
                ([4, 6], Some([0, 3])),
                ([16, 18], Some([5, 9])),
                ([24, 26], Some([18, 23])),
            ]),
            vec![],
        )
        .unwrap();
        s1.request_json(
            &json!({
                "op": "align",
                "action": "omit",
                "pairs": [{"source": {"start": 8, "end": 10}, "target": null}]
            })
            .to_string(),
        )
        .unwrap();
        s1.request_json(
            &json!({
                "op": "align",
                "action": "pending",
                "pairs": [{"source": {"start": 12, "end": 14}, "target": null}]
            })
            .to_string(),
        )
        .unwrap();
        s1.request_json(
            &json!({
                "op": "align",
                "action": "release",
                "pairs": [{"source": {"start": 28, "end": 30}, "target": null}]
            })
            .to_string(),
        )
        .unwrap();
        verify_all_offsets(&s1);

        // Case 2: Crossed links with unlinked units inside and after the crossing.
        let src2 = "甲甲\n\n乙乙\n\n丙丙\n\n丁丁\n\n戊戊\n\n己己";
        let tgt2 = "CCC\n\nAAA\n\nEEE";
        let s2 = ManuscriptSession::reopen(
            &"2".repeat(32),
            src2,
            tgt2,
            Some(vec![
                ([0, 2], Some([5, 8])),
                ([8, 10], Some([0, 3])),
                ([16, 18], Some([10, 13])),
            ]),
            vec![],
        )
        .unwrap();
        assert!(!s2.doc.target_index().ranks.is_empty());
        verify_all_offsets(&s2);

        // Case 3: Empty target boundary with Pending and Omitted units.
        let mut s3 = ManuscriptSession::open(&"3".repeat(32), "一二\n\n三四\n\n五六", "").unwrap();
        s3.request_json(
            &json!({
                "op": "align",
                "action": "omit",
                "pairs": [{"source": {"start": 4, "end": 6}, "target": null}]
            })
            .to_string(),
        )
        .unwrap();
        verify_all_offsets(&s3);
    }
}
