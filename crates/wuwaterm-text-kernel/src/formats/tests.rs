use serde_json::Value;

use crate::formats::{
    FormatsDocument, MAX_STRUCTURED_FILE_BYTES, MAX_STRUCTURED_SEGMENTS,
    STRUCTURED_FORMATS_VERSION, formats_export_v1_json, formats_parse_v1_json,
    formats_validate_slots_v1_json, rfc4180_format_rows_v1_json, rfc4180_parse_rows_v1_json,
};
#[cfg(feature = "structure-check")]
use crate::formats::{
    MAX_SEGMENT_NOTE_BYTES, PROOFSHEET_EXPORT_VERSION, PROOFSHEET_SLOT_COLUMNS,
    PROOFSHEET_SRT_COLUMNS, SUBTITLE_QA_VERSION, formats_export_proofsheet_v1_json,
    formats_srt_qa_v1_json,
};

const CASES_JSON: &str =
    include_str!("../../../../contracts/structured-formats-v1/cases.json");
#[cfg(feature = "structure-check")]
const QA_CASES_JSON: &str =
    include_str!("../../../../contracts/structured-formats-v1/qa_cases.json");

fn assert_expected_fields(case_name: &str, actual: &Value, expected: &Value) {
    let exp_obj = expected.as_object().expect("expect must be object");
    let act_obj = actual.as_object().expect("actual data must be object");
    for (key, exp_val) in exp_obj {
        let act_val = act_obj.get(key).unwrap_or_else(|| {
            panic!("{case_name}: missing expected key '{key}' in {actual}");
        });
        assert_eq!(
            act_val, exp_val,
            "{case_name}: mismatch on field '{key}'"
        );
    }
}

fn run_case_suite(cases: &[Value], handler: fn(&str) -> String, suite: &str) {
    for case in cases {
        let name = case["name"].as_str().expect("case name");
        let req_str = serde_json::to_string(&case["request"]).expect("serialize request");
        let raw_out = handler(&req_str);
        let resp: Value = serde_json::from_str(&raw_out)
            .unwrap_or_else(|e| panic!("{suite}/{name}: invalid json response {e}: {raw_out}"));

        if let Some(exp_err) = case.get("expect_error") {
            assert_eq!(
                resp["ok"], false,
                "{suite}/{name}: expected error {exp_err}, got {resp}"
            );
            assert_expected_fields(name, &resp["error"], exp_err);
        } else {
            assert_eq!(
                resp["ok"], true,
                "{suite}/{name}: expected ok, got {resp}"
            );
            assert_eq!(
                resp["data"]["format_version"], STRUCTURED_FORMATS_VERSION,
                "{suite}/{name}: format_version mismatch"
            );
            assert_expected_fields(name, &resp["data"], &case["expect"]);
        }
    }
}

/// Same golden-vector runner for the endpoints that carry their own contract
/// version field (`qa_version`, `proofsheet_version`).
#[cfg(feature = "structure-check")]
fn run_versioned_suite(
    cases: &[Value],
    handler: fn(&str) -> String,
    suite: &str,
    version_key: &str,
    version: &str,
) {
    for case in cases {
        let name = case["name"].as_str().expect("case name");
        let req_str = serde_json::to_string(&case["request"]).expect("serialize request");
        let raw_out = handler(&req_str);
        let resp: Value = serde_json::from_str(&raw_out)
            .unwrap_or_else(|e| panic!("{suite}/{name}: invalid json response {e}: {raw_out}"));

        if let Some(exp_err) = case.get("expect_error") {
            assert_eq!(
                resp["ok"], false,
                "{suite}/{name}: expected error {exp_err}, got {resp}"
            );
            assert_expected_fields(name, &resp["error"], exp_err);
        } else {
            assert_eq!(
                resp["ok"], true,
                "{suite}/{name}: expected ok, got {resp}"
            );
            assert_eq!(
                resp["data"][version_key], version,
                "{suite}/{name}: {version_key} mismatch"
            );
            assert_expected_fields(name, &resp["data"], &case["expect"]);
        }
    }
}

