//! Drive independent ID generators through the snapshot and session APIs.
use serde_json::{Value, json};
use wuwaterm_text_kernel::manuscript::{Document, Edit, ManuscriptSession, Side, execute};

const KEY: &str = "11111111111111111111111111111111";

fn read(doc: &Document, cmd: Value) -> Value {
    let (next, out) = execute(Some(doc), &cmd.to_string()).unwrap();
    assert!(next.is_none());
    serde_json::from_str::<Value>(&out).unwrap()[1].take()
}

fn opened(input: Value) -> (Document, ManuscriptSession) {
    let input = input.to_string();
    (
        execute(None, &input).unwrap().0.unwrap(),
        ManuscriptSession::open_json(&input).unwrap(),
    )
}

fn run(doc: &mut Document, s: &mut ManuscriptSession, cmd: Value) {
    let input = cmd.to_string();
    let (next, out) = execute(Some(doc), &input).unwrap();
    let old: Value = serde_json::from_str(&out).unwrap();
    let result: Value = serde_json::from_str(&s.request_json(&input).unwrap()).unwrap();
    if cmd["op"] == "edit" {
        assert_eq!(result["delta"], old[0]["delta"], "{input}");
    }
    if next.is_some() {
        compare_info(s, old[0].clone());
    }
    if cmd["op"] == "land" {
        assert_eq!(result["landing"], old[1]);
    }
    if let Some(next) = next {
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
        let (_, original) =
            execute(Some(doc), &json!({"op":"save","draft":draft}).to_string()).unwrap();
        assert_eq!(format!("[null,{saved}]"), original);
    }
    let mut stats = read(doc, json!({"op":"unit_stats"}));
    for side in [Side::Source, Side::Target] {
        let name = if side == Side::Source {
            "source"
        } else {
            "target"
        };
        let body = read(doc, json!({"op":"text","side":side}));
        let chars = body.as_str().unwrap().chars();
        stats[format!("{name}_non_ws_chars")] = json!(
            chars
                .clone()
                .filter(|&c| !wuwaterm_text_kernel::text_spans::is_py_isspace(c))
                .count()
        );
        let len = chars.count();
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
    let updated = execute(Some(&doc), &input).unwrap().0.unwrap();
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
        let (_, output) = execute(None, &input.to_string()).unwrap();
        let info = serde_json::from_str::<Value>(&output).unwrap()[0].clone();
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
        json!({"op":"open","key":KEY,"source":"甲乙丙","target":"ABC",
        "alignments":[{"source":{"start":0,"end":1},"target":{"start":2,"end":3}},
                      {"source":{"start":1,"end":2},"target":{"start":1,"end":2}},
                      {"source":{"start":2,"end":3},"target":{"start":0,"end":1}}]}),
    );
    verify(
        &doc,
        &mut s,
        vec![[[1, 2], [1, 2]], [[0, 2], [0, 3]], [[0, 3], [0, 3]]],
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
    let (doc, _) = execute(
        Some(&doc),
        r#"{"op":"edit","edits":[{"side":"target","start":1,"end":1,"text":"x"}]}"#,
    )
    .unwrap();
    assert_eq!(
        json!(s.review_range(8, false, 0, 2).unwrap()),
        read(
            &doc.unwrap(),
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
