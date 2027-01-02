//! Bilingual manuscript. A unit is an occurrence, not a string or
//! an editor position. Edits move its two ranges; only an explicit decision
//! or a checked translation can create a correspondence. All ranges are
//! half-open Unicode scalar offsets, including at the WASM boundary.
use crate::text_spans::is_py_isspace as space;
use ropey::Rope;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::{HashMap, HashSet};
use std::sync::{
    Arc, OnceLock,
    atomic::{AtomicUsize, Ordering},
};

mod api;
mod edit;
mod plan;
mod protection;
mod review;
mod session;
mod state;
mod terms;
#[cfg(test)]
mod tests;

pub use api::{DeliveryHints, DeliveryItem, ManuscriptInfo};
pub use edit::{Edit, EditDelta};
pub use plan::{Notice, Overview};
use protection::Detached;
pub use protection::Direction;
pub use review::{Cell, Pairing, ReviewLink};
pub use review::{MemoryRow, ReviewSlice, UnitStats};
pub use session::{
    Focus, ManuscriptSession, ReviewDelta, Splice, Step, UnitPosition, Utf16Splice,
};
pub type Span = [usize; 2];
// A span is a list in both bindings. Serde arrays otherwise become
// tuples in Python, including inside focus, edit and delivery records.
fn span_list<S: serde::Serializer>(
    value: &(impl Copy + Into<Option<Span>>),
    serializer: S,
) -> std::result::Result<S::Ok, S::Error> {
    let span: Option<Span> = (*value).into();
    span.as_ref().map(Span::as_slice).serialize(serializer)
}

type Result<T> = std::result::Result<T, String>;
const INVALID: &str = "invalid manuscript range or state";

#[derive(Clone, Copy, Deserialize, Serialize, PartialEq, Eq, Debug)]
#[serde(rename_all = "lowercase")]
pub enum Side {
    Source,
    Target,
}
use Side::*;

#[derive(Clone, Copy, Deserialize, Serialize, PartialEq, Eq, Debug)]
#[serde(rename_all = "lowercase")]
pub enum Origin {
    Pending,
    Ready,
    Machine,
    Hand,
    Memory,
    Imported,
    Omitted,
    Doubt,
}
use Origin::*;

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq, Hash)]
#[serde(deny_unknown_fields)]
struct Reference {
    kind: String,
    source: String,
    target: String,
}

