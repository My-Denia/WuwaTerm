from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from wuwaterm.corpus_retrieval import retrieve_parallel_examples
from wuwaterm.dialogue_corpus import (
    DialogueText,
    dialogue_contexts,
    write_dialogue_corpus,
)
from wuwaterm.knowledge_db import initialize_knowledge_db
from wuwaterm.semantic_review_contract import MAX_CONTEXT_SCALARS


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        initialize_knowledge_db(conn)
        conn.executemany(
            "INSERT INTO parallel_text(text_key, zh, en) VALUES (?, ?, ?)",
            [
                ("a", "甲", "A"), ("b", "乙", "B"), ("c", "丙", "C"),
                ("choice", "选项", "Choice"),
                ("Speaker_7_Name", " 同名 ", "<b>Name</b>"),
                ("Speaker_8_Name", " 同名 ", "Other"),
            ],
        )
        yield conn


def _contexts(db, key, limit=8):
    return tuple(context for _, context in dialogue_contexts(db, [key], limit=limit))


def _state(*shows):
    return {
        "StateKey": "scene",
        "Actions": json.dumps([
            {"Name": "ShowTalk", "Params": {"TalkItems": items}} for items in shows
        ]),
    }


def _talk(number, key, who=7, **fields):
    return {"Type": "Talk", "Id": number, "TidTalk": key, "WhoId": who, **fields}


def test_occurrences_keep_source_order_raw_names_and_missing_text_gaps(db):
    state = _state(
        [_talk(1, "a"), _talk(0, "b"), _talk(2, "c")],
        [_talk(3, "b", 8), _talk(4, "missing"), _talk(5, "a", 99)],
    )
    assert write_dialogue_corpus(db, [state]) == 5
    db.execute("PRAGMA query_only = ON")
    first, second = _contexts(db, "b")
    assert (first.action_pos, first.item_pos, first.who_id) == (0, 1, 7)
    assert first.speaker == DialogueText("Speaker_7_Name", " 同名 ", "<b>Name</b>")
    assert first.previous == DialogueText("a", "甲", "A")
    assert first.following == DialogueText("c", "丙", "C")
    assert second.speaker == DialogueText("Speaker_8_Name", " 同名 ", "Other")
    assert second.previous is second.following is None
    assert _contexts(db, "a")[1].speaker is None
    assert _contexts(db, "missing") == ()


def test_branch_links_only_explicit_local_unambiguous_targets(db):
    jump = [{"Name": "JumpTalk", "Params": {"TalkId": 0}}]
    choice = {"TidTalkOption": "choice", "Actions": jump}
    state = _state(
        [_talk(1, "a", Options=[choice]), _talk(2, "b", Actions=jump), _talk(0, "c")],
        [_talk(1, "b", Options=[choice]), _talk(0, "a"), _talk(0, "c")],
        [_talk(1, "a", Options=[choice])],
    )
    write_dialogue_corpus(db, [state])
    first, duplicate, absent = _contexts(db, "choice")
    assert first.option_pos == 0
    assert first.speaker is first.who_id is None
    assert first.prompt == DialogueText("a", "甲", "A")
    assert first.jump == DialogueText("c", "丙", "C")
    assert duplicate.jump is absent.jump is None
    branch = _contexts(db, "b")[0]
    assert branch.previous is branch.following is None
    assert branch.jump == first.jump


def test_lookup_caps_repeated_hits_without_losing_occurrences(db):
    assert write_dialogue_corpus(db, [_state([_talk(i, "a") for i in range(12)])]) == 12
    assert _contexts(db, "a", limit=-1) == ()
    assert [r.item_pos for r in _contexts(db, "a", limit=8)] == list(range(8))


def test_branch_breaks_only_local_edges_and_jump_destination(db):
    jump = [{"Name": "JumpTalk", "Params": {"TalkId": 4}}]
    write_dialogue_corpus(db, [_state([
        _talk(9, "a"), _talk(0, "b"),
        _talk(2, "c", Options=[{"TidTalkOption": "choice", "Actions": jump}]),
        _talk(3, "a"), _talk(4, "b"), _talk(5, "c"),
    ])])
    first, target = _contexts(db, "b")
    assert first.previous == DialogueText("a", "甲", "A")
    assert first.following is target.previous is None
    assert target.following == DialogueText("c", "丙", "C")


