use super::*;
use api::Action;

fn encode(value: impl Serialize) -> Result<String> {
    serde_json::to_string(&value).map_err(|e| e.to_string())
}

impl ManuscriptSession {
    fn structural(&mut self, doc: Document, splices: Vec<Splice>) -> Step {
        let delta = edit::structural_delta(
            Units::Indexed(self),
            Units::Flat(&doc.units),
            &HashSet::new(),
        );
        let patch = self.install(doc, splices.clone());
        let mut step = self.commit(vec![patch], delta, None, false);
        step.splices = splices;
        step
    }

    pub fn info(&self) -> &ManuscriptInfo {
        self.info.get_or_init(|| {
            let items = Units::Indexed(self);
            self.doc.info_for(
                items,
                self.stats.segmented,
                self.stats.linked != 0,
                self.doc.progress(items),
            )
        })
    }

    pub fn delivery_check(&self) -> &DeliveryHints {
        &self.info().delivery
    }

    pub fn overview(&self) -> &Overview {
        self.overview
            .get_or_init(|| self.doc.overview(Units::Indexed(self)))
    }

    pub fn plan(&self, split: bool) -> Result<String> {
        encode(self.doc.detailed_plan(Units::Indexed(self), split))
    }

    pub fn mark(&mut self, ranges: Option<Vec<Span>>, over: Option<Span>) -> Result<()> {
        self.doc.tickets = Arc::new(self.doc.dispatch(Units::Indexed(self), ranges, over)?);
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
        encode(
            self.doc
                .projection(Units::Indexed(self), range, count, listed),
        )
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
            #[serde(default, deserialize_with = "present")]
            ranges: bool,
        }
        fn present<'de, D: serde::Deserializer<'de>>(d: D) -> std::result::Result<bool, D::Error> {
            serde::de::IgnoredAny::deserialize(d).map(|_| true)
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
            "review_keys" if !req.ranges => return encode(self.review_keys()?),
            "info" => return encode(self.info()),
            "delivery_check" => return encode(self.delivery_check()),
            "land" => return self.land_json(input),
            _ => {}
        }
        let action: Action = serde_json::from_str(input).map_err(|_| INVALID)?;
        let items = Units::Indexed(self);
        match action {
            Action::ReviewKeys { ranges } => encode(self.review_keys_for_ranges(&ranges)),
            Action::Overview => encode(self.overview()),
            Action::Asked => encode(self.doc.asked(items)),
            Action::Memory => encode(self.doc.memory(items)),
            Action::Layout => encode(self.doc.layout_for(items)),
            Action::Translations { ranges } => encode(self.doc.translations(items, ranges)),
            Action::Preview { range, text } => encode(self.doc.preview(items, range, &text)),
            Action::Text { side } => encode(self.doc.body(side).to_string()),
            Action::ReviewMap(mapping) => encode(mapping.resolve()?),
            Action::ReviewPositions { edits, ranges } => encode(review::positions(edits, ranges)?),
            Action::Edited { source, target } => {
                let idx = &self.target_index;
                let [a, b] = target.unwrap_or_else(|| whole(&self.doc.target));
                let ranks = idx.partition_point(|r| r[1] <= a)..idx.partition_point(|r| r[0] < b);
                encode(self.doc.edited(
                    ranks.map(|i| std::borrow::Cow::Owned(self.unit(idx.slot(i)))),
                    source,
                    target,
                ))
            }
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
                let proposed = self.doc.plan_for(items, plan::View::Layout).proposed;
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
            Action::Pairing => encode(self.doc.pairing_for(items)),
            Action::ReviewLinks => encode(self.doc.links_for(items)),
            Action::Review { limit, merge } => {
                encode(self.doc.review(items, self.stats.segmented, limit, merge)?)
            }
            Action::TermGroups(terms) => encode(terms.project(&self.doc, items)?),
            Action::Slots => encode(self.doc.slots(items)),
            Action::Legacy => encode(self.doc.legacy_rows(items)),
            Action::Receipt { start } => encode(self.doc.receipt(items, start)),
            Action::Receipts => encode(
                items
                    .iter()
                    .filter(|u| u.trust())
                    .filter_map(|u| u.record.receipt.clone())
                    .collect::<Vec<_>>(),
            ),
        }
    }
}
