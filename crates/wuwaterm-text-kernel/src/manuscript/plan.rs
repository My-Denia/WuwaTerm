use super::*;

#[derive(Clone, Serialize)]
pub struct Notice {
    pub first: usize,
    pub kind: &'static str,
    pub last: usize,
}

#[derive(Clone, Serialize)]
pub struct Overview {
    pub insert: bool,
    pub notices: Vec<Notice>,
    pub omitted: usize,
    pub proposed: usize,
    pub replace: bool,
    pub unresolved: usize,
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

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum View {
    Slots,
    Overview,
    Layout,
    Full,
}
#[derive(Default, Serialize)]
pub(super) struct Plan {
    #[serde(skip)]
    proposal_count: usize,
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
    pub(super) source: Span,
    pub(super) at: usize,
    pub(super) over: Option<Span>,
    pub(super) written: String,
    pub(super) prefix: String,
    pub(super) suffix: String,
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

// Only intrinsic facts belong to a delivery's record. Its neighbours can
// change when the reader moves a passage or reopens an older draft.
#[derive(Clone, Copy, Debug)]
pub(super) enum AnswerShape {
    Original,
    MoreLines,
    Other,
}

#[derive(Clone, Copy, Debug)]
pub(super) struct DeliveryCheck {
    pub index: usize,
    pub repeat: Option<Span>,
}

const MIN_LETTERS: usize = 32;

fn nonempty_lines(part: ropey::RopeSlice<'_>) -> usize {
    part.lines()
        .filter(|line| line.chars().any(|c| !space(c)))
        .count()
}

// An exact, whole line at the end of the earlier delivery. Return the
// corresponding range in the new one, without copying either passage.
fn repeated_tail(body: &Rope, before: Span, [start, end]: Span) -> Option<Span> {
    let [lo, hi] = core(body, before)?;
    let [a, b] = core(body, [line_start(body, hi - 1).max(lo), hi])?;
    let tail = body.slice(a..b);
    let mut at = start;
    for line in body.slice(start..end).lines() {
        let first = at;
        at += line.len_chars();
        if line.len_chars() >= tail.len_chars()
            && let Some([x, y]) = core(body, [first, at])
            && body.slice(x..y) == tail
        {
            return Some([x, y]);
        }
    }
    None
}

#[cfg(test)]
thread_local! {
    pub(super) static FULL_WORK_SCANS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
    pub(super) static SUMMARY_BUILDS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
}

#[derive(Clone, Debug)]
pub(super) struct UnlinkedGap {
    pub(super) start: usize,
    pub(super) end: usize,
    pub(super) pending: usize,
    pub(super) ready: usize,
}

#[derive(Clone, Debug, Default)]
pub(super) struct Summary {
    pub(super) candidates: Vec<usize>,
    pub(super) gaps: Vec<UnlinkedGap>,
}

// One decision per linked unit or contiguous unpaired region. The action
// bar can stop at the first safe write without asking for any translations,
// proposals, warnings or insertion coordinates.
enum Work {
    Done,
    Replace,
    Omit,
    Review(&'static str),
    Compare(Span),
    Insert(Option<Span>, Option<Span>),
}

impl Document {
    fn work(&self) -> impl Iterator<Item = (usize, Span, Work)> + '_ {
        #[cfg(test)]
        FULL_WORK_SCANS.with(|n| n.set(n.get() + 1));
        let (s, t) = (&self.source, &self.target);
        let (mut i, mut gap_end, mut contested) = (0, 0, false);
        let mut previous: Option<(Span, usize)> = None;
        std::iter::from_fn(move || {
            let first = i;
            if first >= self.units.len() {
                return None;
            }
            let u = self.at(first);
            i += 1;
            if let Some([_, y]) = u.t {
                previous = Some((u.s, y));
                let w = if !u.stale() {
                    Work::Done
                } else if u.record.origin == Machine && !u.protected() {
                    Work::Replace
                } else {
                    Work::Review("rewrite")
                };
                return Some((first, u.s, w));
            }
            let origin = u.record.origin;
            if origin == Omitted {
                return Some((first, u.s, Work::Omit));
            }
            while i < self.units.len() && self.at(i).record.origin == origin {
                i += 1
            }
            let span = [u.s[0], self.at(i - 1).s[1]];
            if gap_end <= first {
                gap_end = i;
                while gap_end < self.units.len() && self.at(gap_end).t.is_none() {
                    gap_end += 1
                }
                // Two disconnected gaps cannot both propose the same target.
                let mut last = None;
                contested = (first..gap_end)
                    .filter(|&j| {
                        let origin = self.at(j).record.origin;
                        last.replace(origin) != Some(origin) && matches!(origin, Pending | Doubt)
                    })
                    .take(2)
                    .count()
                    > 1;
            }
            let before = previous.map(|(source, y)| [core(s, source).unwrap()[1], y]);
            let after = (gap_end < self.units.len()).then(|| {
                let u = self.at(gap_end);
                [core(s, u.s).unwrap()[0], core(t, u.t.unwrap()).unwrap()[0]]
            });
            let lo = before.map_or(0, |p| p[1]);
            let hi = after.map_or(t.len_chars(), |p| p[1]);
            let w = if origin == Doubt || contested && origin == Pending && ink(t, [lo, hi]) {
                Work::Review("ambiguous")
            } else if lo > hi
                || before.zip(after).is_some_and(|(l, r)| {
                    s.slice(l[0]..r[0]).chars().any(line_break)
                        && !t.slice(lo..hi).chars().any(line_break)
                })
            {
                Work::Review("blocked")
            } else if origin != Ready && ink(t, [lo, hi]) {
                Work::Compare([lo, hi])
            } else {
                Work::Insert(before, after)
            };
            Some((first, span, w))
        })
    }

