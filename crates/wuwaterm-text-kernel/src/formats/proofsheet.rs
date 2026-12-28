//! `proofsheet-export-v1`: build the bilingual LQA proofsheet that a reviewer
//! works through, straight from the lossless structured-format parse.
//!
//! SubRip documents produce the fixed 12-column cue sheet (timing, target-side
//! metrics, QA flags and reviewer notes); CSV/TSV/JSON documents produce the
//! fixed 5-column slot sheet. Both are emitted through the shared RFC 4180
//! formatter, so quoting, BOM and EOL behave exactly like `formats_export_v1`.
//!
//! Free-text cells are formula-neutralized by default: a spreadsheet treats a
//! leading `=`, `+`, `-`, `@`, TAB or CR as a formula, so those cells get a
//! leading apostrophe unless the caller turns the guard off.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

use crate::formats::delimited::{format_rfc4180_rows, parse_delimited};
use crate::formats::json::parse_structured_json;
use crate::formats::slots::{
    assert_translatable_text, make_output_filename, resolve_export_slots, take_resolved_slots,
};
use crate::formats::srt::{ParsedSrt, parse_srt, resolve_srt_target_slots};
use crate::formats::srt_qa::{
    SrtCueAnalysis, SrtQaPreset, SrtQaThresholdOverrides, analyze_srt_cues,
    collect_srt_qa_findings, resolve_thresholds,
};
use crate::formats::{
    SlotMap, ColumnSelection, FormatKind, StructuredError, resolve_kind_and_filename,
    serialize_envelope,
};

/// Columns of the SubRip cue sheet.
pub const PROOFSHEET_SRT_COLUMNS: usize = 12;
/// Columns of the CSV/TSV/JSON slot sheet.
pub const PROOFSHEET_SLOT_COLUMNS: usize = 5;
/// Reviewer note keys per document (same ceiling as the slot count).
pub const MAX_SEGMENT_NOTES: usize = 512;
/// UTF-8 bytes per reviewer note.
pub const MAX_SEGMENT_NOTE_BYTES: usize = 1024;

const SRT_HEADERS_EN: [&str; PROOFSHEET_SRT_COLUMNS] = [
    "index",
    "start",
    "end",
    "duration_s",
    "source",
    "target",
    "status",
    "cps",
    "max_line_chars",
    "line_count",
    "qa_flags",
    "lqa_notes",
];
const SRT_HEADERS_ZH: [&str; PROOFSHEET_SRT_COLUMNS] = [
    "序号",
    "开始",
    "结束",
    "时长(秒)",
    "原文",
    "译文",
    "状态",
    "CPS",
    "最长行字符数",
    "行数",
    "QA 标记",
    "校对备注",
];
const SLOT_HEADERS_EN: [&str; PROOFSHEET_SLOT_COLUMNS] =
    ["index", "source", "target", "status", "lqa_notes"];
const SLOT_HEADERS_ZH: [&str; PROOFSHEET_SLOT_COLUMNS] =
    ["序号", "原文", "译文", "状态", "校对备注"];

const STATUS_TRANSLATED: &str = "translated";
const STATUS_UNTRANSLATED: &str = "untranslated";
const STATUS_NON_TRANSLATABLE: &str = "non_translatable";

const SRT_FREE_TEXT_COLUMNS: [usize; 4] = [4, 5, 10, 11];
const SLOT_FREE_TEXT_COLUMNS: [usize; 3] = [1, 2, 4];

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
pub enum ProofsheetDelimiter {
    #[default]
    #[serde(rename = ",")]
    Comma,
    #[serde(rename = "\t")]
    Tab,
}

impl ProofsheetDelimiter {
    fn byte(self) -> u8 {
        match self {
            Self::Comma => b',',
            Self::Tab => b'\t',
        }
    }

    fn extension(self) -> &'static str {
        match self {
            Self::Comma => ".csv",
            Self::Tab => ".tsv",
        }
    }

    fn mime_type(self) -> &'static str {
        match self {
            Self::Comma => "text/csv;charset=utf-8",
            Self::Tab => "text/tab-separated-values;charset=utf-8",
        }
    }

    fn default_bom(self) -> bool {
        matches!(self, Self::Comma)
    }

    fn value(self) -> &'static str {
        match self {
            Self::Comma => ",",
            Self::Tab => "\t",
        }
    }
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum ProofsheetHeaderLocale {
    #[default]
    En,
    Zh,
}

