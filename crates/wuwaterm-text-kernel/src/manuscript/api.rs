//! Shared session requests and summaries for WASM and PyO3.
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
    Undo,
    Redo,
    UndoTo {
        step_id: u64,
    },
    RedoTo {
        step_id: u64,
    },
    BeginGroup,
    EndGroup,
    MarkStep,
    StepUnit {
        side: Side,
        at: usize,
        delta: isize,
    },
    ReviewHashes {
        from: Option<usize>,
        to: Option<usize>,
    },
    Info,
    DeliveryCheck,
    Edit {
        #[serde(default)]
        coalesce: bool,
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
    Receipt {
        start: usize,
    },
    Reuse {
        matches: Vec<(Span, Option<Span>, String)>,
    },
    ReviewKeys {
        ranges: Option<Vec<[Span; 2]>>,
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

#[derive(Debug, Clone, Serialize)]
pub struct DeliveryItem {
    pub index: usize,
    pub id: Arc<str>,
    #[serde(serialize_with = "span_list")]
    pub source: Option<Span>,
    #[serde(serialize_with = "span_list")]
    pub target: Option<Span>,
    #[serde(skip_serializing_if = "Option::is_none", serialize_with = "span_list")]
    pub focus: Option<Span>,
}

#[derive(Debug, Clone, Default, Serialize)]
pub struct DeliveryHints {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub unchanged: Option<DeliveryItem>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub repeated: Option<DeliveryItem>,
}

#[derive(Debug, Clone, Serialize)]
pub struct ManuscriptInfo {
    pub id: Arc<str>,
    pub count: usize,
    pub inferred: bool,
    pub segmented: bool,
    pub linked: bool,
    pub pending: bool,
    pub resumable: bool,
    #[serde(flatten)]
    pub delivery: DeliveryHints,
}

impl Document {
    pub(super) fn info_for(
        &self,
        segmented: bool,
        linked: bool,
        (pending, resumable, check): (bool, bool, Option<plan::DeliveryCheck>),
    ) -> ManuscriptInfo {
        let mut delivery = DeliveryHints::default();
        if let Some(plan::DeliveryCheck { index, repeat }) = check {
            let unit = self.at(index);
            let item = DeliveryItem {
                index,
                id: unit.record.id.clone(),
                source: core(&self.source, unit.s),
                target: unit.t.and_then(|t| core(&self.target, t)),
                focus: repeat,
            };
            if repeat.is_some() {
                delivery.repeated = Some(item);
            } else {
                delivery.unchanged = Some(item);
            }
        }
        ManuscriptInfo {
            id: self.id.clone(),
            count: self.units.len(),
            inferred: self.inferred,
            segmented,
            linked,
            pending,
            resumable,
            delivery,
        }
    }

    pub(super) fn open(action: Action) -> Result<Self> {
        let Action::Open {
            key,
            source,
            target,
            state,
            units,
            alignments,
            confirmed,
        } = action
        else {
            return Err(INVALID.into());
        };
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
        Ok(doc)
    }
}
