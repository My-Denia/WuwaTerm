use super::*;

/// Ascending replacements in the original text. The right boundary of one
/// change is the anchor for the following unchanged run. The two sides of
/// a reviewed range have opposite affinity at an insertion.
pub(super) struct Changes(pub(super) Vec<[usize; 4]>);

impl Changes {
    pub(super) fn new(edits: Vec<[usize; 3]>) -> Result<Self> {
        let mut runs = Vec::with_capacity(edits.len());
        let (mut old, mut new) = (0, 0);
        for [a, b, len] in edits {
            if a < old || b < a || b > usize::MAX / 2 {
                return Err(INVALID.into());
            }
            let start = new + (a - old);
            new = start
                .checked_add(len)
                .filter(|n| *n <= usize::MAX / 2)
                .ok_or(INVALID)?;
            if a != b || len != 0 {
                runs.push([a, b, start, new]);
            }
            old = b;
        }
        Ok(Self(runs))
    }

    pub(super) fn untouched(&self, span: Span) -> Option<Span> {
        let (a, b, hit) = self.position(span).ok()?;
        (!hit).then_some([a, b])
    }

    fn position(&self, [a, b]: Span) -> Result<(usize, usize, bool)> {
        if a > b || b > usize::MAX / 2 {
            return Err(INVALID.into());
        }
        let i = self.0.partition_point(|&[_, end, ..]| end <= a);
        let shift = |p: usize, index: usize| {
            if index == 0 {
                p
            } else {
                let [_, end, _, to] = self.0[index - 1];
                to + p.saturating_sub(end)
            }
        };
        if let Some(&[start, _, from, _]) = self.0.get(i)
            && start < b
        {
            let last = self.0.partition_point(|&[start, ..]| start < b);
            return Ok((shift(a, i).min(from), shift(b, last), true));
        }
        Ok((shift(a, i), shift(b, i), false))
    }
}

/// Map review ranges through the same transaction as their text. A touched
/// range retains its location for navigation, never permission to apply it.
pub(super) fn positions(
    edits: Vec<[usize; 3]>,
    ranges: Vec<Span>,
) -> Result<Vec<(usize, usize, bool)>> {
    let changes = Changes::new(edits)?;
    ranges.into_iter().map(|r| changes.position(r)).collect()
}

/// A saved file may predate the editor's history. Only reopening can use
/// the stored source fingerprints to recover a moved review window.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct ReviewMap {
    old: Vec<Span>,
    new: Vec<Span>,
    #[serde(default)]
    edits: Vec<[usize; 3]>,
    saved: Option<(Vec<String>, Vec<String>)>,
    current: Option<usize>,
    completed: Vec<usize>,
}

impl ReviewMap {
    pub(super) fn resolve(self) -> Result<Value> {
        let mut old = self.old;
        let new = self.new;
        if new.iter().any(|&[a, b]| a > b || b > usize::MAX / 2)
            || (!self.edits.is_empty() && self.saved.is_some())
        {
            return Err(INVALID.into());
        }
        let changes = Changes::new(self.edits)?;
        let mut cursor = None;
        for (i, range) in old.iter_mut().enumerate() {
            let (a, b, hit) = changes.position(*range)?;
            if self.current == Some(i) {
                cursor = Some(a);
            }
            *range = if hit { [0, 0] } else { [a, b] };
        }
        let mut locations = HashMap::new();
        for (i, &[a, b]) in old.iter().enumerate().filter(|(_, s)| s[0] < s[1]) {
            locations
                .entry(a)
                .and_modify(|v| *v = None)
                .or_insert(Some((i, b)));
        }
        let mut owner = vec![None; new.len()];
        let mut used = vec![false; old.len()];
        if let Some((before, after)) = &self.saved
            && (before.len() != old.len() || after.len() != new.len())
        {
            return Err(INVALID.into());
        }
        for (j, &[a, b]) in new.iter().enumerate() {
            if a < b
                && let Some(Some((i, stop))) = locations.remove(&a)
                && (b == stop || self.saved.as_ref().is_some_and(|(x, y)| x[i] == y[j]))
            {
                owner[j] = Some(i);
                used[i] = true;
            }
        }
        if let Some((before, after)) = &self.saved {
            // Count the whole input, including already assigned occurrences.
            // Matching the last two leftovers can turn a new copy into a
            // deleted paragraph's reviewed translation.
            let mut unique = HashMap::new();
            for (i, key) in before.iter().enumerate() {
                unique
                    .entry(key)
                    .and_modify(|v| *v = None)
                    .or_insert(Some(i));
            }
            let mut seen = HashSet::new();
            for key in after {
                if !seen.insert(key) {
                    unique.remove(key);
                }
            }
            for (j, key) in after.iter().enumerate() {
                if owner[j].is_none()
                    && let Some(&Some(i)) = unique.get(key)
                    && !used[i]
                    && old[i][0] < old[i][1]
                    && new[j][0] < new[j][1]
                {
                    owner[j] = Some(i);
                }
            }
        }
        let current = self
            .current
            .and_then(|i| owner.iter().position(|v| *v == Some(i)))
            .or_else(|| {
                let pos = cursor?;
                new.iter()
                    .position(|s| s[1] > pos)
                    .or_else(|| new.len().checked_sub(1))
            });
        let done: HashSet<_> = self.completed.into_iter().collect();
        let completed: Vec<_> = owner
            .iter()
            .enumerate()
            .filter_map(|(j, i)| i.filter(|k| done.contains(k)).map(|_| j))
            .collect();
        Ok(json!({"owner":owner,"current":current,"completed":completed}))
    }
}

