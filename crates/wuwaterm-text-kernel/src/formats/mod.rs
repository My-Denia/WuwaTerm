//! Stateless, raw-text-driven lossless structured localization format engine
//! (`structured-formats-v1`) shared across Core (PyO3) and Web (WASM).
//!
//! Supported formats:
//! - SubRip subtitles (`.srt`) with per-line mixed EOL preservation, coordinate
//!   suffixes, BOM, bilingual export, fail-closed blank-line guard, and built-in
//!   per-cue timing / CPS / max-line-scalar metrics.
//! - RFC 4180 CSV (`.csv`) and TSV (`.tsv`) with column auto-detection, explicit
//!   column switching, fail-closed partial-target alignment, and verbatim raw
//!   cell / ragged row preservation, plus shared batch RFC 4180 row parsing and
//!   formatting primitives.
//! - Flat and nested key-value JSON (`.json`) with a zero-recursion bounded-depth
//!   (<= 64) lexical scanner, strict decoded-escape hygiene (rejecting NUL, lone
//!   surrogates, and non-`\t`/`\n`/`\r` C0 controls), forbidden-key rejection,
//!   reserved `wuwaterm-*` document detection, and lossless single-pass splicing.

pub(crate) mod delimited;
pub(crate) mod json;
#[cfg(feature = "structure-check")]
pub(crate) mod proofsheet;
pub(crate) mod sha256;
pub(crate) mod slots;
pub(crate) mod srt;
#[cfg(feature = "structure-check")]
pub(crate) mod srt_qa;
mod session;
#[cfg(test)]
mod tests;

pub use session::FormatsDocument;

#[cfg(feature = "structure-check")]
pub use proofsheet::{
    FormatsExportProofsheetRequest, FormatsProofsheetData, MAX_SEGMENT_NOTE_BYTES,
    MAX_SEGMENT_NOTES, PROOFSHEET_SLOT_COLUMNS, PROOFSHEET_SRT_COLUMNS, ProofsheetDelimiter,
    ProofsheetHeaderLocale, ProofsheetQaConfig, formats_export_proofsheet_v1,
    formats_export_proofsheet_v1_json,
};
#[cfg(feature = "structure-check")]
pub use srt_qa::{
    FormatsSrtQaRequest, SUBTITLE_QA_RULES, SrtQaData, SrtQaFinding, SrtQaPreset, SrtQaSeverity,
    SrtQaSummary, SrtQaThresholdOverrides, SrtQaThresholds, formats_srt_qa_v1,
    formats_srt_qa_v1_json,
};

use serde::{Deserialize, Serialize};

use crate::formats::delimited::{
    export_delimited, format_rfc4180_rows, parse_delimited, parse_delimiter_str,
    parse_rfc4180_rows, to_row_dtos, validate_delimited_slots,
};
use crate::formats::json::{export_json, parse_structured_json, validate_json_slots};
use crate::formats::sha256::{sha256_hex, sha256_slots_hex};
use crate::formats::slots::{basename, resolve_export_slots, strip_bom};
use crate::formats::srt::{
    compute_parsed_srt_metrics, export_srt, parse_srt, resolve_srt_target_slots, validate_srt_slots,
};

pub const STRUCTURED_FORMATS_VERSION: &str = "structured-formats-v1";
/// Deterministic SubRip QA pass (`subtitle-qa-v1`), gated on `structure-check`
/// because its markup findings are the shared structure-check tokenizer's.
pub const SUBTITLE_QA_VERSION: &str = "subtitle-qa-v1";
/// Bilingual LQA proofsheet export (`proofsheet-export-v1`).
pub const PROOFSHEET_EXPORT_VERSION: &str = "proofsheet-export-v1";
pub const MAX_STRUCTURED_FILE_BYTES: usize = 1_048_576;
pub const MAX_STRUCTURED_SEGMENTS: usize = 512;
pub const MAX_JSON_DEPTH: usize = 64;
pub const MAX_AUTO_ALIGNMENTS: usize = 64;
pub const MAX_ALIGNMENT_SPAN_SCALARS: usize = 2_000;
pub const DEFAULT_RFC4180_MAX_BYTES: usize = 4 * 1_048_576;
pub const MAX_RFC4180_MAX_BYTES: usize = 8 * 1_048_576;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum FormatKind {
    Srt,
    Csv,
    Tsv,
    Json,
}