/// Inline QA pass that fills the `qa_flags` column of an SRT sheet.
#[derive(Debug, Clone, Copy, PartialEq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ProofsheetQaConfig {
    pub preset: SrtQaPreset,
    #[serde(default)]
    pub thresholds: Option<SrtQaThresholdOverrides>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FormatsExportProofsheetRequest {
    pub raw: String,
    #[serde(default)]
    pub kind: Option<FormatKind>,
    #[serde(default)]
    pub filename: Option<String>,
    #[serde(default)]
    pub columns: Option<ColumnSelection>,
    pub target: String,
    #[serde(default)]
    pub source: Option<String>,
    #[serde(default)]
    pub alignments: Option<SlotMap>,
    #[serde(default)]
    pub segment_notes: Option<BTreeMap<usize, String>>,
    #[serde(default)]
    pub delimiter: Option<ProofsheetDelimiter>,
    #[serde(default)]
    pub include_bom: Option<bool>,
    #[serde(default)]
    pub eol: Option<String>,
    #[serde(default)]
    pub header_locale: Option<ProofsheetHeaderLocale>,
    #[serde(default = "default_true")]
    pub neutralize_formulas: bool,
    #[serde(default)]
    pub qa_config: Option<ProofsheetQaConfig>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct FormatsProofsheetData {
    pub proofsheet_version: String,
    pub filename: String,
    pub content: String,
    pub mime_type: String,
    pub delimiter: String,
    pub header_locale: ProofsheetHeaderLocale,
    pub include_bom: bool,
    pub eol: String,
    pub column_count: usize,
    pub row_count: usize,
    pub translated_count: usize,
    pub untranslated_count: usize,
    pub non_translatable_count: usize,
}

/// Resolved sheet settings plus the target-side selection they apply to.
pub(crate) struct ProofsheetOptions<'a> {
    pub target: &'a str,
    pub source: Option<&'a str>,
    pub alignments: Option<&'a SlotMap>,
    pub segment_notes: Option<&'a BTreeMap<usize, String>>,
    pub delimiter: ProofsheetDelimiter,
    pub include_bom: bool,
    pub eol: &'a str,
    pub header_locale: ProofsheetHeaderLocale,
    pub neutralize_formulas: bool,
    pub qa_config: Option<&'a ProofsheetQaConfig>,
}

fn resolve_sheet_settings<'a>(
    delimiter: Option<ProofsheetDelimiter>,
    include_bom: Option<bool>,
    eol: Option<&'a str>,
    header_locale: Option<ProofsheetHeaderLocale>,
) -> Result<(ProofsheetDelimiter, bool, &'a str, ProofsheetHeaderLocale), StructuredError> {
    let delimiter = delimiter.unwrap_or_default();
    let eol = eol.unwrap_or("\r\n");
    if eol != "\r\n" && eol != "\n" {
        return Err(StructuredError::new("structured_invalid_request"));
    }
    Ok((
        delimiter,
        include_bom.unwrap_or(delimiter.default_bom()),
        eol,
        header_locale.unwrap_or_default(),
    ))
}

fn default_true() -> bool {
    true
}

fn validate_notes(
    notes: Option<&BTreeMap<usize, String>>,
    slot_count: usize,
) -> Result<(), StructuredError> {
    let Some(notes) = notes else {
        return Ok(());
    };
    // A document carries at most `MAX_STRUCTURED_SEGMENTS` (512) slots, so the
    // key-range check below already bounds the map; the explicit count keeps the
    // note ceiling documented and independent of the slot ceiling.
    if notes.len() > MAX_SEGMENT_NOTES {
        return Err(StructuredError::new("structured_invalid_request"));
    }
    for (slot_index, note) in notes {
        if *slot_index >= slot_count || note.len() > MAX_SEGMENT_NOTE_BYTES {
            return Err(StructuredError::new("structured_invalid_request"));
        }
        if assert_translatable_text(note).is_err() {
            // Notes travel in a text sheet: reject NUL/C0 (TAB, CR and LF pass)
            // as an invalid request rather than as binary source content.
            return Err(StructuredError::new("structured_invalid_request"));
        }
    }
    Ok(())
}

