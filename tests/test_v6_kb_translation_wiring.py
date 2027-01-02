"""Exercise the A1+ translation lexicon against revision-bound SQLite artifacts."""

import json
import sqlite3
from contextlib import closing

from tests.conftest import make_knowledge_db, make_terms_db
from wuwaterm.knowledge_builder import AliasSpec, EntitySpec
from wuwaterm.models import TermEntry, TermRecord
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.term_matching import GlossarySense, UnifiedLexiconScanner
from wuwaterm.translation_plan import (
    STATIC_PROMPT_EN_ZH,
    build_translation_prompt,
)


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
        ("core_term", "岁主", "Sentinel"),
        ("location", "叩天关", "Truthseeker's Pass"),
        ("location", "广场区", "Square"),
        ("skill", "短招", "Strider"),
        ("core_term", "【静质量能】", "Rest Mass Energy"),
        ("core_term", "【相对动能】", "Relative Momentum"),
        ("core_term", "莫塔里", "Montelli"),
        ("speaker", "伊费尔家族", "The Montelli Family"),
        ("speaker", "轻云", "Qingyun"),
        ("resonator", "卡提希娅", "Cartethyia"),
        ("speaker", "卡提修雅", "Cartethyia"),
        ("resonator", "心", "Hsin"),
    )
    revision = make_terms_db(terms, records=[
        TermRecord(kind, "fixture", str(i), str(i), zh, en)
        for i, (kind, zh, en) in enumerate(rows)
    ])
    make_knowledge_db(
        kb, terms_db_revision=revision,
        entities=[
            EntitySpec("tip:1", "lore_tip", "fixture", "1", "正剧", "Main Story"),
            EntitySpec("tip:2", "lore_tip", "fixture", "2", "旧故事集", "Old Storybook"),
            EntitySpec("doc:3", "lore_doc", "fixture", "3", "旧闻纪事", "Old Chronicle"),
            EntitySpec("actor:4", "combat_actor", "fixture", "4", "傀儡", "Puppet"),
            EntitySpec("sonata_fetter:15", "sonata_fetter", "fixture", "15", "轻云出月", "Moonlit Clouds"),
            EntitySpec("term:120903", "term", "fixture", "120903", "【静质量能】", "Rest Mass Energy"),
            EntitySpec("term:120904", "term", "fixture", "120904", "【相对动能】", "Relative Momentum"),
        ],
        aliases=[
            AliasSpec("doc:3", "Old Records", "en", "curated_alias"),
            AliasSpec("sonata_fetter:15", "轻云套", "zh", "derived_sonata_short", "official_derived"),
            AliasSpec("sonata_fetter:15", "Moonlit", "en", "community_abbrev_ctx", "community_curated"),
        ],
    )
    with closing(sqlite3.connect(kb)) as db:
        db.execute("INSERT INTO kb_surface_prior VALUES ('Old Storybook','Latn','tip:2','loading_tip',1,2,0.5)")
        db.execute("INSERT INTO kb_senses VALUES ('方形画框','square','role','Camera',1,1,1,'')")
        db.executemany("INSERT INTO kb_phrases VALUES (?, ?, ?, ?, 1)", [
            ("误注", "Guidebook", 60, 1), ("合格", "Game Mode", 25, .75),
            ("未达标", "Weak Match", 24, 1), ("低分", "Low Score", 30, .74),
            ("小写", "lower title", 30, 1),
        ])
        db.execute(
            "INSERT INTO kb_atomic_facts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "fact-mornye",
                "combat_mechanic",
                "莫宁(Mornye)战斗机制：静质量能(Relative Momentum)",
                json.dumps([["莫宁", "mornye"]], ensure_ascii=False),
                json.dumps(["relative momentum", "静质量能"], ensure_ascii=False),
                9,
                "roleskillfighttrick:120901/skillinput:120906",
                "莫宁",
                "Mornye",
            ),
        )
        db.commit()
    translator = SentenceTranslator(terms, knowledge_db_path=kb)
    groups = (
        "Amethyst, Strider Mechsuit, Guidebook, Cloudy, Cosmos, Sentinel, Cartethyia, The Montelli Family, Moonlit.",
        "Truthseeker’s Pass, Square, Old Records, Old Storybook, Game Mode, Forte Circuit.",
    )
    source = "\n\n".join(groups)
    _, plan = translator.plan_translation(source, to_chinese=True)
    assert plan is not None and plan.locks == ()
    system, user = build_translation_prompt(plan).messages
    # System prompt is pure static; dynamic <reference> lives in user message before <source>.
    assert system == {"role": "system", "content": STATIC_PROMPT_EN_ZH}
    assert "<reference>\n" in user["content"] and user["content"].endswith(f"<source>\n{source}\n</source>")
    assert "<context_notes>" not in user["content"] and "Forte:" not in user["content"]
    # Tiered R1b <reference>: high-confidence official terms vs optional/ambiguous candidates
    # (including community_*_ctx alias Moonlit), while speaker typo (卡提修雅) and conflicting
    # speaker (伊费尔家族) stay filtered and standalone Montelli -> 莫塔里 is preserved.
    high_lines = user["content"].split("<high_confidence_terms>\n")[1].split("\n</high_confidence_terms>")[0].splitlines()
    assert high_lines == [
        "Amethyst -> 哀莫西什 [共鸣者]", "Guidebook -> 索拉指南 [游戏专词]",
        "Sentinel -> 岁主 [游戏专词]", "Cartethyia -> 卡提希娅 [共鸣者]",
        "Montelli -> 莫塔里 [游戏专词]", "Truthseeker's Pass -> 叩天关 [鸣潮地点]",
        "Square -> 广场区 [鸣潮地点]", "Old Records -> 旧闻纪事 [游戏文献/设定]",
        "Old Storybook -> 旧故事集 [加载提示标题]",
    ]
    amb_lines = user["content"].split("<ambiguous_candidates>\n")[1].split("\n</ambiguous_candidates>")[0].splitlines()
    assert amb_lines[0].startswith("[Optional candidates")
    assert amb_lines[1:] == [
        "Strider Mechsuit -> 驰行机甲 [游戏道具]", "Cloudy -> 小云 [角色/说话人]",
        "Cosmos -> 宇宙 [角色/说话人]", "Moonlit -> 轻云出月 [玩家常用词]",
        "Square -> 方形画框 [相机]", "Game Mode -> 合格 [界面/活动短语]",
    ]
    negative = "Main Story, Puppet, Weak Match, Low Score, Lower Title, Echoing."
    assert not translator._prepare_unit(negative, to_chinese=True).references
    lower_phrase = translator._prepare_unit("game mode", to_chinese=True).references
    assert [(r.source, r.zh, r.ambiguous) for r in lower_phrase] == [("game mode", "合格", True)]

    # Bidirectional 【】 stripping, derived_sonata_short, 轻云->Qingyun drop, and 心->Hsin suppression.
    zh_unit = translator._prepare_unit(
        "莫宁带轻云套回复静质量能和相对动能，大家都很开心。", to_chinese=False
    )
    zh_pairs = {(r.source, r.en) for r in zh_unit.references}
    assert ("静质量能", "Rest Mass Energy") in zh_pairs
    assert ("相对动能", "Relative Momentum") in zh_pairs
    assert ("轻云套", "Moonlit Clouds") in zh_pairs
    assert all(r.en != "Qingyun" and r.en != "Hsin" for r in zh_unit.references)

    batch = translator.prepare_batch_request(groups, source, to_chinese=True)
    first, second = batch.group_prompt_references
    assert first.knowledge_revision == plan.knowledge_revision and first.knowledge_revision
    assert second.knowledge_revision == plan.knowledge_revision and second.knowledge_revision
    assert any(i.entity_id == "sonata_fetter:15" and i.source == "Moonlit" for i in first.items)
    assert any(i.entity_id == "doc:3" and i.source == "Old Records" for i in second.items)
    # An expansion and a composition before repeated terms must not move
    # receipts between groups. A split phrase must not enter the prompt.
    repeated = ("ﬁ Amethyst Old Records Game", "", "Mode Cafe\u0301 Old Records", "records2")
    prepared = translator.prepare_batch_request(repeated, "\n\n".join(repeated), to_chinese=True)
    assert [[item.source for item in group.items] for group in prepared.group_prompt_references] == [
        ["Amethyst", "Old Records"], [], ["Old Records"], [],
    ]
    assert [item.source for item in prepared.spec.rendered_prompt_references.items] == [
        "Amethyst", "Old Records"
    ]
    off = translator._prepare_unit(groups[1], to_chinese=True, retrieval_mode="off")
    assert off.knowledge_revision is None and all(r.entity_id is None for r in off.references)
    assert [r.en for r in off.references] == ["Truthseeker's Pass", "Square"]


