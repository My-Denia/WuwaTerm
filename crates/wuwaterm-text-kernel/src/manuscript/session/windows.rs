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
    pending: Option<Vec<SegmentPair>>,
    unpaired: bool,
    version: &'static str,
    merge: bool,
    limit: usize,
}

impl ManuscriptSession {
    pub(super) fn refresh_review(
        &mut self,
        delta: &EditDelta,
        inverse: &[Splice],
        previous: Option<ReviewDelta>,
    ) -> Option<ReviewDelta> {
        let mut t = self.review.take()?;
        let mut result = previous.unwrap_or_default();
        if let ([i], [e]) = (delta.changed_units.as_slice(), inverse)
            && !delta.structural_change
            && (!t.unpaired || self.stats.total == self.stats.pending)
            && let Some(j) = t.update(&self.doc, *i, e)
        {
            result.window_count = t.windows.len();
            result.changed_windows.push(j);
        } else {
            // A Step always promises the exact new count. Defer the window
            // directory, links, keys and hashes until a reader needs them.
            let mut next = ReviewTable::new(self, t.limit, t.merge);
            result.window_count = next.count();
            result.window_structural_change |= delta.structural_change
                || t.windows.len() != result.window_count
                || t.version != next.version;
            if !result.window_structural_change {
                next.prepare(&self.doc);
                let change = match inverse {
                    [e] => review::Changes::new(vec![[e.start, e.end, e.text.chars().count()]])
                        .ok()
                        .map(|map| (e.side, map)),
                    _ => None,
                };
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
            t = next;
        }
        if result.window_structural_change {
            result.changed_windows.clear();
        } else if result.changed_windows.len() > 1 {
            result.changed_windows.sort_unstable();
            result.changed_windows.dedup();
        }
        self.review = Some(t);
        Some(result)
    }
}

impl ReviewTable {
    pub(super) fn count(&self) -> usize {
        self.pending.as_ref().map_or(self.windows.len(), Vec::len)
    }

    fn new(s: &ManuscriptSession, limit: usize, merge: bool) -> Self {
        let partition = s
            .doc
            .review_partition(limit, merge)
            .expect("positive segment limit");
        Self {
            windows: vec![],
            pending: Some(partition.pairs),
            unpaired: partition.unpaired,
            version: partition.version,
            merge,
            limit,
        }
    }

    fn prepare(&mut self, d: &Document) {
        let Some(pairs) = self.pending.take() else {
            return;
        };
        let ordered = !self.unpaired
            && self.version == SEGMENTATION_VERSION
            && d.target_index().order.len() == d.units.len()
            && d.target_index().ranks.is_empty();
        self.windows = pairs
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
    }

    fn update(&mut self, d: &Document, i: usize, e: &Splice) -> Option<usize> {
        let j = self.windows.partition_point(|w| w.units.end <= i);
        let w = self.windows.get(j)?;
        if !self.unpaired {
            w.anchor?;
        }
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
            || e.text.chars().any(space)
            || body.slice(e.start..e.end).chars().any(space)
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
        if self.unpaired {
            // pair_chars merges whole paragraphs greedily. Growing one inside
            // the limit cannot enable a previously rejected merge. Exclude
            // sentence fragments and insertions splitting a blank-line gap.
            let boundary = |at: usize| {
                at == 0 || at == body.len_chars() || (at >= 2 && body.slice(at - 2..at) == "\n\n")
            };
            if e.side != Source
                || !e.text.is_empty()
                || shift <= 0
                || e.end > r.core_end
                || e.start <= r.core_start
                || space(body.char(e.start - 1))
                || !boundary(r.start)
                || !boundary(r.end)
            {
                return None;
            }
            // Pending rows have no target anchors. Shift only their source
            // coordinates, keeping the relative projections and hashes.
            for next in &mut self.windows[j + 1..] {
                shift_region(&mut next.pair.source, shift as usize);
            }
            let w = &mut self.windows[j];
            w.pair = p;
            w.cache = None;
            return Some(j);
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

            let rows = d.rows_in(w.units.clone());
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
        let t = self.review.as_mut().unwrap();
        t.prepare(&self.doc);
        Ok((&self.doc, t))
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
        assert_eq!(s.review.as_ref().unwrap().count(), 3);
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
}
