use serde_json::{Value, json};
use wuwaterm_text_kernel::formats::FormatsDocument;
use wuwaterm_text_kernel::manuscript::{Edit, ManuscriptSession, Side};

fn import_request(kind: &str, raw: &str) -> (FormatsDocument, Value) {
    let table = FormatsDocument::open(&json!({"kind":kind,"raw":raw}).to_string()).unwrap();
    let data = table.parse_data();
    let input = json!({
        "op":"open", "key":"11111111111111111111111111111111",
        "source":data.source, "target":data.target, "alignments":data.alignments,
        "units":(!data.cell_pairs.is_empty()).then_some(data.cell_pairs),
        "format_envelope":{
            "kind":data.kind, "raw":raw, "columns":data.columns, "slot_count":data.slot_count,
            "raw_sha256":data.raw_sha256, "source_slots_sha256":data.source_slots_sha256
        }
    });
    (table, input)
}

fn import(kind: &str, raw: &str) -> (FormatsDocument, ManuscriptSession) {
    let (table, input) = import_request(kind, raw);
    (
        table,
        ManuscriptSession::open_json(&input.to_string()).unwrap(),
    )
}

fn query(doc: &mut ManuscriptSession, request: &str) -> Value {
    serde_json::from_str(&doc.request_json(request).unwrap()).unwrap()
}