pub(super) struct Row {
    pub(super) source: Span,
    pub(super) target: Option<Span>,
    pub(super) trusted: bool,
    pub(super) crossed: bool,
}

// Confirmed links in request-relative scalar offsets. A crossed region
// participates in partitioning but can never certify its interior.
pub type Link = [usize; 4];

pub(super) fn links(rows: &[Row], s: Span, t: Span) -> Vec<Link> {
    let start = rows.partition_point(|r| r.source[1] <= s[0]);
    rows[start..]
        .iter()
        .take_while(|r| r.source[0] < s[1])
        .filter_map(|r| link(s, t, r.source, r.target?, r.trusted))
        .collect()
}

pub(super) fn link(
    [a, b]: Span,
    [x, y]: Span,
    source: Span,
    [left, right]: Span,
    trusted: bool,
) -> Option<Link> {
    let (s, e) = (a.max(source[0]), b.min(source[1]));
    let (l, h) = (x.max(left), y.min(right));
    (trusted && s < e && l < h).then(|| [s - a, e - a, l - x, h - x])
}

#[derive(Serialize)]
pub struct MemoryRow {
    pub id: Arc<str>,
    pub source: Span,
    pub target: Option<Span>,
    pub origin: Origin,
    pub trusted: bool,
    pub protected: bool,
    pub confirmed: Option<Direction>,
    pub automatic: bool,
    pub receipt: Option<Arc<str>>,
    pub previous: Option<Arc<str>>,
    pub fillable: bool,
}

#[derive(Serialize)]
pub(super) struct Review {
    // "null" delegates to sentence matching. An explicitly empty list
    // forbids it. Only short manuscripts can request the whole document.
    whole: Option<Vec<Link>>,
    windows: Option<Vec<Vec<Link>>>,
    pairs: Vec<crate::segmentation::SegmentPair>,
    version: &'static str,
    reasons: Vec<Option<&'static str>>,
    #[serde(rename = "proportionalCuts")]
    cuts: Vec<bool>,
}

#[derive(Serialize)]
pub struct ReviewSlice {
    pub from: usize,
    pub to: usize,
    pub total: usize,
    pub windows: Option<Vec<Vec<Link>>>,
    pub pairs: Vec<crate::segmentation::SegmentPair>,
    pub version: &'static str,
    pub reasons: Vec<Option<&'static str>>,
    #[serde(rename = "proportionalCuts")]
    pub cuts: Vec<bool>,
}

#[derive(Clone, Copy, Debug, Default, Serialize, PartialEq, Eq)]
pub struct UnitStats {
    pub total: usize,
    pub linked: usize,
    pub unlinked: usize,
    pub trusted: usize,
    pub stale: usize,
    pub protected: usize,
    pub confirmed: usize,
    pub machine: usize,
    pub hand: usize,
    pub memory: usize,
    pub imported: usize,
    pub pending: usize,
    pub ready: usize,
    pub omitted: usize,
    pub doubt: usize,
    pub orphans: usize,
    pub inferred: bool,
    pub segmented: bool,
    pub source_chars: usize,
    pub target_chars: usize,
    pub source_non_ws_chars: usize,
    pub target_non_ws_chars: usize,
}

