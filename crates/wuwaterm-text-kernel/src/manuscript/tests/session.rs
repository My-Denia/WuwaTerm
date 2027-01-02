//! Compare live editing with a separate flat document and ID generator.
use super::{Document, Edit, ManuscriptSession, Side, read, trace};
use serde_json::{Value, json};

mod history;

const KEY: &str = "11111111111111111111111111111111";

fn opened(input: Value) -> (Document, ManuscriptSession) {
    let input = input.to_string();
    (
        trace(None, &input).unwrap().next.unwrap(),
        ManuscriptSession::open_json(&input).unwrap(),
    )
}

fn run(doc: &mut Document, s: &mut ManuscriptSession, cmd: Value) {
    let input = cmd.to_string();
    let reference = trace(Some(doc), &input).unwrap();
    let result: Value = serde_json::from_str(&s.request_json(&input).unwrap()).unwrap();
    if cmd["op"] == "edit" {
        assert_eq!(result["delta"], reference.info["delta"], "{input}");
    }
    if reference.next.is_some() {
        compare_info(s, reference.info);
    }
    if cmd["op"] == "land" {
        assert_eq!(result["landing"], reference.value);
    }
    if let Some(next) = reference.next {
        *doc = next;
    }
    check(doc, s);
}

fn compare_info(s: &mut ManuscriptSession, mut expected: Value) {
    expected.as_object_mut().unwrap().remove("delta");
    assert_eq!(json!(s.info()), expected);
    let mut hints = expected.clone();
    hints
        .as_object_mut()
        .unwrap()
        .retain(|key, _| matches!(key.as_str(), "unchanged" | "repeated"));
    assert_eq!(json!(s.delivery_check()), hints);
    for (op, value) in [("info", expected), ("delivery_check", hints)] {
        let actual = s.request_json(&json!({"op":op}).to_string()).unwrap();
        assert_eq!(serde_json::from_str::<Value>(&actual).unwrap(), value);
    }
}

fn check(doc: &Document, s: &mut ManuscriptSession) {
    for draft in [false, true] {
        let saved = s.save_state_json(draft).unwrap();
        assert_eq!(saved, doc.save(draft).unwrap());
    }
    let stats = read(doc, json!({"op":"unit_stats"}));
    for side in [Side::Source, Side::Target] {
        let body = read(doc, json!({"op":"text","side":side}));
        let len = body.as_str().unwrap().chars().count();
        for at in [0, len / 2, len, len + 1] {
            assert_eq!(
                json!(s.focus(Some(side), at)),
                read(doc, json!({"op":"focus","side":side,"at":at}))
            );
            assert_eq!(
                json!(s.reading(side, at)),
                read(doc, json!({"op":"reading","side":side,"at":at}))
            );
        }
    }
    assert_eq!(json!(s.unit_stats()), stats);
    assert_eq!(s.state_digest(), doc.state_digest());
    assert_eq!(s.text_len(Side::Source), doc.source.len_chars());
    assert_eq!(s.text_len(Side::Target), doc.target.len_chars());
    assert_eq!(s.text_len_utf16(Side::Source), doc.source.len_utf16_cu());
    assert_eq!(s.text_len_utf16(Side::Target), doc.target.len_utf16_cu());
    assert_eq!(s.read_text(Side::Source), doc.source.to_string());
    assert_eq!(s.read_text(Side::Target), doc.target.to_string());
    assert_eq!(json!(s.overview()), read(doc, json!({"op":"overview"})));
    for cmd in [
        json!({"op":"memory"}),
        json!({"op":"layout"}),
        json!({"op":"asked"}),
        json!({"op":"edited","target":[1,4]}),
        json!({"op":"translations","ranges":[[0,2],[3,5]]}),
        json!({"op":"overview"}),
        json!({"op":"receipts"}),
        json!({"op":"receipt","start":0}),
    ] {
        let reply = s.request_json(&cmd.to_string()).unwrap();
        assert_eq!(
            serde_json::from_str::<Value>(&reply).unwrap(),
            read(doc, cmd.clone()),
            "{cmd}"
        );
    }
    let slice = s.review_slice(0, 50).unwrap();
    assert_eq!(
        json!(slice),
        read(doc, json!({"op":"review_slice","from":0,"to":50}))
    );
    let ranges: Vec<_> = slice
        .pairs
        .iter()
        .map(|p| {
            [
                [p.source.core_start, p.source.core_end],
                [p.target.core_start, p.target.core_end],
            ]
        })
        .collect();
    assert_eq!(
        json!(s.review_keys_for_ranges(&ranges)),
        read(doc, json!({"op":"review_keys","ranges":ranges}))
    );
    assert_eq!(
        json!(s.review_keys().unwrap()),
        read(doc, json!({"op":"review_keys","ranges":ranges}))
    );
    assert_eq!(
        serde_json::from_str::<Value>(&s.plan(false).unwrap()).unwrap(),
        read(doc, json!({"op":"plan"}))
    );
}

fn repeated(n: usize) -> Value {
    let units: Vec<_> = (0..n)
        .map(|i| json!({"start":i*3,"end":i*3+2,"left":i*3,"right":i*3+2,"drafted":true}))
        .collect();
    json!({"op":"open","key":KEY,"source":vec!["甲乙";n].join("\n"),"target":vec!["AB";n].join("\n"),"units":units})
}

#[test]
fn random_unicode_edits_and_history_match_the_reference() {
    let (mut doc, mut s) = opened(repeated(12));
    let mut seed = 0x1234_5678u32;
    let mut rand = |n: usize| {
        seed = seed.wrapping_mul(1664525).wrapping_add(1013904223);
        (seed >> 8) as usize % n
    };
    let mut prior = vec![];
    let mut redo = vec![];
    for _ in 0..104 {
        match rand(8) {
            0 if !prior.is_empty() => {
                redo.push(doc);
                doc = prior.pop().unwrap();
                s.undo().unwrap();
                check(&doc, &mut s);
            }
            1 if !redo.is_empty() => {
                prior.push(doc);
                doc = redo.pop().unwrap();
                s.redo().unwrap();
                check(&doc, &mut s);
            }
            _ => {
                let side = if rand(2) == 0 {
                    Side::Source
                } else {
                    Side::Target
                };
                let len = if side == Side::Source {
                    s.unit_stats().source_chars
                } else {
                    s.unit_stats().target_chars
                };
                let start = rand(len + 1);
                let end = (start + rand(3)).min(len);
                let text = ["甲", "🌙", "A", " ", "", "\n", "\r\n", "x y"][rand(8)];
                prior.push(doc.clone());
                redo.clear();
                run(
                    &mut doc,
                    &mut s,
                    json!({"op":"edit","edits":[{"side":side,"start":start,"end":end,"text":text}]}),
                );
            }
        }
    }
}

