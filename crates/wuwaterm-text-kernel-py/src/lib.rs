//! PyO3 native extension exposing `wuwaterm-text-kernel` to Python as `_wuwaterm_text_kernel`.

use std::collections::HashSet;
use std::sync::Arc;

use pyo3::exceptions::{PyIndexError, PyValueError};
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedStr;
use pyo3::types::{PyBool, PyByteArray, PyBytes, PyDict, PyInt, PyMapping, PySequence, PyString, PyTuple};
use wuwaterm_text_kernel::aho_corasick::{
    AhoCorasick, RawMatch, TermPattern, select_longest_non_overlapping as core_select,
};
use wuwaterm_text_kernel::consistency_lqa::LqaSession;
use wuwaterm_text_kernel::formats::{
    MAX_AUTO_ALIGNMENTS, MAX_JSON_DEPTH, MAX_SEGMENT_NOTE_BYTES, MAX_SEGMENT_NOTES,
    MAX_STRUCTURED_FILE_BYTES, MAX_STRUCTURED_SEGMENTS, PROOFSHEET_SLOT_COLUMNS,
    PROOFSHEET_SRT_COLUMNS, SUBTITLE_QA_RULES, formats_export_proofsheet_v1_json,
    formats_export_v1_json, formats_parse_v1_json, formats_srt_qa_v1_json,
    formats_validate_slots_v1_json, rfc4180_format_rows_v1_json, rfc4180_parse_rows_v1_json,
};
use wuwaterm_text_kernel::{
    KERNEL_CAPABILITIES, KERNEL_VERSION, PROOFSHEET_EXPORT_VERSION, STRUCTURED_FORMATS_VERSION,
    SUBTITLE_QA_VERSION,
};
use wuwaterm_text_kernel::gating::{
    GatePattern, GateResources, GatedMatcher, Gates, KIND_EXACT, KIND_NFKC, KIND_PLURAL, Lexicon,
    REVIEW_KIND_EXACT, REVIEW_KIND_NFKC, REVIEW_KIND_PLURAL, ReviewMatcher, ReviewPattern,
    SelectedSpan,
};
use wuwaterm_text_kernel::manuscript::{Cell, Document, ReviewLink};
use wuwaterm_text_kernel::segmentation::{
    AlignmentItem, AlignmentSpan, GAP_SEGMENTATION_VERSION, HARD_CUT_WINDOW, SEGMENT_LIMIT,
    SEGMENTATION_VERSION, STATUS_NEEDS_MANUAL_SPLIT, STATUS_READY, STATUS_UNPAIRED_TARGET,
    STATUS_UNTRANSLATED, SegmentPair, pair_segments as core_pair,
    pair_segments_with_gaps as core_pair_with_gaps, segment_text as core_segment,
};
use wuwaterm_text_kernel::structure_check::{
    STRUCTURE_CHECK_VERSION, STRUCTURE_NFKC_UNICODE_VERSION, STRUCTURE_UNICODE_VERSION,
    SegmentStructureReport, StructureFinding, StructureSpan,
    check_segment_structure as core_check_segment_structure,
    check_segments_batch as core_check_segments_batch,
    paired_tag_integrity as core_paired_tag_integrity,
    attribute_signature as core_attribute_signature,
};
use wuwaterm_text_kernel::text_spans::{
    build_scalar_to_utf16_map, build_utf16_to_scalar_map, is_py_isdigit as core_is_py_isdigit,
    is_py_isspace as core_is_py_isspace, is_spec_whitespace as core_is_spec_whitespace,
    paragraph_ranges as core_paragraph_ranges, py_digit_ranges as core_py_digit_ranges,
    review_sentence_ranges_v2 as core_review_sentence_ranges_v2, scalar_to_utf8 as core_s2u8,
    scalar_to_utf16 as core_s2u16, segment_core as core_segment_core,
    sentence_ranges as core_sentence_ranges, sentence_ranges_v2 as core_sentence_ranges_v2,
    set_py_digit_overrides as core_set_py_digit_overrides, utf8_to_scalar as core_u82s,
    utf16_to_scalar as core_u162s,
};

