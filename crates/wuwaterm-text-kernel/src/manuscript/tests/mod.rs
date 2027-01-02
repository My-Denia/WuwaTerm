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
    let stats = doc.unit_stats();
    let mut info = json!(doc.info_for(stats.segmented, stats.linked != 0, doc.progress(None)));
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
    let mut new = doc.clone();
    let value = match action {
        Action::Open { .. } | Action::ReviewMap(_) | Action::ReviewPositions { .. } => {
            unreachable!()
        }
        Action::Text { side } => return observed(doc.body(side).to_string()),
        Action::Save { draft } => {
            return observed(serde_json::from_str::<Value>(&doc.save(draft)?).unwrap());
        }
        Action::Translations { ranges } => return observed(doc.translations(ranges)),
        Action::Asked => return observed(doc.asked()),
        Action::Preview { range, text } => return observed(doc.preview(range, &text)),
        Action::ReplaceTarget { target, units } => new.replace_target(target, units)?,
        Action::Memory => return observed(doc.memory()),
        Action::Focus { side, at } => {
            return observed(ManuscriptSession::from_document(doc.clone()).focus(side, at));
        }
        Action::Reading { side, at } => {
            return observed(ManuscriptSession::from_document(doc.clone()).reading(side, at));
        }
        Action::Layout => return observed(doc.layout()),
        Action::Pairing => return observed(doc.pairing_for()),
        Action::ReviewLinks => return observed(doc.links_for()),
        Action::Slots => return observed(doc.slots()),
        Action::Receipts => {
            return observed(
                doc.units
                    .iter()
                    .filter_map(Unit::receipt)
                    .collect::<Vec<_>>(),
            );
        }
        Action::Receipt { start } => return observed(doc.receipt(start)),
        Action::Reuse { matches } => {
            let writes = new.reuse(matches)?;
            return changed(new, writes, None);
        }
        Action::ReviewKeys {
            ranges: Some(ranges),
        } => {
            let rows = doc.rows_for();
            return observed(
                ranges
                    .into_iter()
                    .map(|[s, t]| {
                        doc.review_key(s, t, !(rows.is_empty() && doc.inferred), |_| {
                            review::links(&rows, s, t)
                        })
                    })
                    .collect::<Vec<_>>(),
            );
        }
        Action::TermGroups(terms) => return observed(terms.project(doc)?),
        Action::Review { limit, merge } => {
            return observed(doc.review(doc.unit_stats().segmented, limit, merge)?);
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
            let mut full = json!(doc.review(doc.unit_stats().segmented, limit, merge)?);
            let total = full["pairs"].as_array().unwrap().len();
            let from = from.unwrap_or(0).min(total);
            let to = to.unwrap_or(total).clamp(from, total);
            full.as_object_mut().unwrap().remove("whole");
            for key in ["pairs", "windows", "reasons", "proportionalCuts"] {
                if let Some(rows) = full[key].as_array_mut() {
                    *rows = rows[from..to].to_vec();
                }
            }
            full["total"] = json!(total);
            full["from"] = json!(from);
            full["to"] = json!(to);
            return observed(full);
        }
        Action::UnitStats => return observed(doc.unit_stats()),
        Action::StateDigest => return observed(doc.state_digest()),
        Action::Edited { source, target } => {
            return observed(doc.edited(source, target));
        }
        Action::Protection {
            range,
            count,
            listed,
        } => {
            return observed(doc.projection(range, count, listed));
        }
        Action::RestoreProtection { entries, version } => new.restore_protection(entries, version),
        Action::Approve { ids, direction } => new.approve(ids, direction)?,
        Action::Edit { edits, coord, .. } => {
            let edits = match coord {
                api::Coord::Scalar => edits,
                api::Coord::Utf16 => super::session::resolve_utf16_edits(doc, edits)?,
            };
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
        Action::Overview => return observed(doc.overview()),
        Action::Plan { split } => return observed(doc.detailed_plan(split)),
        Action::Mark { ranges, over } => new.tickets = Arc::new(doc.dispatch(ranges, over)?),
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
        _ => return Err(INVALID.into()),
    };
    changed(new, value, None)
}
