//! The portable fixture is the Windows → Web round trip in translation-memory-v1.test.mjs.
use serde_json::{Value, json};
use wuwaterm_text_kernel::tm::*;

const GOLDEN: &str = include_str!("tm-v1.json");
const STAMP: &str = "2026-11-27T00:00:00Z";

fn reply(request: Value) -> Value {
    serde_json::from_str(&dispatch(&request.to_string())).unwrap()
}

fn data(request: Value) -> Value {
    let mut response = reply(request);
    assert_eq!(response["ok"], true, "{response}");
    response["data"].take()
}

fn entry(source: &str, target: &str) -> Value {
    json!({
        "direction":"en", "source_text": source, "target_text": target,
        "prev_source_hash":null, "next_source_hash":null, "origin":"human_confirmed",
        "terms_db_revision":"r1", "game_version":null, "note":"", "use_count":1,
        "created_at":STAMP, "updated_at":STAMP
    })
}

fn file(entries: Value) -> Value {
    json!({"format":FORMAT, "schema_version":1, "exported_at":STAMP, "entries":entries})
}

#[test]
fn portable_bytes_and_dispatch_round_trip() {
    let parsed = data(json!({"op":"parse","raw":GOLDEN}));
    assert_eq!(
        parsed["entries"][0]["prev_source_hash"],
        source_hash("前置段落")
    );
    assert_eq!(data(json!({"op":"format","file":parsed})), GOLDEN);
    assert_eq!(context_hash(Some("   ")), None);
    assert_ne!(source_hash(" A"), source_hash("a"));
    assert_eq!(numeric_mask("09鸣2３"), "\0鸣\0３");
    assert_eq!(
        normalize_source("  Straße\tẞ\r\nΟΣ ς İ ı ﬃ Ꭰꭰ "),
        "Straße ẞ ΟΣ ς İ ı ﬃ Ꭰꭰ"
    );
    assert_eq!(
        data(json!({"op":"identity","entry":entry("A","B")})),
        format!("en\0{}\0\0\0B", source_hash("A"))
    );
}

#[test]
fn round_trip_keeps_the_preferred_translation_on_an_exact_context_tie() {
    let mut z = entry("甲", "Z");
    z["prev_source_hash"] = json!(source_hash("before"));
    let mut a = z.clone();
    a["target_text"] = json!("A");
    let original = file(json!([z, a]));
    let raw = data(json!({"op":"format","file":original}));
    let restored = data(json!({"op":"parse","raw":raw}));
    assert_eq!(restored, original);
    let hits = data(
        json!({"op":"lookup","entries":restored["entries"],"queries":[{
            "direction":"en","source":"甲","prev_source":"before","current_terms_db_revision":"r1","limit":1
        }]}),
    );
    assert_eq!(hits[0][0]["match_kind"], "context_exact");
    assert_eq!(hits[0][0]["freshness"], "verified_fresh");
    assert_eq!(hits[0][0]["entry_index"], 0);
    assert_eq!(restored["entries"][0]["target_text"], "Z");
}

