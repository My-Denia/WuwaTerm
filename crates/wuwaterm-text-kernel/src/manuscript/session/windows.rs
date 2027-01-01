//! Reuse the segmentation contract. Ordinary aligned windows are anchored
//! to a source occurrence, so moving an entire suffix changes no windows.
use super::*;
use crate::segmentation::{PairStatus, Region, SEGMENT_LIMIT, SEGMENTATION_VERSION, SegmentPair};
use review::{Link, project_review_slice};

#[derive(Clone)]
struct Window {
    units: std::ops::Range<usize>,
    anchor: Option<[usize; 2]>,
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

impl Window {
    fn pair(&self, d: &Document) -> SegmentPair {
        let mut p = self.pair;
        if let Some([a, b]) = self.anchor {
            let u = d.at(self.units.start);
            let shift = |r: &mut Region, x: usize, y: usize| {
                let by = x.wrapping_sub(y);
                r.start = r.start.wrapping_add(by);
                r.end = r.end.wrapping_add(by);
                r.core_start = r.core_start.wrapping_add(by);
                r.core_end = r.core_end.wrapping_add(by);
            };
            shift(&mut p.source, u.s[0], a);
            shift(&mut p.target, u.t.unwrap()[0], b);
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

impl ReviewDelta {
    pub(super) fn combine(&mut self, previous: Self) {
        self.window_structural_change |= previous.window_structural_change;
        if self.window_structural_change {
            self.changed_windows.clear();
        } else {
            self.changed_windows.extend(previous.changed_windows);
            self.changed_windows.sort_unstable();
            self.changed_windows.dedup();
        }
    }
}

impl ManuscriptSession {
    pub(super) fn refresh_review(
        &mut self,
        delta: &EditDelta,
        inverse: &[Splice],
    ) -> Option<ReviewDelta> {
        let mut t = self.review.take()?;
        let mut result = ReviewDelta::default();
        if let ([i], [e]) = (delta.changed_units.as_slice(), inverse)
            && !delta.structural_change
            && let Some(j) = t.update(&self.doc, *i, e)
        {
            result.window_count = t.windows.len();
            result.changed_windows.push(j);
        } else {
            // A Step always promises the exact new count. Defer the window
            // directory, links, keys and hashes until a reader needs them.
            let mut next = ReviewTable::new(self, t.limit, t.merge);
            let pairs = next.pending.as_ref().unwrap();
            result.window_count = pairs.len();
            result.window_structural_change = delta.structural_change
                || t.windows.len() != pairs.len()
                || t.version != next.version;
            if !result.window_structural_change {
                next.prepare(&self.doc);
                for (j, (old, new)) in t.windows.iter().zip(&next.windows).enumerate() {
                    if old.units != new.units {
                        result.window_structural_change = true;
                        result.changed_windows.clear();
                        break;
                    }
                    // A split occurrence can cover several windows. Keep
                    // fragments that merely moved out of the invalidation.
                    let same_shape = |a: Region, b: Region| {
                        (a.end - a.start, a.core_start - a.start, a.end - a.core_end)
                            == (b.end - b.start, b.core_start - b.start, b.end - b.core_end)
                    };
                    if inverse.len() != 1
                        || old.pair.status != new.pair.status
                        || !same_shape(old.pair.source, new.pair.source)
                        || !same_shape(old.pair.target, new.pair.target)
                        || inverse.iter().any(|e| {
                            let r = if e.side == Source {
                                new.pair.source
                            } else {
                                new.pair.target
                            };
                            r.start <= e.start && e.start < r.end
                        })
                    {
                        result.changed_windows.push(j);
                    }
                }
            }
            t = next;
        }
        self.review = Some(t);
        Some(result)
    }
}

impl ReviewTable {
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
            || e.text.chars().any(space)
            || body.slice(e.start..e.end).chars().any(space)
            || e.start == e.end && (x == e.start || y == e.start)
        {
            return None;
        }
        let mut p = w.pair(&d);
        let r = if e.side == Source {
            &mut p.source
        } else {
            &mut p.target
        };
        r.end = r.end.checked_add_signed(shift)?;
        r.core_end = r.core_end.checked_add_signed(shift)?;
        if r.core_end - r.core_start > self.limit {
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
                let prev = left.pair(d);
                let next = d.at(self.windows[k].units.start);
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
        w.pair = p;
        w.cache = None;
        Some(j)
    }

    fn project(&mut self, s: &ManuscriptSession, p: SegmentPair) -> Result<&Projection> {
        let w = &mut self.windows[p.index];
        if w.cache.is_none() {
            let a = [p.source.core_start, p.source.core_end];
            let b = [p.target.core_start, p.target.core_end];

            let rows = s.doc.rows_in(s.doc.range(a));
            // Only a wholly inferred document delegates to sentence matching.
            let explicit = !(self.unpaired && s.doc.inferred);
            let (links, reasons, cuts) = project_review_slice(&rows, &[p], self.merge && explicit)?;
            let key = s
                .doc
                .review_key(a, b, explicit, |_| review::links(&rows, a, b));
            w.cache = Some(Projection {
                links: links.map(|mut l| l.pop().unwrap()).unwrap_or_default(),
                key,
                hashes: [
                    protection::hash(&s.doc.source, a),
                    protection::hash(&s.doc.target, b),
                ],
                reason: reasons[0],
                cut: cuts[0],
            });
        }
        Ok(w.cache.as_ref().unwrap())
    }
}

impl ManuscriptSession {
    fn with_review<T>(
        &mut self,
        limit: usize,
        merge: bool,
        run: impl FnOnce(&Self, &mut ReviewTable) -> Result<T>,
    ) -> Result<T> {
        if limit == 0 {
            return Err(INVALID.into());
        }
        let mut table = self
            .review
            .take()
            .filter(|t| t.limit == limit && t.merge == merge)
            .unwrap_or_else(|| ReviewTable::new(self, limit, merge));
        table.prepare(&self.doc);
        let result = run(self, &mut table);
        self.review = Some(table);
        result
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
        self.with_review(limit, merge, |s, t| {
            let total = t.windows.len();
            let from = from.min(total);
            let to = to.min(total).max(from);
            let mut out = ReviewSlice {
                from,
                to,
                total,
                version: t.version,
                windows: (merge && !(t.unpaired && s.doc.inferred)).then(Vec::new),
                pairs: vec![],
                reasons: vec![],
                cuts: vec![],
            };
            for i in from..to {
                let p = t.windows[i].pair(&s.doc);
                let cached = t.project(s, p)?;
                out.pairs.push(p);
                if let Some(links) = &mut out.windows {
                    links.push(cached.links.clone());
                }
                out.reasons.push(cached.reason);
                out.cuts.push(cached.cut);
            }
            Ok(out)
        })
    }

    pub fn review_hashes(&mut self, from: usize, to: usize) -> Result<Vec<[String; 2]>> {
        let (limit, merge) = self
            .review
            .as_ref()
            .map_or((SEGMENT_LIMIT, true), |t| (t.limit, t.merge));
        self.with_review(limit, merge, |s, t| {
            (from..to.min(t.windows.len()))
                .map(|i| {
                    let p = t.windows[i].pair(&s.doc);
                    Ok(t.project(s, p)?.hashes.clone())
                })
                .collect()
        })
    }

    /// Range lookup is independent of the active review partition. A link
    /// crossed by a unit outside the queried range cannot certify its interior.
    pub fn review_keys_for_ranges(&self, ranges: &[[Span; 2]]) -> Vec<Option<String>> {
        let explicit = !(self.stats.total == self.stats.pending && self.doc.inferred);
        ranges
            .iter()
            .map(|&[s, t]| {
                self.doc.review_key(s, t, explicit, |units| {
                    units
                        .filter_map(|i| {
                            if self
                                .doc
                                .target_index()
                                .crossed
                                .get(i)
                                .copied()
                                .unwrap_or(false)
                            {
                                return None;
                            }
                            let u = self.doc.at(i);
                            review::link(
                                s,
                                t,
                                core(&self.doc.source, u.s)?,
                                core(&self.doc.target, u.t?)?,
                                u.trust(),
                            )
                        })
                        .collect()
                })
            })
            .collect()
    }

    pub fn review_keys(&mut self) -> Result<Vec<Option<String>>> {
        let (limit, merge) = self
            .review
            .as_ref()
            .map_or((SEGMENT_LIMIT, true), |t| (t.limit, t.merge));
        self.with_review(limit, merge, |s, t| {
            (0..t.windows.len())
                .map(|i| {
                    let p = t.windows[i].pair(&s.doc);
                    Ok(t.project(s, p)?.key.clone())
                })
                .collect()
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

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
