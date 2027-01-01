use super::*;
use crate::manuscript::Step;

fn replay(text: &str, step: &Step) -> String {
    let mut chars: Vec<_> = text.chars().collect();
    for e in &step.splices {
        chars.splice(e.start..e.end, e.text.chars());
    }
    chars.into_iter().collect()
}

#[test]
fn typing_and_deleting_through_an_empty_side_each_take_one_slot() {
    let mut s = ManuscriptSession::open(KEY, "", "").unwrap();
    let initial = s.save_state_json(true).unwrap();
    let typed = "🌙".repeat(52);
    for i in 0..52 {
        let step = s
            .edit(Edit::text(Side::Source, i, i, "🌙".into()), i > 0)
            .unwrap();
        assert_eq!(step.tx_id, 1);
    }
    let undo = s.undo().unwrap();
    assert_eq!(undo.splices.len(), 1);
    assert_eq!(replay(&typed, &undo), "");
    assert_eq!(s.save_state_json(true).unwrap(), initial);
    assert_eq!(replay("", &s.redo().unwrap()), typed);

    let text = format!("{typed}甲乙丙");
    for backwards in [true, false] {
        let mut s = ManuscriptSession::open(KEY, &text, "").unwrap();
        let before = s.save_state_json(true).unwrap();
        for i in 0..55 {
            let at = if backwards { 54 - i } else { 0 };
            let edit = Edit::text(Side::Source, at, at + 1, String::new());
            assert_eq!(s.edit(edit, i > 0).unwrap().tx_id, 1);
        }
        let after = s.save_state_json(true).unwrap();
        assert_eq!(s.unit_stats().source_chars, 0);
        assert_eq!(replay("", &s.undo().unwrap()), text);
        assert_eq!(s.save_state_json(true).unwrap(), before);
        assert!(s.undo().is_err());
        assert_eq!(replay(&text, &s.redo().unwrap()), "");
        assert_eq!(s.save_state_json(true).unwrap(), after);
    }
}

#[test]
fn mixed_typing_keeps_exact_occurrences_and_matches_flat_recomputation() {
    let (mut doc, mut s) = opened(json!({"op":"open","key":KEY,"source":"甲乙","target":"AAAA",
        "units":[{"start":0,"end":1,"left":0,"right":2},{"start":1,"end":2,"left":2,"right":4}]}));
    let original = doc.clone();
    // Correct a typo at AA|AA, then delete the first A of the right unit.
    for (start, end, text) in [(2, 2, "🌙"), (2, 3, ""), (2, 2, "A"), (3, 4, "")] {
        run(&mut doc, &mut s, json!({"op":"edit","coalesce":true,"edits":[
            {"side":"target","start":start,"end":end,"text":text}
        ]}));
        assert_eq!(s.step_id(), 1);
    }
    assert_eq!(s.step_unit(Side::Target, 0, 0).unwrap().target_end, Some(3));
    let undo = s.undo().unwrap();
    assert_eq!(replay("AAAA", &undo), "AAAA");
    assert_eq!(json!(undo.splices), json!([
        {"side":"target","start":3,"end":3,"text":"A"},
        {"side":"target","start":2,"end":3,"text":""}
    ]));
    check(&original, &mut s);
    let redo = s.redo().unwrap();
    assert_eq!(replay("AAAA", &redo), "AAAA");
    assert_eq!(json!(redo.splices), json!([
        {"side":"target","start":2,"end":2,"text":"A"},
        {"side":"target","start":3,"end":4,"text":""}
    ]));
    check(&doc, &mut s);
}

#[test]
fn typing_stops_at_line_breaks_replacements_moves_and_explicit_boundaries() {
    for (start, end, text, join) in [
        (1, 1, "\n", true),
        (1, 2, "", true),
        (1, 2, "ab", true),
        (1, 1, "ab", true),
        (0, 0, "z", true),
        (1, 1, "z", false),
    ] {
        let source = if text.is_empty() { "\n甲" } else { "甲乙" };
        let mut s = ManuscriptSession::open(KEY, source, "").unwrap();
        s.edit(Edit::text(Side::Source, 0, 0, "x".into()), false)
            .unwrap();
        let typed = s.save_state_json(true).unwrap();
        let edit = Edit::text(Side::Source, start, end, text.into());
        assert_eq!(s.edit(edit, join).unwrap().tx_id, 2);
        assert_eq!(s.undo().unwrap().step_id, 1);
        assert_eq!(s.save_state_json(true).unwrap(), typed);
    }
}

#[test]
fn decisions_and_edits_share_one_cursor_and_one_retention_limit() {
    let (_, mut s) = opened(repeated(2));
    s.review_slice(0, 2).unwrap();
    let initial = s.save_state_json(true).unwrap();
    let json = s.request_json(r#"{"op":"mark_step"}"#).unwrap();
    let receipt: Value = serde_json::from_str(&json).unwrap();
    assert_eq!(receipt["tx_id"], 1);
    assert_eq!(receipt["review"]["changed_windows"], json!([]));
    assert_eq!(receipt["splices"], json!([]));
    let insert = || Edit::text(Side::Target, 1, 1, "🌙".into());
    let edit = s.edit(insert(), true).unwrap();
    let after = s.save_state_json(true).unwrap();
    let mark = s.mark_step();
    assert_eq!((edit.tx_id, mark.tx_id), (2, 3));
    for id in [3, 2, 1] {
        let step = s.undo().unwrap();
        assert_eq!((step.step_id, step.tx_id), (id - 1, id));
        assert_eq!(step.can_undo, id > 1);
        assert!(step.can_redo);
        assert_eq!(step.splices.is_empty(), id != 2);
        let expected = if id == 3 { &after } else { &initial };
        assert_eq!(&s.save_state_json(true).unwrap(), expected);
    }
    for id in 1..=3 {
        let step = s.redo().unwrap();
        assert_eq!((step.step_id, step.tx_id), (id, id));
        assert_eq!(step.can_redo, id < 3);
        assert_eq!(step.splices.is_empty(), id != 2);
        let expected = if id == 1 { &initial } else { &after };
        assert_eq!(&s.save_state_json(true).unwrap(), expected);
    }
    for _ in 4..=50 {
        assert!(s.mark_step().evicted_tx_ids.is_empty());
    }
    assert_eq!(s.mark_step().evicted_tx_ids, [1]);
    assert_eq!(s.mark_step().evicted_tx_ids, [2]);
    assert!(s.undo_to(1).is_err());
    s.undo_to(49).unwrap();
    let branch = s.edit(insert(), true).unwrap();
    assert_eq!(branch.tx_id, 53);
    assert_eq!(branch.truncated_tx_ids, [50, 51, 52]);
    assert!(branch.evicted_tx_ids.is_empty());
    assert!(s.redo().is_err());
    s.undo().unwrap();
    s.begin_group().unwrap();
    let reserved = s.mark_step();
    assert_eq!(reserved.truncated_tx_ids, [53]);
    let grouped = s.edit(insert(), true).unwrap();
    assert_eq!(grouped.tx_id, reserved.tx_id);
    assert!(grouped.truncated_tx_ids.is_empty());
    s.end_group().unwrap();
    assert_eq!(s.undo().unwrap().step_id, 49);
    assert_eq!(s.save_state_json(true).unwrap(), after);
}