fn export(table: &FormatsDocument, doc: &mut ManuscriptSession) -> Value {
    let selection = json!({
        "source":query(doc, r#"{"op":"text","side":"source"}"#),
        "target":query(doc, r#"{"op":"text","side":"target"}"#),
        "alignments":query(doc, r#"{"op":"slots"}"#)
    });
    let result: Value = serde_json::from_str(&table.export_json(&selection.to_string())).unwrap();
    assert_eq!(result["ok"], true, "{result}");
    result["data"].clone()
}

fn type_at(doc: &mut ManuscriptSession, start: usize, text: &str) {
    for (at, ch) in (start..).zip(text.chars()) {
        doc.edit(Edit::text(Side::Target, at, at, ch.to_string()), true)
            .unwrap();
    }
}

#[test]
fn only_verified_slots_can_claim_a_separated_prefix() {
    let (_, mut input) = import_request("csv", "source,target\n甲,\n乙,Two\n");
    for structured in [true, false] {
        if !structured {
            input.as_object_mut().unwrap().remove("format_envelope");
        }
        for continuous in [true, false] {
            let mut doc = ManuscriptSession::open_json(&input.to_string()).unwrap();
            let id = query(&mut doc, r#"{"op":"memory"}"#)[1]["id"].clone();
            doc.request_json(&json!({"op":"approve","ids":[id],"direction":"zh-en"}).to_string())
                .unwrap();
            if continuous {
                type_at(&mut doc, 0, "One\n\n");
            } else {
                doc.edit(Edit::text(Side::Target, 0, 0, "One\n\n".into()), false)
                    .unwrap();
            }
            assert_eq!(
                query(&mut doc, r#"{"op":"text","side":"target"}"#),
                "One\n\nTwo"
            );
            let rows = query(&mut doc, r#"{"op":"memory"}"#);
            assert_eq!(rows[1]["id"], id);
            assert_eq!(rows[1]["target"], json!([5, 8]));
            assert_eq!(rows[1]["confirmed"], "zh-en");
            assert_eq!(rows[1]["origin"], "imported");
            assert_eq!(rows[0]["trusted"], structured);
            assert_eq!(rows[0]["fillable"], false);
            assert!(rows[0]["confirmed"].is_null());
            let plan = query(&mut doc, r#"{"op":"plan"}"#);
            if structured {
                assert_eq!(rows[0]["origin"], "hand");
                assert_eq!(rows[0]["target"], json!([0, 3]));
                assert_eq!(rows[0]["protected"], true);
                assert_eq!(plan["unresolved"], json!([]));
            } else {
                assert_eq!(rows[0]["origin"], "pending");
                assert!(rows[0]["target"].is_null());
                assert_eq!(plan["unresolved"], json!([[0, 1]]));
                assert_eq!(
                    json!(doc.focus(Some(Side::Target), 1)),
                    json!({"loose":[0,3]})
                );
                let approve = json!({"op":"approve","ids":[rows[0]["id"]],"direction":"zh-en"});
                assert!(doc.request_json(&approve.to_string()).is_err());
            }
        }
    }
}

#[test]
fn invalid_skeletons_keep_the_saved_links_but_cannot_fill_a_gap() {
    let (_, mut input) = import_request("csv", "source,target\n甲,\n乙,B\n");
    let doc = ManuscriptSession::open_json(&input.to_string()).unwrap();
    input["key"] = json!("22222222222222222222222222222222");
    input["state"] = serde_json::from_str(&doc.save_state_json(false).unwrap()).unwrap();
    let original = input["format_envelope"].clone();
    for (field, value) in [
        ("raw_sha256", json!("0".repeat(64))),
        ("source_slots_sha256", json!("0".repeat(64))),
        ("slot_count", json!(1)),
        ("columns", json!({"source":0,"target":0})),
        ("columns", Value::Null),
        ("kind", json!("unknown")),
        ("raw", json!(false)),
    ] {
        input["format_envelope"] = original.clone();
        input["format_envelope"][field] = value;
        let mut restored = ManuscriptSession::open_json(&input.to_string()).unwrap();
        type_at(&mut restored, 0, "A\n\n");
        assert_eq!(
            query(&mut restored, r#"{"op":"slots"}"#)["units"],
            json!([[[3, 4], [3, 4]]]),
            "{field}"
        );
        assert_eq!(restored.overview().unresolved, 1);
    }
}

#[test]
fn restored_slots_follow_source_edits_and_unit_boundaries_through_history() {
    let (_, mut input) = import_request("csv", "source,target\n甲,\n乙,B\n丙,C\n");
    let imported = ManuscriptSession::open_json(&input.to_string()).unwrap();
    input["key"] = json!("22222222222222222222222222222222");
    input["state"] = serde_json::from_str(&imported.save_state_json(false).unwrap()).unwrap();
    let mut doc = ManuscriptSession::open_json(&input.to_string()).unwrap();
    let can_fill = |doc: &ManuscriptSession| {
        let mut copy = doc.fork();
        type_at(&mut copy, 0, "A\n\n");
        query(&mut copy, r#"{"op":"memory"}"#)[0]["origin"] == "hand"
    };
    assert!(can_fill(&doc));
    doc.edit(Edit::text(Side::Source, 0, 1, "改".into()), false)
        .unwrap();
    assert!(!can_fill(&doc));
    doc.undo().unwrap();
    assert!(can_fill(&doc));
    doc.redo().unwrap();
    assert!(!can_fill(&doc));
    doc.undo().unwrap();
    doc.merge_units([3, 7], [0, 4]).unwrap();
    assert!(!can_fill(&doc));
    doc.split_unit([3, 7], [0, 4]).unwrap();
    assert!(can_fill(&doc));
    doc.undo().unwrap();
    assert!(!can_fill(&doc));
    doc.redo().unwrap();
    assert!(can_fill(&doc));
}

#[test]
fn typing_before_a_reimported_translation_fills_the_cleared_cell() {
    for (kind, sep) in [("csv", ","), ("tsv", "\t")] {
        let raw = "source,target\r\n甲一,OldOne\r\n乙二,OldTwo\r\n".replace(',', sep);
        let (table, mut doc) = import(kind, &raw);
        doc.edit(Edit::text(Side::Target, 0, 6, String::new()), false)
            .unwrap();
        let cleared = export(&table, &mut doc);
        assert_eq!(cleared["content"], raw.replace("OldOne", ""));

        let (table, mut doc) = import(kind, cleared["content"].as_str().unwrap());
        let before = doc.step_id();
        type_at(&mut doc, 0, "NewOne\n\n");
        let after = doc.step_id();
        let expected = raw.replace("OldOne", "NewOne");
        assert_eq!(export(&table, &mut doc)["content"], expected);
        assert_eq!(
            query(&mut doc, r#"{"op":"slots"}"#)["units"],
            json!([[[0, 2], [0, 6]], [[4, 6], [8, 14]]])
        );
        assert_eq!(query(&mut doc, r#"{"op":"pairing"}"#)["together"], true);
        doc.undo().unwrap();
        assert_eq!(
            query(&mut doc, r#"{"op":"text","side":"target"}"#),
            "NewOne\nOldTwo"
        );
        assert_eq!(doc.unit_stats().linked, 1);
        doc.undo_to(before).unwrap();
        assert_eq!(export(&table, &mut doc), cleared);
        doc.redo_to(after).unwrap();
        assert_eq!(export(&table, &mut doc)["content"], expected);

        let mut restored = ManuscriptSession::from_v8_state(
            "22222222222222222222222222222222",
            "甲一\n\n乙二",
            "NewOne\n\nOldTwo",
            &doc.save_state_json(false).unwrap(),
        )
        .unwrap();
        assert_eq!(export(&table, &mut restored)["content"], expected);
    }
}

#[test]
fn ordinary_prefix_and_internal_line_breaks_stay_in_the_original_cell() {
    let raw = "source,target\n甲,\n乙,OldTwo\n";
    let (table, mut doc) = import("csv", raw);
    type_at(&mut doc, 0, "A ");
    assert_eq!(
        export(&table, &mut doc)["content"],
        raw.replace("OldTwo", "A OldTwo")
    );
    type_at(&mut doc, 5, "\n\n");
    assert_eq!(
        export(&table, &mut doc)["content"],
        raw.replace("OldTwo", "\"A Old\n\nTwo\"")
    );
}

#[test]
fn typing_after_an_existing_cell_fills_middle_and_trailing_gaps() {
    for tail in ["", "丙,Three\n"] {
        let raw = format!("source,target\n甲,One\n乙,\n{tail}");
        let (table, mut doc) = import("csv", &raw);
        type_at(&mut doc, 3, "\n\n🌙Two");
        assert_eq!(
            export(&table, &mut doc)["content"],
            raw.replace("乙,", "乙,🌙Two")
        );
    }
}

#[test]
fn consecutive_vacancies_require_the_whole_run_and_preserve_the_confirmed_neighbour() {
    let raw = "source,target\n甲,\n乙,\n丙,Three\n";
    let (table, mut doc) = import("csv", raw);
    let id = query(&mut doc, r#"{"op":"memory"}"#)[2]["id"].clone();
    doc.request_json(&json!({"op":"approve","ids":[id],"direction":"zh-en"}).to_string())
        .unwrap();
    type_at(&mut doc, 0, "A\n\n");
    assert_eq!(
        query(&mut doc, r#"{"op":"slots"}"#)["units"],
        json!([[[6, 7], [3, 8]]])
    );
    type_at(&mut doc, 3, "B\n\n");
    assert_eq!(
        export(&table, &mut doc)["content"],
        "source,target\n甲,A\n乙,B\n丙,Three\n"
    );
    let memory = query(&mut doc, r#"{"op":"memory"}"#);
    assert_eq!(memory[2]["id"], id);
    assert_eq!(memory[2]["confirmed"], "zh-en");
    assert!(memory[0]["confirmed"].is_null());
    assert!(memory[1]["confirmed"].is_null());
}

#[test]
fn inserted_paragraph_uses_the_same_ownership_for_subtitles_and_json() {
    for (kind, raw) in [
        ("json", r#"{"one":"甲","two":"乙"}"#),
        (
            "srt",
            "1\n00:00:01,000 --> 00:00:02,000\n甲\n\n2\n00:00:03,000 --> 00:00:04,000\n乙\n",
        ),
    ] {
        let (table, mut doc) = import(kind, raw);
        doc.mark(Some(vec![[3, 4]]), None).unwrap();
        doc.land([3, 4], "乙", "Two", false).unwrap().unwrap();
        doc.edit(Edit::text(Side::Target, 0, 0, "One\n\n".into()), false)
            .unwrap();
        assert_eq!(
            export(&table, &mut doc)["content"],
            raw.replace('甲', "One").replace('乙', "Two")
        );
    }
}

#[test]
fn clearing_all_cells_leaves_no_anchor_for_implicit_pairing() {
    let (table, mut doc) = import("csv", "source,target\n甲,One\n乙,Two\n");
    doc.edit(Edit::text(Side::Target, 0, 8, String::new()), false)
        .unwrap();
    assert_eq!(
        export(&table, &mut doc)["content"],
        "source,target\n甲,\n乙,\n"
    );
    type_at(&mut doc, 0, "A\n\nB");
    assert_eq!(doc.unit_stats().linked, 0);
    doc.request_json(r#"{"op":"confirm_order"}"#).unwrap();
    assert_eq!(
        export(&table, &mut doc)["content"],
        "source,target\n甲,A\n乙,B\n"
    );
}

#[test]
fn cleared_import_stays_empty_through_history_save_and_reimport() {
    for (kind, raw, expected) in [
        (
            "csv",
            "id,source,target\r\n1,今汐,Old\r\n",
            "id,source,target\r\n1,今汐,\r\n",
        ),
        (
            "tsv",
            "id\tsource\ttarget\n1\t今汐\t\"Old\"",
            "id\tsource\ttarget\n1\t今汐\t\"\"",
        ),
    ] {
        let (table, mut doc) = import(kind, raw);
        doc.edit(Edit::text(Side::Target, 0, 3, String::new()), false)
            .unwrap();
        assert_eq!(export(&table, &mut doc)["content"], expected);
        doc.undo().unwrap();
        assert_eq!(export(&table, &mut doc)["content"], raw);
        doc.redo().unwrap();

        for omitted in [false, true] {
            if omitted {
                doc.request_json(
                    r#"{"op":"align","action":"omit","pairs":[{"source":{"start":0,"end":2}}]}"#,
                )
                .unwrap();
            }
            // Reopen the manuscript state carried by a v8 workfile.
            let state: Value = serde_json::from_str(&doc.save_state_json(false).unwrap()).unwrap();
            let input = json!({"op":"open","key":"22222222222222222222222222222222",
                "source":"今汐","target":"","state":state});
            let mut restored = ManuscriptSession::open_json(&input.to_string()).unwrap();
            assert_eq!(restored.overview().omitted, usize::from(omitted));
            let out = export(&table, &mut restored);
            assert_eq!(out["content"], expected);
            assert_eq!(out["exported_count"], 0);
            assert_eq!(out["untranslated_count"], 1);

            let (_, mut fresh) = import(kind, out["content"].as_str().unwrap());
            let plan = query(&mut fresh, r#"{"op":"plan"}"#);
            assert_eq!(plan["done"], json!([]));
            assert_eq!(plan["pending"][0]["start"], 0);
            assert_eq!(plan["pending"][0]["end"], 2);
        }
    }
}

#[test]
fn clearing_one_cell_preserves_mixed_rows_and_non_target_bytes() {
    let raw = concat!(
        "\u{feff}id,source,target,note\r\n",
        "1,甲,\"Old\",\"a,\"\"b\"\"\"\n",
        "2, ,Keep,ignored\r\n\r\n",
        "3,乙,\"  Yes  \",extra\n",
        "4,丙,\"\",empty\r\n",
        "5,丁,   ,spaces\n",
        "6,戊"
    );
    let (table, mut doc) = import("csv", raw);
    doc.edit(Edit::text(Side::Target, 0, 3, String::new()), false)
        .unwrap();
    let out = export(&table, &mut doc);
    assert_eq!(out["content"], raw.replace("Old", ""));
    assert_eq!(out["exported_count"], 1);
    assert_eq!(out["untranslated_count"], 4);
}

#[test]
fn target_index_at_header_width_is_out_of_bounds() {
    let request =
        json!({"kind":"csv","raw":"id,source\n1,甲,extra\n","columns":{"source":1,"target":2}});
    let error = FormatsDocument::open(&request.to_string()).err().unwrap();
    assert_eq!(error.code, "structured_invalid_csv");
}
