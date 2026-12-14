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
    // Each target alone is below the cap. The two official suffixes hit
    // inside words, so even boundary-rejected hits must consume the budget.
    let text = format!("Heart: {}", "x".repeat(RAW_HITS / 4 + 1));
    let segment = json!({"source":"心：你好。","target":text});
    let mut req = json!({
        "snapshot": {
            "direction": "en",
            "official_pairs": [["甲", "x"], ["乙", "xx"]],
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