def test_atomic_facts_sink_clean_titles_and_repaired_mechanics_into_lexicon(tmp_path):
    terms = tmp_path / "terms.db"
    kb = tmp_path / "knowledge.db"
    revision = make_terms_db(
        terms,
        records=[
            TermRecord("resonator", "fixture", "1", "1", "莫宁", "Mornye"),
            TermRecord("core_term", "fixture", "2", "2", "【静质量能】", "Rest Mass Energy"),
            TermRecord("core_term", "fixture", "3", "3", "【相对动能】", "Relative Momentum"),
            TermRecord("speaker", "fixture", "4", "4", "伊莱", "Elaine"),
            TermRecord("speaker", "fixture", "5", "5", "梅塔", "Merta"),
        ],
    )
    make_knowledge_db(
        kb,
        terms_db_revision=revision,
        entities=[
            EntitySpec("term:120903", "term", "fixture", "120903", "【静质量能】", "Rest Mass Energy"),
            EntitySpec("term:120904", "term", "fixture", "120904", "【相对动能】", "Relative Momentum"),
            EntitySpec("term:rune", "term", "fixture", "rune", "符文", "Rune"),
        ],
    )
    with closing(sqlite3.connect(kb)) as db:
        db.executemany(
            "INSERT INTO kb_atomic_facts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "fact-mornye", "combat_mechanic", "莫宁(Mornye)战斗机制：静质量能(Relative Momentum)",
                    json.dumps([["莫宁", "mornye"]], ensure_ascii=False),
                    json.dumps(["relative momentum", "静质量能"], ensure_ascii=False),
                    9, "roleskillfighttrick:120901/skillinput:120906", "莫宁", "Mornye",
                ),
                (
                    "fact-trance", "combat_mechanic", "坎特蕾拉(Cantarella)战斗机制：迷离(Trance) / 颤栗(Shiver)",
                    json.dumps([["坎特蕾拉", "cantarella"]], ensure_ascii=False),
                    json.dumps(["迷离", "trance"], ensure_ascii=False), 9, "src-trance", "坎特蕾拉", "Cantarella",
                ),
                (
                    "fact-bad-runes", "combat_mechanic", "莫宁(Mornye)战斗机制：异能(Runes)",
                    json.dumps([["莫宁", "mornye"]], ensure_ascii=False),
                    json.dumps(["异能", "runes"], ensure_ascii=False), 9, "src-bad", "莫宁", "Mornye",
                ),
                (
                    "fact-elaine", "favor_address", "露希尔(Lucielle)称伊蕾因(Elaine)为「伊蕾因小姐」(Lady Elaine)",
                    json.dumps([["伊蕾因", "elaine"]], ensure_ascii=False), "[]", 8, "fw1", "伊蕾因", "Elaine",
                ),
                (
                    "fact-prof", "favor_address", "莫宁(Mornye)职称:教授(Professor)",
                    json.dumps([["莫宁", "mornye"]], ensure_ascii=False), "[]", 9, "fw2", "莫宁", "Mornye",
                ),
                (
                    "fact-det", "favor_address", "露希尔(Lucielle)称格尔黛(Gordia)为「警探」(Detective)",
                    json.dumps([["格尔黛", "gordia"]], ensure_ascii=False), "[]", 10, "fw3", "格尔黛", "Gordia",
                ),
                (
                    "fact-meta", "favor_address", "梅塔(Meta)在莉莉语音中代词为「祂」(it)",
                    json.dumps([["梅塔", "meta"]], ensure_ascii=False), "[]", 11, "fw4", "梅塔", "Meta",
                ),
            ],
        )
        db.commit()
    translator = SentenceTranslator(terms, knowledge_db_path=kb)
    zh_unit = translator._prepare_unit(
        "莫宁教授回复静质量能和相对动能，释放迷离与颤栗，遇到伊蕾因小姐、格尔黛警探和梅塔，并回复异能。",
        to_chinese=False,
    )
    zh_pairs = {(r.source, r.en) for r in zh_unit.references}
    assert {
        ("莫宁教授", "Professor Mornye"),
        ("静质量能", "Rest Mass Energy"),
        ("相对动能", "Relative Momentum"),
        ("迷离", "Trance"),
        ("颤栗", "Shiver"),
        ("伊蕾因小姐", "Lady Elaine"),
        ("格尔黛警探", "Detective Gordia"),
        ("梅塔", "Meta"),
    } <= zh_pairs
    assert ("静质量能", "Relative Momentum") not in zh_pairs
    assert ("梅塔", "Merta") not in zh_pairs
    assert all(r.source != "异能" and r.en != "Runes" for r in zh_unit.references)

    en_unit = translator._prepare_unit("Lady Elaine met Elaine, Meta, and Detective Gordia.", to_chinese=True)
    en_pairs = {(r.source, r.zh) for r in en_unit.references}
    assert {("Lady Elaine", "伊蕾因小姐"), ("Elaine", "伊蕾因"), ("Meta", "梅塔"), ("Detective Gordia", "格尔黛警探")} <= en_pairs
    assert ("Elaine", "伊莱") not in en_pairs
    # Data-driven pronoun notes attach directly to Meta / 梅塔 without <context_notes>.
    meta_en = next(r for r in en_unit.references if r.source == "Meta")
    assert meta_en.note == "官方中文代词用「祂」"
    meta_zh = next(r for r in zh_unit.references if r.source == "梅塔")
    assert meta_zh.note == "official English pronoun: it"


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
    _, plan_hi = translator.plan_translation("Beacon.", to_chinese=True)
    assert plan_hi is not None
    prompt_hi = build_translation_prompt(plan_hi)
    assert "<high_confidence_terms>\nBeacon -> 烽火 [武器] / 锚点 [游戏专词] / 灯塔 [鸣潮地点]\n</high_confidence_terms>" in prompt_hi.messages[1]["content"]
    assert [i.zh for i in prompt_hi.rendered_references.items] == ["烽火", "锚点", "灯塔"]
    assert prompt_hi.rendered_references.knowledge_revision is None

    # Mixing capitalized Beacon with lowercase beacon conservatively demotes the
    # merged surface to <ambiguous_candidates> instead of polluting <high_confidence_terms>.
    _, plan = translator.plan_translation("Beacon, beacon.", to_chinese=True)
    assert plan is not None
    prompt = build_translation_prompt(plan)
    assert "<high_confidence_terms>" not in prompt.messages[1]["content"]
    assert "Beacon -> 烽火 [武器] / 锚点 [游戏专词] / 灯塔 [鸣潮地点]" in prompt.messages[1]["content"]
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
    assert [r.en for r in unit.references] == ["West"]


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
        # All-lowercase English occurrences route to ambiguous_candidates with lowercase display.
        lower_refs = scanner.scan(text.lower(), to_chinese=True)
        assert [(r.source, r.zh, r.ambiguous) for r in lower_refs] == [
            ("cafe\u0301", "咖啡馆", True), ("game mode", "游戏模式", True),
        ]

    # Unmatched lines still shift subsequent offsets. Internal line breaks
    # preserve the per-group deduplication boundary, including empty groups.
    groups = ("ﬁ\n\n鸣潮\n鸣潮", "", "가\n鸣潮，", "鸣潮")
    assert [[ref.source for ref in refs] for refs in scanner.scan_groups(groups, to_chinese=False)] == [
        ["鸣潮"], [], ["鸣潮"], ["鸣潮"],
    ]
    english = ("ß\nCafe\u0301 Game Mode", "game mode\nＧame Mode", "ﬁ\n\nCafé")
    assert [[(ref.source, ref.zh, ref.ambiguous) for ref in refs] for refs in scanner.scan_groups(english, to_chinese=True)] == [
        [("Café", "咖啡馆", False), ("Game Mode", "游戏模式", True)],
        [("Game Mode", "游戏模式", True)],
        [("Café", "咖啡馆", False)],
    ]