struct ReviewPartition {
    rows: Vec<Row>,
    pairs: Vec<crate::segmentation::SegmentPair>,
    version: &'static str,
    unpaired: bool,
}

pub(super) fn project_review_slice(
    rows: &[Row],
    pairs: &[crate::segmentation::SegmentPair],
    explicit: bool,
) -> Result<(Option<Vec<Vec<Link>>>, Vec<Option<&'static str>>, Vec<bool>)> {
    let mut reasons = Vec::with_capacity(pairs.len());
    let mut cuts = Vec::with_capacity(pairs.len());
    let mut i = pairs.first().map_or(0, |p| {
        rows.partition_point(|r| r.source[1] <= p.source.core_start)
    });
    for pair in pairs {
        while i < rows.len() && rows[i].source[1] <= pair.source.core_start {
            i += 1;
        }
        let row = rows.get(i).filter(|r| r.source[0] < pair.source.core_end);
        reasons.push(row.filter(|r| r.crossed).map(|_| "order_crossed"));
        cuts.push(pair.hard_cut && row.is_some_and(|r| r.trusted));
    }
    let windows = explicit.then(|| {
        pairs
            .iter()
            .map(|p| {
                links(
                    rows,
                    [p.source.core_start, p.source.core_end],
                    [p.target.core_start, p.target.core_end],
                )
            })
            .collect::<Vec<_>>()
    });
    if windows.as_ref().is_some_and(|list| {
        list.iter()
            .any(|part| part.len() > crate::formats::MAX_AUTO_ALIGNMENTS)
    }) {
        return Err(INVALID.into());
    }
    Ok((windows, reasons, cuts))
}

/// Selection lanes are in reading order on each side. The other index is
/// an explicit link or a labelled preview, never an implicit write permit.
#[derive(Serialize)]
pub struct Cell {
    pub span: Span,
    pub other: Option<usize>,
    pub kind: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub divisions: Option<usize>,
}

/// Navigation on the same revision as the two displayed lanes. Equal row
/// counts alone cannot authorize synchronized scrolling or a confirmation.
#[derive(Serialize)]
pub struct Pairing {
    pub lanes: [Vec<Cell>; 2],
    pub proposals: usize,
    pub together: bool,
    pub attention: Vec<(usize, usize)>,
}

/// Original occurrence index, two scalar ranges and the write veto.
pub type ReviewLink = (usize, Span, Span, bool);

impl Document {
    /// A single reported answer may cover several paragraphs. Only an
    /// explicit decision can split it. Neither side may have a remainder.
    fn divisions(&self, s: Span, t: Span) -> Option<(Vec<Span>, Vec<Span>)> {
        let left = rows(&self.source, s, true);
        if left.len() < 2 {
            return None;
        }
        let right = rows(&self.target, t, true);
        (left.len() == right.len()).then_some((left, right))
    }

    /// Only built when the user opens the alignment view. Include every
    /// piece of unclaimed target text, even if all sources were translated.
    pub(super) fn layout(&self) -> [Vec<Cell>; 2] {
        self.layout_for(Units::Flat(&self.units))
    }
    pub(super) fn layout_for(&self, items: Units) -> [Vec<Cell>; 2] {
        let plan = self.plan_for(items, plan::View::Layout);
        let mut proposals = plan.proposed.iter().peekable();
        let mut source = Vec::with_capacity(items.len());
        let mut targets = Vec::new();
        for unit in items.iter() {
            let span = core(&self.source, unit.s).unwrap();
            let mut target = unit.t.and_then(|t| core(&self.target, t));
            let kind = if let Some(p) = proposals.next_if(|p| p.source.start == span[0]) {
                target = p.target.as_ref().map(|r| [r.start, r.end]);
                "proposal"
            } else if unit.stale() {
                "changed"
            } else if unit.trust() {
                "linked"
            } else if unit.record.origin == Omitted {
                "omitted"
            } else if plan.allows(span) {
                "pending"
            } else {
                "uncertain"
            };
            if let Some(t) = target {
                targets.push((t, source.len()));
            }
            source.push(Cell {
                span,
                other: None,
                kind,
                divisions: if kind == "linked" {
                    target
                        .and_then(|t| self.divisions(span, t))
                        .map(|(rows, _)| rows.len())
                } else {
                    None
                },
            });
        }
        targets.sort_unstable();
        let mut target = Vec::with_capacity(targets.len());
        let mut at = 0;
        let loose = |t| Cell {
            span: t,
            other: None,
            kind: "loose",
            divisions: None,
        };
        for (span, index) in targets {
            target.extend(
                rows(&self.target, [at, span[0]], true)
                    .into_iter()
                    .map(loose),
            );
            source[index].other = Some(target.len());
            target.push(Cell {
                span,
                other: Some(index),
                kind: source[index].kind,
                divisions: None,
            });
            at = span[1];
        }
        target.extend(
            rows(&self.target, [at, self.target.len_chars()], true)
                .into_iter()
                .map(loose),
        );
        [source, target]
    }

