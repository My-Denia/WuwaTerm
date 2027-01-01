use serde_json::{Value, json};
use wuwaterm_text_kernel::formats::FormatsDocument;
use wuwaterm_text_kernel::manuscript::{Edit, ManuscriptSession, Side};

fn import(kind: &str, raw: &str) -> (FormatsDocument, ManuscriptSession) {
    let table = FormatsDocument::open(&json!({"kind":kind,"raw":raw}).to_string()).unwrap();
    let data = table.parse_data();
    let input = json!({
        "op":"open", "key":"11111111111111111111111111111111",
        "source":data.source, "target":data.target, "alignments":data.alignments,
        "units":(!data.cell_pairs.is_empty()).then_some(data.cell_pairs)
    });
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
