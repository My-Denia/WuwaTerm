use super::*;
use std::borrow::Cow;

#[derive(Clone, Debug, Default, Serialize, PartialEq, Eq)]
pub struct EditDelta {
    pub changed_units: Vec<usize>,
    pub unit_count: usize,
    pub structural_change: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub removed_range: Option<[usize; 2]>,
    pub inserted_count: usize,
}

#[derive(Default)]
pub(super) struct EditChanges {
    // A session projects just the touching units. Abort this speculative
    // splice before any operation that needs the rest of the document.
    local_linked: Option<bool>,
    indices: Vec<usize>,
    ids: HashSet<Arc<str>>,
    structural: bool,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum LinkedWork {
    Done,
    Replace,
    Rewrite,
}

fn linked_work(u: &Unit) -> Option<LinkedWork> {
    u.t?;
    Some(if !u.stale() {
        LinkedWork::Done
    } else if u.record.origin == Machine && !u.protected() {
        LinkedWork::Replace
    } else {
        LinkedWork::Rewrite
    })
}

struct SingleBefore {
    index: usize,
    span: Span,
    origin: Origin,
    linked: bool,
    trusted: bool,
    work: Option<LinkedWork>,
    had_line_break_removed: bool,
}

pub(super) fn structural_delta(
    before: Units,
    after: Units,
    edited: &HashSet<Arc<str>>,
) -> EditDelta {
    let old_len = before.len();
    let new_len = after.len();
    let same_unit = |a: &Unit, b: &Unit| {
        Arc::ptr_eq(&a.record, &b.record)
            && (a.s[1] - a.s[0]) == (b.s[1] - b.s[0])
            && a.t.map(|t| t[1] - t[0]) == b.t.map(|t| t[1] - t[0])
    };
    let mut prefix = 0;
    while prefix < old_len && prefix < new_len && same_unit(&before.at(prefix), &after.at(prefix)) {
        prefix += 1;
    }
    let mut suffix = 0;
    while suffix < (old_len - prefix)
        && suffix < (new_len - prefix)
        && same_unit(
            &before.at(old_len - 1 - suffix),
            &after.at(new_len - 1 - suffix),
        )
    {
        suffix += 1;
    }
    let new_end = new_len - suffix;

    let mut id_prefix = 0;
    while id_prefix < old_len
        && id_prefix < new_len
        && before.at(id_prefix).record.id == after.at(id_prefix).record.id
    {
        id_prefix += 1;
    }
    let mut id_suffix = 0;
    while id_suffix < (old_len - id_prefix)
        && id_suffix < (new_len - id_prefix)
        && before.at(old_len - 1 - id_suffix).record.id
            == after.at(new_len - 1 - id_suffix).record.id
    {
        id_suffix += 1;
    }
    let id_old_end = old_len - id_suffix;
    let id_new_end = new_len - id_suffix;
    let removed_range = (id_prefix < id_old_end).then_some([id_prefix, id_old_end]);
    let inserted_count = id_new_end - id_prefix;
    EditDelta {
        changed_units: (0..new_len)
            .filter(|&i| (prefix..new_end).contains(&i) || edited.contains(&after.at(i).record.id))
            .collect(),
        unit_count: new_len,
        structural_change: true,
        removed_range,
        inserted_count,
    }
}

#[derive(Clone, Debug, Deserialize)]
pub struct Edit {
    pub side: Side,
    pub start: usize,
    pub end: usize,
    pub text: String,
    /// One local clipboard operation. Plain text or a different clipboard
    /// cannot restore an identity, even if every character is identical.
    pub transfer: Option<String>,
    /// A clipboard or file import of the entire side has no common
    /// ancestry with the selected text, even if its ends look identical.
    #[serde(default)]
    pub pasted: bool,
    #[serde(default)]
    pub inferred: bool,
}

/// Map surviving content through a replacement. The two outer endpoints
/// have opposite affinity. An insertion at a boundary belongs to neither
/// neighbour until the editor operation explicitly extends one of them.
pub(super) fn mapped([a, b]: Span, [lo, hi]: Span, n: usize) -> Option<Span> {
    if b <= lo {
        Some([a, b])
    } else if a >= hi {
        Some([a - hi + lo + n, b - hi + lo + n])
    } else if a >= lo && b <= hi {
        None
    } else {
        Some([
            if a < lo { a } else { lo + n },
            if b > hi { b - hi + lo + n } else { lo },
        ])
    }
}

pub(super) fn remap_ticket(mark: Ticket, [a, b]: Span, n: usize) -> impl Iterator<Item = Ticket> {
    let [x, y] = mark.at;
    // Never bridge a replaced character, even one replaced by itself.
    let mut spans = [None, None];
    if x < a {
        spans[0] = Some(Ticket {
            at: [x, y.min(a)],
            ..mark
        })
    }
    if y > b {
        let start = x.max(b);
        spans[1] = Some(Ticket {
            at: [start - b + a + n, y - b + a + n],
            sent: mark.sent + start - x,
            ..mark
        })
    }
    spans.into_iter().flatten()
}

impl Cut {
    fn matches(&self, side: Side, token: Option<&str>, insert: &str) -> bool {
        self.side == side
            && Some(self.transfer.as_str()) == token
            && self.text == insert.trim_matches(space)
    }
}

impl Document {
    // Pending work can be split around an edit. A replacement must keep
    // its entire source *and* destination, even when the letters repeat.
    fn move_request(&mut self, side: Side, r: Span, n: usize) {
        if let [ticket] = self.tickets.as_slice()
            && let Some(over) = ticket.over
        {
            let old = if side == Source { ticket.at } else { over };
            if let Some(moved) = mapped(old, r, n).filter(|_| !overlap(old, r)) {
                let t = &mut Arc::make_mut(&mut self.tickets)[0];
                if side == Source {
                    t.at = moved;
                } else {
                    t.over = Some(moved);
                }
            } else {
                self.tickets = Arc::default();
            }
        } else if side == Source && !self.tickets.is_empty() {
            self.tickets = Arc::new(
                self.tickets
                    .iter()
                    .flat_map(|&t| remap_ticket(t, r, n))
                    .collect(),
            );
        }
    }