def test_scanner_skips_orphaned_traditional_rows():
    scanner = UnifiedLexiconScanner(
        (TermEntry(1, "core_term", "fixture", "1", "1", "声骸", "Echo", "", ""),),
        ((99, "無主", "無主"), (1, "聲骸", "聲骸")), frozenset(),
    )
    assert [(r.source, r.en) for r in scanner.scan("無主與聲骸", to_chinese=False)] == [
        ("聲骸", "Echo"),
    ]


def test_project_hits_fast_path_fullwidth_vs_true_nfkc_expansions():
    from wuwaterm.term_matching import _is_nfkc_1to1_line

    # Fullwidth punctuation and digits are strictly 1:1 under NFKD/NFKC.
    assert _is_nfkc_1to1_line("今汐，在（黑海岸）：１２３！")
    # True NFKC expansions, combining marks, and halfwidth katakana sound marks
    # must reject the 1:1 fast path and fall back to exact _source_spans.
    for non_1to1 in ("ﬁ", "™", "…", "e\u0301", "ｶﾞﬁ", "é\u031b"):
        assert not _is_nfkc_1to1_line(f"鸣潮{non_1to1}"), non_1to1

    scanner = UnifiedLexiconScanner(
        (), (), frozenset(),
        (
            (False, GlossarySense("鸣潮", "Wuthering Waves", "term")),
            (False, GlossarySense("声骸", "Echo", "echo")),
        ),
    )
    # Fullwidth punctuation line (whole-doc 1:1 fast path)
    refs_fw = scanner.scan("（鸣潮），声骸！", to_chinese=False)
    assert [(r.source, r.en) for r in refs_fw] == [("鸣潮", "Wuthering Waves"), ("声骸", "Echo")]
    # Mixed batch: one 1:1 fullwidth line and one line with ellipsis/trademark/halfwidth voice mark
    groups = ("（鸣潮），测试", "ｶﾞﬁ鸣潮™…声骸")
    grouped = scanner.scan_groups(groups, to_chinese=False)
    assert [[r.source for r in refs] for refs in grouped] == [["鸣潮"], ["鸣潮", "声骸"]]


def test_prepare_batch_request_preserves_cross_group_ref_order(tmp_path):
    terms = tmp_path / "terms.db"
    make_terms_db(
        terms,
        records=(
            TermRecord("resonator", "fixture", "1", "R1", "今汐", "Jinhsi"),
            TermRecord("echo", "fixture", "2", "E2", "声骸", "Echo"),
        ),
    )
    translator = SentenceTranslator(terms)
    # Group 0 sees 今汐 then 声骸; group 1 sees 声骸 then 今汐.
    # Group 1's attributed items follow the combined prompt's rendered order.
    groups = ("今汐携带声骸。", "声骸陪伴今汐。")
    prepared = translator.prepare_batch_request(groups, "\n\n".join(groups), to_chinese=False)
    assert [i.source for i in prepared.spec.rendered_prompt_references.items] == ["今汐", "声骸"]
    assert [i.source for i in prepared.group_prompt_references[0].items] == ["今汐", "声骸"]
    assert [i.source for i in prepared.group_prompt_references[1].items] == ["今汐", "声骸"]


