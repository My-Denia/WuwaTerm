use super::*;

#[derive(Deserialize)]
pub(super) struct Edit {
    side: Side,
    start: usize,
    end: usize,
    text: String,
    #[serde(default)]
    hand: bool,
}

/// Map surviving content through a replacement. The two outer endpoints
/// have opposite affinity. An insertion at a boundary belongs to neither
/// neighbour until the editor operation explicitly extends one of them.
fn mapped([a, b]: Span, [lo, hi]: Span, n: usize) -> Option<Span> {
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
            sent: mark.sent,
        })
    }
    if y > b {
        let start = x.max(b);
        spans[1] = Some(Ticket {
            at: [start - b + a + n, y - b + a + n],
            sent: mark.sent + start - x,
        })
    }
    spans.into_iter().flatten()
}

impl Document {
    pub(super) fn edits(&mut self, edits: Vec<Edit>) -> Result<()> {
        for Edit {
            side,
            start,
            end,
            text,
            hand,
        } in edits
        {
            let r = [start, end];
            if start > end || end > self.body(side).len_chars() {
                return Err(INVALID.into());
            }
            if side == Source {
                let n = text.chars().count();
                self.tickets = Arc::new(
                    self.tickets
                        .iter()
                        .flat_map(|&t| remap_ticket(t, r, n))
                        .collect(),
                );
            }
            self.splice(side, r, &text, hand, false);
        }
        Ok(())
    }

    /// A move needs an entire cut unit, a surviving unchanged partner,
    /// and exactly one destination. Copies and ambiguous cuts get no ID.
    fn restore_cut(&mut self, side: Side, inserted: Span) {
        if !self.cuts.iter().any(|c| c.side == side) {
            return;
        }
        let Some(content) = core(self.body(side), inserted) else {
            return;
        };
        let rows = if self.cuts.iter().any(|c| {
            c.side == side && self.body(side).slice(content[0]..content[1]) == c.text.as_str()
        }) {
            vec![content]
        } else {
            rows(self.body(side), inserted, false)
        };
        if rows.is_empty() {
            return;
        }
        let mut by_text: HashMap<String, Vec<usize>> = HashMap::new();
        for (i, c) in self.cuts.iter().enumerate() {
            if c.side == side {
                by_text.entry(c.text.clone()).or_default().push(i)
            }
        }
        let mut repeated = HashSet::new();
        let mut once = HashSet::new();
        for &span in &rows {
            let s = text(self.body(side), span);
            if !once.insert(s.clone()) {
                repeated.insert(s);
            }
        }
        let mut used = HashSet::new();
        for span in rows {
            if self
                .units
                .iter()
                .any(|u| u.range(side).is_some_and(|r| overlap(r, span)))
            {
                continue;
            }
            let word = text(self.body(side), span);
            let Some(indices) = by_text.get(&word) else {
                if side == Source
                    && self.cuts.iter().any(|c| {
                        c.side == Source
                            && c.unit.record.before.as_deref().map(str::trim) == Some(word.as_str())
                    })
                {
                    Arc::make_mut(&mut self.units).push(self.session.unit(span, None, Doubt));
                }
                continue;
            };
            let units = Arc::make_mut(&mut self.units);
            if indices.len() > 1
                || repeated.contains(&self.cuts[indices[0]].text)
                || self.cuts[indices[0]].unit.t.is_none()
            {
                if side == Source {
                    units.push(self.session.unit(span, None, Doubt))
                } else {
                    for u in units.iter_mut().filter(|u| {
                        indices
                            .iter()
                            .any(|&i| self.cuts[i].unit.record.id == u.record.id)
                    }) {
                        u.reset(Doubt);
                    }
                }
                continue;
            }
            let i = indices[0];
            if !used.insert(i) {
                continue;
            }
            let mut back = self.cuts[i].unit.clone();
            back.set(side, span);
            if side == Target {
                let Some(live) = units
                    .iter_mut()
                    .find(|u| u.record.id == back.record.id && u.record.origin == Pending)
                else {
                    continue;
                };
                back.s = live.s;
                *live = back;
            } else if let Some(at) = self.orphans.iter().position(|&r| Some(r) == back.t) {
                Arc::make_mut(&mut self.orphans).remove(at);
                units.push(back);
            }
        }
        if !used.is_empty() {
            let mut i = 0;
            Arc::make_mut(&mut self.cuts).retain(|_| {
                i += 1;
                !used.contains(&(i - 1))
            });
        }
    }

