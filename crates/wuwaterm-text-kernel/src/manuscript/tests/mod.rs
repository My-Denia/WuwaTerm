//! Flat reference model for the ownership traces and differential tests.
//! Recompute summaries and windows from all units, independently of the
//! session's indexes, caches and journal. No snapshot ABI is needed.
use super::*;
use api::Action;

mod ownership;
mod session;

struct Trace {
    next: Option<Document>,
    info: Value,
    value: Value,
}

fn changed(doc: Document, value: impl Serialize, delta: Option<EditDelta>) -> Result<Trace> {
    let items = Units::Flat(&doc.units);
    let stats = doc.unit_stats();
    let mut info = json!(doc.info_for(
        items,
        stats.segmented,
        stats.linked != 0,
        doc.progress(items)
    ));
    if let Some(delta) = delta {
        info["delta"] = json!(delta);
    }
    Ok(Trace {
        next: Some(doc),
        info,
        value: json!(value),
    })
}

fn observed(value: impl Serialize) -> Result<Trace> {
    Ok(Trace {
        next: None,
        info: Value::Null,
        value: json!(value),
    })
}

fn read(doc: &Document, action: Value) -> Value {
    let result = trace(Some(doc), &action.to_string()).unwrap();
    assert!(result.next.is_none());
    result.value
}

fn trace(current: Option<&Document>, input: &str) -> Result<Trace> {
    let action: Action = serde_json::from_str(input).map_err(|_| INVALID)?;
    if matches!(action, Action::Open { .. }) {
        return changed(Document::open(action)?, (), None);
    }
    let doc = current.ok_or(INVALID)?;
    let items = Units::Flat(&doc.units);
    let mut new = doc.clone();
    let value = match action {
        Action::Open { .. } | Action::ReviewMap(_) | Action::ReviewPositions { .. } => {
            unreachable!()
        }
        Action::Text { side } => return observed(doc.body(side).to_string()),
        Action::Save { draft } => {
            return observed(serde_json::from_str::<Value>(&doc.save(draft)?).unwrap());
        }
        Action::Translations { ranges } => return observed(doc.translations(items, ranges)),
        Action::Asked => return observed(doc.asked(items)),
        Action::Preview { range, text } => return observed(doc.preview(items, range, &text)),
        Action::ReplaceTarget { target, units } => new.replace_target(target, units)?,
        Action::Memory => return observed(doc.memory(items)),
        Action::Focus { side, at } => return observed(doc.focus(side, at)),
        Action::Reading { side, at } => return observed(doc.reading(side, at)),
        Action::Layout => return observed(doc.layout_for(items)),
        Action::Pairing => return observed(doc.pairing_for(items)),
        Action::ReviewLinks => return observed(doc.links_for(items)),
        Action::Slots => return observed(doc.slots(items)),
        Action::Receipts => {
            return observed(
                doc.units
                    .iter()
                    .filter_map(Unit::receipt)
                    .collect::<Vec<_>>(),
            );
        }
        Action::Receipt { start } => return observed(doc.receipt(items, start)),
        Action::Reuse { matches } => {
            let writes = new.reuse(matches)?;
            return changed(new, writes, None);
        }
        Action::ReviewKeys { ranges } => return observed(doc.review_keys(ranges)),
        Action::TermGroups(terms) => return observed(terms.project(doc, items)?),
        Action::Review { limit, merge } => {
            return observed(doc.review(items, doc.unit_stats().segmented, limit, merge)?);
        }
        Action::ReviewSlice {
            from,
            to,
            segment_limit,
            limit,
            merge,
        } => {
            let limit = segment_limit
                .or(limit)
                .unwrap_or(crate::segmentation::SEGMENT_LIMIT);
            return observed(doc.review_slice(limit, merge, from.unwrap_or(0), to)?);
        }
        Action::UnitStats => return observed(doc.unit_stats()),
        Action::Edited { source, target } => {
            return observed(doc.edited(items.iter(), source, target));
        }
        Action::Protection {
            range,
            count,
            listed,
        } => {
            return observed(doc.projection(items, range, count, listed));
        }
        Action::RestoreProtection { entries, version } => new.restore_protection(entries, version),
        Action::Approve { ids, direction } => new.approve(ids, direction)?,
        Action::Edit { edits } => {
            let delta = new.edits(edits, &doc.units)?;
            return changed(new, (), Some(delta));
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
        Action::Overview => return observed(doc.overview(items)),
        Action::Plan { split } => return observed(doc.detailed_plan(items, split)),
        Action::Mark { ranges, over } => new.tickets = Arc::new(doc.dispatch(items, ranges, over)?),
        Action::Land {
            range,
            sent,
            text,
            refs,
            human,
        } => {
            let Some(landing) = new.land(range, &sent, &text, refs, human) else {
                return observed(());
            };
            return changed(new, landing, None);
        }
    };
    changed(new, value, None)
}
