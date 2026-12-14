//! `subtitle-qa-v1`: deterministic SubRip QA over an explicit preset.
//!
//! Like the rest of `structured-formats-v1` the endpoint is stateless and
//! raw-text driven: the caller passes the original SRT text plus the target
//! text (and optionally `source`/`alignments`), and the kernel re-scans the
//! document, resolves the target slots fail-closed and emits ordered,
//! raw-text-free findings. Nothing guesses a language: the CPS, line-width and
//! duration limits come from a named preset, with `custom` and per-field
//! overrides for callers that already know their limits.
//!
//! Untranslated cues are counted, not flagged per cue by default. They never
//! borrow the source text as if it were a translation, so an untranslated cue
//! contributes no CPS or line-width measurement.

use serde::{Deserialize, Serialize};

use crate::formats::slots::{consume_resolved_slots, normalize_newlines};
use crate::formats::srt::{
    ParsedSrt, SrtCue, compute_cue_metric, has_srt_blank_line, parse_srt, resolve_srt_slots,
    srt_boundary_blank_lines, visible_line_scalars, visit_visible_scalars,
};
use crate::formats::{
    AlignmentItemDto, ColumnSelection, FormatKind, SrtCueMetric, StructuredError,
    resolve_kind_and_filename, serialize_envelope,
};
use crate::structure_check::markup::{markup_findings, markup_tokens};
use crate::structure_check::{CAT_CF, structure_category_code};
use crate::text_spans::is_spec_whitespace;

/// Ordered rule identifiers reported by `subtitle-qa-v1`.
pub const SUBTITLE_QA_RULES: &[&str] = &[
    "invalid_duration",
    "timing_overlap",
    "duration_too_short",
    "duration_too_long",
    "cps_exceeded",
    "line_too_long",
    "too_many_lines",
    "blank_line_in_target",
    "empty_target",
    "tag_mismatch",
    "placeholder_mismatch",
    "untranslated_cue",
];

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SrtQaPreset {
    CjkStandard,
    LatinStandard,
    CjkStrict,
    LatinStrict,
    Custom,
}

impl SrtQaPreset {
    /// Preset limits before per-field overrides. `custom` starts with every
    /// limit disabled so nothing is inferred from the text.
    fn base(self) -> SrtQaThresholds {
        match self {
            Self::CjkStandard => SrtQaThresholds {
                max_cps: Some(15.0),
                max_line_chars: Some(20),
                max_lines: Some(2),
                min_duration_ms: Some(833),
                max_duration_ms: Some(7000),
            },
            Self::LatinStandard => SrtQaThresholds {
                max_cps: Some(20.0),
                max_line_chars: Some(42),
                max_lines: Some(2),
                min_duration_ms: Some(833),
                max_duration_ms: Some(7000),
            },
            Self::CjkStrict => SrtQaThresholds {
                max_cps: Some(12.0),
                max_line_chars: Some(16),
                max_lines: Some(2),
                min_duration_ms: Some(1000),
                max_duration_ms: Some(6000),
            },
            Self::LatinStrict => SrtQaThresholds {
                max_cps: Some(17.0),
                max_line_chars: Some(37),
                max_lines: Some(2),
                min_duration_ms: Some(1000),
                max_duration_ms: Some(6000),
            },
            Self::Custom => SrtQaThresholds {
                max_cps: None,
                max_line_chars: None,
                max_lines: None,
                min_duration_ms: None,
                max_duration_ms: None,
            },
        }
    }
}

/// Effective thresholds echoed back with every report. `null` disables exactly
/// that one check, so a client never has to re-derive preset defaults.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct SrtQaThresholds {
    pub max_cps: Option<f64>,
    pub max_line_chars: Option<usize>,
    pub max_lines: Option<usize>,
    pub min_duration_ms: Option<u64>,
    pub max_duration_ms: Option<u64>,
}

