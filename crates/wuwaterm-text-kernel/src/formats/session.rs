//! Reusable structured-format document: one lossless parse kept alive across
//! repeated exports, and re-columned without re-sending the raw text.
//!
//! The stateless endpoints stay the contract of record; this type only avoids
//! re-transferring the document and re-running the format scanner per call.

use super::delimited::{ParsedDelimited, parse_delimited};
use super::json::{ParsedJson, parse_structured_json};
use super::srt::{ParsedSrt, compute_parsed_srt_metrics, parse_srt};
use super::*;
use crate::formats::sha256::{sha256_hex, sha256_slots_hex};

enum ParsedFormat {
    Srt(ParsedSrt<'static>),
    Delimited(ParsedDelimited<'static>),
    Json(ParsedJson<'static>),
}

impl ParsedFormat {
    fn parse(
        raw: &str,
        kind: FormatKind,
        columns: Option<ColumnSelection>,
    ) -> Result<Self, StructuredError> {
        Ok(match kind {
            FormatKind::Srt => Self::Srt(parse_srt(raw)?.into_owned()),
            FormatKind::Csv | FormatKind::Tsv => {
                Self::Delimited(parse_delimited(raw, kind, columns)?.into_owned())
            }
            FormatKind::Json => Self::Json(parse_structured_json(raw)?.into_owned()),
        })
    }

    fn has_bom(&self) -> bool {
        match self {
            Self::Srt(parsed) => parsed.has_bom,
            Self::Delimited(parsed) => parsed.has_bom,
            Self::Json(parsed) => parsed.has_bom,
        }
    }

    fn eol(&self) -> &'static str {
        match self {
            Self::Srt(parsed) => parsed.eol,
            Self::Delimited(parsed) => parsed.eol,
            Self::Json(parsed) => parsed.eol,
        }
    }

    fn segment_count(&self) -> usize {
        match self {
            Self::Srt(parsed) => parsed.segment_count,
            Self::Delimited(parsed) => parsed.entries.len(),
            Self::Json(parsed) => parsed.entries.len(),
        }
    }

    fn source_slots(&self) -> &[String] {
        match self {
            Self::Srt(parsed) => &parsed.source_slots,
            Self::Delimited(parsed) => &parsed.source_slots,
            Self::Json(parsed) => &parsed.source_slots,
        }
    }
}

/// A parsed structured document that outlives the request buffer.
pub struct FormatsDocument {
    raw: String,
    kind: FormatKind,
    filename: String,
    include_srt_metrics: bool,
    parsed: ParsedFormat,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ReconfigureRequest {
    columns: ColumnSelection,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SessionExportRequest {
    target: String,
    #[serde(default)]
    source: Option<String>,
    #[serde(default)]
    alignments: Option<Vec<AlignmentItemDto>>,
    #[serde(default)]
    bilingual: bool,
    #[serde(default)]
    bilingual_order: BilingualOrder,
    #[serde(default)]
    include_srt_metrics: bool,
}

impl FormatsDocument {
    /// Parse a `formats_parse_v1` request once and keep the document.
    pub fn open(input: &str) -> Result<Self, StructuredError> {
        let req: FormatsParseRequest = serde_json::from_str(input)
            .map_err(|_| StructuredError::new("structured_invalid_request"))?;
        let (kind, filename) = resolve_kind_and_filename(req.kind, req.filename.as_deref())?;
        if matches!(kind, FormatKind::Srt | FormatKind::Json) && req.columns.is_some() {
            return Err(StructuredError::new("structured_invalid_request"));
        }
        let parsed = ParsedFormat::parse(&req.raw, kind, req.columns)?;
        Ok(Self {
            raw: req.raw,
            kind,
            filename,
            include_srt_metrics: req.include_srt_metrics,
            parsed,
        })
    }

    /// The same payload `formats_parse_v1_json` returns for the cached document.
    pub fn parse_data(&self) -> FormatsParseData {
        let source_slots = self.parsed.source_slots();
        let mut data = FormatsParseData {
            format_version: STRUCTURED_FORMATS_VERSION.to_string(),
            kind: self.kind,
            filename: self.filename.clone(),
            has_bom: self.parsed.has_bom(),
            eol: self.parsed.eol().to_string(),
            segment_count: self.parsed.segment_count(),
            slot_count: source_slots.len(),
            source: String::new(),
            target: String::new(),
            cell_pairs: Vec::new(),
            alignments: None,
            raw_sha256: sha256_hex(self.raw.as_bytes()),
            source_slots_sha256: sha256_slots_hex(source_slots),
            columns: None,
            headers: None,
            appended_target_header: None,
            srt_metrics: None,
        };
        match &self.parsed {
            ParsedFormat::Srt(parsed) => {
                data.source = parsed.source_slots.join("\n\n");
                data.srt_metrics = self
                    .include_srt_metrics
                    .then(|| compute_parsed_srt_metrics(parsed));
            }
            ParsedFormat::Delimited(parsed) => {
                data.source = parsed.initial_source.clone();
                data.target = parsed.initial_target.clone();
                data.cell_pairs = parsed.cell_pairs();
                data.alignments = parsed.alignments.clone();
                data.columns = Some(parsed.columns);
                data.headers = Some(parsed.headers.clone());
                data.appended_target_header = Some(parsed.appended_target_header.clone());
            }
            ParsedFormat::Json(parsed) => {
                data.source = parsed.source_slots.join("\n\n");
            }
        }
        data
    }

    pub fn parse_envelope(&self) -> String {
        serialize_envelope(Ok(self.parse_data()))
    }

    /// Export the cached document. Accepts the `formats_export_v1` fields that
    /// do not describe the document itself: `target`, `source`, `alignments`,
    /// `bilingual`, `bilingual_order` and `include_srt_metrics`.
    pub fn export_json(&self, input: &str) -> String {
        let req: SessionExportRequest = match serde_json::from_str(input) {
            Ok(req) => req,
            Err(_) => {
                return serialize_envelope::<FormatsExportData>(Err(StructuredError::new(
                    "structured_invalid_request",
                )));
            }
        };
        serialize_envelope(self.export(&req))
    }

    fn export(&self, req: &SessionExportRequest) -> Result<FormatsExportData, StructuredError> {
        let options = ExportOptions {
            target: &req.target,
            source: req.source.as_deref(),
            alignments: req.alignments.as_deref(),
            bilingual: req.bilingual,
            bilingual_order: req.bilingual_order,
            include_srt_metrics: req.include_srt_metrics,
        };
        match &self.parsed {
            ParsedFormat::Srt(parsed) => export_parsed_srt(parsed, &self.filename, &options),
            ParsedFormat::Delimited(parsed) => {
                export_parsed_delimited(parsed, &self.filename, &options)
            }
            ParsedFormat::Json(parsed) => export_parsed_json(parsed, &self.filename, &options),
        }
    }

    /// Run `subtitle-qa-v1` against the cached document. Accepts the
    /// `formats_srt_qa_v1` fields that do not describe the document itself:
    /// `target`, `source`, `alignments`, `preset`, `thresholds` and
    /// `report_untranslated`. Non-SRT documents fail closed.
    #[cfg(feature = "structure-check")]
    pub fn srt_qa_json(&self, input: &str) -> String {
        let req = match super::srt_qa::SrtQaSessionRequest::parse(input) {
            Some(req) => req,
            None => {
                return serialize_envelope::<super::srt_qa::SrtQaData>(Err(StructuredError::new(
                    "structured_invalid_request",
                )));
            }
        };
        match &self.parsed {
            ParsedFormat::Srt(parsed) => {
                serialize_envelope(super::srt_qa::run_selected_srt_qa(parsed, &req.options()))
            }
            _ => serialize_envelope::<super::srt_qa::SrtQaData>(Err(StructuredError::new(
                "structured_unsupported_type",
            ))),
        }
    }

    /// Build the `proofsheet-export-v1` sheet for the cached document. Accepts
    /// the `formats_export_proofsheet_v1` fields that do not describe the
    /// document itself.
    #[cfg(feature = "structure-check")]
    pub fn proofsheet_json(&self, input: &str) -> String {
        let req = match super::proofsheet::ProofsheetSessionRequest::parse(input) {
            Some(req) => req,
            None => {
                return serialize_envelope::<FormatsProofsheetData>(Err(StructuredError::new(
                    "structured_invalid_request",
                )));
            }
        };
        let result = req.options().and_then(|options| match &self.parsed {
            ParsedFormat::Srt(parsed) => {
                super::proofsheet::export_srt_sheet(parsed, &self.filename, &options)
            }
            ParsedFormat::Delimited(parsed) => {
                let slot_counts: Vec<usize> = parsed
                    .entries
                    .iter()
                    .map(|entry| entry.slot_meta.slot_count)
                    .collect();
                super::proofsheet::export_slot_sheet(
                    &parsed.source_slots,
                    &slot_counts,
                    &self.filename,
                    &options,
                )
            }
            ParsedFormat::Json(parsed) => {
                let slot_counts: Vec<usize> = parsed
                    .entries
                    .iter()
                    .map(|entry| entry.slot_meta.slot_count)
                    .collect();
                super::proofsheet::export_slot_sheet(
                    &parsed.source_slots,
                    &slot_counts,
                    &self.filename,
                    &options,
                )
            }
        });
        serialize_envelope(result)
    }

    /// Re-scan a CSV/TSV document with different source/target columns. The raw
    /// text stays in the handle; only the column selection crosses the boundary.
    pub fn reconfigure_json(&mut self, input: &str) -> String {
        let req: ReconfigureRequest = match serde_json::from_str(input) {
            Ok(req) => req,
            Err(_) => {
                return serialize_envelope::<FormatsParseData>(Err(StructuredError::new(
                    "structured_invalid_request",
                )));
            }
        };
        serialize_envelope(self.reconfigure(req.columns))
    }

    fn reconfigure(
        &mut self,
        columns: ColumnSelection,
    ) -> Result<FormatsParseData, StructuredError> {
        if !matches!(self.kind, FormatKind::Csv | FormatKind::Tsv) {
            return Err(StructuredError::new("structured_invalid_request"));
        }
        let owned = parse_delimited(&self.raw, self.kind, Some(columns))?.into_owned();
        self.parsed = ParsedFormat::Delimited(owned);
        Ok(self.parse_data())
    }
}
