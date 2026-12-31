//! Keep split points relative to independent regions. A merged request may
//! span many regions, or a long region may yield many requests. Greedy
//! packing resumes one window before the edit and stops at the first common
//! boundary. Only requested windows materialize links and identity hashes.
use super::*;
use crate::segmentation::{self, PairStatus, Region, SEGMENT_LIMIT, SegmentPair};
use crate::text_spans::is_spec_whitespace as ws;
use review::{Link, project_review_slice};

fn extent(body: &Rope, a: usize, b: usize) -> Option<(usize, usize)> {
    let s = body.slice(a..b);
    let left = s.chars().position(|c| !ws(c))?;
    let right = s.chars_at(b - a).reversed().take_while(|&c| ws(c)).count();
    Some((a + left, b - right))
}

fn paragraphs(body: &Rope) -> Vec<Span> {
    let mut out = vec![];
    let mut start = 0;
    let mut breaks = 0;
    let mut ink = false;
    for (i, c) in body.chars().enumerate() {
        if !ws(c) {
            if ink && breaks >= 2 {
                out.push([start, i]);
                start = i;
            }
            ink = true;
            breaks = 0;
        } else if c == '\n' {
            breaks += 1;
        }
    }
    if ink {
        out.push([start, body.len_chars()]);
    }
    out
}

fn region(body: &Rope, [a, b]: Span) -> Region {
    let (x, y) = extent(body, a, b).unwrap_or((a, a));
    Region {
        start: 0,
        end: b - a,
        core_start: x - a,
        core_end: y - a,
    }
}

fn absolute(r: Region, base: usize) -> Region {
    Region {
        start: r.start + base,
        end: r.end + base,
        core_start: r.core_start + base,
        core_end: r.core_end + base,
    }
}

struct Part {
    aligned: bool,
    crossed: bool,
    owner: Option<u32>,
    trusted: bool,
    pieces: Vec<SegmentPair>,
}

type Cursor = (usize, usize);
struct Window {
    first: Cursor,
    last: Cursor,
    cache: Option<Projection>,
}

struct Projection {
    links: Vec<Link>,
    reason: Option<&'static str>,
    cut: bool,
    key: Option<String>,
    hashes: [String; 2],
}

pub(super) struct ReviewTable {
    parts: Vec<Part>,
    positions: [ChunkedOffsetIndex; 2],
    windows: Vec<Window>,
    dirty: BTreeSet<usize>,
    changed: BTreeSet<Cursor>,
    pub(super) invalid: bool,
    unpaired: bool,
    version: &'static str,
    merge: bool,
    limit: usize,
}

impl ReviewTable {
    fn new(s: &ManuscriptSession, limit: usize, merge: bool) -> Self {
        let doc = &s.doc;
        let rows = doc.rows_for(Units::Indexed(s));
        let unpaired = rows.is_empty();
        let (a, b) = (&doc.source, &doc.target);
        let (bounds, version) = if unpaired {
            let left = paragraphs(a);
            let right = paragraphs(b);
            let items = if left.len() == right.len() {
                left.into_iter()
                    .zip(right)
                    .map(|([x, y], [l, r])| (true, (x, y, l, r)))
                    .collect()
            } else {
                vec![(false, (0, a.len_chars(), 0, b.len_chars()))]
            };
            (items, segmentation::SEGMENTATION_VERSION)
        } else {
            segmentation::review_bounds(
                a.len_chars(),
                b.len_chars(),
                |x, y| extent(a, x, y),
                |x, y| extent(b, x, y),
                &rows.iter().map(|r| r.source.into()).collect::<Vec<_>>(),
                &rows
                    .iter()
                    .map(|r| r.target.map(Into::into))
                    .collect::<Vec<_>>(),
            )
        };
        let mut source = vec![];
        let mut target = vec![];
        let mut parts = vec![];
        for (i, (aligned, (x, y, l, r))) in bounds.into_iter().enumerate() {
            source.push((i as u32, [x, y]));
            target.push((i as u32, [l, r]));
            let row = rows
                .get(rows.partition_point(|v| v.source[1] <= x))
                .filter(|_| aligned);
            let owner = row.map(|v| {
                s.source_index
                    .slot(s.source_index.partition_point(|p| p[1] <= v.source[0]))
            });
            parts.push(Part {
                aligned,
                crossed: row.is_some_and(|r| r.crossed),
                owner,
                trusted: false,
                pieces: vec![],
            });
        }
        let mut table = Self {
            parts,
            positions: [
                ChunkedOffsetIndex::new(&source),
                ChunkedOffsetIndex::new(&target),
            ],
            windows: vec![],
            dirty: BTreeSet::new(),
            changed: BTreeSet::new(),
            invalid: false,
            unpaired,
            version,
            merge,
            limit,
        };
        for i in 0..table.parts.len() {
            table.split(s, i);
        }
        table.pack(0, table.parts.len(), None);
        table
    }