    pub(super) fn summary_candidate(&self, unit: &Unit) -> bool {
        unit.t.is_some() && (unit.stale() || !matches!(self.answer_shape(unit), AnswerShape::Other))
    }

    pub(super) fn build_summary(&self) -> Summary {
        #[cfg(test)]
        SUMMARY_BUILDS.with(|n| n.set(n.get() + 1));
        let mut candidates = Vec::new();
        let mut gaps = Vec::new();
        let mut gap: Option<UnlinkedGap> = None;
        for i in 0..self.units.len() {
            let u = self.at(i);
            if u.t.is_some() {
                if let Some(g) = gap.take()
                    && (g.pending > 0 || g.ready > 0)
                {
                    gaps.push(g);
                }
                if self.summary_candidate(&u) {
                    candidates.push(i);
                }
            } else {
                let g = gap.get_or_insert(UnlinkedGap {
                    start: i,
                    end: i,
                    pending: 0,
                    ready: 0,
                });
                g.end = i + 1;
                match u.record.origin {
                    Pending => g.pending += 1,
                    Ready => g.ready += 1,
                    _ => {}
                }
            }
        }
        if let Some(g) = gap
            && (g.pending > 0 || g.ready > 0)
        {
            gaps.push(g);
        }
        Summary { candidates, gaps }
    }

    fn unlinked_gap_state(
        &self,
        prev_linked: Option<usize>,
        next_linked: Option<usize>,
    ) -> (Span, bool) {
        let (s, t) = (&self.source, &self.target);
        let before = prev_linked.map(|prev| {
            let u = self.at(prev);
            [core(s, u.s).unwrap()[1], u.t.unwrap()[1]]
        });
        let after = next_linked.map(|next| {
            let u = self.at(next);
            [core(s, u.s).unwrap()[0], core(t, u.t.unwrap()).unwrap()[0]]
        });
        let lo = before.map_or(0, |p| p[1]);
        let hi = after.map_or(t.len_chars(), |p| p[1]);
        let blocked = lo > hi
            || before.zip(after).is_some_and(|(l, r)| {
                s.slice(l[0]..r[0]).chars().any(line_break)
                    && !t.slice(lo..hi).chars().any(line_break)
            });
        ([lo, hi], blocked)
    }

