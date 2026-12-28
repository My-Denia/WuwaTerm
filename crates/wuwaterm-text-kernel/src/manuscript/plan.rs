use super::*;

#[derive(Serialize)]
pub(super) struct Notice {
    kind: &'static str,
    first: usize,
    last: usize,
}

#[derive(Clone, Serialize)]
pub(super) struct Slot {
    start: usize,
    end: usize,
    at: usize,
    #[serde(skip_serializing_if = "Option::is_none")]
    replace: Option<Span>,
    #[serde(skip)]
    before: Option<Span>,
    #[serde(skip)]
    after: Option<Span>,
}

#[derive(Serialize)]
pub(super) struct Done {
    start: usize,
    end: usize,
    origin: &'static str,
    target: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    baseline: Option<String>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    refs: Vec<Reference>,
}

#[derive(Default, Serialize)]
pub(super) struct Plan {
    pending: Vec<Slot>,
    notices: Vec<Notice>,
    done: Vec<Done>,
    unresolved: Vec<Span>,
    pub(super) proposed: Vec<Pair>,
    omitted: Vec<Span>,
}

impl Plan {
    fn insertion_slot(&self, s: Span) -> Option<&Slot> {
        let i = self.pending.partition_point(|p| p.end <= s[0]);
        self.pending
            .get(i)
            .filter(|p| p.replace.is_none() && includes([p.start, p.end], s))
    }
    pub(super) fn allows(&self, s: Span) -> bool {
        self.insertion_slot(s).is_some()
    }
}

#[derive(Serialize)]
pub(super) struct Landing {
    source: Span,
    at: usize,
    over: Option<Span>,
    written: String,
    prefix: String,
    suffix: String,
}

fn line(body: &Rope, n: usize) -> usize {
    // Ropey LF coordinates on the hot path, including CRLF.
    body.char_to_line(n.min(body.len_chars())) + 1
}

fn warn(plan: &mut Plan, s: &Rope, span: Span, kind: &'static str) {
    let first = line(s, span[0]);
    let last = line(s, span[1].saturating_sub(1));
    if let Some(prev) = plan.notices.last_mut() {
        if matches!(kind, "changed" | "rewrite") && prev.kind == kind && prev.last + 1 == first {
            prev.last = last;
            return;
        }
    }
    plan.notices.push(Notice { kind, first, last });
}

fn seam(left: &str, right: &str) -> &'static str {
    if left.chars().next_back().is_some_and(|c| c.is_ascii())
        || right.chars().next().is_some_and(|c| c.is_ascii())
    {
        " "
    } else {
        ""
    }
}

fn separator(s: &str) -> &str {
    // Keep one or two adjacent line breaks, including intact CRLFs.
    let Some(i) = s.find(['\n', '\r']) else {
        return "\n";
    };
    let tail = &s[i..];
    let first = breaks(tail).next().unwrap();
    let n = first.len();
    &tail[..if tail[n..].starts_with(first) {
        n * 2
    } else {
        n
    }]
}

fn line_start(body: &Rope, n: usize) -> usize {
    body.line_to_char(body.char_to_line(n))
}

impl Document {
    /// The only place that proposes order. It returns a preview, never
    /// claims an unrecorded translation is finished or usable as evidence.
    fn gap(
        &self,
        plan: &mut Plan,
        range: Span,
        start: usize,
        chosen: bool,
        before: Option<Span>,
        after: Option<Span>,
    ) {
        let (s, t) = (&self.source, &self.target);
        let [_, b] = range;
        let lo = before.map_or(0, |prev| prev[1]);
        let hi = after.map_or(t.len_chars(), |next| next[1]);
        if lo > hi
            || (before.is_some()
                && after.is_some()
                && text(s, [before.unwrap()[0], after.unwrap()[0]]).contains(['\n', '\r'])
                && !text(t, [lo, hi]).contains(['\n', '\r']))
        {
            warn(plan, s, range, "blocked");
            plan.unresolved.push(range);
            return;
        }
        if let Some(written) = core(t, [lo, hi]) {
            if !chosen {
                let foreign = self
                    .units
                    .iter()
                    .any(|u| u.t.is_some_and(|span| overlap(span, written)));
                // Source boundaries already exist. In particular a manual
                // split inside a paragraph must survive a target import.
                let src: Vec<_> = self
                    .slice(range)
                    .iter()
                    .map(|u| core(s, u.s).unwrap())
                    .collect();
                let tgt = rows(t, written, true);
                let kind = if foreign || self.orphans.iter().any(|&o| overlap(o, written)) {
                    "ambiguous"
                } else if src.len() > tgt.len() {
                    "short"
                } else if src.len() == tgt.len() {
                    plan.proposed
                        .extend(src.into_iter().zip(tgt).map(|(source, target)| Pair {
                            source: source.into(),
                            target: Some(target.into()),
                        }));
                    "counted"
                } else {
                    "align"
                };
                plan.unresolved.push(range);
                warn(plan, s, range, kind);
                return;
            }
        }
        let at = self.gap_at(b, before, after);
        let end = if !ink(s, [b, s.len_chars()]) {
            s.len_chars()
        } else {
            b
        };
        plan.pending.push(Slot {
            start,
            end,
            at,
            replace: None,
            before,
            after,
        });
    }