#[test]
fn moved_duplicates_split_merge_protection_and_recovery() {
    let (mut doc, mut s) = opened(repeated(4));
    check(&doc, &mut s);
    let ids = read(&doc, json!({"op":"memory"}));
    run(
        &mut doc,
        &mut s,
        json!({"op":"approve","ids":[ids[1]["id"]],"direction":"zh-en"}),
    );
    for side in ["target", "source"] {
        let original = doc.clone();
        let text = if side == "source" { "\n甲乙" } else { "\nAB" };
        run(
            &mut doc,
            &mut s,
            json!({"op":"edit","edits":[
                {"side":side,"start":0,"end":3,"text":"","transfer":"move"},
                {"side":side,"start":8,"end":8,"text":text,"transfer":"move"}
            ]}),
        );
        assert_eq!(s.unit_stats().confirmed, 1);
        let moved = doc.clone();
        assert_eq!(s.undo().unwrap().splices.len(), 2);
        check(&original, &mut s);
        s.redo().unwrap();
        check(&moved, &mut s);
        s.undo().unwrap();
        doc = original;
    }
    for action in ["align", "order"] {
        run(
            &mut doc,
            &mut s,
            json!({"op":"align","action":action,"pairs":[
                {"source":{"start":0,"end":5},"target":{"start":0,"end":5}}
            ]}),
        );
    }
    assert_eq!(s.unit_stats().protected, 2);
    let state = s.save_state_json(false).unwrap();
    let restored = ManuscriptSession::from_v8_state(
        "22222222222222222222222222222222",
        "甲乙\n甲乙\n甲乙\n甲乙",
        "AB\nAB\nAB\nAB",
        &state,
    )
    .unwrap();
    assert_eq!(restored.save_state_json(false).unwrap(), state);
}

#[test]
fn shifted_tickets_land_once_and_never_overwrite_a_correction() {
    let (mut doc, mut s) = opened(repeated(2));
    let reply = json!({"op":"land","range":[3,5],"sent":"甲乙","text":"Done"});
    run(
        &mut doc,
        &mut s,
        json!({"op":"mark","ranges":[[3,5]],"over":[3,5]}),
    );
    run(
        &mut doc,
        &mut s,
        json!({"op":"edit","edits":[
            {"side":"source","start":0,"end":1,"text":"原文"},
            {"side":"target","start":1,"end":2,"text":"🌙 moon"}
        ]}),
    );
    let before = doc.clone();
    run(&mut doc, &mut s, reply.clone());
    assert_eq!(
        read(&doc, json!({"op":"text","side":"target"})),
        "A🌙 moon\nDone"
    );
    run(&mut doc, &mut s, reply.clone());
    s.undo().unwrap();
    doc = before;
    check(&doc, &mut s);
    run(
        &mut doc,
        &mut s,
        json!({"op":"edit","edits":[{"side":"target","start":9,"end":9,"text":"!"}]}),
    );
    run(&mut doc, &mut s, reply);
    assert_eq!(
        read(&doc, json!({"op":"text","side":"target"})),
        "A🌙 moon\nA!B"
    );
}

#[test]
fn typing_coalesces_and_failed_batches_are_atomic() {
    let mut s = ManuscriptSession::open(KEY, "甲", "").unwrap();
    let before = s.save_state_json(true).unwrap();
    let edit = |at| Edit::text(Side::Source, at, at, "🌙".into());
    let first = s.edit(edit(0), false).unwrap();
    assert_eq!(s.edit(edit(1), true).unwrap().step_id, first.step_id);
    let state = s.save_state_json(true).unwrap();
    assert!(s.edit_batch(vec![edit(0), edit(100)], false).is_err());
    assert_eq!(s.save_state_json(true).unwrap(), state);
    s.undo().unwrap();
    assert_eq!(s.save_state_json(true).unwrap(), before);
    s.redo().unwrap();
    assert_eq!(s.save_state_json(true).unwrap(), state);
    s.undo().unwrap();
    assert_ne!(s.edit(edit(0), true).unwrap().step_id, first.step_id);
    assert!(s.redo().is_err());
}

#[test]
fn newline_and_replacement_do_not_undo_the_previous_keystroke() {
    for (end, text) in [(1, "\n"), (2, "ab")] {
        let mut s = ManuscriptSession::open(KEY, "甲", "").unwrap();
        s.edit(Edit::text(Side::Source, 0, 0, "x".into()), true)
            .unwrap();
        let typed = s.save_state_json(true).unwrap();
        s.edit(Edit::text(Side::Source, 1, end, text.into()), true)
            .unwrap();
        s.undo().unwrap();
        assert_eq!(s.save_state_json(true).unwrap(), typed);
    }
}

#[test]
fn loose_focus_excludes_padding_on_both_sides() {
    let (_, s) = opened(json!({"op":"open","key":KEY,"source":"甲","target":"  X  A",
        "units":[{"start":0,"end":1,"left":5,"right":6}]}));
    let focus = |at| json!(s.focus(Some(Side::Target), at));
    assert_eq!(focus(1), Value::Null);
    assert_eq!(focus(2), json!({"loose":[2,3]}));
    assert_eq!(focus(3), json!({"loose":[2,3]}));
    assert_eq!(focus(4), Value::Null);
}

#[test]
fn trailing_padding_invalidates_the_window_but_preserves_its_core_hash() {
    let (_, mut s) = opened(repeated(1));
    let before = s.review_slice(0, 1).unwrap();
    let hashes = s.review_hashes(0, 1).unwrap();
    let step = s
        .edit(Edit::text(Side::Target, 2, 2, " ".into()), false)
        .unwrap();
    assert_eq!(step.review.unwrap().changed_windows, [0]);
    let after = s.review_slice(0, 1).unwrap();
    assert_eq!(after.pairs[0].target.end, before.pairs[0].target.end + 1);
    assert_eq!(s.review_hashes(0, 1).unwrap(), hashes);
}

#[test]
fn interior_space_repartitions_at_the_merge_limit() {
    let (mut doc, mut s) = opened(repeated(3));
    assert_eq!(s.review_range(5, true, 0, 3).unwrap().total, 2);
    for (end, text) in [(1, " "), (2, "")] {
        let edit = json!({"op":"edit","edits":[
            {"side":"target","start":1,"end":end,"text":text}
        ]})
        .to_string();
        doc = trace(Some(&doc), &edit).unwrap().next.unwrap();
        s.request_json(&edit).unwrap();
        assert_eq!(
            json!(s.review_range(5, true, 0, 3).unwrap()),
            read(&doc, json!({"op":"review_slice","limit":5,"from":0,"to":3}))
        );
    }
}

#[test]
fn unpaired_review_tracks_ink_between_and_before_blank_lines() {
    let source = format!("{}\n\n{}", "甲".repeat(950), "乙".repeat(950));
    let target = format!("{}\n\n{}", "A".repeat(950), "B".repeat(950));
    for (prefix, at) in [("", 951), ("  \n\n", 0)] {
        let (mut doc, mut s) = opened(json!({
            "op":"open","key":KEY,"source":source,"target":format!("{prefix}{target}")
        }));
        // Warm the directory before each change. Only equal paragraph
        // counts allow these two long passages to be reviewed separately.
        assert_eq!(s.review_slice(0, 2).unwrap().total, 2);
        for (end, text, total) in [(at, "x", 1), (at + 1, "", 2)] {
            run(
                &mut doc,
                &mut s,
                json!({"op":"edit","edits":[{"side":"target","start":at,"end":end,"text":text}]}),
            );
            assert_eq!(s.review_slice(0, 2).unwrap().total, total);
        }
    }
}