/// Large and unchanged through ordinary position shifts. Missing 'before'
/// means the live source is current. A stale source is never carried as
/// evidence, nor written into a file. 'draft' is only the underlying model
/// wording of an edited translation.
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Record {
    id: Arc<str>,
    origin: Origin,
    // A current machine answer and its source move together. Changing
    // either makes it stale, handwritten or a different record.
    #[serde(skip)]
    answer: OnceLock<plan::AnswerShape>,
    // An author confirmed this unit in this direction, including when a
    // paragraph contains several units or one unit spans several paragraphs.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    confirmed: Option<Direction>,
    // The source occurrence outlives a retranslation. A receipt belongs to
    // one particular answer. Neither session-only field goes to disk.
    #[serde(skip)]
    receipt: Option<Arc<str>>,
    #[serde(skip)]
    correction_from: Option<Arc<str>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    before: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    draft: Option<Arc<str>>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    refs: Vec<Reference>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Unit {
    s: Span,
    t: Option<Span>,
    record: Arc<Record>,
}

impl Unit {
    fn range(&self, side: Side) -> Option<Span> {
        if side == Source { Some(self.s) } else { self.t }
    }
    fn set(&mut self, side: Side, range: Span) {
        if side == Source {
            self.s = range
        } else {
            self.t = Some(range)
        }
    }
    fn stale(&self) -> bool {
        self.record.before.is_some()
    }
    fn human(&self) -> bool {
        self.record.origin == Imported || self.protected()
    }
    fn protected(&self) -> bool {
        self.record.confirmed.is_some() || matches!(self.record.origin, Hand | Memory)
    }
    fn trust(&self) -> bool {
        self.t.is_some() && !self.stale() && self.record.origin != Doubt
    }
    fn receipt(&self) -> Option<&str> {
        self.record.receipt.as_deref().filter(|_| self.trust())
    }
    fn reset(&mut self, origin: Origin) {
        self.t = None;
        let r = Arc::make_mut(&mut self.record);
        r.origin = origin;
        r.confirmed = None;
        r.before = None;
        r.draft = None;
        r.refs.clear();
        r.receipt = None;
        r.correction_from = None;
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
struct Range {
    start: usize,
    end: usize,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    text: Option<String>,
}
impl Range {
    fn present(&self, body: &Rope) -> Option<Span> {
        let span = [self.start, self.end];
        if !fits(body, span)
            || self
                .text
                .as_deref()
                .is_some_and(|value| body.slice(self.start..self.end) != value)
        {
            return None;
        }
        core(body, span)
    }
}
impl From<Span> for Range {
    fn from([start, end]: Span) -> Self {
        Self {
            start,
            end,
            text: None,
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
struct Pair {
    source: Range,
    target: Option<Range>,
}

impl From<(Span, Option<Span>)> for Pair {
    fn from((source, target): (Span, Option<Span>)) -> Self {
        Self {
            source: source.into(),
            target: target.map(Into::into),
        }
    }
}

#[derive(Debug, Deserialize)]
struct Seed {
    start: usize,
    end: usize,
    left: usize,
    right: usize,
    baseline: Option<String>,
    #[serde(default)]
    refs: Vec<Reference>,
    #[serde(default)]
    human: bool,
    #[serde(default)]
    drafted: bool,
}

/// Session-only evidence of a cut, never an inference from the nth
/// occurrence of matching text. Survives undo. Cannot travel with a file.
#[derive(Clone)]
struct Cut {
    transfer: String,
    side: Side,
    text: String,
    from: usize,
    units: Vec<Unit>,
}

#[derive(Clone, Copy)]
struct Ticket {
    at: Span,
    sent: usize,
    // A requested replacement needs the entire originally selected pair.
    over: Option<Span>,
}

/// The client supplies a fresh random namespace on each open. The counter
/// belongs to the session, not the undo stack: branching cannot reuse an id.
struct Session {
    key: String,
    next: AtomicUsize,
}
impl Session {
    fn id(&self) -> String {
        format!(
            "{}-{:x}",
            self.key,
            self.next.fetch_add(1, Ordering::Relaxed)
        )
    }
    fn unit(&self, s: Span, t: Option<Span>, origin: Origin) -> Unit {
        let id: Arc<str> = self.id().into();
        Unit {
            s,
            t,
            record: Arc::new(Record {
                receipt: matches!(origin, Machine | Memory).then(|| id.clone()),
                correction_from: None,
                confirmed: None,
                answer: OnceLock::new(),
                id,
                origin,
                before: None,
                draft: None,
                refs: vec![],
            }),
        }
    }
}

/// Linked units in target order. Spans live in each snapshot's units, so
/// edits that only shift offsets can share this order with undo history.
#[derive(Debug)]
struct TargetIndex {
    order: Vec<usize>,
    // Only non-monotone translations need the inverse permutation and
    // source-sorted linked indices.
    ranks: Vec<usize>,
    source_order: Vec<usize>,
    crossed: Vec<bool>,
}

#[derive(Clone)]
struct Document {
    id: Arc<str>,
    session: Arc<Session>,
    source: Rope,
    target: Rope,
    structured_slots: Option<Arc<api::VerifiedSlots>>,
    units: Arc<Vec<Unit>>,
    gaps: [(usize, isize); 2],
    // Disconnected target intervals left behind by a deleted source.
    orphans: Arc<Vec<Span>>,
    // Old files may protect text that has no bilingual link.
    detached: Arc<Vec<Detached>>,
    cut: Option<Arc<Cut>>,
    insertion: Option<edit::Insertion>,
    tickets: Arc<Vec<Ticket>>,
    inferred: bool,
    target_index: OnceLock<Arc<TargetIndex>>,
    body_digest: OnceLock<String>,
}

// Raw offsets can be negative when the gap moves left. Wrapping addition
// keeps this reversible even when the accumulated insertion exceeds a span.
fn shifted(span: Span, delta: isize) -> Span {
    span.map(|x| x.wrapping_add_signed(delta))
}

fn overlap([a, b]: Span, [c, d]: Span) -> bool {
    a < d && c < b
}
fn includes([a, b]: Span, [c, d]: Span) -> bool {
    a <= c && d <= b
}
fn fits(body: &Rope, [a, b]: Span) -> bool {
    a < b && b <= body.len_chars()
}
fn text(body: &Rope, [a, b]: Span) -> String {
    body.slice(a..b).to_string()
}
fn whole(body: &Rope) -> Span {
    [0, body.len_chars()]
}
fn core(body: &Rope, [a, b]: Span) -> Option<Span> {
    if !fits(body, [a, b]) {
        return None;
    }
    let slice = body.slice(a..b);
    let first = slice.chars().position(|c| !space(c))?;
    let last = slice
        .chars_at(b - a)
        .reversed()
        .take_while(|c| space(*c))
        .count();
    Some([a + first, b - last])
}
fn ink(body: &Rope, span: Span) -> bool {
    fits(body, span) && body.slice(span[0]..span[1]).chars().any(|c| !space(c))
}
fn words(a: &str, b: &str) -> bool {
    a.chars()
        .filter(|&c| !space(c))
        .eq(b.chars().filter(|&c| !space(c)))
}
fn line_break(c: char) -> bool {
    c == '\n' || c == '\r'
}
fn breaks(s: &str) -> impl Iterator<Item = &str> {
    s.match_indices(['\n', '\r']).filter_map(move |(i, c)| {
        if c == "\n" && s[..i].ends_with('\r') {
            None
        } else if c == "\r" && s[i + 1..].starts_with('\n') {
            Some("\r\n")
        } else {
            Some(c)
        }
    })
}

/// Visible rows. Paragraphs use blank lines when present; otherwise rows.
/// CRLF is a single break, even across rope chunks.
fn rows(body: &Rope, [a, b]: Span, paragraphs: bool) -> Vec<Span> {
    if a >= b {
        return vec![];
    }
    let mut out: Vec<Span> = vec![];
    let (mut prev, mut gap, mut separated) = ('\0', 0, false);
    let mut cuts = vec![];
    for (i, c) in body.slice(a..b).chars().enumerate() {
        if line_break(c) && !(prev == '\r' && c == '\n') {
            gap += 1;
        }
        if !space(c) {
            if gap > 0 || out.is_empty() {
                if !out.is_empty() && gap >= 2 {
                    cuts.push(out.len());
                    separated = true;
                }
                out.push([i + a, i + a + 1]);
            } else {
                out.last_mut().unwrap()[1] = a + i + 1;
            }
            gap = 0;
        }
        prev = c;
    }
    if !paragraphs || !separated {
        return out;
    }
    cuts.push(out.len());
    let mut left = 0;
    cuts.into_iter()
        .map(|right| {
            let span = [out[left][0], out[right - 1][1]];
            left = right;
            span
        })
        .collect()
}

impl Document {
    fn index(&self, side: Side, rank: usize) -> usize {
        if side == Source {
            rank
        } else {
            self.target_index().order[rank]
        }
    }

    fn partition(&self, side: Side, test: impl Fn(Span) -> bool) -> usize {
        fn split<T>(
            rows: &[T],
            (gap, shift): (usize, isize),
            span: impl Fn(&T) -> Span,
            test: impl Fn(Span) -> bool,
        ) -> usize {
            let (left, right) = rows.split_at(gap);
            let suffix = |u: &T| test(shifted(span(u), shift));
            if let Some((last, rest)) = left.split_last()
                && !test(span(last))
            {
                if rest.last().is_none_or(|u| test(span(u))) {
                    return rest.len();
                }
                return rest.partition_point(|u| test(span(u)));
            }
            if right.first().is_none_or(|u| !suffix(u)) {
                return gap;
            }
            gap + right.partition_point(suffix)
        }
        let gap = self.gaps[side as usize];
        match side {
            Source => split(&self.units, gap, |u| u.s, test),
            Target => split(
                &self.target_index().order,
                gap,
                |&i| self.units[i].t.unwrap(),
                test,
            ),
        }
    }

    fn range(&self, [a, b]: Span) -> std::ops::Range<usize> {
        self.partition(Source, |r| r[1] <= a)..self.partition(Source, |r| r[0] < b)
    }

    fn at(&self, i: usize) -> Unit {
        let mut u = self.units[i].clone();
        let [(s, ds), (t, dt)] = self.gaps;
        if i >= s {
            u.s = shifted(u.s, ds)
        }
        if dt != 0
            && let Some(span) = u.t
        {
            let idx = self.target_index();
            let after = if idx.ranks.is_empty() {
                idx.order.get(t).is_some_and(|&first| i >= first)
            } else {
                idx.ranks[i] >= t
            };
            if after {
                u.t = Some(shifted(span, dt))
            }
        }
        u
    }

    fn iter(&self) -> impl Iterator<Item = Unit> + '_ {
        (0..self.units.len()).map(|i| self.at(i))
    }

    // The suffix is stored relative to one movable boundary per language.
    // Moving left subtracts the pending shift from newly covered rows.
    fn move_gap(&mut self, side: Side, to: usize) {
        let (from, delta) = self.gaps[side as usize];
        if from != to && delta != 0 {
            let order = (side == Target).then(|| self.target_index().clone());
            let units = Arc::make_mut(&mut self.units);
            let shift = if to > from { delta } else { -delta };
            for rank in from.min(to)..from.max(to) {
                let u = &mut units[order.as_ref().map_or(rank, |idx| idx.order[rank])];
                u.set(side, shifted(u.range(side).unwrap(), shift));
            }
        }
        self.gaps[side as usize].0 = to;
    }

    fn materialized(&self) -> Self {
        let mut doc = self.clone();
        if self.gaps.iter().any(|&(_, shift)| shift != 0) {
            doc.units = Arc::new(self.iter().collect());
        }
        doc.gaps = Default::default();
        doc
    }

    fn body(&self, side: Side) -> &Rope {
        if side == Source {
            &self.source
        } else {
            &self.target
        }
    }
    fn invalidate_caches(&mut self) {
        self.target_index = OnceLock::new();
    }
    pub(super) fn invalidate_body_digest(&mut self) {
        self.body_digest = OnceLock::new();
    }
    pub(super) fn body_digest(&self) -> &str {
        self.body_digest
            .get_or_init(|| state::digest(&self.source, &self.target))
    }

    fn linked_source_order(&self) -> &[usize] {
        let idx = self.target_index();
        if idx.ranks.is_empty() {
            &idx.order
        } else {
            &idx.source_order
        }
    }

    fn target_index(&self) -> &Arc<TargetIndex> {
        self.target_index.get_or_init(|| {
            let linked = || {
                self.units
                    .iter()
                    .enumerate()
                    .filter_map(|(i, u)| u.t.map(|_| i))
            };
            let mut order: Vec<_> = linked().collect();
            let mut ranks = vec![];
            let mut source_order = vec![];
            let mut crossed = vec![];
            let start = |&i: &usize| self.units[i].t.unwrap()[0];
            if !order.is_sorted_by_key(start) {
                source_order = order.clone();
                order.sort_unstable_by_key(start);
                ranks.resize(self.units.len(), 0);
                for (rank, &i) in order.iter().enumerate() {
                    ranks[i] = rank;
                }
                // A cut is open until both prefixes cover the same links.
                let (mut high, mut open) = (0, false);
                for (rank, i) in linked().enumerate() {
                    high = high.max(ranks[i]);
                    if open || high > rank {
                        crossed.resize(i + 1, false);
                        crossed[i] = true;
                    }
                    open = high > rank;
                }
            }
            Arc::new(TargetIndex {
                order,
                ranks,
                source_order,
                crossed,
            })
        })
    }

    fn empty(key: String, source: String, target: String) -> Result<Self> {
        if !state::key_ok(&key) {
            return Err(INVALID.into());
        }
        Ok(Self {
            id: Arc::from(key.as_str()),
            session: Arc::new(Session {
                key,
                next: AtomicUsize::new(1),
            }),
            source: Rope::from_str(&source),
            target: Rope::from_str(&target),
            structured_slots: None,
            units: Arc::default(),
            gaps: Default::default(),
            orphans: Arc::default(),
            detached: Arc::default(),
            cut: None,
            insertion: None,
            tickets: Arc::default(),
            inferred: false,
            target_index: OnceLock::new(),
            body_digest: OnceLock::new(),
        })
    }

    /// A result certifies its reported span, not one pair per newline.
    /// Splitting a translation unit needs an explicit alignment.
    fn seed(&mut self, seeds: Vec<Seed>) -> Result<()> {
        let (mut s_end, mut t_end) = (0, 0);
        for seed in seeds {
            let (s, t) = ([seed.start, seed.end], [seed.left, seed.right]);
            if s[0] < s_end || t[0] < t_end || !ink(&self.source, s) || !ink(&self.target, t) {
                return Err(INVALID.into());
            }
            s_end = s[1];
            t_end = t[1];
            self.attach(
                s,
                t,
                if seed.human {
                    Hand
                } else if seed.drafted {
                    Machine
                } else {
                    Imported
                },
                seed.refs,
                seed.baseline,
            );
        }
        self.fill();
        Ok(())
    }
    fn attach(
        &mut self,
        s: Span,
        t: Span,
        origin: Origin,
        refs: Vec<Reference>,
        baseline: Option<String>,
    ) {
        let t = core(&self.target, t).unwrap();
        let mut unit = self.session.unit(s, Some(t), origin);
        let data = Arc::make_mut(&mut unit.record);
        data.refs = refs;
        data.draft = baseline
            .filter(|b| *b != text(&self.target, t))
            .map(Into::into);
        if data.origin == Machine && data.draft.is_some() {
            data.origin = Hand
        }
        Arc::make_mut(&mut self.units).push(unit);
        self.invalidate_caches();
    }

    /// A full, deliberately requested target replacement is still the same
    /// document. Keep identities where the source occurrence is unchanged.
    fn replace_target(&mut self, target: String, seeds: Vec<Seed>) -> Result<()> {
        let prior = std::mem::take(&mut self.units);
        self.target = Rope::from_str(&target);
        self.invalidate_body_digest();
        self.tickets = Arc::default();
        self.detached = Arc::default();
        self.cut = None;
        self.insertion = None;
        self.orphans = Arc::default();
        self.inferred = seeds.is_empty() && ink(&self.target, whole(&self.target));
        self.invalidate_caches();
        // Starting a replacement run keeps every source boundary, including
        // omissions and manually selected fragments inside a paragraph.
        if seeds.is_empty() {
            self.units = prior;
            for u in Arc::make_mut(&mut self.units) {
                if u.record.origin != Omitted {
                    u.reset(Pending);
                }
            }
            return Ok(());
        }
        self.seed(seeds)?;
        let mut i = 0;
        for u in Arc::make_mut(&mut self.units) {
            let s = core(&self.source, u.s).unwrap();
            while i < prior.len() && prior[i].s[1] <= s[0] {
                i += 1;
            }
            if let Some(old) = prior.get(i).filter(|p| core(&self.source, p.s) == Some(s)) {
                Arc::make_mut(&mut u.record).id = old.record.id.clone();
                if u.t.is_none() && old.record.origin == Omitted {
                    u.reset(Omitted);
                }
            }
        }
        Ok(())
    }

    /// Claim uncovered source only. No word tokenization or inference
    /// from target offsets. All visible source occurs exactly once.
    fn fill(&mut self) {
        let items = Arc::make_mut(&mut self.units);
        items.sort_by_key(|u| u.s);
        let mut at = 0;
        let mut extra = vec![];
        for end in items
            .iter()
            .map(|u| u.s)
            .chain([[self.source.len_chars(); 2]])
        {
            if let Some(s) = core(&self.source, [at, end[0]]) {
                for span in rows(&self.source, s, true) {
                    extra.push(self.session.unit(span, None, Pending));
                }
            }
            at = end[1];
        }
        if !extra.is_empty() {
            items.extend(extra);
            items.sort_by_key(|u| u.s);
            self.invalidate_caches();
        }
    }
    fn reopen(&mut self, alignments: Option<Vec<Pair>>, confirmed: Vec<Span>) -> Result<()> {
        self.inferred = alignments.is_none() && ink(&self.target, whole(&self.target));
        self.invalidate_caches();
        let mut end = 0;
        let mut targets = vec![];
        for p in alignments.unwrap_or_default() {
            let s = p.source.present(&self.source).ok_or(INVALID)?;
            if s[0] < end {
                return Err(INVALID.into());
            }
            end = s[1];
            // A source-only row carries its own boundary. It cannot certify
            // empty target space; the plan checks that before a write.
            let t = p
                .target
                .map(|r| r.present(&self.target).ok_or(INVALID))
                .transpose()?;
            let origin = if let Some(t) = t {
                targets.push(t);
                if confirmed.iter().any(|r| overlap(*r, t)) {
                    Hand
                } else {
                    Imported
                }
            } else {
                Pending
            };
            Arc::make_mut(&mut self.units).push(self.session.unit(s, t, origin));
        }
        targets.sort();
        if targets.windows(2).any(|w| overlap(w[0], w[1])) {
            return Err(INVALID.into());
        }
        self.fill();
        Ok(())
    }
}