def test_data_driven_lexicon_preserves_core_terms_and_word_boundaries(tmp_path):
    terms = tmp_path / "terms.db"
    kb = tmp_path / "knowledge.db"
    revision = make_terms_db(
        terms,
        records=[
            TermRecord("resonator", "fixture", "1", "1", "今汐", "Jinhsi"),
            TermRecord("core_term", "fixture", "2", "2", "声骸", "Echo"),
            TermRecord("property", "fixture", "3", "3", "护盾值", "Shield"),
            TermRecord("resonator", "fixture", "4", "4", "卡洛", "Carlow"),
            TermRecord("resonator", "fixture", "5", "5", "艾洛蒂", "Élodie Ruè"),
        ],
    )
    make_knowledge_db(
        kb,
        terms_db_revision=revision,
        entities=[
            EntitySpec("community:build", "community_expression", "fixture", "build", "0+1", "S0R1"),
        ],
    )

    translator = SentenceTranslator(terms, knowledge_db_path=kb)
    echo_unit = translator._prepare_unit("Jinhsi used her Echo and Shield.", to_chinese=True)
    assert {r.zh for r in echo_unit.references} >= {"今汐", "声骸", "护盾值"}

    # ASCII/Latin word boundary prevents 10+10 matching 0+1 and xélodie ruè / élodie ruès matching Élodie Ruè.
    num_unit = translator._prepare_unit("我抽了10+10，声骸毕业了。", to_chinese=False)
    assert all(r.source != "0+1" for r in num_unit.references)
    assert translator._prepare_unit("xélodie ruè and élodie ruès", to_chinese=True).references == ()
    assert [r.zh for r in translator._prepare_unit("élodie ruè arrived.", to_chinese=True).references] == ["艾洛蒂"]

    # NameBoundary demotes 卡洛 inside 卡洛娅 to ambiguous while standalone 卡洛 stays high-confidence.
    cut_unit = translator._prepare_unit("卡洛娅遇到了今汐。", to_chinese=False)
    assert [(r.source, r.ambiguous) for r in cut_unit.references if r.source == "卡洛"] == [("卡洛", True)]
    ok_unit = translator._prepare_unit("卡洛遇到了今汐。", to_chinese=False)
    assert [(r.source, r.ambiguous) for r in ok_unit.references if r.source == "卡洛"] == [("卡洛", False)]


def test_r1b_tiered_reference_zero_anchor_rover_forte_and_short_ascii(tmp_path):
    terms = tmp_path / "terms.db"
    kb = tmp_path / "knowledge.db"
    revision = make_terms_db(
        terms,
        records=[
            TermRecord("core_term", "fixture", "1", "1", "漂泊者", "Rover"),
            TermRecord("core_term", "fixture", "2", "2", "声骸", "Echo"),
            TermRecord("core_term", "fixture", "3", "3", "共鸣回路", "Forte Circuit"),
            TermRecord("core_term", "fixture", "4", "4", "句点", "Full Stop"),
            TermRecord("resonator", "fixture", "5", "5", "安可", "Encore"),
            TermRecord("resonator", "fixture", "6", "6", "心", "Hsin"),
            TermRecord("resonator", "fixture", "11", "11", "椿", "Camellya"),
            TermRecord("speaker", "fixture", "7", "7", "克莱尔", "Claire"),
            TermRecord("speaker", "fixture", "8", "8", "祂", "It"),
            TermRecord("speaker", "fixture", "9", "9", "小哆", "Do"),
            TermRecord("skill", "fixture", "10", "10", "蓝图", "Blueprint"),
        ],
    )
    with closing(sqlite3.connect(terms)) as db:
        db.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
            (
                "lowercase_english_pairs",
                json.dumps({
                    "version": 1, "max_capitalized_ratio": [1, 5], "min_occurrences": 10,
                    "pairs": [["蓝图", "Blueprint", 10, 0]],
                }),
            ),
        )
        db.commit()
    make_knowledge_db(
        kb,
        terms_db_revision=revision,
        entities=[
            EntitySpec("area:1301", "area", "fixture", "1301", "原点科考站", "Tower of Adversity"),
            EntitySpec("property:11", "property", "fixture", "11", "共鸣效率", "Energy Regen"),
        ],
        aliases=[
            AliasSpec("area:1301", "深塔", "zh", "community_slang_ctx", "community_curated"),
            AliasSpec("property:11", "ER", "en", "community_abbrev_ctx", "community_curated"),
        ],
    )
    translator = SentenceTranslator(terms, knowledge_db_path=kb)

    # 1. Pure real-world English: 0 exclusive anchors -> 0-anchor signal + lowercase full stop/echo.
    _, plan_e504 = translator.plan_translation(
        "Claire checked the blueprint for an unwanted echo—full stop. It does not do that.", to_chinese=True
    )
    assert plan_e504 is not None
    usr_e504 = build_translation_prompt(plan_e504).messages[1]["content"]
    assert "<high_confidence_terms>" not in usr_e504
    assert "[Context signal: 0 exclusive Wuthering Waves terms detected" in usr_e504
    assert "full stop -> 句点 [游戏专词]" in usr_e504
    assert "Claire -> 克莱尔 [角色/说话人]" in usr_e504
    assert "It ->" not in usr_e504 and "Do ->" not in usr_e504 and "do ->" not in usr_e504

    # 2. Mixed English: data-driven Rover singular note and Forte 3-sense disambiguation
    # from curated_translation_notes.json (active because Rover and Forte Circuit exist in
    # terms.db), lowercase echo vs mid-sentence Echoes, and community_*_ctx ER.
    _, plan_e506 = translator.plan_translation(
        "Diplomacy was never Rover's forte; natural echo aside, spend ER on Echoes and open the Forte tab for Forte Circuit.",
        to_chinese=True,
    )
    assert plan_e506 is not None
    built_e506 = build_translation_prompt(plan_e506)
    usr_e506 = built_e506.messages[1]["content"]
    high_e506 = usr_e506.split("<high_confidence_terms>\n")[1].split("\n</high_confidence_terms>")[0]
    amb_e506 = usr_e506.split("<ambiguous_candidates>\n")[1].split("\n</ambiguous_candidates>")[0]
    assert "Rover -> 漂泊者 [游戏专词; 主角单数个体；英文单数 they/their/them 指代漂泊者本人时勿译为「他们」，可重复「漂泊者」或用「对方/其」]" in high_e506
    assert "Echoes -> 声骸 [游戏专词]" in high_e506
    assert "Forte Circuit -> 共鸣回路 [游戏专词]" in high_e506
    assert "echo -> 声骸 [游戏专词]" in amb_e506
    assert "ER -> 共鸣效率 [玩家常用词]" in amb_e506
    assert (
        "Forte -> 共鸣回路 [游戏专词; 战斗条/技能机制，全称 Forte Circuit] / "
        "共鸣能力 [游戏专词; 世界观设定/共鸣异能] / "
        "技能 [游戏专词; 角色界面UI页签，如 Forte tab -> 技能页签]"
    ) in amb_e506
    assert "Forte ->" not in high_e506 and "forte ->" not in amb_e506
    assert sum(1 for item in built_e506.rendered_references.items if item.source.casefold() == "forte") == 3

    # Ordinary English "true forte" stays strictly in <ambiguous_candidates> with 0-anchor signal.
    _, plan_ordinary_forte = translator.plan_translation("Diplomacy was never his true forte.", to_chinese=True)
    assert plan_ordinary_forte is not None
    usr_ord = build_translation_prompt(plan_ordinary_forte).messages[1]["content"]
    assert "<high_confidence_terms>" not in usr_ord
    assert "[Context signal: 0 exclusive Wuthering Waves terms detected" in usr_ord
    assert "forte -> 共鸣回路 [" in usr_ord

    # 3. zh->en: lowercase_english_pairs lowercases target, community_*_ctx 深塔 hits ambiguous,
    # single-char name_mention (欢迎椿来到) stays high-confidence while ambiguous_mention (心池子)
    # enters ambiguous and ordinary_word (开心) stays filtered.
    _, plan_zh = translator.plan_translation("这份蓝图聊的是心池子和深塔，大家都很开心。", to_chinese=False)
    assert plan_zh is not None
    usr_zh = build_translation_prompt(plan_zh).messages[1]["content"]
    assert "<high_confidence_terms>" not in usr_zh
    assert "蓝图 -> blueprint [技能]" in usr_zh
    assert "心 -> Hsin [共鸣者]" in usr_zh
    assert "深塔 -> Tower of Adversity [玩家常用词]" in usr_zh
    assert usr_zh.count("心 -> Hsin") == 1

    _, plan_camellya = translator.plan_translation("欢迎椿来到港口，心池子暂缓，大家都很开心。", to_chinese=False)
    assert plan_camellya is not None
    usr_cam = build_translation_prompt(plan_camellya).messages[1]["content"]
    high_cam = usr_cam.split("<high_confidence_terms>\n")[1].split("\n</high_confidence_terms>")[0]
    amb_cam = usr_cam.split("<ambiguous_candidates>\n")[1].split("\n</ambiguous_candidates>")[0]
    assert "椿 -> Camellya [共鸣者]" in high_cam
    assert "心 -> Hsin [共鸣者]" in amb_cam
    assert "心 -> Hsin" not in high_cam