#[test]
fn restored_target_padding_cannot_extend_loose_focus_into_a_link() {
    let (original, _) = opened(json!({
        "op":"open","key":KEY,"source":"甲乙","target":"X  A B",
        "units":[{"start":0,"end":1,"left":3,"right":4},
                 {"start":1,"end":2,"left":5,"right":6}]
    }));
    let mut state = read(&original, json!({"op":"save","draft":false}));
    // A saved target span can include padding that a new seed trims.
    state["units"][0]["t"] = json!([1, 4]);
    let (doc, s) = opened(json!({
        "op":"open","key":"22222222222222222222222222222222",
        "source":"甲乙","target":"X  A B","state":state
    }));
    for at in 0..=6 {
        let expected = read(&doc, json!({"op":"focus","side":"target","at":at}));
        if at == 1 {
            assert_eq!(expected, json!({"loose":[0,1]}));
        }
        assert_eq!(json!(s.focus(Some(Side::Target), at)), expected, "at {at}");
    }
}

#[test]
fn batch_reflows_merged_windows_with_all_new_piece_lengths() {
    let (doc, mut s) = opened(repeated(12));
    s.review_range(8, true, 0, 12).unwrap();
    let command = json!({"op":"edit","edits":[
        {"side":"target","start":1,"end":1,"text":"!"},
        {"side":"target","start":5,"end":6,"text":""},
        {"side":"target","start":28,"end":28,"text":"🌙"}
    ]});
    let input = command.to_string();
    let updated = trace(Some(&doc), &input).unwrap().next.unwrap();
    s.request_json(&input).unwrap();
    let check_windows = |s: &mut ManuscriptSession, reference: &Document| {
        assert_eq!(
            json!(s.review_range(8, true, 0, 12).unwrap()),
            read(
                reference,
                json!({"op":"review_slice","limit":8,"from":0,"to":12})
            )
        );
    };
    check_windows(&mut s, &updated);
    s.undo().unwrap();
    check_windows(&mut s, &doc);
}

#[test]
fn long_head_typing_review_and_bounded_undo() {
    let (_, mut s) = opened(repeated(3200));
    let initial = s.review_slice(0, 40).unwrap();
    assert_eq!(initial.total, 50);
    let first = s
        .edit(Edit::text(Side::Target, 0, 0, "🌙".into()), false)
        .unwrap();
    let state = s.save_state_json(true).unwrap();
    for i in 1..=50 {
        let step = s
            .edit(Edit::text(Side::Target, 0, 0, "!".into()), false)
            .unwrap();
        assert_eq!(step.delta.changed_units, [0]);
        assert!(!step.delta.structural_change);
        let view = s.review_slice(0, 40).unwrap();
        assert_eq!(
            view.pairs[39].target.end,
            initial.pairs[39].target.end + i + 1
        );
        assert_eq!(
            view.windows.as_ref().unwrap()[39],
            initial.windows.as_ref().unwrap()[39]
        );
    }
    assert!(s.undo_to(0).is_err());
    let undone = s.undo_to(first.step_id).unwrap();
    assert_eq!(undone.splices.len(), 50);
    assert_eq!(s.save_state_json(true).unwrap(), state);
}

#[test]
fn delivery_hints_match_snapshot_precedence_and_follow_the_previous_answer() {
    let line = "A".repeat(32);
    for input in [
        json!({"op":"open","key":KEY,"source":"待译","target":""}),
        json!({"op":"open","key":KEY,"source":line,"target":line,
        "units":[{"start":0,"end":32,"left":0,"right":32,"drafted":true}]}),
        json!({"op":"open","key":KEY,"source":format!("{line}\n待译"),"target":line,
        "units":[{"start":0,"end":32,"left":0,"right":32,"drafted":true}]}),
        json!({"op":"open","key":KEY,"source":"甲\n乙","target":format!("{line}\n{line}\nB"),
        "units":[{"start":0,"end":1,"left":0,"right":32,"drafted":true},
        {"start":2,"end":3,"left":33,"right":67,"drafted":true}]}),
    ] {
        let (mut doc, mut s) = opened(input.clone());
        let info = trace(None, &input.to_string()).unwrap().info;
        compare_info(&mut s, info.clone());
        check(&doc, &mut s);
        if info["repeated"].is_object() {
            assert_eq!(info["repeated"]["focus"], json!([33, 65]));
            run(
                &mut doc,
                &mut s,
                json!({"op":"edit","edits":[{"side":"target","start":1,"end":2,"text":"Z"}]}),
            );
            assert_eq!(json!(s.delivery_check()), json!({}));
            s.undo().unwrap();
            compare_info(&mut s, info);
        } else if info["resumable"] == true {
            assert_eq!(json!(s.delivery_check()), json!({}));
        } else {
            assert_eq!(info["unchanged"]["index"], 0);
        }
    }
}

#[test]
fn range_keys_are_occurrence_specific_even_across_external_crossings() {
    let (mut doc, mut s) = opened(repeated(4));
    let verify = |doc: &Document, s: &mut ManuscriptSession, ranges: Vec<[[usize; 2]; 2]>| {
        let cmd = json!({"op":"review_keys","ranges":ranges});
        let expected = read(doc, cmd.clone());
        assert_eq!(json!(s.review_keys_for_ranges(&ranges)), expected);
        assert_eq!(
            serde_json::from_str::<Value>(&s.request_json(&cmd.to_string()).unwrap()).unwrap(),
            expected
        );
    };
    let ranges = vec![
        [[0, 2], [0, 2]],
        [[3, 5], [3, 5]],
        [[0, 5], [0, 5]],
        [[1, 2], [0, 2]],
        [[0, 2], [0, 99]],
        [[0, 11], [0, 11]],
    ];
    verify(&doc, &mut s, ranges.clone());
    let keys = s.review_keys_for_ranges(&ranges);
    assert_ne!(keys[0], keys[1]);
    assert_eq!(&keys[3..5], &[None, None]);
    let step = s
        .edit(Edit::text(Side::Target, 1, 1, "x".into()), false)
        .unwrap();
    assert!(step.review.is_none());
    s.undo().unwrap();
    let merged = s.review_range(20, true, 0, 1).unwrap();
    assert_eq!(merged.total, 1);
    verify(&doc, &mut s, ranges);
    assert_eq!(s.review_keys().unwrap(), [keys[5].clone()]);
    run(
        &mut doc,
        &mut s,
        json!({"op":"edit","edits":[{"side":"target","start":1,"end":1,"text":"🌙"}]}),
    );
    let shifted = vec![[[3, 5], [4, 6]], [[0, 5], [0, 6]]];
    verify(&doc, &mut s, shifted.clone());
    assert_eq!(s.review_keys_for_ranges(&shifted)[0], keys[1]);
    let (doc, mut s) = opened(
        json!({"op":"open","key":KEY,"source":"甲乙丙丁","target":"ABCD",
        "alignments":[{"source":{"start":0,"end":1},"target":{"start":2,"end":3}},
                      {"source":{"start":1,"end":2},"target":{"start":1,"end":2}},
                      {"source":{"start":2,"end":3},"target":{"start":0,"end":1}},
                      {"source":{"start":3,"end":4},"target":{"start":3,"end":4}}]}),
    );
    verify(
        &doc,
        &mut s,
        vec![[[1, 2], [1, 2]], [[0, 2], [0, 3]], [[0, 3], [0, 3]], [[3, 4], [3, 4]]],
    );
}

