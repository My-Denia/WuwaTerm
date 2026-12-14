use super::*;
use crate::anchor::anchor_extract_v1_json;
use serde_json::Value;

#[test]
fn review_contracts() {
    let fixture: Value = serde_json::from_str(include_str!(
        "../../../../contracts/consistency-lqa-v1/cases.json"
    ))
    .unwrap();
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
    for case in fixture["cases"].as_array().unwrap() {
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
