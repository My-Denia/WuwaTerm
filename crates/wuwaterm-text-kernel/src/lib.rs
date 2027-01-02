//! Pure-algorithm shared text kernel for WuwaTerm.
//!
//! Pure Rust with zero network, SQLite, or UI dependencies (powered by
//! `aho-corasick`, `fst`, `memchr`, and `unicode-general-category`):
//! deterministic Unicode coordinate mapping, Unicode 16.0 whitespace/digit
//! predicates,
//! `segmentation-v1` & `segmentation-v1-gaps` (`segment_text`, `pair_segments`,
//! `pair_segments_with_gaps`, `paragraph_ranges`, `sentence_ranges`,
//! `sentence_ranges_v2`, `review_sentence_ranges_v2`), UTF-8 Aho–Corasick
//! multi-pattern term scanning with WuwaTerm exact overlap/priority semantics,
//! and FST-backed CJK lexicon gating.
//!
//! Shared across Core (PyO3 via `wuwaterm-text-kernel-py`) and Web/Workers
//! (WASM via `wuwaterm-text-kernel-wasm`).

pub mod aho_corasick;
pub mod anchor;
pub mod consistency_lqa;
pub mod formats;
pub mod gating;
pub mod manuscript;
pub mod segmentation;
#[cfg(feature = "structure-check")]
pub mod structure_check;
#[cfg(feature = "structure-check")]
mod structure_unicode_data;
pub mod text_spans;
pub mod tm;

pub const KERNEL_VERSION: &str = env!("CARGO_PKG_VERSION");
pub const CONSISTENCY_LQA_VERSION: &str = "consistency-lqa-v1";
pub const DOCUMENT_ANCHOR_EXTRACT_VERSION: &str = "document-anchor-extract-v1";
pub const STRUCTURED_FORMATS_VERSION: &str = formats::STRUCTURED_FORMATS_VERSION;
pub const SUBTITLE_QA_VERSION: &str = formats::SUBTITLE_QA_VERSION;
pub const PROOFSHEET_EXPORT_VERSION: &str = formats::PROOFSHEET_EXPORT_VERSION;

#[cfg(feature = "structure-check")]
pub const KERNEL_CAPABILITIES: &[&str] = &[
    "manuscript-units-v1",
    tm::FORMAT,
    segmentation::SEGMENTATION_VERSION,
    segmentation::GAP_SEGMENTATION_VERSION,
    structure_check::STRUCTURE_CHECK_VERSION,
    formats::STRUCTURED_FORMATS_VERSION,
    CONSISTENCY_LQA_VERSION,
    DOCUMENT_ANCHOR_EXTRACT_VERSION,
    SUBTITLE_QA_VERSION,
    PROOFSHEET_EXPORT_VERSION,
];

#[cfg(not(feature = "structure-check"))]
pub const KERNEL_CAPABILITIES: &[&str] = &[
    "manuscript-units-v1",
    tm::FORMAT,
    segmentation::SEGMENTATION_VERSION,
    segmentation::GAP_SEGMENTATION_VERSION,
    formats::STRUCTURED_FORMATS_VERSION,
    CONSISTENCY_LQA_VERSION,
    DOCUMENT_ANCHOR_EXTRACT_VERSION,
];

/// Core source commit the native extension was built from.
///
/// Wheel builds set it via the `WUWATERM_KERNEL_SOURCE_COMMIT`
/// environment variable; a plain `cargo build` reports `unknown`.
pub const SOURCE_COMMIT: &str = match option_env!("WUWATERM_KERNEL_SOURCE_COMMIT") {
    Some(commit) => commit,
    None => "unknown",
};

#[cfg(test)]
mod tests {
    use crate::aho_corasick::{
        AhoCorasick, TermPattern, find_all_naive, select_longest_non_overlapping,
    };
    use crate::gating::{
        GatePattern, GateResources, GatedMatcher, KIND_EXACT, KIND_PLURAL, Lexicon,
        MENTION_AMBIGUOUS, MENTION_NAME, MENTION_ORDINARY, ONE_CHAR_NOT_SINGLE,
        ONE_CHAR_RESONATOR_CJK, ReviewMatcher, ReviewPattern,
    };
    use crate::segmentation::{
        AlignmentItem, AlignmentSpan, GAP_SEGMENTATION_VERSION, PairStatus, SEGMENT_LIMIT,
        SEGMENTATION_VERSION, pair_segments, pair_segments_with_gaps, segment_text,
    };
    use crate::text_spans::{
        build_byte_to_scalar_map, build_scalar_to_utf16_map, build_utf16_to_scalar_map,
        is_py_isdigit, is_py_isspace, is_spec_whitespace, paragraph_ranges,
        review_sentence_ranges_v2, scalar_len, scalar_to_utf8, scalar_to_utf16, segment_core,
        sentence_ranges, sentence_ranges_v2, utf8_to_scalar, utf16_len, utf16_to_scalar,
    };