    /// A model write or an explicit pair is a range operation, never a
    /// simulated paste. It must not borrow a neighbouring occurrence.
    pub(super) fn splice(&mut self, side: Side, r: Span, insert: &str, hand: bool, program: bool) {
        let [lo, hi] = r;
        let n = insert.chars().count();
        let prior = self.body(side).clone();
        let writing = insert.chars().any(|c| !space(c));
        let was_linked = self.units.iter().any(|u| u.t.is_some());
        let old = core(&prior, r);
        let removed = old.is_some() && !writing;
        let after = [lo, lo + n];

        if side == Target {
            Arc::make_mut(&mut self.approvals).retain_mut(|entry| {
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
        // A cut is invalidated when its other side is edited or removed.
        Arc::make_mut(&mut self.cuts).retain_mut(|cut| {
            if side == cut.side {
                return true;
            }
            let Some(pair) = cut.unit.range(side) else {
                return false;
            };
            if overlap(r, pair) || pair[0] < lo && lo < pair[1] {
                return false;
            }
            if let Some(new) = mapped(pair, r, n) {
                cut.unit.set(side, new);
                true
            } else {
                false
            }
        });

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
        let mut touched = vec![];
        let (mut left, mut right) = (None, None);
        for (i, u) in self.units.iter().enumerate() {
            let Some([a, b]) = u.range(side) else {
                continue;
            };
            if a < hi && lo < b {
                touched.push(i)
            }
            if b == lo {
                left = Some(i)
            }
            if a == hi {
                right = Some(i)
            }
        }
        // At an inline seam keep typing with the word on its left. A new
        // line is a new occurrence, not an extension of either paragraph.
        let mut owner = None;
        let moving = writing
            && self
                .cuts
                .iter()
                .any(|c| c.side == side && c.text == insert.trim_matches(space));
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

        // Preserve only unique whole unchanged rows in a replacement of
        // several units. There's no "line i must still mean line i" rule.
        let mut retained = HashMap::new();
        let many = touched.len() > 1 && !program && writing;
        if many {
            let mut fresh = HashMap::new();
            for span in rows(body, after, false) {
                fresh
                    .entry(text(body, span))
                    .and_modify(|p| *p = None)
                    .or_insert(Some(span));
            }
            let mut owners = HashMap::new();
            for &i in &touched {
                let range = self.units[i].range(side).unwrap();
                if includes(r, range) {
                    owners
                        .entry(text(&prior, range).trim_matches(space).to_owned())
                        .and_modify(|v| *v = None)
                        .or_insert(Some(i));
                }
            }
            for (word, i) in owners {
                if let (Some(i), Some(Some(range))) = (i, fresh.get(&word)) {
                    retained.insert(i, *range);
                }
            }
        }

        let old_cuts = self.cuts.len();
        let items = Arc::make_mut(&mut self.units);
        let mut i = 0;
        let mut fill = side == Source && writing && owner.is_none();
        items.retain_mut(|unit| {
            let index = i;
            i += 1;
            let Some(span) = unit.range(side) else {
                return true;
            };
            if let Some(&keep) = retained.get(&index) {
                unit.set(side, keep);
                return true;
            }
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
                    && unit.t.is_some()
                    && includes(r, core(&prior, span).unwrap())
                {
                    Arc::make_mut(&mut self.cuts).push(Cut {
                        side,
                        text: text(&prior, span).trim_matches(space).into(),
                        unit: unit.clone(),
                    });
                }
                if side == Source {
                    if let Some(t) = unit.t {
                        if !many {
                            Arc::make_mut(&mut self.orphans).push(t)
                        }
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
            if unit.t.is_none() && !matches!(unit.record.origin, Omitted | Ready) {
                return true;
            }
            let original = text(&prior, span);
            let now = text(body, next);
            if original.trim_matches(space) == now.trim_matches(space) {
                if side == Source
                    && lo >= core(&prior, span).unwrap()[1]
                    && next[1] > span[1]
                    && prior.slice(span[0]..span[1]).chars().any(line_break)
                {
                    unit.s[1] = span[1];
                }
                return true;
            }
            if side == Source
                && !unit.stale()
                && original
                    .chars()
                    .filter(|&c| !line_break(c))
                    .eq(now.chars().filter(|&c| !line_break(c)))
            {
                return true;
            }
            if matches!(unit.record.origin, Omitted | Ready) {
                unit.reset(Pending);
                return true;
            }
            if side == Source {
                let then = unit
                    .record
                    .before
                    .as_deref()
                    .unwrap_or(&original)
                    .trim_matches(space);
                let live = now.trim_matches(space);
                if live == then && !then.is_empty() {
                    Arc::make_mut(&mut unit.record).before = None;
                    return true;
                }
                if insert.contains(['\n', '\r']) && !then.is_empty() {
                    // Enter at the edge of an unchanged passage detaches the
                    // newly typed paragraph. Only the original keeps its id.
                    let core = core(body, next).unwrap();
                    let left = live
                        .strip_prefix(then)
                        .is_some_and(|rest| rest.starts_with(line_break));
                    let right = live
                        .strip_suffix(then)
                        .is_some_and(|rest| rest.ends_with(line_break));
                    if left != right {
                        let len = then.chars().count();
                        unit.s = if left {
                            [core[0], core[0] + len]
                        } else {
                            [core[1] - len, core[1]]
                        };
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
                    if unanchored_cut {
                        Arc::make_mut(&mut self.cuts).push(Cut {
                            side,
                            text: text(&prior, r).trim_matches(space).into(),
                            unit: unit.clone(),
                        });
                    }
                    return true;
                }
                Arc::make_mut(&mut unit.record)
                    .before
                    .get_or_insert(original);
            } else {
                // Replacing an entire target by differently segmented text
                // cannot confer ownership of any new line.
                if many
                    || breaks(&original).count() != breaks(&now).count() && !words(&original, &now)
                {
                    unit.reset(Doubt);
                    return true;
                }
                let rec = Arc::make_mut(&mut unit.record);
                if rec.origin == Machine {
                    rec.draft = Some(original)
                }
                rec.origin = Hand;
            }
            true
        });
        // Copy then delete is not evidence of a move. If that exact
        // text is already loose, leave it to the author rather than
        // ordering a second translation. No partner or proof flows here.
        if self.cuts.len() > old_cuts {
            let new = &self.cuts[old_cuts..];
            if side == Source {
                let words: HashSet<_> = new.iter().map(|c| c.text.as_str()).collect();
                for u in items.iter_mut().filter(|u| u.record.origin == Pending) {
                    if words.contains(text(body, u.s).trim_matches(space)) {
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
                let copied: HashSet<_> = new
                    .iter()
                    .filter(|c| loose.contains(&c.text))
                    .map(|c| &c.unit.record.id)
                    .collect();
                for u in items.iter_mut().filter(|u| copied.contains(&u.record.id)) {
                    u.reset(Doubt)
                }
            }
        }
        if !program && writing {
            if owner.is_none() && self.cuts.iter().any(|c| c.side == side) {
                self.restore_cut(side, after);
                // A later paste cannot claim an old, unconsumed cut.
                Arc::make_mut(&mut self.cuts).retain(|c| c.side != side);
                fill = true;
            }
            if !was_linked && self.target.len_chars() != 0 {
                self.inferred = true
            }
        }
        if fill && !program {
            self.fill()
        }
        if side == Target && self.target.len_chars() == 0 {
            self.inferred = false;
        }
        if hand
            && side == Target
            && writing
            && !program
            && owner.is_none()
            && !self.tickets.is_empty()
            && !insert.trim_matches(space).contains(['\r', '\n'])
        {
            self.accept_typing(after);
        }
    }

    /// Typing at the next empty line after an anchored translation has a
    /// destination. Pasted/imported bilingual text never uses this shortcut.
    fn accept_typing(&mut self, added: Span) {
        let Some(written) = core(&self.target, added) else {
            return;
        };
        let mut end = 0;
        for u in Arc::make_mut(&mut self.units) {
            if let Some(t) = u.t {
                if t[1] > written[0] {
                    return;
                }
                end = t[1];
                continue;
            }
            if u.record.origin != Pending
                || !self.tickets.iter().any(|m| includes(m.at, u.s))
                || ink(&self.target, [end, written[0]])
                || !self.orphans.is_empty()
            {
                return;
            }
            u.t = Some(written);
            Arc::make_mut(&mut u.record).origin = Hand;
            self.inferred = false;
            return;
        }
    }
}