#[test]
fn merged_tail_typing_and_history_follow_the_active_partition() {
    let (_, mut s) = opened(repeated(3200));
    assert_eq!(s.review_slice(0, 1).unwrap().total, 50);
    for at in [301, 303] {
        let step = s
            .edit(Edit::text(Side::Target, at, at, "x".into()), false)
            .unwrap();
        assert_eq!(step.delta.changed_units, [100]);
        assert!(!step.delta.structural_change);
        let r = step.review.unwrap();
        assert_eq!(r.window_count, 50);
        assert!(!r.window_structural_change);
        assert_eq!(r.changed_windows, [1]);
    }
    s.review_range(1800, false, 0, 1).unwrap();
    assert_eq!(s.undo().unwrap().review.unwrap().changed_windows, [100]);
    s.review_slice(0, 1).unwrap();
    assert_eq!(s.redo().unwrap().review.unwrap().changed_windows, [1]);
    let r = s.undo_to(0).unwrap().review.unwrap();
    assert_eq!(r.changed_windows, [1]);
    assert!(!r.window_structural_change);
}

#[test]
fn filling_a_gap_invalidates_the_review_and_keeps_order_pairing_idempotent() {
    let raw = "source,target\n甲,\n乙,B\n";
    let table = crate::formats::FormatsDocument::open(&json!({"kind":"csv","raw":raw}).to_string())
        .unwrap();
    let data = table.parse_data();
    let (mut doc, mut s) = opened(json!({
        "op":"open","key":KEY,"source":data.source,"target":data.target,
        "alignments":data.alignments,
        "format_envelope":{"kind":data.kind,"raw":raw,"columns":data.columns,
            "slot_count":data.slot_count,"raw_sha256":data.raw_sha256,
            "source_slots_sha256":data.source_slots_sha256}
    }));
    s.review_slice(0, 2).unwrap();
    for (at, text) in [(0, "A"), (1, "\n"), (2, "\n")] {
        run(
            &mut doc,
            &mut s,
            json!({"op":"edit","edits":[
                {"side":"target","start":at,"end":at,"text":text}
            ]}),
        );
    }
    let before = s.save_state_json(false).unwrap();
    s.split_unit([0, 4], [0, 4]).unwrap();
    assert_eq!(s.save_state_json(false).unwrap(), before);
    assert_eq!(s.unit_stats().linked, 2);
}