    fn gap_at(&self, b: usize, before: Option<Span>, after: Option<Span>) -> usize {
        let (s, t) = (&self.source, &self.target);
        let Some(next) = after else {
            return t.len_chars();
        };
        let lo = before.map_or(0, |prev| prev[1]);
        let hi = next[1];
        let mut at = lo.max(line_start(t, hi));
        let gap = text(s, [b, next[0]]);
        if !ink(t, [lo, hi]) && gap.contains(['\n', '\r']) {
            let have = text(t, [lo, at]);
            let sep = separator(&gap);
            if let Some(rest) = have.strip_suffix(sep) {
                if before.is_none() || rest.contains(['\n', '\r']) {
                    at -= sep.chars().count()
                }
            }
        } else if ink(t, [at, hi]) {
            at = hi
        }
        at
    }

    fn done_row(&self, unit: &Unit, target: Span) -> Done {
        let human = unit.human();
        let rendered = text(&self.target, target).trim_matches(space).to_owned();
        let baseline = unit
            .record
            .draft
            .as_deref()
            .map(|old| old.trim_matches(space))
            .filter(|old| human && !old.is_empty() && *old != rendered)
            .map(str::to_owned);
        Done {
            start: unit.s[0],
            end: unit.s[1],
            origin: if human { "human" } else { "machine" },
            target: rendered,
            baseline,
            refs: unit.record.refs.clone(),
        }
    }

    pub(super) fn plan(&self, detail: bool) -> Plan {
        let mut plan = Plan::default();
        let (s, t) = (&self.source, &self.target);
        let items = &self.units;
        let mut i = 0;
        let mut prev = None;
        let mut floor = 0;
        let mut gap_end = 0;
        let mut contested = false;
        while i < items.len() {
            let unit = &items[i];
            let [a, b] = unit.s;
            let mut end = i + 1;
            if let Some([x, y]) = unit.t {
                if x < floor {
                    warn(&mut plan, s, unit.s, "order")
                }
                let first = if i == 0 {
                    0
                } else {
                    items[i - 1].s[1].max(line_start(s, a))
                };
                if unit.stale() {
                    if unit.record.origin == Machine && !unit.protected() {
                        let after = items.get(end).and_then(|u| u.t.map(|r| [u.s[0], r[0]]));
                        plan.pending.push(Slot {
                            start: first,
                            end: b,
                            at: core(t, [x, y]).unwrap()[0],
                            replace: core(t, [x, y]),
                            before: prev,
                            after,
                        });
                        warn(&mut plan, s, unit.s, "changed");
                    } else {
                        plan.unresolved.push(unit.s);
                        warn(&mut plan, s, unit.s, "rewrite");
                    }
                } else if detail {
                    plan.done.push(self.done_row(unit, [x, y]));
                }
                floor = floor.max(y);
                prev = Some([core(s, unit.s).unwrap()[1], y]);
            } else if unit.record.origin == Omitted {
                plan.omitted.push(unit.s);
            } else {
                while end < items.len() && items[end].record.origin == unit.record.origin {
                    end += 1;
                }
                let last = items[end - 1].s[1];
                let span = [a, last];
                if gap_end <= i {
                    gap_end = end;
                    while gap_end < items.len() && items[gap_end].t.is_none() {
                        gap_end += 1
                    }
                    // Two disconnected source gaps cannot both propose the
                    // one unassigned stretch between the same target anchors.
                    contested = items[i..gap_end]
                        .chunk_by(|a, b| a.record.origin == b.record.origin)
                        .filter(|g| matches!(g[0].record.origin, Pending | Doubt))
                        .take(2)
                        .count()
                        > 1;
                }
                let after = items.get(gap_end).and_then(|u| {
                    u.t.map(|r| [core(s, u.s).unwrap()[0], core(t, r).unwrap()[0]])
                });
                let free = [
                    prev.map_or(0, |p| p[1]),
                    after.map_or(t.len_chars(), |p| p[1]),
                ];
                if unit.record.origin == Doubt
                    || contested && unit.record.origin == Pending && ink(t, free)
                {
                    warn(&mut plan, s, span, "ambiguous");
                    plan.unresolved.push(span);
                } else {
                    let start = if i == 0 {
                        0
                    } else {
                        items[i - 1].s[1].max(line_start(s, a))
                    };
                    self.gap(
                        &mut plan,
                        span,
                        start,
                        unit.record.origin == Ready,
                        prev,
                        after,
                    );
                }
            }
            i = end;
        }
        if detail && !self.orphans.is_empty() {
            if let Some(span) = plan.done.first().map(|d| [d.start, d.end]) {
                warn(&mut plan, s, span, "mismatch")
            }
        }
        plan
    }

