//! Reuse the segmentation contract. Ordinary aligned windows are anchored
//! to a source occurrence, so moving an entire suffix changes no windows.
use super::*;
use crate::segmentation::{PairStatus, Region, SEGMENT_LIMIT, SegmentPair};
use review::{Link, project_pair};

#[derive(Clone)]
struct Window {
    units: std::ops::Range<usize>,
    anchored: bool,
    edge_trust: [bool; 2],
    pair: SegmentPair,
    cache: Option<Projection>,
}

#[derive(Clone)]
struct Projection {
    links: Vec<Link>,
    reason: Option<&'static str>,
    cut: bool,
    key: Option<String>,
    hashes: [String; 2],
}

fn shift_region(r: &mut Region, by: usize) {
    r.start = r.start.wrapping_add(by);
    r.end = r.end.wrapping_add(by);
    r.core_start = r.core_start.wrapping_add(by);
    r.core_end = r.core_end.wrapping_add(by);
}

fn is_paragraph_cut(body: &Rope, at: usize) -> bool {
    use crate::text_spans::is_spec_whitespace;
    if at == 0 || at == body.len_chars() {
        return true;
    }
    if is_spec_whitespace(body.char(at)) {
        return false;
    }
    let mut newlines = 0usize;
    let mut saw_non_ws = false;
    for c in body.chars_at(at).reversed() {
        if is_spec_whitespace(c) {
            if c == '\n' {
                newlines += 1;
            }
        } else {
            saw_non_ws = true;
            break;
        }
    }
    saw_non_ws && newlines >= 2
}

fn interior_paragraph_cuts(
    chars: impl Iterator<Item = char>,
    touch_start: bool,
    touch_end: bool,
) -> usize {
    use crate::text_spans::is_spec_whitespace;
    let mut cuts = 0usize;
    let mut in_ws = false;
    let mut ws_at_start = true;
    let mut newlines = 0usize;
    for c in chars {
        if is_spec_whitespace(c) {
            if !in_ws {
                in_ws = true;
                newlines = 0;
            }
            if c == '\n' {
                newlines += 1;
            }
        } else {
            if in_ws && newlines >= 2 && (!ws_at_start || !touch_start) {
                cuts += 1;
            }
            in_ws = false;
            ws_at_start = false;
            newlines = 0;
        }
    }
    if in_ws && newlines >= 2 && !touch_end && (!ws_at_start || !touch_start) {
        cuts += 1;
    }
    cuts
}

impl Window {
    // Only the first and last units can have fragments in other windows.
    fn edge_trust(rows: &[Unit]) -> [bool; 2] {
        [rows.first(), rows.last()].map(|u| u.is_some_and(Unit::trust))
    }
}

#[derive(Clone)]
pub(super) struct ReviewTable {
    windows: Vec<Window>,
    gaps: [(usize, isize); 2],
    unpaired: bool,
    inferred: bool,
    version: &'static str,
    merge: bool,
    limit: usize,
}

// Each Step publishes one partition. After the first failed update, the
// old directory is only a comparison baseline until the final document.
#[derive(Default)]
pub(super) struct ReviewUpdates {
    result: ReviewDelta,
    rebuild: bool,
    change: Option<(Side, review::Changes)>,
}

impl ReviewUpdates {
    pub(super) fn push(
        &mut self,
        s: &mut ManuscriptSession,
        delta: &EditDelta,
        inverse: &[Splice],
    ) {
        let Some(t) = &mut s.review else { return };
        self.result.window_structural_change |= delta.structural_change;
        if self.rebuild {
            // A single inverse no longer maps the complete outstanding edit.
            self.change = None;
            return;
        }
        let updated = match (delta.changed_units.as_slice(), inverse) {
            (_, [e])
                if t.unpaired
                    && s.stats.total == s.stats.pending
                    && t.inferred == s.doc.inferred =>
            {
                t.update_pending(&s.doc, e)
            }
            ([i], [e]) if !t.unpaired && !delta.structural_change => t.update(&s.doc, *i, e),
            _ => None,
        };
        if let Some(j) = updated {
            self.result.changed_windows.push(j);
        } else {
            self.rebuild = true;
            if self.result.window_structural_change {
                t.windows.clear();
            } else if let [e] = inverse {
                self.change = review::Changes::new(vec![[e.start, e.end, e.text.chars().count()]])
                    .ok()
                    .map(|map| (e.side, map));
            }
        }
    }

    pub(super) fn finish(self, s: &mut ManuscriptSession) -> Option<ReviewDelta> {
        let t = s.review.as_ref()?;
        let mut result = self.result;
        if self.rebuild {
            // A Step always promises the exact new count and keeps the window
            // directory ready for incremental edits; projections stay lazy.
            let next = ReviewTable::new(s, t.limit, t.merge);
            result.window_count = next.windows.len();
            result.window_structural_change |=
                t.windows.len() != result.window_count || t.version != next.version;
            if !result.window_structural_change {
                let change = self.change;
                // Anchored windows can have stale absolute starts. Their lengths
                // still partition each old body. Map each new fragment back
                // through the splice, including both edges of a replacement.
                let mut ends = [0; 2];
                let mut changed = |side: Side, old: Region, new: Region| {
                    let end = &mut ends[side as usize];
                    let start = *end;
                    *end += old.end - old.start;
                    let Some((edited, map)) = &change else {
                        return true;
                    };
                    let span = [new.start, new.end];
                    let prior = if side == *edited {
                        map.untouched(span)
                    } else {
                        Some(span)
                    };
                    prior != Some([start, *end])
                        || old.core_start - old.start != new.core_start - new.start
                        || old.end - old.core_end != new.end - new.core_end
                };
                for (j, (old, new)) in t.windows.iter().zip(&next.windows).enumerate() {
                    if old.units != new.units {
                        result.window_structural_change = true;
                        break;
                    }
                    let old_pair = t.pair_at(j);
                    let source = changed(Source, old_pair.source, new.pair.source);
                    let target = changed(Target, old_pair.target, new.pair.target);
                    if source
                        || target
                        || old.edge_trust != new.edge_trust
                        || old_pair.status != new.pair.status
                        || old_pair.hard_cut != new.pair.hard_cut
                    {
                        result.changed_windows.push(j);
                    }
                }
            }
            s.review = Some(next);
        } else {
            result.window_count = t.windows.len();
        }
        if result.window_structural_change {
            result.changed_windows.clear();
        } else if result.changed_windows.len() > 1 {
            result.changed_windows.sort_unstable();
            result.changed_windows.dedup();
        }
        Some(result)
    }
}

#[cfg(test)]
thread_local! {
    static PARTITIONS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
}

impl ReviewTable {
    fn pair_at(&self, i: usize) -> SegmentPair {
        let mut p = self.windows[i].pair;
        let [(sg, sd), (tg, td)] = self.gaps;
        if i >= sg && sd != 0 {
            shift_region(&mut p.source, sd as usize);
        }
        if i >= tg && td != 0 {
            shift_region(&mut p.target, td as usize);
        }
        p
    }

    fn move_gap(&mut self, side: Side, to: usize) {
        let (from, delta) = self.gaps[side as usize];
        if from != to && delta != 0 {
            let shift = (if to > from { delta } else { -delta }) as usize;
            for w in &mut self.windows[from.min(to)..from.max(to)] {
                let r = if side == Source {
                    &mut w.pair.source
                } else {
                    &mut w.pair.target
                };
                shift_region(r, shift);
            }
        }
        self.gaps[side as usize].0 = to;
    }

