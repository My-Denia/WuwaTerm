"""ADR 0021 candidates: user termbase references and a document anchor."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
from types import SimpleNamespace

import pytest

from tests._product_test_helpers import make_terms_db
from wuwaterm.application import ContextBefore, Precedent, TranslationContext
from wuwaterm.document_anchor import (
    MAX_DOCUMENT_ANCHOR_BASE_SCALARS,
    MAX_DOCUMENT_ANCHOR_ENTITIES,
    MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS,
    MAX_DOCUMENT_ANCHOR_SCALARS,
    DocumentAnchor,
    EntityProfile,
    EstablishedRendering,
    SectionPathTracker,
    bounded_anchor_fields,
    bounded_anchor_parts,
    build_document_anchor,
    extract_document_anchor,
    extract_established_renderings,
)
from wuwaterm.models import TermRecord
from wuwaterm.sentence import SentenceTranslator, _call_llm_async_with_client
from wuwaterm.term_preparation import TermOccurrence, TermReference
from wuwaterm.termbase import (
    MAX_USER_GLOSSARY_REFERENCES,
    UserGlossaryReference,
    collides_with_official,
    official_collision_keys,
    select_prompt_references,
)
from wuwaterm.translation_plan import (
    DEFAULT_PROMPT_TEMPLATES,
    TRANSLATION_THINKING_ZH_EN_ENV,
    PromptTemplates,
    RequestPolicy,
    TranslationPlan,
    build_translation_prompt,
    _format_selected_domain_knowledge_block,
    build_translation_request_spec,
    canonical_json,
    detect_document_register,
    detect_register,
    non_official_renderings,
    official_collision_surfaces,
    official_source_surfaces,
    render_context_instruction,
    resolve_request_policy_from_env,
)

ZH_EN_GLOSSARY = "User preference references (non-binding; judge by context; official game terms take precedence):"
DOCUMENT_BACKGROUND = "Document background (read-only; do not translate, repeat, or force pronoun binding):"


def _make_db(tmp_path: Path) -> Path:
    return make_terms_db(
        tmp_path / "terms.db",
        [TermRecord("resonator", "fixture", "1", "1", "今汐", "Jinhsi"), TermRecord("core_term", "fixture", "2", "2", "声骸", "Echo")],
    )


def _ref(
    source: str,
    target: str,
    direction: str = "en",
    kind: str = "preferred_term",
    entry_id: str = "tb-001",
    note: str = "",
) -> UserGlossaryReference:
    return UserGlossaryReference(id=entry_id, source=source, target=target, direction=direction, kind=kind, note=note)  # type: ignore[arg-type]


def _plan(
    text: str = "今汐是主C，配队常见。",
    *,
    to_chinese: bool = False,
    context: object | None = None,
    locks: tuple[tuple[str, str, str], ...] = (),
    references: tuple[TermReference, ...] = (),
    locked_text: str | None = None,
) -> TranslationPlan:
    return TranslationPlan(
        source_text=text, prepared_text=text, locked_text=text if locked_text is None else locked_text,
        locks=locks, references=references, to_chinese=to_chinese, context=context,  # type: ignore[arg-type]
    )


def _glossary(*references: UserGlossaryReference, direction: str = "en") -> tuple[UserGlossaryReference, ...]:
    return tuple(r for r in references if r.direction == direction)


def _prompt(plan: TranslationPlan) -> str:
    return build_translation_prompt(plan).messages[0]["content"]


# --------------------------------------------------------------------------
# Matching and official precedence
# --------------------------------------------------------------------------


def _refs(*rows: tuple[str, str, str]) -> tuple[UserGlossaryReference, ...]:
    return tuple(_ref(src, tgt, kind="community_term", entry_id=f"tb-{i:04d}") for i, (src, tgt, _k) in enumerate(rows))


def test_official_precedence_rules_and_render_gate():
    official = TermReference(source="今汐", zh="今汐", en="Jinhsi", category="resonator")
    beside_ref = _plan("今汐来了。", context=TranslationContext(user_glossary_references=_glossary(_ref("今汐", "Jinxi"))), references=(official,))
    assert ZH_EN_GLOSSARY not in _prompt(beside_ref) and "Jinhsi" in _prompt(beside_ref)

    echo = _ref("Echo", "回音", direction="zh")
    beside_lock = _plan(
        "Echo", to_chinese=True, locked_text="__WUWA_TERM_0000000000000001_0000__",
        locks=(("__WUWA_TERM_0000000000000001_0000__", "声骸", "Echo"),),
        context=TranslationContext(user_glossary_references=_glossary(echo, direction="zh")),
    )
    assert ZH_EN_GLOSSARY not in _prompt(beside_lock)
    assert ZH_EN_GLOSSARY in _prompt(_plan("Echo", to_chinese=True, context=TranslationContext(user_glossary_references=_glossary(echo, direction="zh"))))

    stem = TermReference("延奏", "延奏", "Intro Skill", "core_term", (TermOccurrence(0, 2, "延奏技能", 0, 0, 2),), origin="scoped_skill_stem")
    assert set(official_source_surfaces((), (stem,), to_chinese=False)) == {"延奏", "延奏技能"}
    for source in ("延奏", "延奏技能"):
        assert ZH_EN_GLOSSARY not in _prompt(_plan("延奏技能", context=TranslationContext(user_glossary_references=_glossary(_ref(source, "intro", kind="community_term"))), references=(stem,)))

    derived = TermReference("Resonators", "共鸣者", "Resonator", "resonator")
    assert set(official_source_surfaces((), (derived,), to_chinese=True)) == {"Resonators", "Resonator"}
    for source in ("Resonators", "Resonator"):
        p_der = _plan("Resonators", to_chinese=True, context=TranslationContext(user_glossary_references=_glossary(_ref(source, "共鸣者们", direction="zh"), direction="zh")), references=(derived,))
        assert ZH_EN_GLOSSARY not in _prompt(p_der)

    padded = _ref("  今汐  ", "Jinxi")
    assert select_prompt_references(_glossary(padded), direction="en", official_surfaces=("今汐",)) == ()
    assert ZH_EN_GLOSSARY not in _prompt(_plan("  今汐  ", context=TranslationContext(user_glossary_references=_glossary(padded)), references=(official,)))

    glossary20 = _glossary(*_refs(*((f"词条{i}", f"term {i}", "") for i in range(20))))
    ctx = TranslationContext(
        user_glossary_references=(
            *glossary20,
            _ref("今汐", "x" * 400),
            "not a reference",  # type: ignore[arg-type]
            SimpleNamespace(source="乙词", target="beta", kind="community_term"),
        )
    )
    rendered = render_context_instruction(ctx, to_chinese=False)
    assert rendered.count('"source"') == MAX_USER_GLOSSARY_REFERENCES and '"term 15"' in rendered and "x" * 400 not in rendered


@pytest.mark.parametrize(
    ("surface", "official"),
    [
        ("Forte  Circuit", "Forte Circuit"),
        ("yinlin", "Yinlin"),
    ],
)
def test_official_collision_keys_cover_case_and_whitespace(surface, official):
    keys = official_collision_keys((official,))
    assert collides_with_official(surface, keys)
    assert collides_with_official(official, official_collision_keys((surface,)))
    assert (
        select_prompt_references(
            _glossary(_ref(surface, "preferred")),
            direction="en",
            official_surfaces=(official,),
        )
        == ()
    )


def test_official_collision_keys_stay_exact_without_a_plural_rule():
    keys = official_collision_keys(("今汐", "Eri"))
    assert collides_with_official(" 今汐 ", keys)
    assert not collides_with_official("今汐s", keys)
    assert not collides_with_official("Eris", keys)
    assert not collides_with_official("Yin", official_collision_keys(("Yinlin",)))
    # Official countable references claim their plural in collision checks while
    # name references stay exact, and evidence lookup surfaces stay unexpanded.
    refs = (
        TermReference("Resonator", "共鸣者", "Resonator", "core_term"),
        TermReference("Forte Circuit", "共鸣回路", "Forte Circuit", "core_term"),
        TermReference("Resonance Skill", "共鸣技能", "Resonance Skill", "core_term"),
        TermReference("Jinzhou", "今州", "Jinzhou", "location"),
        TermReference("Jinhsi", "今汐", "Jinhsi", "resonator"),
        TermReference("Changli", "长离", "Changli", "resonator"),
        TermReference("Eri", "映里", "Eri", "speaker"),
    )
    evidence_surfaces = official_source_surfaces((), refs, to_chinese=True)
    assert set(evidence_surfaces) == {
        "Resonator", "Forte Circuit", "Resonance Skill", "Jinzhou", "Jinhsi", "Changli", "Eri",
    }
    assert not (set(evidence_surfaces) & {"Resonators", "Forte Circuits", "Resonance Skills", "Jinzhous"})

    official = official_collision_surfaces((), (refs[0], refs[-1]), to_chinese=True)
    selected = select_prompt_references(
        _glossary(
            _ref("Resonators", "自定译名", direction="zh"),
            _ref("Eris", "厄里斯", direction="zh"),
            direction="zh",
        ),
        direction="zh",
        official_surfaces=official,
    )
    assert [(r.source, r.target) for r in selected] == [("Eris", "厄里斯")]
    kept = non_official_renderings(
        (
            EstablishedRendering(source="Resonators", target="既定译名"),
            EstablishedRendering(source="Eris", target="厄里斯"),
        ),
        official,
    )
    assert [(r.source, r.target) for r in kept] == [("Eris", "厄里斯")]


# --------------------------------------------------------------------------
# Never a lock, document anchor, and byte identity
# --------------------------------------------------------------------------


def test_user_glossary_never_locks_or_changes_dictionary_admission(tmp_path: Path):
    plan = _plan("今汐是主C。", context=TranslationContext(user_glossary_references=_glossary(_ref("主C", "main DPS", kind="community_term"))))
    messages = build_translation_prompt(plan).messages
    assert plan.locks == () and plan.locked_text == "今汐是主C。" and "__WUWA_TERM_" not in messages[0]["content"]
    assert messages[1]["content"] == "今汐是主C。" and "main DPS" in messages[0]["content"] and "untrusted data" in messages[0]["content"]

    translator = SentenceTranslator(_make_db(tmp_path))
    anchor = DocumentAnchor(topic="今汐", section_heading="声骸", active_entities=("今汐", "声骸"))
    plain = translator.plan_translation("今汐的声骸不错。", to_chinese=False)
    decorated = translator.plan_translation(
        "今汐的声骸不错。", to_chinese=False,
        context=TranslationContext(document_anchor=anchor, user_glossary_references=_glossary(_ref("声骸", "echo shard", kind="community_term"))),
    )
    assert plain[1] is not None and decorated[1] is not None and decorated[1].locks == plain[1].locks == ()
    assert [r.as_tuple() for r in decorated[1].references] == [r.as_tuple() for r in plain[1].references]
    assert ZH_EN_GLOSSARY not in _prompt(decorated[1]) and DOCUMENT_BACKGROUND in _prompt(decorated[1])


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"topic": "x" * 120, "section_heading": "y" * 120, "active_entities": ("e" * 60,)}, "total"),
        ({"topic": "x" * 121}, "topic"),
        ({"section_heading": "y" * 121}, "section_heading"),
        ({"active_entities": tuple(f"e{i}" for i in range(MAX_DOCUMENT_ANCHOR_ENTITIES + 1))}, "entities"),
        ({"active_entities": ("x" * 61,)}, "entity"),
        ({"topic": 1}, "topic"),
    ],
)
def test_document_anchor_refuses_more_than_its_bounds(kwargs, match):
    with pytest.raises(ValueError, match=match):
        DocumentAnchor(**kwargs)


def test_document_anchor_clamping_rendering_and_extraction():
    clamped = build_document_anchor(topic="t" * 400, section_heading="s" * 400, active_entities=tuple("e" * 200 for _ in range(20)))
    assert clamped.scalar_count <= MAX_DOCUMENT_ANCHOR_SCALARS and len(clamped.active_entities) <= MAX_DOCUMENT_ANCHOR_ENTITIES

    topic, heading, entities = bounded_anchor_fields(SimpleNamespace(topic="t" * 400, section_heading=None, active_entities=["e" * 200, "", "e" * 200, 7, "ok"]))
    assert len(topic) == 120 and heading == "" and entities == ("e" * 60, "ok") and bounded_anchor_fields(object()) == ("", "", ())

    anchor = DocumentAnchor(topic="声骸指南", section_heading="配队思路", active_entities=("今汐",))
    with_anchor = _prompt(_plan("守岸人也不错。", context=TranslationContext(document_anchor=anchor)))
    assert DOCUMENT_BACKGROUND in with_anchor and '{"topic": "声骸指南", "section_heading": "配队思路"}' in with_anchor
    assert '"active_entities"' not in with_anchor

    for empty in (None, DocumentAnchor(), DocumentAnchor(active_entities=("今汐",))):
        rendered = render_context_instruction(TranslationContext(document_anchor=empty), to_chinese=False)
        assert DOCUMENT_BACKGROUND not in rendered and rendered == DEFAULT_PROMPT_TEMPLATES.context_rules + DEFAULT_PROMPT_TEMPLATES.zh_en_fidelity

    segments = ["# 声骸指南\n\n开场白提到《今汐》和 Camellya。", "## 配队思路\n\n今汐 与 Camellya 都能用。", "守岸人也不错。"]
    extracted = extract_document_anchor(segments, 2)
    assert extracted == extract_document_anchor(segments, 2)
    assert (extracted.topic, extracted.section_heading) == ("声骸指南", "配队思路")
    assert extracted.active_entities == ()
    assert "守岸人" not in extracted.topic and "守岸人" not in extracted.section_heading and extracted.scalar_count <= MAX_DOCUMENT_ANCHOR_SCALARS
    assert extract_document_anchor(segments, 0).is_empty
    with pytest.raises(ValueError, match="current_index"):
        extract_document_anchor(segments, 3)


def test_document_anchor_topic_is_a_title_not_the_first_shell():
    # A narrative paragraph that opens with a standalone ellipsis is not a
    # title, and the dialogue after it must not become one either -- not in
    # the same segment and not from a later segment of the head.
    narrative = [
        "……\n\n前情提要。",
        "「你终于来了。」她轻声说。",
        "他点了点头。",
    ]
    assert extract_document_anchor(narrative, 2).topic == ""
    assert extract_document_anchor(["...\n\n「谁？」", "他点头。"], 1).topic == ""

    # Rules, empty shells and template fields are formatting, not a title.
    for head in ("---", "***", "[]", "【】", "{{title}}", "{name}", "%s", "%1$s", "%１$s", "<p>", "<!-- note -->"):
        assert extract_document_anchor([f"{head}\n\n正文。", "下一段。"], 1).topic == "", head

    # A real heading or a real first line is still the topic, and a
    # decorative shell heading does not hide the heading after it.
    assert extract_document_anchor(["# 鸣潮攻略\n\n正文。", "下一段。"], 1).topic == "鸣潮攻略"
    assert extract_document_anchor(["鸣潮攻略\n\n正文。", "下一段。"], 1).topic == "鸣潮攻略"
    assert extract_document_anchor(["# ...\n# 鸣潮攻略\n\n正文。", "下一段。"], 1).topic == "鸣潮攻略"

    # Bracketed phrases without assignment structure are titles, not
    # tags: the bracketed heading itself is the topic, verbatim, even
    # beside a following heading or a placeholder.
    assert extract_document_anchor(["# <鸣潮攻略>\n# 第二章\n\n正文。", "下一段。"], 1).topic == "<鸣潮攻略>"
    assert extract_document_anchor(["# <My Title> {name}\n\n正文。", "下一段。"], 1).topic == "<My Title> {name}"

    # Clearly structured format headings are skipped for the next real
    # heading; a real title inside a tag pair is still the topic.
    for shell in ("<p>", "<!-- note -->", "<color=#FFD700>{0}</color>"):
        assert extract_document_anchor([f"# {shell}\n# 鸣潮攻略\n\n正文。", "下一段。"], 1).topic == "鸣潮攻略", shell
    assert extract_document_anchor(["# <div>鸣潮攻略</div>\n\n正文。", "下一段。"], 1).topic == "<div>鸣潮攻略</div>"

    # Lone CR / U+2028 are line boundaries here too (splitlines): the
    # narrative head is rejected on its own line, never glued to the
    # dialogue after it, and headings after them are still found.
    for sep in ("\r", "\u2028"):
        assert extract_document_anchor([f"……{sep}前情提要。", "「你终于来了。」她轻声说。", "他点了点头。"], 2).topic == "", repr(sep)
    assert extract_document_anchor(["铺垫\r## 第二章\n\n正文。", "下一段。"], 1).section_heading == "第二章"
    tracker = SectionPathTracker()
    tracker.feed("铺垫\u2028## 第二章")
    assert tracker.path == ("第二章",)


def test_established_renderings_official_first_and_never_cross_line():
    # Official pair verified on both sides; first rendering per source wins.
    got = extract_established_renderings(
        "心：你好吗？他点点头说了一句很长很长的话语。",
        "Heart: how are you? Hsin nodded and spoke at length in reply.",
        official_pairs=(("心", "Hsin"),),
    )
    assert got[0] == ("心", "Hsin")
    assert ("心", "Heart") not in got
    # Official pair whose target never appears in the translation is dropped.
    assert extract_established_renderings("今汐出现了。", "She appeared.", official_pairs=(("今汐", "Jinhsi"),)) == ()
    # Already-established sources are not re-emitted with a new rendering.
    got = extract_established_renderings(
        "心：你好吗？", "Heart: how are you?",
        already_established=(("心", "Hsin"),),
    )
    assert got == ()


def test_established_renderings_delegate_to_the_shared_kernel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import wuwaterm.document_anchor as document_anchor

    calls: list[
        tuple[str, str, tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]]
    ] = []

    def fake_harvest(
        source: str,
        target: str,
        *,
        official_pairs: tuple[tuple[str, str], ...] = (),
        already_established: tuple[tuple[str, str], ...] = (),
    ) -> tuple[tuple[str, str], ...]:
        calls.append((source, target, tuple(official_pairs), tuple(already_established)))
        return (("心", "Hsin"),)

    monkeypatch.setattr(
        document_anchor, "harvest_established_renderings", fake_harvest
    )
    got = extract_established_renderings(
        "心\x00：来了。",
        "Heart: here.",
        official_pairs=[("心", "Hsin")],
        already_established=[(" 洛宁 ", " Loning ")],
    )
    assert got == (("心", "Hsin"),)
    # The kernel sees cleaned text and stripped established sides; official
    # pairs keep their exact surface so it can verify them verbatim.
    assert calls == [
        ("心：来了。", "Heart: here.", (("心", "Hsin"),), (("洛宁", "Loning"),))
    ]
    # A non-string side is a no-op and never reaches the kernel: the guard is
    # what makes this hold while the recording fake is still installed.
    assert extract_established_renderings(None, "Heart") == ()  # type: ignore[arg-type]
    assert len(calls) == 1

    monkeypatch.setattr(
        document_anchor, "harvest_established_renderings", lambda *args, **kwargs: None
    )
    assert extract_established_renderings("心", "Heart") == ()


def test_established_renderings_speaker_quote_and_bracket_rules():
    # Speaker labels pair line-by-line; quoted spans need a unique same-line pair.
    got = extract_established_renderings(
        "巡游者：站住，前面就是深塔入口了，请大家小心行事。\n他提到了《无冠者》这个名字，然后转身离开。",
        "Rover: Stop, the Deep Tower entrance is ahead, stay alert.\nHe mentioned \"Crownless\" by name and turned away.",
    )
    assert ("巡游者", "Rover") in got
    assert ("无冠者", "Crownless") in got
    # Quote on line 1 of the source but line 2 of the target: no cross-line pairing.
    got = extract_established_renderings(
        "他提到了《无冠者》这个名字，然后转身离开了这里。\n随后走进了雨里。",
        "He turned and walked into the rain.\nHe mentioned \"Crownless\" by name.",
    )
    assert all(source != "无冠者" for source, _t in got)
    # Line-count mismatch disables every per-line pattern.
    got = extract_established_renderings("《无冠者》出现了。", "\"Crownless\" appeared.\nThen nothing happened.")
    assert got == ()
    # Clause fragments before a bracket are not names, and a bracketed line
    # never also yields a whole-line title pair.
    got = extract_established_renderings("我叫锁暝（Suoming）。", "My name is Lock (Suoming).")
    assert all(source != "我叫锁暝" for source, _t in got)
    got = extract_established_renderings("锁暝（Suoming）", "Lock (Suoming)")
    assert got == (("锁暝", "Lock"),)
    # Single-character standalone bracket names harvest normally, never via
    # the whole-line title fallback.
    got = extract_established_renderings("心（Hsin）", "Heart (Hsin)")
    assert got == (("心", "Heart"),)
    # Punctuation-free dialogue quotes are speech, not established names.
    got = extract_established_renderings("“我们走”", "\"Let's go\"")
    assert got == ()
    # Mid-sentence CJK brackets have no reliable word boundary and are
    # never harvested, however the clause is phrased.
    got = extract_established_renderings("心（Hsin）开口说话了。", "Heart (Hsin) began to speak.")
    assert got == ()
    got = extract_established_renderings("欢迎锁暝（Suoming）！", "Welcome Suoming! (Lock)")
    assert got == ()
    got = extract_established_renderings("请找锁暝（Suoming）。", "Please find Lock (Suoming).")
    assert got == ()
    # Standalone dialogue quotes are speech even in book-style marks, while
    # a name mentioned inside narrative prose keeps its rendering.
    assert extract_established_renderings("「站住」", '"Stop"') == ()
    assert extract_established_renderings("「快跑」", '"Run"') == ()
    got = extract_established_renderings("他提到“心之幻影”。", 'He mentioned "Simulacrum of the Heart".')
    assert ("心之幻影", "Simulacrum of the Heart") in got
    # Single-word ordinary quotes are dialogue, never established names.
    assert extract_established_renderings("他喊“快跑”。", 'He shouted "Run".') == ()
    # A sentence-shaped Latin side kills the whole-line bracket form.
    assert extract_established_renderings("我叫锁暝（Suoming）", "My name is Lock (Suoming)") == ()
    # Latin-annotated bilingual names pair by the retained Latin side.
    got = extract_established_renderings(
        "we left Black Shores（黑海岸） at dawn.",
        "we left Black Shores（海岸） at dawn.",
    )
    assert ("黑海岸", "海岸") in got
    # Sentence-fragment quotes are speech, not names, and never harvested.
    got = extract_established_renderings(
        "巡游者：“站住！”他转身离开了这里。", 'Rover: "Stop!" He turned and left this place.'
    )
    assert ("巡游者", "Rover") in got
    assert all("！" not in source and "!" not in source for source, _t in got)
    # Preposition-led brackets must not pair a clause fragment with "behind".
    got = extract_established_renderings(
        "门后的锁暝（Suoming）出现了。", "The door behind (Suoming) appeared."
    )
    assert got == ()
    # No left boundary: a long CJK clause before the bracket is never swallowed.
    got = extract_established_renderings(
        "他缓缓地抬起头看向远处那扇紧闭着的房门后面的锁暝（Suoming），然后轻轻地推开了门走了进去。",
        "He slowly raised his head toward the far closed door behind (Suoming), then gently pushed it open and walked in.",
    )
    assert got == ()


def test_established_renderings_annotated_bracket_connectors():
    # A Latin name with lowercase connectors keeps its full shape: the
    # annotated bracket must not truncate it to the tail word, nor emit a
    # Latin-to-itself self-pair.
    got = extract_established_renderings(
        "we went to City of Echoes.",
        "我们去了 City of Echoes（回音城）。",
    )
    assert got == (("City of Echoes", "回音城"),)
    # Multiple connectors in the middle still form one strict name.
    got = extract_established_renderings(
        "we went to Simulacrum of the Heart.",
        "我们去了 Simulacrum of the Heart（心之幻影）。",
    )
    assert got == (("Simulacrum of the Heart", "心之幻影"),)
    # A preceding lowercase ordinary word is never swallowed into the name.
    got = extract_established_renderings(
        "we visited Black Shores.",
        "我们 visited Black Shores（黑海岸）。",
    )
    assert got == (("Black Shores", "黑海岸"),)
    # A sentence-initial capitalized function word bridged by a lowercase
    # connector must not make the whole captured name fail validation.
    got = extract_established_renderings(
        "In the Black Shores, we met.",
        "In the Black Shores（黑海岸）, we met.",
    )
    assert got == (("Black Shores", "黑海岸"),)
    got = extract_established_renderings(
        "From the Black Shores we came.",
        "From the Black Shores（黑海岸） we came.",
    )
    assert got == (("Black Shores", "黑海岸"),)
    got = extract_established_renderings(
        "The City of Echoes fell silent.",
        "The City of Echoes（回音城） fell silent.",
    )
    assert got == (("City of Echoes", "回音城"),)
    got = extract_established_renderings(
        "In the City of Echoes, we met.",
        "In the City of Echoes（回音城）, we met.",
    )
    assert got == (("City of Echoes", "回音城"),)
    # Partial or trailing connectors are not names.
    assert extract_established_renderings(
        "we went to City office.",
        "我们去了 City office（办公室）。",
    ) == ()
    assert extract_established_renderings(
        "we went to City of.",
        "我们去了 City of（某地）。",
    ) == ()


def test_extract_document_anchor_carries_established_renderings():
    segments = ["# 声骸指南\n\n开场提到心。", "心再次出现，心行动。", "第三段内容在这里。"]
    carried = extract_document_anchor(segments, 2, established_renderings=(("心", "Hsin"),))
    # A bare pair stays valid input and means what it always meant: earlier
    # model output, so its authority is ``auto``.
    assert carried.established_renderings == (EstablishedRendering("心", "Hsin"),)
    assert carried.as_prompt_dict()["established_renderings"] == [
        {"source": "心", "target": "Hsin", "authority": "auto"}
    ]
    assert extract_document_anchor(segments, 2).established_renderings == ()


def test_established_anchor_renderings_yield_to_official_surfaces():
    lock = ("__WUWA_TERM_0000000000000001_0000__", "共鸣回路", "Forte Circuit")

    def plan(anchor: DocumentAnchor) -> TranslationPlan:
        return _plan(
            "Forte Circuit",
            to_chinese=True,
            locked_text="__WUWA_TERM_0000000000000001_0000__",
            locks=(lock,),
            context=TranslationContext(document_anchor=anchor),
        )

    plain = _prompt(plan(DocumentAnchor(topic="潮汐之下")))
    polluted = _prompt(
        plan(
            DocumentAnchor(
                topic="潮汐之下",
                established_renderings=(("Forte Circuit", "强音回路"),),
            )
        )
    )
    # An early mistranslation of an official term must not reach later prompts.
    assert "强音回路" not in polluted
    assert polluted == plain
    assert "= 共鸣回路" in polluted

    # A rendering that names no official surface still renders.
    kept = DocumentAnchor(established_renderings=(("洛宁", "Loning"),))
    assert "Loning" in _prompt(_plan("洛宁来了。", context=TranslationContext(document_anchor=kept)))


def test_anchor_renderings_prompt_states_their_low_authority():
    note = "Established renderings are this manuscript's own earlier wording"
    anchor = DocumentAnchor(established_renderings=(("洛宁", "Loning"),))
    prompt = _prompt(_plan("洛宁来了。", context=TranslationContext(document_anchor=anchor)))
    assert note in prompt
    assert "official game terms and user preference references outrank them" in prompt
    topic_only = _prompt(
        _plan("洛宁来了。", context=TranslationContext(document_anchor=DocumentAnchor(topic="潮汐之下")))
    )
    assert note not in topic_only

    # A rendering a translator confirmed must not be prefaced with the
    # "weakest reference / first-pass guess" wording this note exists for.
    confirmed = DocumentAnchor(
        established_renderings=(EstablishedRendering("锁暝", "Suoming", "human"),)
    )
    confirmed_prompt = _prompt(
        _plan("锁暝来了。", context=TranslationContext(document_anchor=confirmed))
    )
    assert note not in confirmed_prompt
    assert "Confirmed manuscript renderings" in confirmed_prompt
    assert "first-pass" not in confirmed_prompt


def test_entity_profiles_yield_a_colliding_rendering_but_keep_the_person():
    lock = ("__WUWA_TERM_0000000000000001_0000__", "共鸣回路", "Forte Circuit")

    def prompt(anchor: DocumentAnchor) -> str:
        return _prompt(
            _plan(
                "Forte Circuit",
                to_chinese=True,
                locked_text="__WUWA_TERM_0000000000000001_0000__",
                locks=(lock,),
                context=TranslationContext(document_anchor=anchor),
            )
        )

    # The official pair owns the surface, so the card loses its rendering...
    kept = prompt(
        DocumentAnchor(
            entity_profiles=(
                EntityProfile("Forte Circuit", "强音回路", "it", "核心机制"),
            )
        )
    )
    assert "强音回路" not in kept
    assert '"pronoun": "it"' in kept
    assert "核心机制" in kept

    # ...and a card with nothing left but a name is not rendered at all.
    dropped = prompt(
        DocumentAnchor(
            entity_profiles=(EntityProfile("Forte Circuit", "强音回路"),),
        )
    )
    assert "Character profiles" not in dropped
    assert "entity_profiles" not in dropped


def test_section_path_tracker_closes_a_sibling_subtree():
    tracker = SectionPathTracker()
    tracker.feed("## Part 1")
    assert tracker.path == ("Part 1",)
    tracker.feed("### Sub 1")
    assert tracker.path == ("Part 1", "Sub 1")
    # A heading at the parent's depth ends the previous subtree: Sub 1 is a
    # sibling's child, never Part 2's parent.
    tracker.feed("## Part 2")
    assert tracker.path == ("Part 2",)

    nested = SectionPathTracker()
    nested.feed("# Ch1")
    nested.feed("### Note A")
    assert nested.path == ("Ch1", "Note A")
    nested.feed("### Note B")
    assert nested.path == ("Ch1", "Note B")

    # Deeper levels are kept in the stack but the shown breadcrumb stays three.
    deep = SectionPathTracker()
    for level in range(1, 7):
        deep.feed("#" * level + f" L{level}")
    assert len(deep.path) == 3
    assert deep.path == ("L4", "L5", "L6")


def test_section_path_replaces_heading_and_never_widens_the_base_budget():
    # A heading, a breadcrumb and a topic at their caps together exceed the
    # 280-scalar base budget, which a caller must never be able to trigger by
    # sending legal values: the breadcrumb replaces the heading.
    anchor = build_document_anchor(
        topic="标" * 120,
        section_heading="题" * 120,
        section_path=("章" * 60, "节" * 60),
        active_entities=("今汐",),
    )
    topic, heading, entities, _renderings, path, _profiles = bounded_anchor_parts(
        anchor
    )
    assert heading == ""
    assert path == ("章" * 60, "节" * 60)
    assert entities == ("今汐",)
    assert anchor.base_scalar_count <= MAX_DOCUMENT_ANCHOR_BASE_SCALARS
    assert "section_heading" not in anchor.as_prompt_dict()
    assert anchor.as_prompt_dict()["section_path"] == ["章" * 60, "节" * 60]


def test_established_renderings_cap_keeps_a_late_human_pair():
    auto = [
        EstablishedRendering(f"源{i}", f"Tgt{i}", "auto")
        for i in range(MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS)
    ]
    human = EstablishedRendering("锁暝", "Suoming", "human")
    anchor = build_document_anchor(established_renderings=(*auto, human))
    kept = anchor.established_renderings
    assert len(kept) == MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS
    # The human-confirmed pair arrives last but still wins a slot, and it is
    # first because the prompt renders authority before position.
    assert kept[0] == human
    assert len([item for item in kept if item.authority == "human"]) == 1


def test_confirmed_official_renderings_require_both_sides(tmp_path: Path):
    db = make_terms_db(
        tmp_path / "single_char.db",
        [
            TermRecord("resonator", "fixture", "1", "1", "心", "Hsin"),
            TermRecord("resonator", "fixture", "2", "2", "今汐", "Jinhsi"),
        ],
    )
    translator = SentenceTranslator(db)
    got = translator.confirmed_official_renderings(
        "心大人来了。\n\n心加入了队伍，今汐也在。",
        "Lord Hsin has come. Hsin joined the team, and Jinhsi is here too.",
        to_chinese=False,
    )
    # Context-sensitive pairs are the ones later segments cannot re-lock; the
    # anchor carries them.
    assert ("心", "Hsin") in got
    # Routine multi-character terms are re-locked by the dictionary in every
    # segment; they must not occupy the six-slot anchor budget.
    assert ("今汐", "Jinhsi") not in got
    terms = translator.confirmed_official_terms(
        "心大人来了。\n\n心加入了队伍，今汐也在。",
        "Lord Hsin has come. Hsin joined the team, and Jinhsi is here too.",
        to_chinese=False,
    )
    assert terms.context_sensitive[0] == ("心", "Hsin")
    assert "今汐" in terms.routine_surfaces and "心" not in terms.routine_surfaces
    assert translator.confirmed_official_renderings("心大人来了。", "She has come.", to_chinese=False) == ()


def test_detect_register_four_classes_and_general_byte_identity():
    assert detect_register("版本更新公告：维护时间五月一日。\n- Android：系统要求 RAM 8GB 以上\n- PC：DLSS 与 FPS 设置") == "announcement"
    # Dialogue auto-detection is retired; colon/quote prose stays general.
    assert detect_register("巡游者：站住。\n守岸人：退后，这里很危险。") == "general"
    assert detect_register("S0R1 配队合轴攻略：副词条、声骸与深塔打法全解析。") == "guide"
    assert detect_register("主词条：暴击率\n副词条：暴击、爆伤\n配队：今汐+折枝") == "guide"
    assert detect_register("今汐S0R1\n武器：时和岁稔\n技能：共鸣技能") == "guide"
    assert detect_register("算式 1+1=2 与 10+20，还有 2025+1 年。") == "general"
    assert detect_register("0+1 椿姐出发了。") == "general"
    assert detect_register("0+1 声骸选择") == "guide"
    assert detect_register("他慢慢地走进了房间，看了一眼窗外的天空。") == "general"
    assert detect_register("") == "general"
    general_prompt = _prompt(_plan("他慢慢地走进了房间，看了一眼窗外的天空。"))
    assert "Text register:" not in general_prompt
    announcement_prompt = _prompt(_plan("版本更新公告：维护时间五月一日。\n- Android：系统要求"))
    assert announcement_prompt.count("Text register: announcement") == 1
    # Explicit register still overrides derivation; explicit general appends nothing.
    forced = _prompt(_plan("他慢慢地走进了房间。", context=TranslationContext(register="dialogue")))
    assert "Text register: dialogue" in forced
    suppressed = _prompt(_plan("版本更新公告：维护时间五月一日。", context=TranslationContext(register="general")))
    assert "Text register:" not in suppressed


def test_detect_document_register_lets_neutral_segments_inherit():
    guide_seg = "S0R1 配队合轴攻略：副词条、声骸与深塔打法全解析。"
    neutral = "他慢慢地走进了房间，看了一眼窗外的天空。"
    assert detect_document_register([guide_seg, neutral, guide_seg]) == "guide"
    # The opening segment declares the genre; a lone later section does not.
    assert detect_document_register([neutral, guide_seg]) == "general"
    assert detect_document_register([guide_seg, neutral]) == "guide"
    assert detect_document_register(["版本更新公告：维护时间五月一日。", neutral]) == "announcement"
    assert detect_document_register([neutral]) == "general"


def test_no_kb_locked_guide_text_still_detects_register(monkeypatch):
    # Without KB candidates the model path used to feed lock placeholders to
    # the plan source text, hiding locked guide terms from detect_register.
    # Direction matters: zh->en locks restore the Chinese surfaces, which
    # are the guide markers.
    monkeypatch.setenv("WUWATERM_OPENAI_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("WUWATERM_OPENAI_API_KEY", "fixture")
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "fixture")
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured["system"] = body["messages"][0]["content"]
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    ph_echo = "__WUWA_TERM_0123456789abcdef_0000__"
    ph_chain = "__WUWA_TERM_0123456789abcdef_0001__"

    async def run() -> str:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await _call_llm_async_with_client(
                client,
                f"{ph_echo} farming and {ph_chain} farming guide.",
                ((ph_echo, "声骸", "Echo"), (ph_chain, "共鸣链", "Resonance Chain")),
                to_chinese=False,
            )

    assert asyncio.run(run()) == "ok"
    assert "Text register: guide" in captured["system"]


def test_domain_knowledge_block_tags_only_ambiguous_candidates():
    from wuwaterm.domain_knowledge import DomainKnowledgeCandidate

    def cand(entity_id, surface, zh, en, entity_type, **kw):
        return DomainKnowledgeCandidate(
            entity_id=entity_id, source_surface=surface, zh=zh, en=en,
            entity_type=entity_type, trust_tier="official_authoritative",
            retrieval_channel="lexical_alias", score=0.9, **kw,
        )

    plain = _format_selected_domain_knowledge_block(
        (cand("resonator:1304", "今汐", "今汐", "Jinhsi", "resonator"),), to_chinese=False
    )
    assert "今汐=Jinhsi\n" in plain and "[" not in plain.split("今汐=Jinhsi", 1)[1].splitlines()[0]
    ambiguous = _format_selected_domain_knowledge_block(
        (
            cand("skill:1", "Forte", "共鸣能力", "Forte", "skill"),
            cand("term:2", "Forte", "旋律", "Forte", "lore"),
        ),
        to_chinese=True,
    )
    assert "Forte=共鸣能力 / 旋律 [skill/lore]" in ambiguous
    contested = _format_selected_domain_knowledge_block(
        (cand("element:1", "冷凝", "冷凝", "Glacio", "element", requires_domain_context=True),),
        to_chinese=False,
    )
    assert "冷凝=Glacio [element]" in contested
    long_tag = _format_selected_domain_knowledge_block(
        (
            cand("sonata_fetter:1", "Wide", "宽", "Wide", "sonata_fetter"),
            cand("resonator:1", "Wide", "广", "Wide", "resonator"),
        ),
        to_chinese=True,
    )
    tag = long_tag.split("[", 1)[1].split("]", 1)[0]
    assert len(tag) <= 24
    # Tags join whole-or-not at all: no mid-word truncation like sonata_fe.
    cut_tag = _format_selected_domain_knowledge_block(
        (
            cand("weapon_passive:1", "Wide", "宽", "Wide", "weapon_passive"),
            cand("sonata_fetter:1", "Wide", "广", "Wide", "sonata_fetter"),
            cand("resonator:1", "Wide", "阔", "Wide", "resonator"),
        ),
        to_chinese=True,
    )
    # sonata_fetter is skipped whole (it would overflow), and the next
    # complete tag joins instead: weapon_passive/resonator is exactly 24.
    assert "[weapon_passive/resonator]" in cut_tag
    assert "sonata_fetter" not in cut_tag.split("[", 1)[1]
    # A sole over-long first tag is skipped whole, never cut mid-word; a
    # later short tag can still render.
    overlong = _format_selected_domain_knowledge_block(
        (
            cand("very_long_entity_type_name:1", "Wide", "宽", "Wide", "a_very_long_entity_type_name"),
            cand("term:2", "Wide", "广", "Wide", "term"),
        ),
        to_chinese=True,
    )
    assert "Wide=宽 / 广 [term]" in overlong


def test_reference_tiers_demote_without_dropping_and_block_fragment_aliases():
    from wuwaterm.domain_knowledge import (
        DomainKnowledgeCandidate,
        prepare_prompt_domain_knowledge_candidates,
    )
    from wuwaterm.translation_plan import assemble_request_evidence, build_translation_prompt

    # 1. Strict-fragment aliases (former "part of:" hits) never enter prompts,
    #    while real non-fragment aliases and leading-article matches stay.
    src_zh = "戏中人与老无冠在鸣潮相遇。"
    frag = DomainKnowledgeCandidate(
        entity_id="term:theatrical",
        source_surface="戏中",
        zh="戏中人生",
        en="Theatrical Moment",
        entity_type="term",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=0.9,
        evidence_tier="exact_alias",
        matched_source_spans=((0, 2),),
    )
    real_alias = DomainKnowledgeCandidate(
        entity_id="monster:340000010",
        source_surface="老无冠",
        zh="无冠者",
        en="Crownless",
        entity_type="monster",
        trust_tier="community_curated",
        retrieval_channel="lexical_alias",
        score=0.8,
        evidence_tier="exact_alias",
        matched_source_spans=((4, 7),),
    )
    kept_zh = prepare_prompt_domain_knowledge_candidates(src_zh, (frag, real_alias))
    assert [c.source_surface for c in kept_zh] == ["老无冠"]

    # 1b. Unfamiliar longer names must not inherit an existing resonator/weapon/
    #     monster/echo_skill via a 2-char curated prefix/substring alias in prompts,
    #     while gameplay term prefixes stay eligible.
    unfamiliar_zh = "新角色星岚诺手持雷鸣剑，测试光噪机制。"
    prefix_res = DomainKnowledgeCandidate(
        entity_id="resonator:9901",
        source_surface="星岚",
        zh="星岚塔",
        en="Starveil",
        entity_type="resonator",
        trust_tier="community_curated",
        retrieval_channel="lexical_alias",
        score=0.9,
        evidence_tier="exact_alias",
        matched_source_spans=((3, 5),),
    )
    prefix_echo = DomainKnowledgeCandidate(
        entity_id="echo_skill:9902",
        source_surface="雷鸣",
        zh="幻形为雷鸣之鳞，连续攻击敌人造成导电伤害",
        en="Transform into Thunder Scale and strike repeatedly",
        entity_type="echo_skill",
        trust_tier="community_curated",
        retrieval_channel="lexical_alias",
        score=0.9,
        evidence_tier="exact_alias",
        matched_source_spans=((8, 10),),
    )
    term_prefix = DomainKnowledgeCandidate(
        entity_id="term:9903",
        source_surface="光噪",
        zh="光噪效应",
        en="Spectro Frazzle",
        entity_type="term",
        trust_tier="community_curated",
        retrieval_channel="lexical_alias",
        score=0.9,
        evidence_tier="exact_alias",
        matched_source_spans=((14, 16),),
    )
    kept_unfamiliar = prepare_prompt_domain_knowledge_candidates(
        unfamiliar_zh, (prefix_res, prefix_echo, term_prefix)
    )
    assert [c.source_surface for c in kept_unfamiliar] == ["光噪"]
    built_unfamiliar = build_translation_prompt(
        TranslationPlan(
            source_text=unfamiliar_zh,
            prepared_text=unfamiliar_zh,
            locked_text=unfamiliar_zh,
            locks=(),
            references=(),
            to_chinese=False,
            domain_knowledge_candidates=(prefix_res, prefix_echo, term_prefix),
        )
    )
    sys_unfamiliar = built_unfamiliar.messages[0]["content"]
    assert "Starveil" not in sys_unfamiliar
    assert "Thunder Scale" not in sys_unfamiliar
    assert "光噪=Spectro Frazzle" in sys_unfamiliar

    # 2. Multi-word lowercase English entity soft candidates require game
    #    context (blocked in non-game prose, kept in game prose).
    non_game = "A black and white sheet of paper lay on Turing's desk."
    bw = DomainKnowledgeCandidate(
        entity_id="lore_doc:bw",
        source_surface="Black and White",
        zh="黑与白",
        en="Black and White",
        entity_type="lore_doc",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=0.9,
        evidence_tier="exact_surface",
        matched_source_spans=((2, 17),),
    )
    assert prepare_prompt_domain_knowledge_candidates(non_game, (bw,)) == ()
    game_text = "In Wuthering Waves, a main damage dealer buffs the team."
    mdd = DomainKnowledgeCandidate(
        entity_id="role_tag:mdd",
        source_surface="Main Damage Dealer",
        zh="主力输出",
        en="Main Damage Dealer",
        entity_type="role_tag",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=0.9,
        evidence_tier="exact_surface",
        matched_source_spans=((22, 40),),
    )
    assert [
        c.source_surface
        for c in prepare_prompt_domain_knowledge_candidates(game_text, (mdd,))
    ] == ["Main Damage Dealer"]

    # 3. Speaker/skill-only and lowercase-for-capitalized-official dictionary
    #    references move to Extra game terms without dropping, without taking
    #    KB budget, and with optional ledger obligation; mixed-category surfaces
    #    stay in Dictionary term references.
    source_en = "Jinhsi met Chase and Exiles with a tone and support and healer."
    refs = (
        TermReference("Jinhsi", "今汐", "Jinhsi", "resonator", (TermOccurrence(0, 6, "Jinhsi", 0, 0, 6),)),
        TermReference("Chase", "查特", "Chase", "speaker", (TermOccurrence(11, 16, "Chase", 0, 11, 16),)),
        TermReference("Exiles", "马仔", "Exiles", "speaker", (TermOccurrence(21, 27, "Exiles", 0, 21, 27),)),
        TermReference("Exiles", "流放者", "Exiles", "echo", (TermOccurrence(21, 27, "Exiles", 0, 21, 27),)),
        TermReference("tone", "提示音", "Tone", "speaker", (TermOccurrence(35, 39, "tone", 0, 35, 39),), origin="dictionary_soft_casing", reason="soft_casing"),
        TermReference("support and healer", "生存治疗", "Support and Healer", "core_term", (TermOccurrence(44, 62, "support and healer", 0, 44, 62),), origin="dictionary_soft_casing", reason="soft_casing"),
    )
    evidence = assemble_request_evidence(source_text=source_en, references=refs, to_chinese=True)
    plan = TranslationPlan(
        source_text=source_en,
        prepared_text=source_en,
        locked_text=source_en,
        locks=(),
        references=refs,
        to_chinese=True,
        evidence_ledger=evidence.ledger,
        domain_knowledge_render=evidence.domain_knowledge,
    )
    built = build_translation_prompt(plan)
    sys_prompt = built.messages[0]["content"]
    dict_part, extra_part = sys_prompt.split("Extra game terms (reference only):\n", 1)
    assert "Jinhsi = 今汐" in dict_part
    assert "Exiles = 马仔 (speaker) / 流放者 (echo)" in dict_part
    assert "Chase = 查特" not in dict_part and "Chase = 查特" in extra_part
    assert "tone = 提示音" not in dict_part and "tone = 提示音" in extra_part
    assert "support and healer = 生存治疗" not in dict_part and "support and healer = 生存治疗" in extra_part
    # All demoted dictionary mentions carry optional obligation in the ledger.
    demoted_mentions = [
        m for m in evidence.ledger.mentions if m.surface in {"Chase", "tone", "support and healer"}
    ]
    assert demoted_mentions and all(m.obligation == "optional" for m in demoted_mentions)
    # PromptReferenceRecord still preserves all dictionary references truthfully.
    recorded_sources = {it.source for it in built.rendered_references.items if it.kind == "dictionary_reference"}
    assert {"Jinhsi", "Chase", "Exiles", "tone", "support and healer"} <= recorded_sources
    assert built.rendered_references.knowledge_revision is None


# --------------------------------------------------------------------------
# Short surface senses: a longer term sharing the head word
# --------------------------------------------------------------------------

_FORTE_LOCK = "__WUWA_TERM_0000000000000001_0000__"


def test_bare_head_word_keeps_its_official_senses_beside_the_longer_term():
    # The model used to read the locked Forte Circuit = 共鸣回路 as the name of
    # the bare word Forte. The bare word now carries its own official senses.
    plan = _plan(
        "Sanhua's Forte of ice manipulation is powerful.",
        to_chinese=True,
        locked_text=f"Sanhua's {_FORTE_LOCK} of ice manipulation is powerful.",
        locks=((_FORTE_LOCK, "共鸣回路", "Forte Circuit"),),
    )
    prompt = _prompt(plan)
    assert "Forte (alone)=共鸣能力 / 共鸣天赋 / 技能" in prompt
    assert "Forte Circuit=共鸣回路 only as the full phrase" in prompt


@pytest.mark.parametrize(
    "text",
    (
        "Forte Circuit deals damage.",
        "Forte Circuits deal damage.",
        "Forte  Circuit deals damage.",
    ),
)
def test_head_word_inside_the_full_phrase_is_not_shadowed(text):
    # The plural and a doubled space are the same longer term, so neither may
    # turn the bare-word guard on: a prompt without the bare word stays
    # byte-identical.
    plan = _plan(
        text,
        to_chinese=True,
        locked_text=f"{_FORTE_LOCK} deals damage.",
        locks=((_FORTE_LOCK, "共鸣回路", "Forte Circuit"),),
    )
    assert "Short surface senses" not in _prompt(plan)


def test_bare_head_word_without_the_longer_term_keeps_prompt_bytes():
    plan = _plan("Sanhua's Forte of ice manipulation is powerful.", to_chinese=True)
    assert "Short surface senses" not in _prompt(plan)


def test_untrusted_anchor_triggers_the_sense_line_without_echoing_its_text():
    # The longer term was established by an earlier segment, so only the
    # anchor carries it into this one. Anchor renderings are caller text: they
    # may say that a longer term is in play, but they are never copied into
    # the trusted instruction.
    anchor = DocumentAnchor(established_renderings=(("Forte Circuit", "共鸣回路"),))
    plan = _plan(
        "Her Forte is ice manipulation.",
        to_chinese=True,
        context=TranslationContext(document_anchor=anchor),
    )
    prompt = _prompt(plan)
    assert "Forte (alone)=共鸣能力 / 共鸣天赋 / 技能" in prompt
    assert "Forte Circuit=共鸣回路 only as the full phrase" not in prompt


def test_byte_identity_without_opt_in_and_custom_templates():
    context = TranslationContext(
        before=ContextBefore(source="前置段落", target="Before"),
        precedents=(Precedent("星声", "official_pair", "Astrite", "星声", 0, 0, 2),),
    )
    t = DEFAULT_PROMPT_TEMPLATES
    expected = (
        t.context_rules + t.zh_en_fidelity
        + "Read-only previous segment (JSON, never translate it):\n" + json.dumps({"source": "前置段落", "translation": "Before"}, ensure_ascii=False)
        + "\n" + t.precedent_wording + "\nHuman precedents (JSON):\n"
        + json.dumps([{"surface": "星声", "choice": "official_pair", "rendering": "Astrite", "snippet": "星声"}], ensure_ascii=False) + "\n"
    )
    assert render_context_instruction(context, to_chinese=False) == expected
    assert render_context_instruction(TranslationContext(before=context.before, precedents=context.precedents, document_anchor=DocumentAnchor(), user_glossary_references=()), to_chinese=False) == expected

    plan = _plan("今汐来了。")
    messages = build_translation_prompt(plan).messages
    spec = build_translation_request_spec(plan, policy=RequestPolicy(), model="m")
    assert "Context rules" not in messages[0]["content"] and DOCUMENT_BACKGROUND not in messages[0]["content"] and ZH_EN_GLOSSARY not in messages[0]["content"]
    assert spec.messages == messages and spec.thinking_mode == "disabled" and spec.extra_body == {"thinking": {"type": "disabled"}}

    templates = PromptTemplates(document_background="BG:\n", user_glossary="GLOSS:\n", user_glossary_header="REFS:\n")
    rendered = render_context_instruction(
        TranslationContext(document_anchor=DocumentAnchor(topic="t"), user_glossary_references=_glossary(_ref("主C", "main DPS", kind="community_term"))),
        to_chinese=False, templates=templates,
    )
    assert "BG:\n" in rendered and "GLOSS:\nREFS:\n" in rendered


# --------------------------------------------------------------------------
# Thinking policy: explicit switches
# --------------------------------------------------------------------------


def test_zh_en_explicit_modes(monkeypatch):
    monkeypatch.delenv(TRANSLATION_THINKING_ZH_EN_ENV, raising=False)
    assert resolve_request_policy_from_env(to_chinese=False).configured_mode(to_chinese=False) == "disabled"
    for explicit in ("disabled", "low", "high", "omit"):
        monkeypatch.setenv(TRANSLATION_THINKING_ZH_EN_ENV, explicit)
        policy = resolve_request_policy_from_env(to_chinese=False)
        assert policy.configured_mode(to_chinese=False) == explicit


def test_zh_en_policy_identity_carries_the_mode():
    disabled_policy, omit_policy = RequestPolicy(configured_thinking_zh_en="disabled"), RequestPolicy(configured_thinking_zh_en="omit")
    disabled_payload = disabled_policy.to_identity_dict(to_chinese=False)
    assert set(disabled_payload) == {
        "timeout_seconds", "max_corrective_calls", "structural_retry_min_remaining_seconds",
        "retry_budget_headroom_seconds", "direction", "configured_thinking",
    }
    assert disabled_payload["configured_thinking"] == "disabled" and omit_policy.to_identity_dict(to_chinese=False)["configured_thinking"] == "omit"
    assert len({canonical_json(p.to_identity_dict(to_chinese=False)) for p in (disabled_policy, omit_policy)}) == 2


def test_official_surfaces_and_glossary_selection_bounds():
    lock = ("__WUWA_TERM_0000000000000000_0000__", "星声", "Astrite")
    assert set(official_source_surfaces((lock,), (TermReference("声骸", "声骸", "Echo", "core_term"),), to_chinese=False)) == {"声骸", "星声"}
    assert set(official_source_surfaces((lock,), (TermReference("Echo", "声骸", "Echo", "core_term"),), to_chinese=True)) == {"Echo", "Astrite"}

    ref = UserGlossaryReference(id="tb-001", source="主C", target="main DPS", direction="en", kind="community_term")
    assert select_prompt_references([ref], direction="en") == (ref,) and select_prompt_references([ref], direction="zh") == ()
    assert select_prompt_references([ref], direction="en", official_surfaces=("主c",)) == () and select_prompt_references([ref], direction="en", limit=0) == ()