    // File slots and TM prefills need separate replies. Plain prose may
    // still be translated together, then kept as one bilingual unit.
    pub(super) fn detailed_plan(&self, split: bool) -> Plan {
        let mut plan = self.plan(true);
        if split || self.units.iter().any(|u| u.record.origin == Memory) {
            for slot in std::mem::take(&mut plan.pending) {
                let units = self.slice([slot.start, slot.end]);
                if slot.replace.is_some() || units.len() < 2 {
                    plan.pending.push(slot);
                    continue;
                }
                let mut start = slot.start;
                for pair in units.windows(2) {
                    plan.pending.push(Slot {
                        start,
                        end: pair[0].s[1],
                        ..slot.clone()
                    });
                    start = pair[1].s[0];
                }
                plan.pending.push(Slot { start, ..slot });
            }
        }
        plan
    }

    // A reply may land on exactly one dispatched range or part of it.
    // A broader pending gap is not authority to fill neighbouring cells.
    pub(super) fn mark(&mut self, ranges: Option<Vec<Span>>, over: Option<Span>) -> Result<()> {
        if let Some(dest) = over {
            let Some(&[at]) = ranges.as_deref() else {
                return Err(INVALID.into());
            };
            if self.translation(at).as_deref() != Some(dest.as_slice()) {
                return Err(INVALID.into());
            }
            self.tickets = Arc::new(vec![Ticket {
                at,
                sent: at[0],
                over,
            }]);
            return Ok(());
        }
        let pending = self.plan(false).pending;
        let mut tickets = vec![];
        if let Some(ranges) = ranges {
            let mut end = 0;
            for at in ranges {
                let i = pending.partition_point(|p| p.end <= at[0]);
                if at[0] < end
                    || at[0] >= at[1]
                    || !pending
                        .get(i)
                        .is_some_and(|p| includes([p.start, p.end], at))
                {
                    return Err(INVALID.into());
                }
                tickets.push(Ticket {
                    at,
                    sent: at[0],
                    over,
                });
                end = at[1];
            }
        } else {
            tickets.extend(pending.iter().map(|p| Ticket {
                at: [p.start, p.end],
                sent: p.start,
                over,
            }));
        }
        self.tickets = Arc::new(tickets);
        Ok(())
    }
    pub(super) fn asked(&self) -> bool {
        self.plan(false)
            .unresolved
            .iter()
            .any(|&s| self.tickets.iter().any(|t| overlap(t.at, s)))
    }

