//! Reuse the segmentation contract. Ordinary aligned windows are anchored
//! to a source occurrence, so moving an entire suffix changes no windows.
use super::*;
use crate::segmentation::{PairStatus, Region, SEGMENT_LIMIT, SEGMENTATION_VERSION, SegmentPair};
use review::{Link, project_pair};

#[derive(Clone)]
struct Window {
    units: std::ops::Range<usize>,
    anchor: Option<[usize; 2]>,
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

impl Window {
    // Only the first and last units can have fragments in other windows.
    fn edge_trust(rows: &[Unit]) -> [bool; 2] {
        [rows.first(), rows.last()].map(|u| u.is_some_and(Unit::trust))
    }

    fn pair(&self, d: &Document) -> SegmentPair {
        let mut p = self.pair;
        if let Some([a, b]) = self.anchor {
            let u = d.at(self.units.start);
            shift_region(&mut p.source, u.s[0].wrapping_sub(a));
            shift_region(&mut p.target, u.t.unwrap()[0].wrapping_sub(b));
        }
        p
    }
}

#[derive(Clone)]
pub(super) struct ReviewTable {
    windows: Vec<Window>,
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
                    let source = changed(Source, old.pair.source, new.pair.source);
                    let target = changed(Target, old.pair.target, new.pair.target);
                    if source
                        || target
                        || old.edge_trust != new.edge_trust
                        || old.pair.status != new.pair.status
                        || old.pair.hard_cut != new.pair.hard_cut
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
    fn new(s: &ManuscriptSession, limit: usize, merge: bool) -> Self {
        #[cfg(test)]
        PARTITIONS.with(|n| n.set(n.get() + 1));
        let d = &s.doc;
        let partition = d
            .review_partition(limit, merge)
            .expect("positive segment limit");
        let ordered = !partition.unpaired
            && partition.version == SEGMENTATION_VERSION
            && d.target_index().order.len() == d.units.len()
            && d.target_index().ranks.is_empty();
        let windows = partition
            .pairs
            .into_iter()
            .map(|pair| {
                let units = d.range([pair.source.core_start, pair.source.core_end]);
                let anchor = (ordered && !units.is_empty()).then(|| {
                    let u = d.at(units.start);
                    [u.s[0], u.t.unwrap()[0]]
                });
                Window {
                    edge_trust: Window::edge_trust(&d.units[units.clone()]),
                    units,
                    anchor,
                    pair,
                    cache: None,
                }
            })
            .collect();
        Self {
            windows,
            unpaired: partition.unpaired,
            inferred: d.inferred,
            version: partition.version,
            merge,
            limit,
        }
    }