#[test]
fn strict_json_faults_are_content_free_and_stable() {
    for (raw, code) in [
        (r#"{"a":1,"\u0061":2}"#, "tm_duplicate_key"),
        (r#"{"a":[{"__proto__":null}]}"#, "tm_forbidden_key"),
        (r#"{"construct\u006fr":0}"#, "tm_forbidden_key"),
        (r#"{"prototype":0}"#, "tm_forbidden_key"),
        (r#"{"x":"a\u0000b"}"#, "tm_nul"),
        (r#"{"x":"\ud800"}"#, "tm_surrogate"),
        (r#"{"x":"\udfff"}"#, "tm_surrogate"),
        (r#"{"x":NaN}"#, "tm_non_finite"),
        (r#"{"x":Infinity}"#, "tm_non_finite"),
        (r#"{"x":-Infinity}"#, "tm_non_finite"),
        (r#"{"x":1e400}"#, "tm_non_finite"),
        ("[[[[[[[[[{}]]]]]]]]]", "tm_invalid_content"),
        ("{} trailing", "tm_not_json"),
        ("\u{feff}{}", "tm_not_json"),
        ("{\"x\":\"a\u{1}b\"}", "tm_not_json"),
    ] {
        assert_eq!(parse_tm_file(raw.as_bytes()).unwrap_err(), code, "{raw}");
    }
    assert_eq!(parse_tm_file(&[0xff]).unwrap_err(), "tm_not_json");
    assert_eq!(
        reply(json!({"op":"parse","raw":r#"{"private":1,"private":2}"#})),
        json!({"ok":false,"error":{"code":"tm_duplicate_key"}})
    );
}

#[test]
fn closed_schema_and_scalar_bounds() {
    let e = entry("🌊", "wave");
    for (key, value) in [
        ("direction", json!("fr")),
        ("direction", json!({"en":null})),
        ("unknown", Value::Null),
        ("note", json!("🌊".repeat(161))),
        ("note", json!("\u{7}")),
        ("source_text", json!(" ")),
        ("target_text", json!("a".repeat(2001))),
        ("game_version", json!("")),
        ("terms_db_revision", json!("a".repeat(129))),
        ("prev_source_hash", json!("A".repeat(64))),
        ("use_count", json!(2147483648u32)),
        ("use_count", json!(true)),
        ("created_at", json!("2026-02-29T00:00:00Z")),
        ("updated_at", json!("2024-02-29T00:00:01.1111111111Z")),
    ] {
        let mut bad = e.clone();
        bad[key] = value;
        assert_eq!(
            parse_tm_file(file(json!([bad])).to_string().as_bytes()).unwrap_err(),
            "tm_invalid_content",
            "{key}"
        );
    }
    let mut missing = e.clone();
    missing.as_object_mut().unwrap().remove("game_version");
    for list in [json!([missing]), json!([e, e])] {
        assert_eq!(
            parse_tm_file(file(list).to_string().as_bytes()).unwrap_err(),
            "tm_invalid_content"
        );
    }
    assert_eq!(
        parse_tm_file(GOLDEN.replace("human_confirmed", "machine").as_bytes()).unwrap_err(),
        "tm_unconfirmed_origin"
    );
    let many = file(Value::Array(vec![e; MAX_ENTRIES + 1]));
    assert_eq!(
        parse_tm_file(many.to_string().as_bytes()).unwrap_err(),
        "tm_too_many_entries"
    );
}

#[test]
fn byte_cap_applies_to_input_and_canonical_output_including_lf() {
    let mut bytes = GOLDEN.as_bytes().to_vec();
    bytes.resize(MAX_BYTES, b' ');
    assert!(parse_tm_file(&bytes).is_ok());
    bytes.push(b' ');
    assert_eq!(parse_tm_file(&bytes).unwrap_err(), "tm_too_large");

    let mut tm = parse_tm_file(GOLDEN.as_bytes()).unwrap();
    // Keep room in the notes to fill the last few bytes exactly.
    let mut row = tm.entries.remove(0);
    row.source_text = "🌊".repeat(2000);
    row.note.clear();
    tm.entries = (0..506)
        .map(|i| {
            row.target_text = format!("{}{i:04}", "🌊".repeat(1996));
            row.clone()
        })
        .collect();
    let len = serde_json::to_string_pretty(&tm).unwrap().len() + 1;
    assert!(len <= MAX_BYTES);
    let mut left = MAX_BYTES - len;
    for item in &mut tm.entries {
        let n = left.min(155);
        item.note.push_str(&"a".repeat(n));
        left -= n;
    }
    assert_eq!(left, 0);
    let exact = format_tm_file(tm).unwrap();
    assert_eq!(exact.len(), MAX_BYTES);
    let mut too_big = parse_tm_file(exact.as_bytes()).unwrap();
    too_big.entries[0].note.push('a');
    assert_eq!(format_tm_file(too_big).unwrap_err(), "tm_too_large");
}

#[test]
fn merging_keeps_one_witness_and_is_idempotent() {
    let mut game = entry("甲", "A");
    game["terms_db_revision"] = Value::Null;
    game["game_version"] = json!("3");
    game["note"] = json!("local");
    let mut rev = entry("甲", "A");
    rev["origin"] = json!("imported_confirmed");
    rev["use_count"] = json!(42);
    rev["note"] = json!("remote");
    rev["created_at"] = json!("2026-11-26T23:59:59.99Z");
    rev["updated_at"] = json!("2026-11-27T00:00:00.000000001Z");
    for (local, incoming) in [(&game, &rev), (&rev, &game)] {
        let merged = data(json!({"op":"merge_pair","existing":local,"incoming":incoming}));
        assert_eq!(merged["terms_db_revision"], "r1");
        assert_eq!(merged["game_version"], Value::Null);
        assert_eq!(merged["origin"], "human_confirmed");
        assert_eq!(merged["use_count"], 42);
        assert_eq!(merged["created_at"], rev["created_at"]);
        assert_eq!(merged["updated_at"], rev["updated_at"]);
        assert_eq!(merged["note"], local["note"]);
    }
    let mut other = rev.clone();
    other["terms_db_revision"] = json!("r2");
    other["game_version"] = json!("4");
    let merge =
        |file: &Value, batch: Value| data(json!({"op":"merge","file":file,"incoming":batch}));
    let batch = json!([rev, other, entry("甲", "B")]);
    let once = merge(&file(json!([game])), batch.clone());
    assert_eq!(once["entries"].as_array().unwrap().len(), 2);
    assert_eq!(once["entries"][0]["game_version"], Value::Null);
    assert_eq!(merge(&once, batch), once);
    rev["game_version"] = json!("3");
    assert_eq!(
        merge(&once, json!([rev]))["entries"][0]["game_version"],
        "3"
    );
}

#[test]
fn confirmation_is_explicit_and_preserves_omitted_fields() {
    let mut c = json!({"direction":"en","source_text":"甲","target_text":"A","prev_source":"first",
        "terms_db_revision":"r1","game_version":"3","note":"  keep  "});
    let confirm =
        |f: &Value, c: &Value| data(json!({"op":"confirm","candidate":c,"file":f,"stamp":STAMP}));
    let first = confirm(&file(json!([])), &c);
    assert_eq!(
        first["entries"][0]["prev_source_hash"],
        source_hash("first")
    );
    c = json!({"direction":"en","source_text":"甲","target_text":"A","prev_source":"first","origin":"imported_confirmed"});
    let second = confirm(&first, &c);
    assert_eq!(second["entries"][0]["note"], "keep");
    assert_eq!(second["entries"][0]["origin"], "human_confirmed");
    assert_eq!(second["entries"][0]["game_version"], "3");
    assert_eq!(second["entries"][0]["use_count"], 2);
    c["game_version"] = json!("3");
    assert_eq!(
        confirm(&second, &c)["entries"][0]["terms_db_revision"],
        "r1"
    );
    c["game_version"] = json!("4");
    assert_eq!(
        confirm(&second, &c)["entries"][0]["terms_db_revision"],
        Value::Null
    );
    c.as_object_mut().unwrap().remove("game_version");
    c["terms_db_revision"] = json!("r2");
    let changed = confirm(&second, &c);
    assert_eq!(changed["entries"][0]["game_version"], Value::Null);
    c["terms_db_revision"] = Value::Null;
    assert_eq!(
        confirm(&second, &c)["entries"][0]["terms_db_revision"],
        Value::Null
    );
    c["origin"] = json!("machine");
    assert_eq!(
        reply(json!({"op":"confirm_entry","candidate":c,"stamp":STAMP}))["error"]["code"],
        "tm_unconfirmed_origin"
    );
}

#[test]
fn confirmation_updates_only_the_exact_translation_and_both_neighbors() {
    let mut exact = entry("甲", "A");
    exact["prev_source_hash"] = json!(source_hash("before"));
    exact["next_source_hash"] = json!(source_hash("after"));
    let mut other_target = exact.clone();
    other_target["target_text"] = json!("B");
    let mut other_prev = exact.clone();
    other_prev["prev_source_hash"] = Value::Null;
    let mut other_next = exact.clone();
    other_next["next_source_hash"] = Value::Null;
    let mut expected = file(json!([other_target, other_prev, other_next, exact]));
    let result = data(
        json!({"op":"confirm","file":expected,"stamp":STAMP,"candidate":{
            "direction":"en","source_text":"甲","target_text":"A",
            "prev_source":"before","next_source":"after"
        }}),
    );
    expected["entries"][3]["use_count"] = json!(2);
    assert_eq!(result, expected);
}

#[test]
fn exact_context_needs_both_sides_and_all_stale_reasons_survive() {
    let mut ice = entry("Hit 2", "甲");
    ice["prev_source_hash"] = json!(source_hash("before"));
    let mut exact = entry("Hit 2", "乙");
    exact["game_version"] = json!("3");
    let mut numeric = entry("Hit 3", "丙");
    numeric["terms_db_revision"] = Value::Null;
    numeric["use_count"] = json!(300);
    let mut normalized = entry(" Hit\t2 ", "丁");
    normalized["terms_db_revision"] = json!("r2");
    let mut q = json!({"direction":"en","source":"Hit 2","prev_source":"before","current_terms_db_revision":"r1"});
    let mut queries = vec![q.clone()];
    for side in ["prev_unhashable", "next_unhashable"] {
        let mut partial = q.clone();
        partial[side] = json!(true);
        queries.push(partial);
    }
    for next in ["other".to_owned(), "x".repeat(2001)] {
        q["next_source"] = json!(next);
        queries.push(q.clone());
    }
    let hits =
        data(json!({"op":"lookup","entries":[normalized,numeric,exact,ice],"queries":queries}));
    let first = hits[0].as_array().unwrap();
    assert_eq!(
        first
            .iter()
            .map(|v| v["match_kind"].as_str().unwrap())
            .collect::<Vec<_>>(),
        [
            "context_exact",
            "exact",
            "numeric_variant",
            "normalized_exact"
        ]
    );
    assert_eq!(first[0]["freshness"], "verified_fresh");
    assert_eq!(first[0]["needs_recheck"], false);
    assert_eq!(first[1]["freshness"], "provenance_unknown");
    assert_eq!(first[2]["freshness"], "known_stale");
    assert_eq!(
        first[2]["stale_reasons"],
        json!(["numeric_changed", "provenance_unknown"])
    );
    assert_eq!(first[3]["stale_reasons"], json!(["terms_revision_changed"]));
    for group in &hits.as_array().unwrap()[1..] {
        assert_eq!(group[0]["match_kind"], "exact");
    }
}

#[test]
fn lookup_at_limit_reports_game_drift_and_few_shot_prioritizes_current_examples() {
    let mut old = entry("甲", "old");
    old["game_version"] = json!("3.7");
    old["use_count"] = json!(10);
    let mut current = entry("甲", "current");
    current["game_version"] = json!("3.8");
    let entries = json!([entry("甲", "unknown"), current, old]);
    let mut query = json!({"direction":"en","source":"甲","current_terms_db_revision":"r1",
        "current_game_version":"3.8","limit":3});

    // All three hits fit. Lookup retains usage order and flags stale evidence.
    let hits = data(json!({"op":"lookup","entries":entries,"queries":[query]}));
    let hits = hits[0].as_array().unwrap();
    assert_eq!(hits.len(), 3);
    assert_eq!(hits[0]["entry_index"], 2);
    assert_eq!(hits[0]["freshness"], "known_stale");
    assert_eq!(hits[0]["stale_reasons"], json!(["game_version_changed"]));
    assert_eq!(hits[0]["needs_recheck"], true);
    assert_eq!(hits[1]["freshness"], "provenance_unknown");
    assert_eq!(hits[2]["freshness"], "verified_fresh");

    // Only the current and unknown versions are eligible, in that order.
    let refs = |q: &Value| data(json!({"op":"few_shot","entries":entries,"queries":[q]}));
    let all = refs(&query);
    assert_eq!(all[0].as_array().unwrap().len(), 2);
    assert_eq!(all[0][0]["target"], "current");
    assert_eq!(all[0][1]["target"], "unknown");
    query["limit"] = json!(1);
    assert_eq!(refs(&query), json!([[all[0][0]]]));
}

#[test]
fn only_few_shot_similarity_folds_case() {
    let entries = json!([entry("HIT 2", "甲"), entry("Straße ẞ ΟΣ ς İ ı ﬃ Ꭰꭰ", "乙")]);
    let queries = json!([
        {"direction":"en","source":"Hit 2"},
        {"direction":"en","source":"strasse ss οσ σ i\u{307} ı ffi ᎠᎠ"}
    ]);
    assert_eq!(
        data(json!({"op":"lookup","entries":entries,"queries":queries})),
        json!([[], []])
    );
    let refs = data(
        json!({"op":"few_shot","entries":entries,"queries":queries,"config":{"min_score":1.0}}),
    );
    for (i, target) in ["甲", "乙"].iter().enumerate() {
        assert_eq!(refs[i][0]["match_kind"], "similar");
        assert_eq!(refs[i][0]["target"], *target);
    }
}

#[test]
fn few_shot_batches_preserve_positions_and_do_not_leak_hits_between_chunks() {
    // Exercise two full 32-query chunks and one partial chunk.
    let mut queries: Vec<_> = (0..65)
        .map(|i| {
            let source: String = (0..2000)
                .map(|j| char::from_u32(0x20000 + i * 2000 + j).unwrap())
                .collect();
            json!({"direction":"en","source":source})
        })
        .collect();
    for i in [0, 31, 33, 64] {
        queries[i]["source"] = json!("STRASSE");
    }
    let empty = data(json!({"op":"few_shot","entries":[],"queries":queries}));
    assert_eq!(empty, Value::Array(vec![json!([]); queries.len()]));
    let hits = data(json!({"op":"few_shot","entries":[entry("Straße","甲")],"queries":queries}));
    assert_eq!(hits.as_array().unwrap().len(), queries.len());
    for (i, q) in queries.iter().enumerate() {
        if q["source"] == "STRASSE" {
            assert_eq!(hits[i][0]["target"], "甲");
        } else {
            assert_eq!(hits[i], json!([]));
        }
    }
}

#[test]
fn jaccard_threshold_is_inclusive_and_ties_use_original_order() {
    // Unique bigrams and trigrams give 7/20 for abcdecde and 7/21 for abcdexy.
    let entries = json!([
        entry("ABCDECDE", "乙"),
        entry("abcdecde", "甲"),
        entry("abcdexy", "丙")
    ]);
    let mut req = json!({"op":"few_shot","entries":entries,"queries":[{"source":"abcdefghij","direction":"en"}]});
    let default = data(req.clone());
    assert_eq!(default[0].as_array().unwrap().len(), 2);
    assert_eq!(default[0][0]["target"], "乙");
    assert_eq!(default[0][0]["match_kind"], "similar");
    req["config"] = json!({"min_score":0.3});
    assert_eq!(data(req)[0][2]["target"], "丙");
}

#[test]
fn references_filter_drift_deduplicate_and_budget_original_scalars() {
    let mut stale = entry("Straße 4", "old");
    stale["terms_db_revision"] = json!("r0");
    let mut opposite = entry("Straße 4", "wrong direction");
    opposite["direction"] = json!("zh");
    let mut req = json!({"op":"few_shot","queries":[{"source":"Straße 4","direction":"en","current_terms_db_revision":"r1"}],
        "entries":[stale,opposite,entry("Straße 4","🌊"),entry("STRASSE 4","🌊"),entry("Straße 2","B"),
            entry("Straße 4",&"X".repeat(401))]});
    let hits = data(req.clone());
    assert_eq!(hits[0].as_array().unwrap().len(), 2);
    assert_eq!(hits[0][0]["match_kind"], "normalized");
    assert_eq!(hits[0][1]["match_kind"], "masked");
    req["config"] = json!({"max_total_scalars":9});
    assert_eq!(data(req)[0].as_array().unwrap().len(), 1);

    let s = "🌊".repeat(400);
    let hits = data(
        json!({"op":"few_shot","entries":[entry(&s,&"a".repeat(400)),
        entry(&s,"x"),entry(&s,"y")],"queries":[{"source":s,"direction":"en"}]}),
    );
    assert_eq!(hits[0].as_array().unwrap().len(), 1);
    let exact = data(
        json!({"op":"few_shot","entries":[entry(&s,&"a".repeat(399)),
        entry(&s,"x"),entry(&s,"y")],"queries":[{"source":s,"direction":"en"}]}),
    );
    assert_eq!(exact[0].as_array().unwrap().len(), 2);
}

#[test]
fn portable_header_requires_a_supported_version_and_a_real_utc_instant() {
    let mut f = file(json!([]));
    f["exported_at"] = json!("2024-02-29T23:59:59Z");
    parse_tm_file(f.to_string().as_bytes()).unwrap();
    for stamp in [
        "2024-02-29T23:59:5Z",
        "2024-02-29T23:59:590Z",
        "2024-00-01T00:00:00Z",
        "2024-13-01T00:00:00Z",
        "2024-02-29T24:00:00Z",
    ] {
        f["exported_at"] = json!(stamp);
        assert_eq!(
            parse_tm_file(f.to_string().as_bytes()).unwrap_err(),
            "tm_invalid_content",
            "{stamp}"
        );
    }
    f["exported_at"] = json!(STAMP);
    f["schema_version"] = json!(2);
    assert_eq!(
        parse_tm_file(f.to_string().as_bytes()).unwrap_err(),
        "tm_invalid_content"
    );
}

#[test]
fn invalid_lookup_or_confirmation_fields_fail_independently() {
    for (key, value) in [("source", " "), ("current_terms_db_revision", "")] {
        let mut query = json!({"direction":"en","source":"甲"});
        query[key] = json!(value);
        let result = reply(json!({"op":"lookup","entries":[],"queries":[query]}));
        assert_eq!(result["error"]["code"], "tm_invalid_content", "{key}");
    }
    for (key, value) in [
        ("source_text", json!("")),
        ("target_text", json!(" ")),
        ("next_source", json!("乙".repeat(2001))),
    ] {
        let mut candidate = json!({"direction":"en","source_text":"甲","target_text":"A"});
        candidate[key] = value;
        let result = reply(json!({"op":"confirm_entry","candidate":candidate,"stamp":STAMP}));
        assert_eq!(result["error"]["code"], "tm_invalid_content", "{key}");
    }
}