fn format_timecode(total_ms: u64) -> String {
    let millis = total_ms % 1000;
    let total_seconds = total_ms / 1000;
    let seconds = total_seconds % 60;
    let total_minutes = total_seconds / 60;
    let minutes = total_minutes % 60;
    let hours = total_minutes / 60;
    format!("{hours:02}:{minutes:02}:{seconds:02},{millis:03}")
}

/// Prefix a free-text cell with `'` when a spreadsheet would read it as a
/// formula. Only a leading ASCII space run is skipped before the decision.
fn neutralize_cell(cell: &str) -> String {
    let first = cell.chars().next();
    let after_spaces = cell.trim_start_matches(' ');
    let dangerous = matches!(after_spaces.chars().next(), Some('=' | '+' | '-' | '@'))
        || matches!(first, Some('\t' | '\r'));
    if dangerous {
        format!("'{cell}")
    } else {
        cell.to_string()
    }
}

fn neutralize_columns(rows: &mut [Vec<String>], columns: &[usize]) {
    for row in rows.iter_mut().skip(1) {
        for &column in columns {
            if let Some(cell) = row.get_mut(column) {
                *cell = neutralize_cell(cell);
            }
        }
    }
}

fn header_row(locale: ProofsheetHeaderLocale, srt: bool) -> Vec<String> {
    match (srt, locale) {
        (true, ProofsheetHeaderLocale::En) => {
            SRT_HEADERS_EN.iter().map(|h| h.to_string()).collect()
        }
        (true, ProofsheetHeaderLocale::Zh) => {
            SRT_HEADERS_ZH.iter().map(|h| h.to_string()).collect()
        }
        (false, ProofsheetHeaderLocale::En) => {
            SLOT_HEADERS_EN.iter().map(|h| h.to_string()).collect()
        }
        (false, ProofsheetHeaderLocale::Zh) => {
            SLOT_HEADERS_ZH.iter().map(|h| h.to_string()).collect()
        }
    }
}

fn finish_sheet(
    mut rows: Vec<Vec<String>>,
    filename: &str,
    options: &ProofsheetOptions<'_>,
    srt: bool,
    counts: (usize, usize, usize),
) -> FormatsProofsheetData {
    if options.neutralize_formulas {
        let columns: &[usize] = if srt {
            &SRT_FREE_TEXT_COLUMNS
        } else {
            &SLOT_FREE_TEXT_COLUMNS
        };
        neutralize_columns(&mut rows, columns);
    }
    let content = format_rfc4180_rows(
        &rows,
        options.delimiter.byte(),
        options.eol,
        options.include_bom,
        true,
    );
    FormatsProofsheetData {
        proofsheet_version: crate::formats::PROOFSHEET_EXPORT_VERSION.to_string(),
        filename: make_output_filename(filename, options.delimiter.extension(), "-proofsheet"),
        content,
        mime_type: options.delimiter.mime_type().to_string(),
        delimiter: options.delimiter.value().to_string(),
        header_locale: options.header_locale,
        include_bom: options.include_bom,
        eol: options.eol.to_string(),
        column_count: if srt {
            PROOFSHEET_SRT_COLUMNS
        } else {
            PROOFSHEET_SLOT_COLUMNS
        },
        row_count: rows.len().saturating_sub(1),
        translated_count: counts.0,
        untranslated_count: counts.1,
        non_translatable_count: counts.2,
    }
}

/// QA codes per cue from the one analysis pass, in finding order, `,`-joined
/// without spaces.
fn qa_flags_by_cue(
    parsed: &ParsedSrt<'_>,
    analyses: &[SrtCueAnalysis],
    options: &ProofsheetOptions<'_>,
    config: &ProofsheetQaConfig,
) -> Result<Vec<String>, StructuredError> {
    let thresholds = resolve_thresholds(config.preset, config.thresholds.as_ref())?;
    let findings = collect_srt_qa_findings(
        parsed,
        analyses,
        &thresholds,
        options.target,
        options.alignments.is_some(),
        false,
    );
    let mut flags: Vec<Vec<&str>> = vec![Vec::new(); parsed.cues.len()];
    for finding in &findings {
        let Some(codes) = flags.get_mut(finding.cue_index) else {
            continue;
        };
        if !codes.contains(&finding.code.as_str()) {
            codes.push(finding.code.as_str());
        }
    }
    Ok(flags.into_iter().map(|codes| codes.join(",")).collect())
}

