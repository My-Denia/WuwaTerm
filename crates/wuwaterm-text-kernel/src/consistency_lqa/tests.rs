use super::*;
use crate::anchor::anchor_extract_v1_json;
use serde_json::Value;

fn review_fixture() -> Value {
    serde_json::from_str(include_str!(
        "../../../../contracts/consistency-lqa-v1/cases.json"
    ))
    .unwrap()
}

#[test]
fn review_contracts() {
    let fixture = review_fixture();
    assert_eq!(fixture["version"], crate::CONSISTENCY_LQA_VERSION);
    for case in fixture["cases"].as_array().unwrap() {
        let run: fn(&str) -> String = match case["method"].as_str().unwrap() {
            "anchorExtract" => anchor_extract_v1_json,
            "lqaScan" => lqa_scan_v1_json,
            "lqaPlan" => lqa_plan_v1_json,
            _ => panic!("unknown method"),
        };
        let result: Value = serde_json::from_str(&run(&case["request"].to_string())).unwrap();
        assert_eq!(result, case["expected"], "{}", case["name"]);
    }
}

#[test]
fn established_renderings() {
    let fixture: Value = serde_json::from_str(include_str!(
        "../../../../contracts/established-renderings-v1.json"
    ))
    .unwrap();
    let review = review_fixture();
    let established = fixture["cases"].as_array().unwrap();
    let extra = review["anchor_cases"].as_array().unwrap();
    for case in established.iter().chain(extra) {
        let mut input = case.clone();
        input.as_object_mut().unwrap().retain(|k, _| {
            matches!(
                k.as_str(),
                "source_text" | "target_text" | "official_pairs" | "already_established"
            )
        });
        let result: Value = serde_json::from_str(&anchor_extract_v1_json(
            &json!({"segments":[input]}).to_string(),
        ))
        .unwrap();
        let item = &result["data"][0];
        assert_eq!(item["renderings"], case["expected"], "{}", case["name"]);
        assert_eq!(
            &item["bounded"],
            case.get("bounded_expected").unwrap_or(&case["expected"]),
            "{}",
            case["name"]
        );
    }
}

#[test]
fn matching_scope_filters_before_classifying_and_never_widens_an_explicit_list() {
    let segments: Vec<_> = [
        "category",
        "CAT!",
        "cat①",
        "cat's",
        "ｃａｔ",
        "café",
        "New  York",
        "共鸣者们",
        "🐾cat",
        "cat-1",
    ]
    .map(|s| json!({"source":s, "target":"甲", "protected":true}))
    .into();
    let snapshot = json!({"direction":"zh", "segments":segments});
    let session = LqaSession::open(&snapshot.to_string()).unwrap();
    let plan = |source: &str, scope: Value| {
        let mut req = json!({"source":source, "replacement":"乙", "segment_indices":scope});
        let cached: Value = serde_json::from_str(&session.plan_json(&req.to_string())).unwrap();
        req["snapshot"] = snapshot.clone();
        let plain: Value = serde_json::from_str(&lqa_plan_v1_json(&req.to_string())).unwrap();
        assert_eq!(cached, plain);
        cached
    };
    for (source, scope, indices) in [
        (" cat ", json!("matching"), vec![1, 2, 8]),
        ("CAFÉ", json!("matching"), vec![]),
        ("New York", json!("matching"), vec![]),
        ("共鸣者", json!("matching"), vec![7]),
        ("cat", json!([1, 0, 1]), vec![0, 1]),
        ("cat", json!([]), vec![]),
    ] {
        let skipped = indices
            .into_iter()
            .map(|i| json!({"segment_index":i,"reason":"protected"}))
            .collect::<Vec<_>>();
        assert_eq!(
            plan(source, scope),
            json!({"ok":true, "data":{"truncated":false,"patches":[],"skipped":skipped}})
        );
    }
    for bad in [Value::Null, json!(1), json!("all")] {
        assert_eq!(plan("cat", bad)["error"]["code"], "invalid_request");
    }
    assert_eq!(plan("cat", json!([10]))["error"]["code"], "invalid_index");
}