    fn span(&self, i: usize, side: Side) -> Span {
        self.positions[side as usize].span(i as u32).unwrap()
    }

    fn split(&mut self, s: &ManuscriptSession, i: usize) {
        let a = self.span(i, Source);
        let b = self.span(i, Target);
        let source = region(&s.doc.source, a);
        let target = region(&s.doc.target, b);
        let part = &mut self.parts[i];
        part.trusted = part.owner.is_some_and(|slot| s.unit(slot).trust());
        use PairStatus::{NeedsManualSplit, Ready, UnpairedTarget, Untranslated};
        let status = if source.core_start == source.core_end {
            UnpairedTarget
        } else if target.core_start == target.core_end {
            Untranslated
        } else if part.crossed || (!part.aligned && !self.unpaired) {
            NeedsManualSplit
        } else if source.core_end - source.core_start > self.limit
            || target.core_end - target.core_start > self.limit
        {
            if part.aligned {
                let chars =
                    |body: &Rope, [x, y]: Span| body.slice(x..y).chars().collect::<Vec<_>>();
                part.pieces = segmentation::review_fragments(
                    &chars(&s.doc.source, a),
                    &chars(&s.doc.target, b),
                    self.limit,
                    part.trusted,
                );
                return;
            }
            NeedsManualSplit
        } else {
            Ready
        };
        part.pieces = vec![SegmentPair {
            source,
            target,
            index: 0,
            status,
            hard_cut: false,
        }];
    }

    fn piece(&self, (i, j): Cursor) -> SegmentPair {
        let mut p = self.parts[i].pieces[j];
        p.source = absolute(p.source, self.span(i, Source)[0]);
        p.target = absolute(p.target, self.span(i, Target)[0]);
        p
    }

    fn next(&self, (i, j): Cursor) -> Cursor {
        if j + 1 == self.parts[i].pieces.len() {
            (i + 1, 0)
        } else {
            (i, j + 1)
        }
    }

    fn pack(&mut self, from: usize, through: usize, mut delta: Option<&mut ReviewDelta>) -> usize {
        let start = self
            .windows
            .partition_point(|w| w.last.0 < from)
            .saturating_sub(1);
        let mut cursor = self.windows.get(start).map_or((0, 0), |w| w.first);
        let mut fresh = vec![];
        let mut stop = self.windows.len();
        while cursor.0 < self.parts.len() {
            if cursor.0 > through && !self.dirty.contains(&cursor.0) {
                let j = self.windows.partition_point(|w| w.first < cursor);
                if self.windows.get(j).is_some_and(|w| w.first == cursor) {
                    stop = j;
                    break;
                }
            }
            let first = cursor;
            let head = self.piece(first);
            if (self.merge || self.unpaired) && head.status == PairStatus::Ready && !head.hard_cut {
                loop {
                    let next = self.next(cursor);
                    if next.0 == self.parts.len()
                        || !self.unpaired && next.0 - first.0 >= crate::formats::MAX_AUTO_ALIGNMENTS
                    {
                        break;
                    }
                    let p = self.piece(next);
                    if p.status != PairStatus::Ready
                        || p.hard_cut
                        || p.source.core_end - head.source.core_start > self.limit
                        || p.target.core_end - head.target.core_start > self.limit
                    {
                        break;
                    }
                    cursor = next;
                }
            }
            let index = start + fresh.len();
            let mut cache = None;
            if let Some(d) = delta.as_deref_mut() {
                let old = self
                    .windows
                    .get_mut(index)
                    .filter(|w| w.first == first && w.last == cursor);
                if let Some(old) = old {
                    if self.changed.range(first..=cursor).next().is_some() {
                        d.changed_windows.push(index);
                    } else {
                        cache = old.cache.take();
                    }
                } else {
                    d.window_structural_change = true;
                }
            }
            fresh.push(Window {
                first,
                last: cursor,
                cache,
            });
            cursor = self.next(cursor);
        }
        if let Some(d) = delta {
            d.window_structural_change |= fresh.len() != stop - start;
        }
        self.windows.splice(start..stop, fresh);
        cursor.0
    }