    #[test]
    fn scalar_utf16_and_utf8_coordinate_roundtrips() {
        let s = "🌊椿A🚀";
        assert_eq!(scalar_len(s), 4);
        assert_eq!(utf16_len(s), 6);

        // Scalar -> UTF-16
        assert_eq!(scalar_to_utf16(s, 0), 0);
        assert_eq!(scalar_to_utf16(s, 1), 2);
        assert_eq!(scalar_to_utf16(s, 2), 3);
        assert_eq!(scalar_to_utf16(s, 3), 4);
        assert_eq!(scalar_to_utf16(s, 4), 6);
        assert_eq!(scalar_to_utf16(s, 99), 6);

        // UTF-16 -> Scalar (mid-surrogate clamps down to owning scalar)
        assert_eq!(utf16_to_scalar(s, 0), 0);
        assert_eq!(utf16_to_scalar(s, 1), 0);
        assert_eq!(utf16_to_scalar(s, 2), 1);
        assert_eq!(utf16_to_scalar(s, 3), 2);
        assert_eq!(utf16_to_scalar(s, 4), 3);
        assert_eq!(utf16_to_scalar(s, 5), 3);
        assert_eq!(utf16_to_scalar(s, 6), 4);
        assert_eq!(utf16_to_scalar(s, 99), 4);

        // Scalar <-> UTF-8 byte offsets ("🌊"=4, "椿"=3, "A"=1, "🚀"=4)
        assert_eq!(scalar_to_utf8(s, 0), 0);
        assert_eq!(scalar_to_utf8(s, 1), 4);
        assert_eq!(scalar_to_utf8(s, 2), 7);
        assert_eq!(scalar_to_utf8(s, 3), 8);
        assert_eq!(scalar_to_utf8(s, 4), 12);
        assert_eq!(utf8_to_scalar(s, 0), 0);
        assert_eq!(utf8_to_scalar(s, 3), 0);
        assert_eq!(utf8_to_scalar(s, 4), 1);
        assert_eq!(utf8_to_scalar(s, 7), 2);
        assert_eq!(utf8_to_scalar(s, 8), 3);
        assert_eq!(utf8_to_scalar(s, 12), 4);

        // Batch maps agree with point lookups
        let s2u16 = build_scalar_to_utf16_map(s);
        assert_eq!(s2u16, vec![0, 2, 3, 4, 6]);
        let u162s = build_utf16_to_scalar_map(s);
        assert_eq!(u162s, vec![0, 0, 1, 2, 3, 3, 4]);
        let b2s = build_byte_to_scalar_map(s);
        assert_eq!(b2s[0], 0);
        assert_eq!(b2s[4], 1);
        assert_eq!(b2s[7], 2);
        assert_eq!(b2s[8], 3);
        assert_eq!(b2s[12], 4);
    }

    #[test]
    fn frozen_unicode_predicates_match_spec() {
        // Dual whitespace predicates: U+001C..=U+001F & U+0085 are py_isspace only
        for ch in ['\u{001C}', '\u{001D}', '\u{001E}', '\u{001F}', '\u{0085}'] {
            assert!(!is_spec_whitespace(ch));
            assert!(is_py_isspace(ch));
        }
        for ch in [' ', '\t', '\n', '\u{00A0}', '\u{1680}', '\u{202F}', '\u{3000}'] {
            assert!(is_spec_whitespace(ch));
            assert!(is_py_isspace(ch));
        }
        // Unicode 16.0 Nd digits plus superscripts/subscripts; fractions excluded
        assert!(is_py_isdigit('7'));
        assert!(is_py_isdigit('²'));
        assert!(is_py_isdigit('³'));
        assert!(is_py_isdigit('３'));
        assert!(is_py_isdigit('\u{11F50}')); // Kawi digit 0 (Unicode 15.0)
        assert!(is_py_isdigit('\u{1E4F9}')); // Nag Mundari digit 9 (Unicode 15.0)
        assert!(is_py_isdigit('\u{10D40}')); // Garay digit 0 (Unicode 16.0)
        assert!(!is_py_isdigit('½'));
        assert!(!is_py_isdigit('A'));
    }