#[test]
fn long_manuscript_past_512_segments_scans_and_plans_completely() {
    let mut segments: Vec<Value> = (0..10_000)
        .map(|i| {
            let target = if i == 0 {
                "Hsin: Line 0.".to_string()
            } else {
                format!("Heart: Line {i}.")
            };
            let mut seg = json!({"source": format!("心：第{i}句。"), "target": target});
            if i == 600 {
                seg["protected"] = json!(true);
            }
            seg
        })
        .collect();
    segments[700] = json!({"source": "秧秧：第700句。", "target": "Yanyang: Line 700."});

    let doc = json!({
        "direction": "en",
        "terms": [{"direction": "en", "source": "秧秧", "target": "Yangyang", "kind": "prefer"}],
        "segments": &segments
    });
    let doc_json = doc.to_string();
    let scan: Value = serde_json::from_str(&lqa_scan_v1_json(&doc_json)).unwrap();
    assert_eq!(scan["ok"], true);
    assert_eq!(scan["data"]["truncated"], false);
    assert_eq!(scan["data"]["variants"]["心"]["heart"]["count"], 9998);
    assert_eq!(scan["data"]["variants"]["心"]["hsin"]["count"], 1);
    assert_eq!(scan["data"]["drifts"]["0"], json!([700]));

    let plan_req = json!({
        "snapshot": &doc,
        "source": "心",
        "replacement": "Hsin",
        "segment_indices": [0, 512, 600, 999]
    });
    let plan: Value = serde_json::from_str(&lqa_plan_v1_json(&plan_req.to_string())).unwrap();
    assert_eq!(plan["ok"], true);
    assert_eq!(plan["data"]["truncated"], false);
    let patched: Vec<u64> = plan["data"]["patches"]
        .as_array()
        .unwrap()
        .iter()
        .map(|p| p["segment_index"].as_u64().unwrap())
        .collect();
    assert_eq!(patched, vec![512, 999]);
    assert_eq!(
        plan["data"]["skipped"],
        json!([
            {"segment_index": 0, "reason": "already_matches"},
            {"segment_index": 600, "reason": "protected"}
        ])
    );

    let session = LqaSession::open(&doc_json).expect("session opens past 512 segments");
    let sess_plan: Value = serde_json::from_str(
        &session.plan_json(
            &json!({"source": "心", "replacement": "Hsin", "segment_indices": [0, 512, 600, 999]})
                .to_string(),
        ),
    )
    .unwrap();
    assert_eq!(sess_plan, plan);

    let anchor_segments: Vec<Value> = segments
        .iter()
        .map(|s| json!({"source_text": s["source"], "target_text": s["target"]}))
        .collect();
    let anchors: Value = serde_json::from_str(&anchor_extract_v1_json(
        &json!({"segments": anchor_segments}).to_string(),
    ))
    .unwrap();
    assert_eq!(anchors["ok"], true);
    assert_eq!(anchors["data"].as_array().unwrap().len(), 10_000);
    assert_eq!(anchors["data"][999]["renderings"], json!([["心", "Heart"]]));
}

#[test]
fn oversized_scan_disables_planning_even_without_client_flag() {
    let segment = json!({"source":"心：来了。","target":"Heart: Here."});
    let mut doc = json!({"direction":"en","segments":vec![segment;SEGMENTS+1]});
    doc["segments"][1]["target"] = json!("Hsin: Here.");
    let req = json!({"snapshot":doc,"source":"心","replacement":"Hsin","segment_indices":[0]});
    let result: Value = serde_json::from_str(&lqa_plan_v1_json(&req.to_string())).unwrap();
    assert_eq!(
        result["data"],
        json!({"truncated":true,"patches":[],"skipped":[{"segment_index":0,"reason":"truncated"}]})
    );
}

#[test]
fn planner_hit_budget_is_batch_wide_and_discards_prior_patches() {
    // Each target alone stays below RAW_HITS (~2.55M overlapping matches), while
    // two segments together cross RAW_HITS. Official suffixes hit inside one
    // ASCII word, so even boundary-rejected hits must consume the budget.
    let official_pairs: Vec<Value> = (1..=128)
        .map(|k| json!([format!("甲{k}"), "x".repeat(k)]))
        .collect();
    let text = format!("Heart: {}", "x".repeat(20_000));
    let segment = json!({"source":"心：你好。","target":text});
    let mut req = json!({
        "snapshot": {
            "direction": "en",
            "official_pairs": official_pairs,
            "segments": [segment, segment, {"source":"心：你好。","target":"Hsin: Hi."}]
        },
        "source": "心", "replacement": "Hsin", "segment_indices": [0]
    });
    let single: Value = serde_json::from_str(&lqa_plan_v1_json(&req.to_string())).unwrap();
    assert_eq!(single["data"]["patches"][0]["expected_slice"], "Heart");
    req["segment_indices"] = json!([0, 1]);
    let batch: Value = serde_json::from_str(&lqa_plan_v1_json(&req.to_string())).unwrap();
    assert_eq!(
        batch["data"],
        json!({
            "truncated": true, "patches": [],
            "skipped": [
                {"segment_index": 0, "reason": "truncated"},
                {"segment_index": 1, "reason": "truncated"}
            ]
        })
    );
}

fn conflict_snapshot() -> Value {
    json!({
        "direction": "en",
        "segments": [
            {"source": "心：来了。", "target": "Heart: Here."},
            {"source": "心：走了。", "target": "Hsin: Gone."},
            {"source": "岸：到了。", "target": "Shore: Arrived."}
        ]
    })
}