    /// The renderer adds separators only at an insertion seam. Both clients
    /// receive the exact write as one editor delta, including whitespace.
    fn insertion(&self, slot: &Slot, [a, b]: Span, translated: &str) -> (usize, String, String) {
        let (s, t) = (&self.source, &self.target);
        let raw = text(s, [a, b]);
        let before = slot.before.map_or(String::new(), |p| text(s, [p[0], a]));
        let after = slot.after.map_or(String::new(), |p| text(s, [b, p[0]]));
        let continuation = slot.before.is_some() && !before.contains(['\n', '\r']);
        let mut x = if continuation {
            slot.before.unwrap()[1]
        } else {
            slot.at
        };
        let mut prefix = raw[..raw.len() - raw.trim_start_matches(space).len()].to_owned();
        let mut suffix = raw[raw.trim_end_matches(space).len()..].to_owned();
        let left = text(t, [line_start(t, x), x]);
        let right: String = t.chars_at(x).take_while(|&c| !line_break(c)).collect();
        let left_ink = !left.trim_matches(space).is_empty();
        let right_ink = !right.trim_matches(space).is_empty();
        if left_ink && !continuation && !prefix.contains(['\n', '\r']) {
            prefix.insert_str(0, separator(&before))
        }
        if right_ink
            && !suffix.contains(['\n', '\r'])
            && (slot.after.is_none() || after.contains(['\n', '\r']))
        {
            suffix.push_str(separator(&after))
        }
        if t.chars_at(x)
            .take(suffix.chars().count())
            .eq(suffix.chars())
        {
            suffix.clear()
        }
        if let Some(prev) = slot.before.filter(|_| !continuation) {
            let gap = before + &raw[..raw.len() - raw.trim_start_matches(space).len()];
            let have = breaks(&text(t, [prev[1], x])).count() + breaks(&prefix).count();
            let more: String = breaks(&gap[gap.trim_end_matches(space).len()..])
                .take(2)
                .skip(have)
                .collect();
            prefix.insert_str(0, &more);
        }
        if let Some(next) = slot.after {
            let gap = raw[raw.trim_end_matches(space).len()..].to_owned() + &after;
            let have = breaks(&suffix).count() + breaks(&text(t, [x, next[1]])).count();
            suffix.extend(
                breaks(&gap[..gap.len() - gap.trim_start_matches(space).len()])
                    .take(2)
                    .skip(have),
            );
        }
        let word = translated.strip_prefix(' ').unwrap_or(translated);
        if continuation && left_ink && !prefix.contains(['\n', '\r']) {
            let spaced = translated.starts_with(' ')
                || !prefix.is_empty()
                || right.starts_with(space)
                || a > 0 && space(s.char(a - 1));
            prefix = if spaced && !left.ends_with(space) {
                seam(&left, word).into()
            } else {
                String::new()
            };
            if !prefix.is_empty()
                && right.starts_with(space)
                && (!right_ink || right.chars().nth(1).is_some_and(space))
            {
                x += 1;
                prefix.clear()
            }
        }
        if right_ink && !suffix.contains(['\n', '\r']) {
            let spaced = !suffix.is_empty() || b < s.len_chars() && space(s.char(b));
            suffix = if spaced && !right.starts_with(space) {
                seam(word, &right).into()
            } else {
                String::new()
            };
        }
        (x, prefix, suffix)
    }

    fn write(
        &mut self,
        s: Span,
        over: Span,
        written: &str,
        inside: Span,
        refs: Vec<Reference>,
        human: bool,
    ) -> Result<()> {
        let [x, y] = over;
        if !ink(&self.source, s)
            || x > y
            || y > self.target.len_chars()
            || !includes([x, x + written.chars().count()], inside)
            || inside[0] >= inside[1]
        {
            return Err(INVALID.into());
        }
        let id = self
            .slice(s)
            .iter()
            .find(|u| core(&self.source, u.s) == core(&self.source, s))
            .map(|u| u.record.id.clone());
        if x == y
            && self.units.iter().filter_map(|u| u.t).any(|[a, b]| {
                a < x && x < b && ink(&self.target, [a, x]) && ink(&self.target, [x, b])
            })
        {
            return Err(INVALID.into());
        }
        let tickets = self.tickets.clone();
        self.disconnect(
            &[s],
            if x < y {
                std::slice::from_ref(&over)
            } else {
                &[]
            },
            false,
        );
        self.splice(Target, over, written, true, None);
        if !ink(&self.target, inside) {
            return Err(INVALID.into());
        }
        let n = self.units.len();
        self.attach(s, inside, if human { Memory } else { Machine }, refs, None);
        if let Some(id) = id {
            Arc::make_mut(&mut Arc::make_mut(&mut self.units)[n].record).id = id;
        }
        self.fill();
        self.tickets = Arc::new(
            tickets
                .iter()
                .flat_map(|&v| super::edit::remap_ticket(v, s, s[1] - s[0]))
                .collect(),
        );
        Ok(())
    }

