//! Layer 1 deterministic pair structure checks (`structure-check-v1`, ADR 0022).
//!
//! Direct Rust port of `wuwaterm.structural_checks.check_segment_structure`
//! with exact arbitrary-precision decimal normalization (pure ASCII digit/dot
//! shifting, zero floating-point approximation), linear-time scanning
//! (`aho-corasick`, `regex`, and single-character boundary slices with zero
//! catastrophic backtracking) backed by the built-in Unicode 16.0 tables.

pub(crate) mod markup;
mod matching;
mod numbers;
mod tag_integrity;
mod unicode;

pub use tag_integrity::{PairedTagIntegrity, paired_tag_integrity};
pub use markup::{
    MARKUP_KIND_INTERNAL_PLACEHOLDER, MARKUP_KIND_OTHER, MARKUP_KIND_TAG,
    attribute_signature, extract_internal_placeholders, extract_markup_tokens, extract_tags,
    is_gender_switch, same_tag_repair_body,
};

use std::borrow::Cow;

use crate::text_spans::{is_spec_whitespace, paragraph_ranges};

pub use unicode::{
    CAT_CF, CAT_ND, CAT_NL, CAT_NO, CAT_OTHER, STRUCTURE_NFKC_UNICODE_VERSION,
    STRUCTURE_UNICODE_VERSION, structure_category_code,
};