def test_r1b_trust_tier_contrast_ordinary_unknown_and_conflicting_candidates(tmp_path):
    """Verify four high-value trust-isolation invariants:
    1. Mixed-confidence same surface (椿姐 + 欢迎椿来到港口, natural echo + Echo,
       sentence-start Echo + mid-sentence Echo) demotes conservatively to <ambiguous_candidates>;
    2. Ordinary words and sentence-start homographs never enter <high_confidence_terms>;
    3. Unknown / non-dictionary entities fabricate zero high-confidence anchors;
    4. Explicit ambiguous senses and community_*_ctx aliases stay in <ambiguous_candidates>
       even when merged with non-ambiguous rows, and keep has_dictionary_refs=False.
    """
    from wuwaterm.term_matching import GlossaryReference
    from wuwaterm.translation_plan import TranslationPlan

    terms = tmp_path / "terms.db"
    kb = tmp_path / "knowledge.db"
    revision = make_terms_db(
        terms,
        records=[
            TermRecord("resonator", "fixture", "1", "1", "椿", "Camellya"),
            TermRecord("core_term", "fixture", "2", "2", "声骸", "Echo"),
            TermRecord("resonator", "fixture", "3", "3", "安可", "Encore"),
            TermRecord("core_term", "fixture", "4", "4", "调谐器", "Tuner"),
            TermRecord("core_term", "fixture", "5", "5", "句点", "Full Stop"),
            TermRecord("resonator", "fixture", "6", "6", "今汐", "Jinhsi"),
            TermRecord("speaker", "fixture", "7", "7", "今汐", "Jinhsi"),
        ],
    )
    make_knowledge_db(
        kb,
        terms_db_revision=revision,
        entities=[
            EntitySpec("area:1301", "area", "fixture", "1301", "原点科考站", "Tower of Adversity"),
        ],
        aliases=[
            AliasSpec("area:1301", "深塔", "zh", "community_slang_ctx", "community_curated"),
        ],
    )
    translator = SentenceTranslator(terms, knowledge_db_path=kb)

    # 1. Mixed-confidence same surface within one doc demotes conservatively in both orders.
    for text in (
        "先聊聊椿姐吧。\n\n欢迎椿来到港口。",
        "欢迎椿来到港口。\n\n先聊聊椿姐吧。",
    ):
        _, plan = translator.plan_translation(text, to_chinese=False)
        assert plan is not None
        usr = build_translation_prompt(plan).messages[1]["content"]
        assert "<high_confidence_terms>" not in usr
        assert "椿 -> Camellya [共鸣者]" in usr

    for text in (
        "A natural echo faded.\n\nEquip your Echo now.",
        "Equip your Echo now.\n\nA natural echo faded.",
        "Echo filled the hall.\n\nEquip your Echo now.",
    ):
        _, plan = translator.plan_translation(text, to_chinese=True)
        assert plan is not None
        usr = build_translation_prompt(plan).messages[1]["content"]
        assert "<high_confidence_terms>" not in usr
        assert "Echo -> 声骸 [游戏专词]" in usr

    # 2. Ordinary words and sentence-start homographs never enter <high_confidence_terms>.
    for text, to_cn in (
        ("Echo filled the hall. Encore! Tuner calibration ended—full stop.", True),
        ("大家都很开心，院子里的椿树开花了。", False),
    ):
        _, plan = translator.plan_translation(text, to_chinese=to_cn)
        assert plan is not None
        usr = build_translation_prompt(plan).messages[1]["content"]
        assert "<high_confidence_terms>" not in usr

    # 3. Unknown / non-dictionary entities produce zero references and zero anchors.
    assert translator._prepare_unit("Zyphor met Kaelen at Obsidian Spire.", to_chinese=True).references == ()
    assert translator._prepare_unit("未收录角色来到了陌生港口。", to_chinese=False).references == ()

    # 4. Build-time merge: explicit ambiguous sense stays sticky regardless of order,
    #    while resonator + speaker for the same official pair (今汐) stays high-confidence.
    jinhsi_unit = translator._prepare_unit("Jinhsi arrived.", to_chinese=True)
    assert [(r.source, r.ambiguous) for r in jinhsi_unit.references] == [("Jinhsi", False)]
    assert jinhsi_unit.has_dictionary_refs is True

    slang_unit = translator._prepare_unit("深塔", to_chinese=False)
    assert [(r.source, r.ambiguous) for r in slang_unit.references] == [("深塔", True)]
    assert slang_unit.has_dictionary_refs is False

    for order in (
        (
            (True, GlossarySense("Tempest", "风暴", "core_term", ambiguous=True)),
            (True, GlossarySense("Tempest", "风暴", "core_term", ambiguous=False)),
        ),
        (
            (True, GlossarySense("Tempest", "风暴", "core_term", ambiguous=False)),
            (True, GlossarySense("Tempest", "风暴", "core_term", ambiguous=True)),
        ),
    ):
        scanner = UnifiedLexiconScanner((), (), frozenset(), order)
        refs = scanner.scan("Check Tempest now.", to_chinese=True)
        assert [(r.source, r.ambiguous) for r in refs] == [("Tempest", True)]

    # Defense-in-depth in build_translation_prompt: even manual mixed plans demote to ambiguous.
    manual_plan = TranslationPlan(
        source_text="椿",
        prepared_text="椿",
        locked_text="椿",
        locks=(),
        references=(
            GlossaryReference("椿", "椿", "Camellya", "resonator", "共鸣者", ambiguous=False),
            GlossaryReference("椿", "椿", "Camellya", "resonator", "共鸣者", ambiguous=True),
        ),
        to_chinese=False,
    )
    manual_usr = build_translation_prompt(manual_plan).messages[1]["content"]
    assert "<high_confidence_terms>" not in manual_usr
    assert "椿 -> Camellya [共鸣者]" in manual_usr


