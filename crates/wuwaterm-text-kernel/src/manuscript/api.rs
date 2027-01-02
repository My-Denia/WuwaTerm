//! Shared session requests and summaries for WASM and PyO3.
//! Only opening a document sends both texts, and only saving writes state.
use super::*;
use crate::formats::{ColumnSelection, FormatKind, delimited, json, sha256, srt};

/// Only the normalized source slots survive opening. The raw file and its
/// digests belong to the outer workfile, never to manuscript history.
pub(super) struct VerifiedSlots(Vec<String>);

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct FormatEnvelope {
    kind: FormatKind,
    raw: String,
    columns: Value,
    raw_sha256: String,
    slot_count: usize,
    source_slots_sha256: String,
}

impl VerifiedSlots {
    fn verify(value: Value) -> Option<Self> {
        value.as_object()?;
        let FormatEnvelope {
            kind,
            raw,
            columns,
            raw_sha256,
            slot_count,
            source_slots_sha256,
        } = serde_json::from_value(value).ok()?;
        let slots = match kind {
            FormatKind::Csv | FormatKind::Tsv => {
                // A stored selection is explicit, including a null target.
                columns.get("target")?;
                let cols: ColumnSelection = serde_json::from_value(columns).ok()?;
                delimited::parse_delimited(&raw, kind, Some(cols))
                    .ok()?
                    .source_slots
            }
            FormatKind::Srt if columns.is_null() => srt::parse_srt(&raw).ok()?.source_slots,
            FormatKind::Json if columns.is_null() => {
                json::parse_structured_json(&raw).ok()?.source_slots
            }
            _ => return None,
        };
        (slots.len() == slot_count
            && sha256::sha256_hex(raw.as_bytes()) == raw_sha256
            && sha256::sha256_slots_hex(&slots) == source_slots_sha256)
            .then_some(Self(slots))
    }

    // Called only for a separated insertion on a materialized document.
    // The format parsers join slot cores with a blank line. Matching the
    // text alone would also accept a unit merged across two file slots.
    pub(super) fn matches(&self, source: &Rope, units: &[Unit]) -> bool {
        if units.len() != self.0.len() {
            return false;
        }
        let mut end = 0;
        for (unit, slot) in units.iter().zip(&self.0) {
            let [a, b] = unit.s;
            let separator = if end == 0 { "" } else { "\n\n" };
            if source.slice(end..a) != separator || source.slice(a..b) != slot.as_str() {
                return false;
            }
            end = b;
        }
        end == source.len_chars()
    }
}

fn default_true() -> bool {
    true
}

#[derive(Clone, Copy, Default, Deserialize, PartialEq, Eq, Debug)]
#[serde(rename_all = "lowercase")]
pub(super) enum Coord {
    #[default]
    Scalar,
    Utf16,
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
        format_envelope: Option<Value>,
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
    StateDigest,
    StateRev,
    MarkSaved,
    ClearSaved,
    IsDirty,
    Edit {
        #[serde(default)]
        coalesce: bool,
        #[serde(default)]
        coord: Coord,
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
            format_envelope,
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
        // A damaged or absent skeleton must never cost the author either
        // text or any independently established links.
        doc.structured_slots = format_envelope
            .and_then(VerifiedSlots::verify)
            .map(Arc::new);
        Ok(doc)
    }
}