type SegmentTuple = (usize, usize, usize, usize, bool);
type RegionTuple = (usize, usize, usize, usize);
type SegmentPairTuple = (usize, &'static str, bool, RegionTuple, RegionTuple);
type StructureSpanTuple = (usize, usize, String);
type StructureFindingTuple = (
    &'static str,
    Option<StructureSpanTuple>,
    Option<StructureSpanTuple>,
);
type StructureLayoutTuple = (usize, usize, usize, usize);
type StructureReportTuple = (Vec<StructureFindingTuple>, StructureLayoutTuple);

const DEFAULT_SEGMENT_LIMIT_ISIZE: isize = SEGMENT_LIMIT as isize;

fn extract_single_char(ch: &str) -> PyResult<char> {
    let mut chars = ch.chars();
    match (chars.next(), chars.next()) {
        (Some(c), None) => Ok(c),
        _ => Err(PyValueError::new_err("expected a single Unicode scalar")),
    }
}

fn mapping_keys_match(mapping: &Bound<'_, PyMapping>, expected: &[&str]) -> PyResult<bool> {
    let keys = mapping.keys()?;
    if keys.len() != expected.len() {
        return Ok(false);
    }
    for key in keys.iter() {
        let Ok(s) = key.extract::<String>() else {
            return Ok(false);
        };
        if !expected.contains(&s.as_str()) {
            return Ok(false);
        }
    }
    Ok(true)
}

fn extract_exact_int(obj: &Bound<'_, PyAny>, name: &str) -> PyResult<isize> {
    if obj.is_instance_of::<PyBool>() || !obj.is_exact_instance_of::<PyInt>() {
        return Err(PyValueError::new_err(format!(
            "{name} offsets must be integers"
        )));
    }
    obj.extract::<isize>()
        .map_err(|_| PyValueError::new_err(format!("{name} span is out of bounds")))
}

fn parse_span(name: &str, item: &Bound<'_, PyAny>) -> PyResult<AlignmentSpan> {
    let Ok(mapping) = item.downcast::<PyMapping>() else {
        return Err(PyValueError::new_err(format!("{name} span is not valid")));
    };
    if !mapping_keys_match(mapping, &["start", "end", "text"])? {
        return Err(PyValueError::new_err(format!("{name} span is not valid")));
    }
    let start_obj = mapping.get_item("start")?;
    let end_obj = mapping.get_item("end")?;
    let text_obj = mapping.get_item("text")?;

    let start_i = extract_exact_int(&start_obj, name)?;
    let end_i = extract_exact_int(&end_obj, name)?;
    if start_i < 0 || end_i < 0 {
        return Err(PyValueError::new_err(format!(
            "{name} span is out of bounds"
        )));
    }
    if !text_obj.is_instance_of::<PyString>() {
        return Err(PyValueError::new_err(format!(
            "{name} span text does not match the text"
        )));
    }
    let text: String = text_obj.extract()?;
    Ok(AlignmentSpan {
        start: start_i as usize,
        end: end_i as usize,
        text,
    })
}

fn parse_alignments(
    py: Python<'_>,
    alignments: Option<&Bound<'_, PyAny>>,
) -> PyResult<Option<Vec<AlignmentItem>>> {
    let Some(obj) = alignments else {
        return Ok(None);
    };
    if obj.is_none() {
        return Ok(None);
    }
    if obj.is_instance_of::<PyString>()
        || obj.is_instance_of::<PyBytes>()
        || obj.is_instance_of::<PyByteArray>()
    {
        return Err(PyValueError::new_err("alignments must be an array"));
    }
    let collections_abc = py.import("collections.abc")?;
    let seq_abc = collections_abc.getattr("Sequence")?;
    if !obj.is_instance(&seq_abc)? {
        return Err(PyValueError::new_err("alignments must be an array"));
    }
    let seq = obj
        .downcast::<PySequence>()
        .map_err(|_| PyValueError::new_err("alignments must be an array"))?;
    let len = seq.len()?;
    let mut items = Vec::with_capacity(len);
    for i in 0..len {
        let entry = seq.get_item(i)?;
        let Ok(mapping) = entry.downcast::<PyMapping>() else {
            return Err(PyValueError::new_err("alignment keys are not valid"));
        };
        if !mapping_keys_match(mapping, &["source", "target"])? {
            return Err(PyValueError::new_err("alignment keys are not valid"));
        }
        let src_obj = mapping.get_item("source")?;
        let tgt_obj = mapping.get_item("target")?;
        let source = parse_span("source", &src_obj)?;
        let target = if tgt_obj.is_none() {
            None
        } else {
            Some(parse_span("target", &tgt_obj)?)
        };
        items.push(AlignmentItem { source, target });
    }
    Ok(Some(items))
}

#[pyfunction]
fn is_spec_whitespace(ch: &str) -> PyResult<bool> {
    Ok(core_is_spec_whitespace(extract_single_char(ch)?))
}

#[pyfunction]
fn is_py_isspace(ch: &str) -> PyResult<bool> {
    Ok(core_is_py_isspace(extract_single_char(ch)?))
}

#[pyfunction]
fn is_py_isdigit(ch: &str) -> PyResult<bool> {
    Ok(core_is_py_isdigit(extract_single_char(ch)?))
}

#[pyfunction]
fn digit_ranges() -> Vec<(u32, u32)> {
    core_py_digit_ranges().to_vec()
}

#[pyfunction]
fn set_digit_overrides(extra: Vec<(u32, u32)>, removed: Vec<(u32, u32)>) -> bool {
    core_set_py_digit_overrides(extra, removed)
}

#[pyfunction]
fn unicode_predicate_flags<'py>(py: Python<'py>, text: &str) -> Bound<'py, PyBytes> {
    let flags = py.allow_threads(|| {
        let mut out = Vec::with_capacity(text.len());
        for ch in text.chars() {
            let bit0 = u8::from(core_is_py_isspace(ch));
            let bit1 = u8::from(core_is_py_isdigit(ch)) << 1;
            out.push(bit0 | bit1);
        }
        out
    });
    PyBytes::new(py, &flags)
}

#[pyfunction]
fn scalar_to_utf16(text: &str, scalar: usize) -> usize {
    core_s2u16(text, scalar)
}

#[pyfunction]
fn utf16_to_scalar(text: &str, utf16: usize) -> usize {
    core_u162s(text, utf16)
}

#[pyfunction]
fn scalar_to_utf8(text: &str, scalar: usize) -> usize {
    core_s2u8(text, scalar)
}

#[pyfunction]
fn utf8_to_scalar(text: &str, byte_offset: usize) -> usize {
    core_u82s(text, byte_offset)
}

#[pyfunction]
fn scalar_to_utf16_map(text: &str) -> Vec<usize> {
    build_scalar_to_utf16_map(text)
}