    #[test]
    fn unicode_digits_and_list_markers_match_spec() {
        assert_eq!(sentence_ranges("3.7。下一句。"), vec![(0, 2), (2, 4), (4, 8)]);
        assert_eq!(sentence_ranges(""), Vec::<(usize, usize)>::new());
        assert_eq!(sentence_ranges("...   \n"), Vec::<(usize, usize)>::new());
        assert_eq!(sentence_ranges("Hi!! Next?"), vec![(0, 4), (4, 10)]);
        assert_eq!(
            sentence_ranges_v2("3.7 和 3²．5。下一句。"),
            vec![(0, 11), (11, 15)]
        );
        assert_eq!(sentence_ranges_v2("1. First item."), vec![(0, 2), (2, 14)]);
        assert_eq!(review_sentence_ranges_v2("1. First item."), vec![(0, 14)]);
        assert_eq!(review_sentence_ranges_v2("IV. Next item."), vec![(0, 14)]);
        assert_eq!(
            review_sentence_ranges_v2("1. First.\nII. Second. 3.7 end."),
            vec![(0, 10), (10, 21), (21, 30)]
        );
    }

    #[test]
    fn paragraph_boundaries_and_segment_core_follow_spec_whitespace() {
        let s = "  甲。\n\u{3000}\n乙。  ";
        assert_eq!(segment_core(s, 0, s.chars().count()), (2, 9));
        assert_eq!(paragraph_ranges(s), vec![(0, 7), (7, 11)]);
        let segs = segment_text(s, SEGMENT_LIMIT);
        assert_eq!(segs.len(), 1);
        assert_eq!(
            (segs[0].start, segs[0].end, segs[0].core_start, segs[0].core_end),
            (0, 11, 2, 9)
        );
    }

    #[test]
    fn pair_segments_alignments_and_error_paths() {
        let src = "甲。\n\n乙。";
        let tgt = "A.\n\nB.";
        let pairs = pair_segments(src, tgt, SEGMENT_LIMIT, None).expect("valid pair");
        assert_eq!(pairs.len(), 1);
        assert_eq!(pairs[0].status, PairStatus::Ready);

        // Alignment error when text mismatches
        let bad = vec![AlignmentItem {
            source: AlignmentSpan {
                start: 0,
                end: 2,
                text: "错。".to_string(),
            },
            target: None,
        }];
        let err = pair_segments(src, tgt, SEGMENT_LIMIT, Some(&bad)).unwrap_err();
        assert!(err.0.contains("does not match"));
    }

    #[test]
    fn aho_corasick_handles_overlaps_suffixes_duplicates_and_astral_offsets() {
        let patterns = vec![
            TermPattern::new("声骸".into(), 0),
            TermPattern::new("声骸技能".into(), 1),
            TermPattern::new("技能".into(), 2),
            TermPattern::new("ab".into(), 3),
            TermPattern::new("bab".into(), 4),
            TermPattern::new("ab".into(), 5),
            TermPattern::new("".into(), 6),
        ];
        let ac = AhoCorasick::build(patterns.clone());
        let text = "🌊使用声骸技能ababa✨";
        let raw_ac = ac.find_all_matches(text);
        let raw_naive = find_all_naive(&patterns, text);
        // Raw match sets must be identical regardless of emission order
        let mut sorted_ac: Vec<(usize, usize, usize, usize)> = raw_ac
            .iter()
            .map(|m| (m.start, m.end, m.order, m.pattern_idx))
            .collect();
        let mut sorted_naive: Vec<(usize, usize, usize, usize)> = raw_naive
            .iter()
            .map(|m| (m.start, m.end, m.order, m.pattern_idx))
            .collect();
        sorted_ac.sort();
        sorted_naive.sort();
        assert_eq!(sorted_ac, sorted_naive);

        let got_ac = ac.scan_and_select(text);
        let got_naive = select_longest_non_overlapping(raw_naive, &patterns);
        assert_eq!(got_ac, got_naive);
        let triples: Vec<(usize, usize, usize)> =
            got_ac.iter().map(|m| (m.start, m.end, m.order)).collect();
        assert_eq!(triples, vec![(3, 7, 1), (8, 11, 4)]);
        // Exact UTF-8 trie states for unique non-empty surfaces ["ab", "bab", "声骸", "声骸技能", "技能"]:
        // root(1) + 2 + 3 + 6 + (12-6) + 6 = 24.
        assert_eq!(ac.state_count(), 24);
        assert!(ac.memory_usage() > 0);
    }

