"""Exercise the translation lexicon against revision-bound SQLite artifacts."""

import sqlite3
from contextlib import closing

from tests.conftest import make_knowledge_db, make_terms_db
from wuwaterm.knowledge_builder import AliasSpec, EntitySpec
from wuwaterm.models import TermEntry, TermRecord
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.term_matching import GlossarySense, UnifiedLexiconScanner
from wuwaterm.translation_plan import build_translation_prompt


def test_unified_glossary_and_batch_receipts(tmp_path, monkeypatch):
    from tests._product_test_helpers import enable_llm_env

    enable_llm_env(monkeypatch)
    terms = tmp_path / "terms.db"
    kb = tmp_path / "knowledge.db"
    rows = (
        ("resonator", "哀莫西什", "Amethyst"),
        ("item", "驰行机甲", "Strider Mechsuit"),
        ("core_term", "索拉指南", "Guidebook"),
        ("speaker", "小云", "Cloudy"),
        ("speaker", "宇宙", "Cosmos"),
        ("echo", "声骸", "Echo"),
        ("core_term", "岁主", "Sentinel"),
        ("location", "叩天关", "Truthseeker's Pass"),
        ("location", "广场区", "Square"),
        ("skill", "短招", "Strider"),
        ("core_term", "潮汐任务", "Main Quests"),
    )
    revision = make_terms_db(terms, records=[
        TermRecord(kind, "fixture", str(i), "QuestType_1" if i == 10 else str(i), zh, en)
        for i, (kind, zh, en) in enumerate(rows)
    ])
    make_knowledge_db(
        kb, terms_db_revision=revision,
        entities=[
            EntitySpec("tip:1", "lore_tip", "fixture", "1", "正剧", "Main Story"),
            EntitySpec("tip:2", "lore_tip", "fixture", "2", "故事集", "Storybook"),
            EntitySpec("doc:3", "lore_doc", "fixture", "3", "旧闻", "Archive"),
            EntitySpec("actor:4", "combat_actor", "fixture", "4", "傀儡", "Puppet"),
        ],
        aliases=[AliasSpec("doc:3", "Records", "en", "curated_alias")],
    )
    with closing(sqlite3.connect(kb)) as db:
        db.execute("INSERT INTO kb_surface_prior VALUES ('Storybook','Latn','tip:2','loading_tip',1,2,0.5)")
        db.execute("INSERT INTO kb_senses VALUES ('方形画框','square','role','Camera',1,1,1,'')")
        db.executemany("INSERT INTO kb_phrases VALUES (?, ?, ?, ?, 1)", [
            ("误注", "Guidebook", 60, 1), ("合格", "Game Mode", 25, .75),
            ("未达标", "Weak Match", 24, 1), ("低分", "Low Score", 30, .74),
            ("小写", "lower title", 30, 1),
        ])
        db.commit()
    translator = SentenceTranslator(terms, knowledge_db_path=kb)
    groups = (
        "Amethyst, Strider Mechsuit, Guidebook, Cloudy, Cosmos, Echoes and Sentinel.",
        "Truthseeker’s Pass, Main Quests, Square, Records, Storybook, Game Mode.",
    )
    source = "\n\n".join(groups)
    _, plan = translator.plan_translation(source, to_chinese=True)
    assert plan is not None and plan.locks == ()
    system, user = build_translation_prompt(plan).messages
    assert user == {"role": "user", "content": f"<source>\n{source}\n</source>"}
    assert system["content"].split("<wuwa_glossary>\n")[1].splitlines() == [
        "Amethyst -> 哀莫西什 [共鸣者]", "Strider Mechsuit -> 驰行机甲 [游戏道具]",
        "Guidebook -> 索拉指南 [游戏专词]", "Cloudy -> 小云 [角色/说话人]",
        "Cosmos -> 宇宙 [角色/说话人]", "Echoes -> 声骸 [声骸]", "Sentinel -> 岁主 [游戏专词]",
        "Truthseeker's Pass -> 叩天关 [鸣潮地点]", "Main Quests -> 潮汐任务 [鸣潮任务分类]",
        "Square -> 广场区 [鸣潮地点] / 方形画框 [相机]", "Records -> 旧闻 [游戏文献/设定]",
        "Storybook -> 故事集 [加载提示标题]", "Game Mode -> 合格 [界面/活动短语]",
        "</wuwa_glossary>",
    ]
    negative = "Main Story, Puppet, game mode, Weak Match, Low Score, Lower Title, Echoing."
    assert not translator._prepare_unit(negative, to_chinese=True).locked.references
    batch = translator.prepare_batch_request(groups, source, to_chinese=True)
    first, second = batch.group_prompt_references
    assert first.knowledge_revision is None
    assert second.knowledge_revision == plan.knowledge_revision and second.knowledge_revision
    assert first.items + second.items == batch.spec.rendered_prompt_references.items
    assert any(i.entity_id == "doc:3" and i.source == "Records" for i in second.items)
    # An expansion and a composition before repeated terms must not move
    # receipts between groups. A split phrase must not enter the prompt.
    repeated = ("ﬁ Records Game", "", "Mode Cafe\u0301 Records", "records2")
    prepared = translator.prepare_batch_request(repeated, "\n\n".join(repeated), to_chinese=True)
    assert [[item.source for item in group.items] for group in prepared.group_prompt_references] == [
        ["Records"], [], ["Records"], [],
    ]
    assert [item.source for item in prepared.spec.rendered_prompt_references.items] == ["Records"]
    off = translator._prepare_unit(groups[1], to_chinese=True, retrieval_mode="off")
    assert off.knowledge_revision is None and all(r.entity_id is None for r in off.locked.references)
    assert [r.en for r in off.locked.references] == ["Truthseeker's Pass", "Main Quests", "Square"]