    fn spacing<'a>(&self, x: usize, translated: &'a str) -> (&'static str, &'a str) {
        let Some(word) = translated.strip_prefix(' ') else {
            return ("", translated);
        };
        if x == 0 || space(self.target.char(x - 1)) {
            return ("", word);
        }
        (seam(&self.target.char(x - 1).to_string(), word), word)
    }

    /// A draft placement is a read. It consumes no ticket, id or receipt
    /// and never constructs a second manuscript with a pretend translation.
    pub(super) fn preview(&self, range: Span, translated: &str) -> Option<Landing> {
        let [start, end] = range;
        if start >= end {
            return None;
        }
        let ticket = self
            .tickets
            .iter()
            .find(|t| t.sent <= start && end - t.sent <= t.at[1] - t.at[0])?;
        let source = [
            ticket.at[0] + (start - ticket.sent),
            ticket.at[0] + (end - ticket.sent),
        ];
        if !ink(&self.source, source) {
            return None;
        }
        let slot = if let Some(over) = ticket.over {
            if source != ticket.at || self.translation(source).as_deref() != Some(over.as_slice()) {
                return None;
            }
            Slot {
                start: source[0],
                end: source[1],
                at: over[0],
                replace: Some(over),
                before: None,
                after: None,
            }
        } else {
            self.plan(false)
                .pending
                .into_iter()
                .find(|p| includes([p.start, p.end], source))?
        };
        let word = translated.strip_prefix(' ').unwrap_or(translated);
        let (at, prefix, suffix) = if let Some([x, _]) = slot.replace {
            // A partial reply cannot erase the rest of a stale unit.
            if core(&self.source, source) != core(&self.source, [slot.start, slot.end]) {
                return None;
            }
            let (lead, _) = self.spacing(x, translated);
            (x, lead.to_owned(), String::new())
        } else {
            self.insertion(&slot, source, translated)
        };
        let written = format!("{prefix}{word}{suffix}");
        Some(Landing {
            source,
            at,
            over: slot.replace,
            written,
            prefix,
            suffix,
        })
    }

    pub(super) fn land(
        &mut self,
        range: Span,
        sent: &str,
        translated: &str,
        refs: Vec<Reference>,
        human: bool,
    ) -> Option<Landing> {
        if translated.trim_matches(space).is_empty() {
            return None;
        }
        let place = self.preview(range, translated)?;
        let [a, b] = place.source;
        if self.source.slice(a..b) != sent {
            return None;
        }
        let first = place.at + place.prefix.chars().count();
        let word = translated.strip_prefix(' ').unwrap_or(translated);
        self.write(
            place.source,
            place.over.unwrap_or([place.at, place.at]),
            &place.written,
            [first, first + word.chars().count()],
            refs,
            human,
        )
        .ok()?;
        Some(place)
    }
}