pub const STRUCTURE_CHECK_VERSION: &str = "structure-check-v1";
pub const STRUCTURE_CHECKS: &[&str] = &["empty_target", "numbers", "placeholders", "paragraphs"];
pub const STRUCTURE_RULES: &[&str] = &[
    "empty_target",
    "paragraph_count_mismatch",
    "line_count_mismatch",
    "placeholder_missing",
    "placeholder_unexpected",
    "tag_unbalanced",
    "number_missing",
    "number_unexpected",
];

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct StructureSpan {
    pub start: usize,
    pub end: usize,
    pub text: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct StructureFinding {
    pub rule_id: &'static str,
    pub source_span: Option<StructureSpan>,
    pub target_span: Option<StructureSpan>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct StructureLayout {
    pub source_paragraphs: usize,
    pub target_paragraphs: usize,
    pub source_lines: usize,
    pub target_lines: usize,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SegmentStructureReport {
    pub findings: Vec<StructureFinding>,
    pub layout: StructureLayout,
}

// ---------------------------------------------------------------------------
// Shared UTF-8 cursor & boundary helpers
// ---------------------------------------------------------------------------

#[inline]
fn prev_char(text: &str, byte_pos: usize) -> Option<(usize, char)> {
    text[..byte_pos].char_indices().next_back()
}

#[inline]
fn next_char(text: &str, byte_pos: usize) -> Option<char> {
    text[byte_pos..].chars().next()
}

#[inline]
fn skip_bytes(s: &str, mut pos: usize, pred: impl Fn(u8) -> bool) -> usize {
    let bytes = s.as_bytes();
    while pos < bytes.len() && pred(bytes[pos]) {
        pos += 1;
    }
    pos
}

#[inline]
fn skip_ascii_ws(s: &str, pos: usize) -> usize {
    skip_bytes(s, pos, |b| matches!(b, b' ' | b'\t'))
}

#[inline]
fn skip_back_while(s: &str, mut pos: usize, pred: impl Fn(char) -> bool) -> usize {
    while let Some((p, c)) = prev_char(s, pos) {
        if pred(c) {
            pos = p;
        } else {
            break;
        }
    }
    pos
}

#[inline]
fn alnum_before(text: &str, pos: usize) -> bool {
    prev_char(text, pos).is_some_and(|(_, c)| c.is_ascii_alphanumeric())
}

#[inline]
fn alnum_after(text: &str, pos: usize) -> bool {
    next_char(text, pos).is_some_and(|c| c.is_ascii_alphanumeric())
}

// ---------------------------------------------------------------------------
// Blank & Layout checks
// ---------------------------------------------------------------------------

/// No visible scalar: only `WHITESPACE` and invisible format characters (`Cf`).
pub fn is_blank(text: &str) -> bool {
    text.chars()
        .all(|c| is_spec_whitespace(c) || structure_category_code(c) == CAT_CF)
}

#[inline]
fn has_text(line: &str) -> bool {
    line.chars().any(|c| !is_spec_whitespace(c))
}

fn unify_newlines(text: &str) -> Cow<'_, str> {
    if memchr::memchr(b'\r', text.as_bytes()).is_none() {
        return Cow::Borrowed(text);
    }
    Cow::Owned(text.replace("\r\n", "\n").replace('\r', "\n"))
}

fn count_paragraphs_and_lines(text: &str) -> (usize, usize) {
    let unified = unify_newlines(text);
    let paragraphs = paragraph_ranges(&unified).len();
    if paragraphs == 0 {
        return (0, 0);
    }
    let lines = unified.split('\n').filter(|line| has_text(line)).count();
    (paragraphs, lines)
}

fn compute_layout(source: &str, target: &str) -> StructureLayout {
    let (source_paragraphs, source_lines) = count_paragraphs_and_lines(source);
    let (target_paragraphs, target_lines) = count_paragraphs_and_lines(target);
    StructureLayout {
        source_paragraphs,
        target_paragraphs,
        source_lines,
        target_lines,
    }
}

#[inline]
fn rule_order(rule_id: &str) -> usize {
    match rule_id {
        "empty_target" => 0,
        "paragraph_count_mismatch" => 1,
        "line_count_mismatch" => 2,
        "placeholder_missing" => 3,
        "placeholder_unexpected" => 4,
        "tag_unbalanced" => 5,
        "number_missing" => 6,
        "number_unexpected" => 7,
        _ => usize::MAX,
    }
}

// ---------------------------------------------------------------------------
// Public Entrypoints
// ---------------------------------------------------------------------------

/// Layer 1 deterministic checks for one paired segment (`structure-check-v1`).
pub fn check_segment_structure(source: &str, target: &str) -> SegmentStructureReport {
    let layout = compute_layout(source, target);
    if is_blank(source) {
        return SegmentStructureReport {
            findings: Vec::new(),
            layout,
        };
    }
    if is_blank(target) {
        return SegmentStructureReport {
            findings: vec![StructureFinding {
                rule_id: "empty_target",
                source_span: None,
                target_span: None,
            }],
            layout,
        };
    }
    let mut findings = Vec::new();
    if layout.source_paragraphs != layout.target_paragraphs {
        findings.push(StructureFinding {
            rule_id: "paragraph_count_mismatch",
            source_span: None,
            target_span: None,
        });
    } else if layout.source_lines != layout.target_lines {
        findings.push(StructureFinding {
            rule_id: "line_count_mismatch",
            source_span: None,
            target_span: None,
        });
    }
    let source_markup = markup::markup_tokens(source);
    let target_markup = markup::markup_tokens(target);
    findings.extend(markup::markup_findings(&source_markup, &target_markup));
    findings.extend(matching::number_findings(
        source,
        target,
        &source_markup,
        &target_markup,
    ));
    findings.sort_by_key(|f| {
        let span_key: isize = match f.source_span.as_ref().or(f.target_span.as_ref()) {
            Some(span) => span.start as isize,
            None => -1,
        };
        (rule_order(f.rule_id), span_key)
    });
    SegmentStructureReport { findings, layout }
}

/// Batch Layer 1 deterministic checks for multiple `(source, target)` segments.
pub fn check_segments_batch(segments: &[(&str, &str)]) -> Vec<SegmentStructureReport> {
    segments
        .iter()
        .map(|&(source, target)| check_segment_structure(source, target))
        .collect()
}

/// Scalar `(start, end)` ranges of markup tokens, `{Cus:...}` templates, and
/// `<SapTag>` wrappers hidden from numeric/slot reading, sorted and deduplicated.
pub fn hidden_markup_ranges(text: &str) -> Vec<(usize, usize)> {
    let mut ranges: Vec<(usize, usize)> = markup::markup_tokens(text)
        .into_iter()
        .map(|token| (token.span.start, token.span.end))
        .collect();
    ranges.extend(numbers::template_and_sap_scalar_ranges(text));
    ranges.sort_unstable();
    ranges.dedup();
    ranges
}

#[cfg(test)]
mod tests {
    use super::numbers::{canonical_decimal_shifted, chinese_numeral_value};
    use super::*;

    fn finding_pairs(source: &str, target: &str) -> Vec<(&'static str, Option<String>)> {
        let report = check_segment_structure(source, target);
        report
            .findings
            .into_iter()
            .map(|f| {
                let text = f.source_span.or(f.target_span).map(|span| span.text);
                (f.rule_id, text)
            })
            .collect()
    }

    #[test]
    fn exact_decimal_shift_has_zero_float_loss() {
        assert_eq!(canonical_decimal_shifted("0", 0), "0");
        assert_eq!(canonical_decimal_shifted("000.000", 0), "0");
        assert_eq!(canonical_decimal_shifted("1.5", 4), "15000");
        assert_eq!(canonical_decimal_shifted("0.0000001", 0), "0.0000001");
        assert_eq!(canonical_decimal_shifted("12.345", 2), "1234.5");
        let huge = "9".repeat(2000);
        assert_eq!(canonical_decimal_shifted(&huge, 0), huge);
        // Chinese decimal fraction follows Python's 28-significant-digit ROUND_HALF_EVEN
        let ones28 = "一".repeat(28);
        let cn_one_28 = format!("一点{ones28}");
        let ar_one_28 = format!("1.{}", "1".repeat(28));
        assert_eq!(
            chinese_numeral_value(&cn_one_28),
            Some(format!("1.{}", "1".repeat(27)))
        );
        assert_eq!(
            finding_pairs(&cn_one_28, &ar_one_28),
            vec![("number_unexpected", Some(ar_one_28.clone()))]
        );
        let nines28 = "九".repeat(28);
        assert_eq!(
            chinese_numeral_value(&format!("一点{nines28}")),
            Some("2".to_string())
        );
        assert!(finding_pairs(&format!("一点{nines28}"), "2").is_empty());
        // Zero-integer carry overflow in 28-digit half-even rounding
        let nines29 = "九".repeat(29);
        assert_eq!(
            chinese_numeral_value(&format!("零点{nines29}")),
            Some("1".to_string())
        );
        assert_eq!(
            chinese_numeral_value(&format!("零点零零{nines29}")),
            Some("0.01".to_string())
        );
    }

    #[test]
    fn markup_regex_preserves_saptag_whitespace_and_printf_boundaries() {
        // Inner token inside excluded SapTag must still be scanned.
        assert_eq!(
            finding_pairs("<SapTag={0}>x</SapTag>", "x"),
            vec![("placeholder_missing", Some("{0}".into()))]
        );
        // Non-ASCII Unicode whitespace (U+3000) disqualifies brace placeholders,
        // while allowing a nested gender switch on the inner brace.
        assert!(finding_pairs("{a\u{3000}b}", "plain").is_empty());
        assert!(
            finding_pairs("{{Male=a\u{3000}b;Female=c}}", "{Male=x;Female=y}").is_empty()
        );
        // Printf rejects adjacent ASCII alnum and accepts Unicode Nd digits.
        assert!(finding_pairs("a%s %sa", "plain").is_empty());
        assert_eq!(
            finding_pairs("%１$s %.２f", "%１$s"),
            vec![("placeholder_missing", Some("%.２f".into()))]
        );
    }

    #[test]
    fn single_source_markup_helpers_cover_tokens_gender_switches_and_repair_bodies() {
        let ph = "__WUWA_TERM_0123456789abcdef_0000__";
        let text = format!("{ph} {{player}} <color=Red>hi</color> <SapTag=1>x</SapTag> %1$s");
        let tokens = extract_markup_tokens(&text);
        let texts: Vec<&str> = tokens.iter().map(|(_, _, t, _)| t.as_str()).collect();
        let kinds: Vec<u8> = tokens.iter().map(|(_, _, _, k)| *k).collect();
        assert_eq!(texts, vec![ph, "{player}", "<color=Red>", "</color>", "%1$s"]);
        assert_eq!(
            kinds,
            vec![
                MARKUP_KIND_INTERNAL_PLACEHOLDER,
                MARKUP_KIND_OTHER,
                MARKUP_KIND_TAG,
                MARKUP_KIND_TAG,
                MARKUP_KIND_OTHER,
            ]
        );
        assert_eq!(
            extract_internal_placeholders(&format!("{{{ph}}} {ph}")).len(),
            2
        );
        assert!(is_gender_switch("{Male=他;Female=她}"));
        assert!(is_gender_switch("{Male=他；Female=她}"));
        assert!(!is_gender_switch("{PlayerName}"));

        let src = "在<te href=1>旧灯塔</te>。";
        let draft = "<b>Meet</b> <Traveler> at the <te href=123>lighthouse.";
        let retry = "Meet <Traveler> at the <te href=123>lighthouse</te>.";
        assert!(same_tag_repair_body(src, draft, retry));
        assert!(same_tag_repair_body(
            src,
            "At the <color=Red>old lighthouse</te>.",
            "At the <te href=1>old lighthouse</te>."
        ));
        assert!(!same_tag_repair_body(
            src,
            draft,
            &retry.replace("<Traveler>", "<Guide>")
        ));
        assert!(!same_tag_repair_body(
            src,
            &draft.replace("<Traveler>", "<the old guide>"),
            &retry.replace("<Traveler>", "")
        ));

        assert!(same_tag_repair_body(
            "<b>{x}</b>",
            "{<b>x}",
            "<b>{x}</b>"
        ));
        assert_eq!(extract_tags("{<b>x}"), vec!["<b>"]);
        assert_eq!(
            hidden_markup_ranges("a <SapTag=1>1</SapTag> {Cus:Sap,S=x} {0}"),
            vec![(2, 12), (13, 22), (23, 36), (37, 40)]
        );
        assert_eq!(
            hidden_markup_ranges("x {Cus:Sap,S=stack P=stacks SapTag=0} {0}"),
            vec![(2, 37), (38, 41)]
        );
    }

    #[test]
    fn build_positions_and_zero_counts_survive_punctuation_changes() {
        for (written, marker) in [("2链1专", "S2R1"), ("２鏈１專", "S2R1"), ("3鏈5精", "S3R5")] {
            assert!(finding_pairs(written, marker).is_empty());
            assert!(finding_pairs(marker, written).is_empty());
            assert_eq!(
                finding_pairs(written, "S1R2"),
                vec![
                    ("number_missing", Some(written.into())),
                    ("number_unexpected", Some("S1R2".into())),
                ]
            );
        }
        assert!(finding_pairs("抽取：0+1＞2+1", "Pulls: 0+1 > 2+1").is_empty());
        assert_eq!(
            finding_pairs("剩余：0", "Remaining"),
            vec![("number_missing", Some("0".into()))]
        );
        assert!(finding_pairs("凌晨6:00", "6 AM").is_empty());
    }

    #[test]
    fn core_structure_rules_and_batch_work() {
        assert!(finding_pairs("获得1.5万星声", "Obtain 15,000 Astrite").is_empty());
        assert!(finding_pairs("攻击提升30%-45%", "ATK +30-45%").is_empty());
        assert!(finding_pairs("C0R1的椿", "An S0R1 Camellya").is_empty());
        assert!(
            finding_pairs(
                "生命值低于<color=Red>50%</color>时",
                "When HP is <color=Red>below 50%</color>"
            )
            .is_empty()
        );
        assert_eq!(
            finding_pairs("暴击率 +20%", "CRIT Rate −20%"),
            vec![
                ("number_missing", Some("+20%".into())),
                ("number_unexpected", Some("−20%".into())),
            ]
        );
        assert_eq!(
            finding_pairs("<b><i>x</i></b>", "<b><i>x</b></i>"),
            vec![
                ("tag_unbalanced", Some("<b>".into())),
                ("tag_unbalanced", Some("</b>".into())),
            ]
        );
        assert_eq!(
            finding_pairs("原文 5 {0}", " \u{200b}\u{3000}"),
            vec![("empty_target", None)]
        );
        let batch = check_segments_batch(&[
            ("今汐S0R1即可毕业", "Jinhsi is complete at S0R5"),
            ("持续20秒", "Lasts 20m"),
        ]);
        assert_eq!(batch.len(), 2);
        assert_eq!(batch[0].findings.len(), 2);
        assert_eq!(batch[1].findings.len(), 2);
    }

    #[test]
    fn numeric_scale_identity_shared_ranges_and_boundaries_hold_bidirectionally() {
        let equivalent = [
            ("5 million and 5", "500万和5"),
            ("5 and 5 million", "500万和5"),
            ("600 million, 6", "6亿，6"),
            ("4 billion, April", "40亿、4月"),
            ("4 billion in April", "4月40亿"),
            ("550–600 million", "5.5亿至6亿"),
            ("$550–$600 million", "5.5亿至6亿美元"),
            ("4 billion yuan", "40亿元人民币"),
            ("5–6万", "5万至6万"),
            ("5万-6万", "50,000–60,000"),
            ("5百万", "5 million"),
            ("距离5千米", "Distance 5 km"),
            ("5千米", "5000米"),
            ("5 km", "5000m"),
            ("5公里", "5 km"),
            ("5–10 km", "5至10千米"),
            ("500米–10千米", "500m–10 km"),
            ("5千克", "5 kg"),
            ("5千克", "5000克"),
            ("5 kg", "5000 g"),
            ("5千瓦", "5 kW"),
            ("5千瓦", "5000瓦"),
            ("5 kW", "5000 W"),
            ("5千瓦时", "5 kWh"),
            ("5千瓦时", "5000 Wh"),
            ("提升5百分点", "Increase by 5 percentage points"),
            ("5 百分之10", "5, 10%"),
            ("2025 十一月", "November 2025"),
            ("中奖率1/10万", "1/100,000 chance"),
            ("伤害8000–1.5万", "8,000–15,000 DMG"),
            ("版本3.7.8-4 million", "Version 3.7.8 and 400万"),
            ("编号1-2-3 million", "ID 1-2, 300万"),
            ("1–2万–3万", "1–20000–30000"),
            ("1/2–3 million", "1/2至300万"),
        ];
        for (left, right) in equivalent {
            assert!(finding_pairs(left, right).is_empty(), "{left} -> {right}");
            assert!(finding_pairs(right, left).is_empty(), "{right} -> {left}");
        }

        let mismatches: &[(&str, &str, &[(&str, &str)])] = &[
            (
                "5 million",
                "5 billion",
                &[
                    ("number_missing", "5 million"),
                    ("number_unexpected", "5 billion"),
                ],
            ),
            (
                "5万",
                "5亿",
                &[("number_missing", "5万"), ("number_unexpected", "5亿")],
            ),
            (
                "5 million",
                "50万",
                &[
                    ("number_missing", "5 million"),
                    ("number_unexpected", "50万"),
                ],
            ),
            (
                "550–600 million",
                "5.5亿至7亿",
                &[
                    ("number_missing", "600 million"),
                    ("number_unexpected", "7亿"),
                ],
            ),
            ("5 million, 5", "500万", &[("number_missing", "5")]),
            (
                "1 million",
                "5 million",
                &[
                    ("number_missing", "1 million"),
                    ("number_unexpected", "5 million"),
                ],
            ),
            ("5万", "1万，5万", &[("number_unexpected", "1万")]),
            (
                "5千米",
                "5米",
                &[("number_missing", "5千米"), ("number_unexpected", "5米")],
            ),
            (
                "5千米",
                "5000秒",
                &[("number_missing", "5千米"), ("number_unexpected", "5000秒")],
            ),
            (
                "5–10 km",
                "5000秒至10000米",
                &[("number_missing", "5"), ("number_unexpected", "5000秒")],
            ),
            (
                "5千克",
                "5克",
                &[("number_missing", "5千克"), ("number_unexpected", "5克")],
            ),
            (
                "5千瓦",
                "5000秒",
                &[("number_missing", "5千瓦"), ("number_unexpected", "5000秒")],
            ),
            (
                "5 kWh",
                "5000 W",
                &[("number_missing", "5 kWh"), ("number_unexpected", "5000 W")],
            ),
            (
                "5千瓦时",
                "5千瓦",
                &[("number_missing", "5千瓦时"), ("number_unexpected", "5千瓦")],
            ),
            ("5千克", "5 kg, 1000", &[("number_unexpected", "1000")]),
            (
                "1,000 million",
                "1、000",
                &[
                    ("number_missing", "1,000 million"),
                    ("number_unexpected", "1"),
                    ("number_unexpected", "000"),
                ],
            ),
        ];
        for &(left, right, expected) in mismatches {
            let expected_vec: Vec<(&str, Option<String>)> = expected
                .iter()
                .map(|&(rule, text)| (rule, Some(text.to_string())))
                .collect();
            assert_eq!(finding_pairs(left, right), expected_vec, "{left} -> {right}");
            let mut swapped_expected: Vec<(&str, Option<String>)> = expected
                .iter()
                .map(|&(rule, text)| {
                    let flipped = if rule == "number_missing" {
                        "number_unexpected"
                    } else {
                        "number_missing"
                    };
                    (flipped, Some(text.to_string()))
                })
                .collect();
            swapped_expected.sort();
            let mut swapped_actual = finding_pairs(right, left);
            swapped_actual.sort();
            assert_eq!(swapped_actual, swapped_expected, "{right} -> {left}");
        }
    }
}