pub(crate) fn export_srt_sheet(
    parsed: &ParsedSrt<'_>,
    filename: &str,
    options: &ProofsheetOptions<'_>,
) -> Result<FormatsProofsheetData, StructuredError> {
    validate_notes(options.segment_notes, parsed.source_slots.len())?;
    let resolved =
        resolve_srt_target_slots(parsed, options.target, options.source, options.alignments)?;
    // One slot resolution and one metric pass feed both the rows and the inline
    // QA flags.
    let analyses = analyze_srt_cues(parsed, &resolved)?;
    let flags = match options.qa_config {
        Some(config) => Some(qa_flags_by_cue(parsed, &analyses, options, config)?),
        None => None,
    };

    let mut rows = Vec::with_capacity(parsed.cues.len() + 1);
    rows.push(header_row(options.header_locale, true));
    let mut translated_count = 0usize;
    let mut untranslated_count = 0usize;
    let mut non_translatable_count = 0usize;

    for (cue_index, cue) in parsed.cues.iter().enumerate() {
        let analysis = &analyses[cue_index];
        let metric = &analysis.metric;
        let status = if !cue.translatable {
            non_translatable_count += 1;
            STATUS_NON_TRANSLATABLE
        } else if analysis.translated.is_some() {
            translated_count += 1;
            STATUS_TRANSLATED
        } else {
            untranslated_count += 1;
            STATUS_UNTRANSLATED
        };
        // An invalid duration has no meaningful CPS or line measurement; the
        // signed `duration_s` stays visible so the reviewer can see the timing.
        let target_metrics = analysis.translated.is_some() && !metric.invalid_duration;
        let note = options
            .segment_notes
            .and_then(|notes| cue.slot_start.and_then(|start| notes.get(&start)))
            .map(String::as_str)
            .unwrap_or("");
        let qa_flags = flags
            .as_ref()
            .and_then(|per_cue| per_cue.get(cue_index))
            .map(String::as_str)
            .unwrap_or("");
        let cps = if target_metrics {
            metric
                .cps
                .map(|cps| format!("{cps:.3}"))
                .unwrap_or_default()
        } else {
            String::new()
        };
        let (max_line_chars, line_count) = if target_metrics {
            (
                metric.max_line_chars.to_string(),
                metric.line_count.to_string(),
            )
        } else {
            (String::new(), String::new())
        };
        rows.push(vec![
            cue_index.to_string(),
            format_timecode(cue.start_ms),
            format_timecode(cue.end_ms),
            format!("{:.3}", metric.duration_ms as f64 / 1000.0),
            cue.original_text.clone(),
            analysis.translated.clone().unwrap_or_default(),
            status.to_string(),
            cps,
            max_line_chars,
            line_count,
            qa_flags.to_string(),
            note.to_string(),
        ]);
    }

    Ok(finish_sheet(
        rows,
        filename,
        options,
        true,
        (translated_count, untranslated_count, non_translatable_count),
    ))
}

pub(crate) fn export_slot_sheet(
    source_slots: &[String],
    entry_slot_counts: &[usize],
    filename: &str,
    options: &ProofsheetOptions<'_>,
) -> Result<FormatsProofsheetData, StructuredError> {
    if options.qa_config.is_some() {
        // The slot sheet has no `qa_flags` column; silently dropping a requested
        // QA pass would hide the mismatch.
        return Err(StructuredError::new("structured_invalid_request"));
    }
    validate_notes(options.segment_notes, source_slots.len())?;
    let resolved = resolve_export_slots(
        source_slots,
        // A row in the proofsheet asserts an individual correspondence.
        source_slots.iter().map(|_| 1),
        options.target,
        options.source,
        options.alignments,
    )?;

    let mut rows = Vec::with_capacity(source_slots.len() + 1);
    rows.push(header_row(options.header_locale, false));
    let mut cursor = 0usize;
    let mut translated_count = 0usize;
    let mut untranslated_count = 0usize;

    for &slot_count in entry_slot_counts {
        let taken = take_resolved_slots(&resolved, cursor, slot_count)?;
        for offset in 0..slot_count {
            let slot_index = cursor + offset;
            let (target, status) = match &taken {
                Some(texts) => {
                    translated_count += 1;
                    (texts[offset].to_string(), STATUS_TRANSLATED)
                }
                None => {
                    untranslated_count += 1;
                    (String::new(), STATUS_UNTRANSLATED)
                }
            };
            let note = options
                .segment_notes
                .and_then(|notes| notes.get(&slot_index))
                .map(String::as_str)
                .unwrap_or("");
            rows.push(vec![
                slot_index.to_string(),
                source_slots.get(slot_index).cloned().unwrap_or_default(),
                target,
                status.to_string(),
                note.to_string(),
            ]);
        }
        cursor += slot_count;
    }

    Ok(finish_sheet(
        rows,
        filename,
        options,
        false,
        (translated_count, untranslated_count, 0),
    ))
}