    pub fn pairing(&self) -> Pairing {
        self.pairing_for(Units::Flat(&self.units))
    }
    pub(super) fn pairing_for(&self, items: Units) -> Pairing {
        let lanes = self.layout_for(items);
        let [left, right] = &lanes;
        let mut proposals = 0;
        let mut together = left.len() == right.len();
        let mut attention = Vec::new();
        for (i, cell) in left.iter().enumerate() {
            together &= cell.other == Some(i);
            proposals += usize::from(cell.kind == "proposal");
            if matches!(cell.kind, "proposal" | "changed" | "uncertain") {
                attention.push((0, i));
            }
        }
        for (i, cell) in right.iter().enumerate() {
            if cell.kind == "loose" {
                attention.push((1, i));
            }
        }
        Pairing {
            lanes,
            proposals,
            together,
            attention,
        }
    }

    /// A consistency scan has no use for receipts, text history or a fill
    /// plan. Preserve the index in the unfiltered document, even for crossed
    /// links, and never turn a proposed or stale pair into evidence.
    pub fn review_links(&self) -> Vec<ReviewLink> {
        self.links_for(Units::Flat(&self.units))
    }
    pub(super) fn links_for(&self, items: Units) -> Vec<ReviewLink> {
        items
            .iter()
            .enumerate()
            .filter(|(_, u)| u.trust())
            .filter_map(|(i, u)| {
                Some((
                    i,
                    core(&self.source, u.s)?,
                    core(&self.target, u.t?)?,
                    u.protected(),
                ))
            })
            .collect()
    }