    pub(super) fn local_edit(&mut self, edit: &Edit, linked: bool) -> Option<Vec<usize>> {
        let r = [edit.start, edit.end];
        if edit.start < edit.end
            && self.body(edit.side).slice(edit.start..edit.end) == edit.text.as_str()
        {
            self.cut = None;
            self.move_request(edit.side, r, edit.end - edit.start);
            return Some(vec![]);
        }
        let mut changes = EditChanges {
            local_linked: Some(linked),
            ..Default::default()
        };
        self.splice(edit.side, r, &edit.text, Some(&mut changes), None);
        (!changes.structural).then_some(changes.indices)
    }

    pub(super) fn edits(&mut self, edits: Vec<Edit>, before_units: &[Unit]) -> Result<EditDelta> {
        let mut target_removed = false;
        let mut changes = EditChanges::default();
        for Edit {
            side,
            start,
            end,
            mut text,
            transfer,
            pasted,
            inferred,
        } in edits
        {
            target_removed |= side == Target && start < end;
            let mut r = [start, end];
            if start > end || end > self.body(side).len_chars() {
                return Err(INVALID.into());
            }
            if pasted
                && start == 0
                && end == self.body(side).len_chars()
                && !self
                    .cut
                    .as_ref()
                    .is_some_and(|c| c.matches(side, transfer.as_deref(), &text))
            {
                if side == Target {
                    self.replace_target(text, vec![])?;
                } else {
                    self.source = Rope::from_str(&text);
                    self.units = Arc::default();
                    self.cut = None;
                    self.tickets = Arc::default();
                    self.orphans = Arc::default();
                    self.inferred = ink(&self.target, whole(&self.target));
                    self.invalidate_caches();
                    self.fill();
                }
                changes.structural = true;
                continue;
            }
            // An in-place exchange can cross several links. Keep their
            // history, but never let the old request overwrite this action.
            if start < end && self.body(side).slice(start..end) == text.as_str() {
                self.cut = None;
                self.move_request(side, r, end - start);
                continue;
            }
            // A prefix-first diff without an editor selection cannot tell
            // which copy was inserted or deleted. Include a whole earlier
            // candidate, without touching a neighbour just because its last
            // punctuation or newline happened to match.
            if inferred && start > 0 && (text.is_empty() || start == end) {
                let body = self.body(side);
                let equal = if text.is_empty() {
                    body.chars_at(start)
                        .reversed()
                        .zip(body.chars_at(end).reversed())
                        .take_while(|(a, b)| a == b)
                        .count()
                } else {
                    body.chars_at(start)
                        .reversed()
                        .zip(text.chars().rev().cycle())
                        .take_while(|(a, b)| a == b)
                        .count()
                };
                if equal != 0 {
                    let min_a = start - equal;
                    let earliest = if side == Source {
                        let lo_i = self.units.partition_point(|u| u.s[0] < min_a);
                        let hi_i = self.units.partition_point(|u| u.s[1] <= start);
                        (lo_i < hi_i).then(|| self.units[lo_i].s[0])
                    } else {
                        let order = &self.target_index().order;
                        let lo_i = order.partition_point(|&i| self.units[i].t.unwrap()[0] < min_a);
                        let hi_i = order.partition_point(|&i| self.units[i].t.unwrap()[1] <= start);
                        (lo_i < hi_i).then(|| self.units[order[lo_i]].t.unwrap()[0])
                    };
                    if let Some(earliest) = earliest {
                        r[0] = earliest;
                        let prefix = self.body(side).slice(earliest..start).to_string();
                        text.insert_str(0, &prefix);
                    }
                }
            }
            self.splice(
                side,
                r,
                &text,
                Some(&mut changes),
                transfer.filter(|s| !s.is_empty()),
            );
        }
        // A partial replacement can leave a source with no reliable partner.
        // Once the author clears the translation, there is no loose text to
        // guard. Decide after all editor splices, not halfway through a move.
        if target_removed && !ink(&self.target, whole(&self.target)) {
            let mut cleared = false;
            if self.inferred {
                self.inferred = false;
                cleared = true;
            }
            if self.units.iter().any(|u| u.record.origin == Doubt) {
                for u in Arc::make_mut(&mut self.units) {
                    if u.record.origin == Doubt {
                        u.reset(Pending);
                    }
                }
                cleared = true;
            }
            if cleared {
                self.invalidate_caches();
                changes.structural = true;
            }
        }
        let unit_count = self.units.len();
        let EditChanges {
            indices: mut changed_units,
            mut ids,
            structural,
            ..
        } = changes;
        if !structural {
            changed_units.sort_unstable();
            changed_units.dedup();
            return Ok(EditDelta {
                changed_units,
                unit_count,
                structural_change: false,
                removed_range: None,
                inserted_count: 0,
            });
        }
        // Before the first structural splice, all indices still refer to
        // the initial snapshot. Equal-length edits can share its records.
        ids.extend(
            changed_units
                .into_iter()
                .map(|i| before_units[i].record.id.clone()),
        );
        Ok(structural_delta(
            Units::Flat(before_units),
            Units::Flat(&self.units),
            &ids,
        ))
    }