    #[test]
    fn aho_corasick_ascii_fast_path_matches_naive() {
        let patterns = vec![
            TermPattern::new("Echo".into(), 0),
            TermPattern::new("Echo Skill".into(), 1),
            TermPattern::new("Skill".into(), 2),
            TermPattern::new("Resonator".into(), 3),
        ];
        let ac = AhoCorasick::build(patterns.clone());
        let text = "Resonator activates Echo Skill and Echo.";
        let got_ac = ac.scan_and_select(text);
        let got_naive = select_longest_non_overlapping(find_all_naive(&patterns, text), &patterns);
        assert_eq!(got_ac, got_naive);
        let triples: Vec<(usize, usize, usize)> =
            got_ac.iter().map(|m| (m.start, m.end, m.order)).collect();
        assert_eq!(triples, vec![(0, 9, 3), (20, 30, 1), (35, 39, 0)]);
    }

    #[test]
    fn interval_selector_matches_across_bitmap_and_btreemap_paths() {
        let patterns = vec![
            TermPattern::new("声骸".into(), 0),
            TermPattern::new("声骸技能".into(), 1),
            TermPattern::new("技能".into(), 2),
        ];
        let ac = AhoCorasick::build(patterns.clone());
        // Cover stack bitmap (<= 4096), heap bitmap straddling 4096, mid-range
        // (~11k), exact 65536 ceiling, and BTreeMap (> 65536).
        for prefix_len in [100usize, 4095, 4200, 11_000, 65_529, 66_000] {
            let mut long_text = "甲".repeat(prefix_len);
            long_text.push_str("声骸技能和声骸");
            let got_ac = ac.scan_and_select(&long_text);
            let got_naive = select_longest_non_overlapping(
                find_all_naive(&patterns, &long_text),
                &patterns,
            );
            assert_eq!(got_ac, got_naive, "prefix_len={prefix_len}");
            let triples: Vec<(usize, usize, usize)> =
                got_ac.iter().map(|m| (m.start, m.end, m.order)).collect();
            assert_eq!(
                triples,
                vec![
                    (prefix_len, prefix_len + 4, 1),
                    (prefix_len + 5, prefix_len + 7, 0),
                ],
                "prefix_len={prefix_len}"
            );
        }
    }

    #[test]
    fn pair_segments_with_gaps_handles_covered_and_gapped_alignments() {
        let src = "甲。\n\n乙。\n\n丙。";
        let tgt = "A.\n\nC.";
        // Alignment covers 甲->A and 丙->C, leaving 乙 as a source-only gap.
        let alignments = vec![
            AlignmentItem {
                source: AlignmentSpan { start: 0, end: 2, text: "甲。".into() },
                target: Some(AlignmentSpan { start: 0, end: 2, text: "A.".into() }),
            },
            AlignmentItem {
                source: AlignmentSpan { start: 8, end: 10, text: "丙。".into() },
                target: Some(AlignmentSpan { start: 4, end: 6, text: "C.".into() }),
            },
        ];
        let (pairs, version) =
            pair_segments_with_gaps(src, tgt, SEGMENT_LIMIT, Some(&alignments)).expect("gap pair");
        assert_eq!(version, GAP_SEGMENTATION_VERSION);
        assert_eq!(pairs.len(), 3);
        assert_eq!(pairs[0].status, PairStatus::Ready);
        assert_eq!(pairs[1].status, PairStatus::Untranslated);
        assert_eq!(pairs[2].status, PairStatus::Ready);

        // When no alignments are provided, label stays segmentation-v1.
        let (plain_pairs, plain_ver) =
            pair_segments_with_gaps("甲。", "A.", SEGMENT_LIMIT, None).expect("plain pair");
        assert_eq!(plain_ver, SEGMENTATION_VERSION);
        assert_eq!(plain_pairs.len(), 1);
    }

