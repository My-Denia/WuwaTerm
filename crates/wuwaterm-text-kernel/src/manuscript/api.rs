//! Shared boundary for the existing WASM and PyO3 modules. An operation
//! consumes a small delta and returns an optional new immutable snapshot.
//! Only opening a document sends both texts, and only saving writes state.
use super::*;

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
enum Action {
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
    Plan {
        #[serde(default)]
        split: bool,
    },
    Mark {
        ranges: Option<Vec<Span>>,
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
    Write {
        source: Span,
        over: Span,
        written: String,
        inside: Option<Span>,
        #[serde(default)]
        refs: Vec<Reference>,
        #[serde(default)]
        human: bool,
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
        self.source.len_chars().max(self.target.len_chars()) > MAX_ALIGNMENT_SPAN_SCALARS
            || (self.units.len() > MAX_AUTO_ALIGNMENTS
                && self
                    .units
                    .iter()
                    .filter(|u| u.trust())
                    .nth(MAX_AUTO_ALIGNMENTS)
                    .is_some())
    }
}
fn next(doc: Document, result: String) -> Result<(Option<Document>, String)> {
    let segmented = doc.segmented();
    let info = json!({"id":&*doc.id,"count":doc.units.len(),"inferred":doc.inferred,"segmented":segmented,
        "linked":doc.units.iter().any(|u|u.t.is_some()),
        "pending":doc.units.iter().any(|u|matches!(u.record.origin,Pending|Ready|Doubt)||u.stale())});
    Ok((Some(doc), format!("[{info},{result}]")))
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
                                .get_or_insert_with(|| doc.plan(false))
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
        Action::Slots => return read(doc.slots()),
        Action::Legacy => return read(doc.legacy_rows()),
        Action::Receipt { start } => return read(doc.receipt(start)),
        Action::Reuse { matches } => {
            let writes = new.reuse(matches)?;
            return next(new, encode(writes)?);
        }
        Action::ReviewKeys { ranges } => return read(doc.review_keys(ranges)),
        Action::TermGroups(terms) => return read(terms.project(doc)?),
        Action::Review { limit, merge } => return read(doc.review(limit, merge)?),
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
        Action::Edit { edits } => new.edits(edits)?,
        Action::Align { pairs, action } => new.align(pairs, &action)?,
        Action::Plan { split } => return read(doc.detailed_plan(split)),
        Action::Mark { ranges } => new.mark(ranges)?,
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
        Action::Write {
            source,
            over,
            written,
            inside,
            refs,
            human,
        } => {
            let x = over[0];
            // An explicit replacement names both sides of one closed set.
            // A blank destination must still be authorised by the live plan.
            let permitted = if x == over[1] {
                doc.plan(false).allows(source)
            } else {
                core(&doc.target, over)
                    .is_some_and(|r| doc.translation(source).as_deref() == Some(r.as_slice()))
            };
            if !permitted || x > doc.target.len_chars() {
                return Err(INVALID.into());
            }
            let (written, inside) = if let Some(inside) = inside {
                (written, inside)
            } else {
                let (lead, word) = doc.spacing(x, &written);
                let start = x + lead.len();
                (
                    format!("{lead}{word}"),
                    [start, start + word.chars().count()],
                )
            };
            new.write(source, over, &written, inside, refs, human)?;
            return next(new, encode(written)?);
        }
    };
    next(new, encode(value)?)
}