    fn partition_side(&self, side: Side, pred: impl Fn(Region) -> bool) -> usize {
        let (mut lo, mut hi) = (0, self.windows.len());
        while lo < hi {
            let mid = lo + (hi - lo) / 2;
            let p = self.pair_at(mid);
            let r = if side == Source { p.source } else { p.target };
            if pred(r) {
                lo = mid + 1;
            } else {
                hi = mid;
            }
        }
        lo
    }

    fn new(s: &ManuscriptSession, limit: usize, merge: bool) -> Self {
        #[cfg(test)]
        PARTITIONS.with(|n| n.set(n.get() + 1));
        let d = &s.doc;
        let partition = d
            .review_partition(limit, merge)
            .expect("positive segment limit");
        let idx = d.target_index();
        let windows = partition
            .pairs
            .into_iter()
            .map(|pair| {
                let units = if pair.source.core_start < pair.source.core_end {
                    d.range([pair.source.core_start, pair.source.core_end])
                } else {
                    let at = d.partition(Source, |r| r[1] <= pair.source.core_start);
                    at..at
                };
                let anchored = !partition.unpaired
                    && pair.status == PairStatus::Ready
                    && !pair.hard_cut
                    && !units.is_empty()
                    && units
                        .clone()
                        .all(|k| d.units[k].t.is_some() && idx.crossed.get(k) != Some(&true));
                Window {
                    edge_trust: Window::edge_trust(&d.units[units.clone()]),
                    units,
                    anchored,
                    pair,
                    cache: None,
                }
            })
            .collect();
        Self {
            windows,
            gaps: [(0, 0); 2],
            unpaired: partition.unpaired,
            inferred: d.inferred,
            version: partition.version,
            merge,
            limit,
        }
    }

    // Unpaired review uses blank-line paragraphs, while pending manuscript
    // identities can split at a single newline. Allow ordinary typing inside,
    // adjacent to spaces, or at paragraph ends as long as the blank-line cuts
    // and window bounds stay intact.
    fn update_pending(&mut self, d: &Document, e: &Splice) -> Option<usize> {
        use crate::text_spans::is_spec_whitespace;
        if self.windows.is_empty() {
            return None;
        }
        let mut j = self.partition_side(e.side, |r| r.end <= e.start);
        if j == self.windows.len() {
            j -= 1;
        }
        let mut pair = self.pair_at(j);
        let removed_len = e.text.chars().count();
        let inserted_len = e.end - e.start;
        let shift = inserted_len as isize - removed_len as isize;
        let body = d.body(e.side);
        let old_r = if e.side == Source {
            pair.source
        } else {
            pair.target
        };
        let old_edit_end = e.start.checked_add(removed_len)?;
        if e.start < old_r.start || old_edit_end > old_r.end {
            return None;
        }
        if e.text.matches('\n').count() > 1
            || body
                .slice(e.start..e.end)
                .chars()
                .filter(|&c| c == '\n')
                .count()
                > 1
        {
            return None;
        }
        let new_start = old_r.start;
        let new_end = old_r.end.checked_add_signed(shift)?;
        if new_start >= new_end || new_end > body.len_chars() {
            return None;
        }
        let new_core_start = if old_r.core_start < old_r.core_end && e.start > old_r.core_start {
            old_r.core_start
        } else {
            let lead = body
                .slice(new_start..new_end)
                .chars()
                .take_while(|&c| is_spec_whitespace(c))
                .count();
            let cs = new_start + lead;
            if cs >= new_end {
                return None;
            }
            cs
        };
        let new_core_end = if old_r.core_start < old_r.core_end && old_edit_end < old_r.core_end {
            old_r.core_end.checked_add_signed(shift)?
        } else {
            let trail = body
                .chars_at(new_end)
                .reversed()
                .take(new_end - new_core_start)
                .take_while(|&c| is_spec_whitespace(c))
                .count();
            let ce = new_end - trail;
            if ce <= new_core_start {
                return None;
            }
            ce
        };
        let mut lo = e.start;
        for c in body.chars_at(e.start).reversed().take(e.start - new_start) {
            if is_spec_whitespace(c) {
                lo -= 1;
            } else {
                break;
            }
        }
        let mut hi = e.end;
        for c in body.chars_at(e.end).take(new_end - e.end) {
            if is_spec_whitespace(c) {
                hi += 1;
            } else {
                break;
            }
        }
        let touch_start = lo == new_start;
        let touch_end = hi == new_end;
        let cuts_before = interior_paragraph_cuts(
            body.slice(lo..e.start)
                .chars()
                .chain(e.text.chars())
                .chain(body.slice(e.end..hi).chars()),
            touch_start,
            touch_end,
        );
        let cuts_after =
            interior_paragraph_cuts(body.slice(lo..hi).chars(), touch_start, touch_end);
        if cuts_before != cuts_after {
            return None;
        }
        let r = if e.side == Source {
            &mut pair.source
        } else {
            &mut pair.target
        };
        r.start = new_start;
        r.end = new_end;
        r.core_start = new_core_start;
        r.core_end = new_core_end;
        let core_shrunk = (new_core_end - new_core_start) < (old_r.core_end - old_r.core_start);
        if pair.status == PairStatus::Untranslated && e.side == Source && self.windows.len() == 1 {
            // The entire untranslated body is a single region at every size.
        } else {
            if pair.status != PairStatus::Ready
                || pair.hard_cut
                || r.core_end.checked_sub(r.core_start)? > self.limit
            {
                return None;
            }
            for (body, span) in [(&d.source, pair.source), (&d.target, pair.target)] {
                if !is_paragraph_cut(body, span.start) || !is_paragraph_cut(body, span.end) {
                    return None;
                }
            }
            if shift < 0 || core_shrunk || (j > 0 && cuts_after > 0 && !e.text.is_empty()) {
                // Shrinking may let a neighbour take a paragraph. Replay the
                // canonical greedy merge over whole neighbouring windows.
                let start = j.saturating_sub(1);
                let end = (j + 2).min(self.windows.len());
                let mut expected = Vec::new();
                for k in start..end {
                    let mut p = if k == j { pair } else { self.pair_at(k) };
                    if k > j {
                        shift_region(
                            if e.side == Source {
                                &mut p.source
                            } else {
                                &mut p.target
                            },
                            shift as usize,
                        );
                    }
                    if p.status != PairStatus::Ready || p.hard_cut {
                        return None;
                    }
                    expected.push(p);
                }
                let a = expected.first()?;
                let b = expected.last()?;
                if !is_paragraph_cut(&d.source, a.source.start)
                    || !is_paragraph_cut(&d.target, a.target.start)
                    || !is_paragraph_cut(&d.source, b.source.end)
                    || !is_paragraph_cut(&d.target, b.target.end)
                {
                    return None;
                }
                let source: Vec<_> = d
                    .source
                    .slice(a.source.start..b.source.end)
                    .chars()
                    .collect();
                let target: Vec<_> = d
                    .target
                    .slice(a.target.start..b.target.end)
                    .chars()
                    .collect();
                let actual =
                    crate::segmentation::pair_chars(&source, &target, self.limit, None).ok()?;
                if actual.len() != expected.len()
                    || actual.iter().zip(&expected).any(|(p, q)| {
                        p.status != q.status
                            || p.hard_cut != q.hard_cut
                            || p.source.start + a.source.start != q.source.start
                            || p.source.end + a.source.start != q.source.end
                            || p.source.core_start + a.source.start != q.source.core_start
                            || p.source.core_end + a.source.start != q.source.core_end
                            || p.target.start + a.target.start != q.target.start
                            || p.target.end + a.target.start != q.target.end
                            || p.target.core_start + a.target.start != q.target.core_start
                            || p.target.core_end + a.target.start != q.target.core_end
                    })
                {
                    return None;
                }
            }
        }
        let units = d.range([pair.source.core_start, pair.source.core_end]);
        let old_units = self.windows[j].units.clone();
        let offset = units.end as isize - old_units.end as isize;
        if old_units.start != units.start
            || j > 0 && self.windows[j - 1].units.end > old_units.start
            || self
                .windows
                .get(j + 1)
                .is_some_and(|n| n.units.start < old_units.end)
        {
            return None;
        }
        self.move_gap(e.side, j + 1);
        if offset != 0 {
            for next in &mut self.windows[j + 1..] {
                next.units.start = next.units.start.wrapping_add_signed(offset);
                next.units.end = next.units.end.wrapping_add_signed(offset);
            }
        }
        let w = &mut self.windows[j];
        if e.side == Source {
            w.pair.source = pair.source;
        } else {
            w.pair.target = pair.target;
        }
        w.units = units;
        w.cache = None;
        self.gaps[e.side as usize].1 += shift;
        Some(j)
    }