    /// Only one intact block can be moved. All
    /// positions are relative to that block, including repeated words and
    /// multiple translation units on one line. Never search by paragraph.
    fn paste(&mut self, cut: &Cut, start: usize) {
        let items = Arc::make_mut(&mut self.units);
        let shifted = |[a, b]: Span| [start + (a - cut.from), start + (b - cut.from)];
        if cut.side == Source {
            let mut restored = HashSet::new();
            for mut u in cut.units.iter().cloned() {
                u.s = shifted(u.s);
                restored.extend(u.t);
                items.push(u);
            }
            Arc::make_mut(&mut self.orphans).retain(|t| !restored.contains(t));
        } else {
            let by_id: HashMap<_, _> = cut.units.iter().map(|u| (&u.record.id, u)).collect();
            for u in items {
                if let Some(old) = by_id.get(&u.record.id) {
                    u.t = old.t.map(shifted);
                    u.record = old.record.clone();
                }
            }
        }
    }

    /// A model write or an explicit pair is a range operation, never a
    /// simulated paste. It must not borrow a neighbouring occurrence.
    pub(super) fn splice(
        &mut self,
        side: Side,
        r: Span,
        insert: &str,
        mut changes: Option<&mut EditChanges>,
        transfer: Option<String>,
    ) {
        let program = changes.is_none();
        let [lo, hi] = r;
        let n = insert.chars().count();
        let prior = self.body(side).clone();
        let writing = insert.chars().any(|c| !space(c));
        let prev_progress = self.progress_cache.get().copied();
        let prev_inferred = self.inferred;
        let local_linked = changes.as_ref().and_then(|c| c.local_linked);
        let was_linked = if let Some(linked) = local_linked {
            linked
        } else if let Some(cached) = prev_progress {
            cached.linked_count > 0
        } else if let Some(idx) = self.target_index.get() {
            !idx.order.is_empty()
        } else {
            self.units.iter().any(|u| u.t.is_some())
        };
        let old = core(&prior, r);
        let removed = old.is_some() && !writing;
        let after = [lo, lo + n];

        if side == Target {
            if !self.detached.is_empty() {
                Arc::make_mut(&mut self.detached).retain_mut(|entry| {
                    let [x, y] = entry.range;
                    if overlap(r, entry.range) || x < lo && lo < y {
                        return false;
                    }
                    if let Some(s) = mapped(entry.range, r, n) {
                        entry.range = s;
                        true
                    } else {
                        false
                    }
                });
            }
            if !self.orphans.is_empty() {
                Arc::make_mut(&mut self.orphans).retain_mut(|o| {
                    if overlap(r, *o) || o[0] < lo && lo < o[1] {
                        return false;
                    }
                    if let Some(new) = mapped(*o, r, n) {
                        *o = new;
                        true
                    } else {
                        false
                    }
                });
            }
        }
        let prior_cut = self.cut.take().filter(|c| c.side == side);
        let mut touched = vec![];
        let (mut left, mut right) = (None, None);
        // Linked target spans are disjoint. Only a structural edit can
        // change their relative order or the indices of their owners.
        let t_idx = (side == Target).then(|| Arc::clone(self.target_index()));
        let (near_start, near_end) = if side == Source {
            let start = self.units.partition_point(|u| u.s[1] < lo);
            let end = self.units.partition_point(|u| u.s[0] <= hi);
            for i in start..end {
                let [a, b] = self.units[i].s;
                if a < hi && lo < b {
                    touched.push(i);
                }
                if b == lo {
                    left = Some(i);
                }
                if a == hi {
                    right = Some(i);
                }
            }
            (start, end)
        } else {
            let idx = t_idx.as_ref().expect("target index built");
            let start = idx
                .order
                .partition_point(|&i| self.units[i].t.unwrap()[1] < lo);
            let end = idx
                .order
                .partition_point(|&i| self.units[i].t.unwrap()[0] <= hi);
            for &i in &idx.order[start..end] {
                let [a, b] = self.units[i].t.unwrap();
                if a < hi && lo < b {
                    touched.push(i);
                }
                if b == lo {
                    left = Some(i);
                }
                if a == hi {
                    right = Some(i);
                }
            }
            (start, end)
        };
        // At an inline seam keep typing with the word on its left. A new
        // line is a new occurrence, not an extension of either paragraph.
        let mut owner = None;
        let moving = !program
            && writing
            && touched
                .iter()
                .all(|&i| includes(r, self.units[i].range(side).unwrap()))
            && prior_cut
                .as_ref()
                .is_some_and(|c| c.matches(side, transfer.as_deref(), insert));
        if !program && !moving && (writing || (n > 0 && !insert.contains(['\r', '\n']))) {
            if touched.len() == 1 {
                owner = Some(touched[0])
            } else if touched.is_empty() && !insert.contains(['\r', '\n']) {
                owner = left
                    .filter(|&i| {
                        let Some(span) = self.units[i].range(side) else {
                            return false;
                        };
                        let end = core(&prior, span).unwrap()[1];
                        !prior.slice(end..lo).chars().any(line_break)
                    })
                    .or(right);
                if let (Some(l), Some(next)) = (left, right) {
                    if side == Source && self.units[next].t.is_none() && self.units[l].t.is_some() {
                        owner = Some(next)
                    }
                }
            }
        }

        if !self.tickets.is_empty() {
            // Extending a word at the end of a requested unit changes that
            // unit too. A shift alone would accept the old prefix and send
            // just the last keystroke as another translation. New paragraphs
            // have no owner here and keep their neighbours' reservations.
            let affected = if writing && lo == hi {
                owner
                    .filter(|&i| Some(i) == left || Some(i) == right)
                    .and_then(|i| self.units[i].range(side))
                    .unwrap_or(r)
            } else {
                r
            };
            let length = n + (affected[1] - affected[0]) - (hi - lo);
            self.move_request(side, affected, length);
        }

        // A deletion that cuts through both neighbours has no certified
        // correspondence. E.g. removing "Two" from "Two / Three" may be
        // reported as removing "wo / T". Never certify "T" and "hree".
        let whole_units = touched
            .iter()
            .all(|&i| includes(r, core(&prior, self.units[i].range(side).unwrap()).unwrap()));
        let many = touched.len() > 1 && !program && !moving && (writing || !whole_units);

        let single_before = if prev_progress.is_some() {
            let candidate = if touched.len() == 1 && (owner.is_none() || owner == Some(touched[0]))
            {
                Some(touched[0])
            } else if touched.is_empty() {
                owner
            } else {
                None
            };
            candidate.and_then(|idx| {
                let u = &self.units[idx];
                let span = core(&prior, u.range(side)?)?;
                Some(SingleBefore {
                    index: idx,
                    span,
                    origin: u.record.origin,
                    linked: u.t.is_some(),
                    trusted: u.trust(),
                    work: linked_work(u),
                    had_line_break_removed: lo < hi && prior.slice(lo..hi).chars().any(line_break),
                })
            })
        } else {
            None
        };

        // Capture identities before removals, splits or moves can renumber
        // the units. Ordinary typing needs only the original indices.
        if let Some(batch) = changes.as_deref_mut() {
            if touched.is_empty() {
                touched.extend(owner);
            }
            if batch.structural {
                batch
                    .ids
                    .extend(touched.into_iter().map(|i| self.units[i].record.id.clone()));
            } else if batch.indices.is_empty() {
                batch.indices = touched;
            } else {
                batch.indices.extend(touched);
            }
        }
        let body = if side == Source {
            &mut self.source
        } else {
            &mut self.target
        };
        if lo < hi {
            body.remove(lo..hi)
        }
        if n != 0 {
            body.insert(lo, insert)
        }
        let mut taken = vec![];
        let items = Arc::make_mut(&mut self.units);
        let mut fill = side == Source && writing && owner.is_none();
        let mut update = |index: usize, unit: &mut Unit| {
            let Some(span) = unit.range(side) else {
                return true;
            };
            let mut next = mapped(span, r, n);
            let extend = owner == Some(index);
            if extend {
                let [a, b] = next.unwrap_or(after);
                next = Some([a.min(lo), b.max(lo + n)]);
            } else if span[1] <= lo {
                return true;
            } else if span[0] >= hi {
                unit.set(side, next.unwrap());
                return true;
            }

            let Some(next) = next.filter(|&v| ink(body, v)) else {
                if !program
                    && removed
                    && (unit.t.is_some() || unit.record.origin == Omitted)
                    && includes(r, core(&prior, span).unwrap())
                {
                    let mut held = unit.clone();
                    held.set(side, core(&prior, span).unwrap());
                    taken.push(held);
                }
                if side == Source {
                    if let Some(t) = unit.t {
                        Arc::make_mut(&mut self.orphans).push(t)
                    }
                    return false;
                }
                unit.reset(if many { Doubt } else { Pending });
                return true;
            };
            let next = if side == Target {
                core(body, next).unwrap()
            } else {
                next
            };
            unit.set(side, next);
            if side == Source
                && unit.record.origin == Pending
                && insert.contains(['\r', '\n'])
                && rows(body, next, true).len() > 1
            {
                // A new paragraph inside an unclaimed unit creates distinct
                // occurrences. Paired units keep their recorded boundaries.
                fill = true;
                return false;
            }
            if unit.t.is_none() && !matches!(unit.record.origin, Omitted | Ready) {
                return true;
            }
            let original = prior.slice(span[0]..span[1]);
            let now = body.slice(next[0]..next[1]);
            let [a, b] = core(&prior, span).unwrap();
            let [x, y] = if side == Target {
                next
            } else {
                core(body, next).unwrap()
            };
            let live = body.slice(x..y);
            if prior.slice(a..b) == live {
                if side == Source
                    && lo >= b
                    && next[1] > span[1]
                    && original.chars().any(line_break)
                {
                    unit.s[1] = span[1];
                }
                return true;
            }
            if side == Source
                && !unit.stale()
                && (lo != hi || !writing)
                && original
                    .chars()
                    .filter(|&c| !line_break(c))
                    .eq(now.chars().filter(|&c| !line_break(c)))
            {
                // Line breaks preserve the link but can change MoreLines.
                if unit.record.origin == Machine {
                    Arc::make_mut(&mut unit.record).answer = OnceLock::new();
                }
                return true;
            }
            if matches!(unit.record.origin, Omitted | Ready) {
                unit.reset(Pending);
                return true;
            }
            if side == Source {
                // Keep the first source on the same shared record through
                // the typing run. Restoring that exact text revives its link.
                let before = unit.record.before.as_deref().map(|s| s.trim_matches(space));
                if before.is_some_and(|then| live == then) {
                    Arc::make_mut(&mut unit.record).before = None;
                    return true;
                }
                if insert.contains(['\n', '\r']) && before != Some("") {
                    // Enter at the edge of an unchanged passage detaches the
                    // newly typed paragraph. Only the original keeps its id.
                    let live: Cow<'_, str> = live.into();
                    let then: Cow<'_, str> =
                        before.map_or_else(|| prior.slice(a..b).into(), Cow::Borrowed);
                    let left = live
                        .strip_prefix(then.as_ref())
                        .is_some_and(|rest| rest.starts_with(line_break));
                    let right = live
                        .strip_suffix(then.as_ref())
                        .is_some_and(|rest| rest.ends_with(line_break));
                    if left != right {
                        let len = then.chars().count();
                        unit.s = if left { [x, x + len] } else { [y - len, y] };
                        Arc::make_mut(&mut unit.record).before = None;
                        fill = true;
                        return true;
                    }
                }
                let unanchored_cut =
                    removed && includes(span, r) && prior.slice(lo..hi).chars().any(line_break);
                if many || lo == hi && breaks(insert).count() > 1 && writing || unanchored_cut {
                    // A newly inserted paragraph through a single pair has
                    // no image in the target. Keep both texts for review.
                    if let Some(t) = unit.t {
                        Arc::make_mut(&mut self.orphans).push(t);
                    }
                    unit.reset(Doubt);
                    return true;
                }
                if !unit.stale() {
                    Arc::make_mut(&mut unit.record).before = Some(original.to_string());
                }
            } else {
                // Replacing an entire target by differently segmented text
                // cannot confer ownership of any new line.
                if many || resegmented(original, now) {
                    unit.reset(Doubt);
                    return true;
                }
                if unit.record.origin == Hand
                    && unit.record.confirmed.is_none()
                    && unit.record.correction_from.is_some()
                {
                    return true;
                }
                let rec = Arc::make_mut(&mut unit.record);
                // Remember an actual edit, never a previous occurrence of
                // these words. The first edit of a model answer also keeps
                // its original wording for document context.
                if rec.correction_from.is_none() {
                    rec.correction_from = Some(original.to_string().into());
                    if rec.origin == Machine {
                        rec.draft = rec.correction_from.clone()
                    }
                }
                rec.confirmed = None;
                rec.origin = Hand;
            }
            true
        };
        let mut removed_any = false;
        let mut target_link_changed = false;
        if side == Target {
            let idx = t_idx.as_ref().expect("target index built");
            for &i in &idx.order[near_start..near_end] {
                update(i, &mut items[i]);
                target_link_changed |= items[i].t.is_none();
            }
            if n != hi - lo {
                for &i in &idx.order[near_end..] {
                    let [a, b] = items[i].t.unwrap();
                    items[i].t = Some([a - hi + lo + n, b - hi + lo + n]);
                }
            }
        } else {
            let mut keep_mid = Vec::with_capacity(near_end - near_start);
            for i in near_start..near_end {
                let had_t = items[i].t.is_some();
                let keep = update(i, &mut items[i]);
                if !keep {
                    removed_any = true;
                } else if items[i].t.is_some() != had_t {
                    target_link_changed = true;
                }
                keep_mid.push(keep);
            }
            if n != hi - lo {
                for u in &mut items[near_end..] {
                    u.s = [u.s[0] - hi + lo + n, u.s[1] - hi + lo + n];
                }
            }
            if removed_any {
                let mut write = near_start;
                for (offset, keep) in keep_mid.into_iter().enumerate() {
                    if keep {
                        if write != near_start + offset {
                            items.swap(write, near_start + offset);
                        }
                        write += 1;
                    }
                }
                items.drain(write..near_end);
            }
        }
        // Copy then delete is not evidence of a move. If that exact
        // text is already loose, leave it to the author rather than
        // ordering a second translation. No partner or proof flows here.
        let had_taken = !taken.is_empty();
        if local_linked.is_some() && (fill || had_taken || removed_any || target_link_changed) {
            changes.unwrap().structural = true;
            return;
        }
        if had_taken {
            let old = old.unwrap();
            let mut copied = HashSet::new();
            if side == Source {
                // A copy made *before* a deletion is not a move.
                let lost: HashSet<_> = taken.iter().map(|u| text(&prior, u.s)).collect();
                for u in items.iter_mut().filter(|u| u.record.origin == Pending) {
                    if lost.contains(text(body, u.s).trim_matches(space)) {
                        u.reset(Doubt)
                    }
                }
            } else if body.len_chars() > 0 {
                let mut occupied: Vec<_> = items.iter().filter_map(|u| u.t).collect();
                occupied.sort();
                let mut left = 0;
                let mut loose = HashSet::new();
                for [x, y] in occupied.into_iter().chain([[body.len_chars(); 2]]) {
                    for span in rows(body, [left, x], false) {
                        loose.insert(text(body, span));
                    }
                    left = y;
                }
                copied.extend(
                    taken
                        .iter()
                        .filter(|u| loose.contains(&text(&prior, u.t.unwrap())))
                        .map(|u| u.record.id.clone()),
                );
                for u in items.iter_mut().filter(|u| copied.contains(&u.record.id)) {
                    u.reset(Doubt)
                }
            }
            // After consecutive cuts of identical translations, a plain
            // paste cannot tell which source is missing. Only the clipboard
            // entry can reinstate one. Do not put both back on the queue.
            if let Some(c) = prior_cut
                .as_ref()
                .filter(|c| side == Target && c.text == text(&prior, old))
            {
                let removed: HashSet<_> =
                    c.units.iter().chain(&taken).map(|u| &u.record.id).collect();
                for u in items.iter_mut().filter(|u| removed.contains(&u.record.id)) {
                    u.reset(Doubt)
                }
            }
            if let Some(transfer) = transfer.clone().filter(|_| whole_units) {
                self.cut = Some(Arc::new(Cut {
                    transfer,
                    side,
                    text: text(&prior, old),
                    from: old[0],
                    units: taken,
                }));
            }
        }
        // A separator edit or an inline correction of a *different* unit
        // on the same side leaves the detached block intact. An edit of
        // the partner, a new paste or a program write ends the move.
        if !program
            && self.cut.is_none()
            && !moving
            && (old.is_none() && !writing || owner.is_some())
        {
            self.cut = prior_cut.clone();
        }
        if !program && writing {
            if moving {
                let at = core(body, after).unwrap()[0];
                self.paste(prior_cut.as_ref().unwrap(), at);
                fill = true;
            }
            if !was_linked && self.target.len_chars() != 0 {
                self.inferred = true
            }
        }
        if fill && !program {
            self.fill()
        }
        let mut post_doubt_reset = false;
        if side == Source
            && !program
            && !moving
            && (prior_cut.is_some() || (transfer.is_some() && !self.orphans.is_empty()))
            && writing
            && owner.is_none()
        {
            for u in Arc::make_mut(&mut self.units)
                .iter_mut()
                .filter(|u| u.record.origin == Pending && overlap(u.s, after))
            {
                u.reset(Doubt);
                post_doubt_reset = true;
            }
        }

        let structural = removed_any
            || target_link_changed
            || moving
            || fill
            || had_taken
            || self.inferred != prev_inferred
            || post_doubt_reset;

        if structural {
            self.invalidate_caches();
            if let Some(batch) = changes {
                batch.structural = true;
            }
            return;
        }

        let mut updated_progress = None;
        if let (Some(mut cache), Some(before)) = (prev_progress, single_before) {
            let after = &self.units[before.index];
            // A deletion can expose a newline just outside the remaining
            // source core. work() then sees a different gap between links.
            let no_gap_touch = cache.linked_count == self.units.len()
                || (lo >= before.span[0]
                    && hi <= before.span[1]
                    && !insert.contains(['\r', '\n'])
                    && !before.had_line_break_removed
                    && t_idx.as_ref().is_none_or(|idx| idx.monotonic)
                    && after
                        .range(side)
                        .and_then(|span| core(self.body(side), span))
                        == Some([before.span[0], before.span[1] - (hi - lo) + n]));
            // A machine edit can create a new, earlier hint on this unit
            // or its successor, even when the cached hint is elsewhere.
            let recheck_delivery =
                before.origin == Machine && before.work == Some(LinkedWork::Done);
            if no_gap_touch && !recheck_delivery && after.t.is_some() == before.linked {
                let after_trusted = after.trust();
                if before.trusted && !after_trusted {
                    cache.trusted_count -= 1;
                } else if !before.trusted && after_trusted {
                    cache.trusted_count += 1;
                }
                if !before.linked {
                    if after.record.origin == before.origin {
                        updated_progress = Some(cache);
                    }
                } else if let (Some(old_w), Some(new_w)) = (before.work, linked_work(after)) {
                    if new_w == LinkedWork::Replace {
                        cache.pending = true;
                        cache.resumable = true;
                        cache.check = None;
                        updated_progress = Some(cache);
                    } else {
                        let check_ok = if let Some(mut dc) = cache.check {
                            if dc.index == before.index || dc.index == before.index + 1 {
                                false
                            } else if side == Target
                                && let Some(rep) = dc.repeat
                            {
                                if let Some(shifted) = mapped(rep, r, n) {
                                    dc.repeat = Some(shifted);
                                    cache.check = Some(dc);
                                    true
                                } else {
                                    false
                                }
                            } else {
                                true
                            }
                        } else {
                            cache.resumable || after.record.origin != Machine
                        };
                        if check_ok {
                            match (old_w, new_w) {
                                (LinkedWork::Done, LinkedWork::Done)
                                | (LinkedWork::Rewrite, LinkedWork::Rewrite) => {
                                    updated_progress = Some(cache);
                                }
                                (LinkedWork::Done, LinkedWork::Rewrite) => {
                                    cache.pending = true;
                                    updated_progress = Some(cache);
                                }
                                _ => {}
                            }
                        }
                    }
                }
            }
        }
        self.progress_cache = OnceLock::new();
        if let Some(cache) = updated_progress {
            let _ = self.progress_cache.set(cache);
        }
    }
}

fn resegmented(a: ropey::RopeSlice<'_>, b: ropey::RopeSlice<'_>) -> bool {
    if !a
        .chunks()
        .chain(b.chunks())
        .any(|c| c.contains(['\r', '\n']))
    {
        return false;
    }
    let a: Cow<'_, str> = a.into();
    let b: Cow<'_, str> = b.into();
    !words(&a, &b)
        && (breaks(&a).count() != breaks(&b).count() || visible_rows(&a) != visible_rows(&b))
}

fn visible_rows(s: &str) -> usize {
    s.split(['\r', '\n'])
        .filter(|r| !r.trim_matches(space).is_empty())
        .count()
}