def test_source_neighbors_rank_only_admitted_pairs_before_limit(db):
    source = "Activate the central beacon."
    db.executemany(
        "INSERT INTO parallel_text(text_key, zh, en) VALUES (?, ?, ?)",
        [
            ("first", "启动中心信标。", source),
            ("second", "开启中央信标。", source),
            ("duplicate", "开启中央信标。", source),
            ("north", "往北走。", "Travel north."),
            ("south", "往南走。", "Travel south."),
            ("common", "等待援军。", "Await reinforcements."),
        ],
    )
    db.execute("INSERT INTO parallel_fts(parallel_fts) VALUES ('rebuild')")
    write_dialogue_corpus(db, [_state(
        [_talk(5, "north"), _talk(0, "first"), _talk(1, "south")],
        [_talk(5, "south"), _talk(0, "duplicate"), _talk(1, "north")],
        [_talk(2, "common"), _talk(1, "first")],
        [_talk(1, "common"), _talk(2, "second")],
        [_talk(3, "common"), _talk(4, "duplicate")],
    )])

    def top(text=source, before=""):
        return retrieve_parallel_examples(
            db, text, to_chinese=True, before_source=before, limit=1
        )[0]

    baseline = top()
    assert baseline.text_key == "first"
    assert top(before="Travel south.").zh == "开启中央信标。"
    assert top(before="Travel north.\r\nTravel south.\n  ").zh == "开启中央信标。"
    assert top(before="Travel south.\nAwait reinforcements.") == baseline
    assert top(before="Earlier sentence. Travel south.") == baseline
    assert top(before="Travel south.".ljust(MAX_CONTEXT_SCALARS)) == baseline
    assert top(before="Travel north.") == top(before="Await reinforcements.") == baseline
    assert top(before="Unrelated message.") == top(before=source) == baseline
    assert top("Activate the central beacon!", "Travel south.").zh == "启动中心信标。"
    assert top(source + " Travel south.", "Travel south.").zh == "启动中心信标。"
    assert top(source + " Travel north.").zh == "开启中央信标。"
    assert top(source + " Travel south.").zh == "启动中心信标。"
    assert top(source + " Wait here. Travel north.").zh == "启动中心信标。"

    # An incomplete occurrence sample must not favor the first supporting row.
    write_dialogue_corpus(db, [_state([_talk(i, "duplicate") for i in range(400)])])
    assert top(before="Travel south.") == baseline


def test_multisentence_dialogue_keeps_line_boundaries(db):
    source = "Oh... Activate the central beacon."
    db.executemany(
        "INSERT INTO parallel_text(text_key, zh, en) VALUES (?, ?, ?)",
        [
            ("first", "哦，启动中心信标。", source),
            ("second", "嗯，开启中央信标。", source),
            ("next", "什么？！", "Travel north?!"),
        ],
    )
    db.execute("INSERT INTO parallel_fts(parallel_fts) VALUES ('rebuild')")
    write_dialogue_corpus(db, [_state([_talk(1, "second"), _talk(2, "next")])])

    def selected(text):
        hits = retrieve_parallel_examples(db, text, to_chinese=True)
        return next(hit.text_key for hit in hits if hit.en == source)

    assert selected(source + "\nTravel north?!") == "second"
    assert selected(source + "\n" + source + "\nTravel north?!") == "first"


def test_option_uses_its_own_prompt_without_crossing_a_branch(db):
    db.executemany(
        "INSERT INTO parallel_text(text_key, zh, en) VALUES (?, ?, ?)",
        [
            ("first", "穿越石桥。", "Cross the stone bridge."),
            ("second", "穿越石桥。", "Cross the rock bridge."),
            ("ask", "选择哪条路线？", "Which path?"),
            ("other", "山路已封闭。", "Mountain closed."),
        ],
    )
    write_dialogue_corpus(db, [_state([
        _talk(4, "other"), _talk(0, "ask", Options=[{"TidTalkOption": "second"}]),
    ])])
    for before, expected in (("山路已封闭。", "first"), ("选择哪条路线？", "second")):
        hits = retrieve_parallel_examples(
            db, "穿越石桥。", to_chinese=False, before_source=before, limit=1
        )
        assert hits[0].text_key == expected
