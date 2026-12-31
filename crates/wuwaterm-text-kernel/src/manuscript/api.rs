//! Shared boundary for the existing WASM and PyO3 modules. An operation
//! consumes a small delta and returns an optional new immutable snapshot.
//! Only opening a document sends both texts, and only saving writes state.
use super::*;

fn default_true() -> bool {
    true
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
pub(super) enum Action {
    Open {
        key: String,
        source: String,
        target: String,
        units: Option<Vec<Seed>>,
        state: Option<Value>,
        alignments: Option<Vec<Pair>>,
        #[serde(default)]
        confirmed: Vec<Span>,
    },
    ReplaceTarget {
        target: String,
        units: Vec<Seed>,
    },
    Edit {
        edits: Vec<edit::Edit>,
    },
    Align {
        pairs: Vec<Pair>,
        action: String,
    },
    ConfirmOrder,
    Overview,
    Plan {
        #[serde(default)]
        split: bool,
    },
    Mark {
        ranges: Option<Vec<Span>>,
        over: Option<Span>,
    },
    Asked,
    Preview {
        range: Span,
        #[serde(default)]
        text: String,
    },
    Land {
        range: Span,
        sent: String,
        text: String,
        #[serde(default)]
        human: bool,
        #[serde(default)]
        refs: Vec<Reference>,
    },
    Translations {
        ranges: Vec<Span>,
    },
    Memory,
    Focus {
        side: Option<Side>,
        at: usize,
    },
    Reading {
        side: Side,
        at: usize,
    },
    Layout,
    Pairing,
    ReviewLinks,
    Receipts,
    Slots,
    Legacy,
    Receipt {
        start: usize,
    },
    Reuse {
        matches: Vec<(Span, Option<Span>, String)>,
    },
    ReviewKeys {
        ranges: Vec<[Span; 2]>,
    },
    ReviewMap(review::ReviewMap),
    ReviewPositions {
        edits: Vec<[usize; 3]>,
        ranges: Vec<Span>,
    },
    TermGroups(terms::Terms),
    Review {
        limit: usize,
        merge: bool,
    },
    ReviewSlice {
        #[serde(default)]
        segment_limit: Option<usize>,
        #[serde(default)]
        limit: Option<usize>,
        #[serde(default = "default_true")]
        merge: bool,
        #[serde(default)]
        from: Option<usize>,
        #[serde(default)]
        to: Option<usize>,
        #[serde(default)]
        offset: Option<usize>,
        #[serde(default)]
        count: Option<usize>,
    },
    UnitStats,
    Edited {
        source: Option<Span>,
        target: Option<Span>,
    },
    Protection {
        range: Option<Span>,
        #[serde(default)]
        count: bool,
        #[serde(default)]
        listed: bool,
    },
    RestoreProtection {
        entries: Vec<protection::Entry>,
        version: Option<u8>,
    },
    Approve {
        ids: Vec<String>,
        direction: Direction,
    },
    Save {
        draft: bool,
    },
    Text {
        side: Side,
    },
}

fn encode<T: Serialize>(value: T) -> Result<String> {
    serde_json::to_string(&value).map_err(|e| e.to_string())
}
impl Document {
    pub(super) fn segmented(&self) -> bool {
        use crate::formats::{MAX_ALIGNMENT_SPAN_SCALARS, MAX_AUTO_ALIGNMENTS};
        // A short list of tiny cues can also exceed Core's row capacity.
        if self.source.len_chars().max(self.target.len_chars()) > MAX_ALIGNMENT_SPAN_SCALARS {
            return true;
        }
        if self.units.len() <= MAX_AUTO_ALIGNMENTS {
            return false;
        }
        if let Some(cached) = self.progress_cache.get() {
            return cached.trusted_count > MAX_AUTO_ALIGNMENTS;
        }
        self.units
            .iter()
            .filter(|u| u.trust())
            .nth(MAX_AUTO_ALIGNMENTS)
            .is_some()
    }
}
fn next_with_delta(
    doc: Document,
    result: String,
    delta: Option<edit::EditDelta>,
) -> Result<(Option<Document>, String)> {
    let summary = doc.progress_summary();
    let segmented = doc.segmented();
    let mut info = json!({"id":&*doc.id,"count":doc.units.len(),"inferred":doc.inferred,"segmented":segmented,
        "linked":summary.linked_count > 0,
        "pending":summary.pending,"resumable":summary.resumable});
    if let Some(delta) = delta {
        info["delta"] = json!(delta);
    }
    if let Some(plan::DeliveryCheck { index, repeat }) = summary.check {
        let unit = &doc.units[index];
        let mut item = json!({
            "index": index,
            "id": &unit.record.id,
            "source": core(&doc.source, unit.s),
            "target": unit.t.and_then(|t| core(&doc.target, t)),
        });
        if let Some(span) = repeat {
            item["focus"] = json!(span);
            info["repeated"] = item;
        } else {
            info["unchanged"] = item;
        }
    }
    Ok((Some(doc), format!("[{info},{result}]")))
}
fn next(doc: Document, result: String) -> Result<(Option<Document>, String)> {
    next_with_delta(doc, result, None)
}
fn read<T: Serialize>(value: T) -> Result<(Option<Document>, String)> {
    Ok((None, encode(((), value))?))
}

pub fn execute(current: Option<&Document>, input: &str) -> Result<(Option<Document>, String)> {
    let action: Action = serde_json::from_str(input).map_err(|_| INVALID)?;
    if let Action::Open {
        key,
        source,
        target,
        state,
        units,
        alignments,
        confirmed,
    } = action
    {
        let mut doc = Document::empty(key, source, target)?;
        if let Some(value) = state {
            doc.read(value)?
        } else if let Some(seeds) = units {
            doc.seed(seeds)?
        } else {
            // An obsolete legacy alignment is never a licence to retranslate
            // or to use a matching row number as evidence. Keep both texts.
            if doc.reopen(alignments, confirmed).is_err() {
                doc.units = Arc::default();
                doc.fill();
                for unit in Arc::make_mut(&mut doc.units) {
                    unit.reset(Doubt);
                }
                doc.inferred = false;
            }
        }
        return next(doc, "null".into());
    }
    if let Action::ReviewPositions { edits, ranges } = action {
        return read(review::positions(edits, ranges)?);
    }
    if let Action::ReviewMap(mapping) = action {
        return read(mapping.resolve()?);
    }
    let doc = current.ok_or(INVALID)?;
    let mut new = doc.clone();
    let value = match action {
        Action::Open { .. } | Action::ReviewMap(_) | Action::ReviewPositions { .. } => {
            unreachable!()
        }
        Action::Text { side } => return read(doc.body(side).to_string()),
        Action::Save { draft } => {
            return Ok((None, format!("[null,{}]", doc.save(draft)?)));
        }
        Action::Translations { ranges } => {
            // Unassigned target text may cover any source in its gap. Only
            // a known vacancy may be shown or written as an empty slot.
            let mut plan = None;
            return read(
                ranges
                    .into_iter()
                    .map(|s| {
                        let at = doc.translation(s)?;
                        if at.is_empty()
                            && !plan
                                .get_or_insert_with(|| doc.plan(plan::View::Slots))
                                .allows(core(&doc.source, s)?)
                        {
                            return None;
                        }
                        Some(at)
                    })
                    .collect::<Vec<_>>(),
            );
        }
        Action::Asked => return read(doc.asked()),
        Action::Preview { range, text } => return read(doc.preview(range, &text)),
        Action::ReplaceTarget { target, units } => new.replace_target(target, units)?,
        Action::Memory => return read(doc.memory()),
        Action::Focus { side, at } => return read(doc.focus(side, at)),
        Action::Reading { side, at } => return read(doc.reading(side, at)),
        Action::Layout => return read(doc.layout()),
        Action::Pairing => return read(doc.pairing()),
        Action::ReviewLinks => return read(doc.review_links()),
        Action::Slots => return read(doc.slots()),
        Action::Legacy => return read(doc.legacy_rows()),
        Action::Receipts => return read(doc.receipts()),
        Action::Receipt { start } => return read(doc.receipt(start)),
        Action::Reuse { matches } => {
            let writes = new.reuse(matches)?;
            return next(new, encode(writes)?);
        }
        Action::ReviewKeys { ranges } => return read(doc.review_keys(ranges)),
        Action::TermGroups(terms) => return read(terms.project(doc)?),
        Action::Review { limit, merge } => return read(doc.review(limit, merge)?),
        Action::ReviewSlice {
            segment_limit,
            limit,
            merge,
            from,
            to,
            offset,
            count,
        } => {
            let default_limit = crate::segmentation::SEGMENT_LIMIT;
            let (char_limit, start, end) = if let Some(seg_lim) = segment_limit {
                let start = from.or(offset).unwrap_or(0);
                let end = to.or_else(|| count.or(limit).map(|n| start.saturating_add(n)));
                (seg_lim, start, end)
            } else if from.is_some() || to.is_some() {
                let start = from.unwrap_or(0);
                let end = to.or_else(|| count.map(|n| start.saturating_add(n)));
                (limit.unwrap_or(default_limit), start, end)
            } else if let Some(off) = offset {
                if let Some(cnt) = count {
                    (
                        limit.unwrap_or(default_limit),
                        off,
                        Some(off.saturating_add(cnt)),
                    )
                } else {
                    (default_limit, off, limit.map(|n| off.saturating_add(n)))
                }
            } else {
                (limit.unwrap_or(default_limit), 0, count)
            };
            return read(doc.review_slice(char_limit, merge, start, end)?);
        }
        Action::UnitStats => {
            // Keep the snapshot wire contract frozen during client migration.
            let mut stats = json!(doc.unit_stats());
            let fields = stats.as_object_mut().unwrap();
            fields.remove("source_non_ws_chars");
            fields.remove("target_non_ws_chars");
            return read(stats);
        }
        Action::Edited { source, target } => return read(doc.edited(source, target)),
        Action::Protection {
            range,
            count,
            listed,
        } => {
            return read(doc.projection(range, count, listed));
        }
        Action::RestoreProtection { entries, version } => new.restore_protection(entries, version),
        Action::Approve { ids, direction } => new.approve(ids, direction)?,
        Action::Edit { edits } => {
            let delta = new.edits(edits, &doc.units)?;
            return next_with_delta(new, "null".into(), Some(delta));
        }
        Action::Align { pairs, action } => new.align(pairs, &action)?,
        Action::ConfirmOrder => {
            // Use the proposals of the exact snapshot the editor showed.
            // No round trip of completed translations or candidate spans.
            let pairs = doc.plan(plan::View::Layout).proposed;
            if pairs.is_empty() {
                return Err(INVALID.into());
            }
            new.align(pairs, "align")?;
        }
        Action::Overview => return read(doc.overview()),
        Action::Plan { split } => return read(doc.detailed_plan(split)),
        Action::Mark { ranges, over } => new.mark(ranges, over)?,
        Action::Land {
            range,
            sent,
            text,
            refs,
            human,
        } => {
            let Some(landing) = new.land(range, &sent, &text, refs, human) else {
                return read(());
            };
            return next(new, encode(landing)?);
        }
    };
    next(new, encode(value)?)
}
