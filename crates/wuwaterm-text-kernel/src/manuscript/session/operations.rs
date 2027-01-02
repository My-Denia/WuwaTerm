use super::*;
use api::Action;

fn encode(value: impl Serialize) -> Result<String> {
    serde_json::to_string(&value).map_err(|e| e.to_string())
}

impl ManuscriptSession {
    fn structural(&mut self, mut doc: Document, splices: Vec<Splice>) -> Step {
        let utf16_splices = if splices.is_empty() {
            vec![]
        } else {
            compute_utf16_splices([self.doc.source.clone(), self.doc.target.clone()], &splices)
        };
        doc.insertion = None;
        let delta = edit::structural_delta(&self.doc.units, &doc.units, &HashSet::new());
        let entry = UndoEntry::Snapshot(Box::new(doc), OnceLock::new());
        let mut step = self.commit(entry, splices.clone(), delta, false, false);
        step.splices = splices;
        step.utf16_splices = utf16_splices;
        step
    }

    pub fn info(&self) -> &ManuscriptInfo {
        self.info.get_or_init(|| {
            let d = &self.doc;
            // All pending rows form one vacancy. The plan can only compare
            // existing target ink or insert into an empty target.
            let progress = if self.stats.total > 0 && self.stats.pending == self.stats.total {
                (true, self.stats.target_non_ws_chars == 0, None)
            } else {
                let summary = self.summary.get_or_init(|| d.build_summary());
                d.progress_from_summary(summary, self.stats.doubt != 0)
            };
            d.info_for(self.stats.segmented, self.stats.linked != 0, progress)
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
        if self.group.as_ref().is_some_and(|g| g.0 == self.step) {
            let mut doc = self.doc.clone();
            doc.tickets = tickets;
            self.structural(doc, vec![]);
        } else {
            self.doc.tickets = tickets;
        }
        if let Some(last) = self.journal.back_mut() {
            last.typing = false;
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
        self.align(vec![(source, Some(target)).into()], "order")
    }
    pub fn merge_units(&mut self, source: Span, target: Span) -> Result<Step> {
        self.align(vec![(source, Some(target)).into()], "align")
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
        let action = serde_json::from_str(request).map_err(|_| INVALID)?;
        if !matches!(action, Action::Land { .. }) {
            return Err(INVALID.into());
        }
        self.request(action)
    }

    /// JSON boundary for WASM and infrequent nested Python requests.
    /// Save returns raw state JSON, never a JSON-encoded string.
    pub fn request_json(&mut self, input: &str) -> Result<String> {
        self.request(serde_json::from_str(input).map_err(|_| INVALID)?)
    }

    fn request(&mut self, action: Action) -> Result<String> {
        match action {
            Action::Undo => encode(self.undo()?),
            Action::Redo => encode(self.redo()?),
            Action::UndoTo { step_id } => encode(self.undo_to(step_id)?),
            Action::RedoTo { step_id } => encode(self.redo_to(step_id)?),
            Action::BeginGroup => encode(self.begin_group()?),
            Action::EndGroup => encode(self.end_group()?),
            Action::MarkStep => encode(self.mark_step()),
            Action::StepUnit { side, at, delta } => encode(self.step_unit(side, at, delta)),
            Action::Info => encode(self.info()),
            Action::DeliveryCheck => encode(self.delivery_check()),
            Action::StateDigest => encode(self.state_digest()),
            Action::StateRev => encode(self.state_rev()),
            Action::MarkSaved => {
                self.mark_saved();
                encode(())
            }
            Action::ClearSaved => {
                self.clear_saved();
                encode(())
            }
            Action::IsDirty => encode(self.is_dirty()),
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
            Action::Edited { source, target } => encode(self.doc.edited(source, target)),
            Action::Edit {
                edits,
                coalesce,
                coord,
            } => encode(match coord {
                api::Coord::Scalar => self.edit_batch(edits, coalesce)?,
                api::Coord::Utf16 => self.edit_batch_utf16(edits, coalesce)?,
            }),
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
            Action::Land {
                range,
                sent,
                text,
                human,
                refs,
            } => encode(
                self.deliver(range, &sent, &text, human, refs)?
                    .map(|(step, landing)| json!({"step":step,"landing":landing})),
            ),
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
                    .units
                    .iter()
                    .filter_map(Unit::receipt)
                    .collect::<Vec<_>>(),
            ),
        }
    }
}