/// One transaction for all memory matches. The source order of the choices
/// need not be their target order. Return only the replacements, ascending
/// in the original target, so both editors can follow the very same ranges.
impl Document {
    pub(super) fn reuse(
        &mut self,
        matches: Vec<(Span, Option<Span>, String)>,
    ) -> Result<Vec<(usize, usize, String)>> {
        if matches.is_empty() {
            return Err(INVALID.into());
        }
        let plan = matches
            .iter()
            .any(|(_, t, _)| t.is_none())
            .then(|| self.plan(false));
        let mut ready = Vec::with_capacity(matches.len());
        let mut sources = Vec::with_capacity(matches.len());
        let mut prev = 0;
        for &(s, t, ref value) in &matches {
            let word = value.trim_matches(space);
            if s[0] < prev || core(&self.source, s) != Some(s) || word.is_empty() {
                return Err(INVALID.into());
            }
            let slot = match t {
                Some(t)
                    if self.slice(s).iter().all(Unit::trust)
                        && self.translation(s).as_deref() == Some(t.as_slice()) =>
                {
                    None
                }
                Some(_) => return Err(INVALID.into()),
                None => Some(
                    plan.as_ref()
                        .and_then(|p| p.insertion_slot(s))
                        .ok_or(INVALID)?,
                ),
            };
            ready.push((s, t, word, slot));
            sources.push(s);
            prev = s[1];
        }

        // Resolve every insertion against its actual neighbours. Work in
        // target order so a later change never moves an earlier translation.
        let size = self.target.len_chars();
        ready.sort_by_key(|&(_, t, _, slot)| {
            t.unwrap_or_else(|| [slot.and_then(|p| p.after).map_or(size, |r| r[1]); 2])
        });
        let mut added: Vec<Unit> = Vec::with_capacity(ready.len());
        let mut edits: Vec<[usize; 3]> = vec![];
        let mut blank = (!ink(&self.target, whole(&self.target))).then(String::new);
        let (mut old, mut live) = (0usize, 0usize);
        let mut previous_gap = None;
        for (s, t, word, slot) in ready {
            let pos = |x: usize| x.checked_sub(old).map(|p| live + p).ok_or(INVALID);
            let key = slot.map(|p| (p.before, p.after));
            let len = word.chars().count();
            let from = if let Some(body) = &mut blank {
                if let Some(prev) = added.last() {
                    let gap = text(&self.source, [prev.s[1], s[0]]);
                    let line: String = breaks(&gap[gap.trim_end_matches(space).len()..])
                        .take(2)
                        .collect();
                    let join = if line.is_empty() && gap.chars().any(space) {
                        seam(body, word)
                    } else {
                        line.as_str()
                    };
                    body.push_str(join);
                    live += join.chars().count();
                }
                body.push_str(word);
                live += len;
                live - len
            } else {
                let ([x, y], prefix, suffix) = if let Some([a, b]) = t {
                    ([pos(a)?, pos(b)?], String::new(), String::new())
                } else {
                    let mut gap = slot.ok_or(INVALID)?.clone();
                    if previous_gap == key {
                        let u = added.last().ok_or(INVALID)?;
                        gap.before = Some([u.s[1], u.t.ok_or(INVALID)?[1]]);
                    } else if let Some(p) = &mut gap.before {
                        p[1] = pos(p[1])?;
                    }
                    if let Some(p) = &mut gap.after {
                        p[1] = pos(p[1])?;
                    }
                    gap.at = self.gap_at(gap.end, gap.before, gap.after);
                    let (x, pre, post) = self.insertion(&gap, s, word);
                    ([x, x], pre, post)
                };
                let written = format!("{prefix}{word}{suffix}");
                let count = written.chars().count();
                if x < live || x == live && x == y && previous_gap == key {
                    // The last insertion may have included the separator
                    // after this one. Both belong to the same old position.
                    if x != y
                        || previous_gap != key
                        || x < added.last().ok_or(INVALID)?.t.ok_or(INVALID)?[1]
                    {
                        return Err(INVALID.into());
                    }
                    edits.last_mut().ok_or(INVALID)?[2] += count;
                    live += count;
                } else {
                    let a = old + (x - live);
                    old = a + (y - x);
                    edits.push([a, old, count]);
                    live = x + count;
                }
                if x < y {
                    self.target.remove(x..y);
                }
                self.target.insert(x, &written);
                x + prefix.chars().count()
            };
            let mut u = self.session.unit(s, Some([from, from + len]), Memory);
            if let Some(old) = self
                .slice(s)
                .first()
                .filter(|u| core(&self.source, u.s) == Some(s))
            {
                Arc::make_mut(&mut u.record).id = old.record.id.clone();
            }
            added.push(u);
            previous_gap = key;
        }
        if let Some(body) = blank {
            self.inferred = false;
            self.target = Rope::from_str(&body);
            edits.push([0, size, live]);
        }
        let changes = review::Changes::new(edits)?;
        self.disconnect(&sources, &[], false);
        for u in Arc::make_mut(&mut self.units) {
            if let Some(t) = u.t {
                u.t = Some(changes.untouched(t).ok_or(INVALID)?);
            }
        }
        let shift = |r: &mut Span| {
            let Some(next) = changes.untouched(*r) else {
                return false;
            };
            *r = next;
            true
        };
        Arc::make_mut(&mut self.orphans).retain_mut(shift);
        Arc::make_mut(&mut self.detached).retain_mut(|e| shift(&mut e.range));
        Arc::make_mut(&mut self.units).extend(added);
        self.fill();
        Ok(changes
            .0
            .into_iter()
            .map(|[a, b, x, y]| (a, b, text(&self.target, [x, y])))
            .collect())
    }
}