    fn update(&mut self, d: &Document, i: usize, e: &Splice) -> Option<usize> {
        let j = self.windows.partition_point(|w| w.units.end <= i);
        let (w_units, w_anchored, w_status, w_hard_cut) = {
            let w = self.windows.get(j)?;
            (w.units.clone(), w.anchored, w.pair.status, w.pair.hard_cut)
        };
        if !w_anchored
            || !w_units.contains(&i)
            || w_status != PairStatus::Ready
            || w_hard_cut
            || j > 0 && self.windows[j - 1].units.end > w_units.start
            || self
                .windows
                .get(j + 1)
                .is_some_and(|next| next.units.start < w_units.end)
        {
            return None;
        }
        let shift = (e.end - e.start) as isize - e.text.chars().count() as isize;
        let body = d.body(e.side);
        let [x, y] = core(body, d.at(i).range(e.side)?)?;
        if e.start < x
            || e.end > y
            || (e.text.chars().any(space) || body.slice(e.start..e.end).chars().any(space))
                && (e.start == x || e.end == y)
        {
            return None;
        }
        let mut p = self.pair_at(j);
        let r = if e.side == Source {
            &mut p.source
        } else {
            &mut p.target
        };
        r.end = r.end.checked_add_signed(shift)?;
        r.core_end = r.core_end.checked_add_signed(shift)?;
        // An insertion beyond trimmed padding can turn it into interior text.
        if i == w_units.start && r.core_start != x
            || i + 1 == w_units.end && r.core_end != y
            || r.core_end.checked_sub(r.core_start)? > self.limit
        {
            return None;
        }
        // Shrinking can admit the first row of the next window, or move
        // this window's first row into the previous one.
        if self.merge && shift < 0 {
            for k in [j, j + 1] {
                if k == 0 || k == self.windows.len() {
                    continue;
                }
                let left = &self.windows[k - 1];
                let right = &self.windows[k];
                if left.pair.status != PairStatus::Ready
                    || left.pair.hard_cut
                    || right.pair.status != PairStatus::Ready
                    || right.pair.hard_cut
                    || left.units.len() >= crate::formats::MAX_AUTO_ALIGNMENTS
                {
                    continue;
                }
                if right.units.is_empty() {
                    return None;
                }
                let first = right.units.start;
                // A split row can contribute just its first fragment.
                if self
                    .windows
                    .get(k + 1)
                    .is_some_and(|w| w.units.start == first)
                {
                    return None;
                }
                let prev = if k - 1 == j { p } else { self.pair_at(k - 1) };
                let next = d.at(first);
                if core(&d.source, next.s)?[1] - prev.source.core_start <= self.limit
                    && core(&d.target, next.t?)?[1] - prev.target.core_start <= self.limit
                {
                    return None;
                }
            }
        }
        self.move_gap(e.side, j + 1);
        let w = &mut self.windows[j];
        w.edge_trust = Window::edge_trust(&d.units[w.units.clone()]);
        if e.side == Source {
            w.pair.source = p.source;
        } else {
            w.pair.target = p.target;
        }
        w.cache = None;
        self.gaps[e.side as usize].1 += shift;
        Some(j)
    }

    fn project(&mut self, d: &Document, i: usize) -> Result<&Projection> {
        let p = self.pair_at(i);
        let w = &mut self.windows[p.index];
        if w.cache.is_none() {
            let a = [p.source.core_start, p.source.core_end];
            let b = [p.target.core_start, p.target.core_end];

            let rows = if self.unpaired {
                vec![]
            } else {
                d.rows_in(w.units.clone())
            };
            // Only a wholly inferred document delegates to sentence matching.
            let explicit = !(self.unpaired && d.inferred);
            let (links, reason, cut) = project_pair(&rows, &p, self.merge && explicit)?;
            let key = d.review_key(a, b, explicit, |_| review::links(&rows, a, b));
            w.cache = Some(Projection {
                links,
                key,
                hashes: [
                    protection::hash(&d.source, a),
                    protection::hash(&d.target, b),
                ],
                reason,
                cut,
            });
        }
        Ok(w.cache.as_ref().unwrap())
    }
}

impl ManuscriptSession {
    fn table(&mut self, settings: Option<(usize, bool)>) -> Result<(&Document, &mut ReviewTable)> {
        let (limit, merge) = settings
            .or_else(|| self.review.as_ref().map(|t| (t.limit, t.merge)))
            .unwrap_or((SEGMENT_LIMIT, true));
        if limit == 0 {
            return Err(INVALID.into());
        }
        if self
            .review
            .as_ref()
            .is_none_or(|t| t.limit != limit || t.merge != merge)
        {
            self.review = Some(ReviewTable::new(self, limit, merge));
        }
        Ok((&self.doc, self.review.as_mut().unwrap()))
    }

    pub fn review_slice(&mut self, from: usize, to: usize) -> Result<ReviewSlice> {
        self.review_range(SEGMENT_LIMIT, true, from, to)
    }

    pub fn review_range(
        &mut self,
        limit: usize,
        merge: bool,
        from: usize,
        to: usize,
    ) -> Result<ReviewSlice> {
        let (d, t) = self.table(Some((limit, merge)))?;
        let total = t.windows.len();
        let from = from.min(total);
        let to = to.min(total).max(from);
        let mut out = ReviewSlice {
            from,
            to,
            total,
            version: t.version,
            windows: (merge && !(t.unpaired && d.inferred)).then(Vec::new),
            pairs: vec![],
            reasons: vec![],
            cuts: vec![],
        };
        for i in from..to {
            let p = t.pair_at(i);
            let cached = t.project(d, i)?;
            out.pairs.push(p);
            if let Some(links) = &mut out.windows {
                links.push(cached.links.clone());
            }
            out.reasons.push(cached.reason);
            out.cuts.push(cached.cut);
        }
        Ok(out)
    }

    pub fn review_hashes(&mut self, from: usize, to: usize) -> Result<Vec<[String; 2]>> {
        let (d, t) = self.table(None)?;
        (from..to.min(t.windows.len()))
            .map(|i| Ok(t.project(d, i)?.hashes.clone()))
            .collect()
    }

    /// Range lookup is independent of the active review partition. A link
    /// crossed by a unit outside the queried range cannot certify its interior.
    pub fn review_keys_for_ranges(&self, ranges: &[[Span; 2]]) -> Vec<Option<String>> {
        let d = &self.doc;
        let explicit = !(self.stats.total == self.stats.pending && d.inferred);
        let crossed = &d.target_index().crossed;
        let key = |&[s, t]: &[Span; 2]| {
            d.review_key(s, t, explicit, |ranks| {
                let link = |i| {
                    let u = d.at(i);
                    let a = core(&d.source, u.s)?;
                    let b = core(&d.target, u.t?)?;
                    review::link(s, t, a, b, u.trust() && crossed.get(i) != Some(&true))
                };
                ranks.filter_map(link).collect()
            })
        };
        ranges.iter().map(key).collect()
    }