    // The splice now contains the inverse text and the new end. Boundary
    // changes that introduce or remove a gap need a fresh region directory.
    pub(super) fn edited(
        &mut self,
        doc: &Document,
        edit: &Splice,
        shift: isize,
        source: &ChunkedOffsetIndex,
        target: &ChunkedOffsetIndex,
        unpaired: bool,
    ) -> bool {
        let side = edit.side;
        let index = &self.positions[side as usize];
        if self.parts.is_empty() || self.unpaired != unpaired {
            return false;
        }
        let mut i = index
            .partition_point(|r| r[1] <= edit.start)
            .min(self.parts.len() - 1);
        // At an inline seam the editor may have extended the left owner.
        // The old half-open directory alone would select its right neighbour.
        let idx = if side == Source { source } else { target };
        if i > 0
            && edit.text.is_empty()
            && edit.end > edit.start
            && self.span(i, side)[0] == edit.start
            && self.parts[i - 1]
                .owner
                .and_then(|slot| idx.span(slot))
                .is_some_and(|span| span[1] >= edit.end)
        {
            i -= 1;
        }
        let [a, b] = self.span(i, side);
        let old_end = edit.start + edit.text.chars().count();
        if old_end > b || edit.start < a {
            return false;
        }
        let body = doc.body(side);
        let inserted = body.slice(edit.start..edit.end);
        if inserted == edit.text.as_str() {
            return true;
        }
        let end = b.checked_add_signed(shift).unwrap();
        if self.unpaired {
            if edit.text.chars().any(ws)
                || inserted.chars().any(ws)
                || extent(body, a, end).is_none()
                || edit.start == a && i > 0 && edit.start == edit.end
            {
                return false;
            }
            // Even a non-space can split or join the whitespace run that
            // determines a paragraph boundary, including at the first line.
            let adjacent_breaks = body
                .chars_at(edit.start)
                .reversed()
                .take_while(|&c| ws(c))
                .chain(body.chars_at(edit.end).take_while(|&c| ws(c)))
                .filter(|&c| c == '\n')
                .take(2)
                .count();
            if adjacent_breaks >= 2
                && !(edit.start > a && edit.end > edit.start && !ws(body.char(edit.start - 1)))
            {
                return false;
            }
        } else {
            let part = &self.parts[i];
            let Some(slot) = part.owner else { return false };
            if part.crossed {
                return false;
            }
            let Some(span) = idx.span(slot) else {
                return false;
            };
            let Some([x, y]) = core(body, span) else {
                return false;
            };
            if x < a
                || y > end
                || i > 0 && x != a
                || (edit.start < x || edit.end > y) && inserted.chars().any(|c| !ws(c))
            {
                return false;
            }
            if edit.start == a && i > 0 && idx.partition_point(|s| s[1] <= a) != idx.rank(slot) {
                return false;
            }
        }
        self.positions[side as usize].replace(i, 1, &[(i as u32, [a, end])], shift);
        // Map the old split boundaries into the new local coordinates.
        // A later fragment that only moved still owns its links and hashes.
        let range = [edit.start - a, old_end - a];
        for (j, piece) in self.parts[i].pieces.iter_mut().enumerate() {
            if self.changed.contains(&(i, j)) {
                continue;
            }
            let r = if side == Source {
                &mut piece.source
            } else {
                &mut piece.target
            };
            if range[1] <= r.start {
                *r = Region {
                    start: r.start.checked_add_signed(shift).unwrap(),
                    end: r.end.checked_add_signed(shift).unwrap(),
                    core_start: r.core_start.checked_add_signed(shift).unwrap(),
                    core_end: r.core_end.checked_add_signed(shift).unwrap(),
                };
            } else if range[0] < r.end {
                self.changed.insert((i, j));
            }
        }
        self.dirty.insert(i);
        true
    }