    pub(super) fn unit_fillable(
        &self,
        index: usize,
        prev_linked: Option<usize>,
        next_linked: Option<usize>,
    ) -> bool {
        let u = self.at(index);
        if u.t.is_some() || matches!(u.record.origin, Omitted | Doubt) {
            return false;
        }
        let ([lo, hi], blocked) = self.unlinked_gap_state(prev_linked, next_linked);
        !blocked && (u.record.origin == Ready || !ink(&self.target, [lo, hi]))
    }

    fn answer_shape(&self, unit: &Unit) -> AnswerShape {
        let Some([x, y]) = unit.t else {
            return AnswerShape::Other;
        };
        if unit.record.origin != Machine || unit.protected() || y - x < MIN_LETTERS {
            return AnswerShape::Other;
        }
        *unit.record.answer.get_or_init(|| {
            let source = self.source.slice(unit.s[0]..unit.s[1]);
            let target = self.target.slice(x..y);
            let letters = |c: &char| c.is_alphabetic();
            let mut count = 0;
            if source
                .chars()
                .filter(letters)
                .inspect(|_| count += 1)
                .eq(target.chars().filter(letters))
                && count >= MIN_LETTERS
            {
                AnswerShape::Original
            } else if target.len_lines() > 1 && nonempty_lines(target) > nonempty_lines(source) {
                AnswerShape::MoreLines
            } else {
                AnswerShape::Other
            }
        })
    }

    // A check never schedules work or changes what the reader receives.
    fn delivery_check(&self, index: usize) -> Option<DeliveryCheck> {
        let unit = self.at(index);
        let [x, y] = unit.t?;
        match self.answer_shape(&unit) {
            AnswerShape::Other => None,
            AnswerShape::Original => Some(DeliveryCheck {
                index,
                repeat: None,
            }),
            AnswerShape::MoreLines => {
                let prior = self.at(index.checked_sub(1)?);
                let previous = prior.t?;
                if prior.record.origin != Machine
                    || !prior.trust()
                    || previous[1] > x
                    || ink(&self.target, [previous[1], x])
                {
                    return None;
                }
                let [a, b] = repeated_tail(&self.target, previous, [x, y])?;
                if self
                    .target
                    .slice(a..b)
                    .chars()
                    .filter(|c| c.is_alphabetic())
                    .take(MIN_LETTERS)
                    .count()
                    < MIN_LETTERS
                    || repeated_tail(&self.source, prior.s, unit.s).is_some()
                {
                    return None;
                }
                Some(DeliveryCheck {
                    index,
                    repeat: Some([a, b]),
                })
            }
        }
    }

    #[cfg(test)]
    pub(super) fn progress(&self) -> (bool, bool, Option<DeliveryCheck>) {
        let mut pending = false;
        let mut check = None;
        for (i, _, work) in self.work() {
            match work {
                Work::Done if check.is_none() => check = self.delivery_check(i),
                Work::Done | Work::Omit => (),
                // A real vacancy still takes precedence. The review must
                // never start another request or block an atomic writeback.
                Work::Replace | Work::Insert(..) => return (true, true, None),
                Work::Compare(_) | Work::Review(_) => pending = true,
            }
        }
        (pending, false, check)
    }

    pub(super) fn progress_from_summary(
        &self,
        summary: &Summary,
        has_doubt: bool,
    ) -> (bool, bool, Option<DeliveryCheck>) {
        let mut pending = has_doubt;
        let mut check = None;
        for &i in &summary.candidates {
            let u = self.at(i);
            if u.stale() {
                if u.record.origin == Machine && !u.protected() {
                    return (true, true, None);
                }
                pending = true;
            } else if check.is_none() {
                check = self.delivery_check(i);
            }
        }
        for gap in &summary.gaps {
            let prev_linked = gap.start.checked_sub(1);
            let next_linked = (gap.end < self.units.len()).then_some(gap.end);
            let ([lo, hi], blocked) = self.unlinked_gap_state(prev_linked, next_linked);
            if !blocked && (gap.ready > 0 || (gap.pending > 0 && !ink(&self.target, [lo, hi]))) {
                return (true, true, None);
            }
            pending = true;
        }
        (pending, false, check)
    }

