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
    target: Option<Span>,
    trusted: bool,
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    crossed: bool,
}

#[derive(Serialize)]
pub(super) struct Review {
    rows: Vec<Row>,
    pairs: Vec<crate::segmentation::SegmentPair>,
    version: &'static str,
    reasons: Vec<Option<&'static str>>,
    #[serde(rename = "proportionalCuts")]
    cuts: Vec<bool>,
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
        let mut confirmed = vec![];
        for (range, kept) in marks {
            if !fits(&self.target, range) {
                return Err(INVALID.into());
            }
            if kept.get("origin").and_then(Value::as_str) == Some("confirmed") {
                confirmed.push(range);
            }
            entries.insert(range, kept);
        }
        if !confirmed.is_empty() {
            confirmed.sort();
            for u in Arc::make_mut(&mut self.units) {
                if let Some(t) = u.t.filter(|_| u.record.correction_from.is_some()) {
                    let i = confirmed.partition_point(|r| r[1] <= t[0]);
                    if confirmed.get(i).is_some_and(|&r| overlap(r, t)) {
                        Arc::make_mut(&mut u.record).correction_from = None;
                    }
                }
            }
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
                if manual && (u.t.is_some() || u.record.origin != Pending) {
                    let keep = if u.t.is_some() {
                        Doubt
                    } else {
                        u.record.origin
                    };
                    let mut at = u.s[0];
                    for &[x, y] in sources[i..].iter().take_while(|r| r[0] < u.s[1]) {
                        if let Some(part) = core(&self.source, [at, x]) {
                            loose.push(self.session.unit(part, None, keep));
                        }
                        at = y;
                    }
                    if let Some(rest) = core(&self.source, [at, u.s[1]]) {
                        loose.push(self.session.unit(rest, None, keep));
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
        self.cut = None;
        self.tickets = Arc::default();
    }

    /// One id can be assigned to a selection of any length on either side.
    /// Displaced text stays in place, unlinked. No inherited machine proof
    /// or personal glossary choice can cross the new boundary.
    pub(super) fn align(&mut self, pairs: Vec<Pair>, action: &str) -> Result<()> {
        let mut ranges = vec![];
        for p in pairs {
            let s = p.source.present(&self.source).ok_or(INVALID)?;
            let t = p
                .target
                .map(|v| v.present(&self.target).ok_or(INVALID))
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
        // A selection that also contains untranslated material has
        // no single destination. Only the closed portion may be replaced.
        if !targets.is_empty() && targets.len() != units.len() {
            return None;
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

    /// A review partition is a view, never a source of correspondence.
    /// Only ordered spans can be expressed in a sequential Core request.
    /// Keep crossed, manually paired occurrences intact for other actions.
    fn review_rows(&self) -> Vec<Row> {
        let mut out: Vec<Row> = Vec::new();
        let mut anchors: Vec<usize> = Vec::new();
        for u in self.units.iter() {
            let source = core(&self.source, u.s).unwrap();
            let mut row = Row {
                source,
                target: u.t.and_then(|t| core(&self.target, t)),
                trusted: u.trust(),
                crossed: false,
            };
            if let Some(mut t) = row.target {
                while let Some(&i) = anchors.last() {
                    let last = &out[i];
                    let prev = last.target.unwrap();
                    if prev[1] <= t[0] {
                        break;
                    }
                    row.source[0] = last.source[0];
                    row.crossed = true;
                    row.trusted = false;
                    t = [prev[0].min(t[0]), prev[1].max(t[1])];
                    out.truncate(i);
                    anchors.pop();
                }
                row.target = Some(t);
                anchors.push(out.len());
            }
            out.push(row);
        }
        out
    }

    pub(super) fn review(&self, limit: usize, merge: bool) -> Result<Review> {
        use crate::segmentation::{SEGMENTATION_VERSION, pair_chars, pair_regions};
        if limit == 0 {
            return Err(INVALID.into());
        }
        let s: Vec<char> = self.source.chars().collect();
        let t: Vec<char> = self.target.chars().collect();
        let mut rows = self.review_rows();
        // An unaligned import may be checked as plain text. This never
        // supplies evidence for memory, a resume or a replacement.
        let (pairs, version) = if rows.is_empty()
            || (self.inferred && self.units.iter().all(|u| u.record.origin == Pending))
        {
            rows.clear();
            (
                pair_chars(&s, &t, limit, None).map_err(|_| INVALID)?,
                SEGMENTATION_VERSION,
            )
        } else {
            let src: Vec<_> = rows.iter().map(|r| r.source.into()).collect();
            let tgt: Vec<_> = rows.iter().map(|r| r.target.map(Into::into)).collect();
            let decisions: Vec<_> = rows.iter().map(|r| (r.trusted, r.crossed)).collect();
            pair_regions(&s, &t, &src, &tgt, limit, merge, &decisions)
        };
        let mut reasons = Vec::with_capacity(pairs.len());
        let mut cuts = Vec::with_capacity(pairs.len());
        let mut i = 0;
        for pair in &pairs {
            while i < rows.len() && rows[i].source[1] <= pair.source.core_start {
                i += 1
            }
            let row = rows.get(i).filter(|r| r.source[0] < pair.source.core_end);
            reasons.push(row.filter(|r| r.crossed).map(|_| "order_crossed"));
            cuts.push(pair.hard_cut && row.is_some_and(|r| r.trusted));
        }
        rows.retain(|r| r.trusted && !r.crossed);
        Ok(Review {
            rows,
            pairs,
            version,
            reasons,
            cuts,
        })
    }

    /// The editor can show a particular call's metadata without projecting
    /// every pair each time a piece arrives. Ignore indentation at the seam.
    pub(super) fn receipt(&self, start: usize) -> Option<Value> {
        let i = self.units.partition_point(|u| u.s[1] <= start);
        let u = self.units.get(i)?;
        let key = u.record.receipt.as_ref()?;
        let source = core(&self.source, u.s)?;
        if start > source[0] || ink(&self.source, [start, source[0]]) {
            return None;
        }
        Some(json!({"index":i,"receipt":key,"source":source,"target":core(&self.target,u.t?)?}))
    }

    /// The same occurrence drives navigation, manual adoption, propagation
    /// and automatic reuse. Displaying a stale translation is allowed,
    /// confirming it or replacing it implicitly is not.
    pub(super) fn memory(&self) -> Vec<Value> {
        let plan = self.plan(false);
        self.units
            .iter()
            .map(|u| {
                let source = core(&self.source, u.s).unwrap();
                let target = u.t.and_then(|t| core(&self.target, t));
                json!({
                    "id":u.record.id,
                    "source":source,
                    "target":target,
                    "origin":u.record.origin,
                    "trusted":u.trust(),
                    "receipt":u.record.receipt,
                    "previous":u.record.correction_from,
                    "fillable":target.is_none() && plan.allows(source)
                })
            })
            .collect()
    }
}