def test_dictionary_fallback_keeps_three_distinct_senses_in_priority_order(tmp_path):
    terms = tmp_path / "terms.db"
    make_terms_db(terms, records=[
        TermRecord(category, "fixture", str(i), str(i), zh, "Beacon")
        for i, (category, zh) in enumerate((
            ("speaker", "灯塔"), ("item", "信标"), ("weapon", "烽火"),
            ("location", "灯塔"), ("core_term", "锚点"),
        ))
    ])
    translator = SentenceTranslator(terms, knowledge_db_path=tmp_path / "absent.db")
    _, plan = translator.plan_translation("Beacon, beacon.", to_chinese=True)
    assert plan is not None
    prompt = build_translation_prompt(plan)
    assert "Beacon -> 烽火 [武器] / 锚点 [游戏专词] / 灯塔 [鸣潮地点]\n" in prompt.messages[0]["content"]
    assert [i.zh for i in prompt.rendered_references.items] == ["烽火", "锚点", "灯塔"]
    assert prompt.rendered_references.knowledge_revision is None


def test_equal_length_overlaps_use_spelling_order(tmp_path):
    terms = tmp_path / "terms.db"
    make_terms_db(terms, records=[
        TermRecord("location", "fixture", "1", "1", "乙丙", "East"),
        TermRecord("location", "fixture", "2", "2", "丙丁", "West"),
    ])
    translator = SentenceTranslator(terms)
    # 丙丁 sorts before 乙丙 and wins even though it starts later.
    unit = translator._prepare_unit("乙丙丁", to_chinese=False)
    assert [r.en for r in unit.locked.references] == ["West"]


def test_scanner_projects_compositions_and_expansions_to_source():
    scanner = UnifiedLexiconScanner(
        (), (), frozenset(),
        (
            (False, GlossarySense("鸣潮", "Wuthering Waves", "term")),
            (True, GlossarySense("Game Mode", "游戏模式", "official_phrase")),
            (True, GlossarySense("Café", "咖啡馆", "location")),
        ),
    )
    for text in ("e\u0301鸣潮ﬁ", "ﬁ鸣潮e\u0301", "\u1100\u1161鸣潮ﬁ"):
        assert [ref.source for ref in scanner.scan(text, to_chinese=False)] == ["鸣潮"]
    for expansion in ("ﬁ", "ß"):
        text = f"Cafe\u0301 Game Mode {expansion}"
        assert [ref.zh for ref in scanner.scan(text, to_chinese=True)] == ["咖啡馆", "游戏模式"]
        assert [ref.zh for ref in scanner.scan(text.lower(), to_chinese=True)] == ["咖啡馆"]

    # Unmatched lines still shift subsequent offsets. Internal line breaks
    # preserve the per-group deduplication boundary, including empty groups.
    groups = ("ﬁ\n\n鸣潮\n鸣潮", "", "가\n鸣潮，", "鸣潮")
    assert [[ref.source for ref in refs] for refs in scanner.scan_groups(groups, to_chinese=False)] == [
        ["鸣潮"], [], ["鸣潮"], ["鸣潮"],
    ]
    english = ("ß\nCafe\u0301 Game Mode", "game mode\nＧame Mode", "ﬁ\n\nCafé")
    assert [[ref.zh for ref in refs] for refs in scanner.scan_groups(english, to_chinese=True)] == [
        ["咖啡馆", "游戏模式"], ["游戏模式"], ["咖啡馆"],
    ]


def test_scanner_skips_orphaned_traditional_rows():
    scanner = UnifiedLexiconScanner(
        (TermEntry(1, "core_term", "fixture", "1", "1", "声骸", "Echo", "", ""),),
        ((99, "無主", "無主"), (1, "聲骸", "聲骸")), frozenset(),
    )
    assert [(r.source, r.en) for r in scanner.scan("無主與聲骸", to_chinese=False)] == [
        ("聲骸", "Echo"),
    ]