    #[test]
    fn fst_lexicon_gated_batch_and_review_matcher_work() {
        use std::sync::Arc;
        let lexicon = Lexicon::from_words_text(
            "回声\n骸骨\n欢迎\n来到\n心情\n",
            vec!["香椿".into()],
            vec!["心".into()],
            vec!["大人".into()],
            vec!["的".into(), "却".into()],
            vec!["的".into()],
        );
        assert_eq!(lexicon.word_count(), 5);
        assert!(lexicon.contains_word("回声"));
        assert!(!lexicon.contains_word("声骸"));
        let resources = Arc::new(GateResources::new(lexicon));
        let gates = crate::gating::Gates::new(&resources);
        assert!(gates.crosses_cjk_word_boundary("回声骸骨", 1, 3));
        assert!(!gates.crosses_cjk_word_boundary("使用声骸", 2, 4));
        assert_eq!(gates.classify_single_character_mention("欢迎椿来到", 2, 3), MENTION_NAME);
        assert_eq!(gates.classify_single_character_mention("香椿", 1, 2), MENTION_ORDINARY);
        assert_eq!(gates.classify_single_character_mention("心很重要", 0, 1), MENTION_AMBIGUOUS);
        assert!(gates.is_latin_word_char('a'));
        assert!(gates.is_latin_word_char('7'));
        assert!(gates.is_latin_word_char('é'));
        assert!(gates.is_latin_word_char('ß'));
        assert!(gates.is_latin_word_char('Ł'));
        assert!(gates.is_latin_word_char('\u{1E00}'));
        assert!(!gates.is_latin_word_char('α'));
        assert!(!gates.is_latin_word_char('声'));
        assert!(!gates.is_latin_word_char('。'));
        // Out-of-bounds scalar spans fail closed without panicking on UTF-8 boundaries.
        assert!(!gates.crosses_cjk_word_boundary("椿", 0, 99));
        assert_eq!(gates.classify_single_character_mention("椿", 5, 6), MENTION_ORDINARY);

        let matcher = GatedMatcher::build(
            vec![
                GatePattern {
                    surface: "声骸".into(),
                    order: 0,
                    kind: KIND_EXACT,
                    match_len: 2,
                    span_source: "声骸".into(),
                    official_zh: "声骸".into(),
                    official_en: "Echo".into(),
                    gate_text: "声骸".into(),
                },
            ],
            Arc::clone(&resources),
        );
        let ctx = "回声骸骨 使用声骸";
        let batch = matcher.select_spans_batch(ctx, &[("回声骸骨", 0), ("使用声骸", 5)], false, false, None);
        assert_eq!(batch.len(), 2);
        assert!(batch[0].is_empty());
        assert_eq!(batch[1].len(), 1);
        assert_eq!((batch[1][0].start, batch[1][0].end), (2, 4));

        let review = ReviewMatcher::build(
            vec![
                ReviewPattern {
                    matched_surface: "椿".into(),
                    kind: KIND_EXACT,
                    order: 0,
                    canonical_surface: "椿".into(),
                    one_char_mode: ONE_CHAR_RESONATOR_CJK,
                },
                ReviewPattern {
                    matched_surface: "Echo".into(),
                    kind: KIND_EXACT,
                    order: 1,
                    canonical_surface: "Echo".into(),
                    one_char_mode: ONE_CHAR_NOT_SINGLE,
                },
                ReviewPattern {
                    matched_surface: "Echoes".into(),
                    kind: KIND_PLURAL,
                    order: 1,
                    canonical_surface: "Echo".into(),
                    one_char_mode: ONE_CHAR_NOT_SINGLE,
                },
            ],
            resources,
        );
        let mentions = review.collect_mentions("欢迎椿来到，香椿不是Echoes", true, true, false, None);
        assert_eq!(mentions.len(), 2);
        assert_eq!((mentions[0].start, mentions[0].end, mentions[0].source.as_str()), (2, 3, "椿"));
        assert_eq!((mentions[1].start, mentions[1].end, mentions[1].source.as_str()), (10, 16, "Echo"));
    }
}
