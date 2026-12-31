use super::*;
use api::Action;

fn encode(value: impl Serialize) -> Result<String> {
    serde_json::to_string(&value).map_err(|e| e.to_string())
}

impl ManuscriptSession {
    fn structural(&mut self, doc: Document, splices: Vec<Splice>) -> Step {
        let delta = edit::structural_delta(&self.snapshot().units, &doc.units, &HashSet::new());
        let patch = self.install(doc, splices.clone());
        let mut step = self.commit(vec![patch], delta, None, false);
        step.splices = splices;
        step
    }

    pub fn plan(&self, split: bool) -> Result<String> {
        encode(self.snapshot().detailed_plan(split))
    }

    pub fn mark(&mut self, ranges: Option<Vec<Span>>, over: Option<Span>) -> Result<()> {
        let mut doc = self.snapshot();
        doc.mark(ranges, over)?;
        self.doc.tickets = doc.tickets;
        if let Some(last) = self.journal.back_mut() {
            last.typing = None;
        }
        Ok(())
    }

    pub fn land(
        &mut self,
        range: Span,
        sent: &str,
        text: &str,
        human: bool,
    ) -> Result<Option<Step>> {
        self.deliver(range, sent, text, human, vec![])
            .map(|v| v.map(|(step, _)| step))
    }

    fn deliver(
        &mut self,
        range: Span,
        sent: &str,
        text: &str,
        human: bool,
        refs: Vec<Reference>,
    ) -> Result<Option<(Step, plan::Landing)>> {
        let mut doc = self.snapshot();
        let Some(landing) = doc.land(range, sent, text, refs, human) else {
            return Ok(None);
        };
        let [start, end] = landing.over.unwrap_or([landing.at; 2]);
        let splice = Splice {
            side: Target,
            start,
            end,
            text: landing.written.clone(),
        };
        Ok(Some((self.structural(doc, vec![splice]), landing)))
    }

    fn align(&mut self, pairs: Vec<Pair>, action: &str) -> Result<Step> {
        let mut doc = self.snapshot();
        doc.align(pairs, action)?;
        Ok(self.structural(doc, vec![]))
    }

    pub fn split_unit(&mut self, source: Span, target: Span) -> Result<Step> {
        self.align(
            vec![Pair {
                source: source.into(),
                target: Some(target.into()),
            }],
            "order",
        )
    }
    pub fn merge_units(&mut self, source: Span, target: Span) -> Result<Step> {
        self.align(
            vec![Pair {
                source: source.into(),
                target: Some(target.into()),
            }],
            "align",
        )
    }
    pub fn transfer(
        &mut self,
        side: Side,
        range: Span,
        at: usize,
        text: String,
        token: String,
    ) -> Result<Step> {
        if token.is_empty() {
            return Err(INVALID.into());
        }
        let mut cut = Edit::text(side, range[0], range[1], String::new());
        let mut paste = Edit::text(side, at, at, text);
        cut.transfer = Some(token.clone());
        paste.transfer = Some(token);
        self.edit_batch(vec![cut, paste], false)
    }
    pub fn protection(&self, range: Option<Span>, count: bool, listed: bool) -> Result<String> {
        encode(self.snapshot().projection(range, count, listed))
    }

    pub fn land_json(&mut self, request: &str) -> Result<String> {
        let Action::Land {
            range,
            sent,
            text,
            human,
            refs,
        } = serde_json::from_str(request).map_err(|_| INVALID)?
        else {
            return Err(INVALID.into());
        };
        encode(
            self.deliver(range, &sent, &text, human, refs)?
                .map(|(step, landing)| json!({"step":step,"landing":landing})),
        )
    }

    /// JSON boundary for WASM and infrequent nested Python requests.
    /// Save returns raw state JSON, never a JSON-encoded string.
    pub fn request_json(&mut self, input: &str) -> Result<String> {
        #[derive(Deserialize)]
        struct Request<'a> {
            op: &'a str,
            #[serde(default)]
            coalesce: bool,
            step_id: Option<u64>,
            from: Option<usize>,
            to: Option<usize>,
        }
        let req: Request<'_> = serde_json::from_str(input).map_err(|_| INVALID)?;
        match req.op {
            "undo" => return encode(self.undo()?),
            "redo" => return encode(self.redo()?),
            "undo_to" => return encode(self.undo_to(req.step_id.ok_or(INVALID)?)?),
            "review_hashes" => {
                return encode(
                    self.review_hashes(req.from.unwrap_or(0), req.to.unwrap_or(usize::MAX))?,
                );
            }
            "review_keys" => return encode(self.review_keys()?),
            "land" => return self.land_json(input),
            _ => {}
        }
        let action: Action = serde_json::from_str(input).map_err(|_| INVALID)?;
        match action {
            Action::Edit { edits } => encode(self.edit_batch(edits, req.coalesce)?),
            Action::Focus { side, at } => encode(self.focus(side, at)),
            Action::Reading { side, at } => encode(self.reading(side, at)),
            Action::UnitStats => encode(self.unit_stats()),
            Action::ReviewSlice {
                from,
                to,
                segment_limit,
                limit,
                merge,
                ..
            } => encode(
                self.review_range(
                    segment_limit
                        .or(limit)
                        .unwrap_or(crate::segmentation::SEGMENT_LIMIT),
                    merge,
                    from.unwrap_or(0),
                    to.unwrap_or(usize::MAX),
                )?,
            ),
            Action::Save { draft } => self.save_state_json(draft),
            Action::Plan { split } => self.plan(split),
            Action::Mark { ranges, over } => {
                self.mark(ranges, over)?;
                encode(())
            }
            Action::Align { pairs, action } => encode(self.align(pairs, &action)?),
            Action::Protection {
                range,
                count,
                listed,
            } => self.protection(range, count, listed),
            Action::Approve { ids, direction } => {
                let mut doc = self.snapshot();
                doc.approve(ids, direction)?;
                encode(self.structural(doc, vec![]))
            }
            Action::RestoreProtection { entries, version } => {
                let mut doc = self.snapshot();
                doc.restore_protection(entries, version);
                encode(self.structural(doc, vec![]))
            }
            Action::ConfirmOrder => {
                let doc = self.snapshot();
                let proposed = doc.plan(plan::View::Layout).proposed;
                if proposed.is_empty() {
                    return Err(INVALID.into());
                }
                encode(self.align(proposed, "align")?)
            }
            Action::ReplaceTarget { target, units } => {
                let mut doc = self.snapshot();
                doc.replace_target(target.clone(), units)?;
                let splice = Splice {
                    side: Target,
                    start: 0,
                    end: self.stats.target_chars,
                    text: target,
                };
                encode(self.structural(doc, vec![splice]))
            }
            Action::Reuse { matches } => {
                let mut doc = self.snapshot();
                let writes = doc.reuse(matches)?;
                let splices = writes
                    .into_iter()
                    .rev()
                    .map(|(start, end, text)| Splice {
                        side: Target,
                        start,
                        end,
                        text,
                    })
                    .collect();
                encode(self.structural(doc, splices))
            }
            Action::Open { .. } | Action::Land { .. } => Err(INVALID.into()),
            _ => {
                let (next, result) = execute(Some(&self.snapshot()), input)?;
                if next.is_some() {
                    return Err(INVALID.into());
                }
                let (_, value): ((), Value) = serde_json::from_str(&result).map_err(|_| INVALID)?;
                encode(value)
            }
        }
    }
}