    // Only the pairing view and the full plan need candidate coordinates.
    fn compare(&self, plan: &mut Plan, range: Span, free: Span, pairs: bool) -> &'static str {
        let written = core(&self.target, free).unwrap();
        let pos = self.partition(Target, |span| span[1] <= written[0]);
        let target_overlap = self
            .target_index()
            .order
            .get(pos)
            .is_some_and(|&i| overlap(self.at(i).t.unwrap(), written));
        if target_overlap || self.orphans.iter().any(|&o| overlap(o, written)) {
            return "ambiguous";
        }
        let src = self.range(range);
        let tgt = rows(&self.target, written, true);
        match src.len().cmp(&tgt.len()) {
            std::cmp::Ordering::Greater => "short",
            std::cmp::Ordering::Less => "align",
            std::cmp::Ordering::Equal => {
                plan.proposal_count += src.len();
                if pairs {
                    plan.proposed.extend(src.zip(tgt).map(|(i, target)| Pair {
                        source: core(&self.source, self.at(i).s).unwrap().into(),
                        target: Some(target.into()),
                    }));
                }
                "counted"
            }
        }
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

    // Binding queries, editing, preview and actual delivery all follow work().
    // Only dispatch needs the text of completed translations and their evidence.

    pub(super) fn plan(&self, view: View) -> Plan {
        let mut plan = Plan::default();
        let describe = matches!(view, View::Overview | View::Full);
        let s = &self.source;
        let mut floor = 0;
        let mut first_done = None;
        for (i, span, work) in self.work() {
            let unit = self.at(i);
            if let Some([x, y]) = unit.t {
                if describe && x < floor {
                    warn(&mut plan, s, span, "order")
                }
                floor = floor.max(y);
            }
            let start = || {
                if i == 0 {
                    0
                } else {
                    self.at(i - 1).s[1].max(line_start(s, span[0]))
                }
            };
            let kind = match work {
                Work::Done => {
                    first_done.get_or_insert(span);
                    if view == View::Full {
                        plan.done.push(self.done_row(&unit, unit.t.unwrap()));
                    }
                    continue;
                }
                Work::Omit => {
                    plan.omitted.push(span);
                    continue;
                }
                Work::Replace => {
                    let over = core(&self.target, unit.t.unwrap()).unwrap();
                    plan.pending.push(Slot {
                        start: start(),
                        end: span[1],
                        at: over[0],
                        replace: Some(over),
                        before: None,
                        after: None,
                    });
                    "changed"
                }
                Work::Insert(before, after) => {
                    let b = span[1];
                    plan.pending.push(Slot {
                        start: start(),
                        end: if ink(s, [b, s.len_chars()]) {
                            b
                        } else {
                            s.len_chars()
                        },
                        at: self.gap_at(b, before, after),
                        replace: None,
                        before,
                        after,
                    });
                    continue;
                }
                Work::Review(kind) => {
                    plan.unresolved.push(span);
                    kind
                }
                Work::Compare(free) => {
                    plan.unresolved.push(span);
                    if view == View::Slots {
                        continue;
                    }
                    self.compare(&mut plan, span, free, view != View::Overview)
                }
            };
            if describe {
                warn(&mut plan, s, span, kind)
            }
        }
        if describe
            && !self.orphans.is_empty()
            && let Some(span) = first_done
        {
            warn(&mut plan, s, span, "mismatch")
        }
        plan
    }

    pub(super) fn overview(&self) -> Overview {
        let p = self.plan(View::Overview);
        Overview {
            notices: p.notices,
            unresolved: p.unresolved.len(),
            omitted: p.omitted.len(),
            proposed: p.proposal_count,
            insert: p.pending.iter().any(|slot| slot.replace.is_none()),
            replace: p.pending.iter().any(|slot| slot.replace.is_some()),
        }
    }