fn assert_unpaired(s: &mut ManuscriptSession, i: usize, target: &str, loose: [usize; 2]) {
    let rows: Value = serde_json::from_str(&s.request_json(r#"{"op":"memory"}"#).unwrap()).unwrap();
    assert_eq!(rows[i]["origin"], "pending");
    assert!(rows[i]["target"].is_null());
    assert_eq!(rows[i]["trusted"], false);
    assert_eq!(rows[i]["fillable"], false);
    let plan: Value = serde_json::from_str(&s.plan(false).unwrap()).unwrap();
    assert_eq!(plan["unresolved"], json!([rows[i]["source"]]));
    assert_eq!(
        json!(s.focus(Some(Side::Target), loose[0])),
        json!({"loose":loose})
    );
    assert_eq!(
        s.request_json(r#"{"op":"text","side":"target"}"#).unwrap(),
        json!(target).to_string()
    );
}

#[test]
fn deleting_the_last_held_line_leaves_new_handwriting_loose() {
    let mut s =
        ManuscriptSession::open(KEY, "甲一。\n\n乙二。", "One went.\n\nTwo stayed.").unwrap();
    s.request_json(r#"{"op":"confirm_order"}"#).unwrap();
    s.edit(Edit::text(Side::Source, 8, 8, "\n\n丙三。".into()), false)
        .unwrap();
    s.mark(None, None).unwrap();
    s.land([10, 13], "丙三。", "Three came.", false)
        .unwrap()
        .unwrap();
    for (a, b, text) in [
        (4, 8, "did go"),
        (24, 37, ""),
        (0, 13, ""),
        (11, 11, "\n\nMine too."),
    ] {
        s.edit(Edit::text(Side::Target, a, b, text.into()), false)
            .unwrap();
    }
    let target = "Two stayed.\n\nMine too.";
    let mut restored = ManuscriptSession::from_v8_state(
        "22222222222222222222222222222222",
        "甲一。\n\n乙二。\n\n丙三。",
        target,
        &s.save_state_json(false).unwrap(),
    )
    .unwrap();
    assert_unpaired(&mut restored, 2, target, [13, 22]);
    assert_eq!(restored.protection(None, true, false).unwrap(), "2");
}

#[test]
fn matching_paragraph_counts_do_not_certify_shifted_pairs() {
    let (_, mut s) = opened(json!({
        "op":"open","key":KEY,
        "source":"甲一。\n甲二。\n甲三。\n\n乙。\n\n丙。\n\n丁。",
        "target":"A1.\nA2.\nA3.\n\nB.\n\nC.\n\nD. Dee.",
        "units":[
            {"start":0,"end":11,"left":0,"right":11,"drafted":true},
            {"start":13,"end":15,"left":13,"right":15,"drafted":true},
            {"start":17,"end":19,"left":17,"right":19,"drafted":true},
            {"start":21,"end":23,"left":21,"right":28,"drafted":true}
        ]
    }));
    let mut rewritten = s.fork();
    for (a, b, text) in [
        (13, 15, "Quite another."),
        (29, 33, ""),
        (29, 29, "Sea.\n\n"),
    ] {
        rewritten
            .edit(Edit::text(Side::Target, a, b, text.into()), false)
            .unwrap();
    }
    assert_unpaired(
        &mut rewritten,
        2,
        "A1.\nA2.\nA3.\n\nQuite another.\n\nSea.\n\nD. Dee.",
        [29, 33],
    );
    for (side, at, text) in [
        (Side::Source, 8, "\n"),
        (Side::Target, 8, "\n"),
        (Side::Source, 24, "\n\n戊。"),
        (Side::Target, 29, "\n\nE."),
    ] {
        s.edit(Edit::text(side, at, at, text.into()), false)
            .unwrap();
    }
    assert_unpaired(
        &mut s,
        4,
        "A1.\nA2.\n\nA3.\n\nB.\n\nC.\n\nD. Dee.\n\nE.",
        [31, 33],
    );
}

#[test]
fn appending_source_then_target_does_not_create_a_memory_pair() {
    let (_, mut s) = opened(
        json!({"op":"open","key":KEY,"source":"P0\n\nP1","target":"T0\n\nT1",
        "units":[{"start":0,"end":2,"left":0,"right":2},{"start":4,"end":6,"left":4,"right":6}]}),
    );
    for (side, text) in [(Side::Source, "\n\nP2"), (Side::Target, "\n\nT2")] {
        s.edit(Edit::text(side, 6, 6, text.into()), false).unwrap();
    }
    assert_unpaired(&mut s, 2, "T0\n\nT1\n\nT2", [8, 10]);
    assert_eq!(s.unit_stats().linked, 2);
}

#[test]
fn insertion_on_a_shared_edge_extends_the_left_window() {
    let (doc, mut s) = opened(json!({"op":"open","key":KEY,"source":"甲乙","target":"AB",
        "units":[{"start":0,"end":1,"left":0,"right":1},{"start":1,"end":2,"left":1,"right":2}]}));
    s.review_range(8, false, 0, 2).unwrap();
    let step = s
        .edit(Edit::text(Side::Target, 1, 1, "x".into()), false)
        .unwrap();
    assert_eq!(step.delta.changed_units, [0]);
    let r = step.review.unwrap();
    assert_eq!(r.changed_windows, [0]);
    assert!(!r.window_structural_change);
    let updated = trace(
        Some(&doc),
        r#"{"op":"edit","edits":[{"side":"target","start":1,"end":1,"text":"x"}]}"#,
    )
    .unwrap();
    assert_eq!(
        json!(s.review_range(8, false, 0, 2).unwrap()),
        read(
            &updated.next.unwrap(),
            json!({"op":"review_slice","limit":8,"merge":false,"from":0,"to":2})
        )
    );
}

#[test]
fn split_units_keep_untouched_fragments_and_report_repacking() {
    let body = vec!["甲乙丙丁。"; 80].join("\n");
    let n = body.chars().count();
    let (doc, mut s) = opened(json!({"op":"open","key":KEY,"source":body,"target":body,
        "units":[{"start":0,"end":n,"left":0,"right":n,"human":true}]}));
    let view = s.review_range(8, true, 0, 80).unwrap();
    assert_eq!(view.total, 80);
    let at = view.pairs[37].target.core_start + 2;
    let step = s
        .edit(Edit::text(Side::Target, at, at, "🌙".into()), false)
        .unwrap();
    assert_eq!(step.delta.changed_units, [0]);
    let r = step.review.unwrap();
    assert_eq!(r.window_count, 80);
    assert_eq!(r.changed_windows, [37]);
    assert!(!r.window_structural_change);
    s.undo().unwrap();
    assert_eq!(
        json!(s.review_range(8, true, 0, 80).unwrap()),
        read(
            &doc,
            json!({"op":"review_slice","limit":8,"from":0,"to":80})
        )
    );

    let (_, mut s) = opened(repeated(3));
    assert_eq!(s.review_range(8, true, 0, 3).unwrap().total, 1);
    let step = s
        .edit(Edit::text(Side::Target, 2, 2, "x".into()), false)
        .unwrap();
    let r = step.review.unwrap();
    assert!(!step.delta.structural_change);
    assert!(r.window_structural_change);
    assert_eq!(r.window_count, 2);
}

#[test]
fn streamed_replacements_keep_the_previous_49_actions() {
    let (_, mut s) = opened(repeated(60));
    let initial = s.save_state_json(true).unwrap();
    for _ in 0..49 {
        s.edit(Edit::text(Side::Target, 178, 178, "!".into()), false)
            .unwrap();
    }
    let before = s.save_state_json(true).unwrap();
    s.begin_group().unwrap();
    assert!(s.begin_group().is_err());
    for i in 0..55 {
        let range = [3 * i, 3 * i + 2];
        s.mark(Some(vec![range]), Some(range)).unwrap();
        let step = s.land(range, "甲乙", "CD", false).unwrap().unwrap();
        assert_eq!(step.step_id, 50);
        assert_eq!(step.stats, s.unit_stats());
        assert_eq!(json!(step.info), json!(s.info()));
    }
    assert!(s.undo().is_err());
    s.end_group().unwrap();
    let after = s.save_state_json(true).unwrap();
    assert_ne!(before, after);
    let mut fork = s.fork();
    let undone = s.undo().unwrap();
    assert_eq!(undone.splices.len(), 55);
    assert_eq!(undone.step_id, 49);
    assert_eq!(s.save_state_json(true).unwrap(), before);
    assert_eq!(fork.save_state_json(true).unwrap(), after);
    fork.undo_to(0).unwrap();
    assert_eq!(fork.save_state_json(true).unwrap(), initial);
    fork.redo_to(50).unwrap();
    assert_eq!(fork.save_state_json(true).unwrap(), after);
    s.undo_to(0).unwrap();
    assert_eq!(s.save_state_json(true).unwrap(), initial);
}

#[test]
fn navigation_uses_each_sides_order_across_moving_gaps() {
    let (mut doc, mut s) = opened(
        json!({"op":"open","key":KEY,"source":"甲乙丙","target":"ABC",
        "alignments":[{"source":{"start":0,"end":1},"target":{"start":2,"end":3}},
                      {"source":{"start":1,"end":2},"target":{"start":1,"end":2}},
                      {"source":{"start":2,"end":3},"target":{"start":0,"end":1}}]}),
    );
    assert_eq!(s.step_unit(Side::Target, 0, 0).unwrap().source_start, 2);
    assert_eq!(
        s.step_unit(Side::Source, 1, 1).unwrap().target_start,
        Some(0)
    );
    assert!(s.step_unit(Side::Target, 0, -1).is_none());
    assert!(
        s.edit(Edit::text(Side::Target, 3, 3, "abcdef".into()), false)
            .unwrap()
            .review
            .is_none()
    );
    s.undo().unwrap();
    for (side, at) in [
        ("target", 3),
        ("target", 0),
        ("source", 3),
        ("source", 0),
        ("target", 7),
    ] {
        run(
            &mut doc,
            &mut s,
            json!({"op":"edit","edits":[{"side":side,"start":at,"end":at,"text":"🌙abcdef"}]}),
        );
    }
}

#[test]
fn paste_and_loose_target_edits_round_trip_without_borrowing_links() {
    for (input, edit) in [
        (
            repeated(2),
            json!({"side":"target","start":0,"end":5,"text":"AB\nAB","pasted":true}),
        ),
        (
            json!({"op":"open","key":KEY,"source":"甲乙","target":"AB"}),
            json!({"side":"target","start":0,"end":2,"text":""}),
        ),
        (
            json!({"op":"open","key":KEY,"source":"甲乙","target":"AB"}),
            json!({"side":"target","start":0,"end":1,"text":"C"}),
        ),
    ] {
        let (mut doc, mut s) = opened(input);
        let original = doc.clone();
        run(&mut doc, &mut s, json!({"op":"edit","edits":[edit]}));
        s.undo().unwrap();
        check(&original, &mut s);
        s.redo().unwrap();
        check(&doc, &mut s);
    }
}

#[test]
fn moving_repeated_targets_survives_an_intervening_correction() {
    let (mut doc, mut s) = opened(repeated(3));
    let original = doc.clone();
    for edit in [
        json!({"side":"target","start":0,"end":3,"text":"","transfer":"move"}),
        json!({"side":"target","start":1,"end":1,"text":"!"}),
        json!({"side":"target","start":6,"end":6,"text":"\nAB","transfer":"move"}),
    ] {
        run(&mut doc, &mut s, json!({"op":"edit","edits":[edit]}));
    }
    assert_eq!(s.unit_stats().linked, 3);
    assert_eq!(s.reading(Side::Source, 0), Some([[0, 2], [7, 9]]));
    // The clipboard still carries the transfer ID, but the move is complete.
    run(
        &mut doc,
        &mut s,
        json!({"op":"edit","edits":[
            {"side":"target","start":9,"end":9,"text":"\nAB","transfer":"move"}
        ]}),
    );
    assert_eq!(s.reading(Side::Source, 0), Some([[0, 2], [7, 9]]));
    let layout = read(&doc, json!({"op":"layout"}));
    assert_eq!(layout[1][3]["span"], json!([10, 12]));
    assert_eq!(layout[1][3]["kind"], "loose");
    for _ in 0..4 {
        s.undo().unwrap();
    }
    check(&original, &mut s);
}

#[test]
fn an_edit_before_detached_protection_moves_it_and_undo_restores_it() {
    let (mut doc, mut s) = opened(json!({"op":"open","key":KEY,"source":"甲","target":"A\n\nB"}));
    let entries = read(&doc, json!({"op":"protection"}));
    run(
        &mut doc,
        &mut s,
        json!({"op":"restore_protection","entries":[entries[1]]}),
    );
    let original = doc.clone();
    run(
        &mut doc,
        &mut s,
        json!({"op":"edit","edits":[
            {"side":"target","start":0,"end":0,"text":"X\n\n"}
        ]}),
    );
    let protected = |session: &ManuscriptSession| {
        serde_json::from_str::<Value>(&session.protection(None, false, false).unwrap()).unwrap()
    };
    assert_eq!(protected(&s), read(&doc, json!({"op":"protection"})));
    s.undo().unwrap();
    assert_eq!(protected(&s), read(&original, json!({"op":"protection"})));
}

fn replay_utf16(source: &str, target: &str, step: &crate::manuscript::Step) -> (String, String) {
    let mut s_u16: Vec<u16> = source.encode_utf16().collect();
    let mut t_u16: Vec<u16> = target.encode_utf16().collect();
    for sp in &step.utf16_splices {
        let buf = match sp.side {
            Side::Source => &mut s_u16,
            Side::Target => &mut t_u16,
        };
        let rep: Vec<u16> = sp.text.encode_utf16().collect();
        buf.splice(sp.from_u16..sp.to_u16, rep);
    }
    (
        String::from_utf16(&s_u16).unwrap(),
        String::from_utf16(&t_u16).unwrap(),
    )
}

#[test]
fn utf16_coordinates_slices_edits_and_splices_handle_bmp_and_surrogates() {
    let mut s = ManuscriptSession::open(KEY, "甲🌙乙🚀丙", "A🌊B").unwrap();
    let stats = s.unit_stats();
    assert_eq!(stats.source_chars, 5);
    assert_eq!(stats.source_utf16, 7);
    assert_eq!(stats.target_chars, 3);
    assert_eq!(stats.target_utf16, 4);
    assert_eq!(s.text_len(Side::Source), 5);
    assert_eq!(s.text_len_utf16(Side::Source), 7);

    // Exact round-trip across every scalar boundary.
    let expected_u16 = [0, 1, 3, 4, 6, 7];
    for (scalar, &u16_off) in expected_u16.iter().enumerate() {
        assert_eq!(s.scalar_to_utf16(Side::Source, scalar).unwrap(), u16_off);
        assert_eq!(s.utf16_to_scalar(Side::Source, u16_off).unwrap(), scalar);
    }
    // Fail-closed inside surrogate pairs (u16=2 inside 🌙, u16=5 inside 🚀) and OOB.
    assert!(s.utf16_to_scalar(Side::Source, 2).is_err());
    assert!(s.utf16_to_scalar(Side::Source, 5).is_err());
    assert!(s.utf16_to_scalar(Side::Source, 8).is_err());
    assert!(s.scalar_to_utf16(Side::Source, 6).is_err());
    assert!(s.utf16_to_scalar(Side::Target, 2).is_err());

    // read_slice boundaries and OOB/inverted fail-closed.
    assert_eq!(s.read_slice(Side::Source, 0, 5).unwrap(), "甲🌙乙🚀丙");
    assert_eq!(s.read_slice(Side::Source, 1, 4).unwrap(), "🌙乙🚀");
    assert_eq!(s.read_slice(Side::Source, 2, 2).unwrap(), "");
    assert!(s.read_slice(Side::Source, 3, 2).is_err());
    assert!(s.read_slice(Side::Source, 0, 6).is_err());

    // edit_utf16 fails closed when splitting a surrogate pair without mutating state.
    let digest_before = s.state_digest().to_string();
    assert!(
        s.edit_utf16(Side::Source, 2, 3, "X".into(), false)
            .is_err()
    );
    assert!(
        s.edit_utf16(Side::Source, 1, 2, "X".into(), false)
            .is_err()
    );
    assert!(
        s.edit_utf16(Side::Source, 4, 3, "X".into(), false)
            .is_err()
    );
    assert_eq!(s.state_digest(), digest_before);

    // Valid UTF-16 edit replacing 🌙乙 (u16 1..4) with 🌊🌊.
    let step = s.edit_utf16(Side::Source, 1, 4, "🌊🌊".into(), false).unwrap();
    assert!(step.splices.is_empty());
    assert!(step.utf16_splices.is_empty());
    assert_eq!(s.read_text(Side::Source), "甲🌊🌊🚀丙");
    assert_eq!(step.stats.source_chars, 5);
    assert_eq!(step.stats.source_utf16, 8);
    assert_ne!(s.state_digest(), digest_before);

    // Multi-edit JSON batch with coord: "utf16" where the first edit shifts UTF-16 offsets.
    let before_batch_s = s.read_text(Side::Source);
    let before_batch_t = s.read_text(Side::Target);
    s.request_json(
        r#"{"op":"edit","coord":"utf16","edits":[
            {"side":"source","start":1,"end":3,"text":"X"},
            {"side":"source","start":2,"end":4,"text":"Y"}
        ]}"#,
    )
    .unwrap();
    assert_eq!(s.read_text(Side::Source), "甲XY🚀丙");
    // Undoing multi-edit produces application-order utf16_splices that replay cleanly.
    let cur_s = s.read_text(Side::Source);
    let cur_t = s.read_text(Side::Target);
    let undo_batch = s.undo().unwrap();
    assert_eq!(undo_batch.utf16_splices.len(), undo_batch.splices.len());
    assert_eq!(
        replay_utf16(&cur_s, &cur_t, &undo_batch),
        (before_batch_s.clone(), before_batch_t.clone())
    );
    // Redoing also replays identically via utf16_splices.
    let redo_batch = s.redo().unwrap();
    assert_eq!(
        replay_utf16(&before_batch_s, &before_batch_t, &redo_batch),
        (cur_s.clone(), cur_t.clone())
    );

    // Undo back to initial restores exact state_digest.
    s.undo_to(0).unwrap();
    assert_eq!(s.state_digest(), digest_before);
    assert_eq!(s.read_text(Side::Source), "甲🌙乙🚀丙");

    // Pure BMP shortcut side: coords are exact identity and fail closed on OOB.
    let bmp = ManuscriptSession::open(KEY, "甲乙丙", "abc").unwrap();
    assert_eq!(bmp.unit_stats().source_chars, bmp.unit_stats().source_utf16);
    for i in 0..=3 {
        assert_eq!(bmp.utf16_to_scalar(Side::Source, i).unwrap(), i);
        assert_eq!(bmp.scalar_to_utf16(Side::Source, i).unwrap(), i);
    }
    assert!(bmp.utf16_to_scalar(Side::Source, 4).is_err());
    assert!(bmp.scalar_to_utf16(Side::Source, 4).is_err());
}

#[test]
fn state_digest_tracks_text_metadata_and_roundtrips_through_save_and_undo() {
    let mut s = ManuscriptSession::open(KEY, "甲🌙\n\n乙", "A🌊\n\nB").unwrap();
    let d0 = s.state_digest().to_string();
    assert_eq!(d0.len(), 64);

    // mark_step does not change text or v3 state -> identical state_digest.
    s.mark_step();
    assert_eq!(s.state_digest(), d0);

    // Metadata-only change (confirm_order) changes state_digest while keeping body_digest intact.
    s.request_json(r#"{"op":"confirm_order"}"#).unwrap();
    let d_confirmed = s.state_digest().to_string();
    assert_ne!(d_confirmed, d0);

    // Reopening from save_state_json(true) yields the exact same state_digest.
    let saved = s.save_state_json(true).unwrap();
    let reopened = ManuscriptSession::from_v8_state(
        "22222222222222222222222222222222",
        "甲🌙\n\n乙",
        "A🌊\n\nB",
        &saved,
    )
    .unwrap();
    assert_eq!(reopened.state_digest(), d_confirmed);

    // Text edit changes state_digest; undoing restores exact d_confirmed and d0.
    s.edit_utf16(Side::Target, 1, 3, "Z".into(), false).unwrap();
    assert_ne!(s.state_digest(), d_confirmed);
    s.undo().unwrap();
    assert_eq!(s.state_digest(), d_confirmed);
    s.undo().unwrap();
    assert_eq!(s.state_digest(), d0);
}

#[test]
fn reuse_into_non_empty_target_invalidates_body_digest_and_roundtrips_v8_state() {
    // Open with one linked unit and one pending unit so target is non-empty when reuse runs.
    let mut s = ManuscriptSession::open_json(
        &json!({
            "op": "open",
            "key": KEY,
            "source": "甲\n\n乙",
            "target": "One",
            "units": [{"start": 0, "end": 1, "left": 0, "right": 3, "drafted": true}]
        })
        .to_string(),
    )
    .unwrap();
    // Populate cached body_digest and state_digest before Action::Reuse mutates non-empty target.
    let digest_before = s.state_digest().to_string();
    let saved_before = s.save_state_json(true).unwrap();
    assert!(!saved_before.is_empty());

    s.request_json(r#"{"op":"reuse","matches":[[[3,4],null,"Two"]]}"#)
        .unwrap();
    let digest_after = s.state_digest().to_string();
    assert_ne!(digest_after, digest_before);
    let target_after = s.read_text(Side::Target);
    assert_eq!(target_after, "One\n\nTwo");

    // save_state_json must carry the updated body digest so from_v8_state reopens cleanly.
    let saved_after = s.save_state_json(true).unwrap();
    let restored = ManuscriptSession::from_v8_state(
        "22222222222222222222222222222222",
        "甲\n\n乙",
        &target_after,
        &saved_after,
    )
    .unwrap();
    assert_eq!(restored.state_digest(), digest_after);
    assert_eq!(restored.save_state_json(true).unwrap(), saved_after);
}

#[test]
fn multicursor_pending_edits_match_flat_ownership_and_atomic_history() {
    let source = vec!["甲乙丙丁🌙戊己"; 24].join("\n\n");
    let target = vec!["abcdef"; 24].join("\n\n");
    let (mut doc, mut s) = opened(json!({
        "op":"open","key":KEY,"source":source,"target":target
    }));
    let mut seed = 918273u32;
    let mut pick = |n: usize| {
        seed = seed.wrapping_mul(1664525).wrapping_add(1013904223);
        (seed >> 8) as usize % n
    };
    let replay = |before: &Document, after: &Document, step: &crate::manuscript::Step| {
        assert_eq!(
            replay_utf16(&before.source.to_string(), &before.target.to_string(), step),
            (after.source.to_string(), after.target.to_string())
        );
        for side in [Side::Source, Side::Target] {
            let mut chars: Vec<_> = before.body(side).chars().collect();
            for e in step.splices.iter().filter(|e| e.side == side) {
                chars.splice(e.start..e.end, e.text.chars());
            }
            assert_eq!(
                chars.into_iter().collect::<String>(),
                after.body(side).to_string()
            );
        }
    };
    for round in 0..36 {
        let prior = doc.clone();
        let n = 3 + pick(2);
        let mut edits = vec![];
        for k in (0..n).rev() {
            let side = if k == 0 || pick(3) != 0 {
                Side::Source
            } else {
                Side::Target
            };
            let width = doc.body(side).len_chars() / n;
            let start = k * width + pick(width - 5);
            let end = start + pick(4);
            let text = ["月", "🌊", "\n", "", "\r\n", "x"][pick(6)];
            edits.push(json!({"side":side,"start":start,"end":end,"text":text}));
        }
        run(&mut doc, &mut s, json!({"op":"edit","edits":edits}));
        let undo = s.undo().unwrap();
        assert_eq!(undo.splices.len(), n, "round {round}");
        replay(&doc, &prior, &undo);
        check(&prior, &mut s);
        let redo = s.redo().unwrap();
        replay(&prior, &doc, &redo);
        check(&doc, &mut s);
    }
}

#[test]
fn state_rev_and_dirty_track_equal_len_edits_save_boundaries_noops_and_fork() {
    let mut s = ManuscriptSession::open(KEY, "hello", "今汐").unwrap();
    assert_eq!(s.state_rev(), 0);
    assert!(s.is_dirty());

    s.mark_saved();
    assert!(!s.is_dirty());
    assert_eq!(s.state_rev(), 0);

    // Read-only queries, write_slice_utf8, mark_step, and no-op edits do not
    // advance state_rev or dirty the session.
    let mut buf = Vec::new();
    s.write_slice_utf8(Side::Source, 0, 5, &mut buf).unwrap();
    assert_eq!(buf, b"hello");
    let _ = s.info();
    let _ = s.overview();
    let _ = s.state_digest();
    s.mark_step();
    assert_eq!(s.state_rev(), 0);
    assert!(!s.is_dirty());
    s.undo().unwrap();
    assert_eq!(s.state_rev(), 0);
    assert!(!s.is_dirty());

    // Empty insert and identical-text replacement are persisted no-ops.
    s.edit(Edit::text(Side::Source, 2, 2, String::new()), false)
        .unwrap();
    assert_eq!(s.state_rev(), 0);
    assert!(!s.is_dirty());
    s.edit(Edit::text(Side::Source, 0, 1, "h".into()), false)
        .unwrap();
    assert_eq!(s.state_rev(), 0);
    assert!(!s.is_dirty());
    s.edit_batch(
        vec![
            Edit::text(Side::Source, 1, 2, "e".into()),
            Edit::text(Side::Target, 0, 1, "今".into()),
        ],
        false,
    )
    .unwrap();
    assert_eq!(s.state_rev(), 0);
    assert!(!s.is_dirty());
    s.undo_to(0).unwrap();
    assert_eq!(s.state_rev(), 0);
    assert!(!s.is_dirty());

    // Equal-length replacement (ASCII & CJK IME) immediately advances state_rev.
    s.edit(Edit::text(Side::Source, 0, 1, "j".into()), false)
        .unwrap();
    let rev_jello = s.state_rev();
    assert!(rev_jello > 0);
    assert!(s.is_dirty());
    assert_eq!(s.read_text(Side::Source), "jello");
    s.undo().unwrap();
    assert_eq!(s.state_rev(), 0);
    assert!(!s.is_dirty());
    s.redo().unwrap();
    assert_eq!(s.state_rev(), rev_jello);
    assert!(s.is_dirty());

    s.mark_saved();
    assert!(!s.is_dirty());
    s.edit_utf16(Side::Target, 0, 1, "椿".into(), false)
        .unwrap();
    let rev_ime = s.state_rev();
    assert!(rev_ime > rev_jello);
    assert!(s.is_dirty());
    s.undo().unwrap();
    assert_eq!(s.state_rev(), rev_jello);
    assert!(!s.is_dirty());

    // mark_saved() breaks typing coalescing so a subsequent coalesce=true edit
    // opens a fresh undo boundary and cannot pollute the saved state_rev.
    let step_a = s
        .edit(Edit::text(Side::Source, 5, 5, "a".into()), true)
        .unwrap();
    let rev_a = s.state_rev();
    let step_b = s
        .edit(Edit::text(Side::Source, 6, 6, "b".into()), true)
        .unwrap();
    assert_eq!(step_b.step_id, step_a.step_id);
    let rev_ab = s.state_rev();
    assert!(rev_ab > rev_a);
    s.mark_saved();
    assert!(!s.is_dirty());

    let step_c = s
        .edit(Edit::text(Side::Source, 7, 7, "c".into()), true)
        .unwrap();
    assert_ne!(step_c.step_id, step_b.step_id);
    let rev_abc = s.state_rev();
    assert!(rev_abc > rev_ab);
    assert!(s.is_dirty());

    // Undo once returns to the exact saved state_rev -> clean.
    s.undo().unwrap();
    assert_eq!(s.read_text(Side::Source), "jelloab");
    assert_eq!(s.state_rev(), rev_ab);
    assert!(!s.is_dirty());
    // Redo returns to dirty.
    s.redo().unwrap();
    assert_eq!(s.state_rev(), rev_abc);
    assert!(s.is_dirty());
    // Undo past the saved point is dirty again; redo back to saved point is clean.
    s.undo().unwrap();
    s.undo().unwrap();
    assert_eq!(s.read_text(Side::Source), "jello");
    assert_eq!(s.state_rev(), rev_jello);
    assert!(s.is_dirty());
    s.redo().unwrap();
    assert_eq!(s.state_rev(), rev_ab);
    assert!(!s.is_dirty());

    // Branching after undo never reuses an abandoned state_rev.
    s.undo().unwrap();
    s.edit(Edit::text(Side::Source, 5, 5, "z".into()), false)
        .unwrap();
    assert!(s.state_rev() > rev_abc);
    assert!(s.is_dirty());

    // Fork clones state_rev and saved_state_rev independently.
    s.mark_saved();
    assert!(!s.is_dirty());
    let mut forked = s.fork();
    assert_eq!(forked.state_rev(), s.state_rev());
    assert!(!forked.is_dirty());
    forked
        .edit(Edit::text(Side::Source, 0, 1, "k".into()), false)
        .unwrap();
    assert!(forked.is_dirty());
    assert!(!s.is_dirty());
    forked.undo().unwrap();
    assert!(!forked.is_dirty());

    // clear_saved() drops the clean baseline.
    s.clear_saved();
    assert!(s.is_dirty());

    // Persisted structural metadata mutations advance state_rev and undo cleanly;
    // session-only mark() does not.
    let mut linked = ManuscriptSession::open(KEY, "甲", "A").unwrap();
    linked.mark_saved();
    linked.request_json(r#"{"op":"confirm_order"}"#).unwrap();
    assert!(linked.is_dirty());
    let rev_confirmed = linked.state_rev();
    linked.mark(Some(vec![[0, 1]]), Some([0, 1])).unwrap();
    assert_eq!(linked.state_rev(), rev_confirmed);
    linked.undo().unwrap();
    assert!(!linked.is_dirty());
    assert_eq!(linked.state_rev(), 0);
}

#[test]
fn begin_group_uses_local_patches_without_snapshot_and_handles_mixed_groups() {
    let (_, mut s) = opened(repeated(4));
    s.mark_saved();
    let baseline_state = s.save_state_json(true).unwrap();
    let baseline_digest = s.state_digest().to_string();
    let baseline_rev = s.state_rev();

    // Empty group and nested/invalid group calls preserve state_rev and dirty.
    s.begin_group().unwrap();
    assert!(s.begin_group().is_err());
    assert!(s.undo().is_err());
    s.end_group().unwrap();
    assert!(s.end_group().is_err());
    assert_eq!(s.state_rev(), baseline_rev);
    assert!(!s.is_dirty());

    // Local edits inside a group stay on UndoEntry::Patch (zero full snapshots).
    s.begin_group().unwrap();
    s.edit(Edit::text(Side::Target, 0, 1, "X".into()), false)
        .unwrap();
    s.edit(Edit::text(Side::Target, 3, 4, "Y".into()), false)
        .unwrap();
    s.end_group().unwrap();
    assert_eq!(s.last_transaction_snapshot_count(), 0);
    assert_eq!(s.last_transaction_change_count(), 2);
    assert!(s.is_dirty());
    let after_patch_group = s.save_state_json(true).unwrap();
    let rev_after_patch_group = s.state_rev();
    assert!(rev_after_patch_group > baseline_rev);

    let undone = s.undo().unwrap();
    assert_eq!(undone.splices.len(), 2);
    assert_eq!(s.save_state_json(true).unwrap(), baseline_state);
    assert_eq!(s.state_digest(), baseline_digest);
    assert_eq!(s.state_rev(), baseline_rev);
    assert!(!s.is_dirty());

    let redone = s.redo().unwrap();
    assert_eq!(redone.splices.len(), 2);
    assert_eq!(s.save_state_json(true).unwrap(), after_patch_group);
    assert_eq!(s.state_rev(), rev_after_patch_group);
    assert!(s.is_dirty());

    // Mixed group (Patch -> structural Snapshot -> Patch -> Snapshot) collapses
    // all post-snapshot operations into a single Snapshot.
    s.mark_saved();
    let pre_mixed = s.save_state_json(true).unwrap();
    let pre_mixed_rev = s.state_rev();
    s.begin_group().unwrap();
    s.edit(Edit::text(Side::Target, 0, 1, "Z".into()), false)
        .unwrap();
    assert_eq!(s.last_transaction_snapshot_count(), 0);
    s.mark(Some(vec![[3, 5]]), Some([3, 5])).unwrap();
    s.land([3, 5], "甲乙", "CD", false).unwrap().unwrap();
    assert_eq!(s.last_transaction_snapshot_count(), 1);
    s.edit(Edit::text(Side::Target, 0, 1, "W".into()), false)
        .unwrap();
    s.mark(Some(vec![[6, 8]]), Some([6, 8])).unwrap();
    s.land([6, 8], "甲乙", "EF", false).unwrap().unwrap();
    s.end_group().unwrap();
    assert_eq!(s.last_transaction_snapshot_count(), 1);
    assert_eq!(s.last_transaction_change_count(), 2);
    assert_eq!(s.read_text(Side::Target), "WB\nCD\nEF\nAB");
    assert!(s.is_dirty());
    let post_mixed = s.save_state_json(true).unwrap();
    let post_mixed_rev = s.state_rev();

    let undo_mixed = s.undo().unwrap();
    assert_eq!(undo_mixed.splices.len(), 4);
    assert_eq!(s.save_state_json(true).unwrap(), pre_mixed);
    assert_eq!(s.state_rev(), pre_mixed_rev);
    assert!(!s.is_dirty());

    let redo_mixed = s.redo().unwrap();
    assert_eq!(redo_mixed.splices.len(), 4);
    assert_eq!(s.save_state_json(true).unwrap(), post_mixed);
    assert_eq!(s.state_rev(), post_mixed_rev);
    assert!(s.is_dirty());
}