#[pyfunction]
fn utf16_to_scalar_map(text: &str) -> Vec<usize> {
    build_utf16_to_scalar_map(text)
}

#[pyfunction]
fn segment_core(text: &str, start: usize, end: usize) -> (usize, usize) {
    core_segment_core(text, start, end)
}

#[pyfunction]
fn paragraph_ranges(text: &str) -> Vec<(usize, usize)> {
    core_paragraph_ranges(text)
}

#[pyfunction]
fn sentence_ranges(text: &str) -> Vec<(usize, usize)> {
    core_sentence_ranges(text)
}

#[pyfunction]
fn sentence_ranges_v2(text: &str) -> Vec<(usize, usize)> {
    core_sentence_ranges_v2(text)
}

#[pyfunction]
fn review_sentence_ranges_v2(text: &str) -> Vec<(usize, usize)> {
    core_review_sentence_ranges_v2(text)
}

#[pyfunction]
fn plan_document(
    py: Python<'_>,
    source: &str,
    scopes: Vec<(i64, i64)>,
    done: Vec<(i64, i64)>,
    tags: Vec<usize>,
    limit: usize,
    cap: usize,
) -> PyResult<(Vec<SegmentTuple>, Vec<usize>)> {
    let (table, pending) = py
        .allow_threads(|| {
            wuwaterm_text_kernel::segmentation::plan_document(
                source, &scopes, &done, &tags, limit, cap,
            )
        })
        .map_err(PyValueError::new_err)?;
    Ok((
        table
            .into_iter()
            .map(|s| (s.start, s.end, s.core_start, s.core_end, s.hard_cut))
            .collect(),
        pending,
    ))
}

#[pyfunction]
#[pyo3(signature = (text, limit = DEFAULT_SEGMENT_LIMIT_ISIZE))]
fn segment_text(py: Python<'_>, text: &str, limit: isize) -> PyResult<Vec<SegmentTuple>> {
    if limit <= 0 {
        return Err(PyValueError::new_err("limit must be positive"));
    }
    let lim = limit as usize;
    let segs = py.allow_threads(|| core_segment(text, lim));
    Ok(segs
        .into_iter()
        .map(|s| (s.start, s.end, s.core_start, s.core_end, s.hard_cut))
        .collect())
}

fn format_segment_pairs(pairs: Vec<SegmentPair>) -> Vec<SegmentPairTuple> {
    pairs
        .into_iter()
        .map(|p| {
            (
                p.index,
                p.status.as_str(),
                p.hard_cut,
                (
                    p.source.start,
                    p.source.end,
                    p.source.core_start,
                    p.source.core_end,
                ),
                (
                    p.target.start,
                    p.target.end,
                    p.target.core_start,
                    p.target.core_end,
                ),
            )
        })
        .collect()
}

#[pyfunction]
#[pyo3(signature = (source, target, limit = DEFAULT_SEGMENT_LIMIT_ISIZE, alignments = None))]
fn pair_segments(
    py: Python<'_>,
    source: &str,
    target: &str,
    limit: isize,
    alignments: Option<&Bound<'_, PyAny>>,
) -> PyResult<Vec<SegmentPairTuple>> {
    if limit <= 0 {
        return Err(PyValueError::new_err("limit must be positive"));
    }
    let parsed_alignments = parse_alignments(py, alignments)?;
    let lim = limit as usize;
    let pairs = py
        .allow_threads(|| core_pair(source, target, lim, parsed_alignments.as_deref()))
        .map_err(|err| PyValueError::new_err(err.0))?;
    Ok(format_segment_pairs(pairs))
}

#[pyfunction]
#[pyo3(signature = (source, target, limit = DEFAULT_SEGMENT_LIMIT_ISIZE, alignments = None))]
fn pair_segments_with_gaps(
    py: Python<'_>,
    source: &str,
    target: &str,
    limit: isize,
    alignments: Option<&Bound<'_, PyAny>>,
) -> PyResult<(Vec<SegmentPairTuple>, &'static str)> {
    if limit <= 0 {
        return Err(PyValueError::new_err("limit must be positive"));
    }
    let parsed_alignments = parse_alignments(py, alignments)?;
    let lim = limit as usize;
    let (pairs, version) = py
        .allow_threads(|| core_pair_with_gaps(source, target, lim, parsed_alignments.as_deref()))
        .map_err(|err| PyValueError::new_err(err.0))?;
    Ok((format_segment_pairs(pairs), version))
}

#[pyfunction]
fn select_longest_non_overlapping(
    py: Python<'_>,
    matches: Vec<(usize, usize, usize, usize)>,
    surfaces: Vec<String>,
) -> PyResult<Vec<(usize, usize, usize)>> {
    for &(_, _, _, pat_idx) in &matches {
        if pat_idx >= surfaces.len() {
            return Err(PyValueError::new_err(format!(
                "pattern_idx {pat_idx} out of bounds for {} surfaces",
                surfaces.len()
            )));
        }
    }
    let selected = py.allow_threads(|| {
        let patterns: Vec<TermPattern> = surfaces
            .into_iter()
            .enumerate()
            .map(|(order, surface)| TermPattern::new(surface, order))
            .collect();
        let raw: Vec<RawMatch> = matches
            .into_iter()
            .map(|(start, end, order, pattern_idx)| RawMatch {
                start,
                end,
                order,
                pattern_idx,
            })
            .collect();
        core_select(raw, &patterns)
    });
    Ok(selected
        .into_iter()
        .map(|m| (m.start, m.end, m.order))
        .collect())
}