impl FormatKind {
    pub fn from_filename(filename: &str) -> Option<Self> {
        let lower = filename.trim().to_ascii_lowercase();
        if lower.ends_with(".srt") {
            Some(Self::Srt)
        } else if lower.ends_with(".csv") {
            Some(Self::Csv)
        } else if lower.ends_with(".tsv") {
            Some(Self::Tsv)
        } else if lower.ends_with(".json") {
            Some(Self::Json)
        } else {
            None
        }
    }

    pub fn default_filename(self) -> &'static str {
        match self {
            Self::Srt => "subtitles.srt",
            Self::Csv => "table.csv",
            Self::Tsv => "table.tsv",
            Self::Json => "strings.json",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum BilingualOrder {
    #[default]
    #[serde(rename = "target-first")]
    TargetFirst,
    #[serde(rename = "source-first")]
    SourceFirst,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ColumnSelection {
    pub source: usize,
    #[serde(default)]
    pub target: Option<usize>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AlignmentSpanDto {
    pub start: usize,
    pub end: usize,
    pub text: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AlignmentItemDto {
    pub source: AlignmentSpanDto,
    #[serde(default)]
    pub target: Option<AlignmentSpanDto>,
}

/// Legacy files have a bounded, ordered alignment list. Live manuscripts
/// instead supply trusted source/target ranges without duplicating text.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(untagged, deny_unknown_fields)]
pub enum SlotMap {
    Legacy(Vec<AlignmentItemDto>),
    Units { units: Vec<[[usize; 2]; 2]> },
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SrtCueMetric {
    pub cue_index: usize,
    pub slot_start: Option<usize>,
    pub slot_count: usize,
    pub translatable: bool,
    pub start_ms: u64,
    pub end_ms: u64,
    pub duration_ms: i64,
    pub invalid_duration: bool,
    pub line_count: usize,
    pub visible_chars: usize,
    pub max_line_chars: usize,
    pub cps: Option<f64>,
}

/// Structured, raw-text-free error payload returned on fail-closed rejection.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct StructuredError {
    pub code: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub line: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub slot_index: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cue_index: Option<usize>,
}

impl StructuredError {
    pub fn new(code: &'static str) -> Self {
        Self {
            code: code.to_string(),
            line: None,
            slot_index: None,
            cue_index: None,
        }
    }

    pub fn with_line(code: &'static str, line: usize) -> Self {
        Self {
            code: code.to_string(),
            line: Some(line),
            slot_index: None,
            cue_index: None,
        }
    }

    pub fn with_slot(code: &'static str, slot_index: usize) -> Self {
        Self {
            code: code.to_string(),
            line: None,
            slot_index: Some(slot_index),
            cue_index: None,
        }
    }

    pub fn with_cue_and_slot(code: &'static str, cue_index: usize, slot_index: usize) -> Self {
        Self {
            code: code.to_string(),
            line: None,
            slot_index: Some(slot_index),
            cue_index: Some(cue_index),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(untagged)]
pub enum FormatsEnvelope<T> {
    Ok { ok: bool, data: T },
    Err { ok: bool, error: StructuredError },
}

fn serialize_envelope<T: Serialize>(res: Result<T, StructuredError>) -> String {
    match res {
        Ok(data) => serde_json::to_string(&FormatsEnvelope::Ok { ok: true, data }).unwrap_or_else(
            |_| r#"{"ok":false,"error":{"code":"structured_invalid_request"}}"#.to_string(),
        ),
        Err(error) => serde_json::to_string(&FormatsEnvelope::<()>::Err { ok: false, error })
            .unwrap_or_else(|_| {
                r#"{"ok":false,"error":{"code":"structured_invalid_request"}}"#.to_string()
            }),
    }
}

fn default_true() -> bool {
    true
}

// ---------------------------------------------------------------------------
// 1. formats_parse_v1
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FormatsParseRequest {
    pub raw: String,
    #[serde(default)]
    pub kind: Option<FormatKind>,
    #[serde(default)]
    pub filename: Option<String>,
    #[serde(default)]
    pub columns: Option<ColumnSelection>,
    #[serde(default = "default_true")]
    pub include_srt_metrics: bool,
}

/// One complete source/target cell pair. Multiple paragraphs in one cell
/// prove just one link. These scalar spans seed a manuscript directly.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct CellPair {
    pub start: usize,
    pub end: usize,
    pub left: usize,
    pub right: usize,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct FormatsParseData {
    pub format_version: String,
    pub kind: FormatKind,
    pub filename: String,
    pub has_bom: bool,
    pub eol: String,
    pub segment_count: usize,
    pub slot_count: usize,
    pub source: String,
    pub target: String,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub cell_pairs: Vec<CellPair>,
    pub alignments: Option<Vec<AlignmentItemDto>>,
    pub raw_sha256: String,
    pub source_slots_sha256: String,
    pub columns: Option<ColumnSelection>,
    pub headers: Option<Vec<String>>,
    pub appended_target_header: Option<String>,
    pub srt_metrics: Option<Vec<SrtCueMetric>>,
}

fn resolve_kind_and_filename(
    kind: Option<FormatKind>,
    filename: Option<&str>,
) -> Result<(FormatKind, String), StructuredError> {
    let resolved_kind = match kind {
        Some(k) => k,
        None => match filename.and_then(FormatKind::from_filename) {
            Some(k) => k,
            None => return Err(StructuredError::new("structured_unsupported_type")),
        },
    };
    let resolved_name = match filename {
        Some(f) if !f.trim().is_empty() => basename(f).to_string(),
        _ => resolved_kind.default_filename().to_string(),
    };
    Ok((resolved_kind, resolved_name))
}

pub fn formats_parse_v1(req: &FormatsParseRequest) -> Result<FormatsParseData, StructuredError> {
    let (kind, filename) = resolve_kind_and_filename(req.kind, req.filename.as_deref())?;
    if matches!(kind, FormatKind::Srt | FormatKind::Json) && req.columns.is_some() {
        return Err(StructuredError::new("structured_invalid_request"));
    }

    let raw_sha256 = sha256_hex(req.raw.as_bytes());

    match kind {
        FormatKind::Srt => {
            let parsed = parse_srt(&req.raw)?;
            let source_slots_sha256 = sha256_slots_hex(&parsed.source_slots);
            let srt_metrics = req
                .include_srt_metrics
                .then(|| compute_parsed_srt_metrics(&parsed));
            Ok(FormatsParseData {
                format_version: STRUCTURED_FORMATS_VERSION.to_string(),
                kind: FormatKind::Srt,
                filename,
                has_bom: parsed.has_bom,
                eol: parsed.eol.to_string(),
                segment_count: parsed.segment_count,
                slot_count: parsed.source_slots.len(),
                source: parsed.source_slots.join("\n\n"),
                target: String::new(),
                cell_pairs: Vec::new(),
                alignments: None,
                raw_sha256,
                source_slots_sha256,
                columns: None,
                headers: None,
                appended_target_header: None,
                srt_metrics,
            })
        }
        FormatKind::Csv | FormatKind::Tsv => {
            let parsed = parse_delimited(&req.raw, kind, req.columns)?;
            let source_slots_sha256 = sha256_slots_hex(&parsed.source_slots);
            Ok(FormatsParseData {
                format_version: STRUCTURED_FORMATS_VERSION.to_string(),
                kind,
                filename,
                has_bom: parsed.has_bom,
                eol: parsed.eol.to_string(),
                segment_count: parsed.entries.len(),
                slot_count: parsed.source_slots.len(),
                cell_pairs: parsed.cell_pairs(),
                source: parsed.initial_source,
                target: parsed.initial_target,
                alignments: parsed.alignments,
                raw_sha256,
                source_slots_sha256,
                columns: Some(parsed.columns),
                headers: Some(parsed.headers),
                appended_target_header: Some(parsed.appended_target_header),
                srt_metrics: None,
            })
        }
        FormatKind::Json => {
            let parsed = parse_structured_json(&req.raw)?;
            let source_slots_sha256 = sha256_slots_hex(&parsed.source_slots);
            Ok(FormatsParseData {
                format_version: STRUCTURED_FORMATS_VERSION.to_string(),
                kind: FormatKind::Json,
                filename,
                has_bom: parsed.has_bom,
                eol: parsed.eol.to_string(),
                segment_count: parsed.entries.len(),
                slot_count: parsed.source_slots.len(),
                source: parsed.source_slots.join("\n\n"),
                target: String::new(),
                cell_pairs: Vec::new(),
                alignments: None,
                raw_sha256,
                source_slots_sha256,
                columns: None,
                headers: None,
                appended_target_header: None,
                srt_metrics: None,
            })
        }
    }
}

pub fn formats_parse_v1_json(input: &str) -> String {
    let req: FormatsParseRequest = match serde_json::from_str(input) {
        Ok(r) => r,
        Err(_) => {
            return serialize_envelope::<FormatsParseData>(Err(StructuredError::new(
                "structured_invalid_request",
            )));
        }
    };
    serialize_envelope(formats_parse_v1(&req))
}

// ---------------------------------------------------------------------------
// 2. formats_export_v1
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FormatsExportRequest {
    pub raw: String,
    #[serde(default)]
    pub kind: Option<FormatKind>,
    #[serde(default)]
    pub filename: Option<String>,
    #[serde(default)]
    pub columns: Option<ColumnSelection>,
    #[serde(default)]
    pub source: Option<String>,
    pub target: String,
    #[serde(default)]
    pub alignments: Option<SlotMap>,
    #[serde(default)]
    pub bilingual: bool,
    #[serde(default)]
    pub bilingual_order: BilingualOrder,
    #[serde(default)]
    pub include_srt_metrics: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct FormatsExportData {
    pub format_version: String,
    pub filename: String,
    pub content: String,
    pub mime_type: String,
    pub exported_count: usize,
    pub total_count: usize,
    pub untranslated_count: usize,
    pub srt_metrics: Option<Vec<SrtCueMetric>>,
}

pub fn formats_export_v1(req: &FormatsExportRequest) -> Result<FormatsExportData, StructuredError> {
    let (kind, filename) = resolve_kind_and_filename(req.kind, req.filename.as_deref())?;
    if matches!(kind, FormatKind::Srt | FormatKind::Json) && req.columns.is_some() {
        return Err(StructuredError::new("structured_invalid_request"));
    }
    let options = req.options();
    match kind {
        FormatKind::Srt => export_parsed_srt(&parse_srt(&req.raw)?, &filename, &options),
        FormatKind::Csv | FormatKind::Tsv => export_parsed_delimited(
            &parse_delimited(&req.raw, kind, req.columns)?,
            &filename,
            &options,
        ),
        FormatKind::Json => export_parsed_json(&parse_structured_json(&req.raw)?, &filename, &options),
    }
}

/// Export options shared by the stateless endpoint and a cached document.
pub(crate) struct ExportOptions<'a> {
    pub target: &'a str,
    pub source: Option<&'a str>,
    pub alignments: Option<&'a SlotMap>,
    pub bilingual: bool,
    pub bilingual_order: BilingualOrder,
    pub include_srt_metrics: bool,
}

impl FormatsExportRequest {
    fn options(&self) -> ExportOptions<'_> {
        ExportOptions {
            target: &self.target,
            source: self.source.as_deref(),
            alignments: self.alignments.as_ref(),
            bilingual: self.bilingual,
            bilingual_order: self.bilingual_order,
            include_srt_metrics: self.include_srt_metrics,
        }
    }
}

pub(crate) fn export_parsed_srt(
    parsed: &srt::ParsedSrt<'_>,
    filename: &str,
    options: &ExportOptions<'_>,
) -> Result<FormatsExportData, StructuredError> {
    let resolved = resolve_srt_target_slots(
        parsed,
        options.target,
        options.source,
        options.alignments,
    )?;
    let out = export_srt(
        parsed,
        filename,
        &resolved,
        options.bilingual,
        options.bilingual_order,
        options.include_srt_metrics,
    )?;
    Ok(FormatsExportData {
        format_version: STRUCTURED_FORMATS_VERSION.to_string(),
        filename: out.filename,
        content: out.content,
        mime_type: out.mime_type.to_string(),
        exported_count: out.exported_count,
        total_count: out.total_count,
        untranslated_count: out.untranslated_count,
        srt_metrics: out.srt_metrics,
    })
}

pub(crate) fn export_parsed_delimited(
    parsed: &delimited::ParsedDelimited<'_>,
    filename: &str,
    options: &ExportOptions<'_>,
) -> Result<FormatsExportData, StructuredError> {
    let resolved = resolve_export_slots(
        &parsed.source_slots,
        parsed.entries.iter().map(|e| e.slot_meta.slot_count),
        options.target,
        options.source,
        options.alignments,
    )?;
    let out = export_delimited(parsed, filename, &resolved)?;
    Ok(FormatsExportData {
        format_version: STRUCTURED_FORMATS_VERSION.to_string(),
        filename: out.filename,
        content: out.content,
        mime_type: out.mime_type.to_string(),
        exported_count: out.exported_count,
        total_count: out.total_count,
        untranslated_count: out.untranslated_count,
        srt_metrics: None,
    })
}

pub(crate) fn export_parsed_json(
    parsed: &json::ParsedJson<'_>,
    filename: &str,
    options: &ExportOptions<'_>,
) -> Result<FormatsExportData, StructuredError> {
    let resolved = resolve_export_slots(
        &parsed.source_slots,
        parsed.entries.iter().map(|e| e.slot_meta.slot_count),
        options.target,
        options.source,
        options.alignments,
    )?;
    let out = export_json(parsed, filename, &resolved)?;
    Ok(FormatsExportData {
        format_version: STRUCTURED_FORMATS_VERSION.to_string(),
        filename: out.filename,
        content: out.content,
        mime_type: out.mime_type.to_string(),
        exported_count: out.exported_count,
        total_count: out.total_count,
        untranslated_count: out.untranslated_count,
        srt_metrics: None,
    })
}

pub fn formats_export_v1_json(input: &str) -> String {
    let req: FormatsExportRequest = match serde_json::from_str(input) {
        Ok(r) => r,
        Err(_) => {
            return serialize_envelope::<FormatsExportData>(Err(StructuredError::new(
                "structured_invalid_request",
            )));
        }
    };
    serialize_envelope(formats_export_v1(&req))
}

// ---------------------------------------------------------------------------
// 3. formats_validate_slots_v1
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FormatsValidateSlotsRequest {
    pub raw: String,
    #[serde(default)]
    pub kind: Option<FormatKind>,
    #[serde(default)]
    pub filename: Option<String>,
    #[serde(default)]
    pub columns: Option<ColumnSelection>,
    #[serde(default)]
    pub source: Option<String>,
    pub target: String,
    #[serde(default)]
    pub alignments: Option<SlotMap>,
    #[serde(default)]
    pub expected_raw_sha256: Option<String>,
    #[serde(default)]
    pub expected_source_slots_sha256: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FormatsValidateSlotsData {
    pub format_version: String,
    pub valid: bool,
    pub slot_count: usize,
    pub segment_count: usize,
    pub translated_count: usize,
    pub untranslated_count: usize,
    pub raw_sha256: String,
    pub source_slots_sha256: String,
}

pub fn formats_validate_slots_v1(
    req: &FormatsValidateSlotsRequest,
) -> Result<FormatsValidateSlotsData, StructuredError> {
    let (kind, _) = resolve_kind_and_filename(req.kind, req.filename.as_deref())?;
    if matches!(kind, FormatKind::Srt | FormatKind::Json) && req.columns.is_some() {
        return Err(StructuredError::new("structured_invalid_request"));
    }

    let raw_sha256 = sha256_hex(req.raw.as_bytes());
    if let Some(expected) = &req.expected_raw_sha256 {
        if expected != &raw_sha256 {
            return Err(StructuredError::new("structured_export_alignment_mismatch"));
        }
    }

    let (slot_count, segment_count, translated_count, untranslated_count, source_slots_sha256) =
        match kind {
            FormatKind::Srt => {
                let parsed = parse_srt(&req.raw)?;
                let slots_sha = sha256_slots_hex(&parsed.source_slots);
                if let Some(expected) = &req.expected_source_slots_sha256 {
                    if expected != &slots_sha {
                        return Err(StructuredError::new("structured_export_alignment_mismatch"));
                    }
                }
                let resolved = resolve_srt_target_slots(
                    &parsed,
                    &req.target,
                    req.source.as_deref(),
                    req.alignments.as_ref(),
                )?;
                let (t, u) = validate_srt_slots(&parsed, &resolved)?;
                (parsed.source_slots.len(), parsed.segment_count, t, u, slots_sha)
            }
            FormatKind::Csv | FormatKind::Tsv => {
                let parsed = parse_delimited(&req.raw, kind, req.columns)?;
                let slots_sha = sha256_slots_hex(&parsed.source_slots);
                if let Some(expected) = &req.expected_source_slots_sha256 {
                    if expected != &slots_sha {
                        return Err(StructuredError::new("structured_export_alignment_mismatch"));
                    }
                }
                let resolved = resolve_export_slots(
                    &parsed.source_slots,
                    parsed.entries.iter().map(|e| e.slot_meta.slot_count),
                    &req.target,
                    req.source.as_deref(),
                    req.alignments.as_ref(),
                )?;
                let (t, u) = validate_delimited_slots(&parsed, &resolved)?;
                (parsed.source_slots.len(), parsed.entries.len(), t, u, slots_sha)
            }
            FormatKind::Json => {
                let parsed = parse_structured_json(&req.raw)?;
                let slots_sha = sha256_slots_hex(&parsed.source_slots);
                if let Some(expected) = &req.expected_source_slots_sha256 {
                    if expected != &slots_sha {
                        return Err(StructuredError::new("structured_export_alignment_mismatch"));
                    }
                }
                let resolved = resolve_export_slots(
                    &parsed.source_slots,
                    parsed.entries.iter().map(|e| e.slot_meta.slot_count),
                    &req.target,
                    req.source.as_deref(),
                    req.alignments.as_ref(),
                )?;
                let (t, u) = validate_json_slots(&parsed, &resolved)?;
                (parsed.source_slots.len(), parsed.entries.len(), t, u, slots_sha)
            }
        };

    Ok(FormatsValidateSlotsData {
        format_version: STRUCTURED_FORMATS_VERSION.to_string(),
        valid: true,
        slot_count,
        segment_count,
        translated_count,
        untranslated_count,
        raw_sha256,
        source_slots_sha256,
    })
}

pub fn formats_validate_slots_v1_json(input: &str) -> String {
    let req: FormatsValidateSlotsRequest = match serde_json::from_str(input) {
        Ok(r) => r,
        Err(_) => {
            return serialize_envelope::<FormatsValidateSlotsData>(Err(StructuredError::new(
                "structured_invalid_request",
            )));
        }
    };
    serialize_envelope(formats_validate_slots_v1(&req))
}

// ---------------------------------------------------------------------------
// 4 & 5. rfc4180_parse_rows_v1 & rfc4180_format_rows_v1
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Rfc4180ParseRowsRequest {
    pub raw: String,
    pub delimiter: String,
    #[serde(default)]
    pub strip_bom: bool,
    #[serde(default)]
    pub max_bytes: Option<usize>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Rfc4180RowDto {
    pub values: Vec<String>,
    pub start_line: usize,
    pub row_eol: String,
    pub is_blank: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Rfc4180ParseRowsData {
    pub format_version: String,
    pub has_bom: bool,
    pub has_trailing_newline: bool,
    pub rows: Vec<Rfc4180RowDto>,
}

pub fn rfc4180_parse_rows_v1(
    req: &Rfc4180ParseRowsRequest,
) -> Result<Rfc4180ParseRowsData, StructuredError> {
    let delimiter = parse_delimiter_str(&req.delimiter)?;
    let max_bytes = req
        .max_bytes
        .unwrap_or(DEFAULT_RFC4180_MAX_BYTES)
        .min(MAX_RFC4180_MAX_BYTES);
    if req.raw.len() > max_bytes {
        return Err(StructuredError::new("structured_too_large"));
    }
    let (has_bom, body) = if req.strip_bom {
        strip_bom(&req.raw)
    } else {
        (false, req.raw.as_str())
    };
    let (rows, has_trailing_newline) = parse_rfc4180_rows(body, delimiter)?;
    Ok(Rfc4180ParseRowsData {
        format_version: STRUCTURED_FORMATS_VERSION.to_string(),
        has_bom,
        has_trailing_newline,
        rows: to_row_dtos(&rows),
    })
}

pub fn rfc4180_parse_rows_v1_json(input: &str) -> String {
    let req: Rfc4180ParseRowsRequest = match serde_json::from_str(input) {
        Ok(r) => r,
        Err(_) => {
            return serialize_envelope::<Rfc4180ParseRowsData>(Err(StructuredError::new(
                "structured_invalid_request",
            )));
        }
    };
    serialize_envelope(rfc4180_parse_rows_v1(&req))
}

fn default_crlf() -> String {
    "\r\n".to_string()
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Rfc4180FormatRowsRequest {
    pub rows: Vec<Vec<String>>,
    pub delimiter: String,
    #[serde(default = "default_crlf")]
    pub eol: String,
    #[serde(default)]
    pub include_bom: bool,
    #[serde(default = "default_true")]
    pub trailing_newline: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Rfc4180FormatRowsData {
    pub format_version: String,
    pub content: String,
}

pub fn rfc4180_format_rows_v1(
    req: &Rfc4180FormatRowsRequest,
) -> Result<Rfc4180FormatRowsData, StructuredError> {
    let delimiter = parse_delimiter_str(&req.delimiter)?;
    if req.eol != "\r\n" && req.eol != "\n" {
        return Err(StructuredError::new("structured_invalid_request"));
    }
    let content = format_rfc4180_rows(
        &req.rows,
        delimiter,
        &req.eol,
        req.include_bom,
        req.trailing_newline,
    );
    Ok(Rfc4180FormatRowsData {
        format_version: STRUCTURED_FORMATS_VERSION.to_string(),
        content,
    })
}

pub fn rfc4180_format_rows_v1_json(input: &str) -> String {
    let req: Rfc4180FormatRowsRequest = match serde_json::from_str(input) {
        Ok(r) => r,
        Err(_) => {
            return serialize_envelope::<Rfc4180FormatRowsData>(Err(StructuredError::new(
                "structured_invalid_request",
            )));
        }
    };
    serialize_envelope(rfc4180_format_rows_v1(&req))
}