    // Unpaired review uses blank-line paragraphs, while pending manuscript
    // identities can split at a single newline. An interior edit between
    // ink on both sides cannot change paragraph pairing with at most one LF.
    fn update_pending(&mut self, d: &Document, e: &Splice) -> Option<usize> {
        use crate::text_spans::is_spec_whitespace;
        let region = |p: SegmentPair| if e.side == Source { p.source } else { p.target };
        let j = self
            .windows
            .partition_point(|w| region(w.pair).end <= e.start);
        let w = self.windows.get(j)?;
        let mut pair = w.pair;
        let shift = (e.end - e.start) as isize - e.text.chars().count() as isize;
        let body = d.body(e.side);
        let r = if e.side == Source {
            &mut pair.source
        } else {
            &mut pair.target
        };
        r.end = r.end.checked_add_signed(shift)?;
        r.core_end = r.core_end.checked_add_signed(shift)?;
        if e.start <= r.core_start
            || e.end >= r.core_end
            || is_spec_whitespace(body.char(e.start - 1))
            || is_spec_whitespace(body.char(e.end))
            || e.text.matches('\n').count() > 1
            || body
                .slice(e.start..e.end)
                .chars()
                .filter(|&c| c == '\n')
                .count()
                > 1
        {
            return None;
        }
        if pair.status == PairStatus::Untranslated && e.side == Source && self.windows.len() == 1 {
            // The entire untranslated body is a single region at every size.
        } else {
            if pair.status != PairStatus::Ready
                || pair.hard_cut
                || r.core_end.checked_sub(r.core_start)? > self.limit
            {
                return None;
            }
            let boundary = |body: &Rope, at: usize| {
                at == 0
                    || at == body.len_chars()
                    || (at >= 2
                        && body.slice(at - 2..at) == "\n\n"
                        && !is_spec_whitespace(body.char(at)))
            };
            for (body, span) in [(&d.source, pair.source), (&d.target, pair.target)] {
                if !boundary(body, span.start) || !boundary(body, span.end) {
                    return None;
                }
            }
            if shift < 0 {
                // Shrinking may let a neighbour take a paragraph. Replay the
                // canonical greedy merge over whole neighbouring windows.
                let start = j.saturating_sub(1);
                let end = (j + 2).min(self.windows.len());
                let mut expected = Vec::new();
                for k in start..end {
                    let mut p = self.windows[k].pair;
                    if k == j {
                        p = pair;
                    }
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
                if !boundary(&d.source, a.source.start)
                    || !boundary(&d.target, a.target.start)
                    || !boundary(&d.source, b.source.end)
                    || !boundary(&d.target, b.target.end)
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
                            || p.source.end + a.source.start != q.source.end
                            || p.target.end + a.target.start != q.target.end
                    })
                {
                    return None;
                }
            }
        }
        let units = d.range([pair.source.core_start, pair.source.core_end]);
        let offset = units.end as isize - w.units.end as isize;
        if w.units.start != units.start
            || j > 0 && self.windows[j - 1].units.end > w.units.start
            || self
                .windows
                .get(j + 1)
                .is_some_and(|n| n.units.start < w.units.end)
        {
            return None;
        }
        for next in &mut self.windows[j + 1..] {
            shift_region(
                if e.side == Source {
                    &mut next.pair.source
                } else {
                    &mut next.pair.target
                },
                shift as usize,
            );
            next.units.start = next.units.start.wrapping_add_signed(offset);
            next.units.end = next.units.end.wrapping_add_signed(offset);
        }
        let w = &mut self.windows[j];
        w.pair = pair;
        w.units = units;
        w.cache = None;
        Some(j)
    }

    fn update(&mut self, d: &Document, i: usize, e: &Splice) -> Option<usize> {
        let j = self.windows.partition_point(|w| w.units.end <= i);
        let w = self.windows.get(j)?;
        w.anchor?;
        if !w.units.contains(&i)
            || w.pair.status != PairStatus::Ready
            || w.pair.hard_cut
            || j > 0 && self.windows[j - 1].units.end > w.units.start
            || self
                .windows
                .get(j + 1)
                .is_some_and(|next| next.units.start < w.units.end)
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
        let mut p = w.pair(d);
        let r = if e.side == Source {
            &mut p.source
        } else {
            &mut p.target
        };
        r.end = r.end.checked_add_signed(shift)?;
        r.core_end = r.core_end.checked_add_signed(shift)?;
        // An insertion beyond trimmed padding can turn it into interior text.
        if i == w.units.start && r.core_start != x
            || i + 1 == w.units.end && r.core_end != y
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
                if left.units.len() >= crate::formats::MAX_AUTO_ALIGNMENTS {
                    continue;
                }
                let first = self.windows[k].units.start;
                // A split row can contribute just its first fragment.
                if self
                    .windows
                    .get(k + 1)
                    .is_some_and(|w| w.units.start == first)
                {
                    return None;
                }
                let prev = left.pair(d);
                let next = d.at(first);
                if core(&d.source, next.s)?[1] - prev.source.core_start <= self.limit
                    && core(&d.target, next.t?)?[1] - prev.target.core_start <= self.limit
                {
                    return None;
                }
            }
        }
        let w = &mut self.windows[j];
        let u = d.at(w.units.start);
        w.anchor = Some([u.s[0], u.t?[0]]);
        w.edge_trust = Window::edge_trust(&d.units[w.units.clone()]);
        w.pair = p;
        w.cache = None;
        Some(j)
    }

    fn project(&mut self, d: &Document, i: usize) -> Result<&Projection> {
        let p = self.windows[i].pair(d);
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
            let p = t.windows[i].pair(d);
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
}