    /// Positions in a consistency report refer to this filtered sequence,
    /// never to the original order of unpaired or stale rows.
    pub fn consistency(
        &self,
        rules: &str,
    ) -> std::result::Result<(Vec<ReviewLink>, crate::consistency_lqa::LqaSession), &'static str>
    {
        let links = self.review_links();
        let review = crate::consistency_lqa::LqaSession::from_units(
            rules,
            links.iter().map(|&(_, s, t, protected)| {
                (text(&self.source, s), text(&self.target, t), protected)
            }),
        )?;
        Ok((links, review))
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
        self.invalidate_caches();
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
            if action == "release" || (t.is_none() && matches!(action, "pending" | "omit")) {
                // Applying one decision to several occurrences does not join
                // them. Unlink a grouped answer back into selectable pieces,
                // also when its two sides have different paragraph counts.
                for unit in self.slice(s) {
                    let part = [s[0].max(unit.s[0]), s[1].min(unit.s[1])];
                    if let Some(part) = core(&self.source, part) {
                        if action == "release" {
                            ranges.extend(
                                rows(&self.source, part, true)
                                    .into_iter()
                                    .map(|r| (r, None)),
                            );
                        } else {
                            ranges.push((part, None));
                        }
                    }
                }
            } else {
                ranges.push((s, t));
            }
        }
        let mut divided = None;
        if action == "order" {
            // Both selections must contain the same number of complete
            // cells. A user can explicitly combine a different number
            // into one unit with "align", never by dropping a remainder.
            let [(s, Some(t))] = ranges.as_slice() else {
                return Err(INVALID.into());
            };
            let cells = |lane: Vec<Cell>, r: Span| -> Result<Vec<Span>> {
                let spans: Vec<_> = lane
                    .into_iter()
                    .map(|c| c.span)
                    .filter(|&a| includes(r, a))
                    .collect();
                if spans.first().is_none_or(|p| p[0] != r[0])
                    || spans.last().is_none_or(|p| p[1] != r[1])
                {
                    return Err(INVALID.into());
                }
                Ok(spans)
            };
            let (src, tgt) = if let [u] = self.slice(*s)
                && u.trust()
                && core(&self.source, u.s) == Some(*s)
                && u.t == Some(*t)
            {
                // Dividing an intact result does not make its words handwritten.
                // Conversely, no part of a corrected or approved answer can lose
                // protection just because its parent no longer exists.
                divided = Some(if u.protected() { Hand } else { u.record.origin });
                self.divisions(*s, *t).ok_or(INVALID)?
            } else {
                let [left, right] = self.layout();
                (cells(left, *s)?, cells(right, *t)?)
            };
            if src.len() != tgt.len() {
                return Err(INVALID.into());
            }
            ranges = src.into_iter().zip(tgt.into_iter().map(Some)).collect();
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
            if let Some(held) = prior.filter(|u| {
                matches!(action, "align" | "order" | "confirm") && u.t == t && u.trust()
            }) {
                add.push((*held).clone());
                continue;
            }
            let id = prior.map(|u| u.record.id.clone());
            let origin = match (action, t) {
                ("release", _) => Doubt,
                ("omit", None) => Omitted,
                ("pending", None) => Ready,
                // A user-supplied translation is protected before confirmation.
                // Pairing it must not silently grant permission to edit it.
                ("confirm" | "order" | "align", Some(_)) => divided.unwrap_or(Hand),
                ("align", None) => Pending,
                _ => return Err(INVALID.into()),
            };
            let t = t.filter(|_| origin != Doubt);
            let mut u = self.session.unit(s, t, origin);
            // Only a real delivery has a receipt. Never propagate the parent’s
            // request, evidence or TM reuse permission to its new children.
            Arc::make_mut(&mut u.record).receipt = None;
            if let Some(id) = id {
                Arc::make_mut(&mut u.record).id = id
            }
            add.push(u);
        }
        self.disconnect(&sources, &targets, true);
        Arc::make_mut(&mut self.units).extend(add);
        self.fill();
        self.inferred = false;
        self.invalidate_caches();
        Ok(())
    }

    pub(super) fn slice(&self, s: Span) -> &[Unit] {
        let i = self.units.partition_point(|u| u.s[1] <= s[0]);
        let count = self.units[i..].partition_point(|u| u.s[0] < s[1]);
        &self.units[i..i + count]
    }

    // Unassigned target text may cover any source in its gap. Only
    // a known vacancy may be shown or written as an empty slot.
    pub(super) fn translations(&self, items: Units, ranges: Vec<Span>) -> Vec<Option<Vec<usize>>> {
        let mut plan = None;
        ranges
            .into_iter()
            .map(|s| {
                let at = self.translation_for(items, s)?;
                if at.is_empty()
                    && !plan
                        .get_or_insert_with(|| self.plan_for(items, plan::View::Slots))
                        .allows(core(&self.source, s)?)
                {
                    return None;
                }
                Some(at)
            })
            .collect()
    }

    /// null = not a closed set of units, [] = genuinely untranslated.
    /// A replaceable range must not consume any foreign target text.
    pub(super) fn translation(&self, span: Span) -> Option<Vec<usize>> {
        self.translation_for(Units::Flat(&self.units), span)
    }
    pub(super) fn translation_for(&self, items: Units, span: Span) -> Option<Vec<usize>> {
        let s = core(&self.source, span)?;
        let units = items.range(s);
        let mut targets = vec![];
        for i in units.clone() {
            let u = items.at(i);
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
    pub(super) fn edited<'a>(
        &self,
        units: impl Iterator<Item = std::borrow::Cow<'a, Unit>>,
        source: Option<Span>,
        target: Option<Span>,
    ) -> bool {
        let t = target.unwrap_or_else(|| whole(&self.target));
        let mut covered = vec![];
        for u in units {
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
    pub(super) fn review_rows(&self) -> Vec<Row> {
        self.rows_for(Units::Flat(&self.units))
    }

    pub(super) fn rows_for(&self, items: Units) -> Vec<Row> {
        self.rows_in(items, 0..items.len())
    }

    pub(super) fn rows_in(&self, items: Units, ranks: std::ops::Range<usize>) -> Vec<Row> {
        if ranks.clone().all(|i| items.at(i).record.origin == Pending) {
            return Vec::new();
        }
        let mut out: Vec<Row> = Vec::new();
        let mut anchors: Vec<usize> = Vec::new();
        for i in ranks {
            let u = items.at(i);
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

    fn review_partition(&self, items: Units, limit: usize, merge: bool) -> Result<ReviewPartition> {
        use crate::segmentation::{SEGMENTATION_VERSION, pair_chars, pair_regions};
        if limit == 0 {
            return Err(INVALID.into());
        }
        let s: Vec<char> = self.source.chars().collect();
        let t: Vec<char> = self.target.chars().collect();
        // An unaligned import can be checked as text, without predicting a
        // target for any source unit. Nothing here creates a correspondence.
        let rows = self.rows_for(items);
        let unpaired = rows.is_empty();
        let (pairs, version) = if unpaired {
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
        Ok(ReviewPartition {
            rows,
            pairs,
            version,
            unpaired,
        })
    }

    pub(super) fn review(
        &self,
        items: Units,
        segmented: bool,
        limit: usize,
        merge: bool,
    ) -> Result<Review> {
        let part = self.review_partition(items, limit, merge)?;
        // The unmerged view is for local structure checks only. It never
        // sends a term request. Neither binding has to rebuild these windows
        // from all the links or send either text back to the kernel.
        let explicit = merge && !(part.unpaired && self.inferred);
        let (windows, reasons, cuts) = project_review_slice(&part.rows, &part.pairs, explicit)?;
        Ok(Review {
            whole: (explicit && !segmented)
                .then(|| links(&part.rows, whole(&self.source), whole(&self.target))),
            windows,
            pairs: part.pairs,
            version: part.version,
            reasons,
            cuts,
        })
    }

    pub(super) fn review_slice(
        &self,
        limit: usize,
        merge: bool,
        from: usize,
        to: Option<usize>,
    ) -> Result<ReviewSlice> {
        let part = self.review_partition(Units::Flat(&self.units), limit, merge)?;
        let total = part.pairs.len();
        let start = from.min(total);
        let end = to.map_or(total, |v| v.min(total)).max(start);
        let explicit = merge && !(part.unpaired && self.inferred);
        let pairs = part.pairs[start..end].to_vec();
        let (windows, reasons, cuts) = project_review_slice(&part.rows, &pairs, explicit)?;
        Ok(ReviewSlice {
            from: start,
            to: end,
            total,
            windows,
            pairs,
            version: part.version,
            reasons,
            cuts,
        })
    }

    pub(super) fn unit_stats(&self) -> UnitStats {
        let mut stats = UnitStats::default();
        for unit in self.units.iter() {
            stats.adjust(unit, true);
        }
        stats.refresh(self);
        stats
    }

    /// Project only proven pairs. The format parser, which knows the original
    /// cells/cues, checks complete coverage before any export or QA pass.
    pub(super) fn slots(&self, items: Units) -> crate::formats::SlotMap {
        crate::formats::SlotMap::Units {
            units: items
                .iter()
                .filter(|u| u.trust())
                .map(|u| {
                    [
                        core(&self.source, u.s).unwrap(),
                        core(&self.target, u.t.unwrap()).unwrap(),
                    ]
                })
                .collect(),
        }
    }

    /// Old workfiles can only store a small, ordered set of text spans.
    /// Never encode a stale, omitted or uncertain row as a translation.
    pub(super) fn legacy_rows(&self, items: Units) -> Option<Vec<Pair>> {
        use crate::formats::{MAX_ALIGNMENT_SPAN_SCALARS, MAX_AUTO_ALIGNMENTS};
        if items.len() > MAX_AUTO_ALIGNMENTS || !items.iter().any(|u| u.trust()) {
            return None;
        }
        let range = |body: &Rope, span| {
            let [start, end] = core(body, span)?;
            (end - start <= MAX_ALIGNMENT_SPAN_SCALARS).then(|| Range {
                start,
                end,
                text: Some(text(body, [start, end])),
            })
        };
        let mut at = 0;
        items
            .iter()
            .map(|u| {
                let source = range(&self.source, u.s)?;
                let target = if u.trust() {
                    let t = range(&self.target, u.t?)?;
                    if t.start < at {
                        return None;
                    }
                    at = t.end;
                    Some(t)
                } else {
                    None
                };
                Some(Pair { source, target })
            })
            .collect()
    }

    /// Filter the session's evidence by delivery identity in reading order.
    /// No paragraph text, coordinates or translation plan are needed.
    pub fn receipts(&self) -> Vec<&str> {
        self.units.iter().filter_map(Unit::receipt).collect()
    }

    /// The editor can show a particular call's metadata without projecting
    /// every pair each time a piece arrives. Ignore indentation at the seam.
    pub(super) fn receipt(&self, items: Units, start: usize) -> Option<Value> {
        let i = items.range([start, self.source.len_chars()]).next()?;
        let u = items.at(i);
        let key = u.receipt()?;
        let source = core(&self.source, u.s)?;
        if start > source[0] || ink(&self.source, [start, source[0]]) {
            return None;
        }
        Some(json!({"index":i,"receipt":key,"source":source,"target":core(&self.target,u.t?)?}))
    }

    /// The same occurrence drives navigation, manual adoption, propagation
    /// and automatic reuse. Displaying a stale translation is allowed,
    /// confirming it or replacing it implicitly is not.
    fn memory_row(&self, items: Units, u: &Unit, pending: &mut Option<plan::Plan>) -> MemoryRow {
        self.row_with_slot(u, |source| {
            pending
                .get_or_insert_with(|| self.plan_for(items, plan::View::Slots))
                .allows(source)
        })
    }

    pub(super) fn row_with_slot(&self, u: &Unit, allows: impl FnOnce(Span) -> bool) -> MemoryRow {
        let source = core(&self.source, u.s).unwrap();
        let target = u.t.and_then(|t| core(&self.target, t));
        let trusted = u.trust();
        let receipt = u.receipt();
        MemoryRow {
            id: u.record.id.clone(),
            source,
            target,
            origin: u.record.origin,
            trusted,
            protected: u.protected(),
            confirmed: u.record.confirmed,
            automatic: !u.human() && receipt.is_some(),
            receipt: u.record.receipt.clone().filter(|_| trusted),
            previous: u.record.correction_from.clone().filter(|_| trusted),
            fillable: target.is_none() && allows(source),
        }
    }

    pub(super) fn memory(&self, items: Units) -> Vec<MemoryRow> {
        let mut pending = None;
        items
            .iter()
            .map(|u| self.memory_row(items, &u, &mut pending))
            .collect()
    }

    /// Requests can outlive a revision or the undo step that started them.
    /// Resolve the original source occurrence, both cores and the actual
    /// request links together. No text or ids cross the binding for this.
    pub(super) fn review_keys(&self, ranges: Vec<[Span; 2]>) -> Vec<Option<String>> {
        let rows = self.review_rows();
        ranges
            .into_iter()
            .map(|[s, t]| {
                self.review_key(
                    Units::Flat(&self.units),
                    s,
                    t,
                    !(rows.is_empty() && self.inferred),
                    |_| links(&rows, s, t),
                )
            })
            .collect()
    }

    pub(super) fn review_key(
        &self,
        items: Units,
        s: Span,
        t: Span,
        explicit: bool,
        project: impl FnOnce(std::ops::Range<usize>) -> Vec<Link>,
    ) -> Option<String> {
        use sha2::Digest;
        let [a, b] = core(&self.source, s)?;
        let units = items.range([a, b]);
        if units.is_empty()
            || core(&self.source, items.at(units.start).s)?[0] != a
            || core(&self.source, items.at(units.end - 1).s)?[1] != b
            || t[0] > t[1]
            || t[1] > self.target.len_chars()
        {
            return None;
        }
        let mut key =
            state::body_hash([self.source.slice(s[0]..s[1]), self.target.slice(t[0]..t[1])]);
        key.update(self.id.as_bytes());
        for i in units.clone() {
            key.update(b"/");
            key.update(items.at(i).record.id.as_bytes());
        }
        if explicit {
            key.update(b":");
            for n in project(units).into_iter().flatten() {
                key.update((n as u64).to_le_bytes());
            }
        }
        Some(format!("{:x}", key.finalize()))
    }

    /// The two extents needed to scroll the other editor. In a gap, the
    /// viewport can stay at the nearest real edge. Nothing is paired by
    /// that choice. No text, request planning or review partition is needed.
    pub(super) fn reading(&self, side: Side, at: usize) -> Option<[Span; 2]> {
        let units = &self.units;
        let distance = |u: &&Unit| {
            let [a, b] = u.range(side).unwrap();
            (at.abs_diff(at.clamp(a, b)), a != at, a > at)
        };
        let trusted = |u: &&Unit| u.trust();
        let unit = match side {
            Source => {
                let i = units.partition_point(|u| u.s[0] <= at);
                units[..i]
                    .iter()
                    .rev()
                    .find(trusted)
                    .into_iter()
                    .chain(units[i..].iter().find(trusted))
                    .min_by_key(distance)
            }
            // Targets need not follow source order; search via the target-offset index.
            Target => {
                let order = &self.target_index().order;
                let i = order.partition_point(|&idx| units[idx].t.unwrap()[0] <= at);
                order[..i]
                    .iter()
                    .rev()
                    .map(|&idx| &units[idx])
                    .find(trusted)
                    .into_iter()
                    .chain(order[i..].iter().map(|&idx| &units[idx]).find(trusted))
                    .min_by_key(distance)
            }
        }?;
        let s = core(&self.source, unit.s)?;
        let t = core(&self.target, unit.t?)?;
        Some(if side == Source { [s, t] } else { [t, s] })
    }

    /// A source position follows reading order. A target position needs
    /// its own exact owner. A loose passage has no source or neighbours.
    pub(super) fn focus(&self, side: Option<Side>, at: usize) -> Option<Value> {
        let units = &self.units;
        let index = match side {
            None => at.min(units.len().saturating_sub(1)),
            Some(Source) => {
                let i = units.partition_point(|u| u.s[0] <= at).saturating_sub(1);
                if core(&self.source, units.get(i)?.s)?[0] > at {
                    i.saturating_sub(1)
                } else {
                    i
                }
            }
            Some(Target) => {
                let mut free = whole(&self.target);
                let mut found = None;
                let order = &self.target_index().order;
                let pos = order.partition_point(|&idx| units[idx].t.unwrap()[1] < at);
                if pos > 0 {
                    free[0] = free[0].max(units[order[pos - 1]].t?[1]);
                }
                // Only coordinates are inspected. A moved translation can
                // precede its source neighbour. At shared edges prefer the right.
                for &i in &order[pos..] {
                    let mut t = units[i].t?;
                    if t[0] > at {
                        free[1] = free[1].min(t[0]);
                        break;
                    }
                    if t[0] <= at && at <= t[1] {
                        t = core(&self.target, t)?;
                    }
                    if t[1] < at {
                        free[0] = free[0].max(t[1]);
                    } else if t[0] > at {
                        free[1] = free[1].min(t[0]);
                    } else {
                        found = Some((i, t));
                        if at < t[1] {
                            break;
                        }
                    }
                }
                match found {
                    Some((i, _)) if units[i].trust() => i,
                    Some((_, t)) => return Some(json!({"loose":t})),
                    None if self.target.len_chars() == 0 => 0,
                    None => {
                        let t = core(&self.target, free)?;
                        return (t[0] <= at && at <= t[1]).then(|| json!({"loose":t}));
                    }
                }
            }
        };
        let row = self.memory_row(Units::Flat(units), units.get(index)?, &mut None);
        let source = |i: usize| core(&self.source, units.get(i)?.s);
        let anchor = row.target.is_none().then(|| {
            units[..index]
                .iter()
                .rev()
                .find_map(|u| core(&self.target, u.t?).map(|t| t[1]))
                .unwrap_or(0)
        });
        Some(
            json!({"index":index,"anchor":anchor,"row":row,"prev":index.checked_sub(1).and_then(source),
                    "next":source(index+1)}),
        )
    }
}

impl UnitStats {
    pub(super) fn adjust(&mut self, u: &Unit, add: bool) {
        let bump = |count: &mut usize| if add { *count += 1 } else { *count -= 1 };
        bump(&mut self.total);
        bump(if u.t.is_some() {
            &mut self.linked
        } else {
            &mut self.unlinked
        });
        if u.trust() {
            bump(&mut self.trusted);
        }
        if u.stale() {
            bump(&mut self.stale);
        }
        if u.protected() {
            bump(&mut self.protected);
        }
        if u.record.confirmed.is_some() {
            bump(&mut self.confirmed);
        }
        bump(match u.record.origin {
            Pending => &mut self.pending,
            Ready => &mut self.ready,
            Machine => &mut self.machine,
            Hand => &mut self.hand,
            Memory => &mut self.memory,
            Imported => &mut self.imported,
            Omitted => &mut self.omitted,
            Doubt => &mut self.doubt,
        });
    }

    pub(super) fn refresh(&mut self, doc: &Document) {
        use crate::formats::{MAX_ALIGNMENT_SPAN_SCALARS, MAX_AUTO_ALIGNMENTS};
        self.source_chars = doc.source.len_chars();
        self.target_chars = doc.target.len_chars();
        self.inferred = doc.inferred;
        self.orphans = doc.orphans.len();
        self.segmented = self.source_chars.max(self.target_chars) > MAX_ALIGNMENT_SPAN_SCALARS
            || self.trusted > MAX_AUTO_ALIGNMENTS;
    }
}