#[pyclass(frozen)]
struct TermAutomaton {
    inner: AhoCorasick,
}

#[pymethods]
impl TermAutomaton {
    #[new]
    fn new(py: Python<'_>, surfaces: Vec<String>) -> Self {
        let inner = py.allow_threads(|| AhoCorasick::from_surfaces(surfaces));
        Self { inner }
    }

    #[staticmethod]
    fn from_patterns(py: Python<'_>, patterns: Vec<(String, usize)>) -> Self {
        let inner = py.allow_threads(|| {
            let built = patterns
                .into_iter()
                .map(|(surface, order)| TermPattern::new(surface, order))
                .collect();
            AhoCorasick::build(built)
        });
        Self { inner }
    }

    #[getter]
    fn pattern_count(&self) -> usize {
        self.inner.patterns().len()
    }

    #[getter]
    fn state_count(&self) -> usize {
        self.inner.state_count()
    }

    #[getter]
    fn memory_usage(&self) -> usize {
        self.inner.memory_usage()
    }

    fn find_all(&self, py: Python<'_>, text: &str) -> Vec<(usize, usize, usize)> {
        let raw = py.allow_threads(|| self.inner.find_all_matches(text));
        raw.into_iter()
            .map(|m| (m.start, m.end, m.order))
            .collect()
    }

    fn find_all_with_pattern_idx(
        &self,
        py: Python<'_>,
        text: &str,
    ) -> Vec<(usize, usize, usize, usize)> {
        let raw = py.allow_threads(|| self.inner.find_all_matches(text));
        raw.into_iter()
            .map(|m| (m.start, m.end, m.order, m.pattern_idx))
            .collect()
    }

    fn scan_and_select(&self, py: Python<'_>, text: &str) -> Vec<(usize, usize, usize)> {
        let selected = py.allow_threads(|| self.inner.scan_and_select(text));
        selected
            .into_iter()
            .map(|m| (m.start, m.end, m.order))
            .collect()
    }
}

#[pyclass(frozen)]
struct LexiconGate {
    resources: Arc<GateResources>,
}

#[pymethods]
impl LexiconGate {
    #[new]
    #[allow(clippy::too_many_arguments)]
    fn new(
        py: Python<'_>,
        words: &Bound<'_, PyAny>,
        single_name_compounds: Vec<String>,
        everyday_standalone: Vec<String>,
        honorifics: Vec<String>,
        particles: Vec<String>,
        name_followers: Vec<String>,
        latin_word_ranges: Vec<(u32, u32)>,
    ) -> PyResult<Self> {
        let lexicon = if let Ok(words_text) = words.downcast::<PyString>() {
            let text_ref = words_text.to_str()?;
            py.allow_threads(|| {
                Lexicon::from_words_text(
                    text_ref,
                    single_name_compounds,
                    everyday_standalone,
                    honorifics,
                    particles,
                    name_followers,
                )
            })
        } else {
            let word_list: Vec<String> = words.extract()?;
            py.allow_threads(|| {
                Lexicon::new(
                    word_list,
                    single_name_compounds,
                    everyday_standalone,
                    honorifics,
                    particles,
                    name_followers,
                )
            })
        };
        Ok(Self {
            resources: Arc::new(GateResources::new(lexicon, latin_word_ranges)),
        })
    }

    fn word_count(&self) -> usize {
        self.resources.lexicon.word_count()
    }

    fn fst_bytes(&self) -> usize {
        self.resources.lexicon.fst_bytes()
    }

    fn contains_word(&self, word: &str) -> bool {
        self.resources.lexicon.contains_word(word)
    }

    fn classify_single_character_mention(&self, text: &str, start: usize, end: usize) -> u8 {
        Gates::new(&self.resources).classify_single_character_mention(text, start, end)
    }

    fn single_character_name_context_ok(&self, text: &str, start: usize, end: usize) -> bool {
        Gates::new(&self.resources).single_character_name_context_ok(text, start, end)
    }

    fn single_character_compound_at(&self, text: &str, start: usize, end: usize) -> bool {
        Gates::new(&self.resources).single_character_compound_at(text, start, end)
    }

    fn span_inside_known_word(&self, text: &str, start: usize, end: usize) -> bool {
        Gates::new(&self.resources).span_inside_known_word(text, start, end)
    }

    fn crosses_cjk_word_boundary(&self, text: &str, start: usize, end: usize) -> bool {
        Gates::new(&self.resources).crosses_cjk_word_boundary(text, start, end)
    }
}

#[derive(FromPyObject)]
enum GatePatternInput {
    Nested(
        String,
        (u8, usize, usize, String, (String, String), String),
    ),
    Flat(String, u8, usize, usize, String, String, String, String),
}

impl From<GatePatternInput> for GatePattern {
    fn from(input: GatePatternInput) -> Self {
        match input {
            GatePatternInput::Nested(
                surface,
                (kind, order, match_len, span_source, (official_zh, official_en), gate_text),
            )
            | GatePatternInput::Flat(
                surface,
                kind,
                order,
                match_len,
                span_source,
                official_zh,
                official_en,
                gate_text,
            ) => GatePattern {
                surface,
                order,
                kind,
                match_len,
                span_source,
                official_zh,
                official_en,
                gate_text,
            },
        }
    }
}

type SelectedRow = (usize, usize, usize, String);
type ReviewPatternRow = (String, u8, usize, String, u8);

fn selected_rows(spans: Vec<SelectedSpan>) -> Vec<SelectedRow> {
    spans
        .into_iter()
        .map(|span| (span.start, span.end, span.order, span.source))
        .collect()
}

