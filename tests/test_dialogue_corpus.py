from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from wuwaterm.dialogue_corpus import (
    DialogueText,
    dialogue_contexts,
    write_dialogue_corpus,
)
from wuwaterm.knowledge_db import initialize_knowledge_db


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


def test_test_states_are_excluded_before_parsing_actions(db):
    show = _state([_talk(1, "a")])
    keep = (
        "剧情_序章", "Quest_attempt", "Quest_contest", "Quest_latest", "Quest_temperature",
        "Quest_contemporary", "Quest_protest", "Quest_demonstrate", "Quest_CONTEST", "Quest_TEMPERATURE",
    )
    exclude = (
        "剧情_GMIsland_1_1", "剧情_InteractTest_01", "剧情_测试_01", "Quest_test_01",
        "Quest_Demo_01", "Quest_Temp_01", "剧情测试", "DEMO", "NPCFlowTest",
    )
    states = [dict(show, StateKey=key) for key in (*keep, *exclude)]
    states.append({"StateKey": "test_invalid", "Actions": "invalid"})
    assert write_dialogue_corpus(db, states) == len(keep)
    assert {row[0] for row in db.execute("SELECT state_key FROM dialogue_occurrence")} == set(keep)