pub fn formats_export_proofsheet_v1(
    req: &FormatsExportProofsheetRequest,
) -> Result<FormatsProofsheetData, StructuredError> {
    let (kind, filename) = resolve_kind_and_filename(req.kind, req.filename.as_deref())?;
    if matches!(kind, FormatKind::Srt | FormatKind::Json) && req.columns.is_some() {
        return Err(StructuredError::new("structured_invalid_request"));
    }
    let (delimiter, include_bom, eol, header_locale) = resolve_sheet_settings(
        req.delimiter,
        req.include_bom,
        req.eol.as_deref(),
        req.header_locale,
    )?;
    let options = ProofsheetOptions {
        target: &req.target,
        source: req.source.as_deref(),
        alignments: req.alignments.as_ref(),
        segment_notes: req.segment_notes.as_ref(),
        delimiter,
        include_bom,
        eol,
        header_locale,
        neutralize_formulas: req.neutralize_formulas,
        qa_config: req.qa_config.as_ref(),
    };
    match kind {
        FormatKind::Srt => {
            let parsed = parse_srt(&req.raw)?;
            export_srt_sheet(&parsed, &filename, &options)
        }
        FormatKind::Csv | FormatKind::Tsv => {
            let parsed = parse_delimited(&req.raw, kind, req.columns)?;
            let slot_counts: Vec<usize> = parsed
                .entries
                .iter()
                .map(|entry| entry.slot_meta.slot_count)
                .collect();
            export_slot_sheet(&parsed.source_slots, &slot_counts, &filename, &options)
        }
        FormatKind::Json => {
            let parsed = parse_structured_json(&req.raw)?;
            let slot_counts: Vec<usize> = parsed
                .entries
                .iter()
                .map(|entry| entry.slot_meta.slot_count)
                .collect();
            export_slot_sheet(&parsed.source_slots, &slot_counts, &filename, &options)
        }
    }
}

pub fn formats_export_proofsheet_v1_json(input: &str) -> String {
    let req: FormatsExportProofsheetRequest = match serde_json::from_str(input) {
        Ok(req) => req,
        Err(_) => {
            return serialize_envelope::<FormatsProofsheetData>(Err(StructuredError::new(
                "structured_invalid_request",
            )));
        }
    };
    serialize_envelope(formats_export_proofsheet_v1(&req))
}

/// Cached-document proofsheet request: the `formats_export_proofsheet_v1`
/// fields that do not describe the document itself.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ProofsheetSessionRequest {
    target: String,
    #[serde(default)]
    source: Option<String>,
    #[serde(default)]
    alignments: Option<SlotMap>,
    #[serde(default)]
    segment_notes: Option<BTreeMap<usize, String>>,
    #[serde(default)]
    delimiter: Option<ProofsheetDelimiter>,
    #[serde(default)]
    include_bom: Option<bool>,
    #[serde(default)]
    eol: Option<String>,
    #[serde(default)]
    header_locale: Option<ProofsheetHeaderLocale>,
    #[serde(default = "default_true")]
    neutralize_formulas: bool,
    #[serde(default)]
    qa_config: Option<ProofsheetQaConfig>,
}

impl ProofsheetSessionRequest {
    pub(crate) fn parse(input: &str) -> Option<Self> {
        serde_json::from_str(input).ok()
    }

    pub(crate) fn options(&self) -> Result<ProofsheetOptions<'_>, StructuredError> {
        let (delimiter, include_bom, eol, header_locale) = resolve_sheet_settings(
            self.delimiter,
            self.include_bom,
            self.eol.as_deref(),
            self.header_locale,
        )?;
        Ok(ProofsheetOptions {
            target: &self.target,
            source: self.source.as_deref(),
            alignments: self.alignments.as_ref(),
            segment_notes: self.segment_notes.as_ref(),
            delimiter,
            include_bom,
            eol,
            header_locale,
            neutralize_formulas: self.neutralize_formulas,
            qa_config: self.qa_config.as_ref(),
        })
    }
}
