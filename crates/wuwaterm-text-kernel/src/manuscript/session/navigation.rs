use super::*;

#[derive(Serialize)]
#[serde(untagged)]
pub enum Focus {
    Loose {
        loose: Span,
    },
    Unit {
        index: usize,
        anchor: Option<usize>,
        row: MemoryRow,
        prev: Option<Span>,
        next: Option<Span>,
    },
}

impl ManuscriptSession {
    pub fn reading(&self, side: Side, at: usize) -> Option<[Span; 2]> {
        let idx = self.index(side);
        let trusted = &self.trusted[side as usize];
        let i = idx.partition_point(|s| s[0] <= at);
        let u = trusted
            .range(..i)
            .next_back()
            .into_iter()
            .chain(trusted.range(i..).next())
            .map(|&rank| self.unit(idx.slot(rank)))
            .min_by_key(|u| {
                let [a, b] = u.range(side).unwrap();
                (at.abs_diff(at.clamp(a, b)), a != at, a > at)
            })?;
        let s = core(&self.doc.source, u.s)?;
        let t = core(&self.doc.target, u.t?)?;
        Some(if side == Source { [s, t] } else { [t, s] })
    }

    fn source_core(&self, i: usize) -> Option<Span> {
        let idx = &self.source_index;
        if i >= idx.len() {
            return None;
        }
        core(&self.doc.source, idx.span(idx.slot(i))?)
    }

    pub fn focus(&self, side: Option<Side>, at: usize) -> Option<Focus> {
        if side == Some(Target) && self.doc.target.len_chars() != 0 {
            let idx = &self.target_index;
            let pos = idx.partition_point(|s| s[1] < at);
            let mut free = whole(&self.doc.target);
            if pos > 0 {
                free[0] = idx.span(idx.slot(pos - 1))?[1];
            }
            let mut found = None;
            for rank in pos..idx.len() {
                let slot = idx.slot(rank);
                let span = idx.span(slot)?;
                if span[0] > at {
                    free[1] = free[1].min(span[0]);
                    break;
                }
                let t = core(&self.doc.target, span)?;
                if t[1] < at {
                    free[0] = free[0].max(t[1]);
                } else if t[0] > at {
                    free[1] = free[1].min(t[0]);
                } else {
                    found = Some((slot, t));
                    if at < t[1] {
                        break;
                    }
                }
            }
            if let Some((slot, t)) = found {
                if !self.unit(slot).trust() {
                    return Some(Focus::Loose { loose: t });
                }
                return self.focus(None, self.source_index.rank(slot));
            }
            let loose = core(&self.doc.target, free)?;
            return (loose[0] <= at && at <= loose[1]).then_some(Focus::Loose { loose });
        }
        let index = match side {
            None => at.min(self.stats.total.saturating_sub(1)),
            Some(Target) => 0,
            Some(Source) => {
                let i = self
                    .source_index
                    .partition_point(|s| s[0] <= at)
                    .saturating_sub(1);
                if self.source_core(i)?[0] > at {
                    i.saturating_sub(1)
                } else {
                    i
                }
            }
        };
        if index >= self.stats.total {
            return None;
        }
        let u = self.unit(self.source_index.slot(index));
        let before = self
            .linked
            .range(..index)
            .next_back()
            .map(|&i| self.unit(self.source_index.slot(i)));
        let anchor = u.t.is_none().then(|| {
            before
                .as_ref()
                .and_then(|u| core(&self.doc.target, u.t?))
                .map_or(0, |t| t[1])
        });
        let row = self.doc.row_with_slot(&u, |_| {
            // A vacancy depends on the two bounding links. Other pending
            // runs in the gap can change the warning, never write access.
            if !matches!(u.record.origin, Pending | Ready) {
                return false;
            }
            let after = self
                .linked
                .range(index..)
                .next()
                .map(|&i| self.unit(self.source_index.slot(i)));
            let t = &self.doc.target;
            let lo = before.as_ref().and_then(|u| u.t).map_or(0, |r| r[1]);
            let hi = after
                .as_ref()
                .and_then(|u| core(t, u.t?))
                .map_or(t.len_chars(), |r| r[0]);
            if lo > hi || u.record.origin != Ready && ink(t, [lo, hi]) {
                return false;
            }
            if let (Some(l), Some(r)) = (before, after) {
                let s = &self.doc.source;
                if s.slice(core(s, l.s).unwrap()[1]..core(s, r.s).unwrap()[0])
                    .chars()
                    .any(line_break)
                    && !t.slice(lo..hi).chars().any(line_break)
                {
                    return false;
                }
            }
            true
        });
        Some(Focus::Unit {
            index,
            anchor,
            row,
            prev: index.checked_sub(1).and_then(|i| self.source_core(i)),
            next: self.source_core(index + 1),
        })
    }
}
