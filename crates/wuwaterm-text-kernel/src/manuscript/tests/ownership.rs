//! Ownership, review and migration rules on full document revisions.
use super::{Document, ManuscriptSession, Trace, read, trace};
use serde_json::{Value, json};

const FIRST: &str = "11111111111111111111111111111111";
const SECOND: &str = "22222222222222222222222222222222";

// Every transition in these editor traces must tell the same story as
// dispatch, even if the client never asks for completed text or evidence.
fn checked(result: Trace) -> Document {
    let d = result.next.unwrap();
    let info = result.info;
    let full = plan(&d);
    let pending = full["pending"].as_array().unwrap();
    let counts = read(&d, json!({"op":"overview"}));
    assert_eq!(info["resumable"], !pending.is_empty());
    assert_eq!(
        info["pending"],
        !pending.is_empty() || full["unresolved"] != json!([])
    );
    assert_eq!(
        counts,
        json!({
            "proposed":full["proposed"].as_array().unwrap().len(),
            "omitted":full["omitted"].as_array().unwrap().len(),
            "unresolved":full["unresolved"].as_array().unwrap().len(),
            "notices":full["notices"],
            "insert":pending.iter().any(|p| p.get("replace").is_none()),
            "replace":pending.iter().any(|p| p.get("replace").is_some())
        })
    );
    d
}
fn open(s: &str, t: &str) -> Document {
    checked(
        trace(
            None,
            &json!({"op":"open","key":FIRST,"source":s,"target":t}).to_string(),
        )
        .unwrap(),
    )
}
fn change(d: &Document, a: Value) -> Document {
    checked(trace(Some(d), &a.to_string()).unwrap())
}
fn reuse(d: &Document, matches: Value, expected: Value) -> Document {
    let result = trace(
        Some(d),
        &json!({"op":"reuse","matches":matches}).to_string(),
    )
    .unwrap();
    assert_eq!(result.value, expected);
    checked(result)
}

fn saved(d: &Document) -> Value {
    read(d, json!({"op":"save","draft":false}))
}
fn plan(d: &Document) -> Value {
    read(d, json!({"op":"plan"}))
}

