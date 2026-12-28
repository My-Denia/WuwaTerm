use super::*;

#[derive(Serialize)]
pub(super) struct Notice {
    kind: &'static str,
    first: usize,
    last: usize,
}

#[derive(Serialize)]
pub(super) struct Short {
    paragraphs: Vec<Span>,
    translated: usize,
    #[serde(skip)]
    target: Vec<Span>,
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
    short: Vec<Short>,
    unresolved: Vec<Span>,
    proposed: Vec<Pair>,
    omitted: Vec<Span>,
}

impl Plan {
    pub(super) fn allows(&self, s: Span) -> bool {
        let i = self.pending.partition_point(|p| p.end <= s[0]);
        self.pending
            .get(i)
            .is_some_and(|p| p.replace.is_none() && includes([p.start, p.end], s))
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
    fn gaps(&self, s: Span, t: Span) -> (Vec<Span>, Vec<Span>) {
        let src = rows(&self.source, s, true);
        let multi = src
            .iter()
            .any(|&[a, b]| self.source.slice(a..b).chars().any(line_break));
        let mut written = rows(
            &self.target,
            t,
            multi
                || src.len() != rows(&self.source, s, false).len()
                || breaks(&text(&self.source, s)).count() > src.len().saturating_sub(1),
        );
        if multi
            && written.len() > 1
            && written.len() == rows(&self.target, t, false).len()
            && breaks(&text(&self.target, t)).count() == written.len() - 1
        {
            written = vec![[written[0][0], written.last().unwrap()[1]]];
        }
        (src, written)
    }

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
                let (src, tgt) = self.gaps(range, written);
                let kind = if foreign || self.orphans.iter().any(|&o| overlap(o, written)) {
                    "ambiguous"
                } else if src.len() > tgt.len() {
                    plan.short.push(Short {
                        paragraphs: src,
                        translated: tgt.len(),
                        target: tgt,
                    });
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
        let mut at = if after.is_none() {
            hi
        } else {
            lo.max(line_start(t, hi))
        };
        if let Some(next) = after {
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
        }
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

    fn done_row(&self, source: Span, target: Span, group: &[Unit]) -> Done {
        let human = group.iter().any(Unit::human);
        let rendered = text(&self.target, target).trim_matches(space).to_owned();
        let mut baseline = None;
        if human {
            let mut draft = String::new();
            let mut at = target[0];
            for u in group {
                let Some(r) = u.t else { continue };
                if r[0] >= at {
                    draft.push_str(&text(&self.target, [at, r[0]]))
                }
                if let Some(old) = &u.record.draft {
                    draft.push_str(old)
                } else if u.record.origin == Machine {
                    draft.push_str(&text(&self.target, r))
                } else {
                    draft.clear();
                    break;
                }
                at = r[1];
            }
            let b = draft.trim_matches(space);
            if !b.is_empty() && b != rendered {
                baseline = Some(b.into())
            }
        }
        let mut refs = vec![];
        for u in group.iter().filter(|u| u.trust()) {
            for r in &u.record.refs {
                if !refs.contains(r) {
                    refs.push(r.clone())
                }
            }
        }
        Done {
            start: source[0],
            end: source[1],
            origin: if human { "human" } else { "machine" },
            target: rendered,
            baseline,
            refs,
        }
    }

    pub(super) fn segments(&self, pairs: Vec<Pair>) -> Vec<Done> {
        pairs
            .into_iter()
            .filter_map(|p| {
                let s = p.source.present(&self.source)?;
                let t = p.target?.present(&self.target)?;
                let group = self.slice(s);
                if !group.iter().all(Unit::trust)
                    || self.translation(s).as_deref() != Some(t.as_slice())
                {
                    return None;
                }
                Some(self.done_row(s, t, group))
            })
            .collect()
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
                    plan.done
                        .push(self.done_row(unit.s, [x, y], &items[i..end]));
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

    pub(super) fn answer(&mut self, start: usize, count: usize) -> Result<()> {
        for short in self.plan(false).short {
            let src = short.paragraphs;
            let Some(first) = src.iter().position(|r| r[0] == start) else {
                continue;
            };
            if first > short.translated || count == 0 {
                return Err(INVALID.into());
            }
            let all = src.len() - short.translated;
            let n = if first == short.translated {
                all
            } else {
                all.min(count)
            };
            let take = if n == all {
                short.translated
            } else {
                first + 1
            };
            let pairs = short
                .target
                .into_iter()
                .take(take)
                .enumerate()
                .map(|(i, t)| Pair {
                    source: src[if i < first { i } else { i + n }].into(),
                    target: Some(t.into()),
                })
                .collect();
            return self.align(pairs, "confirm");
        }
        Err(INVALID.into())
    }
    // A reply may land on exactly one dispatched range or part of it.
    // A broader pending gap is not authority to fill neighbouring cells.
    pub(super) fn mark(&mut self, ranges: Option<Vec<Span>>) -> Result<()> {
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
                tickets.push(Ticket { at, sent: at[0] });
                end = at[1];
            }
        } else {
            tickets.extend(pending.iter().map(|p| Ticket {
                at: [p.start, p.end],
                sent: p.start,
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

    pub(super) fn write(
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

    pub(super) fn spacing<'a>(&self, x: usize, translated: &'a str) -> (&'static str, &'a str) {
        let Some(word) = translated.strip_prefix(' ') else {
            return ("", translated);
        };
        if x == 0 || space(self.target.char(x - 1)) {
            return ("", word);
        }
        (seam(&self.target.char(x - 1).to_string(), word), word)
    }

    pub(super) fn land(
        &mut self,
        range: Span,
        sent: &str,
        translated: &str,
        refs: Vec<Reference>,
        human: bool,
    ) -> Option<Landing> {
        let [start, end] = range;
        if start >= end || translated.trim_matches(space).is_empty() {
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
        if !ink(&self.source, source) || text(&self.source, source) != sent {
            return None;
        }
        let slot = self
            .plan(false)
            .pending
            .into_iter()
            .find(|p| includes([p.start, p.end], source))?;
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
        let first = at + prefix.chars().count();
        self.write(
            source,
            slot.replace.unwrap_or([at, at]),
            &written,
            [first, first + word.chars().count()],
            refs,
            human,
        )
        .ok()?;
        Some(Landing {
            source,
            at,
            over: slot.replace,
            written,
            prefix,
            suffix,
        })
    }
}

/// All memory writes are a single transaction. A missing target permits
/// insertion only, never replacement. A replacement must name the exact
/// live target of a closed, current set of units. Ranges on a returned
/// write refer to the text just before that write, in source order.
impl Document {
    pub(super) fn reuse(
        &mut self,
        matches: Vec<(Span, Option<Span>, String)>,
    ) -> Result<Vec<Landing>> {
        if matches.is_empty() {
            return Err(INVALID.into());
        }
        let mut writes = Vec::with_capacity(matches.len());
        let plan = self.plan(false);
        let mut prev = 0;
        let mut sources = Vec::with_capacity(matches.len());
        for &(s, t, ref word) in &matches {
            if s[0] < prev
                || core(&self.source, s) != Some(s)
                || word.trim_matches(space).is_empty()
            {
                return Err(INVALID.into());
            }
            let valid = match t {
                Some(t) => {
                    self.slice(s).iter().all(Unit::trust)
                        && self.translation(s).as_deref() == Some(t.as_slice())
                }
                None => plan.allows(s),
            };
            if !valid {
                return Err(INVALID.into());
            }
            sources.push(s);
            prev = s[1];
        }
        // Prefilling an empty manuscript (including partial reuse) needs
        // no per-match replanning or shifting of later target positions.
        if !ink(&self.target, whole(&self.target)) {
            let ids: Vec<_> = sources
                .iter()
                .map(|&s| {
                    self.slice(s)
                        .first()
                        .filter(|u| core(&self.source, u.s) == Some(s))
                        .map(|u| u.record.id.clone())
                })
                .collect();
            let mut target = String::new();
            let mut at = 0;
            let mut previous = None;
            for (source, _, value) in matches {
                let word = value.trim_matches(space);
                let prefix = if let Some(last) = previous {
                    let gap = text(&self.source, [last, source[0]]);
                    let line: String = breaks(&gap[gap.trim_end_matches(space).len()..])
                        .take(2)
                        .collect();
                    if line.is_empty() && gap.chars().any(space) {
                        seam(&target, word).into()
                    } else {
                        line
                    }
                } else {
                    String::new()
                };
                let written = format!("{prefix}{word}");
                target.push_str(&written);
                let over = (at == 0 && self.target.len_chars() != 0).then(|| whole(&self.target));
                writes.push(Landing {
                    source,
                    at,
                    over,
                    written,
                    prefix,
                    suffix: String::new(),
                });
                at += writes.last().unwrap().written.chars().count();
                previous = Some(source[1]);
            }
            self.disconnect(&sources, &[], false);
            self.target = Rope::from_str(&target);
            self.detached = Arc::default();
            self.inferred = false;
            for (r, id) in writes.iter().zip(ids) {
                let t = [
                    r.at + r.prefix.chars().count(),
                    r.at + r.written.chars().count(),
                ];
                let mut u = self.session.unit(r.source, Some(t), Memory);
                if let Some(id) = id {
                    Arc::make_mut(&mut u.record).id = id
                }
                Arc::make_mut(&mut self.units).push(u);
            }
            self.fill();
        } else {
            self.mark(None)?;
            for (source, over, value) in matches {
                let word = value.trim_matches(space);
                if over.is_some() {
                    let [a, b]: Span = self
                        .translation(source)
                        .ok_or(INVALID)?
                        .try_into()
                        .map_err(|_| INVALID)?;
                    self.write(
                        source,
                        [a, b],
                        word,
                        [a, a + word.chars().count()],
                        vec![],
                        true,
                    )?;
                    writes.push(Landing {
                        source,
                        at: a,
                        over: Some([a, b]),
                        written: word.to_owned(),
                        prefix: String::new(),
                        suffix: String::new(),
                    });
                } else {
                    let sent = text(&self.source, source);
                    let r = self
                        .land(source, &sent, word, vec![], true)
                        .ok_or(INVALID)?;
                    if r.over.is_some() {
                        return Err(INVALID.into());
                    }
                    writes.push(r)
                }
            }
            self.tickets = Arc::default();
        }
        Ok(writes)
    }
}