    fn refresh(&mut self, s: &ManuscriptSession) -> ReviewDelta {
        let mut delta = ReviewDelta::default();
        let dirty: Vec<_> = self.dirty.iter().copied().collect();
        for &i in &dirty {
            let old = std::mem::take(&mut self.parts[i].pieces);
            let trusted = self.parts[i].trusted;
            self.split(s, i);
            let part = &self.parts[i];
            for (j, piece) in part.pieces.iter().enumerate() {
                if trusted != part.trusted || old.get(j) != Some(piece) {
                    self.changed.insert((i, j));
                }
            }
        }
        let mut next = 0;
        for i in dirty {
            if i >= next {
                next = self.pack(i, i, Some(&mut delta));
            }
        }
        self.dirty.clear();
        self.changed.clear();
        delta.changed_windows.dedup();
        delta.window_count = self.windows.len();
        if delta.window_structural_change {
            delta.changed_windows.clear();
        }
        delta
    }

    fn pair(&self, index: usize) -> SegmentPair {
        let w = &self.windows[index];
        let mut p = self.piece(w.first);
        p.index = index;
        if w.first != w.last {
            let last = self.piece(w.last);
            p.source.end = last.source.end;
            p.source.core_end = last.source.core_end;
            p.target.end = last.target.end;
            p.target.core_end = last.target.core_end;
        }
        p
    }

    fn project(&mut self, s: &ManuscriptSession, p: SegmentPair) -> Result<&Projection> {
        let w = &mut self.windows[p.index];
        if w.cache.is_none() {
            let a = [p.source.core_start, p.source.core_end];
            let b = [p.target.core_start, p.target.core_end];
            let items = Units::Indexed(s);
            let rows = s.doc.rows_in(items, items.range(a));
            // Only a wholly inferred document delegates to sentence matching.
            let explicit = !(self.unpaired && s.doc.inferred);
            let (links, reasons, cuts) = project_review_slice(&rows, &[p], self.merge && explicit)?;
            let key = s
                .doc
                .review_key(items, a, b, explicit, |_| review::links(&rows, a, b));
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
    pub(super) fn finish_review(&mut self) -> Option<ReviewDelta> {
        let mut table = self.review.take()?;
        let delta = if table.invalid {
            table = ReviewTable::new(self, table.limit, table.merge);
            ReviewDelta {
                window_count: table.windows.len(),
                window_structural_change: true,
                changed_windows: vec![],
            }
        } else {
            table.refresh(self)
        };
        self.review = Some(table);
        Some(delta)
    }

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
            .filter(|t| !t.invalid && t.limit == limit && t.merge == merge)
            .unwrap_or_else(|| ReviewTable::new(self, limit, merge));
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
                let p = t.pair(i);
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
                    let p = t.pair(i);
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
                self.doc
                    .review_key(Units::Indexed(self), s, t, explicit, |units| {
                        units
                            .filter_map(|i| {
                                if self.crossed.get(i).copied().unwrap_or(false) {
                                    return None;
                                }
                                let u = self.source_unit(i);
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
                    let p = t.pair(i);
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