/// Deserializes an optional field whose JSON `null` means "disable this limit"
/// (as opposed to an absent field, which keeps the preset value).
fn present<'de, D, T>(deserializer: D) -> Result<Option<Option<T>>, D::Error>
where
    D: serde::Deserializer<'de>,
    T: Deserialize<'de>,
{
    Option::<T>::deserialize(deserializer).map(Some)
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SrtQaThresholdOverrides {
    #[serde(default, deserialize_with = "present")]
    pub max_cps: Option<Option<f64>>,
    #[serde(default, deserialize_with = "present")]
    pub max_line_chars: Option<Option<usize>>,
    #[serde(default, deserialize_with = "present")]
    pub max_lines: Option<Option<usize>>,
    #[serde(default, deserialize_with = "present")]
    pub min_duration_ms: Option<Option<u64>>,
    #[serde(default, deserialize_with = "present")]
    pub max_duration_ms: Option<Option<u64>>,
}

impl SrtQaThresholds {
    fn apply(&mut self, overrides: &SrtQaThresholdOverrides) {
        if let Some(value) = overrides.max_cps {
            self.max_cps = value;
        }
        if let Some(value) = overrides.max_line_chars {
            self.max_line_chars = value;
        }
        if let Some(value) = overrides.max_lines {
            self.max_lines = value;
        }
        if let Some(value) = overrides.min_duration_ms {
            self.min_duration_ms = value;
        }
        if let Some(value) = overrides.max_duration_ms {
            self.max_duration_ms = value;
        }
    }

    fn validate(self) -> Result<Self, StructuredError> {
        let invalid = || StructuredError::new("structured_invalid_request");
        if let Some(max_cps) = self.max_cps {
            if !max_cps.is_finite() || max_cps <= 0.0 {
                return Err(invalid());
            }
        }
        if self.max_line_chars == Some(0) || self.max_lines == Some(0) {
            return Err(invalid());
        }
        if self.min_duration_ms == Some(0) || self.max_duration_ms == Some(0) {
            return Err(invalid());
        }
        if let (Some(min), Some(max)) = (self.min_duration_ms, self.max_duration_ms) {
            if min > max {
                return Err(invalid());
            }
        }
        Ok(self)
    }
}

/// Resolve one preset plus overrides into the effective, validated limits.
pub(crate) fn resolve_thresholds(
    preset: SrtQaPreset,
    overrides: Option<&SrtQaThresholdOverrides>,
) -> Result<SrtQaThresholds, StructuredError> {
    let mut thresholds = preset.base();
    if let Some(overrides) = overrides {
        thresholds.apply(overrides);
    }
    thresholds.validate()
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum SrtQaSeverity {
    Error,
    Warning,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SrtQaFinding {
    pub cue_index: usize,
    pub slot_start: Option<usize>,
    pub start_ms: u64,
    pub end_ms: u64,
    pub code: String,
    pub severity: SrtQaSeverity,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub observed: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub threshold: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub detail: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SrtQaSummary {
    pub cue_count: usize,
    pub translatable_count: usize,
    pub translated_count: usize,
    pub untranslated_count: usize,
    pub error_count: usize,
    pub warning_count: usize,
    pub max_cps: Option<f64>,
    pub max_line_chars: Option<usize>,
    pub max_lines: Option<usize>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SrtQaData {
    pub qa_version: String,
    pub preset: SrtQaPreset,
    pub thresholds: SrtQaThresholds,
    pub summary: SrtQaSummary,
    pub cue_metrics: Vec<SrtCueMetric>,
    pub findings: Vec<SrtQaFinding>,
}

/// Selection half of a QA request: everything that is not the document itself.
pub(crate) struct SrtQaOptions<'a> {
    pub target: &'a str,
    pub source: Option<&'a str>,
    pub alignments: Option<&'a [AlignmentItemDto]>,
    pub preset: SrtQaPreset,
    pub thresholds: Option<&'a SrtQaThresholdOverrides>,
    pub report_untranslated: bool,
}

/// Hard ordering of the findings: by cue, then errors before warnings, then by
/// rule order. Sibling findings of the same rule (several markup tokens in one
/// cue) keep the scanner's own order because the sort is stable.
fn severity_rank(severity: SrtQaSeverity) -> u8 {
    match severity {
        SrtQaSeverity::Error => 0,
        SrtQaSeverity::Warning => 1,
    }
}

fn rule_rank(code: &str) -> u8 {
    match code {
        "invalid_duration" => 1,
        "timing_overlap" => 2,
        "duration_too_short" => 3,
        "duration_too_long" => 4,
        "cps_exceeded" => 5,
        "line_too_long" => 6,
        "too_many_lines" => 7,
        "blank_line_in_target" => 8,
        "empty_target" => 9,
        "tag_mismatch" | "placeholder_mismatch" => 10,
        "untranslated_cue" => 11,
        _ => u8::MAX,
    }
}

fn finding(
    cue_index: usize,
    cue: &SrtCue<'_>,
    code: &'static str,
    severity: SrtQaSeverity,
    observed: Option<f64>,
    threshold: Option<f64>,
    detail: Option<String>,
) -> SrtQaFinding {
    SrtQaFinding {
        cue_index,
        slot_start: cue.slot_start,
        start_ms: cue.start_ms,
        end_ms: cue.end_ms,
        code: code.to_string(),
        severity,
        observed,
        threshold,
        detail,
    }
}

/// HTML/game tags and ASS override tags (`{\i1}`) are structure; every other
/// markup token (`{0}`, `{PlayerName}`, `%d`, `__WUWA_*__`) is a placeholder.
fn is_tag_like(token_text: &str) -> bool {
    token_text.starts_with('<') || token_text.starts_with("{\\")
}

/// Count visible scalars of a source cue body, ignoring recognized SRT/ASS tags.
fn visible_scalars(text: &str) -> usize {
    let (normalized, _) = normalize_newlines(text);
    normalized.split('\n').map(visible_line_scalars).sum()
}

/// `true` when the text shows at least one scalar once SRT/ASS tags, Unicode
/// whitespace and invisible `Cf` characters are removed.
fn has_visible_target_content(text: &str) -> bool {
    let (normalized, _) = normalize_newlines(text);
    for line in normalized.split('\n') {
        let stopped = !visit_visible_scalars(line, |ch| {
            is_spec_whitespace(ch) || structure_category_code(ch) == CAT_CF
        });
        if stopped {
            return true;
        }
    }
    false
}

/// One cue's resolved target text plus its target-side metrics: the single
/// computation both the QA report and the proofsheet read.
pub(crate) struct SrtCueAnalysis {
    pub translated: Option<String>,
    pub metric: SrtCueMetric,
}

/// Resolve every cue's target slots once and compute the target-side metrics in
/// the same pass. A cue without a target keeps `cps = null` rather than
/// reporting a meaningless `0.0` for text nobody wrote.
pub(crate) fn analyze_srt_cues(
    parsed: &ParsedSrt<'_>,
    resolved_slots: &[Option<String>],
) -> Result<Vec<SrtCueAnalysis>, StructuredError> {
    let mut analyses = Vec::with_capacity(parsed.cues.len());
    let mut cursor = 0usize;
    for (cue_index, cue) in parsed.cues.iter().enumerate() {
        let mut translated: Option<String> = None;
        if cue.translatable {
            let meta = cue
                .slot_meta
                .as_ref()
                .ok_or_else(|| StructuredError::new("structured_export_alignment_mismatch"))?;
            translated = consume_resolved_slots(resolved_slots, cursor, meta)?;
            cursor += meta.slot_count;
        }
        let slot_count = cue.slot_meta.as_ref().map_or(0, |meta| meta.slot_count);
        let mut metric = compute_cue_metric(
            cue_index,
            cue.slot_start,
            slot_count,
            cue.translatable,
            cue.start_ms,
            cue.end_ms,
            translated.as_deref().unwrap_or(""),
        );
        if translated.is_none() {
            metric.cps = None;
        }
        analyses.push(SrtCueAnalysis { translated, metric });
    }
    Ok(analyses)
}

/// Evaluate the rules over the analyzed cues and return them in report order.
/// Pure: every measurement it needs was computed once by `analyze_srt_cues`.
pub(crate) fn collect_srt_qa_findings(
    parsed: &ParsedSrt<'_>,
    analyses: &[SrtCueAnalysis],
    thresholds: &SrtQaThresholds,
    target_text: &str,
    has_explicit_alignments: bool,
    report_untranslated: bool,
) -> Vec<SrtQaFinding> {
    let mut findings: Vec<SrtQaFinding> = Vec::new();
    let mut previous: Option<(usize, u64)> = None;

    for (cue_index, cue) in parsed.cues.iter().enumerate() {
        let Some(analysis) = analyses.get(cue_index) else {
            continue;
        };
        let translated = analysis.translated.as_deref();
        let metric = &analysis.metric;

        if metric.invalid_duration {
            findings.push(finding(
                cue_index,
                cue,
                "invalid_duration",
                SrtQaSeverity::Error,
                Some(metric.duration_ms as f64),
                None,
                None,
            ));
        }
        if let Some((previous_index, previous_end)) = previous {
            if cue.start_ms < previous_end {
                findings.push(finding(
                    cue_index,
                    cue,
                    "timing_overlap",
                    SrtQaSeverity::Error,
                    Some((previous_end - cue.start_ms) as f64),
                    Some(0.0),
                    Some(format!("prev_cue:{previous_index}")),
                ));
            }
        }
        previous = Some((cue_index, cue.end_ms));

        let Some(target_text) = translated else {
            continue;
        };
        if !metric.invalid_duration {
            if let Some(min_duration_ms) = thresholds.min_duration_ms {
                if metric.visible_chars > 0 && (metric.duration_ms as u64) < min_duration_ms {
                    findings.push(finding(
                        cue_index,
                        cue,
                        "duration_too_short",
                        SrtQaSeverity::Warning,
                        Some(metric.duration_ms as f64),
                        Some(min_duration_ms as f64),
                        None,
                    ));
                }
            }
            if let Some(max_cps) = thresholds.max_cps {
                if let Some(cps) = metric.cps {
                    if cps > max_cps {
                        findings.push(finding(
                            cue_index,
                            cue,
                            "cps_exceeded",
                            SrtQaSeverity::Warning,
                            Some(cps),
                            Some(max_cps),
                            None,
                        ));
                    }
                }
            }
        }
        if let Some(max_duration_ms) = thresholds.max_duration_ms {
            if !metric.invalid_duration
                && metric.visible_chars > 0
                && (metric.duration_ms as u64) > max_duration_ms
            {
                findings.push(finding(
                    cue_index,
                    cue,
                    "duration_too_long",
                    SrtQaSeverity::Warning,
                    Some(metric.duration_ms as f64),
                    Some(max_duration_ms as f64),
                    None,
                ));
            }
        }
        if let Some(max_line_chars) = thresholds.max_line_chars {
            if metric.max_line_chars > max_line_chars {
                findings.push(finding(
                    cue_index,
                    cue,
                    "line_too_long",
                    SrtQaSeverity::Warning,
                    Some(metric.max_line_chars as f64),
                    Some(max_line_chars as f64),
                    None,
                ));
            }
        }
        if let Some(max_lines) = thresholds.max_lines {
            if metric.line_count > max_lines {
                findings.push(finding(
                    cue_index,
                    cue,
                    "too_many_lines",
                    SrtQaSeverity::Warning,
                    Some(metric.line_count as f64),
                    Some(max_lines as f64),
                    None,
                ));
            }
        }
        // Every offending cue is reported; a blank line never stops the pass.
        if has_srt_blank_line(target_text) {
            findings.push(finding(
                cue_index,
                cue,
                "blank_line_in_target",
                SrtQaSeverity::Error,
                None,
                None,
                None,
            ));
        }
        if !target_text.is_empty()
            && !has_visible_target_content(target_text)
            && visible_scalars(&cue.original_text) > 0
        {
            findings.push(finding(
                cue_index,
                cue,
                "empty_target",
                SrtQaSeverity::Error,
                None,
                None,
                None,
            ));
        }
        let source_tokens = markup_tokens(&cue.original_text);
        let target_tokens = markup_tokens(target_text);
        for markup in markup_findings(&source_tokens, &target_tokens) {
            let (prefix, span) = match markup.rule_id {
                "tag_unbalanced" => ("unbalanced", markup.target_span.as_ref()),
                "placeholder_unexpected" => ("unexpected", markup.target_span.as_ref()),
                _ => ("missing", markup.source_span.as_ref()),
            };
            let Some(span) = span else {
                continue;
            };
            let code = if is_tag_like(&span.text) {
                "tag_mismatch"
            } else {
                "placeholder_mismatch"
            };
            findings.push(finding(
                cue_index,
                cue,
                code,
                SrtQaSeverity::Error,
                None,
                None,
                Some(format!("{prefix}:{}", span.text)),
            ));
        }
    }

    // Without explicit alignments a blank line at either end of the whole target
    // is a file-level violation: report both ends instead of failing the pass
    // (the export endpoints still reject the same input).
    if !has_explicit_alignments {
        let (leading_cue, trailing_cue) = srt_boundary_blank_lines(parsed, target_text);
        for cue_index in [leading_cue, trailing_cue].into_iter().flatten() {
            if findings
                .iter()
                .any(|item| item.cue_index == cue_index && item.code == "blank_line_in_target")
            {
                continue;
            }
            if let Some(cue) = parsed.cues.get(cue_index) {
                findings.push(finding(
                    cue_index,
                    cue,
                    "blank_line_in_target",
                    SrtQaSeverity::Error,
                    None,
                    None,
                    None,
                ));
            }
        }
    }

    // A partly translated file reports what is still missing; a file with no
    // translations at all reports the summary counts instead of one warning per
    // cue.
    if report_untranslated {
        let translated_count = analyses
            .iter()
            .filter(|analysis| analysis.translated.is_some())
            .count();
        if translated_count > 0 {
            for (cue_index, analysis) in analyses.iter().enumerate() {
                if analysis.translated.is_some() {
                    continue;
                }
                let Some(cue) = parsed.cues.get(cue_index) else {
                    continue;
                };
                if !cue.translatable {
                    continue;
                }
                findings.push(finding(
                    cue_index,
                    cue,
                    "untranslated_cue",
                    SrtQaSeverity::Warning,
                    None,
                    None,
                    None,
                ));
            }
        }
    }

    findings.sort_by_key(|item| {
        (
            item.cue_index,
            severity_rank(item.severity),
            rule_rank(&item.code),
        )
    });
    findings
}

pub(crate) fn run_selected_srt_qa(
    parsed: &ParsedSrt<'_>,
    options: &SrtQaOptions<'_>,
) -> Result<SrtQaData, StructuredError> {
    let thresholds = resolve_thresholds(options.preset, options.thresholds)?;
    let resolved_slots =
        resolve_srt_slots(parsed, options.target, options.source, options.alignments)?;
    let analyses = analyze_srt_cues(parsed, &resolved_slots)?;
    let findings = collect_srt_qa_findings(
        parsed,
        &analyses,
        &thresholds,
        options.target,
        options.alignments.is_some(),
        options.report_untranslated,
    );

    let translatable_count = parsed.cues.iter().filter(|cue| cue.translatable).count();
    let translated_count = analyses
        .iter()
        .filter(|analysis| analysis.translated.is_some())
        .count();
    let untranslated_count = translatable_count - translated_count;
    let summary = SrtQaSummary {
        cue_count: parsed.cues.len(),
        translatable_count,
        translated_count,
        untranslated_count,
        error_count: findings
            .iter()
            .filter(|item| item.severity == SrtQaSeverity::Error)
            .count(),
        warning_count: findings
            .iter()
            .filter(|item| item.severity == SrtQaSeverity::Warning)
            .count(),
        max_cps: thresholds.max_cps,
        max_line_chars: thresholds.max_line_chars,
        max_lines: thresholds.max_lines,
    };

    Ok(SrtQaData {
        qa_version: crate::formats::SUBTITLE_QA_VERSION.to_string(),
        preset: options.preset,
        thresholds,
        summary,
        cue_metrics: analyses
            .into_iter()
            .map(|analysis| analysis.metric)
            .collect(),
        findings,
    })
}

/// Resolve the SubRip-only precondition of the QA endpoint.
pub(crate) fn require_srt_document(
    kind: Option<FormatKind>,
    filename: Option<&str>,
    columns: Option<&ColumnSelection>,
) -> Result<(), StructuredError> {
    let (resolved, _) = resolve_kind_and_filename(kind, filename)?;
    if resolved != FormatKind::Srt {
        return Err(StructuredError::new("structured_unsupported_type"));
    }
    if columns.is_some() {
        return Err(StructuredError::new("structured_invalid_request"));
    }
    Ok(())
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FormatsSrtQaRequest {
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
    pub alignments: Option<Vec<AlignmentItemDto>>,
    pub preset: SrtQaPreset,
    #[serde(default)]
    pub thresholds: Option<SrtQaThresholdOverrides>,
    #[serde(default)]
    pub report_untranslated: bool,
}

pub fn formats_srt_qa_v1(req: &FormatsSrtQaRequest) -> Result<SrtQaData, StructuredError> {
    require_srt_document(req.kind, req.filename.as_deref(), req.columns.as_ref())?;
    let parsed = parse_srt(&req.raw)?;
    run_selected_srt_qa(
        &parsed,
        &SrtQaOptions {
            target: &req.target,
            source: req.source.as_deref(),
            alignments: req.alignments.as_deref(),
            preset: req.preset,
            thresholds: req.thresholds.as_ref(),
            report_untranslated: req.report_untranslated,
        },
    )
}

pub fn formats_srt_qa_v1_json(input: &str) -> String {
    let req: FormatsSrtQaRequest = match serde_json::from_str(input) {
        Ok(req) => req,
        Err(_) => {
            return serialize_envelope::<SrtQaData>(Err(StructuredError::new(
                "structured_invalid_request",
            )));
        }
    };
    serialize_envelope(formats_srt_qa_v1(&req))
}

/// Cached-document QA request: the `formats_srt_qa_v1` fields that do not
/// describe the document itself.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct SrtQaSessionRequest {
    target: String,
    #[serde(default)]
    source: Option<String>,
    #[serde(default)]
    alignments: Option<Vec<AlignmentItemDto>>,
    preset: SrtQaPreset,
    #[serde(default)]
    thresholds: Option<SrtQaThresholdOverrides>,
    #[serde(default)]
    report_untranslated: bool,
}

impl SrtQaSessionRequest {
    pub(crate) fn parse(input: &str) -> Option<Self> {
        serde_json::from_str(input).ok()
    }

    pub(crate) fn options(&self) -> SrtQaOptions<'_> {
        SrtQaOptions {
            target: &self.target,
            source: self.source.as_deref(),
            alignments: self.alignments.as_deref(),
            preset: self.preset,
            thresholds: self.thresholds.as_ref(),
            report_untranslated: self.report_untranslated,
        }
    }
}