    pub fn review_keys(&mut self) -> Result<Vec<Option<String>>> {
        let (d, t) = self.table(None)?;
        (0..t.windows.len())
            .map(|i| Ok(t.project(d, i)?.key.clone()))
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn aligned(rows: &[(&str, &str)]) -> ManuscriptSession {
        let (mut source, mut target) = (String::new(), String::new());
        let mut links = vec![];
        for &(s, t) in rows {
            let (a, b) = (source.chars().count(), target.chars().count());
            source.push_str(s);
            target.push_str(t);
            links.push((
                [a, source.chars().count()],
                Some([b, target.chars().count()]),
            ));
        }
        let mut s =
            ManuscriptSession::reopen(&"1".repeat(32), &source, &target, Some(links), vec![])
                .unwrap();
        s.review_range(8, true, 0, usize::MAX).unwrap();
        s
    }

    fn check_edit(s: &mut ManuscriptSession, edit: Edit) -> ReviewDelta {
        let view = |s: &mut ManuscriptSession| s.review_range(8, true, 0, usize::MAX).unwrap();
        let links = view(s).windows;
        let before = s.review_hashes(0, usize::MAX).unwrap();
        let delta = s.edit(edit.clone(), false).unwrap().review.unwrap();
        let mut fresh = ManuscriptSession::from_document(s.doc.materialized());
        let expected = view(&mut fresh);
        assert_eq!(json!(view(s)), json!(expected), "{edit:?}");
        assert_eq!(delta.window_count, expected.total);
        assert_eq!(s.review_keys().unwrap(), fresh.review_keys().unwrap());
        let after = fresh.review_hashes(0, usize::MAX).unwrap();
        assert_eq!(s.review_hashes(0, usize::MAX).unwrap(), after, "{edit:?}");
        if !delta.window_structural_change {
            assert_eq!(before.len(), after.len());
            for (i, (old, new)) in before.iter().zip(after).enumerate() {
                let same_links =
                    links.as_ref().map(|w| &w[i]) == expected.windows.as_ref().map(|w| &w[i]);
                assert!(
                    (old == &new && same_links) || delta.changed_windows.contains(&i),
                    "missed window {i} for {edit:?}"
                );
            }
        }
        delta
    }

    #[test]
    fn pending_paragraphs_match_repartition_across_the_limit_and_history() {
        let source = "甲乙丙丁。\n\n一二三四五六七\n\n月🌙光。";
        let target = "Alpha\n\nExample\n\nMoon.";
        let mut s =
            ManuscriptSession::reopen(&"1".repeat(32), source, target, None, vec![]).unwrap();
        let before = s.save_state_json(false).unwrap();
        let delta = check_edit(&mut s, Edit::text(Source, 9, 9, "🌊".into()));
        assert_eq!(delta.changed_windows, [1]);
        assert!(s.review.as_ref().unwrap().unpaired);
        let after = s.save_state_json(false).unwrap();
        s.undo().unwrap();
        assert_eq!(before, s.save_state_json(false).unwrap());
        s.redo().unwrap();
        assert_eq!(after, s.save_state_json(false).unwrap());
        check_edit(&mut s, Edit::text(Source, 10, 10, "九".into()));
        check_edit(&mut s, Edit::text(Source, 6, 6, "新".into()));
        check_edit(&mut s, Edit::text(Source, 3, 10, "\r\n\r\n".into()));
    }

    #[test]
    fn typing_after_trailing_space_extends_the_review_core() {
        let mut s = aligned(&[("甲", "A")]);
        check_edit(&mut s, Edit::text(Source, 1, 1, " ".into()));
        check_edit(&mut s, Edit::text(Source, 2, 2, "乙".into()));
        assert_eq!(
            s.review_range(8, true, 0, 1).unwrap().pairs[0]
                .source
                .core_end,
            3
        );
    }

    #[test]
    fn equal_length_replacement_invalidates_both_fragments() {
        let text = "甲乙丙丁。戊己庚辛。";
        let mut s = aligned(&[(text, text)]);
        let delta = check_edit(&mut s, Edit::text(Target, 3, 7, "壹。贰叁".into()));
        assert_eq!(delta.changed_windows, [0, 1]);
    }

    #[test]
    fn trust_change_reaches_the_first_fragment_merged_with_a_previous_unit() {
        let long = "戊己庚辛。壬癸子丑寅。卯辰巳午未。";
        let mut s = aligned(&[("甲乙。", "甲乙。"), (long, long)]);
        let links = |s: &mut ManuscriptSession| {
            s.review_range(8, true, 0, 1)
                .unwrap()
                .windows
                .unwrap()
                .remove(0)
        };
        let before = links(&mut s);
        assert_eq!(before, [[0, 3, 0, 3], [3, 8, 3, 8]]);
        let delta = check_edit(&mut s, Edit::text(Source, 12, 16, "壹。贰叁".into()));
        assert_eq!(delta.changed_windows, [0, 1, 2]);
        let after = links(&mut s);
        assert_eq!(after, [[0, 3, 0, 3]]);
        assert_eq!(s.undo().unwrap().review.unwrap().changed_windows, [0, 1, 2]);
        assert_eq!(links(&mut s), before);
        assert_eq!(s.redo().unwrap().review.unwrap().changed_windows, [0, 1, 2]);
        assert_eq!(links(&mut s), after);
    }

    #[test]
    fn shortening_a_row_can_admit_the_next_rows_first_fragment() {
        let long = "戊己庚辛。壬癸子丑寅。";
        let mut s = aligned(&[("甲乙。", "甲乙丙丁。"), (long, long)]);
        assert_eq!(s.review.as_ref().unwrap().windows.len(), 3);
        let delta = check_edit(&mut s, Edit::text(Target, 1, 3, String::new()));
        assert!(delta.window_structural_change);
        assert_eq!(delta.window_count, 2);
    }

    #[test]
    fn incremental_windows_match_repartition_after_mixed_edits() {
        let mut seed = 12345u32;
        let mut pick = |n| {
            seed = seed.wrapping_mul(1664525).wrapping_add(1013904223);
            (seed >> 8) as usize % n
        };
        for _ in 0..12 {
            let long = "戊己庚辛。壬癸子丑寅。";
            let mut s = aligned(&[("甲乙。", "甲乙丙丁。"), (long, long), ("月。", "星。")]);
            for _ in 0..12 {
                let side = [Source, Target][pick(2)];
                let n = s.doc.body(side).len_chars();
                let start = pick(n + 1);
                let end = (start + pick(4)).min(n);
                let text = ["", " ", "月", "🌙。", " 新 "][pick(5)];
                check_edit(&mut s, Edit::text(side, start, end, text.into()));
            }
        }
    }

    #[test]
    fn pending_split_and_target_edits_keep_neighbour_projections() {
        let source = "甲乙丙丁戊\n\n一二三四五\n\n春夏秋冬月";
        let target = "ABCDE\n\nFGHIJ\n\nKLMNO";
        let mut s = ManuscriptSession::open(&"1".repeat(32), source, target).unwrap();
        let compare = |s: &mut ManuscriptSession| {
            let mut fresh = ManuscriptSession::from_document(s.doc.materialized());
            assert_eq!(json!(s.unit_stats()), json!(fresh.unit_stats()));
            assert_eq!(s.state_digest(), fresh.state_digest());
            assert_eq!(
                s.save_state_json(false).unwrap(),
                fresh.save_state_json(false).unwrap()
            );
            assert_eq!(
                json!(s.review_range(8, true, 0, 10).unwrap()),
                json!(fresh.review_range(8, true, 0, 10).unwrap())
            );
            assert_eq!(s.review_keys().unwrap(), fresh.review_keys().unwrap());
            assert_eq!(
                s.review_hashes(0, 10).unwrap(),
                fresh.review_hashes(0, 10).unwrap()
            );
        };
        compare(&mut s);
        let check = |s: &mut ManuscriptSession| {
            let table = s.review.as_ref().unwrap();
            assert_eq!(table.windows.len(), 3);
            assert!(table.windows[0].cache.is_some() && table.windows[2].cache.is_some());
            compare(s);
        };
        for e in [
            Edit::text(Source, 9, 9, "\n".into()),
            Edit::text(Source, 9, 10, String::new()),
            Edit::text(Target, 9, 9, "🌙".into()),
            Edit::text(Target, 9, 10, String::new()),
        ] {
            s.edit(e, false).unwrap();
            assert!(matches!(
                &s.journal.back().unwrap().changes[0].entry,
                UndoEntry::Patch { .. }
            ));
            check(&mut s);
            s.undo().unwrap();
            check(&mut s);
            s.redo().unwrap();
            check(&mut s);
        }
    }

    #[test]
    fn target_deletion_reindexes_links_across_both_moving_gaps() {
        let mut s = aligned(&[("甲乙丙", "abc"); 12]);
        for e in [
            Edit::text(Source, 4, 4, "🌙".into()),
            Edit::text(Target, 2, 2, "🌙".into()),
        ] {
            check_edit(&mut s, e);
        }
        let before = s.save_state_json(false).unwrap();
        let mut flat = s.doc.materialized();
        let edit = Edit::text(Target, 8, 15, String::new());
        flat.edits(vec![edit.clone()], &s.doc.units).unwrap();
        check_edit(&mut s, edit);
        assert!(matches!(
            &s.journal.back().unwrap().changes[0].entry,
            UndoEntry::Patch { .. }
        ));
        assert_eq!(s.save_state_json(false).unwrap(), flat.save(false).unwrap());
        s.undo().unwrap();
        assert_eq!(s.save_state_json(false).unwrap(), before);
        s.redo().unwrap();
        assert_eq!(s.save_state_json(false).unwrap(), flat.save(false).unwrap());
    }

    #[test]
    fn invalidated_review_repartitions_once_per_batch_and_history_step() {
        let source = vec!["甲乙丙丁"; 3200].join("\n");
        let mut s = ManuscriptSession::open(&"1".repeat(32), &source, "").unwrap();
        s.review_slice(0, usize::MAX).unwrap();
        let edits = vec![
            Edit::text(Source, 15002, 15002, "\n\n".into()),
            Edit::text(Source, 10002, 10002, "月".into()),
            Edit::text(Source, 5002, 5002, "光".into()),
            Edit::text(Source, 2, 2, "🌙".into()),
        ];
        let check = |s: &mut ManuscriptSession, step: Step| {
            assert_eq!(PARTITIONS.with(|n| n.get()), 1);
            let mut fresh = ManuscriptSession::from_document(s.doc.materialized());
            let expected = fresh.review_slice(0, usize::MAX).unwrap();
            assert_eq!(step.review.unwrap().window_count, expected.total);
            assert_eq!(
                json!(s.review_slice(0, usize::MAX).unwrap()),
                json!(expected)
            );
            assert_eq!(
                s.review_hashes(0, usize::MAX).unwrap(),
                fresh.review_hashes(0, usize::MAX).unwrap()
            );
            PARTITIONS.with(|n| n.set(0));
        };
        PARTITIONS.with(|n| n.set(0));
        let step = s.edit_batch(edits, false).unwrap();
        check(&mut s, step);
        let step = s.undo().unwrap();
        check(&mut s, step);
        let step = s.redo().unwrap();
        check(&mut s, step);
    }

    #[test]
    fn distant_cursors_keep_only_touching_rows_in_one_transaction() {
        let source = vec!["甲乙丙丁"; 3200].join("\n");
        let mut s = ManuscriptSession::open(&"1".repeat(32), &source, "").unwrap();
        let before = s.save_state_json(false).unwrap();
        let edits = vec![
            Edit::text(Source, 15002, 15002, "\n".into()),
            Edit::text(Source, 10001, 10013, String::new()),
            Edit::text(Source, 5004, 5005, String::new()),
            Edit::text(Source, 2, 2, "🌙".into()),
        ];
        s.edit_batch(edits, false).unwrap();
        let changes = &s.journal.back().unwrap().changes;
        assert_eq!(changes.len(), 4);
        for change in changes {
            let UndoEntry::Patch { units, .. } = &change.entry else {
                panic!("unexpected snapshot")
            };
            assert!(units.len() <= 4);
        }
        let after = s.save_state_json(false).unwrap();
        assert_eq!(s.undo().unwrap().splices.len(), 4);
        assert_eq!(s.save_state_json(false).unwrap(), before);
        assert_eq!(s.redo().unwrap().splices.len(), 4);
        assert_eq!(s.save_state_json(false).unwrap(), after);
    }

    #[test]
    fn offscreen_edits_do_not_hash_unrequested_windows() {
        let text = vec!["abc"; 150].join("\n");
        let links = (0..150)
            .map(|i| {
                let span = [4 * i, 4 * i + 3];
                (span, Some(span))
            })
            .collect();
        let mut s = ManuscriptSession::reopen(
            "11111111111111111111111111111111",
            &text,
            &text,
            Some(links),
            vec![],
        )
        .unwrap();
        let keys = s.review_keys().unwrap();
        assert_eq!(keys.len(), 3);
        let unchanged = s.review.as_ref().unwrap().windows[0]
            .cache
            .as_ref()
            .unwrap()
            .key
            .as_ref()
            .unwrap()
            .as_ptr();
        let query = r#"{"op":"review_keys","ranges":[[[0,3],[0,3]]]}"#;
        let reply: Vec<Option<String>> =
            serde_json::from_str(&s.request_json(query).unwrap()).unwrap();
        assert_eq!(reply, s.review_keys_for_ranges(&[[[0, 3], [0, 3]]]));
        assert_eq!(s.review.as_ref().unwrap().windows.len(), 3);
        let review = s
            .edit(Edit::text(Target, 560, 560, "x".into()), false)
            .unwrap()
            .review
            .unwrap();
        assert_eq!(review.changed_windows, [2]);
        assert!(!review.window_structural_change);
        s.review_slice(0, 1).unwrap();
        let windows = &s.review.as_ref().unwrap().windows;
        assert_eq!(
            windows[0]
                .cache
                .as_ref()
                .unwrap()
                .key
                .as_ref()
                .unwrap()
                .as_ptr(),
            unchanged
        );
        assert!(windows[2].cache.is_none());
        let updated = s.review_keys().unwrap();
        assert_eq!(keys[..2], updated[..2]);
        assert_ne!(keys[2], updated[2]);
    }

    fn assert_review_matches_fresh(s: &mut ManuscriptSession, limit: usize) {
        let before_partitions = PARTITIONS.with(|n| n.get());
        let actual_range = s.review_range(limit, true, 0, usize::MAX).unwrap();
        let actual_keys = s.review_keys().unwrap();
        let actual_hashes = s.review_hashes(0, usize::MAX).unwrap();
        assert_eq!(PARTITIONS.with(|n| n.get()), before_partitions);
        let mut fresh = ManuscriptSession::from_document(s.doc.materialized());
        assert_eq!(s.state_digest(), fresh.state_digest());
        assert_eq!(
            json!(actual_range),
            json!(fresh.review_range(limit, true, 0, usize::MAX).unwrap())
        );
        assert_eq!(actual_keys, fresh.review_keys().unwrap());
        assert_eq!(actual_hashes, fresh.review_hashes(0, usize::MAX).unwrap());
        PARTITIONS.with(|n| n.set(before_partitions));
    }

    #[test]
    fn typing_after_structural_target_paste_does_not_repartition() {
        let source = vec!["甲".repeat(1000); 4].join("\n\n");
        let target = vec!["A".repeat(1000); 4].join("\n\n");
        let mut s = ManuscriptSession::open(&"1".repeat(32), &source, "").unwrap();
        let initial = s.review_slice(0, 0).unwrap();
        assert_eq!(initial.total, 1);

        PARTITIONS.with(|n| n.set(0));
        let paste = s
            .edit(Edit::text(Target, 0, 0, target), false)
            .unwrap()
            .review
            .unwrap();
        assert!(paste.window_structural_change);
        assert_eq!(paste.window_count, 4);
        assert_eq!(PARTITIONS.with(|n| n.get()), 1);

        PARTITIONS.with(|n| n.set(0));
        for i in 0..5 {
            let delta = s
                .edit(Edit::text(Target, 1050 + i, 1050 + i, "b".into()), false)
                .unwrap()
                .review
                .unwrap();
            assert!(!delta.window_structural_change);
            assert_eq!(delta.window_count, 4);
            assert_eq!(delta.changed_windows, [1]);
        }
        for i in 0..5 {
            let delta = s
                .edit(Edit::text(Source, 2050 + i, 2050 + i, "乙".into()), false)
                .unwrap()
                .review
                .unwrap();
            assert!(!delta.window_structural_change);
            assert_eq!(delta.window_count, 4);
            assert_eq!(delta.changed_windows, [2]);
        }
        assert_eq!(PARTITIONS.with(|n| n.get()), 0);
        assert_review_matches_fresh(&mut s, SEGMENT_LIMIT);
    }

    #[test]
    fn paragraph_split_merge_and_history_keep_incremental_typing_fast() {
        let limit = 20;
        let source = format!("{}\n\n{}", "甲".repeat(20), "乙".repeat(10));
        let target = format!("{}\n\n{}", "A".repeat(20), "B".repeat(10));
        let mut s = ManuscriptSession::open(&"1".repeat(32), &source, &target).unwrap();
        assert_eq!(s.review_range(limit, true, 0, 0).unwrap().total, 2);

        PARTITIONS.with(|n| n.set(0));
        let split = s
            .edit_batch(
                vec![
                    Edit::text(Source, 10, 10, "\n\n".into()),
                    Edit::text(Target, 10, 10, "\n\n".into()),
                ],
                false,
            )
            .unwrap()
            .review
            .unwrap();
        assert!(split.window_structural_change);
        assert_eq!(split.window_count, 3);
        assert_eq!(PARTITIONS.with(|n| n.get()), 1);

        PARTITIONS.with(|n| n.set(0));
        for (edit, expected_window) in [
            (Edit::text(Target, 5, 5, "x".into()), 0),
            (Edit::text(Source, 17, 17, "丙".into()), 1),
            (Edit::text(Target, 30, 30, "y".into()), 2),
        ] {
            let delta = s.edit(edit, false).unwrap().review.unwrap();
            assert!(!delta.window_structural_change);
            assert_eq!(delta.window_count, 3);
            assert_eq!(delta.changed_windows, [expected_window]);
        }
        assert_eq!(PARTITIONS.with(|n| n.get()), 0);
        assert_review_matches_fresh(&mut s.fork(), limit);

        PARTITIONS.with(|n| n.set(0));
        for _ in 0..3 {
            let delta = s.undo().unwrap().review.unwrap();
            assert!(!delta.window_structural_change);
            assert_eq!(delta.window_count, 3);
        }
        assert_eq!(PARTITIONS.with(|n| n.get()), 0);

        let undone_split = s.undo().unwrap().review.unwrap();
        assert!(undone_split.window_structural_change);
        assert_eq!(undone_split.window_count, 2);
        assert_eq!(PARTITIONS.with(|n| n.get()), 1);

        PARTITIONS.with(|n| n.set(0));
        let redone_split = s.redo().unwrap().review.unwrap();
        assert!(redone_split.window_structural_change);
        assert_eq!(redone_split.window_count, 3);
        assert_eq!(PARTITIONS.with(|n| n.get()), 1);

        PARTITIONS.with(|n| n.set(0));
        let after_redo = s
            .edit(Edit::text(Target, 17, 17, "z".into()), false)
            .unwrap()
            .review
            .unwrap();
        assert!(!after_redo.window_structural_change);
        assert_eq!(after_redo.window_count, 3);
        assert_eq!(after_redo.changed_windows, [1]);
        assert_eq!(PARTITIONS.with(|n| n.get()), 0);
        assert_review_matches_fresh(&mut s.fork(), limit);

        s.undo().unwrap();
        PARTITIONS.with(|n| n.set(0));
        let merged = s
            .edit_batch(
                vec![
                    Edit::text(Source, 10, 12, String::new()),
                    Edit::text(Target, 10, 12, String::new()),
                ],
                false,
            )
            .unwrap()
            .review
            .unwrap();
        assert!(merged.window_structural_change);
        assert_eq!(merged.window_count, 2);
        assert_eq!(PARTITIONS.with(|n| n.get()), 1);

        PARTITIONS.with(|n| n.set(0));
        for edit in [
            Edit::text(Target, 27, 27, "w".into()),
            Edit::text(Source, 27, 27, "丁".into()),
        ] {
            let delta = s.edit(edit, false).unwrap().review.unwrap();
            assert!(!delta.window_structural_change);
            assert_eq!(delta.window_count, 2);
            assert_eq!(delta.changed_windows, [1]);
        }
        assert_eq!(PARTITIONS.with(|n| n.get()), 0);
        assert_review_matches_fresh(&mut s.fork(), limit);

        s.undo().unwrap();
        s.undo().unwrap();
        PARTITIONS.with(|n| n.set(0));
        let undone_merge = s.undo().unwrap().review.unwrap();
        assert!(undone_merge.window_structural_change);
        assert_eq!(undone_merge.window_count, 3);
        assert_eq!(PARTITIONS.with(|n| n.get()), 1);

        PARTITIONS.with(|n| n.set(0));
        let after_undo_merge = s
            .edit(Edit::text(Source, 17, 17, "戊".into()), false)
            .unwrap()
            .review
            .unwrap();
        assert!(!after_undo_merge.window_structural_change);
        assert_eq!(after_undo_merge.window_count, 3);
        assert_eq!(after_undo_merge.changed_windows, [1]);
        assert_eq!(PARTITIONS.with(|n| n.get()), 0);
        assert_review_matches_fresh(&mut s, limit);
    }

    #[test]
    fn typing_after_paired_structural_rebuild_uses_incremental_update() {
        let long = "戊己庚辛。壬癸子丑寅。";
        let mut s = aligned(&[("甲乙。", "甲乙丙丁。"), (long, long), ("日月星。", "Sun.")]);
        assert_eq!(s.review.as_ref().unwrap().windows.len(), 4);

        PARTITIONS.with(|n| n.set(0));
        let shrunk = s
            .edit(Edit::text(Target, 1, 3, String::new()), false)
            .unwrap()
            .review
            .unwrap();
        assert!(shrunk.window_structural_change);
        assert_eq!(shrunk.window_count, 3);
        assert_eq!(PARTITIONS.with(|n| n.get()), 1);

        PARTITIONS.with(|n| n.set(0));
        for i in 0..3 {
            let delta = s
                .edit(Edit::text(Target, 16 + i, 16 + i, "s".into()), false)
                .unwrap()
                .review
                .unwrap();
            assert!(!delta.window_structural_change);
            assert_eq!(delta.window_count, 3);
            assert_eq!(delta.changed_windows, [2]);
        }
        assert_eq!(PARTITIONS.with(|n| n.get()), 0);
        assert_review_matches_fresh(&mut s, 8);
    }

    #[test]
    fn clearing_paired_target_keeps_unpaired_source_typing_incremental() {
        let mut s = aligned(&[
            ("甲乙丙丁戊己。", "ABCDEF."),
            ("一二三四五六。", "GHIJKL."),
            ("春夏秋冬星月。", "MNOPQR."),
        ]);
        assert!(!s.review.as_ref().unwrap().unpaired);
        assert_eq!(s.review.as_ref().unwrap().windows.len(), 3);

        PARTITIONS.with(|n| n.set(0));
        let cleared = s
            .edit(Edit::text(Target, 0, 21, String::new()), false)
            .unwrap()
            .review
            .unwrap();
        assert!(cleared.window_structural_change);
        assert_eq!(cleared.window_count, 1);
        assert!(s.review.as_ref().unwrap().unpaired);
        assert_eq!(PARTITIONS.with(|n| n.get()), 1);

        PARTITIONS.with(|n| n.set(0));
        for i in 0..5 {
            let delta = s
                .edit(Edit::text(Source, 3 + i, 3 + i, "新".into()), false)
                .unwrap()
                .review
                .unwrap();
            assert!(!delta.window_structural_change);
            assert_eq!(delta.window_count, 1);
            assert_eq!(delta.changed_windows, [0]);
        }
        assert_eq!(PARTITIONS.with(|n| n.get()), 0);
        assert_review_matches_fresh(&mut s, 8);
    }

    #[test]
    fn half_translated_with_omitted_untranslated_and_crossed_updates_incrementally() {
        let source = "甲乙丙丁戊。\n\n跳过段落一。\n\n未译段落二。\n\n己庚辛壬癸。";
        let target = "Alpha.\n\nOmega.";
        let mut s = ManuscriptSession::reopen(
            &"1".repeat(32),
            source,
            target,
            Some(vec![
                ([0, 6], Some([0, 6])),
                ([8, 14], None),
                ([16, 22], None),
                ([24, 30], Some([8, 14])),
            ]),
            vec![],
        )
        .unwrap();
        s.request_json(
            &json!({
                "op": "align",
                "action": "omit",
                "pairs": [{"source": {"start": 8, "end": 14}, "target": null}]
            })
            .to_string(),
        )
        .unwrap();
        let slice = s.review_range(24, true, 0, usize::MAX).unwrap();
        assert_eq!(slice.total, 4);
        assert_eq!(slice.pairs[0].status, PairStatus::Ready);
        assert_eq!(slice.pairs[1].status, PairStatus::Untranslated);
        assert_eq!(slice.pairs[2].status, PairStatus::Untranslated);
        assert_eq!(slice.pairs[3].status, PairStatus::Ready);

        PARTITIONS.with(|n| n.set(0));
        // 10 edits inside the translated window before omitted/untranslated segments.
        for i in 0..5 {
            let at = s.doc.at(0).t.unwrap()[0] + 2 + i;
            let delta = s
                .edit(Edit::text(Target, at, at, "x".into()), false)
                .unwrap()
                .review
                .unwrap();
            assert!(!delta.window_structural_change);
            assert_eq!(delta.changed_windows, [0]);
        }
        for i in 0..5 {
            let at = s.doc.at(0).s[0] + 2 + i;
            let delta = s
                .edit(Edit::text(Source, at, at, "新".into()), false)
                .unwrap()
                .review
                .unwrap();
            assert!(!delta.window_structural_change);
            assert_eq!(delta.changed_windows, [0]);
        }
        // Shrink window 0 right before an Untranslated window (tests shift < 0 neighbour check).
        let del_t = s.doc.at(0).t.unwrap()[0] + 2;
        let delta = s
            .edit(Edit::text(Target, del_t, del_t + 1, String::new()), false)
            .unwrap()
            .review
            .unwrap();
        assert!(!delta.window_structural_change);
        assert_eq!(delta.changed_windows, [0]);

        // 10 edits inside the translated window after omitted/untranslated segments.
        for i in 0..5 {
            let at = s.doc.at(3).t.unwrap()[0] + 2 + i;
            let delta = s
                .edit(Edit::text(Target, at, at, "y".into()), false)
                .unwrap()
                .review
                .unwrap();
            assert!(!delta.window_structural_change);
            assert_eq!(delta.changed_windows, [3]);
        }
        for i in 0..5 {
            let at = s.doc.at(3).s[0] + 2 + i;
            let delta = s
                .edit(Edit::text(Source, at, at, "旧".into()), false)
                .unwrap()
                .review
                .unwrap();
            assert!(!delta.window_structural_change);
            assert_eq!(delta.changed_windows, [3]);
        }
        let del_s = s.doc.at(3).s[0] + 2;
        let delta = s
            .edit(Edit::text(Source, del_s, del_s + 1, String::new()), false)
            .unwrap()
            .review
            .unwrap();
        assert!(!delta.window_structural_change);
        assert_eq!(delta.changed_windows, [3]);
        assert_eq!(PARTITIONS.with(|n| n.get()), 0);
        assert_review_matches_fresh(&mut s, 24);

        // Undo & redo stay incremental and exact.
        PARTITIONS.with(|n| n.set(0));
        for _ in 0..4 {
            let delta = s.undo().unwrap().review.unwrap();
            assert!(!delta.window_structural_change);
        }
        for _ in 0..4 {
            let delta = s.redo().unwrap().review.unwrap();
            assert!(!delta.window_structural_change);
        }
        assert_eq!(PARTITIONS.with(|n| n.get()), 0);
        assert_review_matches_fresh(&mut s, 24);

        // Crossed links + loose unpaired target gap alongside an uncrossed Ready window.
        let crossed_src = "一二三\n\n四五六\n\n七八九\n\n十百千";
        let crossed_tgt = "BBB\n\nAAA\n\nLOOSE\n\nCCC";
        let mut sc = ManuscriptSession::reopen(
            &"2".repeat(32),
            crossed_src,
            crossed_tgt,
            Some(vec![
                ([0, 3], Some([5, 8])),
                ([5, 8], Some([0, 3])),
                ([10, 13], None),
                ([15, 18], Some([17, 20])),
            ]),
            vec![],
        )
        .unwrap();
        assert!(!sc.doc.target_index().ranks.is_empty());
        let cslice = sc.review_range(24, true, 0, usize::MAX).unwrap();
        let last = cslice.total - 1;
        assert_eq!(cslice.pairs[last].status, PairStatus::Ready);

        PARTITIONS.with(|n| n.set(0));
        for i in 0..4 {
            let at = sc.doc.at(3).t.unwrap()[0] + 1 + i;
            let delta = sc
                .edit(Edit::text(Target, at, at, "z".into()), false)
                .unwrap()
                .review
                .unwrap();
            assert!(!delta.window_structural_change);
            assert_eq!(delta.changed_windows, [last]);
        }
        for i in 0..4 {
            let at = sc.doc.at(3).s[0] + 1 + i;
            let delta = sc
                .edit(Edit::text(Source, at, at, "万".into()), false)
                .unwrap()
                .review
                .unwrap();
            assert!(!delta.window_structural_change);
            assert_eq!(delta.changed_windows, [last]);
        }
        let at = sc.doc.at(3).t.unwrap()[0] + 1;
        let delta = sc
            .edit(Edit::text(Target, at, at + 1, String::new()), false)
            .unwrap()
            .review
            .unwrap();
        assert!(!delta.window_structural_change);
        assert_eq!(delta.changed_windows, [last]);
        assert_eq!(PARTITIONS.with(|n| n.get()), 0);
        assert_review_matches_fresh(&mut sc, 24);
    }

    #[test]
    fn unpaired_end_of_paragraph_and_space_adjacent_typing_stays_incremental() {
        // Part 1: Untranslated multi-paragraph manuscript (empty target).
        let mut s =
            ManuscriptSession::open(&"1".repeat(32), "甲乙丙丁\n\nHello world\n\n最后一段", "")
                .unwrap();
        assert_eq!(s.review_slice(0, usize::MAX).unwrap().total, 1);

        PARTITIONS.with(|n| n.set(0));
        // End of paragraph 0 (right before \n\n): CJK, space, word, backspace.
        for (start, end, text) in [
            (4, 4, "戊"),
            (5, 5, " "),
            (6, 6, "己"),
            (6, 7, ""),
            // Space-adjacent inside paragraph 1 ("Hello world" -> starts at 8).
            (14, 14, "big "),
            (18, 18, "rust"),
            (21, 22, ""),
        ] {
            let delta = s
                .edit(Edit::text(Source, start, end, text.into()), false)
                .unwrap()
                .review
                .unwrap();
            assert!(!delta.window_structural_change);
            assert_eq!(delta.changed_windows, [0]);
            assert_eq!(PARTITIONS.with(|n| n.get()), 0);
            assert_review_matches_fresh(&mut s.fork(), SEGMENT_LIMIT);
        }
        // End of last paragraph (EOF): append Chinese, space, ASCII word, backspace.
        for text in ["落", " ", "e", "n", "d"] {
            let end = s.text_len(Source);
            let delta = s
                .edit(Edit::text(Source, end, end, text.into()), false)
                .unwrap()
                .review
                .unwrap();
            assert!(!delta.window_structural_change);
            assert_eq!(delta.changed_windows, [0]);
            assert_eq!(PARTITIONS.with(|n| n.get()), 0);
            assert_review_matches_fresh(&mut s.fork(), SEGMENT_LIMIT);
        }
        let end = s.text_len(Source);
        let delta = s
            .edit(Edit::text(Source, end - 1, end, String::new()), false)
            .unwrap()
            .review
            .unwrap();
        assert!(!delta.window_structural_change);
        assert_eq!(delta.changed_windows, [0]);
        assert_eq!(PARTITIONS.with(|n| n.get()), 0);
        assert_review_matches_fresh(&mut s.fork(), SEGMENT_LIMIT);

        // Inserting \n\n at paragraph end must still trigger repartition.
        PARTITIONS.with(|n| n.set(0));
        let eof = s.text_len(Source);
        s.edit(Edit::text(Source, eof, eof, "\n\n".into()), false)
            .unwrap();
        assert_eq!(PARTITIONS.with(|n| n.get()), 1);
        assert_review_matches_fresh(&mut s, SEGMENT_LIMIT);

        // Part 2: Unpaired bilingual multi-paragraph manuscript (3 Ready windows).
        let limit = 30;
        let src = "甲乙丙丁戊己庚辛壬癸子丑寅卯辰\n\n一二三四五六七八九十甲乙丙丁戊\n\n春夏秋冬日月星辰风花雪月天地人";
        let tgt = "Alpha beta gamma\n\nDelta epsilon eta\n\nTheta iota kappa";
        let mut b = ManuscriptSession::open(&"2".repeat(32), src, tgt).unwrap();
        assert_eq!(b.review_range(limit, true, 0, usize::MAX).unwrap().total, 3);

        PARTITIONS.with(|n| n.set(0));
        // End of paragraph 0 on Source (core_end == 15) and Target (core_end == 16):
        // append chars, trailing space, next word, backspace, and interior space-adjacent edit.
        for (side, start, end, text, win) in [
            (Source, 15, 15, "巳", 0),
            (Source, 16, 16, " ", 0),
            (Source, 17, 17, "午", 0),
            (Source, 17, 18, "", 0),
            (Source, 16, 17, "", 0),
            (Source, 15, 16, "", 0),
            (Target, 16, 16, " ", 0),
            (Target, 17, 17, "z", 0),
            (Target, 6, 6, "x", 0),
            (Target, 6, 7, "", 0),
            (Target, 17, 18, "", 0),
            (Target, 16, 17, "", 0),
        ] {
            let delta = b
                .edit(Edit::text(side, start, end, text.into()), false)
                .unwrap()
                .review
                .unwrap();
            assert!(!delta.window_structural_change);
            assert_eq!(delta.changed_windows, [win]);
            assert_eq!(PARTITIONS.with(|n| n.get()), 0);
            assert_review_matches_fresh(&mut b.fork(), limit);
        }
        // End of last paragraph (EOF) on both sides.
        for side in [Source, Target] {
            for text in [" ", "X", "Y"] {
                let end = b.text_len(side);
                let delta = b
                    .edit(Edit::text(side, end, end, text.into()), false)
                    .unwrap()
                    .review
                    .unwrap();
                assert!(!delta.window_structural_change);
                assert_eq!(delta.changed_windows, [2]);
                assert_eq!(PARTITIONS.with(|n| n.get()), 0);
                assert_review_matches_fresh(&mut b.fork(), limit);
            }
            for _ in 0..3 {
                let end = b.text_len(side);
                let delta = b
                    .edit(Edit::text(side, end - 1, end, String::new()), false)
                    .unwrap()
                    .review
                    .unwrap();
                assert!(!delta.window_structural_change);
                assert_eq!(delta.changed_windows, [2]);
                assert_eq!(PARTITIONS.with(|n| n.get()), 0);
                assert_review_matches_fresh(&mut b.fork(), limit);
            }
        }

        // Inserting \n\n at end of paragraph 0 triggers repartition.
        PARTITIONS.with(|n| n.set(0));
        b.edit(Edit::text(Source, 15, 15, "\n\n".into()), false)
            .unwrap();
        assert_eq!(PARTITIONS.with(|n| n.get()), 1);
        assert_review_matches_fresh(&mut b.fork(), limit);
        b.undo().unwrap();

        // Deleting an entire paragraph triggers repartition.
        PARTITIONS.with(|n| n.set(0));
        let deleted = b
            .edit(Edit::text(Source, 17, 32, String::new()), false)
            .unwrap()
            .review
            .unwrap();
        assert!(deleted.window_structural_change);
        assert_eq!(PARTITIONS.with(|n| n.get()), 1);
        assert_review_matches_fresh(&mut b, limit);
    }

    #[test]
    fn equal_length_space_replacement_merges_interior_paragraph_into_previous_window() {
        let limit = 10;
        let mut s =
            ManuscriptSession::open(&"3".repeat(32), "123456\n\n789\n\nab", "1234\n\n78\n\nab")
                .unwrap();
        let before = s.review_range(limit, true, 0, usize::MAX).unwrap();
        assert_eq!(before.total, 2);
        assert_eq!(before.pairs[0].source.core_end, 6);

        PARTITIONS.with(|n| n.set(0));
        s.edit(Edit::text(Source, 10, 11, " ".into()), false)
            .unwrap();
        assert_eq!(PARTITIONS.with(|n| n.get()), 1);
        let after = s.review_range(limit, true, 0, usize::MAX).unwrap();
        assert_eq!(after.total, 2);
        assert_eq!(after.pairs[0].source.core_end, 10);
        assert_review_matches_fresh(&mut s, limit);

        s.undo().unwrap();
        assert_review_matches_fresh(&mut s, limit);
        s.redo().unwrap();
        assert_review_matches_fresh(&mut s, limit);
    }
}