#[pyclass(frozen)]
struct GatedTermMatcher {
    inner: GatedMatcher,
}

#[pymethods]
impl GatedTermMatcher {
    #[new]
    fn new(py: Python<'_>, patterns: Vec<GatePatternInput>, lexicon: &LexiconGate) -> Self {
        let resources = Arc::clone(&lexicon.resources);
        let inner = py.allow_threads(|| {
            let built: Vec<GatePattern> = patterns.into_iter().map(GatePattern::from).collect();
            GatedMatcher::build(built, resources)
        });
        Self { inner }
    }

    fn pattern_count(&self) -> usize {
        self.inner.pattern_count()
    }

    fn state_count(&self) -> usize {
        self.inner.state_count()
    }

    fn memory_usage(&self) -> usize {
        self.inner.memory_usage()
    }

    #[pyo3(signature = (text, context_text, context_offset, allow_plural_inflection, want_nfkc, nfkc_filter = None))]
    fn select_spans(
        &self,
        py: Python<'_>,
        text: &str,
        context_text: &str,
        context_offset: usize,
        allow_plural_inflection: bool,
        want_nfkc: bool,
        nfkc_filter: Option<HashSet<String>>,
    ) -> Vec<SelectedRow> {
        let spans = py.allow_threads(|| {
            self.inner.select_spans(
                text,
                context_text,
                context_offset,
                allow_plural_inflection,
                want_nfkc,
                nfkc_filter.as_ref(),
            )
        });
        selected_rows(spans)
    }

    #[pyo3(signature = (context_text, segments, allow_plural_inflection, want_nfkc, nfkc_filter = None))]
    fn select_spans_batch(
        &self,
        py: Python<'_>,
        context_text: &str,
        segments: Vec<(PyBackedStr, usize)>,
        allow_plural_inflection: bool,
        want_nfkc: bool,
        nfkc_filter: Option<HashSet<String>>,
    ) -> Vec<Vec<SelectedRow>> {
        let batch = py.allow_threads(|| {
            let borrowed: Vec<(&str, usize)> = segments
                .iter()
                .map(|(seg, offset)| (&**seg, *offset))
                .collect();
            self.inner.select_spans_batch(
                context_text,
                &borrowed,
                allow_plural_inflection,
                want_nfkc,
                nfkc_filter.as_ref(),
            )
        });
        batch.into_iter().map(selected_rows).collect()
    }

    #[pyo3(signature = (context_text, source, boundaries, segments, excluded, allow_plural_inflection, want_nfkc, nfkc_filter = None))]
    fn select_projected_spans_batch(
        &self,
        py: Python<'_>,
        context_text: &str,
        source: &str,
        boundaries: Vec<(usize, usize)>,
        segments: Vec<(usize, usize)>,
        excluded: HashSet<String>,
        allow_plural_inflection: bool,
        want_nfkc: bool,
        nfkc_filter: Option<HashSet<String>>,
    ) -> PyResult<Vec<Vec<SelectedRow>>> {
        let batch = py
            .allow_threads(|| {
                self.inner.select_projected_spans_batch(
                    context_text,
                    source,
                    &boundaries,
                    &segments,
                    &excluded,
                    allow_plural_inflection,
                    want_nfkc,
                    nfkc_filter.as_ref(),
                )
            })
            .map_err(PyValueError::new_err)?;
        Ok(batch.into_iter().map(selected_rows).collect())
    }
}

#[pyclass(frozen)]
struct ReviewScanner {
    inner: ReviewMatcher,
}

#[pymethods]
impl ReviewScanner {
    #[new]
    fn new(
        py: Python<'_>,
        patterns: Vec<ReviewPatternRow>,
        lexicon: &LexiconGate,
    ) -> PyResult<Self> {
        let mut built = Vec::with_capacity(patterns.len());
        for (matched_surface, kind, order, canonical_surface, one_char_mode) in patterns {
            // Translate `wuwaterm.review` (_REVIEW_AC_EXACT=0, PLURAL=1, NFKC=2)
            // explicitly to core gating kinds (EXACT=0, NFKC=1, PLURAL=2).
            let normalized_kind = match kind {
                REVIEW_KIND_EXACT => KIND_EXACT,
                REVIEW_KIND_PLURAL => KIND_PLURAL,
                REVIEW_KIND_NFKC => KIND_NFKC,
                other => {
                    return Err(PyValueError::new_err(format!(
                        "unknown review pattern kind: {other}"
                    )));
                }
            };
            built.push(ReviewPattern {
                matched_surface,
                kind: normalized_kind,
                order,
                canonical_surface,
                one_char_mode,
            });
        }
        let resources = Arc::clone(&lexicon.resources);
        let inner = py.allow_threads(|| ReviewMatcher::build(built, resources));
        Ok(Self { inner })
    }

    fn pattern_count(&self) -> usize {
        self.inner.pattern_count()
    }

    fn state_count(&self) -> usize {
        self.inner.state_count()
    }

    fn memory_usage(&self) -> usize {
        self.inner.memory_usage()
    }

    #[pyo3(signature = (source, apply_v2_gates = true, allow_plural_inflection = false, allow_nfkc_spelling = false, excluded_sources = None))]
    fn collect_mentions(
        &self,
        py: Python<'_>,
        source: &str,
        apply_v2_gates: bool,
        allow_plural_inflection: bool,
        allow_nfkc_spelling: bool,
        excluded_sources: Option<HashSet<String>>,
    ) -> Vec<SelectedRow> {
        let spans = py.allow_threads(|| {
            self.inner.collect_mentions(
                source,
                apply_v2_gates,
                allow_plural_inflection,
                allow_nfkc_spelling,
                excluded_sources.as_ref(),
            )
        });
        selected_rows(spans)
    }
}

