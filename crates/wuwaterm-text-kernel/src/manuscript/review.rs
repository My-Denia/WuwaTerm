use super::*;

#[derive(Serialize)]
pub(super) struct Line<'a> {
    pub(super) start: usize,
    pub(super) end: usize,
    by: &'static str,
    pub(super) stood: Option<(&'a Value,)>,
}

#[derive(Serialize)]
pub(super) struct Row {
    source: Span,
    target: Span,
    trusted: bool,
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    crossed: bool,
}

fn continuous(body: &Rope, a: usize, b: usize) -> bool {
    a <= b && !ink(body, [a, b]) && breaks(&text(body, [a, b])).take(2).count() < 2
}

impl Document {
    pub(super) fn guarded(&self) -> bool {
        self.units
            .iter()
            .any(|u| matches!(u.record.origin, Machine | Hand | Memory))
            || self.approvals.iter().any(|entry| !entry.kept.is_null())
    }
    pub(super) fn protected(&self, s: Span) -> bool {
        let i = self.approvals.partition_point(|a| a.range[1] <= s[0]);
        self.approvals[i..]
            .iter()
            .take_while(|a| a.range[0] < s[1])
            .any(|a| a.kept.is_object())
    }
    pub(super) fn lines(&self) -> Vec<Line<'_>> {
        let mut target: Vec<_> = self
            .units
            .iter()
            .filter_map(|u| u.t.map(|span| (span, u)))
            .collect();
        target.sort_by_key(|item| item.0);
        let mut i = 0;
        rows(&self.target, whole(&self.target), false)
            .into_iter()
            .map(|r| {
                let [start, end] = r;
                while i < target.len() && target[i].0[1] <= start {
                    i += 1
                }
                let mut at = start;
                let mut model = false;
                let mut intact = true;
                let mut previous = None;
                for &(t, u) in target[i..].iter().take_while(|item| item.0[0] < end) {
                    let machine = u.record.origin == Machine;
                    model |= machine || u.record.draft.is_some();
                    intact &= machine && !ink(&self.target, [at, t[0]]);
                    if let Some(last) = previous {
                        intact &= last <= u.s[0]
                            && !text(&self.source, [last, u.s[0]]).contains(['\r', '\n']);
                    }
                    previous = Some(u.s[1]);
                    at = t[1];
                }
                let by = if !model {
                    "hand"
                } else if intact && !ink(&self.target, [at, end]) {
                    "machine"
                } else {
                    "edited"
                };
                let stood = self
                    .approvals
                    .binary_search_by_key(&r, |e| e.range)
                    .ok()
                    .map(|idx| (&self.approvals[idx].kept,));
                Line {
                    start,
                    end,
                    by,
                    stood,
                }
            })
            .collect()
    }
    pub(super) fn approve(&mut self, marks: Vec<(Span, Value)>) -> Result<()> {
        let mut entries: HashMap<_, _> = self
            .approvals
            .iter()
            .map(|a| (a.range, a.kept.clone()))
            .collect();
        for (range, kept) in marks {
            if !fits(&self.target, range) {
                return Err(INVALID.into());
            }
            entries.insert(range, kept);
        }
        let mut entries: Vec<Approval> = entries
            .into_iter()
            .map(|(range, kept)| Approval { range, kept })
            .collect();
        entries.sort_by_key(|a| a.range);
        self.approvals = Arc::new(entries);
        Ok(())
    }

    /// Remove all links touched by one decision. Source and target order
    /// can differ. A displaced source is never silently queued again.
    pub(super) fn disconnect(&mut self, sources: &[Span], targets: &[Span], manual: bool) {
        let hit = |a: Span| {
            targets
                .get(targets.partition_point(|r| r[1] <= a[0]))
                .is_some_and(|r| overlap(*r, a))
        };
        let mut loose = vec![];
        let mut i = 0;
        Arc::make_mut(&mut self.units).retain_mut(|u| {
            while i < sources.len() && sources[i][1] <= u.s[0] {
                i += 1
            }
            if i < sources.len() && overlap(u.s, sources[i]) {
                // If a person takes only part of an existing pair, its
                // remaining words no longer have a proven counterpart.
                if manual && u.t.is_some() {
                    let mut at = u.s[0];
                    for &[x, y] in sources[i..].iter().take_while(|r| r[0] < u.s[1]) {
                        if let Some(part) = core(&self.source, [at, x]) {
                            loose.push(self.session.unit(part, None, Doubt));
                        }
                        at = y;
                    }
                    if let Some(rest) = core(&self.source, [at, u.s[1]]) {
                        loose.push(self.session.unit(rest, None, Doubt));
                    }
                }
                return false;
            }
            if u.t.is_some_and(&hit) {
                u.reset(Doubt)
            }
            true
        });
        Arc::make_mut(&mut self.units).extend(loose);
        Arc::make_mut(&mut self.orphans).retain(|&r| !hit(r));
        self.cuts = Arc::default();
        self.tickets = Arc::default();
    }

    /// One id can be assigned to a selection of any length on either side.
    /// Displaced text stays in place, unlinked. No inherited machine proof
    /// or personal glossary choice can cross the new boundary.
    pub(super) fn align(&mut self, pairs: Vec<Pair>, action: &str) -> Result<()> {
        let mut ranges = vec![];
        for p in pairs {
            let s = core(&self.source, p.source.span()).ok_or(INVALID)?;
            let t = p
                .target
                .map(|v| core(&self.target, v.span()).ok_or(INVALID))
                .transpose()?;
            ranges.push((s, t));
        }
        ranges.sort();
        let mut targets: Vec<_> = ranges.iter().filter_map(|&(_, t)| t).collect();
        targets.sort();
        if ranges.windows(2).any(|w| overlap(w[0].0, w[1].0))
            || targets.windows(2).any(|w| overlap(w[0], w[1]))
        {
            return Err(INVALID.into());
        }
        let mut add = Vec::with_capacity(ranges.len());
        let sources: Vec<_> = ranges.iter().map(|r| r.0).collect();
        for (s, t) in ranges {
            let prior = self
                .slice(s)
                .first()
                .filter(|u| core(&self.source, u.s) == Some(s));
            if let Some(held) = prior.filter(|u| action == "align" && u.t == t && u.trust()) {
                add.push((*held).clone());
                continue;
            }
            let id = prior.map(|u| u.record.id.clone());
            let origin = match (action, t) {
                ("release", _) => Doubt,
                ("omit", None) => Omitted,
                ("pending", None) => Ready,
                ("confirm", Some(_)) => Imported,
                ("align", Some(_)) => Hand,
                ("align", None) => Pending,
                _ => return Err(INVALID.into()),
            };
            let t = t.filter(|_| origin != Doubt);
            let mut u = self.session.unit(s, t, origin);
            if let Some(id) = id {
                Arc::make_mut(&mut u.record).id = id
            }
            add.push(u);
        }
        self.disconnect(&sources, &targets, true);
        Arc::make_mut(&mut self.units).extend(add);
        self.fill();
        self.inferred = false;
        Ok(())
    }

    pub(super) fn slice(&self, s: Span) -> &[Unit] {
        let i = self.units.partition_point(|u| u.s[1] <= s[0]);
        let count = self.units[i..].partition_point(|u| u.s[0] < s[1]);
        &self.units[i..i + count]
    }

    /// null = not a closed set of units, [] = genuinely untranslated.
    /// A replaceable range must not consume any foreign target text.
    pub(super) fn translation(&self, span: Span) -> Option<Vec<usize>> {
        let s = core(&self.source, span)?;
        let units = self.slice(s);
        let mut targets = vec![];
        for u in units {
            let from = core(&self.source, u.s)?;
            if !includes(s, from) || matches!(u.record.origin, Doubt | Omitted) {
                return None;
            }
            if let Some(t) = u.t {
                targets.push(core(&self.target, t)?)
            }
        }
        targets.sort();
        if targets
            .windows(2)
            .any(|w| ink(&self.target, [w[0][1], w[1][0]]))
        {
            return None;
        }
        match (targets.first(), targets.last()) {
            (Some(first), Some(last)) => Some(vec![first[0], last[1]]),
            _ => Some(vec![]),
        }
    }
    pub(super) fn edited(&self, source: Option<Span>, target: Option<Span>) -> bool {
        let t = target.unwrap_or_else(|| whole(&self.target));
        if self.protected(t) {
            return true;
        }
        let mut covered = vec![];
        for u in self.units.iter() {
            if let Some(span) = u.t.filter(|&r| overlap(r, t)) {
                if u.human() || source.is_some_and(|s| !overlap(u.s, s)) {
                    return true;
                }
                covered.push(span);
            }
        }
        covered.sort();
        let mut at = t[0];
        for [x, y] in covered {
            if ink(&self.target, [at, x]) {
                return true;
            }
            at = y;
        }
        ink(&self.target, [at, t[1]])
    }

    pub(super) fn rows(&self, paragraphs: bool, stops: &[usize]) -> Vec<Row> {
        let mut result: Vec<Row> = vec![];
        for u in self.units.iter() {
            let (Some(source), Some(target)) = (
                core(&self.source, u.s),
                u.t.and_then(|t| core(&self.target, t)),
            ) else {
                continue;
            };
            let mut row = Row {
                source,
                target,
                trusted: u.trust(),
                crossed: false,
            };
            while result
                .last()
                .is_some_and(|last| last.target[1] > row.target[0])
            {
                let last = result.pop().unwrap();
                row.source[0] = last.source[0];
                row.target = [
                    row.target[0].min(last.target[0]),
                    row.target[1].max(last.target[1]),
                ];
                row.crossed = true;
                row.trusted = false;
            }
            if let Some(last) = result.last_mut() {
                let stop = stops.partition_point(|&s| s < last.source[1]);
                if !row.crossed
                    && !last.crossed
                    && paragraphs
                    && stops.get(stop).is_none_or(|&s| s > row.source[0])
                    && continuous(&self.source, last.source[1], source[0])
                    && continuous(&self.target, last.target[1], target[0])
                {
                    last.source[1] = source[1];
                    last.target[1] = target[1];
                    last.trusted &= row.trusted;
                    continue;
                }
            }
            result.push(row);
        }
        result
    }

    /// One memory entry for each group of paragraphs spanned by an
    /// indivisible unit. An interrupted, stale or partial group is visible
    /// for navigation but ineligible for reuse.
    pub(super) fn memory(&self, spans: Option<Vec<Span>>) -> Result<Vec<Value>> {
        let spans = spans.unwrap_or_else(|| {
            self.units
                .iter()
                .filter_map(|u| core(&self.source, u.s))
                .collect()
        });
        if spans.iter().any(|&s| !ink(&self.source, s))
            || spans.windows(2).any(|w| w[1][0] < w[0][1])
        {
            return Err(INVALID.into());
        }
        let mut out = vec![];
        let open = self.plan(false);
        let mut i = 0;
        while i < spans.len() {
            let a = spans[i][0];
            let mut b = spans[i][1];
            let mut j = i + 1;
            while j < spans.len()
                && self
                    .slice([a, b])
                    .last()
                    .is_some_and(|u| u.s[1] > spans[j][0])
            {
                b = spans[j][1];
                j += 1;
            }
            let group = self.slice([a, b]);
            let mut target: Vec<_> = group
                .iter()
                .filter_map(|u| u.t.and_then(|t| core(&self.target, t)))
                .collect();
            target.sort();
            let mut runs: Vec<Span> = vec![];
            for t in target {
                if let Some(last) = runs
                    .last_mut()
                    .filter(|last| !ink(&self.target, [last[1], t[0]]))
                {
                    last[1] = t[1];
                } else {
                    runs.push(t)
                }
            }
            let cut = group
                .iter()
                .any(|u| core(&self.source, u.s).is_some_and(|s| !includes([a, b], s)));
            // The same decision controls automatic work and memory. Do
            // not block a safe gap because another gap needs its author's help.
            let whole = !cut
                && spans[i..j]
                    .windows(2)
                    .all(|w| !ink(&self.source, [w[0][1], w[1][0]]));
            let ready = whole && runs.len() == 1 && group.iter().all(Unit::trust);
            let clean = ready || whole && runs.is_empty() && open.allows([a, b]);
            let owner = if ready && group.len() == 1 && i + 1 == j {
                let u = &group[0];
                Some((&u.record.id, u.record.draft.as_deref()))
            } else {
                None
            };
            let omitted =
                !cut && !group.is_empty() && group.iter().all(|u| u.record.origin == Omitted);
            out.push(json!([
                i,
                [[a, b]],
                runs,
                ready,
                clean,
                cut,
                owner,
                omitted
            ]));
            i = j;
        }
        Ok(out)
    }
}