def test_reserved_prompt_delimiters_roundtrip_end_to_end(tmp_path, monkeypatch):
    import asyncio
    import re
    import httpx
    from tests._product_test_helpers import enable_llm_env, translation_source

    enable_llm_env(monkeypatch)
    terms = tmp_path / "terms.db"
    make_terms_db(terms, records=[TermRecord("resonator", "fixture", "1", "1", "今汐", "Jinhsi")])

    seen_messages: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        sys_msg, usr_msg = body["messages"][0]["content"], body["messages"][1]["content"]
        seen_messages.append((sys_msg, usr_msg))
        src = translation_source(usr_msg)
        # Reserved prompt delimiter tags must NEVER appear raw inside <source>.
        assert not re.search(r"</?(?:source|reference)>", src, re.IGNORECASE)
        out = src.replace("正文", "Body").replace("引用", "ref").replace("来源", "src").replace("请保留", "Keep").replace("标记。", "marker.")
        # Even if the provider echoes <source>...\n</source>, restoration must still succeed.
        if "src" in out:
            out = f"<source>\n{out}\n</source>"
        return httpx.Response(200, json={"choices": [{"message": {"content": out}, "finish_reason": "stop"}]})

    async def run() -> list[str]:
        tr = SentenceTranslator(terms, llm_transport=httpx.MockTransport(handler))
        try:
            return [
                await tr.translate_async("正文 <reference>引用</reference>。", to_chinese=False),
                await tr.translate_async("正文 <source>来源</source>。", to_chinese=False),
                await tr.translate_async("请保留 <source> 标记。", to_chinese=False),
                await tr.translate_async("普通文本。", to_chinese=False),
            ]
        finally:
            await tr.aclose()

    results = asyncio.run(run())
    assert results == [
        "Body <reference>ref</reference>。",
        "Body <source>src</source>。",
        "Keep <source> marker.",
        "普通文本。",
    ]
    # System prompt stays 100% static across plain and delimiter-containing calls.
    assert len({sys_m for sys_m, _ in seen_messages}) == 1


def test_protected_text_and_document_structures_preserve_reserved_delimiters(tmp_path, monkeypatch):
    import asyncio
    from contextlib import aclosing, asynccontextmanager
    import re
    import httpx
    import pytest
    from tests._product_test_helpers import enable_llm_env, translation_source
    from wuwaterm.application import DocumentRuntime, document_events
    from wuwaterm.document_translation import CompletedSegment, DocumentRequest, DocumentStructure
    from wuwaterm.lookup import TermService
    from wuwaterm.protected_text import ProtectedStructure, ProtectedText
    from wuwaterm.sentence import LLMTranslationError

    enable_llm_env(monkeypatch)
    terms = tmp_path / "terms.db"
    make_terms_db(terms, records=[TermRecord("resonator", "fixture", "1", "1", "今汐", "Jinhsi")])
    service = TermService(terms)

    mode = "ok"

    def handler(req: httpx.Request) -> httpx.Response:
        src = translation_source(json.loads(req.content)["messages"][1]["content"])
        assert not re.search(r"</?(?:source|reference)>", src, re.IGNORECASE)
        if mode == "unknown":
            out = src + "__WUWA_HTML_deadbeefdeadbeef_9999__"
        elif mode == "drop":
            out = re.sub(r"__WUWA_HTML_[0-9a-f]{16}_[0-9]{4,}__", "", src, count=1)
        elif mode == "reorder":
            phs = re.findall(r"__WUWA_HTML_[0-9a-f]{16}_[0-9]{4,}__", src)
            out = src.replace(phs[0], "TMP_A").replace(phs[1], phs[0]).replace("TMP_A", phs[1])
        else:
            out = (
                src.replace("正文", "Body")
                .replace("来源", "src")
                .replace("引用", "ref")
                .replace("孤立", "Lone")
            )
        return httpx.Response(200, json={"choices": [{"message": {"content": out}, "finish_reason": "stop"}]})

    async def run() -> None:
        nonlocal mode
        tr = SentenceTranslator(terms, service=service, llm_transport=httpx.MockTransport(handler))
        try:
            # 1. Direct ProtectedText combining <br> with paired <source>, paired <reference>, and isolated <source>.
            cases = [
                (
                    ProtectedText(("正文<source>来源</source>。", "引用。"), (ProtectedStructure("<br>"),)),
                    "Body<source>src</source>。<br>ref。",
                ),
                (
                    ProtectedText(("正文<reference>引用</reference>。", "来源。"), (ProtectedStructure("<br>"),)),
                    "Body<reference>ref</reference>。<br>src。",
                ),
                (
                    ProtectedText(("孤立<source>标记。", "引用。"), (ProtectedStructure("<br>"),)),
                    "Lone<source>标记。<br>ref。",
                ),
            ]
            for pt, expected in cases:
                assert (await tr.translate_protected_async(pt, to_chinese=False)).render() == expected

            # 2. Document structures path delivers all parts cleanly.
            @asynccontextmanager
            async def acquire():
                yield DocumentRuntime(service, tr)

            doc_src = "正文<source>来源</source>。引用。"
            req = DocumentRequest(
                doc_src, False, structures=(DocumentStructure(len("正文<source>来源</source>。"), ""),)
            )
            segs: list[CompletedSegment] = []
            async with aclosing(document_events(req, acquire)) as evs:
                async for ev in evs:
                    if isinstance(ev, CompletedSegment):
                        segs.append(ev)
            assert len(segs) == 1 and segs[0].result.parts is not None
            assert [p.text for p in segs[0].result.parts] == ["Body<source>src</source>。", "ref。"]

            # 3. Unknown, dropped, and reordered placeholders are still strictly rejected.
            pt_check = ProtectedText(("正文<source>来源</source>。", "引用。"), (ProtectedStructure("<br>"),))
            for bad_mode in ("unknown", "drop", "reorder"):
                mode = bad_mode
                with pytest.raises(LLMTranslationError) as exc:
                    await tr.translate_protected_async(pt_check, to_chinese=False)
                assert exc.value.reason == "protected_text_integrity"
        finally:
            await tr.aclose()

    try:
        asyncio.run(run())
    finally:
        service.close()