fn format_structure_span(span: StructureSpan) -> StructureSpanTuple {
    (span.start, span.end, span.text)
}

fn format_structure_finding(finding: StructureFinding) -> StructureFindingTuple {
    (
        finding.rule_id,
        finding.source_span.map(format_structure_span),
        finding.target_span.map(format_structure_span),
    )
}

fn format_structure_report(report: SegmentStructureReport) -> StructureReportTuple {
    let findings = report
        .findings
        .into_iter()
        .map(format_structure_finding)
        .collect();
    let layout = (
        report.layout.source_paragraphs,
        report.layout.target_paragraphs,
        report.layout.source_lines,
        report.layout.target_lines,
    );
    (findings, layout)
}

#[pyfunction]
fn check_segment_structure(
    py: Python<'_>,
    source: &str,
    target: &str,
) -> StructureReportTuple {
    let report = py.allow_threads(|| core_check_segment_structure(source, target));
    format_structure_report(report)
}

#[pyfunction]
fn check_segments_batch(
    py: Python<'_>,
    segments: Vec<(PyBackedStr, PyBackedStr)>,
) -> Vec<StructureReportTuple> {
    let reports = py.allow_threads(|| {
        let borrowed: Vec<(&str, &str)> = segments
            .iter()
            .map(|(source, target)| (&**source, &**target))
            .collect();
        core_check_segments_batch(&borrowed)
    });
    reports.into_iter().map(format_structure_report).collect()
}

/// Compare the nesting of tags that the source proves are paired.
///
/// Returns `None` when the source has no such pair, `True` when the target is
/// faithful, and `False` when it is damaged. See
/// `wuwaterm_text_kernel::structure_check::paired_tag_integrity`.
#[pyfunction]
fn paired_tag_integrity(py: Python<'_>, source: &str, target: &str) -> Option<bool> {
    py.allow_threads(|| core_paired_tag_integrity(source, target).as_option_bool())
}

/// Normalize one tag attribute payload for cross-language comparison.
///
/// Returns the exact attribute text except that `ano`'s localizable reading is
/// dropped. See
/// `wuwaterm_text_kernel::structure_check::attribute_signature`.
#[pyfunction]
fn attribute_signature(name: &str, rest: &str) -> String {
    core_attribute_signature(name, rest)
}

/// Retained as a no-op stub for older callers; `structure-check-v1` uses the
/// built-in Unicode 16.0 tables directly.
#[pyfunction]
#[allow(unused_variables)]
fn set_structure_unicode_overrides(
    category_overrides: Vec<(u32, u8)>,
    extra_nd_digits: Vec<(u32, u8)>,
    numeric_overrides: Vec<(u32, Option<String>)>,
    word_extra: Vec<(u32, u32)>,
    word_removed: Vec<(u32, u32)>,
    nfkc_overrides: Vec<(u32, String)>,
) -> bool {
    false
}

#[pyfunction]
fn tm_dispatch(py: Python<'_>, request_json: &str) -> String {
    py.allow_threads(|| wuwaterm_text_kernel::tm::dispatch(request_json))
}

#[pyfunction]
fn formats_parse_v1(py: Python<'_>, request_json: &str) -> String {
    py.allow_threads(|| formats_parse_v1_json(request_json))
}

#[pyfunction]
fn formats_export_v1(py: Python<'_>, request_json: &str) -> String {
    py.allow_threads(|| formats_export_v1_json(request_json))
}

#[pyfunction]
fn formats_validate_slots_v1(py: Python<'_>, request_json: &str) -> String {
    py.allow_threads(|| formats_validate_slots_v1_json(request_json))
}

#[pyfunction]
fn rfc4180_parse_rows_v1(py: Python<'_>, request_json: &str) -> String {
    py.allow_threads(|| rfc4180_parse_rows_v1_json(request_json))
}

#[pyfunction]
fn rfc4180_format_rows_v1(py: Python<'_>, request_json: &str) -> String {
    py.allow_threads(|| rfc4180_format_rows_v1_json(request_json))
}

#[pyfunction]
fn formats_srt_qa_v1(py: Python<'_>, request_json: &str) -> String {
    py.allow_threads(|| formats_srt_qa_v1_json(request_json))
}

#[pyfunction]
fn formats_export_proofsheet_v1(py: Python<'_>, request_json: &str) -> String {
    py.allow_threads(|| formats_export_proofsheet_v1_json(request_json))
}

#[pyfunction]
fn anchor_extract_v1_json(py: Python<'_>, request_json: &str) -> String {
    py.allow_threads(|| wuwaterm_text_kernel::anchor::anchor_extract_v1_json(request_json))
}

#[pyfunction]
fn lqa_scan_v1_json(py: Python<'_>, request_json: &str) -> String {
    py.allow_threads(|| wuwaterm_text_kernel::consistency_lqa::lqa_scan_v1_json(request_json))
}

#[pyfunction]
fn lqa_plan_v1_json(py: Python<'_>, request_json: &str) -> String {
    py.allow_threads(|| wuwaterm_text_kernel::consistency_lqa::lqa_plan_v1_json(request_json))
}

