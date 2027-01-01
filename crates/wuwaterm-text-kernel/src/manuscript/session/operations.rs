use super::*;
use api::Action;

fn encode(value: impl Serialize) -> Result<String> {
    serde_json::to_string(&value).map_err(|e| e.to_string())
}

impl ManuscriptSession {
    fn structural(&mut self, doc: Document, splices: Vec<Splice>) -> Step {
        let delta = edit::structural_delta(&self.doc.units, &doc.units, &HashSet::new());
        let mut step = self.commit(
            UndoEntry::Snapshot(doc),
            splices.clone(),
            delta,
            None,
            false,
        );
        step.splices = splices;
        step
    }

    pub fn info(&self) -> &ManuscriptInfo {
        self.info.get_or_init(|| {
            self.doc.info_for(
                self.stats.segmented,
                self.stats.linked != 0,
                self.doc.progress((self.stats.unlinked == 0).then(|| {
                    self.summary
                        .get_or_init(|| {
                            self.doc
                                .iter()
                                .enumerate()
                                .filter_map(|(i, u)| self.doc.summary_candidate(&u).then_some(i))
                                .collect()
                        })
                        .as_slice()
                })),
            )
        })
    }

    pub fn delivery_check(&self) -> &DeliveryHints {
        &self.info().delivery
    }

    pub fn overview(&self) -> &Overview {
        self.overview.get_or_init(|| self.doc.overview())
    }

    pub fn plan(&self, split: bool) -> Result<String> {
        encode(self.doc.detailed_plan(split))
    }

    pub fn mark(&mut self, ranges: Option<Vec<Span>>, over: Option<Span>) -> Result<()> {
        let tickets = Arc::new(self.doc.dispatch(ranges, over)?);
        if self.group == Some(self.step) {
            let mut doc = self.doc.clone();
            doc.tickets = tickets;
            self.structural(doc, vec![]);
        } else {
            self.doc.tickets = tickets;
        }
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
        let mut doc = self.doc.materialized();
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
        let mut doc = self.doc.materialized();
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
        encode(self.doc.projection(range, count, listed))
    }

    pub fn land_json(&mut self, request: &str) -> Result<String> {
        self.land_action(serde_json::from_str(request).map_err(|_| INVALID)?)
    }

    fn land_action(&mut self, action: Action) -> Result<String> {
        let Action::Land {
            range,
            sent,
            text,
            human,
            refs,
        } = action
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
        match serde_json::from_str(input).map_err(|_| INVALID)? {
            Action::Undo => encode(self.undo()?),
            Action::Redo => encode(self.redo()?),
            Action::UndoTo { step_id } => encode(self.undo_to(step_id)?),
            Action::RedoTo { step_id } => encode(self.redo_to(step_id)?),
            Action::BeginGroup => encode(self.begin_group()?),
            Action::EndGroup => encode(self.end_group()?),
            Action::StepUnit { side, at, delta } => encode(self.step_unit(side, at, delta)),
            Action::Info => encode(self.info()),
            Action::DeliveryCheck => encode(self.delivery_check()),
            Action::ReviewHashes { from, to } => {
                encode(self.review_hashes(from.unwrap_or(0), to.unwrap_or(usize::MAX))?)
            }
            Action::ReviewKeys {
                ranges: Some(ranges),
            } => encode(self.review_keys_for_ranges(&ranges)),
            Action::ReviewKeys { ranges: None } => encode(self.review_keys()?),
            Action::Overview => encode(self.overview()),
            Action::Asked => encode(self.doc.asked()),
            Action::Memory => encode(self.doc.memory()),
            Action::Layout => encode(self.doc.layout()),
            Action::Translations { ranges } => encode(self.doc.translations(ranges)),
            Action::Preview { range, text } => encode(self.doc.preview(range, &text)),
            Action::Text { side } => encode(self.doc.body(side).to_string()),
            Action::ReviewMap(mapping) => encode(mapping.resolve()?),
            Action::ReviewPositions { edits, ranges } => encode(review::positions(edits, ranges)?),
            Action::Edited { source, target } => {
                let d = &self.doc;
                let [a, b] = target.unwrap_or_else(|| whole(&self.doc.target));
                let ranks = d.partition(Target, |r| r[1] <= a)..d.partition(Target, |r| r[0] < b);
                encode(
                    self.doc
                        .edited(ranks.map(|i| d.at(d.index(Target, i))), source, target),
                )
            }
            Action::Edit { edits, coalesce } => encode(self.edit_batch(edits, coalesce)?),
            Action::Focus { side, at } => encode(self.focus(side, at)),
            Action::Reading { side, at } => encode(self.reading(side, at)),
            Action::UnitStats => encode(self.unit_stats()),
            Action::ReviewSlice {
                from,
                to,
                segment_limit,
                limit,
                merge,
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
                let mut doc = self.doc.materialized();
                doc.approve(ids, direction)?;
                encode(self.structural(doc, vec![]))
            }
            Action::RestoreProtection { entries, version } => {
                let mut doc = self.doc.materialized();
                doc.restore_protection(entries, version);
                encode(self.structural(doc, vec![]))
            }
            Action::ConfirmOrder => {
                let proposed = self.doc.plan(plan::View::Layout).proposed;
                if proposed.is_empty() {
                    return Err(INVALID.into());
                }
                encode(self.align(proposed, "align")?)
            }
            Action::ReplaceTarget { target, units } => {
                let mut doc = self.doc.materialized();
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
                let mut doc = self.doc.materialized();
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
            action @ Action::Land { .. } => self.land_action(action),
            Action::Open { .. } => Err(INVALID.into()),
            Action::Pairing => encode(self.doc.pairing_for()),
            Action::ReviewLinks => encode(self.doc.links_for()),
            Action::Review { limit, merge } => {
                encode(self.doc.review(self.stats.segmented, limit, merge)?)
            }
            Action::TermGroups(terms) => encode(terms.project(&self.doc)?),
            Action::Slots => encode(self.doc.slots()),
            Action::Receipt { start } => encode(self.doc.receipt(start)),
            Action::Receipts => encode(
                self.doc
                    .iter()
                    .filter(|u| u.trust())
                    .filter_map(|u| u.record.receipt.clone())
                    .collect::<Vec<_>>(),
            ),
        }
    }
}
