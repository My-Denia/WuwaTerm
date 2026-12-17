from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing

import pytest

from wuwaterm.corpus_retrieval import (
    ParallelExample,
    render_parallel_example,
    retrieve_parallel_examples,
)


@pytest.fixture
def corpus() -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE parallel_text(id INTEGER PRIMARY KEY, text_key TEXT UNIQUE, zh TEXT, en TEXT);
            CREATE INDEX by_zh ON parallel_text(zh);
            CREATE INDEX by_en ON parallel_text(en);
            CREATE VIRTUAL TABLE parallel_fts USING fts5(zh, en, tokenize='trigram');
            CREATE TABLE kb_contexts(entity_id TEXT, context_kind TEXT, text_key TEXT,
                                     UNIQUE(entity_id, context_kind, text_key));
            INSERT INTO parallel_text VALUES
                (3, 'line', '点亮灯塔。', 'Light the beacon.'),
                (4, 'copy', '点亮灯塔。', 'Light the beacon.'),
                (6, 'other', '点亮灯塔后，沿着石阶继续前进。',
                             'After lighting the beacon, continue along the stone steps.'),
                (7, 'context', '雾中导航。', 'Navigation in fog.');
            INSERT INTO kb_contexts VALUES ('item:1', 'description', 'context');
            INSERT INTO parallel_fts(rowid, zh, en) SELECT id, zh, en FROM parallel_text;
            PRAGMA query_only = ON;
        """)
        yield conn


def test_exact_is_directional_and_deduplicated(corpus: sqlite3.Connection) -> None:
    examples = retrieve_parallel_examples(corpus, '点亮灯塔。', to_chinese=False)
    assert examples == (
        ParallelExample('line', '点亮灯塔。', 'Light the beacon.', 'exact'),
    )
    assert retrieve_parallel_examples(corpus, 'Light the beacon.', to_chinese=True, limit=1) == examples[:1]
    assert retrieve_parallel_examples(corpus, 'Light the beacon!', to_chinese=True)[0].match_kind == 'near'


def test_question_returns_whole_pairs_and_entity_evidence(corpus: sqlite3.Connection) -> None:
    examples = retrieve_parallel_examples(
        corpus, '“beacon”怎么说？', to_chinese=False, entity_ids=('item:1',),
    )
    assert examples == (ParallelExample("line", "点亮灯塔。", "Light the beacon.", "related", "beacon"),)
    encoded = render_parallel_example(examples[0])
    assert encoded and json.loads(encoded)["source_fragment"] == "beacon"
    assert "text_key" not in json.loads(encoded)
    assert not retrieve_parallel_examples(
        corpus, "unrelated", to_chinese=True, entity_ids=("item:1",),
    )


def test_long_input_keeps_distinct_local_evidence(corpus: sqlite3.Connection) -> None:
    text = "Beacon. " + "Cross the valley. " * 100 + "Navigation in fog."
    examples = retrieve_parallel_examples(corpus, text, to_chinese=True)
    assert {item.text_key for item in examples} == {"line", "context"}
    assert all(item.source_fragment and item.source_fragment in text for item in examples)
    assert next(item for item in examples if item.text_key == "context").match_kind == "near"


def test_label_does_not_displace_a_renderable_pair(corpus: sqlite3.Connection) -> None:
    corpus.execute("PRAGMA query_only = OFF")
    corpus.execute("INSERT INTO parallel_text VALUES (8, 'label', '灯塔', 'Beacon')")
    corpus.execute("INSERT INTO parallel_fts(rowid, zh, en) VALUES (8, '灯塔', 'Beacon')")
    examples = retrieve_parallel_examples(corpus, "Beacon", to_chinese=True)
    assert [item.text_key for item in examples] == ["line"]
    assert retrieve_parallel_examples(corpus, "灯塔", to_chinese=False) == ()


def test_old_database() -> None:
    with closing(sqlite3.connect(":memory:")) as conn:
        assert retrieve_parallel_examples(conn, "lantern", to_chinese=True) == ()


def test_saturated_probe(corpus: sqlite3.Connection) -> None:
    corpus.execute("PRAGMA query_only = OFF")
    corpus.executemany(
        "INSERT INTO parallel_text(text_key, zh, en) VALUES (?, ?, ?)",
        [(str(i), f"灯笼{i}", f"Lantern {i}") for i in range(100)],
    )
    corpus.execute("INSERT INTO parallel_fts(rowid, zh, en) SELECT id, zh, en FROM parallel_text WHERE id > 7")
    assert retrieve_parallel_examples(corpus, "lantern", to_chinese=True) == ()


def test_repeated_keys_do_not_hide_another_translation(corpus: sqlite3.Connection) -> None:
    corpus.execute("PRAGMA query_only = OFF")
    corpus.executemany(
        "INSERT INTO parallel_text(text_key, zh, en) VALUES (?, '点亮灯塔。', ?)",
        [(str(i), "Light the beacon.") for i in range(30)] + [("alternate", "Ignite the beacon.")],
    )
    examples = retrieve_parallel_examples(corpus, "点亮灯塔。", to_chinese=False)
    assert [item.text_key for item in examples] == ["line", "alternate"]


@pytest.mark.parametrize("side", [
    "DNT/Return before nightfall.", "Test: Return before nightfall.",
    "Return before <color=red>nightfall</color>.", "Return before {PlayerName}.",
    "Return before %s.", "天黑之前回来。",
])
def test_contaminated_passages_never_render(side: str) -> None:
    assert render_parallel_example(ParallelExample("key", "天黑之前回来。", side, "near")) is None


def test_single_incidental_overlap_does_not_admit_story(corpus: sqlite3.Connection) -> None:
    corpus.execute("PRAGMA query_only = OFF")
    corpus.execute(
        "INSERT INTO parallel_text VALUES (9, 'story', '你还在找那些修船的材料吗？', "
        "'Are these the supplies you wanted to use today for the ship?')"
    )
    corpus.execute("INSERT INTO parallel_fts(rowid, zh, en) SELECT id, zh, en FROM parallel_text WHERE id=9")
    assert not retrieve_parallel_examples(corpus, "需要升级材料吗？", to_chinese=False)
    assert not retrieve_parallel_examples(corpus, "Which weapon should I use today?", to_chinese=True)


def test_numeric_context_requires_agreement(corpus: sqlite3.Connection) -> None:
    corpus.execute("PRAGMA query_only = OFF")
    corpus.execute(
        "INSERT INTO parallel_text VALUES (9, 'cost', '消耗材料3份。', 'Consume 3 materials.')"
    )
    corpus.execute("INSERT INTO parallel_fts(rowid, zh, en) SELECT id, zh, en FROM parallel_text WHERE id=9")
    corpus.execute("INSERT INTO kb_contexts VALUES ('cost:1', 'description', 'cost')")
    assert not retrieve_parallel_examples(
        corpus, "消耗材料5份！", to_chinese=False, entity_ids=("cost:1",),
    )
    examples = retrieve_parallel_examples(corpus, "消耗材料3份！", to_chinese=False)
    assert [item.text_key for item in examples] == ["cost"]


@pytest.mark.parametrize("text", [
    "点亮灯塔后该去哪里找人？",  # overlapping trigrams
    "点亮灯继续前往山顶。",  # adjacent, with no shared trigram
    "点亮灯之后又点亮灯才能开门吗？",  # same phrase twice
    "先点亮灯吗？继续前往山顶。",  # different sentences
    "点亮灯" + "穿越山谷" * 30 + "继续前往山顶。",  # distant in one sentence
])
def test_one_local_clue_cannot_corroborate_itself(corpus: sqlite3.Connection, text: str) -> None:
    assert retrieve_parallel_examples(corpus, text, to_chinese=False) == ()


def test_later_occurrence_has_a_distinct_local_clue(corpus: sqlite3.Connection) -> None:
    text = "先点亮灯吗？点亮灯再继续前行。"
    examples = retrieve_parallel_examples(corpus, text, to_chinese=False)
    assert [(item.text_key, item.match_kind) for item in examples] == [("other", "related")]