/// A snapshot owns its shared ropes. Python undo references keep exactly
/// the snapshots still in use, without a process-wide document registry.
#[pyclass(frozen)]
struct Manuscript(Document);
mod manuscript_session;

/// Keep the analysis and its sparse document coordinates together. Only
/// materialize positions for the issues and patches the client displays.
#[pyclass(frozen, sequence)]
struct Consistency(Vec<ReviewLink>, LqaSession);

#[pymethods]
impl Consistency {
    fn __len__(&self) -> usize {
        self.0.len()
    }

    fn __getitem__(&self, index: usize) -> PyResult<ReviewLink> {
        self.0
            .get(index)
            .copied()
            .ok_or_else(|| PyIndexError::new_err("no such link"))
    }

    fn position(&self, unit: usize) -> Option<usize> {
        self.0.binary_search_by_key(&unit, |link| link.0).ok()
    }

    fn scan(&self, py: Python<'_>) -> String {
        py.allow_threads(|| self.1.scan_json(r#"{"include_positions":true}"#))
    }

    fn plan(&self, py: Python<'_>, selection: &str) -> String {
        py.allow_threads(|| self.1.plan_json(selection))
    }
}

/// QListView/QTableView can ask for any visible row in any order. Keep the
/// two immutable vectors native and materialize only the rows Qt requests.
#[pyclass(frozen, sequence)]
struct PairingLane(Vec<Cell>);

#[pymethods]
impl PairingLane {
    fn __len__(&self) -> usize {
        self.0.len()
    }

    fn __getitem__<'py>(&self, py: Python<'py>, index: usize) -> PyResult<Bound<'py, PyDict>> {
        let cell = self
            .0
            .get(index)
            .ok_or_else(|| PyIndexError::new_err("no such row"))?;
        let row = PyDict::new(py);
        row.set_item("span", cell.span)?;
        row.set_item("kind", cell.kind)?;
        row.set_item("other", cell.other)?;
        if let Some(n) = cell.divisions {
            row.set_item("divisions", n)?;
        }
        Ok(row)
    }

    fn first_row(&self, top: Option<usize>) -> Option<usize> {
        if let Some(at) = top {
            let i = self.0.partition_point(|c| c.span[1] <= at);
            return (i < self.0.len()).then_some(i);
        }
        self.0
            .iter()
            .position(|c| !matches!(c.kind, "linked" | "omitted"))
    }
}

type PairingView = ((PairingLane, PairingLane), usize, bool, Vec<(usize, usize)>);

#[pymethods]
impl Manuscript {
    fn changed_texts(&self, current: &Manuscript) -> (Option<String>, Option<String>) {
        self.0.changed_texts(&current.0)
    }

    fn pairing(&self) -> PairingView {
        let view = self.0.pairing();
        let [left, right] = view.lanes;
        (
            (PairingLane(left), PairingLane(right)),
            view.proposals,
            view.together,
            view.attention,
        )
    }

    fn receipts(&self) -> Vec<&str> {
        self.0.receipts()
    }

    fn consistency(&self, py: Python<'_>, rules: &str) -> PyResult<Consistency> {
        py.allow_threads(|| self.0.consistency(rules))
            .map(|(links, session)| Consistency(links, session))
            .map_err(PyValueError::new_err)
    }

    fn review_links(&self) -> Vec<ReviewLink> {
        self.0.review_links()
    }
}

#[pyfunction]
fn manuscript(input: &str, current: Option<&Manuscript>) -> PyResult<(Option<Manuscript>, String)> {
    wuwaterm_text_kernel::manuscript::execute(current.map(|snapshot| &snapshot.0), input)
        .map(|(doc, result)| (doc.map(Manuscript), result))
        .map_err(PyValueError::new_err)
}