#[test]
fn repeated_occurrences_are_not_translation_memory_or_completion_until_accepted() {
    let d = open("甲\n甲", "One\nTwo");
    let p = plan(&d);
    assert_eq!(p["done"], json!([]));
    assert_eq!(p["pending"], json!([]));
    assert_eq!(p["proposed"].as_array().unwrap().len(), 2);
    let memory = read(&d, json!({"op":"memory"}));
    assert!(
        memory
            .as_array()
            .unwrap()
            .iter()
            .all(|e| e["trusted"] == false && e["fillable"] == false)
    );
    let next = change(
        &d,
        json!({"op":"align","pairs":p["proposed"],"action":"confirm"}),
    );
    let confirmed = change(&d, json!({"op":"confirm_order"}));
    assert_eq!(saved(&confirmed), saved(&next));
    assert!(trace(Some(&confirmed), r#"{"op":"confirm_order"}"#).is_err());
    assert_eq!(read(&next, json!({"op":"protection","range":[0,7]})), 2);
    assert!(read(&next, json!({"op":"memory"}))[1]["confirmed"].is_null());
    let file = saved(&next);
    let units = &file["units"];
    assert_ne!(units[0]["record"]["id"], units[1]["record"]["id"]);
    assert_eq!(
        saved(&d)["units"][0]["record"]["id"],
        units[0]["record"]["id"]
    );
    let reopen = |s: &str| {
        trace(
            None,
            &json!({"op":"open","key":SECOND,"source":s,"target":"One\nTwo","state":file})
                .to_string(),
        )
    };
    assert!(reopen("甲\n乙").is_err());
    let restored = reopen("甲\n甲").unwrap().next.unwrap();
    assert_eq!(saved(&restored), file);
    let revised = change(
        &restored,
        json!({"op":"edit","edits":[{"side":"source","start":0,"end":1,"text":"丙"}]}),
    );
    assert_eq!(plan(&revised)["unresolved"], json!([[0, 1]]));
    assert_eq!(plan(&revised)["done"][0]["target"], "Two");
    assert_eq!(plan(&next)["done"].as_array().unwrap().len(), 2);
}

#[test]
fn bulk_unlink_skip_and_queue_keep_occurrence_boundaries_and_ids() {
    let d = open("甲\n甲\n甲", "A\nA\nA");
    let mut d = change(&d, json!({"op":"confirm_order"}));
    let ids = |d: &Document| {
        read(d, json!({"op":"memory"}))
            .as_array()
            .unwrap()
            .iter()
            .map(|r| r["id"].clone())
            .collect::<Vec<_>>()
    };
    let first = ids(&d);
    for action in ["release", "omit", "pending"] {
        d = change(
            &d,
            json!({"op":"align","action":action,"pairs":[{"source":{"start":0,"end":5}}]}),
        );
        assert_eq!(ids(&d), first);
        assert_eq!(read(&d, json!({"op":"text","side":"target"})), "A\nA\nA");
    }
}

#[test]
fn one_target_must_never_be_offered_to_two_disjoint_ranges() {
    let d = open("A\nB\nC", "One");
    let pair = json!({"source":{"start":2,"end":3}});
    for action in ["pending", "omit", "release"] {
        let d = change(&d, json!({"op":"align","pairs":[pair],"action":action}));
        assert_eq!(plan(&d)["proposed"], json!([]));
        if action == "omit" {
            assert_eq!(plan(&d)["omitted"], json!([[2, 3]]))
        }
    }
}

#[test]
fn a_decision_about_an_arbitrary_span_survives_reopen_and_invalidates_the_old_delivery() {
    let d = open("👋\nAB\n甲", "");
    let requested = change(&d, json!({"op":"mark"}));
    let added = change(
        &requested,
        json!({"op":"edit","edits":[{"side":"target","start":0,"end":0,"text":"C\nD\nE"}]}),
    );
    let pair = json!({"source":{"start":0,"end":4},"target":{"start":0,"end":5}});
    let linked = change(
        &added,
        json!({"op":"align","pairs":[pair],"action":"align"}),
    );
    assert_eq!(plan(&linked)["done"][0]["target"], "C\nD\nE");
    let file = saved(&linked);
    assert_eq!(file["units"].as_array().unwrap().len(), 2);
    let unlinked = change(
        &linked,
        json!({"op":"align","pairs":[pair],"action":"release"}),
    );
    // The group no longer exists. The two split occurrences cannot use
    // its history and the untouched neighbour still has its original id.
    let split = saved(&unlinked);
    assert_eq!(split["units"].as_array().unwrap().len(), 3);
    assert_ne!(
        split["units"][0]["record"]["id"],
        file["units"][0]["record"]["id"]
    );
    assert_eq!(
        split["units"][2]["record"]["id"],
        file["units"][1]["record"]["id"]
    );
    assert_eq!(plan(&unlinked)["done"], json!([]));
    for d in [&linked, &unlinked] {
        assert_eq!(
            read(
                d,
                json!({"op":"land","range":[5,6],"sent":"甲","text":"hey"})
            ),
            Value::Null
        );
    }
    let back = trace(
        None,
        &json!({"op":"open","key":SECOND,"source":"👋\nAB\n甲","target":"C\nD\nE","state":file})
            .to_string(),
    )
    .unwrap()
    .next
    .unwrap();
    assert_eq!(plan(&back), plan(&linked));
}

#[test]
fn an_answer_does_not_certify_line_pairs_or_replace_the_document() {
    let d = open("甲\n乙", "");
    let translate = |d: &Document, t: &str| {
        change(
            d,
            json!({"op":"replace_target","target":t,"units":[
        {"start":0,"end":3,"left":0,"right":3,"drafted":true}]}),
        )
    };
    let first = translate(&d, "A\nB");
    let second = translate(&first, "Z\nY");
    assert_eq!(saved(&d)["document"], saved(&second)["document"]);
    assert_eq!(
        saved(&first)["units"][0]["record"]["id"],
        saved(&second)["units"][0]["record"]["id"]
    );
    assert_eq!(saved(&second)["units"].as_array().unwrap().len(), 1);
    assert_eq!(
        read(&second, json!({"op":"translations","ranges":[[0,1],[0,3]]})),
        json!([null, [0, 3]])
    );
    let part = change(
        &second,
        json!({"op":"align","action":"align","pairs":[
        {"source":{"start":0,"end":1},"target":{"start":2,"end":3}}]}),
    );
    assert_eq!(plan(&part)["pending"], json!([]));
    assert_eq!(plan(&part)["unresolved"], json!([[2, 3]]));
    assert_eq!(read(&part, json!({"op":"text","side":"target"})), "Z\nY");
    assert_eq!(plan(&part)["done"][0]["target"], "Y");
    assert_eq!(plan(&second)["done"][0]["target"], "Z\nY");
}

#[test]
fn a_cut_space_cannot_turn_into_indentation_on_the_next_line() {
    for (first, second, expected) in [
        ("甲。", "乙。", "甲。乙。\r\n  丙。 "),
        ("One.", "Two.", "One. Two.\r\n  丙。 "),
    ] {
        let mut d = change(&open("A. B.\r\n  C. ", ""), json!({"op":"mark"}));
        for (range, sent, text) in [
            ([0, 3], "A. ", first),
            ([3, 7], "B.\r\n", second),
            ([7, 12], "  C. ", "丙。"),
        ] {
            d = change(
                &d,
                json!({"op":"land","range":range,"sent":sent,"text":text}),
            );
        }
        assert_eq!(read(&d, json!({"op":"text","side":"target"})), expected);
        assert_eq!(plan(&d)["pending"], json!([]));
    }
}

#[test]
fn a_later_memory_fill_inside_the_previous_separator_keeps_the_following_word_apart() {
    let d = change(
        &open("甲 乙丙", "three"),
        json!({"op":"align","action":"align","pairs":[{"source":{"start":3,"end":4},"target":{"start":0,"end":5}}]}),
    );
    let next = reuse(
        &d,
        json!([[[0, 1], null, "one"], [[2, 3], null, "two"]]),
        json!([[0, 0, "one two "]]),
    );
    assert_eq!(
        read(&next, json!({"op":"text","side":"target"})),
        "one two three"
    );
}

#[test]
fn memory_writes_on_both_sides_of_a_replacement_share_the_original_coordinates() {
    let base = change(
        &open("甲\n\n乙\n\n丙\n\n丁", "B"),
        json!({"op":"align","action":"align","pairs":[{"source":{"start":3,"end":4},"target":{"start":0,"end":1}}]}),
    );
    let before = saved(&base);
    let next = reuse(
        &base,
        json!([
            [[0, 1], null, "🌙"],
            [[3, 4], [0, 1], "two"],
            [[6, 7], null, "C"],
            [[9, 10], null, "D"]
        ]),
        json!([[0, 0, "🌙\n\n"], [0, 1, "two"], [1, 1, "\n\nC\n\nD"]]),
    );
    assert_eq!(
        read(&next, json!({"op":"text","side":"target"})),
        "🌙\n\ntwo\n\nC\n\nD"
    );
    assert_eq!(plan(&next)["pending"], json!([]));
    let saved = saved(&next);
    for (i, target) in [[0, 1], [3, 6], [8, 9], [11, 12]].iter().enumerate() {
        assert_eq!(
            saved["units"][i]["record"]["id"],
            before["units"][i]["record"]["id"]
        );
        assert_eq!(saved["units"][i]["t"], json!(target));
    }
}

#[test]
fn memory_writes_follow_units_across_reorder_and_preserve_omissions() {
    let blank = open("甲\r\n乙\r\n丙\r\n丁", "");
    let d = change(
        &blank,
        json!({"op":"align","action":"omit","pairs":[{"source":{"start":3,"end":4}}]}),
    );
    let old = saved(&d);
    let prefill = json!([[[0, 1], null, "one"], [[9, 10], null, "four"]]);
    let d = reuse(&d, prefill.clone(), json!([[0, 0, "one\r\nfour"]]));
    let p = plan(&d);
    assert_eq!(p["done"].as_array().unwrap().len(), 2);
    assert_eq!(p["omitted"], json!([[3, 4]]));
    assert_eq!(p["pending"].as_array().unwrap().len(), 1);
    assert_eq!(
        saved(&d)["units"][3]["record"]["id"],
        old["units"][3]["record"]["id"]
    );
    assert_eq!(saved(&d)["units"][3]["record"]["origin"], "memory");
    assert!(
        trace(
            Some(&d),
            &json!({"op":"reuse","matches":prefill}).to_string()
        )
        .is_err()
    );
    let d = change(&d, json!({"op":"reuse","matches":[[[6,7],null,"three"]]}));
    assert_eq!(plan(&d)["pending"], json!([]));
    let blank = change(&d, json!({"op":"replace_target","target":"","units":[]}));
    assert_eq!(plan(&blank)["omitted"], p["omitted"]);

    let d = open("甲\n甲", "one\ntwo");
    let d = change(
        &d,
        json!({"op":"align","action":"align","pairs":[
        {"source":{"start":0,"end":1},"target":{"start":4,"end":7}},
        {"source":{"start":2,"end":3},"target":{"start":0,"end":3}}]}),
    );
    let wrong = json!({"op":"reuse","matches":[[[0,1],[0,3],"X"]]});
    assert!(trace(Some(&d), &wrong.to_string()).is_err());
    let d = reuse(
        &d,
        json!([[[0, 1], [4, 7], "X"], [[2, 3], [0, 3], "Second"]]),
        json!([[0, 3, "Second"], [4, 7, "X"]]),
    );
    assert_eq!(read(&d, json!({"op":"text","side":"target"})), "Second\nX");
    let slots = read(&d, json!({"op":"memory"}));
    assert_eq!(slots[0]["target"], json!([7, 8]));
    assert_eq!(slots[1]["target"], json!([0, 6]));
    let active = read(&d, json!({"op":"focus","side":"target","at":0}));
    assert_eq!(active["index"], 1);
    assert_eq!(active["row"], slots[1]);
    assert_eq!(active["prev"], json!([0, 1]));
    assert!(active["next"].is_null());
    assert_eq!(
        active,
        read(&d, json!({"op":"focus","side":"source","at":2}))
    );
    assert_eq!(active, read(&d, json!({"op":"focus","at":1})));
    assert_eq!(
        read(&d, json!({"op":"reading","side":"source","at":0})),
        json!([[0, 1], [7, 8]])
    );
    assert_eq!(
        read(&d, json!({"op":"reading","side":"target","at":2})),
        json!([[0, 6], [2, 3]])
    );
}

#[test]
fn identical_text_is_not_an_undo_identity() {
    let before = open("同文\n同文", "");
    let origins = |d: &Document, ranges: Value| {
        let ranges = ranges
            .as_array()
            .unwrap()
            .iter()
            .map(|s| json!([s, [0, 0]]))
            .collect::<Vec<_>>();
        read(d, json!({"op":"review_keys","ranges":ranges}))
    };
    let old = origins(&before, json!([[0, 2], [3, 5], [0, 5], [1, 2]]));
    assert!(old[0].is_string() && old[1].is_string() && old[2].is_string());
    assert!(old[3].is_null());
    assert_ne!(old[0], old[1]);
    let after = change(
        &before,
        json!({"op":"edit","edits":[
        {"side":"source","start":0,"end":0,"text":"同文\n","pasted":true}]}),
    );
    let now = origins(&after, json!([[0, 2], [3, 5], [6, 8], [3, 8]]));
    assert_ne!(now[0], old[0]);
    assert_ne!(now[0], old[1]);
    assert_eq!(now[1], old[0]);
    assert_eq!(now[2], old[1]);
    assert_eq!(now[3], old[2]);
}

#[test]
fn only_the_original_request_can_cross_a_revision() {
    let d = open("今汐\n漂泊者", "Jinhsi\nRover");
    let key =
        |doc: &Document| read(doc, json!({"op":"review_keys","ranges":[[[0,2],[0,6]]]}))[0].clone();
    let known = change(&d, json!({"op":"confirm_order"}));
    assert!(key(&d).is_string() && key(&known).is_string());
    assert_ne!(key(&d), key(&known), "same text, different review inputs");
    let edit = |start, end, text| {
        change(
            &known,
            json!({"op":"edit","edits":[{"side":"target","start":start,"end":end,"text":text}]}),
        )
    };
    assert_eq!(key(&known), key(&edit(7, 8, "p")));
    assert_ne!(key(&known), key(&edit(0, 1, "j")));
    assert!(
        read(
            &known,
            json!({"op":"review_keys","ranges":[[[0,2],[0,999]]]})
        )[0]
        .is_null()
    );
}

#[test]
fn focus_withholds_stale_evidence_and_never_crosses_a_gap() {
    let d = open("甲\n\n甲", "");
    let d = change(
        &d,
        json!({"op":"reuse","matches":[[[0,1],null,"🐋"],[[3,4],null,"🐋"]]}),
    );
    let reading = |d: &Document, at| read(d, json!({"op":"reading","side":"source","at":at}));
    assert!(reading(&open("甲\n甲", "A\nB"), 0).is_null());
    assert_eq!(reading(&d, 2), json!([[0, 1], [0, 1]]));
    let focus = |d: &Document, at| read(d, json!({"op":"focus","side":"target","at":at}));
    assert_eq!(focus(&d, 3)["index"], 1);
    assert!(focus(&d, 2).is_null());
    let key = json!({"op":"receipt","start":0});
    assert!(read(&d, key.clone())["receipt"].is_string());
    let changed = change(
        &d,
        json!({"op":"edit","edits":[{"side":"source","start":0,"end":1,"text":"乙"}]}),
    );
    assert!(read(&changed, key).is_null());
    assert_eq!(
        read(&changed, json!({"op":"receipts"})),
        json!([focus(&changed, 3)["row"]["receipt"]])
    );
    assert_eq!(reading(&changed, 0), json!([[3, 4], [3, 4]]));
    assert_eq!(focus(&changed, 0), json!({"loose":[0,1]}));
    assert_eq!(focus(&changed, 3)["row"], focus(&d, 3)["row"]);
    let row = read(&changed, json!({"op":"focus","at":0}));
    assert!(row["row"]["receipt"].is_null());
    assert_eq!(row["row"]["trusted"], false);
}

#[test]
fn one_line_can_hold_separate_blank_slots_and_excluded_words() {
    let doc = change(
        &open("", ""),
        json!({"op":"open","key":FIRST,"source":"One. Two. Three.","target":"一。",
        "alignments":[{"source":{"start":0,"end":4},"target":{"start":0,"end":2}},
        {"source":{"start":5,"end":9},"target":null},{"source":{"start":10,"end":16},"target":null}]}),
    );
    let slots = read(&doc, json!({"op":"memory"}));
    assert_eq!(slots.as_array().unwrap().len(), 3);
    assert_eq!(slots[1]["fillable"], true);
    let doc = change(
        &doc,
        json!({"op":"reuse","matches":[[[5,9],null,"二。"],[[10,16],null,"三。"]]}),
    );
    assert_eq!(
        read(&doc, json!({"op":"text","side":"target"})),
        "一。二。三。"
    );
    assert_eq!(plan(&doc)["done"].as_array().unwrap().len(), 3);

    let skipped = change(
        &doc,
        json!({"op":"align","action":"omit","pairs":[{"source":{"start":0,"end":16}}]}),
    );
    let part = change(
        &skipped,
        json!({"op":"align","action":"pending","pairs":[{"source":{"start":5,"end":9}}]}),
    );
    assert_eq!(plan(&part)["omitted"], json!([[0, 4], [10, 16]]));
}

#[test]
fn tiny_rows_split_at_the_request_limit_not_at_three_or_four_sentences() {
    for count in [64, 65, 129] {
        let d = open(
            &vec!["甲"; count].join("\n"),
            &vec!["One"; count].join("\n"),
        );
        let result = trace(Some(&d), &json!({"op":"confirm_order"}).to_string()).unwrap();
        assert_eq!(result.info["segmented"], count > 64);
        let doc = result.next;
        let result = read(
            &doc.unwrap(),
            json!({"op":"review","limit":1800,"merge":true}),
        );
        let requests = result["windows"].as_array().unwrap();
        let windows = result["pairs"].as_array().unwrap();
        assert_eq!(windows.len(), count.div_ceil(64));
        assert_eq!(requests.len(), windows.len());
        let mut seen = 0;
        for (window, request) in windows.iter().zip(requests) {
            let chunk = request.as_array().unwrap();
            assert_eq!(chunk.len(), 64.min(count - seen));
            assert_eq!(window["source"]["core_start"], seen * 2);
            assert_eq!(window["target"]["core_start"], seen * 4);
            for (i, link) in chunk.iter().enumerate() {
                assert_eq!(link, &json!([2 * i, 2 * i + 1, 4 * i, 4 * i + 3]));
            }
            seen += chunk.len();
        }
        assert_eq!(seen, count);
        assert_eq!(result["whole"].is_null(), count > 64);
    }
}

#[test]
fn confirming_long_units_keeps_reusable_review_windows() {
    let source = ["第一段。", "第二段。", "第三段。"].map(|s| s.repeat(300));
    let target = ["One. ", "Two. ", "Three. "].map(|s| s.repeat(300));
    let d = open(&source.join("\n\n"), &target.join("\n\n"));
    let confirmed = change(&d, json!({"op":"confirm_order"}));
    let review = |doc: &Document| read(doc, json!({"op":"review","limit":1800,"merge":true}));
    let before = review(&d);
    let after = review(&confirmed);
    assert!(before["windows"].is_null());
    assert!(after["whole"].is_null());
    assert_eq!(after["windows"].as_array().unwrap().len(), 4);
    for (window, request) in after["pairs"]
        .as_array()
        .unwrap()
        .iter()
        .zip(after["windows"].as_array().unwrap())
    {
        let len = |side: &str| {
            window[side]["core_end"].as_u64().unwrap()
                - window[side]["core_start"].as_u64().unwrap()
        };
        for row in request.as_array().unwrap() {
            assert!(
                row[1].as_u64().unwrap() <= len("source")
                    && row[3].as_u64().unwrap() <= len("target")
            );
        }
    }
    assert_eq!(before["pairs"].as_array().unwrap().len(), 4);
    assert_eq!(before["pairs"], after["pairs"]);
}

#[test]
fn review_windows_do_not_create_evidence_or_change_unit_boundaries() {
    let d = open("甲\n甲\n丙", "A\nB\nC");
    let review = |d: &Document, merge| read(d, json!({"op":"review","limit":25,"merge":merge}));
    assert!(review(&d, true)["windows"].is_null());
    assert!(review(&d, true)["whole"].is_null());
    let explicit = trace(
        None,
        &json!({"op":"open","key":FIRST,"source":"甲","target":"A","alignments":[]}).to_string(),
    )
    .unwrap()
    .next
    .unwrap();
    assert_eq!(review(&explicit, true)["windows"], json!([[]]));
    assert_eq!(review(&explicit, true)["whole"], json!([]));
    let d = change(&d, json!({"op":"confirm_order"}));
    let merged = review(&d, true);
    assert_eq!(merged["pairs"].as_array().unwrap().len(), 1);
    assert_eq!(review(&d, false)["pairs"].as_array().unwrap().len(), 3);
    assert_eq!(
        merged["windows"],
        json!([[[0, 1, 0, 1], [2, 3, 2, 3], [4, 5, 4, 5]]])
    );
    assert_eq!(merged["whole"], merged["windows"][0]);
    let d = change(
        &d,
        json!({"op":"align","action":"align","pairs":[
        {"source":{"start":0,"end":1},"target":{"start":2,"end":3}},
        {"source":{"start":2,"end":3},"target":{"start":0,"end":1}}]}),
    );
    let r = review(&d, true);
    assert_eq!(r["reasons"], json!(["order_crossed", null]));
    assert_eq!(r["pairs"][0]["status"], "needs_manual_split");
    assert_eq!(r["pairs"][1]["status"], "ready");
    assert_eq!(r["windows"], json!([[], [[0, 1, 0, 1]]]));
    assert_eq!(r["whole"], json!([[4, 5, 4, 5]]));
    assert_eq!(plan(&d)["done"].as_array().unwrap().len(), 3);
}

#[test]
fn a_stale_or_mixed_selection_cannot_consume_an_unrelated_destination() {
    let d = open("甲乙\n丙", "");
    let d = change(&d, json!({"op":"mark"}));
    let d = change(
        &d,
        json!({"op":"land","range":[0,2],"sent":"甲乙","text":"First"}),
    );
    assert_eq!(
        read(&d, json!({"op":"translations","ranges":[[0,4],[0,2]]})),
        json!([null, [0, 5]])
    );
    for (source, over) in [([0, 4], [0, 5]), ([0, 2], [1, 5]), ([3, 4], [0, 5])] {
        let write = json!({"op":"mark","ranges":[source],"over":over});
        assert!(trace(Some(&d), &write.to_string()).is_err());
    }
    let d = change(
        &d,
        json!({"op":"edit","edits":[{"side":"source","start":1,"end":2,"text":"戊"}]}),
    );
    let d = change(&d, json!({"op":"mark"}));
    assert_eq!(
        read(
            &d,
            json!({"op":"land","range":[0,1],"sent":"甲","text":"Part"})
        ),
        Value::Null
    );
    let d = change(
        &d,
        json!({"op":"land","range":[0,2],"sent":"甲戊","text":"Correct"}),
    );
    assert_eq!(plan(&d)["done"][0]["target"], "Correct");
    let pasted = change(
        &d,
        json!({"op":"edit","edits":[{"side":"target","start":2,"end":2,"text":"\nForeign\n"}]}),
    );
    assert_eq!(plan(&pasted)["done"], json!([]));
    assert_eq!(read(&pasted, json!({"op":"memory"}))[0]["trusted"], false);
}

#[test]
fn retranslation_belongs_to_the_exact_pair_even_when_both_sides_repeat() {
    let d = change(
        &open("甲乙\n甲乙", ""),
        json!({"op":"reuse","matches":[[[0,2],null,"AB"],[[3,5],null,"AB"]]}),
    );
    let rows = read(&d, json!({"op":"memory"}));
    let marked = change(&d, json!({"op":"mark","ranges":[[3,5]],"over":[3,5]}));
    let reply = json!({"op":"land","range":[3,5],"sent":"甲乙","text":"Done"});
    assert_eq!(
        read(&marked, json!({"op":"preview","range":[3,4]})),
        Value::Null
    );
    assert_eq!(saved(&d), saved(&marked));
    let restored = trace(
        None,
        &json!({
            "op":"open","key":SECOND,"source":"甲乙\n甲乙","target":"AB\nAB","state":saved(&marked)
        })
        .to_string(),
    )
    .unwrap()
    .next
    .unwrap();
    assert_eq!(read(&restored, reply.clone()), Value::Null);
    let exchange = change(
        &marked,
        json!({"op":"edit","edits":[
            {"side":"target","start":1,"end":4,"text":"B\nA","pasted":true}
        ]}),
    );
    assert_eq!(saved(&exchange), saved(&d));
    assert_eq!(read(&exchange, reply.clone()), Value::Null);
    for op in [
        json!({"op":"approve","ids":[rows[1]["id"]],"direction":"zh-en"}),
        json!({"op":"edit","edits":[{"side":"source","start":3,"end":4,"text":"甲"}]}),
        json!({"op":"edit","edits":[{"side":"target","start":3,"end":4,"text":"A"}]}),
        json!({"op":"edit","edits":[{"side":"target","start":4,"end":4,"text":"👋"}]}),
        json!({"op":"edit","edits":[
            {"side":"target","start":5,"end":5,"text":"C"},
            {"side":"target","start":5,"end":6,"text":""}
        ]}),
        json!({"op":"edit","edits":[{"side":"source","start":4,"end":4,"text":"人"}]}),
        json!({"op":"align","pairs":[{"source":{"start":3,"end":5},"target":{"start":3,"end":5}}],"action":"release"}),
    ] {
        let changed = change(&marked, op);
        assert_eq!(read(&changed, reply.clone()), Value::Null);
    }
    let approved = change(
        &marked,
        json!({"op":"approve","ids":[rows[0]["id"]],"direction":"zh-en"}),
    );
    let shifted = change(
        &approved,
        json!({"op":"edit","edits":[
            {"side":"source","start":0,"end":1,"text":"原文"},
            {"side":"target","start":1,"end":2,"text":"🌙 moon"}
        ]}),
    );
    let preview = read(&shifted, json!({"op":"preview","range":[3,5]}));
    assert_eq!(preview["source"], json!([4, 6]));
    assert_eq!(preview["over"], json!([8, 10]));
    let written = change(&shifted, reply.clone());
    assert_eq!(
        read(&written, json!({"op":"text","side":"target"})),
        "A🌙 moon\nDone"
    );
    assert_eq!(read(&written, reply), Value::Null);
}

#[test]
fn an_intact_cut_block_moves_its_repeated_occurrences_once_by_offset() {
    let d = open("A\nA\nB", "First\nSecond\nLast");
    let d = change(&d, json!({"op":"confirm_order"}));
    let prior = saved(&d);
    for (side, end, at, text) in [
        ("source", 4, 1, "\nA\nA"),
        ("target", 13, 4, "\nFirst\nSecond"),
    ] {
        let moved = change(
            &d,
            json!({"op":"edit","edits":[
                {"side":side,"start":0,"end":end,"text":"","transfer":"cut1"},
                {"side":side,"start":at,"end":at,"text":text,"transfer":"cut1"}
            ]}),
        );
        let now = saved(&moved);
        assert_eq!(plan(&moved)["done"].as_array().unwrap().len(), 3);
        for i in 0..3 {
            let j = if side == "source" { (i + 1) % 3 } else { i };
            assert_eq!(
                prior["units"][i]["record"]["id"],
                now["units"][j]["record"]["id"]
            );
        }
        let repeated = change(
            &moved,
            json!({"op":"edit","edits":[
                {"side":side,"start":0,"end":0,"text":format!("{}\n",text)}
            ]}),
        );
        assert_eq!(plan(&repeated)["done"].as_array().unwrap().len(), 3);
    }
}

#[test]
fn removing_the_only_words_of_an_inner_line_does_not_certify_the_result() {
    let d = open("A\nB\nC", "a\nb\nc");
    let d = change(
        &d,
        json!({"op":"align","action":"align","pairs":[{"source":{"start":0,"end":5},"target":{"start":0,"end":5}}]}),
    );
    let d = change(
        &d,
        json!({"op":"edit","edits":[{"side":"target","start":2,"end":3,"text":""}]}),
    );
    assert_eq!(plan(&d)["done"], json!([]));
    assert_eq!(plan(&d)["unresolved"], json!([[0, 5]]));
}

#[test]
fn a_stale_selection_and_a_stale_legacy_row_cannot_certify_new_words() {
    let pair =
        json!({"source":{"start":0,"end":1,"text":"X"},"target":{"start":0,"end":1,"text":"Y"}});
    let d = open("A", "Y");
    let align = json!({"op":"align","pairs":[pair],"action":"align"});
    assert!(trace(Some(&d), &align.to_string()).is_err());
    let input = json!({"op":"open","key":FIRST,"source":"A","target":"Y","alignments":[pair]});
    let imported = trace(None, &input.to_string()).unwrap().next.unwrap();
    assert_eq!(plan(&imported)["unresolved"], json!([[0, 1]]));
    assert_eq!(plan(&imported)["proposed"], json!([]));
}

#[test]
fn the_two_identical_occurrences_have_distinct_corrections_and_each_answer_has_its_own_evidence() {
    let d = open("甲\n甲", "");
    let d = change(
        &d,
        json!({"op":"reuse","matches":[[[0,1],null,"T"],[[2,3],null,"T"]]}),
    );
    let first = read(&d, json!({"op":"receipt","start":0}));
    let second = read(&d, json!({"op":"receipt","start":2}));
    assert_ne!(first["receipt"], second["receipt"]);
    let edited = change(
        &d,
        json!({"op":"edit","edits":[{"side":"target","start":2,"end":3,"text":"new"}]}),
    );
    let rows = read(&edited, json!({"op":"memory"}));
    assert!(rows[0]["previous"].is_null());
    assert_eq!(rows[1]["previous"], "T");
    assert_eq!(rows[1]["receipt"], second["receipt"]);
    let confirmed = change(
        &edited,
        json!({"op":"approve","ids":[rows[1]["id"]],"direction":"zh-en"}),
    );
    assert!(read(&confirmed, json!({"op":"memory"}))[1]["previous"].is_null());
    let rerun = change(&d, json!({"op":"mark","ranges":[[2,3]],"over":[2,3]}));
    let rerun = change(
        &rerun,
        json!({"op":"land","range":[2,3],"sent":"甲","text":"T"}),
    );
    let next = read(&rerun, json!({"op":"memory"}));
    assert_eq!(next[1]["id"], rows[1]["id"]);
    assert_ne!(next[1]["receipt"], second["receipt"]);
    assert_eq!(next[0]["receipt"], first["receipt"]);
    let ids = |doc: &Document| read(doc, json!({"op":"receipts"}));
    assert_eq!(ids(&d), json!([first["receipt"], second["receipt"]]));
    assert_eq!(ids(&edited), ids(&d));
    assert_eq!(ids(&confirmed), ids(&d));
    assert_eq!(ids(&rerun), json!([first["receipt"], next[1]["receipt"]]));
    let saved = saved(&edited).to_string();
    assert!(!saved.contains("receipt") && !saved.contains("correction_from"));
}

#[test]
fn long_revisions_keep_one_original_and_restore_only_the_edited_occurrence() {
    let s = "甲🌊".repeat(900);
    let t = "A🌊".repeat(900);
    let (source, target) = (format!("{s}\n{s}"), format!("{t}\n{t}"));
    let mut file = saved(&change(
        &open(&source, ""),
        json!({"op":"replace_target","target":target,"units":[
            {"start":0,"end":1800,"left":0,"right":1800,"drafted":true},
            {"start":1801,"end":3601,"left":1801,"right":3601,"drafted":true}
        ]}),
    ));
    file["units"][0]["t"] = json!([1801, 3601]);
    file["units"][1]["t"] = json!([0, 1800]);
    let original = checked(
        trace(
            None,
            &json!({"op":"open","key":SECOND,"source":source,"target":target,"state":file})
                .to_string(),
        )
        .unwrap(),
    );
    let edit = |d: &Document, side: &str, at: usize, text: &str| {
        change(
            d,
            json!({"op":"edit","edits":[{"side":side,"start":at,"end":at+1,"text":text}]}),
        )
    };
    let first = edit(&original, "source", 2701, "乙");
    let second = edit(&first, "source", 2703, "丙");
    let restore = edit(&second, "source", 2701, "甲");
    assert_eq!(
        saved(&edit(&restore, "source", 2703, "甲")),
        saved(&original)
    );
    for snapshot in [&first, &second, &restore] {
        let draft = read(snapshot, json!({"op":"save","draft":true}));
        assert!(draft["units"][0]["record"]["before"].is_null());
        assert_eq!(draft["units"][1]["record"]["before"], s);
        assert_eq!(plan(snapshot)["pending"][0]["start"], 1801);
    }
    // The first target belongs to the second source, despite identical words.
    let hand = edit(&edit(&original, "target", 900, "B"), "target", 902, "C");
    let memory = read(&hand, json!({"op":"memory"}));
    assert!(memory[0]["previous"].is_null());
    assert_eq!(memory[1]["previous"], t);
    assert_eq!(saved(&hand)["units"][1]["record"]["draft"], t);
    let review = edit(&hand, "source", 2701, "乙");
    assert_eq!(plan(&review)["unresolved"], json!([[1801, 3601]]));
    assert_eq!(plan(&review)["pending"], json!([]));
}

#[test]
fn confirmation_belongs_to_its_unit_through_move_and_reopen_not_to_its_paragraph() {
    let s = "A\nA";
    let t = "X\nX";
    let d = change(
        &open(s, ""),
        json!({"op":"replace_target","target":t,"units":[
            {"start":0,"end":1,"left":0,"right":1,"drafted":true},
            {"start":2,"end":3,"left":2,"right":3,"drafted":true}
        ]}),
    );
    let first = &saved(&d)["units"][0]["record"]["id"];
    let confirmed = change(
        &d,
        json!({"op":"approve","ids":[first],"direction":"en-zh"}),
    );
    let p = read(&confirmed, json!({"op":"protection"}));
    assert_eq!(p[0]["origin"], "manual"); // two separate units inside a single v6 paragraph
    assert_eq!(
        read(&confirmed, json!({"op":"protection","range":[2,3]})),
        0
    );
    assert_eq!(
        read(&confirmed, json!({"op":"protection","range":[0,1]})),
        1
    );
    let d = trace(
        None,
        &json!({"op":"open","key":SECOND,"source":s,"target":t,"state":saved(&confirmed)})
            .to_string(),
    )
    .unwrap()
    .next
    .unwrap();
    let d = change(
        &d,
        json!({"op":"restore_protection","entries":p,"version":3}),
    );
    let d = change(
        &d,
        json!({"op":"edit","edits":[{"side":"source","start":0,"end":2,"text":"","transfer":"cut2"},{"side":"source","start":1,"end":1,"text":"\nA","transfer":"cut2"}]}),
    );
    let rows = read(&d, json!({"op":"memory"}));
    assert!(rows[0]["confirmed"].is_null());
    assert_eq!(rows[1]["id"], *first);
    assert_eq!(rows[1]["confirmed"], "en-zh");
    let d = change(
        &d,
        json!({"op":"edit","edits":[{"side":"target","start":0,"end":1,"text":"Y"}]}),
    );
    let rows = read(&d, json!({"op":"memory"}));
    assert!(rows[1]["confirmed"].is_null());
    assert_eq!(rows[1]["protected"], true);
    assert!(
        trace(
            Some(&d),
            &json!({"op":"approve","ids":[first,"gone"],"direction":"en-zh"}).to_string()
        )
        .is_err()
    );
}

#[test]
fn only_the_legacy_list_is_capped_and_late_confirmations_displace_manual_rows() {
    let t = ["重"; 520].join("\n\n");
    let units: Vec<_> = (0..520)
        .map(|i| {
            let x = i * 3;
            json!({"start":x,"end":x+1,"left":x,"right":x+1,"human":true})
        })
        .collect();
    let doc = change(
        &open(&t, ""),
        json!({"op":"replace_target","target":t,"units":units}),
    );
    let state = saved(&doc);
    let ids: Vec<_> = state["units"]
        .as_array()
        .unwrap()
        .iter()
        .map(|u| &u["record"]["id"])
        .collect();
    let approve =
        |ids: &[&Value]| change(&doc, json!({"op":"approve","ids":ids,"direction":"zh-en"}));
    let mixed = approve(&ids[517..]);
    assert_eq!(
        read(
            &mixed,
            json!({"op":"protection","count":true,"listed":true})
        ),
        520
    );
    let full = read(&mixed, json!({"op":"protection"}));
    let full = full.as_array().unwrap();
    assert_eq!(full.len(), 520);
    let listed = |d: &Document| read(d, json!({"op":"protection","listed":true}));
    let expected = [&full[..509], &full[517..]].concat();
    assert_eq!(listed(&mixed), json!(expected));
    let all = approve(&ids[3..]);
    let list = listed(&all);
    assert_eq!(list[0]["target_index"], 3);
    assert_eq!(list[511]["target_index"], 514);
    assert_eq!(list[511]["origin"], "confirmed");
    // Same ordering for old, unpaired confirmations. No created links.
    let loose = change(
        &open("", &t),
        json!({"op":"restore_protection","entries":full}),
    );
    assert_eq!(listed(&loose), listed(&mixed));
}

#[test]
fn a_legacy_target_hash_protects_unpaired_text_without_supplying_a_partner() {
    use sha2::{Digest, Sha256};
    let d = open("a\n\nb", "One\n\nTwo");
    let e = json!({"target_index":0,"target_hash":format!("{:x}",Sha256::digest(b"Two")),"origin":"confirmed",
        "source_hash":format!("{:x}",Sha256::digest(b"b")),"direction":"en-zh"});
    let d = change(&d, json!({"op":"restore_protection","entries":[e]}));
    let p = read(&d, json!({"op":"protection"}));
    assert_eq!(p[0]["target_index"], 1);
    assert_eq!(p[0]["origin"], "confirmed");
    assert_eq!(plan(&d)["done"], json!([]));
    assert_eq!(plan(&d)["pending"], json!([]));
}

#[test]
fn export_uses_confirmed_occurrences_and_never_a_paragraph_zip() {
    use crate::formats::formats_export_v1_json;
    let raw = "source,target\n甲,\n甲,\n";
    let source = "甲\n\n甲";
    let target = "💠\n\nB";
    let export = |slots: Value| -> Value {
        let r = json!({"kind":"csv","raw":raw,"source":source,"target":target,"alignments":slots});
        serde_json::from_str(&formats_export_v1_json(&r.to_string())).unwrap()
    };
    let d = open(source, target);
    let slot_map = |doc: &Document| read(doc, json!({"op":"slots"}));
    assert_eq!(export(slot_map(&d))["ok"], false);
    let mut links = plan(&d)["proposed"].take();
    let a = links[0]["target"].take();
    links[0]["target"] = links[1]["target"].take();
    links[1]["target"] = a;
    let paired = change(&d, json!({"op":"align","pairs":links,"action":"align"}));
    assert_eq!(
        export(slot_map(&paired))["data"]["content"],
        "source,target\n甲,B\n甲,💠\n"
    );
    let stale = change(
        &paired,
        json!({"op":"align","action":"release","pairs":[{"source":{"start":0,"end":1}}]}),
    );
    assert_eq!(export(slot_map(&stale))["ok"], false);
    // One long answer spanning two cells never certifies two individual rows.
    assert_eq!(export(json!({"units":[[[0,4],[0,4]]]}))["ok"], false);
    assert_eq!(
        export(json!({"units":[[[0,1],[0,4]],[[3,4],[3,4]]]}))["ok"],
        false
    );
}

#[test]
fn dispatched_ranges_prevent_cross_cell_and_unrequested_writes() {
    let d = open("甲\n\n乙\n\n丙", "");
    assert_eq!(plan(&d)["pending"].as_array().unwrap().len(), 1);
    let slots = read(&d, json!({"op":"plan","split":true}));
    let cells = slots["pending"]
        .as_array()
        .unwrap()
        .iter()
        .map(|r| json!([r["start"], r["end"]]))
        .collect::<Vec<_>>();
    assert_eq!(cells, vec![json!([0, 1]), json!([3, 4]), json!([6, 7])]);
    let d = change(&d, json!({"op":"mark","ranges":&cells[..2]}));
    for (range, sent) in [([0, 4], "甲\n\n乙"), ([6, 7], "丙")] {
        assert_eq!(
            read(
                &d,
                json!({"op":"land","range":range,"sent":sent,"text":"X"})
            ),
            Value::Null
        );
    }
    let d = change(
        &d,
        json!({"op":"land","range":[0,1],"sent":"甲","text":"A"}),
    );
    let d = change(
        &d,
        json!({"op":"land","range":[3,4],"sent":"乙","text":"B"}),
    );
    assert_eq!(read(&d, json!({"op":"text","side":"target"})), "A\n\nB");
    assert_eq!(plan(&d)["pending"][0]["start"], 6);
}

#[test]
fn free_text_differences_do_not_own_a_shared_prefix_or_a_repeated_occurrence() {
    let d = open("甲\n\n乙\n\n丙", "One.\n\nTwo.\n\nThree.");
    let d = change(&d, json!({"op":"confirm_order"}));
    let changed = |start, end| {
        change(
            &d,
            json!({"op":"edit","edits":[
                {"side":"target","start":start,"end":end,"text":""}
            ]}),
        )
    };
    let guessed = changed(7, 13);
    let exact = changed(6, 12);
    let free = change(
        &d,
        json!({"op":"edit","edits":[
            {"side":"target","start":7,"end":13,"text":"","inferred":true}
        ]}),
    );
    assert_eq!(plan(&free)["done"], plan(&guessed)["done"]);
    for doc in [&guessed, &exact] {
        assert_eq!(
            read(doc, json!({"op":"text","side":"target"})),
            "One.\n\nThree."
        );
    }
    assert_eq!(plan(&guessed)["done"].as_array().unwrap().len(), 1);
    assert_eq!(plan(&exact)["done"][1]["target"], "Three.");
    let d = open("A\nA\nB", "a1\na2\nb");
    let d = change(&d, json!({"op":"confirm_order"}));
    let d = change(
        &d,
        json!({"op":"edit","edits":[{"side":"source","start":2,"end":4,"text":"","inferred":true}]}),
    );
    let p = plan(&d);
    assert_eq!(p["done"].as_array().unwrap().len(), 1);
    assert_eq!(p["done"][0]["target"], "b");
    assert!(!p["unresolved"].as_array().unwrap().is_empty());
}

#[test]
fn text_alone_cannot_restore_a_cut_id() {
    let d = open("A\nB", "a\nb");
    let d = change(&d, json!({"op":"confirm_order"}));
    for (cut, paste) in [
        (None, None),
        (Some("id"), None),
        (Some("id"), Some("different")),
    ] {
        let d = change(
            &d,
            json!({"op":"edit","edits":[
              {"side":"source","start":0,"end":2,"text":"","transfer":cut},
              {"side":"source","start":1,"end":1,"text":"\nA","transfer":paste}
            ]}),
        );
        assert_eq!(plan(&d)["done"].as_array().unwrap().len(), 1);
        assert_eq!(read(&d, json!({"op":"text","side":"target"})), "a\nb");
    }
}

#[test]
fn alignment_lanes_include_unassigned_text_and_follow_explicit_order() {
    let d = open("A\nA", "X\nY\nZ");
    let d = change(
        &d,
        json!({"op":"align","action":"align","pairs":[
            {"source":{"start":0,"end":1},"target":{"start":4,"end":5}},
            {"source":{"start":2,"end":3},"target":{"start":0,"end":1}}
        ]}),
    );
    let view = read(&d, json!({"op":"pairing"}));
    let lanes = &view["lanes"];
    assert_eq!(view["attention"], json!([[1, 1]]));
    assert_eq!(view["together"], false);
    assert_eq!(view["proposals"], 0);
    assert_eq!(
        read(&d, json!({"op":"review_links"})),
        json!([[0, [0, 1], [4, 5], true], [1, [2, 3], [0, 1], true]])
    );
    assert_eq!(lanes[0][0]["other"], 2);
    assert_eq!(lanes[0][1]["other"], 0);
    assert_eq!(
        lanes[1][1],
        json!({"span":[2,3],"other":null,"kind":"loose"})
    );
    assert_eq!(lanes[1][2]["other"], 0);
    assert!(plan(&d)["pending"].as_array().unwrap().is_empty());
}

#[test]
fn imported_target_proposals_keep_the_authors_inline_source_split() {
    let d = change(
        &open("AB", ""),
        json!({"op":"align","action":"align","pairs":[
            {"source":{"start":0,"end":1}},{"source":{"start":1,"end":2}}
        ]}),
    );
    let d = change(
        &d,
        json!({"op":"replace_target","target":"First\nSecond","units":[]}),
    );
    let lanes = read(&d, json!({"op":"layout"}));
    assert_eq!(lanes[0][0]["kind"], "proposal");
    assert_eq!(lanes[0][1]["other"], 1);
    assert_eq!(lanes[1][1]["span"], json!([6, 12]));
    assert_eq!(plan(&d)["done"], json!([]));
    assert_eq!(read(&d, json!({"op":"memory"}))[1]["trusted"], false);
}

#[test]
fn a_multi_paragraph_reply_is_one_unit_until_the_translator_splits_it() {
    let d = change(
        &open("A\n\nA\n\nB", ""),
        json!({"op":"replace_target","target":"X\n\nY\n\nZ","units":[
            {"start":0,"end":4,"left":0,"right":4,"drafted":true},
            {"start":6,"end":7,"left":6,"right":7,"drafted":true}
        ]}),
    );
    let layout = read(&d, json!({"op":"layout"}));
    assert_eq!(layout[0][0]["divisions"], 2);
    let original = read(&d, json!({"op":"memory"}));
    assert_eq!(original.as_array().unwrap().len(), 2);
    let split = change(
        &d,
        json!({"op":"align","action":"order","pairs":[
            {"source":{"start":0,"end":4},"target":{"start":0,"end":4}}
        ]}),
    );
    let rows = read(&split, json!({"op":"memory"}));
    assert_eq!(rows[2], original[1]);
    assert_eq!(rows[0]["target"], json!([0, 1]));
    assert_eq!(rows[1]["target"], json!([3, 4]));
    assert_ne!(rows[0]["id"], rows[1]["id"]);
    assert_ne!(rows[0]["id"], original[0]["id"]);
    assert_eq!(rows[1]["automatic"], false);
    assert_eq!(rows[0]["origin"], "machine");
    assert_eq!(rows[0]["protected"], false);
    assert!(rows[0]["receipt"].is_null());
    let approved = change(
        &d,
        json!({"op":"approve","ids":[original[0]["id"]],"direction":"en-zh"}),
    );
    let protected = change(
        &approved,
        json!({"op":"align","action":"order","pairs":[
            {"source":{"start":0,"end":4},"target":{"start":0,"end":4}}
        ]}),
    );
    let children = read(&protected, json!({"op":"memory"}));
    for child in &children.as_array().unwrap()[..2] {
        assert_eq!(child["protected"], true);
        assert!(child["confirmed"].is_null());
        assert!(child["receipt"].is_null());
    }
    let restored = trace(
        None,
        &json!({"op":"open","key":SECOND,"source":"A\n\nA\n\nB",
        "target":"X\n\nY\n\nZ","state":saved(&split)})
        .to_string(),
    )
    .unwrap()
    .next
    .unwrap();
    // File handoff keeps identity and provenance, not permission to
    // overwrite the untouched reply from another editor session.
    assert_eq!(saved(&restored), saved(&split));
    let after = read(&restored, json!({"op":"memory"}));
    assert_eq!(after[2]["automatic"], false);
    assert!(after[2]["receipt"].is_null());
}

#[test]
fn order_applies_only_to_complete_equal_selections_and_leaves_missing_text_pending() {
    let d = open("One\nTwo\nThree\nFour", "二\n三\n四");
    let action = |a, b| {
        json!({"op":"align","action":"order","pairs":[{
            "source":{"start":a,"end":b},"target":{"start":0,"end":5}
        }]})
    };
    for invalid in [action(0, 18), action(5, 18), action(4, 16)] {
        assert!(trace(Some(&d), &invalid.to_string()).is_err());
    }
    let d = change(&d, action(4, 18));
    assert_eq!(plan(&d)["pending"][0]["end"], 3);
    assert_eq!(plan(&d)["done"].as_array().unwrap().len(), 3);
    let layout = read(&d, json!({"op":"layout"}));
    assert_eq!(layout[0][0]["kind"], "pending");
    assert_eq!(layout[1][0]["other"], 1);
    assert_eq!(
        read(&d, json!({"op":"review_links"}))[0],
        json!([1, [4, 7], [0, 1], true])
    );
    let ids = read(&d, json!({"op":"memory"}));
    let again = change(&d, action(4, 18));
    assert_eq!(read(&again, json!({"op":"memory"})), ids);
}

#[test]
fn a_whole_file_paste_cannot_borrow_an_existing_occurrence() {
    let d = open("A\nB", "One\nTwo");
    let d = change(&d, json!({"op":"confirm_order"}));
    let before = read(&d, json!({"op":"memory"}));
    for (side, end, text) in [("source", 3, "A\nC"), ("target", 7, "One\nIII")] {
        let next = change(
            &d,
            json!({"op":"edit","edits":[{"side":side,"start":0,"end":end,"text":text,"pasted":true,"transfer":"a-cut-in-another-document"}]}),
        );
        assert_eq!(plan(&next)["done"], json!([]));
        let after = read(&next, json!({"op":"memory"}));
        assert_eq!(before[0]["id"] == after[0]["id"], side == "target");
        assert_eq!(saved(&d)["document"], saved(&next)["document"]);
    }
}

#[test]
fn clearing_an_uncertain_import_frees_the_same_units_but_not_omissions() {
    let d = open("a\nb\nc\nd", "A\nB\nC\nD");
    let d = change(&d, json!({"op":"confirm_order"}));
    let d = change(
        &d,
        json!({"op":"align","action":"omit","pairs":[{"source":{"start":6,"end":7},"target":null}]}),
    );
    let first = read(&d, json!({"op":"memory"}));
    let d = change(
        &d,
        json!({"op":"edit","edits":[{"side":"target","start":0,"end":7,"text":"A\nC"}]}),
    );
    let held = read(&d, json!({"op":"memory"}));
    assert!(
        held.as_array()
            .unwrap()
            .iter()
            .all(|r| r["fillable"] == false)
    );
    let partial = change(&d, json!({"op":"edit","edits":[
        {"side":"target","start":0,"end":2,"text":""}
    ]}));
    let remaining = read(&partial, json!({"op":"memory"}));
    assert!(remaining.as_array().unwrap().iter().all(|row| row["fillable"] == false));
    for text in ["", "\n "] {
        let empty = change(
            &d,
            json!({"op":"edit","edits":[{"side":"target","start":0,"end":3,"text":text}]}),
        );
        let rows = read(&empty, json!({"op":"memory"}));
        for i in 0..4 {
            assert_eq!(rows[i]["id"], first[i]["id"]);
            assert_eq!(rows[i]["fillable"], i < 3);
        }
        assert_eq!(rows[3]["origin"], "omitted");
        assert!(plan(&empty)["unresolved"].as_array().unwrap().is_empty());
    }
}

#[test]
fn vacancies_and_unverified_translations_are_different() {
    let ranges = json!({"op":"translations","ranges":[[0,1],[2,3],[0,3]]});
    assert_eq!(read(&open("A\nB", ""), ranges.clone()), json!([[], [], []]));
    for t in ["One", "One\nTwo"] {
        assert_eq!(
            read(&open("A\nB", t), ranges.clone()),
            json!([null, null, null])
        );
    }
}

#[test]
fn appending_a_letter_expires_the_old_prefix_without_invalidating_the_next_reply() {
    for (at, text) in [(3, "s"), (0, "a")] {
        let d = change(
            &open("Cat\n\nDog", ""),
            json!({"op":"mark","ranges":[[0,3],[5,8]]}),
        );
        let d = change(
            &d,
            json!({"op":"edit","edits":[{"side":"source","start":at,"end":at,"text":text}]}),
        );
        assert_eq!(read(&d, json!({"op":"preview","range":[0,3]})), Value::Null);
        assert_eq!(
            read(
                &d,
                json!({"op":"land","range":[0,3],"sent":"Cat","text":"猫"})
            ),
            Value::Null
        );
        let placement = read(&d, json!({"op":"preview","range":[5,8],"text":"狗"}));
        assert_eq!(placement["source"], json!([6, 9]));
        assert_eq!(read(&d, json!({"op":"text","side":"target"})), "");
        let done = change(
            &d,
            json!({"op":"land","range":[5,8],"sent":"Dog","text":"狗"}),
        );
        assert_eq!(
            read(&done, json!({"op":"text","side":"target"})),
            placement["written"]
        );
        assert_eq!(plan(&done)["pending"][0]["end"], 4);
    }
}

#[test]
fn a_copy_does_not_inherit_the_original_review_even_if_every_word_matches() {
    let mut session = ManuscriptSession::open(FIRST, "", "").unwrap();
    let mut map = |action: Value| {
        serde_json::from_str::<Value>(&session.request_json(&action.to_string()).unwrap()).unwrap()
    };
    let before = json!([[0, 4], [6, 10]]);
    let after = json!([[0, 4], [6, 10], [12, 16]]);
    assert_eq!(
        map(json!({
            "op":"review_map","old":before,"new":after,
            "edits":[[0,0,6]],"current":0,"completed":[0,1]
        })),
        json!({"owner":[null,0,1],"current":1,"completed":[1,2]})
    );
    assert_eq!(
        map(json!({
            "op":"review_map","old":after,"new":before,
            "edits":[[0,6,0]],"current":0,"completed":[0,2]
        })),
        json!({"owner":[1,2],"current":0,"completed":[1]})
    );

    // The middle occurrence survived. A stale record at another position
    // must not complete the newly appended copy by elimination.
    let stale = map(json!({
        "op":"review_map","old":[[1,5],[6,9],[14,18]],"new":[[0,4],[6,10],[12,16],[18,22]],
        "saved":[["same","same","unique"],["changed","same","unique","same"]],
        "current":2,"completed":[0,1,2]
    }));
    assert_eq!(
        stale,
        json!({"owner":[null,1,2,null],"current":2,"completed":[1,2]})
    );
}

#[test]
fn term_groups_follow_occurrences_and_complete_evidence() {
    let d = open(
        "Echoes\nEcho\nEcho2\nＥｃｈｏ\n声骸",
        "声骸\n声骸\n编号\n声骸\nEcho",
    );
    let decide = |doc: &Document, places: Value, unchecked: Value| {
        read(
            doc,
            json!({"op":"term_groups","english":true,"places":places,"unchecked":unchecked}),
        )
    };
    let first = json!({"source":[0,6],"target":[0,2],"state":"current","verdict":"verified_constraint","candidates":[["echo","Echo"]]});
    let second = json!({"source":[7,11],"state":"current","verdict":"needs_review","candidates":[["echo","Echo"]]});
    let mut different = second.clone();
    different["candidates"] = json!([["other", "Echo"]]);
    let mut mixed = second.clone();
    mixed["source"] = json!([23, 25]);
    let unmatched = decide(
        &d,
        json!([first]),
        json!([[1, [7, 11]], [2, [12, 17]], [3, [18, 22]]]),
    );
    assert_eq!(unmatched[0]["unchecked"], json!([1, 3]));
    assert_eq!(unmatched[0]["status"], "pending");
    let sample = "Echoes\nEcho2 ÉchO Ｅcho echoes ECHO";
    let repeated = open(sample, "声骸");
    let hits = decide(
        &repeated,
        json!([first]),
        json!([[1, [7, sample.chars().count()]]]),
    );
    assert_eq!(hits[0]["unchecked"], json!([1]));
    for other in [different, mixed] {
        let groups = decide(&d, json!([first, other]), json!([]));
        assert_eq!(groups.as_array().unwrap().len(), 2);
        assert_eq!(groups[1]["status"], "confirmed");
    }
    let together = decide(&d, json!([first, second]), json!([]));
    assert_eq!(together.as_array().unwrap().len(), 1);
    assert_eq!(together[0]["status"], "inconsistent");
    assert_eq!(together[0]["pending"], 1);
    assert!(together[0]["members"][1]["passage"].is_null());
    let accepted = change(&d, json!({"op":"confirm_order"}));
    let placed = decide(&accepted, json!([first, second]), json!([]));
    assert_eq!(placed[0]["members"][1]["passage"], json!([3, 5]));
    let mut stored = second.clone();
    stored["confirmed"] = json!(true);
    stored["state"] = json!("saved");
    let prior = decide(&accepted, json!([stored]), json!([]));
    assert_eq!(prior[0]["status"], "pending");
    assert_eq!(prior[0]["members"][0]["attention"], "pending");
    let inserted = change(
        &accepted,
        json!({"op":"edit","edits":[{"side":"source","start":0,"end":0,"text":"Echo\n"}]}),
    );
    stored["source"] = json!([12, 16]);
    let shifted = decide(&inserted, json!([stored]), json!([]));
    assert_eq!(
        prior[0]["members"][0]["key"],
        shifted[0]["members"][0]["key"]
    );
}

#[test]
fn a_batch_preserves_review_between_replacements() {
    let mut session = ManuscriptSession::open(FIRST, "", "").unwrap();
    let mut project = |action: Value| {
        serde_json::from_str::<Value>(&session.request_json(&action.to_string()).unwrap()).unwrap()
    };
    // Insert two before B, delete C and rewrite a letter inside D.
    let edits = json!([[4, 4, 2], [8, 12, 0], [13, 14, 2]]);
    let positions = project(json!({
        "op":"review_positions","edits":edits,
        "ranges":[[0,4],[4,8],[8,12],[12,16],[16,20],[1,17],[9,14],[4,4]]
    }));
    assert_eq!(
        positions,
        json!([
            [0, 4, false],
            [6, 10, false],
            [10, 10, true],
            [10, 15, true],
            [15, 19, false],
            [1, 16, true],
            [10, 13, true],
            [6, 6, false]
        ])
    );
    let owner = project(json!({
        "op":"review_map","edits":edits,
        "old":[[0,4],[4,8],[8,12],[12,16],[16,20]],
        "new":[[0,4],[4,6],[6,10],[10,15],[15,19]],
        "current":1,"completed":[0,1,2,3,4]
    }));
    assert_eq!(
        owner,
        json!({
            "owner":[0,null,1,null,4],"current":2,"completed":[0,2,4]
        })
    );
    for bad in [
        json!([[1, 4, 0], [3, 5, 2]]),
        json!([[4, 3, 0]]),
        json!([[7, 8, 0], [1, 2, 1]]),
    ] {
        assert!(
            session
                .request_json(&json!({"op":"review_positions","edits":bad,"ranges":[]}).to_string())
                .is_err()
        );
    }
}

#[test]
fn unchanged_text_is_reviewed_by_occurrence_without_an_automatic_retry() {
    fn step(d: Option<&Document>, input: Value) -> (Document, Value) {
        let output = trace(d, &input.to_string()).unwrap();
        let hint = output.info["unchanged"].clone();
        (checked(output), hint)
    }
    let line = "先打开地图找到传送点，再和队友一起穿过山谷。";
    let source = format!("{line}\n{line}");
    let target = format!("## {line}\n2. {line}");
    let n = source.chars().count();
    let d = change(&open(&source, ""), json!({"op":"mark"}));
    let (d, hint) = step(
        Some(&d),
        json!({"op":"land","range":[0,n],"sent":source,"text":target}),
    );
    assert_eq!(hint["source"], json!([0, n]));
    assert_eq!(hint["target"], json!([0, target.chars().count()]));
    assert!(hint["id"].is_string());
    assert_eq!(plan(&d)["pending"], json!([]));
    let restored = |d: &Document| {
        step(
            None,
            json!({"op":"open","key":SECOND,"source":source,"target":target,"state":saved(d)}),
        )
    };
    let (reopened, again) = restored(&d);
    assert_eq!(again, hint);
    let (kept, after) = step(
        Some(&reopened),
        json!({"op":"approve","ids":[hint["id"]],"direction":"zh-en"}),
    );
    assert!(after.is_null() && restored(&kept).1.is_null());
    assert!(read(&kept, json!({"op":"memory"}))[0]["protected"] == true);
    for side in ["source", "target"] {
        let (_, after) = step(
            Some(&d),
            json!({"op":"edit","edits":[{"side":side,"start":5,"end":6,"text":"A"}]}),
        );
        assert!(after.is_null());
    }
    assert_eq!(restored(&d).1, hint);
    let twice = format!("{source}\n{source}");
    let (both, first) = step(
        None,
        json!({"op":"open","key":FIRST,"source":twice,"target":twice,
            "units":[{"start":0,"end":n,"left":0,"right":n,"drafted":true},
                {"start":n+1,"end":2*n+1,"left":n+1,"right":2*n+1,"drafted":true}]}),
    );
    assert_eq!(first["index"], 0);
    let (_, second) = step(
        Some(&both),
        json!({"op":"approve","ids":[first["id"]],"direction":"zh-en"}),
    );
    assert_eq!(second["index"], 1);
    assert_eq!(second["source"], json!([n + 1, 2 * n + 1]));
    assert_eq!(second["target"], second["source"]);
    assert_ne!(second["id"], first["id"]);
    for (text, human, drafted) in [
        ("Rover", false, true),
        (&source, true, false),
        (&source, false, false),
        ("📄 1.2.3 / 100", false, true),
    ] {
        let n = text.chars().count();
        let (_, hint) = step(
            None,
            json!({"op":"open","key":FIRST,"source":text,"target":text,
           "units":[{"start":0,"end":n,"left":0,"right":n,"human":human,"drafted":drafted}]}),
        );
        assert!(hint.is_null());
    }
}

#[test]
fn an_extra_copy_of_the_previous_tail_is_a_location_not_a_new_request() {
    fn step(d: Option<&Document>, action: Value) -> (Document, Value) {
        let output = trace(d, &action.to_string()).unwrap();
        let info = output.info.clone();
        assert!(info["unchanged"].is_null());
        (checked(output), info["repeated"].clone())
    }
    let line = "🌘 The last ferry crosses the bay shortly before sunrise.";
    let opening = "码头。\n末班船经过海湾。";
    let next = "从码头继续走。";
    let prefix = "The road turns left.\r\n  ";
    let answer = format!("{prefix}{line}  \r\nWalk on from the pier.");
    let build = |tail: &str, fresh: &str, human: bool| {
        let source = format!("{opening}\n{tail}");
        let prior = format!("Pier.\n{line}");
        let target = format!("{prior}\n{fresh}");
        let n = opening.chars().count();
        let m = prior.chars().count();
        let (doc, hint) = step(
            None,
            json!({"op":"open","key":FIRST,"source":source,"target":target,
            "units":[{"start":0,"end":n,"left":0,"right":m,"drafted":true},
                     {"start":n+1,"end":source.chars().count(),"left":m+1,"right":target.chars().count(),
                      "human":human,"drafted":!human}]}),
        );
        (doc, hint, source, target, m + 1)
    };
    let (doc, hint, source, target, left) = build(next, &answer, false);
    let hit = left + prefix.chars().count();
    assert_eq!(hint["index"], 1);
    assert_eq!(hint["focus"], json!([hit, hit + line.chars().count()]));
    assert_eq!(hint["target"], json!([left, target.chars().count()]));
    assert_eq!(plan(&doc)["pending"], json!([]));
    let restored = |d: &Document| {
        step(
            None,
            json!({"op":"open","key":SECOND,"source":source,"target":target,"state":saved(d)}),
        )
    };
    let (again, restored_hint) = restored(&doc);
    assert_eq!(restored_hint, hint);
    let (kept, after) = step(
        Some(&again),
        json!({"op":"approve","ids":[hint["id"]],"direction":"zh-en"}),
    );
    assert!(after.is_null() && restored(&kept).1.is_null());
    // The check depends on the preceding occurrence too. A snapshot may share
    // its own record with the undo history, but never a stale neighbour.
    for at in [9, hit + 2] {
        let (_, after) = step(
            Some(&doc),
            json!({"op":"edit","edits":[{"side":"target","start":at,"end":at+1,"text":"Z"}]}),
        );
        assert!(after.is_null());
    }
    assert_eq!(restored(&doc).1, hint);
    assert!(build(next, &answer, true).1.is_null());
    assert!(build("末班船经过海湾。", &answer, false).1.is_null());
    assert!(build(next, line, false).1.is_null());
    assert!(
        build(next, "🌘 The last ferry crosses the bay.\nWalk on.", false)
            .1
            .is_null()
    );
    assert!(build(next, &format!("{line}\n\n"), false).1.is_null());
}

fn change_with_info(d: &Document, a: Value) -> (Document, Value) {
    let output = trace(Some(d), &a.to_string()).unwrap();
    let info = output.info.clone();
    (checked(output), info)
}

fn assert_info_matches_fresh_reopen(d: &Document, info: &Value) {
    let source = read(d, json!({"op":"text","side":"source"}))
        .as_str()
        .unwrap()
        .to_owned();
    let target = read(d, json!({"op":"text","side":"target"}))
        .as_str()
        .unwrap()
        .to_owned();
    let state = saved(d);
    let reply = trace(
        None,
        &json!({
            "op":"open",
            "key":SECOND,
            "source":source,
            "target":target,
            "state":state
        })
        .to_string(),
    )
    .unwrap();
    let fresh = &reply.info;
    for field in [
        "count",
        "inferred",
        "segmented",
        "linked",
        "pending",
        "resumable",
        "unchanged",
        "repeated",
    ] {
        assert_eq!(info[field], fresh[field], "mismatch on info field {field}");
    }
}

#[test]
fn deleting_the_last_letter_before_a_gap_can_expose_a_blocking_newline() {
    let output = trace(
        None,
        &json!({"op":"open","key":FIRST,"source":"A\nBXC","target":"ac",
            "units":[{"start":0,"end":3,"left":0,"right":1},
                     {"start":4,"end":5,"left":1,"right":2}]})
        .to_string(),
    )
    .unwrap();
    let d = checked(output);
    assert_eq!(plan(&d)["pending"].as_array().unwrap().len(), 1);
    let (d, info) = change_with_info(
        &d,
        json!({"op":"edit","edits":[{"side":"source","start":2,"end":3,"text":""}]}),
    );
    assert_eq!(info["resumable"], false);
    assert!(
        plan(&d)["notices"]
            .as_array()
            .unwrap()
            .iter()
            .any(|n| n["kind"] == "blocked")
    );
    assert_info_matches_fresh_reopen(&d, &info);
}

#[test]
fn batch_delta_keeps_same_length_pending_edits_across_a_split() {
    let d = open("ab\ncd", "");
    let (d, info) = change_with_info(
        &d,
        json!({"op":"edit","edits":[
            {"side":"source","start":0,"end":1,"text":"x"},
            {"side":"source","start":4,"end":4,"text":"\n"}
        ]}),
    );
    assert_eq!(read(&d, json!({"op":"text","side":"source"})), "xb\nc\nd");
    assert_eq!(info["delta"]["changed_units"], json!([0, 1, 2]));
    assert_eq!(info["delta"]["removed_range"], json!([1, 2]));
    assert_eq!(info["delta"]["inserted_count"], 2);

    // The old last unit moves to index 4, a separate pending unit stays
    // untouched, and an edit after the split uses the new coordinates.
    let d = open("ab\ncd\nef\ngh", "");
    let (_, info) = change_with_info(
        &d,
        json!({"op":"edit","edits":[
            {"side":"source","start":9,"end":10,"text":"z"},
            {"side":"source","start":4,"end":4,"text":"\n"},
            {"side":"source","start":0,"end":1,"text":"x"}
        ]}),
    );
    assert_eq!(info["delta"]["changed_units"], json!([0, 1, 2, 4]));
}

#[test]
fn removing_a_source_line_break_can_make_the_next_delivery_the_first_hint() {
    // The repeated target initially mirrors a repeated source line. A later
    // unchanged answer owns the hint until the source lines are joined.
    let line = "The last ferry crosses the bay shortly before sunrise.";
    let source = format!("A\nB\nB\n{line}");
    let next = format!("{line}\nNext.");
    let target = format!("{line}\n{next}\n{line}");
    let n = line.chars().count();
    let next_end = n + 1 + next.chars().count();
    let output = trace(
        None,
        &json!({"op":"open","key":FIRST,"source":source,"target":target,
            "units":[{"start":0,"end":3,"left":0,"right":n,"drafted":true},
                     {"start":4,"end":5,"left":n+1,"right":next_end,"drafted":true},
                     {"start":6,"end":6+n,"left":next_end+1,"right":next_end+1+n,"drafted":true}]})
        .to_string(),
    )
    .unwrap();
    let initial = &output.info;
    assert_eq!(initial["unchanged"]["index"], 2);
    let d = checked(output);
    let (d, info) = change_with_info(
        &d,
        json!({"op":"edit","edits":[{"side":"source","start":1,"end":2,"text":""}]}),
    );
    assert!(info["unchanged"].is_null());
    assert_eq!(info["repeated"]["index"], 1);
    assert_eq!(info["repeated"]["focus"], json!([n + 1, 2 * n + 1]));
    assert_info_matches_fresh_reopen(&d, &info);
}

#[test]
fn large_document_target_edits_incremental_delta_and_fresh_reopen_parity() {
    let n = 600usize;
    let source = (0..n)
        .map(|i| format!("第{i:03}段。"))
        .collect::<Vec<_>>()
        .join("\n");
    let target = (0..n)
        .map(|i| format!("Line {i:03}."))
        .collect::<Vec<_>>()
        .join("\n");
    let seeds: Vec<Value> = (0..n)
        .map(|i| {
            json!({
                "start": i * 7,
                "end": i * 7 + 6,
                "left": i * 10,
                "right": i * 10 + 9,
                "drafted": true
            })
        })
        .collect();
    let mut d = checked(
        trace(
            None,
            &json!({"op":"open","key":FIRST,"source":source,"target":target,"units":seeds})
                .to_string(),
        )
        .unwrap(),
    );

    let initial_stats = read(&d, json!({"op":"unit_stats"}));
    assert_eq!(
        initial_stats,
        json!({
            "total": n,
            "linked": n,
            "unlinked": 0,
            "trusted": n,
            "stale": 0,
            "protected": 0,
            "confirmed": 0,
            "machine": n,
            "hand": 0,
            "memory": 0,
            "imported": 0,
            "pending": 0,
            "ready": 0,
            "omitted": 0,
            "doubt": 0,
            "orphans": 0,
            "inferred": false,
            "segmented": true,
            "source_chars": n * 7 - 1,
            "target_chars": n * 10 - 1,
            "source_utf16": n * 7 - 1,
            "target_utf16": n * 10 - 1,
            "source_non_ws_chars": n * 6,
            "target_non_ws_chars": n * 8,
        })
    );

    // Target insertion at the end of unit 300.
    let (next, info) = change_with_info(
        &d,
        json!({"op":"edit","edits":[{"side":"target","start":3009,"end":3009,"text":"!"}]}),
    );
    d = next;
    assert_eq!(
        info["delta"],
        json!({
            "changed_units": [300],
            "unit_count": n,
            "structural_change": false,
            "inserted_count": 0
        })
    );
    assert_eq!(
        read(&d, json!({"op":"focus","side":"target","at":3005}))["index"],
        300
    );
    assert_eq!(
        read(&d, json!({"op":"focus","side":"target","at":5991}))["row"]["target"],
        json!([5991, 6000])
    );
    assert_eq!(
        read(&d, json!({"op":"reading","side":"target","at":5995})),
        json!([[5991, 6000], [599 * 7, 599 * 7 + 6]])
    );
    assert_info_matches_fresh_reopen(&d, &info);

    // Sequential keystrokes inside unit 300.
    for (step, ch) in ['a', 'b', 'c', 'd'].into_iter().enumerate() {
        let pos = 3010 + step;
        let (next, step_info) = change_with_info(
            &d,
            json!({"op":"edit","edits":[{"side":"target","start":pos,"end":pos,"text":ch.to_string()}]}),
        );
        d = next;
        assert_eq!(step_info["delta"]["changed_units"], json!([300]));
        assert_eq!(step_info["delta"]["structural_change"], false);
        assert_eq!(step_info["delta"]["unit_count"], n);
        assert_info_matches_fresh_reopen(&d, &step_info);
    }

    // Same-width replacement inside unit 0.
    let (next, info) = change_with_info(
        &d,
        json!({"op":"edit","edits":[{"side":"target","start":0,"end":4,"text":"Item"}]}),
    );
    d = next;
    assert_eq!(info["delta"]["changed_units"], json!([0]));
    assert_eq!(info["delta"]["structural_change"], false);
    assert_info_matches_fresh_reopen(&d, &info);

    // Deletion inside unit 599 (shifted by +5 from edits to unit 300).
    let (next, info) = change_with_info(
        &d,
        json!({"op":"edit","edits":[{"side":"target","start":6003,"end":6004,"text":""}]}),
    );
    d = next;
    assert_eq!(info["delta"]["changed_units"], json!([599]));
    assert_eq!(info["delta"]["structural_change"], false);
    assert_info_matches_fresh_reopen(&d, &info);

    // Source-side edit on Machine unit 150 marks it stale and resumable.
    let (next, info) = change_with_info(
        &d,
        json!({"op":"edit","edits":[{"side":"source","start":150 * 7,"end":150 * 7 + 1,"text":"卷"}]}),
    );
    d = next;
    assert_eq!(info["delta"]["changed_units"], json!([150]));
    assert_eq!(info["delta"]["structural_change"], false);
    assert_eq!(info["pending"], true);
    assert_eq!(info["resumable"], true);
    assert_info_matches_fresh_reopen(&d, &info);

    let final_stats = read(&d, json!({"op":"unit_stats"}));
    assert_eq!(final_stats["total"], n);
    assert_eq!(final_stats["linked"], n);
    assert_eq!(final_stats["stale"], 1);
    assert_eq!(final_stats["trusted"], n - 1);
    assert_eq!(final_stats["hand"], 3);
    assert_eq!(final_stats["machine"], n - 3);
}

#[test]
fn reordered_target_edits_and_lookups_preserve_exact_parity() {
    let n = 20usize;
    let source = (0..n)
        .map(|i| format!("甲{i:02}"))
        .collect::<Vec<_>>()
        .join("\n");
    let target = (0..n)
        .map(|i| format!("T{i:02}"))
        .collect::<Vec<_>>()
        .join("\n");
    let d = open(&source, &target);
    let mut pairs = Vec::new();
    // Reverse target order for units 0..10; keep 10..15 monotonic; leave 15..20 unlinked.
    for i in 0..10 {
        let t_slot = 9 - i;
        pairs.push(json!({
            "source": {"start": i * 4, "end": i * 4 + 3},
            "target": {"start": t_slot * 4, "end": t_slot * 4 + 3}
        }));
    }
    for i in 10..15 {
        pairs.push(json!({
            "source": {"start": i * 4, "end": i * 4 + 3},
            "target": {"start": i * 4, "end": i * 4 + 3}
        }));
    }
    let d = change(&d, json!({"op":"align","action":"align","pairs":pairs}));

    // Unit 2 maps to target slot 7 ([28, 31] = "T07").
    let (d, info) = change_with_info(
        &d,
        json!({"op":"edit","edits":[{"side":"target","start":28,"end":31,"text":"T07_edited"}]}),
    );
    assert_eq!(info["delta"]["changed_units"], json!([2]));
    assert_eq!(info["delta"]["structural_change"], false);
    assert_eq!(info["delta"]["unit_count"], n);
    assert_info_matches_fresh_reopen(&d, &info);

    let f2 = read(&d, json!({"op":"focus","side":"target","at":30}));
    assert_eq!(f2["index"], 2);
    assert_eq!(f2["row"]["target"], json!([28, 38]));

    // Unit 0 was at target slot 9 ([36, 39]), shifted by +7 to [43, 46].
    let f0 = read(&d, json!({"op":"focus","side":"target","at":44}));
    assert_eq!(f0["index"], 0);
    assert_eq!(f0["row"]["target"], json!([43, 46]));
    assert_eq!(
        read(&d, json!({"op":"reading","side":"target","at":44})),
        json!([[43, 46], [0, 3]])
    );
}

#[test]
fn edit_delta_reports_structural_split_merge_and_unlink() {
    // 1. Splitting an unlinked Pending unit via blank line.
    let d = open("甲乙\n\n丙丁", "");
    let (split_doc, info) = change_with_info(
        &d,
        json!({"op":"edit","edits":[{"side":"source","start":1,"end":1,"text":"\n\n"}]}),
    );
    assert_eq!(info["delta"]["structural_change"], true);
    assert_eq!(info["delta"]["unit_count"], 3);
    assert_eq!(info["delta"]["removed_range"], json!([0, 1]));
    assert_eq!(info["delta"]["inserted_count"], 2);
    assert_eq!(info["delta"]["changed_units"], json!([0, 1]));
    assert_info_matches_fresh_reopen(&split_doc, &info);

    // 2. Detaching a new paragraph at the edge of a paired unit, then deleting it.
    let paired = change(&open("甲\n\n乙", "A\n\nB"), json!({"op":"confirm_order"}));
    let (detached, info) = change_with_info(
        &paired,
        json!({"op":"edit","edits":[{"side":"source","start":1,"end":1,"text":"\n\n新"}]}),
    );
    assert_eq!(info["delta"]["structural_change"], true);
    assert_eq!(info["delta"]["unit_count"], 3);
    assert_eq!(info["delta"]["inserted_count"], 1);
    assert!(info["delta"]["removed_range"].is_null());
    assert_info_matches_fresh_reopen(&detached, &info);

    let (removed, info) = change_with_info(
        &detached,
        json!({"op":"edit","edits":[{"side":"source","start":1,"end":4,"text":""}]}),
    );
    assert_eq!(info["delta"]["structural_change"], true);
    assert_eq!(info["delta"]["unit_count"], 2);
    assert_eq!(info["delta"]["removed_range"], json!([1, 2]));
    assert_eq!(info["delta"]["inserted_count"], 0);
    assert_info_matches_fresh_reopen(&removed, &info);

    // 3. Merging two target units across a newline resets both to Doubt.
    let three = change(
        &open("甲\n乙\n丙", "One\nTwo\nThree"),
        json!({"op":"confirm_order"}),
    );
    let (merged, info) = change_with_info(
        &three,
        json!({"op":"edit","edits":[{"side":"target","start":2,"end":5,"text":" "}]}),
    );
    assert_eq!(info["delta"]["structural_change"], true);
    assert_eq!(info["delta"]["unit_count"], 3);
    assert_eq!(info["delta"]["changed_units"], json!([0, 1]));
    assert_info_matches_fresh_reopen(&merged, &info);

    // 4. Clearing one target unit completely unlinks it.
    let (cleared, info) = change_with_info(
        &three,
        json!({"op":"edit","edits":[{"side":"target","start":4,"end":7,"text":""}]}),
    );
    assert_eq!(info["delta"]["structural_change"], true);
    assert_eq!(info["delta"]["unit_count"], 3);
    assert_eq!(info["delta"]["changed_units"], json!([1]));
    assert_info_matches_fresh_reopen(&cleared, &info);

    // 5. No-op in-place exchange reports empty delta and structural_change = false.
    let (same, info) = change_with_info(
        &three,
        json!({"op":"edit","edits":[{"side":"target","start":0,"end":3,"text":"One"}]}),
    );
    assert_eq!(info["delta"]["structural_change"], false);
    assert_eq!(info["delta"]["unit_count"], 3);
    assert_eq!(info["delta"]["changed_units"], json!([]));
    assert_info_matches_fresh_reopen(&same, &info);
}

#[test]
fn review_slice_matches_full_review_and_clamps_edge_cases() {
    let n = 140usize;
    let source = (0..n)
        .map(|i| format!("甲{i:03}"))
        .collect::<Vec<_>>()
        .join("\n");
    let target = (0..n)
        .map(|i| format!("One {i:03}"))
        .collect::<Vec<_>>()
        .join("\n");
    let d = change(&open(&source, &target), json!({"op":"confirm_order"}));

    // Check parity for both merged (3 windows) and unmerged (140 windows).
    for merge in [true, false] {
        let full = read(&d, json!({"op":"review","limit":1800,"merge":merge}));
        let full_pairs = full["pairs"].as_array().unwrap();
        let full_reasons = full["reasons"].as_array().unwrap();
        let full_cuts = full["proportionalCuts"].as_array().unwrap();
        let full_windows = full["windows"].as_array();
        let total = full_pairs.len();
        assert_eq!(total, if merge { 3 } else { n });

        let ranges = if merge {
            vec![(0, 1), (1, 3), (0, 3)]
        } else {
            vec![(0, 10), (60, 80), (130, 140), (0, 140)]
        };
        for (from, to) in ranges {
            let slice = read(
                &d,
                json!({"op":"review_slice","limit":1800,"merge":merge,"from":from,"to":to}),
            );
            assert_eq!(slice["from"], from);
            assert_eq!(slice["to"], to);
            assert_eq!(slice["total"], total);
            assert_eq!(slice["version"], full["version"]);
            assert_eq!(slice["pairs"].as_array().unwrap(), &full_pairs[from..to]);
            assert_eq!(
                slice["reasons"].as_array().unwrap(),
                &full_reasons[from..to]
            );
            assert_eq!(
                slice["proportionalCuts"].as_array().unwrap(),
                &full_cuts[from..to]
            );
            match full_windows {
                Some(fw) => assert_eq!(slice["windows"].as_array().unwrap(), &fw[from..to]),
                None => assert!(slice["windows"].is_null()),
            }
        }
    }

    // Explicit window range (defaults to SEGMENT_LIMIT).
    let full_unmerged = read(&d, json!({"op":"review","limit":1800,"merge":false}));
    let paged = read(
        &d,
        json!({"op":"review_slice","from":20,"to":35,"merge":false}),
    );
    assert_eq!(paged["from"], 20);
    assert_eq!(paged["to"], 35);
    assert_eq!(paged["total"], n);
    assert_eq!(
        paged["pairs"].as_array().unwrap(),
        &full_unmerged["pairs"].as_array().unwrap()[20..35]
    );

    // Edge cases: empty range, inverted range, out-of-bounds clamping, empty page.
    let empty = read(
        &d,
        json!({"op":"review_slice","limit":1800,"merge":true,"from":1,"to":1}),
    );
    assert_eq!(empty["from"], 1);
    assert_eq!(empty["to"], 1);
    assert_eq!(empty["total"], 3);
    assert_eq!(empty["pairs"], json!([]));
    assert_eq!(empty["windows"], json!([]));
    assert_eq!(empty["reasons"], json!([]));
    assert_eq!(empty["proportionalCuts"], json!([]));

    let inverted = read(
        &d,
        json!({"op":"review_slice","limit":1800,"merge":false,"from":10,"to":3}),
    );
    assert_eq!(inverted["from"], 10);
    assert_eq!(inverted["to"], 10);
    assert_eq!(inverted["pairs"], json!([]));

    let oob = read(
        &d,
        json!({"op":"review_slice","limit":1800,"merge":false,"from":500,"to":600}),
    );
    assert_eq!(oob["from"], n);
    assert_eq!(oob["to"], n);
    assert_eq!(oob["pairs"], json!([]));

    let clamped = read(
        &d,
        json!({"op":"review_slice","limit":1800,"merge":false,"from":135,"to":500}),
    );
    assert_eq!(clamped["from"], 135);
    assert_eq!(clamped["to"], n);
    assert_eq!(clamped["pairs"].as_array().unwrap().len(), 5);

    let zero_page = read(
        &d,
        json!({"op":"review_slice","from":2,"to":2,"merge":false}),
    );
    assert_eq!(zero_page["from"], 2);
    assert_eq!(zero_page["to"], 2);
    assert_eq!(zero_page["pairs"], json!([]));

    // Invalid segmentation limit == 0 still errors.
    assert!(
        trace(
            Some(&d),
            &json!({"op":"review_slice","limit":0,"merge":true,"from":0,"to":1}).to_string()
        )
        .is_err()
    );
    assert!(
        trace(
            Some(&d),
            &json!({"op":"review_slice","segment_limit":0,"from":0,"to":1}).to_string()
        )
        .is_err()
    );

    // Crossed-order document preserves exact reasons and windows on individual slices.
    let crossed = change(
        &open("甲\n乙\n丙", "A\nB\nC"),
        json!({"op":"align","action":"align","pairs":[
            {"source":{"start":0,"end":1},"target":{"start":2,"end":3}},
            {"source":{"start":2,"end":3},"target":{"start":0,"end":1}},
            {"source":{"start":4,"end":5},"target":{"start":4,"end":5}}
        ]}),
    );
    let s0 = read(
        &crossed,
        json!({"op":"review_slice","segment_limit":25,"from":0,"to":1,"merge":true}),
    );
    let s1 = read(
        &crossed,
        json!({"op":"review_slice","segment_limit":25,"from":1,"to":2,"merge":true}),
    );
    assert_eq!(s0["total"], 2);
    assert_eq!(s0["reasons"], json!(["order_crossed"]));
    assert_eq!(s0["windows"], json!([[]]));
    assert_eq!(s1["reasons"], json!([null]));
    assert_eq!(s1["windows"], json!([[[0, 1, 0, 1]]]));
}

#[test]
fn unit_stats_tracks_origins_and_counts_accurately() {
    let d = open("甲\n乙\n丙\n丁\n戊", "");
    // Reuse unit 0 (Memory), omit unit 1 (Omitted), mark unit 2 Ready, leave unit 3 Pending,
    // and align+release unit 4 (Doubt).
    let d = change(&d, json!({"op":"reuse","matches":[[[0,1],null,"One"]]}));
    let d = change(
        &d,
        json!({"op":"align","action":"omit","pairs":[{"source":{"start":2,"end":3}}]}),
    );
    let d = change(
        &d,
        json!({"op":"align","action":"pending","pairs":[{"source":{"start":4,"end":5}}]}),
    );
    let d = change(
        &d,
        json!({"op":"align","action":"release","pairs":[{"source":{"start":8,"end":9}}]}),
    );
    let row0_id = read(&d, json!({"op":"memory"}))[0]["id"].clone();
    let d = change(
        &d,
        json!({"op":"approve","ids":[row0_id],"direction":"zh-en"}),
    );
    let stats = read(&d, json!({"op":"unit_stats"}));
    assert_eq!(
        stats,
        json!({
            "total": 5,
            "linked": 1,
            "unlinked": 4,
            "trusted": 1,
            "stale": 0,
            "protected": 1,
            "confirmed": 1,
            "machine": 0,
            "hand": 0,
            "memory": 1,
            "imported": 0,
            "pending": 1,
            "ready": 1,
            "omitted": 1,
            "doubt": 1,
            "orphans": 0,
            "inferred": false,
            "segmented": false,
            "source_chars": 9,
            "target_chars": 3,
            "source_utf16": 9,
            "target_utf16": 3,
            "source_non_ws_chars": 5,
            "target_non_ws_chars": 3,
        })
    );
}

#[test]
fn paragraph_breaks_keep_single_crlf_inside_the_paragraph() {
    let body = super::Rope::from_str("A\r\nB\r\n\r\nC");
    assert_eq!(super::rows(&body, [0, 9], true), vec![[0, 4], [8, 9]]);
}

#[test]
fn a_new_machine_translation_supersedes_omission_without_losing_identity() {
    let omitted = change(
        &open("甲", ""),
        json!({"op":"align","action":"omit",
        "pairs":[{"source":{"start":0,"end":1},"target":null}]}),
    );
    let before = read(&omitted, json!({"op":"memory"}));
    let translated = change(
        &omitted,
        json!({"op":"replace_target","target":"A",
        "units":[{"start":0,"end":1,"left":0,"right":1,"drafted":true,"baseline":"A"}]}),
    );
    let after = read(&translated, json!({"op":"memory"}));
    assert_eq!(after[0]["id"], before[0]["id"]);
    assert_eq!(after[0]["origin"], "machine");
    assert_eq!(plan(&translated)["omitted"], json!([]));

    let revised = change(
        &translated,
        json!({"op":"replace_target","target":"B",
        "units":[{"start":0,"end":1,"left":0,"right":1,"drafted":true,"baseline":"A"}]}),
    );
    let restored = read(&revised, json!({"op":"memory"}));
    assert_eq!(restored[0]["origin"], "hand");
    assert_eq!(restored[0]["protected"], true);
    let resumed = plan(&revised);
    assert_eq!(resumed["done"][0]["target"], "B");
    assert_eq!(resumed["done"][0]["baseline"], "A");
}

#[test]
fn replacing_a_multiline_source_with_the_same_words_keeps_the_machine_link() {
    let doc = change(
        &open("A\nB", ""),
        json!({"op":"replace_target","target":"甲乙",
        "units":[{"start":0,"end":3,"left":0,"right":2,"drafted":true}]}),
    );
    let joined = change(
        &doc,
        json!({"op":"edit","edits":[
            {"side":"source","start":0,"end":3,"text":"AB"}
        ]}),
    );
    assert_eq!(plan(&joined)["done"][0]["target"], "甲乙");
}