    // File slots and TM prefills need separate replies. Plain prose may
    // still be translated together, then kept as one bilingual unit.
    pub(super) fn detailed_plan(&self, split: bool) -> Plan {
        let mut plan = self.plan(View::Full);
        if split || self.iter().any(|u| u.record.origin == Memory) {
            for slot in std::mem::take(&mut plan.pending) {
                let units = self.range([slot.start, slot.end]);
                if slot.replace.is_some() || units.len() < 2 {
                    plan.pending.push(slot);
                    continue;
                }
                let mut start = slot.start;
                for i in units.start + 1..units.end {
                    plan.pending.push(Slot {
                        start,
                        end: self.at(i - 1).s[1],
                        ..slot.clone()
                    });
                    start = self.at(i).s[0];
                }
                plan.pending.push(Slot { start, ..slot });
            }
        }
        plan
    }

    // A reply may land on exactly one dispatched range or part of it.
    // A broader pending gap is not authority to fill neighbouring cells.
    pub(super) fn dispatch(
        &self,
        ranges: Option<Vec<Span>>,
        over: Option<Span>,
    ) -> Result<Vec<Ticket>> {
        if let Some(dest) = over {
            let Some(&[at]) = ranges.as_deref() else {
                return Err(INVALID.into());
            };
            if self.translation(at).as_deref() != Some(dest.as_slice()) {
                return Err(INVALID.into());
            }
            return Ok(vec![Ticket {
                at,
                sent: at[0],
                over,
            }]);
        }
        let pending = self.plan(View::Slots).pending;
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
        Ok(tickets)
    }
    pub(super) fn asked(&self) -> bool {
        !self.tickets.is_empty()
            && self
                .plan(View::Slots)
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
        // Core may include the space at an inline cut in the *left*
        // receipt. At the open end there is no right word yet. Let its
        // landing choose the seam from the source, just as when the space
        // belongs to the right receipt. Otherwise an unused space can
        // travel past every later insertion, even onto the next line.
        if x == t.len_chars()
            && b < slot.end
            && !space(s.char(b))
            && suffix.bytes().all(|c| c == b' ')
        {
            suffix.clear()
        }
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
        self.splice(Target, over, written, None, None);
        if !ink(&self.target, inside) {
            return Err(INVALID.into());
        }
        let n = self.units.len();
        self.attach(s, inside, if human { Memory } else { Machine }, refs, None);
        if let Some(id) = id {
            Arc::make_mut(&mut Arc::make_mut(&mut self.units)[n].record).id = id;
        }
        self.fill();
        self.invalidate_caches();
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
            self.plan(View::Slots)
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
            .then(|| self.plan(View::Slots));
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
        self.invalidate_body_digest();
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
        self.invalidate_caches();
        Ok(changes
            .0
            .into_iter()
            .map(|[a, b, x, y]| (a, b, text(&self.target, [x, y])))
            .collect())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn machine_doc(source: &str, target: &str) -> Document {
        let mut doc = Document::empty("1".repeat(32), source.into(), target.into()).unwrap();
        let s_len = source.chars().count();
        let t_len = target.chars().count();
        doc.attach([0, s_len], [0, t_len], Machine, vec![], None);
        doc
    }

    #[test]
    fn original_answer_shape_requires_at_least_min_letters_alphabetic_chars() {
        let short = "A".repeat(MIN_LETTERS - 1);
        let doc_short = machine_doc(&short, &short);
        assert!(matches!(
            doc_short.answer_shape(&doc_short.at(0)),
            AnswerShape::Other
        ));
        assert!(doc_short.delivery_check(0).is_none());

        // 31 letters + non-alphabetic padding passes `y - x >= MIN_LETTERS`
        // (37 >= 32) but must still fail the alphabetic count check.
        let padded_below = format!("{short} 12345");
        let doc_below = machine_doc(&padded_below, &padded_below);
        assert!(matches!(
            doc_below.answer_shape(&doc_below.at(0)),
            AnswerShape::Other
        ));
        assert!(doc_below.delivery_check(0).is_none());

        let exact = format!("{} 12345", "A".repeat(MIN_LETTERS));
        let doc_exact = machine_doc(&exact, &exact);
        assert!(matches!(
            doc_exact.answer_shape(&doc_exact.at(0)),
            AnswerShape::Original
        ));
        let check = doc_exact.delivery_check(0).unwrap();
        assert_eq!(check.index, 0);
        assert_eq!(check.repeat, None);
    }

    #[test]
    fn compare_target_overlap_matches_linear_scan_across_gaps_and_crossings() {
        // Adjacent non-overlapping linked targets around an unpaired gap must NOT
        // be mistaken for an overlap (boundary [0, 3] vs [3, 6] vs [6, 9]).
        let mut adjacent = ManuscriptSession::reopen(
            &"1".repeat(32),
            "一 二 三",
            "AAABBBCCC",
            Some(vec![([0, 1], Some([0, 3])), ([4, 5], Some([6, 9]))]),
            vec![],
        )
        .unwrap();
        let adj_overview = adjacent.overview().clone();
        assert_eq!(adj_overview.proposed, 1);
        assert_eq!(adj_overview.unresolved, 1);
        assert!(adj_overview.notices.iter().all(|n| n.kind != "ambiguous"));

        // Edit Target inside unit 0 so gaps[Target] is non-zero, then compare with fresh.
        adjacent
            .edit(Edit::text(Target, 1, 1, "x".into()), false)
            .unwrap();
        let fresh_adj = ManuscriptSession::from_document(adjacent.materialized_doc());
        assert_eq!(json!(adjacent.overview()), json!(fresh_adj.overview()));
        assert_eq!(
            adjacent.plan(false).unwrap(),
            fresh_adj.plan(false).unwrap()
        );

        // Multiple unpaired gaps with loose target text (counted, short, align).
        let multi = ManuscriptSession::reopen(
            &"2".repeat(32),
            "一\n\n二\n\n三\n\n四\n\n五\n\n六\n\n七",
            "One\n\nTwo\n\nThree\n\nFourA\n\nFourB\n\nFive\n\nSeven",
            Some(vec![
                ([0, 1], Some([0, 3])),
                ([6, 7], Some([10, 15])),
                ([12, 13], Some([31, 35])),
                ([18, 19], Some([37, 42])),
            ]),
            vec![],
        )
        .unwrap();
        let multi_ov = multi.overview();
        assert_eq!(multi_ov.proposed, 1);
        assert!(multi_ov.notices.iter().any(|n| n.kind == "align"));

        // Crossed linked target strictly inside an unpaired gap's written target range
        // must be flagged "ambiguous" with 0 proposals.
        let mut crossed = ManuscriptSession::reopen(
            &"3".repeat(32),
            "甲\n\n乙\n\n丙\n\n丁",
            "AA\n\nxx\n\nBB\n\nyy\n\nCC",
            Some(vec![
                ([0, 1], Some([0, 2])),
                ([6, 7], Some([16, 18])),
                ([9, 10], Some([8, 10])),
            ]),
            vec![],
        )
        .unwrap();
        let crossed_ov = crossed.overview().clone();
        assert_eq!(crossed_ov.proposed, 0);
        assert_eq!(crossed_ov.unresolved, 1);
        assert!(crossed_ov.notices.iter().any(|n| n.kind == "ambiguous"));

        // Shift target gap and re-verify against materialized document.
        crossed
            .edit(Edit::text(Target, 1, 1, "z".into()), false)
            .unwrap();
        let fresh_crossed = ManuscriptSession::from_document(crossed.materialized_doc());
        assert_eq!(json!(crossed.overview()), json!(fresh_crossed.overview()));
        assert_eq!(
            crossed.plan(true).unwrap(),
            fresh_crossed.plan(true).unwrap()
        );
    }
}