#[pymodule]
fn _wuwaterm_text_kernel(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("KERNEL_VERSION", KERNEL_VERSION)?;
    m.add("SOURCE_COMMIT", wuwaterm_text_kernel::SOURCE_COMMIT)?;
    m.add(
        "KERNEL_CAPABILITIES",
        PyTuple::new(m.py(), KERNEL_CAPABILITIES.iter().copied())?,
    )?;
    m.add("SEGMENTATION_VERSION", SEGMENTATION_VERSION)?;
    m.add("GAP_SEGMENTATION_VERSION", GAP_SEGMENTATION_VERSION)?;
    m.add("STRUCTURE_CHECK_VERSION", STRUCTURE_CHECK_VERSION)?;
    m.add("CONSISTENCY_LQA_VERSION", wuwaterm_text_kernel::CONSISTENCY_LQA_VERSION)?;
    m.add("DOCUMENT_ANCHOR_EXTRACT_VERSION", wuwaterm_text_kernel::DOCUMENT_ANCHOR_EXTRACT_VERSION)?;
    m.add("STRUCTURED_FORMATS_VERSION", STRUCTURED_FORMATS_VERSION)?;
    m.add("SUBTITLE_QA_VERSION", SUBTITLE_QA_VERSION)?;
    m.add("PROOFSHEET_EXPORT_VERSION", PROOFSHEET_EXPORT_VERSION)?;
    m.add(
        "SUBTITLE_QA_RULES",
        PyTuple::new(m.py(), SUBTITLE_QA_RULES.iter().copied())?,
    )?;
    m.add("PROOFSHEET_SRT_COLUMNS", PROOFSHEET_SRT_COLUMNS)?;
    m.add("PROOFSHEET_SLOT_COLUMNS", PROOFSHEET_SLOT_COLUMNS)?;
    m.add("MAX_SEGMENT_NOTES", MAX_SEGMENT_NOTES)?;
    m.add("MAX_SEGMENT_NOTE_BYTES", MAX_SEGMENT_NOTE_BYTES)?;
    m.add("MAX_STRUCTURED_FILE_BYTES", MAX_STRUCTURED_FILE_BYTES)?;
    m.add("MAX_STRUCTURED_SEGMENTS", MAX_STRUCTURED_SEGMENTS)?;
    m.add("MAX_JSON_DEPTH", MAX_JSON_DEPTH)?;
    m.add("MAX_AUTO_ALIGNMENTS", MAX_AUTO_ALIGNMENTS)?;
    m.add("STRUCTURE_UNICODE_VERSION", STRUCTURE_UNICODE_VERSION)?;
    m.add(
        "STRUCTURE_NFKC_UNICODE_VERSION",
        STRUCTURE_NFKC_UNICODE_VERSION,
    )?;
    m.add("REVIEW_KIND_EXACT", REVIEW_KIND_EXACT)?;
    m.add("REVIEW_KIND_PLURAL", REVIEW_KIND_PLURAL)?;
    m.add("REVIEW_KIND_NFKC", REVIEW_KIND_NFKC)?;
    m.add("SEGMENT_LIMIT", SEGMENT_LIMIT)?;
    m.add("HARD_CUT_WINDOW", HARD_CUT_WINDOW)?;
    m.add("STATUS_READY", STATUS_READY)?;
    m.add("STATUS_NEEDS_MANUAL_SPLIT", STATUS_NEEDS_MANUAL_SPLIT)?;
    m.add("STATUS_UNTRANSLATED", STATUS_UNTRANSLATED)?;
    m.add("STATUS_UNPAIRED_TARGET", STATUS_UNPAIRED_TARGET)?;

    m.add_function(wrap_pyfunction!(is_spec_whitespace, m)?)?;
    m.add_function(wrap_pyfunction!(is_py_isspace, m)?)?;
    m.add_function(wrap_pyfunction!(is_py_isdigit, m)?)?;
    m.add_function(wrap_pyfunction!(digit_ranges, m)?)?;
    m.add_function(wrap_pyfunction!(set_digit_overrides, m)?)?;
    m.add_function(wrap_pyfunction!(unicode_predicate_flags, m)?)?;
    m.add_function(wrap_pyfunction!(scalar_to_utf16, m)?)?;
    m.add_function(wrap_pyfunction!(utf16_to_scalar, m)?)?;
    m.add_function(wrap_pyfunction!(scalar_to_utf8, m)?)?;
    m.add_function(wrap_pyfunction!(utf8_to_scalar, m)?)?;
    m.add_function(wrap_pyfunction!(scalar_to_utf16_map, m)?)?;
    m.add_function(wrap_pyfunction!(utf16_to_scalar_map, m)?)?;
    m.add_function(wrap_pyfunction!(segment_core, m)?)?;
    m.add_function(wrap_pyfunction!(paragraph_ranges, m)?)?;
    m.add_function(wrap_pyfunction!(sentence_ranges, m)?)?;
    m.add_function(wrap_pyfunction!(sentence_ranges_v2, m)?)?;
    m.add_function(wrap_pyfunction!(review_sentence_ranges_v2, m)?)?;
    m.add_function(wrap_pyfunction!(plan_document, m)?)?;
    m.add_function(wrap_pyfunction!(segment_text, m)?)?;
    m.add_function(wrap_pyfunction!(pair_segments, m)?)?;
    m.add_function(wrap_pyfunction!(pair_segments_with_gaps, m)?)?;
    m.add_function(wrap_pyfunction!(check_segment_structure, m)?)?;
    m.add_function(wrap_pyfunction!(check_segments_batch, m)?)?;
    m.add_function(wrap_pyfunction!(paired_tag_integrity, m)?)?;
    m.add_function(wrap_pyfunction!(attribute_signature, m)?)?;
    m.add_function(wrap_pyfunction!(set_structure_unicode_overrides, m)?)?;
    m.add_function(wrap_pyfunction!(anchor_extract_v1_json, m)?)?;
    m.add_function(wrap_pyfunction!(lqa_scan_v1_json, m)?)?;
    m.add_function(wrap_pyfunction!(lqa_plan_v1_json, m)?)?;
    m.add_function(wrap_pyfunction!(tm_dispatch, m)?)?;
    m.add_function(wrap_pyfunction!(formats_parse_v1, m)?)?;
    m.add_function(wrap_pyfunction!(formats_export_v1, m)?)?;
    m.add_function(wrap_pyfunction!(formats_validate_slots_v1, m)?)?;
    m.add_function(wrap_pyfunction!(rfc4180_parse_rows_v1, m)?)?;
    m.add_function(wrap_pyfunction!(formats_srt_qa_v1, m)?)?;
    m.add_function(wrap_pyfunction!(formats_export_proofsheet_v1, m)?)?;
    m.add_function(wrap_pyfunction!(rfc4180_format_rows_v1, m)?)?;
    m.add_function(wrap_pyfunction!(select_longest_non_overlapping, m)?)?;
    m.add_function(wrap_pyfunction!(manuscript, m)?)?;
    m.add_class::<manuscript_session::ManuscriptSession>()?;
    m.add_class::<TermAutomaton>()?;
    m.add_class::<LexiconGate>()?;
    m.add_class::<GatedTermMatcher>()?;
    m.add_class::<ReviewScanner>()?;
    Ok(())
}