def test_data_driven_dossier_pronouns_favor_address_notes_and_jargon(tmp_path):
    """Verify data-driven KB attributes, curated notes, and player jargon with zero fixture pollution."""
    from wuwaterm.knowledge_db import (
        compute_kb_feature_fingerprint,
        load_curated_translation_notes,
        read_community_expressions,
    )

    # Curated notes JSON carries explicit provenance and hashes into the KB feature fingerprint.
    curated_notes = load_curated_translation_notes()
    assert curated_notes and all(item.provenance for item in curated_notes)
    assert len(compute_kb_feature_fingerprint()) == 64

    terms = tmp_path / "terms.db"
    kb = tmp_path / "knowledge.db"
    revision = make_terms_db(
        terms,
        records=[
            TermRecord("resonator", "fixture", "1", "1", "心", "Hsin"),
            TermRecord("resonator", "fixture", "2", "2", "西格莉卡", "Sigrika"),
            TermRecord("resonator", "fixture", "3", "3", "莫宁", "Mornye"),
            TermRecord("resonator", "fixture", "4", "4", "洛瑟菈", "Lucilla"),
            TermRecord("core_term", "fixture", "5", "5", "漂泊者", "Rover"),
            TermRecord("core_term", "fixture", "6", "6", "共鸣回路", "Forte Circuit"),
        ],
    )
    make_knowledge_db(
        kb,
        terms_db_revision=revision,
        entities=[
            EntitySpec("resonator:1408", "resonator", "fixture", "1408", "心", "Hsin"),
            EntitySpec("resonator:1409", "resonator", "fixture", "1409", "西格莉卡", "Sigrika"),
            EntitySpec("resonator:1209", "resonator", "fixture", "1209", "莫宁", "Mornye"),
            EntitySpec("resonator:1410", "resonator", "fixture", "1410", "洛瑟菈", "Lucilla"),
            EntitySpec("property:7", "property", "fixture", "7", "攻击", "ATK"),
            EntitySpec(
                "community:whimpering_wastes", "community_expression", "community_expressions.json",
                "whimpering_wastes", "海墟", "Whimpering Wastes", "community_curated",
                index_english=False,
            ),
        ],
    )
    with closing(sqlite3.connect(kb)) as db:
        db.executemany(
            "INSERT INTO kb_dossiers(card_id, entity_id, entity_type, field_role, "
            "name_zh, name_hant, name_en, pronoun, relations_json, summary, card_json) "
            "VALUES (?, ?, 'resonator', 'resonator', ?, '', ?, ?, '[]', '', '{}')",
            [
                ("role:1408", "resonator:1408", "心", "Hsin", "she/her"),
                ("role:1409", "resonator:1409", "西格莉卡", "Sigrika", "she/her"),
                ("role:1209", "resonator:1209", "莫宁", "Mornye", "she/her"),
                ("role:1410", "resonator:1410", "洛瑟菈", "Lucilla", "she/her"),
                # Conflicting multi-gender Rover rows must NOT attach a single-gender pronoun.
                ("role:1501", "resonator:1501", "漂泊者", "Rover", "he/him"),
                ("role:1502", "resonator:1502", "漂泊者", "Rover", "she/her"),
                # Non-official pronoun value must be ignored cleanly.
                ("role:9999", "resonator:9999", "未知角色", "UnknownRole", "invalid"),
            ],
        )
        db.executemany(
            "INSERT INTO kb_atomic_facts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "fa-lucilla-pres", "favor_address", "洛瑟菈(Lucilla)职称:校长(President)",
                    json.dumps([["洛瑟菈", "lucilla"]], ensure_ascii=False), "[]", 9, "fw1", "洛瑟菈", "Lucilla",
                ),
                (
                    "fa-lucilla-miss", "favor_address", "某人(Someone)称洛瑟菈(Lucilla)为「洛瑟菈女士」(Miss Lucilla)",
                    json.dumps([["洛瑟菈", "lucilla"]], ensure_ascii=False), "[]", 8, "fw2", "洛瑟菈", "Lucilla",
                ),
                (
                    "fa-mornye-prof", "favor_address", "莫宁(Mornye)职称:教授(Professor)",
                    json.dumps([["莫宁", "mornye"]], ensure_ascii=False), "[]", 9, "fw3", "莫宁", "Mornye",
                ),
                (
                    "fa-rabelle-prof", "favor_address", "拉贝尔(Rabelle)职称:教授(Professor)",
                    json.dumps([["拉贝尔", "rabelle"]], ensure_ascii=False), "[]", 9, "fw4", "拉贝尔", "Rabelle",
                ),
                (
                    "fa-anna-lady", "favor_address", "莉莉(Lily)称安娜(Anna)为「安娜小姐」(Lady Anna)",
                    json.dumps([["安娜", "anna"]], ensure_ascii=False), "[]", 8, "fw5", "安娜", "Anna",
                ),
                (
                    "fa-elaine-lady", "favor_address", "露希尔(Lucielle)称伊蕾因(Elaine)为「伊蕾因小姐」(Lady Elaine)",
                    json.dumps([["伊蕾因", "elaine"]], ensure_ascii=False), "[]", 8, "fw6", "伊蕾因", "Elaine",
                ),
                (
                    "fa-gordia-det", "favor_address", "露希尔(Lucielle)称格尔黛(Gordia)为「警探」(Detective)",
                    json.dumps([["格尔黛", "gordia"]], ensure_ascii=False), "[]", 10, "fw7", "格尔黛", "Gordia",
                ),
                (
                    "fa-meta-it", "favor_address", "梅塔(Meta)在莉莉语音中代词为「祂」(it)",
                    json.dumps([["梅塔", "meta"]], ensure_ascii=False), "[]", 11, "fw8", "梅塔", "Meta",
                ),
            ],
        )
        db.commit()

    translator = SentenceTranslator(terms, knowledge_db_path=kb)

    # 1. zh->en: kb_dossiers official pronouns + favor_address titles/addresses/pronoun + jargon.
    zh_text = (
        "欢迎心来到港口，西格莉卡、莫宁、洛瑟菈和漂泊者都在等拉贝尔、安娜、伊蕾因、格尔黛和梅塔。"
        "海墟合轴带大攻击、小攻击、大防御、小防御、大生命和小生命。"
    )
    zh_unit = translator._prepare_unit(zh_text, to_chinese=False)
    zh_by_src = {r.source: r for r in zh_unit.references}
    assert zh_by_src["心"].en == "Hsin" and zh_by_src["心"].note == "官方代词 she/her"
    assert zh_by_src["西格莉卡"].en == "Sigrika" and zh_by_src["西格莉卡"].note == "官方代词 she/her"
    assert zh_by_src["莫宁"].en == "Mornye"
    assert "官方代词 she/her" in zh_by_src["莫宁"].note
    assert "official title: 教授=Professor" in zh_by_src["莫宁"].note
    assert zh_by_src["洛瑟菈"].en == "Lucilla"
    assert "官方代词 she/her" in zh_by_src["洛瑟菈"].note
    assert "official title: 校长=President" in zh_by_src["洛瑟菈"].note
    assert "official address: 洛瑟菈女士=Miss Lucilla" in zh_by_src["洛瑟菈"].note
    assert zh_by_src["漂泊者"].note == ""
    assert zh_by_src["拉贝尔"].en == "Rabelle" and "official title: 教授=Professor" in zh_by_src["拉贝尔"].note
    assert zh_by_src["安娜"].en == "Anna" and "official address: 安娜小姐=Lady Anna" in zh_by_src["安娜"].note
    assert zh_by_src["伊蕾因"].en == "Elaine" and "official address: 伊蕾因小姐=Lady Elaine" in zh_by_src["伊蕾因"].note
    assert zh_by_src["格尔黛"].en == "Gordia" and "official title: 警探=Detective" in zh_by_src["格尔黛"].note
    assert zh_by_src["梅塔"].en == "Meta" and zh_by_src["梅塔"].note == "official English pronoun: it"
    assert "未知角色" not in zh_by_src

    expected_jargon = {
        "海墟": "Whimpering Wastes",
        "合轴": "quickswap",
        "大攻击": "ATK%",
        "小攻击": "Flat ATK",
        "大防御": "DEF%",
        "小防御": "Flat DEF",
        "大生命": "HP%",
        "小生命": "Flat HP",
    }
    for zh_term, en_term in expected_jargon.items():
        assert zh_by_src[zh_term].en == en_term
        assert zh_by_src[zh_term].ambiguous is True

    # Verify packaged community_expressions.json itself includes all 8 new entries.
    packaged_jargon = {row[1]: (row[2], row[3] if len(row) > 3 else "both") for row in json.loads(read_community_expressions())}
    for zh_term, en_term in expected_jargon.items():
        assert packaged_jargon[zh_term] == (en_term, "both" if zh_term == "合轴" else "zh_to_en")

    # 2. en->zh: dossier pronouns must NOT pollute en->zh; favor_address notes attach cleanly;
    # zh_to_en-only jargon never leaks into en->zh, while bidirectional quickswap matches 合轴/速切.
    en_unit = translator._prepare_unit(
        "Hsin, Sigrika, Mornye, Lucilla, Gordia, and Meta tried Whimpering Wastes quickswap with Flat DEF and ATK%.",
        to_chinese=True,
    )
    en_by_src = {r.source: r for r in en_unit.references}
    assert en_by_src["Hsin"].note == ""
    assert en_by_src["Sigrika"].note == ""
    assert "官方代词" not in en_by_src["Mornye"].note and "官方职称: Professor=教授" in en_by_src["Mornye"].note
    assert "官方代词" not in en_by_src["Lucilla"].note
    assert "官方职称: President=校长" in en_by_src["Lucilla"].note
    assert "官方称谓: Miss Lucilla=洛瑟菈女士" in en_by_src["Lucilla"].note
    assert "官方称谓: Detective=警探" in en_by_src["Gordia"].note
    assert en_by_src["Meta"].note == "官方中文代词用「祂」"
    assert "Whimpering Wastes" not in en_by_src and "Flat DEF" not in en_by_src and "ATK%" not in en_by_src
    assert {r.zh for r in en_unit.references if r.source.casefold() == "quickswap"} == {"合轴", "速切"}

    # 3. Legacy schema DB without kb_dossiers still loads cleanly without error.
    legacy_kb = tmp_path / "legacy_knowledge.db"
    make_knowledge_db(
        legacy_kb,
        terms_db_revision=revision,
        entities=[EntitySpec("resonator:1209", "resonator", "fixture", "1209", "莫宁", "Mornye")],
    )
    with closing(sqlite3.connect(legacy_kb)) as db:
        for table in ("kb_dossiers", "kb_surface_prior", "kb_senses", "kb_phrases"):
            db.execute(f"DROP TABLE {table}")
        db.commit()
    legacy_translator = SentenceTranslator(terms, knowledge_db_path=legacy_kb)
    legacy_refs = legacy_translator._prepare_unit("莫宁来到了学院。", to_chinese=False).references
    assert [(r.source, r.en, r.note) for r in legacy_refs] == [("莫宁", "Mornye", "")]

    # 4. Small fixture DB without Rover/Forte Circuit or property/community_expression has ZERO pollution.
    tiny_terms = tmp_path / "tiny_terms.db"
    tiny_kb = tmp_path / "tiny_kb.db"
    tiny_rev = make_terms_db(tiny_terms, records=[TermRecord("resonator", "fixture", "1", "1", "今汐", "Jinhsi")])
    make_knowledge_db(tiny_kb, terms_db_revision=tiny_rev, entities=[EntitySpec("term:1", "term", "fixture", "1", "声骸", "Echo")])
    tiny_translator = SentenceTranslator(tiny_terms, knowledge_db_path=tiny_kb)
    assert tiny_translator._prepare_unit("Rover opened the Forte tab.", to_chinese=True).references == ()
    assert tiny_translator._prepare_unit("海墟合轴大攻击小防御。", to_chinese=False).references == ()
