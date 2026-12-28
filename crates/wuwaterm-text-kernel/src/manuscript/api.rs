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
        missing: Option<Span>,
    },
    Segments {
        pairs: Vec<Pair>,
    },
    Mark,
    Asked,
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
    Receipt {
        start: usize,
    },
    Reuse {
        matches: Vec<(Span, Option<Span>, String)>,
    },
    Review {
        limit: usize,
        merge: bool,
    },
    Edited {
        source: Option<Span>,
        target: Option<Span>,
    },
    Lines,
    Approve {
        marks: Vec<(Span, Value)>,
    },
    Save {
        draft: bool,
        #[serde(default)]
        manual: Vec<Span>,
    },
    Text {
        side: Side,
    },
}

fn encode<T: Serialize>(value: T) -> Result<String> {
    serde_json::to_string(&value).map_err(|e| e.to_string())
}
fn next(doc: Document, result: String) -> Result<(Option<Document>, String)> {
    let info = json!({"id":&*doc.id,"guarded":doc.guarded(),"inferred":doc.inferred,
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
    let doc = current.ok_or(INVALID)?;
    let mut new = doc.clone();
    let value = match action {
        Action::Open { .. } => unreachable!(),
        Action::Text { side } => return read(doc.body(side).to_string()),
        Action::Save { draft, manual } => {
            return Ok((None, format!("[null,{}]", doc.save(draft, manual)?)));
        }
        Action::Translations { ranges } => {
            return read(
                ranges
                    .into_iter()
                    .map(|s| doc.translation(s))
                    .collect::<Vec<_>>(),
            );
        }
        Action::Memory => return read(doc.memory()),
        Action::Receipt { start } => return read(doc.receipt(start)),
        Action::Reuse { matches } => {
            let writes = new.reuse(matches)?;
            return next(new, encode(writes)?);
        }
        Action::Review { limit, merge } => return read(doc.review(limit, merge)?),
        Action::Segments { pairs } => return read(doc.segments(pairs)),
        Action::Edited { source, target } => return read(doc.edited(source, target)),
        Action::Lines => return read(doc.lines()),
        Action::Asked => return read(doc.asked()),
        Action::Approve { marks } => new.approve(marks)?,
        Action::ReplaceTarget { target, units } => new.replace_target(target, units)?,
        Action::Edit { edits } => {
            new.edits(edits)?;
            if doc.guarded() && !new.guarded() {
                let marks = new
                    .lines()
                    .iter()
                    .map(|line| {
                        (
                            [line.start, line.end],
                            if line.stood.is_some() {
                                json!(false)
                            } else {
                                json!({"origin":"manual","direction":null,"source_hash":null})
                            },
                        )
                    })
                    .collect();
                new.approve(marks)?;
            }
        }
        Action::Align { pairs, action } => new.align(pairs, &action)?,
        Action::Plan { missing: None } => return read(doc.plan(true)),
        Action::Plan {
            missing: Some([start, count]),
        } => {
            new.answer(start, count)?;
            let result = encode(new.plan(true))?;
            return next(new, result);
        }
        Action::Mark => new.mark(),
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