#[test]
fn golden_structured_formats_contract_fixtures() {
    let fixture: Value = serde_json::from_str(CASES_JSON).expect("valid cases.json");
    assert_eq!(fixture["version"], STRUCTURED_FORMATS_VERSION);

    run_case_suite(
        fixture["parse_cases"].as_array().expect("parse_cases"),
        formats_parse_v1_json,
        "parse",
    );
    run_case_suite(
        fixture["export_cases"].as_array().expect("export_cases"),
        formats_export_v1_json,
        "export",
    );
    run_case_suite(
        fixture["validate_cases"].as_array().expect("validate_cases"),
        formats_validate_slots_v1_json,
        "validate",
    );
    run_case_suite(
        fixture["rfc4180_parse_cases"]
            .as_array()
            .expect("rfc4180_parse_cases"),
        rfc4180_parse_rows_v1_json,
        "rfc4180_parse",
    );
    run_case_suite(
        fixture["rfc4180_format_cases"]
            .as_array()
            .expect("rfc4180_format_cases"),
        rfc4180_format_rows_v1_json,
        "rfc4180_format",
    );
}

#[test]
fn ceiling_limits_deep_nesting_and_error_redaction() {
    // 1. 1 MiB file size ceiling
    let huge = format!(
        "1\n00:00:01,000 --> 00:00:02,000\n{}\n",
        "a".repeat(MAX_STRUCTURED_FILE_BYTES + 16)
    );
    let huge_resp: Value = serde_json::from_str(&formats_parse_v1_json(
        &serde_json::json!({ "raw": huge, "kind": "srt" }).to_string(),
    ))
    .unwrap();
    assert_eq!(huge_resp["ok"], false);
    assert_eq!(huge_resp["error"]["code"], "structured_too_large");

    // 2. 512 segments ceiling
    let mut many_rows = String::from("source\n");
    for i in 0..=MAX_STRUCTURED_SEGMENTS {
        many_rows.push_str(&format!("row-{i}\n"));
    }
    let many_resp: Value = serde_json::from_str(&formats_parse_v1_json(
        &serde_json::json!({ "raw": many_rows, "kind": "csv" }).to_string(),
    ))
    .unwrap();
    assert_eq!(many_resp["ok"], false);
    assert_eq!(many_resp["error"]["code"], "structured_too_many_segments");

    // 3. 400-deep JSON nesting must fail closed iteratively without stack overflow
    let deep = format!("{}\"a\"{}", "[".repeat(400), "]".repeat(400));
    let deep_resp: Value = serde_json::from_str(&formats_parse_v1_json(
        &serde_json::json!({ "raw": deep, "kind": "json" }).to_string(),
    ))
    .unwrap();
    assert_eq!(deep_resp["ok"], false);
    assert_eq!(deep_resp["error"]["code"], "structured_too_deep");

    // 4. Half-filled CSV alignment ceilings (> 64 rows, > 2000-scalar span)
    let long_row = "x".repeat(2001);
    let long_partial: Value = serde_json::from_str(&formats_parse_v1_json(
        &serde_json::json!({
            "raw": format!("source,target\n{long_row},A\ny,\n"),
            "kind": "csv"
        })
        .to_string(),
    ))
    .unwrap();
    assert_eq!(long_partial["ok"], false);
    assert_eq!(
        long_partial["error"]["code"],
        "structured_alignments_unrepresentable"
    );

    // Complete target column with > 2000-scalar row does NOT need explicit alignments and succeeds.
    let long_complete: Value = serde_json::from_str(&formats_parse_v1_json(
        &serde_json::json!({
            "raw": format!("source,target\n{long_row},A\n"),
            "kind": "csv"
        })
        .to_string(),
    ))
    .unwrap();
    assert_eq!(long_complete["ok"], true);
    assert_eq!(long_complete["data"]["target"], "A");
    assert!(long_complete["data"]["alignments"].is_null());

    assert_eq!(long_complete["data"]["cell_pairs"][0]["end"], 2001);

    // 65 half-filled rows exceed MAX_AUTO_ALIGNMENTS (64)
    let mut rows_65 = String::from("source,target\n");
    for i in 0..64 {
        rows_65.push_str(&format!("r{i},t{i}\n"));
    }
    rows_65.push_str("r64,\n");
    let partial_65: Value = serde_json::from_str(&formats_parse_v1_json(
        &serde_json::json!({ "raw": rows_65, "kind": "csv" }).to_string(),
    ))
    .unwrap();
    assert_eq!(partial_65["ok"], false);
    assert_eq!(
        partial_65["error"]["code"],
        "structured_alignments_unrepresentable"
    );

    // 5. Digest verification round-trip
    let sample = "1\n00:00:01,000 --> 00:00:03,000\n今汐\n";
    let parsed: Value = serde_json::from_str(&formats_parse_v1_json(
        &serde_json::json!({ "raw": sample, "kind": "srt" }).to_string(),
    ))
    .unwrap();
    assert_eq!(parsed["ok"], true);
    let raw_sha = parsed["data"]["raw_sha256"].as_str().unwrap();
    let slots_sha = parsed["data"]["source_slots_sha256"].as_str().unwrap();
    assert_eq!(raw_sha.len(), 64);
    assert_eq!(slots_sha.len(), 64);

    let validated: Value = serde_json::from_str(&formats_validate_slots_v1_json(
        &serde_json::json!({
            "raw": sample,
            "kind": "srt",
            "source": "今汐",
            "target": "Jinhsi",
            "expected_raw_sha256": raw_sha,
            "expected_source_slots_sha256": slots_sha
        })
        .to_string(),
    ))
    .unwrap();
    assert_eq!(validated["ok"], true);
    assert_eq!(validated["data"]["valid"], true);

    // 6. Error responses must never echo user raw text
    let sentinel = "SECRET_USER_RAW_SENTINEL_94827";
    for resp_str in [
        formats_parse_v1_json(&format!(r#"{{"raw":"{sentinel}","kind":"srt"}}"#)),
        formats_parse_v1_json(&format!(r#"{{"raw":"{{{sentinel}","kind":"json"}}"#)),
        formats_parse_v1_json(&format!(r#"{{"unknown_field":"{sentinel}"}}"#)),
        formats_export_v1_json(&format!(r#"not valid json {sentinel}"#)),
    ] {
        assert!(
            !resp_str.contains(sentinel),
            "error response leaked raw text: {resp_str}"
        );
        let parsed_err: Value = serde_json::from_str(&resp_str).unwrap();
        assert_eq!(parsed_err["ok"], false);
    }
}

#[test]
fn csv_preserves_caller_bom_blank_records_and_quoted_empty_eof() {
    use super::delimited::{format_rfc4180_rows, is_blank_row, parse_rfc4180_rows};

    let rows = vec![vec!["\u{feff}a".into()], vec![], vec![String::new()]];
    let content = format_rfc4180_rows(&rows, b',', "\r\n", false, false);
    assert_eq!(content, "\u{feff}a\r\n\r\n\"\"");
    let (parsed, trailing) = parse_rfc4180_rows(&content, b',').unwrap();
    assert!(!trailing);
    assert_eq!(parsed.len(), 3);
    assert_eq!(parsed[0].cells[0].value, "\u{feff}a");
    assert!(is_blank_row(&parsed[1]));
    assert!(!is_blank_row(&parsed[2]));
    assert_eq!(parsed[2].cells[0].value, "");
}

#[test]
fn csv_quote_errors_distinguish_opening_and_closing_lines() {
    use super::delimited::parse_rfc4180_rows;

    for (raw, line) in [
        ("a\r\n\"b\rc\"\"", 2),
        ("a\r\n\"b\rc\"junk\"", 3),
    ] {
        let err = parse_rfc4180_rows(raw, b',').unwrap_err();
        assert_eq!(err.code, "structured_invalid_csv");
        assert_eq!(err.line, Some(line));
    }
}

#[test]
fn json_keys_are_unique_per_object_after_decoding() {
    use super::json::{export_json, parse_structured_json};

    let duplicate = r#"[{"a":"first","\u0061":"second"}]"#;
    let err = parse_structured_json(duplicate).unwrap_err();
    assert_eq!(err.code, "structured_invalid_json");

    let raw = r#"[{"a":"\u7532"},{"a":"乙","id":1.00e+9999}]"#;
    let parsed = parse_structured_json(raw).unwrap();
    let output = export_json(&parsed, "ui.json", &[None, Some("B".into())]).unwrap();
    assert_eq!(output.content, raw.replace('乙', "B"));
}

#[test]
fn bilingual_cells_are_occurrences_even_when_they_repeat_or_span_paragraphs() {
    let raw = "source,target\n甲,A\n甲,B\n\"乙\n\n丙\",\"💠\n\nC\"\n";
    let req = serde_json::json!({"raw":raw,"kind":"csv"}).to_string();
    let direct: Value = serde_json::from_str(&formats_parse_v1_json(&req)).unwrap();
    let cached: Value =
        serde_json::from_str(&FormatsDocument::open(&req).unwrap().parse_envelope()).unwrap();
    assert_eq!(direct, cached);
    assert_eq!(
        direct["data"]["cell_pairs"],
        serde_json::json!([
            {"start":0,"end":1,"left":0,"right":1},
            {"start":3,"end":4,"left":3,"right":4},
            {"start":6,"end":10,"left":6,"right":10}
        ])
    );
}

#[test]
fn cached_document_matches_stateless_parse_and_export() {
    let fixture: Value = serde_json::from_str(CASES_JSON).expect("valid cases.json");

    for case in fixture["parse_cases"].as_array().expect("parse_cases") {
        let name = case["name"].as_str().expect("case name");
        let request = serde_json::to_string(&case["request"]).expect("serialize request");
        let stateless: Value = serde_json::from_str(&formats_parse_v1_json(&request)).unwrap();
        let cached: Value = match FormatsDocument::open(&request) {
            Ok(doc) => serde_json::from_str(&doc.parse_envelope()).unwrap(),
            Err(err) => serde_json::json!({ "ok": false, "error": err }),
        };
        assert_eq!(cached, stateless, "parse/{name}");
    }

    for case in fixture["export_cases"].as_array().expect("export_cases") {
        let name = case["name"].as_str().expect("case name");
        let request = case["request"].as_object().expect("request object");
        let stateless: Value =
            serde_json::from_str(&formats_export_v1_json(&case["request"].to_string())).unwrap();
        let mut open_request = serde_json::Map::new();
        for key in ["raw", "kind", "filename", "columns", "include_srt_metrics"] {
            if let Some(value) = request.get(key) {
                open_request.insert(key.to_string(), value.clone());
            }
        }
        let cached: Value = match FormatsDocument::open(&Value::Object(open_request).to_string()) {
            Ok(doc) => {
                let mut export_request = request.clone();
                for key in ["raw", "kind", "filename", "columns"] {
                    export_request.remove(key);
                }
                serde_json::from_str(
                    &doc.export_json(&Value::Object(export_request).to_string()),
                )
                .unwrap()
            }
            Err(err) => serde_json::json!({ "ok": false, "error": err }),
        };
        assert_eq!(cached, stateless, "export/{name}");
    }
}

#[test]
fn cached_document_reconfigures_columns_without_the_raw_text() {
    let raw = "src,tgt\n甲,乙\n丙,丁\n";
    let mut doc = FormatsDocument::open(
        &serde_json::json!({
            "raw": raw, "kind": "csv", "columns": { "source": 0, "target": 1 }
        })
        .to_string(),
    )
    .expect("open csv");
    let stateless: Value = serde_json::from_str(&formats_parse_v1_json(
        &serde_json::json!({
            "raw": raw, "kind": "csv", "columns": { "source": 1, "target": 0 }
        })
        .to_string(),
    ))
    .unwrap();
    let reconfigured: Value = serde_json::from_str(
        &doc.reconfigure_json(r#"{"columns":{"source":1,"target":0}}"#),
    )
    .unwrap();
    assert_eq!(reconfigured, stateless);

    let mut srt = FormatsDocument::open(
        &serde_json::json!({
            "raw": "1\n00:00:01,000 --> 00:00:03,000\n今汐\n", "kind": "srt"
        })
        .to_string(),
    )
    .expect("open srt");
    let rejected: Value =
        serde_json::from_str(&srt.reconfigure_json(r#"{"columns":{"source":0}}"#)).unwrap();
    assert_eq!(rejected["ok"], false);
    assert_eq!(rejected["error"]["code"], "structured_invalid_request");
}

/// Drop the fields that describe the document itself, leaving the target-side
/// selection a cached handle accepts.
#[cfg(feature = "structure-check")]
fn without_document_fields(request: &Value) -> Value {
    let mut selection = request.as_object().expect("request object").clone();
    for key in ["raw", "kind", "filename", "columns"] {
        selection.remove(key);
    }
    Value::Object(selection)
}

/// The QA pass reports whole-target boundary blank lines as findings, so the
/// export endpoints must keep rejecting the same input on their own.
#[test]
fn srt_export_still_rejects_boundary_blank_lines() {
    let raw = "1\n00:00:00,000 --> 00:00:02,000\n甲\n\n2\n00:00:03,000 --> 00:00:05,000\n乙\n";
    for (target, cue_index) in [("\nA\n\nB\n", 0), ("A\n\nB\n", 1)] {
        let response: Value = serde_json::from_str(&formats_export_v1_json(
            &serde_json::json!({ "raw": raw, "kind": "srt", "target": target }).to_string(),
        ))
        .unwrap();
        assert_eq!(response["ok"], false, "{target:?}: {response}");
        assert_eq!(response["error"]["code"], "structured_srt_blank_line");
        assert_eq!(response["error"]["cue_index"], cue_index, "{target:?}");
    }
}

#[cfg(feature = "structure-check")]
#[test]
fn golden_subtitle_qa_and_proofsheet_contract_fixtures() {
    let fixture: Value = serde_json::from_str(QA_CASES_JSON).expect("valid qa_cases.json");
    assert_eq!(fixture["version"], SUBTITLE_QA_VERSION);
    assert_eq!(fixture["proofsheet_version"], PROOFSHEET_EXPORT_VERSION);

    run_versioned_suite(
        fixture["qa_cases"].as_array().expect("qa_cases"),
        formats_srt_qa_v1_json,
        "qa",
        "qa_version",
        SUBTITLE_QA_VERSION,
    );
    run_versioned_suite(
        fixture["proofsheet_cases"]
            .as_array()
            .expect("proofsheet_cases"),
        formats_export_proofsheet_v1_json,
        "proofsheet",
        "proofsheet_version",
        PROOFSHEET_EXPORT_VERSION,
    );
}

#[cfg(feature = "structure-check")]
#[test]
fn cached_srt_qa_and_proofsheet_match_stateless_calls() {
    let raw = "1\n00:00:01,000 --> 00:00:03,000\n今汐\n\n2\n00:00:03,000 --> 00:00:05,000\n长离\n";
    let document = FormatsDocument::open(
        &serde_json::json!({ "raw": raw, "filename": "ep01.srt" }).to_string(),
    )
    .expect("open srt");

    let qa = serde_json::json!({
        "raw": raw,
        "filename": "ep01.srt",
        "target": "Jinhsi\n\nChangli",
        "preset": "cjk_standard",
        "report_untranslated": true,
    });
    let qa_selection = without_document_fields(&qa);
    let stateless: Value = serde_json::from_str(&formats_srt_qa_v1_json(&qa.to_string())).unwrap();
    let cached: Value = serde_json::from_str(&document.srt_qa_json(&qa_selection.to_string()))
        .expect("cached qa envelope");    assert_eq!(cached, stateless);
    assert_eq!(stateless["data"]["summary"]["translated_count"], 2);

    let sheet = serde_json::json!({
        "raw": raw,
        "filename": "ep01.srt",
        "target": "Jinhsi\n\nChangli",
        "eol": "\n",
        "include_bom": false,
        "segment_notes": { "1": "check" },
    });
    let sheet_selection = without_document_fields(&sheet);
    let stateless: Value =
        serde_json::from_str(&formats_export_proofsheet_v1_json(&sheet.to_string())).unwrap();
    let cached: Value =
        serde_json::from_str(&document.proofsheet_json(&sheet_selection.to_string())).unwrap();
    assert_eq!(cached, stateless);
    assert_eq!(stateless["data"]["column_count"], PROOFSHEET_SRT_COLUMNS);

    // QA is SubRip-only, while the slot sheet accepts the other formats.
    let csv = FormatsDocument::open(
        &serde_json::json!({ "raw": "src\n甲\n", "filename": "table.csv" }).to_string(),
    )
    .expect("open csv");
    let rejected: Value = serde_json::from_str(&csv.srt_qa_json(&qa_selection.to_string())).unwrap();
    assert_eq!(rejected["error"]["code"], "structured_unsupported_type");
    let slot_sheet: Value =
        serde_json::from_str(&csv.proofsheet_json(r#"{"target":"A"}"#)).unwrap();
    assert_eq!(slot_sheet["ok"], true);
    assert_eq!(slot_sheet["data"]["column_count"], PROOFSHEET_SLOT_COLUMNS);

    // Error envelopes never echo user raw text.
    let sentinel = "SECRET_QA_SENTINEL_51829";
    for response in [
        formats_srt_qa_v1_json(
            &serde_json::json!({
                "raw": sentinel,
                "kind": "srt",
                "preset": "cjk_standard",
                "target": "",
            })
            .to_string(),
        ),
        formats_export_proofsheet_v1_json(
            &serde_json::json!({ "raw": sentinel, "kind": "srt", "target": "" }).to_string(),
        ),
    ] {
        assert!(
            !response.contains(sentinel),
            "error response leaked raw text: {response}"
        );
        assert_eq!(
            serde_json::from_str::<Value>(&response).unwrap()["ok"],
            false
        );
    }
}

#[cfg(feature = "structure-check")]
#[test]
fn proofsheet_reviewer_note_ceilings_fail_closed() {
    let raw = "1\n00:00:01,000 --> 00:00:02,000\n今汐\n";

    let oversized = "x".repeat(MAX_SEGMENT_NOTE_BYTES + 1);
    let too_long: Value = serde_json::from_str(&formats_export_proofsheet_v1_json(
        &serde_json::json!({
            "raw": raw,
            "filename": "ep01.srt",
            "target": "Jinhsi",
            "segment_notes": { "0": oversized },
        })
        .to_string(),
    ))
    .unwrap();
    assert_eq!(too_long["error"]["code"], "structured_invalid_request");

    // The coordinated slot index is bounded by the document, not by the map.
    let orphan: Value = serde_json::from_str(&formats_export_proofsheet_v1_json(
        &serde_json::json!({
            "raw": raw,
            "filename": "ep01.srt",
            "target": "Jinhsi",
            "segment_notes": { "3": "x" },
        })
        .to_string(),
    ))
    .unwrap();
    assert_eq!(orphan["error"]["code"], "structured_invalid_request");

    // TAB, CR and LF stay legal inside a note; NUL and other C0 characters are
    // a request error, not binary source content.
    let multiline: Value = serde_json::from_str(&formats_export_proofsheet_v1_json(
        &serde_json::json!({
            "raw": raw,
            "filename": "ep01.srt",
            "target": "Jinhsi",
            "segment_notes": { "0": "line one\r\nline two\tend" },
        })
        .to_string(),
    ))
    .unwrap();
    assert_eq!(multiline["ok"], true);

    let control: Value = serde_json::from_str(&formats_export_proofsheet_v1_json(
        &serde_json::json!({
            "raw": raw,
            "filename": "ep01.srt",
            "target": "Jinhsi",
            "segment_notes": { "0": "bad\u{0}note" },
        })
        .to_string(),
    ))
    .unwrap();
    assert_eq!(control["error"]["code"], "structured_invalid_request");

    let at_ceiling = "x".repeat(MAX_SEGMENT_NOTE_BYTES);
    let accepted: Value = serde_json::from_str(&formats_export_proofsheet_v1_json(
        &serde_json::json!({
            "raw": raw,
            "filename": "ep01.srt",
            "target": "Jinhsi",
            "segment_notes": { "0": at_ceiling },
        })
        .to_string(),
    ))
    .unwrap();
    assert_eq!(accepted["ok"], true);
    assert_eq!(accepted["data"]["row_count"], 1);
}

#[test]
fn explicit_source_and_target_only_headers_never_alias_the_translation() {
    for (raw, source, target) in [
        ("source,zh,en\n原文,中文,English\n", 0, None),
        ("target\nOnly text\n", 0, None),
        ("target,id\nTranslation,42\n", 1, Some(0)),
    ] {
        let request = serde_json::json!({"raw":raw,"kind":"csv"});
        let parsed: Value =
            serde_json::from_str(&formats_parse_v1_json(&request.to_string())).unwrap();
        assert_eq!(
            parsed["data"]["columns"],
            serde_json::json!({"source":source,"target":target}),
            "{parsed}"
        );
    }
}