#[test]
fn inline_anchor_renderings_are_opt_in_and_deterministic() {
    let snapshot = conflict_snapshot();
    let plain: Value = serde_json::from_str(&lqa_scan_v1_json(&snapshot.to_string())).unwrap();
    assert!(plain["data"].get("anchor_renderings").is_none());
    assert_eq!(
        plain["data"]["variants"]["心"].as_object().unwrap().len(),
        2
    );

    let mut request = snapshot.clone();
    request["include_anchor_renderings"] = json!(true);
    let anchored: Value = serde_json::from_str(&lqa_scan_v1_json(&request.to_string())).unwrap();
    let renderings = &anchored["data"]["anchor_renderings"];
    assert_eq!(renderings["renderings"], json!([["心", "Heart"], ["心", "Hsin"]]));
    assert_eq!(renderings["bounded"], json!([["心", "Heart"], ["心", "Hsin"]]));
    assert_eq!(renderings["truncated"], false);
    // Turning the flag on never changes the rest of the report.
    let mut without = anchored["data"].clone();
    without.as_object_mut().unwrap().remove("anchor_renderings");
    assert_eq!(without, plain["data"]);

    request["include_anchor_renderings"] = json!(false);
    let off: Value = serde_json::from_str(&lqa_scan_v1_json(&request.to_string())).unwrap();
    assert_eq!(off, plain);
}

#[test]
fn repeated_speakers_use_their_observed_ranges_even_after_matching_prose() {
    let snapshot = json!({
        "direction":"en",
        "segments":[
            {"source":"🌓我听到心了。\r\n心：来了。\r\n心：再会。",
             "target":"🌓I heard Hsin.\r\nHeart: Here.\r\nHsin: Bye."},
            {"source":"心：你好。","target":"Heart: Hi.","ignored":true},
            {"source":"心：你好。","target":"Hsin: Hi.","protected":true},
            {"source":"岸：到了。","target":"Shore: Arrived."}
        ]
    });
    let session = LqaSession::open(&snapshot.to_string()).unwrap();
    let mut req = snapshot.clone();
    req["include_positions"] = json!(true);
    let answer = session.scan_json(r#"{"include_positions":true}"#);
    assert_eq!(answer, lqa_scan_v1_json(&req.to_string()));
    let report: Value = serde_json::from_str(&answer).unwrap();
    let variants = &report["data"]["variants"];
    assert_eq!(
        variants["心"]["heart"]["positions"],
        json!([[0, 9, 10, 16, 21]])
    );
    assert_eq!(
        variants["心"]["hsin"]["positions"],
        json!([[0, 16, 17, 30, 34], [2, 0, 1, 0, 4]])
    );
    assert!(variants["岸"]["shore"].get("positions").is_none());
    let plan: Value = serde_json::from_str(
        &session.plan_json(r#"{"source":"心","replacement":"Hsin","segment_indices":[0,2]}"#),
    )
    .unwrap();
    assert_eq!(plan["data"]["patches"], json!([]));
    assert_eq!(plan["data"]["skipped"][0]["reason"], "ambiguous");
    assert_eq!(plan["data"]["skipped"][1]["reason"], "protected");
}

#[test]
fn session_matches_stateless_scan_and_plan() {
    let fixture = review_fixture();
    for case in fixture["cases"].as_array().unwrap() {
        let name = case["name"].as_str().unwrap();
        let request = &case["request"];
        match case["method"].as_str().unwrap() {
            "lqaScan" => {
                let stateless = lqa_scan_v1_json(&request.to_string());
                let handled = match LqaSession::open(&request.to_string()) {
                    Ok(session) => session.scan_json("{}"),
                    Err(code) => json!({"ok":false,"error":{"code":code}}).to_string(),
                };
                assert_eq!(
                    serde_json::from_str::<Value>(&handled).unwrap(),
                    serde_json::from_str::<Value>(&stateless).unwrap(),
                    "{name}"
                );
            }
            "lqaPlan" => {
                let stateless = lqa_plan_v1_json(&request.to_string());
                let open_request = request.get("snapshot").unwrap_or(request);
                let mut handle_request = request.as_object().unwrap().clone();
                handle_request.remove("snapshot");
                let handled = match LqaSession::open(&open_request.to_string()) {
                    Ok(session) => {
                        session.plan_json(&Value::Object(handle_request).to_string())
                    }
                    Err(code) => json!({"ok":false,"error":{"code":code}}).to_string(),
                };
                assert_eq!(
                    serde_json::from_str::<Value>(&handled).unwrap(),
                    serde_json::from_str::<Value>(&stateless).unwrap(),
                    "{name}"
                );
            }
            _ => {}
        }
    }
}

#[test]
fn session_plan_can_omit_the_expected_target() {
    let snapshot = conflict_snapshot();
    let session = LqaSession::open(&snapshot.to_string()).expect("session opens");
    let request = json!({
        "source": "心", "replacement": "Hsin", "segment_indices": [0]
    });
    let full: Value = serde_json::from_str(&session.plan_json(&request.to_string())).unwrap();
    assert_eq!(full["data"]["patches"][0]["expected_target"], "Heart: Here.");

    let mut omitted_request = request.clone();
    omitted_request["omit_expected_target"] = json!(true);
    let omitted: Value =
        serde_json::from_str(&session.plan_json(&omitted_request.to_string())).unwrap();
    let patch = omitted["data"]["patches"][0].as_object().unwrap();
    assert!(!patch.contains_key("expected_target"));
    assert_eq!(patch["expected_slice"], "Heart");
    assert_eq!(
        omitted["data"]["patches"].as_array().unwrap().len(),
        full["data"]["patches"].as_array().unwrap().len()
    );
}
