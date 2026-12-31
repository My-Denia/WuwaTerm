"""Case-relaxed official English spellings reach the model as references only.

An English sentence a player actually writes says ``echoes``, ``waveplates`` and
``resonator`` in lowercase, while the dictionary stores ``Echo``, ``Waveplate``
and ``Resonator``. The exact matcher cannot see those, so before this channel
the official pair never reached the model at all. Relaxing casing and number
must never relax the lock: every hit here is a reference, it needs game context
in its own natural paragraph, and an ordinary English paragraph keeps the
prompt it carried before the channel existed.
"""

from __future__ import annotations

import pytest

from tests._product_test_helpers import make_terms_db
from wuwaterm import term_preparation
from wuwaterm.lookup import build_lockable_snapshot
from wuwaterm.models import TermEntry, TermRecord
from wuwaterm.protected_text import ProtectedStructure, ProtectedText
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.translation_plan import assemble_domain_knowledge
from wuwaterm.term_matching import (
    soft_casing_reference_index,
    uninflected_english_surfaces,
)
from wuwaterm.term_preparation import (
    PreparedTerms,
    partition_references,
    prepare_protected_terms,
    prepare_term_segment,
    references_need_scope_instruction,
)

SOFT_ORIGIN = "dictionary_soft_casing"


def _entry(
    index: int,
    category: str,
    zh: str,
    en: str,
    *,
    source_file: str = "fixture",
    text_key: str = "",
) -> TermEntry:
    return TermEntry(
        id=index,
        category=category,
        source_file=source_file,
        source_id=str(index),
        text_key=text_key or f"Key_{index}",
        zh=zh,
        en=en,
        pinyin="",
        pinyin_abbrev="",
    )


# Ordinary English words and phrases sit in the dictionary too: "Echo", "Star",
# "Old Man" and "Crowd" are official surfaces whose lowercase spelling is
# everyday prose.
GAME_TERMS = (
    _entry(1, "core_term", "声骸", "Echo"),
    _entry(2, "item", "结晶波片", "Waveplate"),
    _entry(3, "core_term", "共鸣者", "Resonator"),
    _entry(4, "core_term", "无音区", "Tacet Field"),
    _entry(5, "resonator", "今汐", "Jinhsi"),
    _entry(6, "speaker", "老爷爷", "Old Man"),
    _entry(7, "core_term", "星星", "Star"),
    _entry(8, "speaker", "人群", "Crowd"),
)


def _prepare(
    text: str,
    entries: tuple[TermEntry, ...] = GAME_TERMS,
    *,
    to_chinese: bool = True,
) -> PreparedTerms:
    snapshot = build_lockable_snapshot({}, entries)
    return prepare_term_segment(
        text,
        lockable=snapshot.eligible_lockable,
        context_text=text,
        context_offset=0,
        categories=snapshot.source_categories,
        reference_only=snapshot.reference_only_sources,
        to_chinese=to_chinese,
        allow_plural_inflection=to_chinese,
        nfkc_spellings=snapshot.nfkc_spellings,
        placeholder_prefix="__P_",
        reference_candidates=snapshot.reference_candidates,
        soft_sources=snapshot.soft_sources,
        context_gated_reference_only=snapshot.context_gated_reference_only_sources,
        matcher=snapshot.matcher,
        extended_matcher_factory=snapshot.extended_matcher,
        soft_casing_index=snapshot.soft_casing_index if to_chinese else None,
    )


def _soft_sources(prepared: PreparedTerms) -> set[str]:
    return {
        reference.source
        for reference in prepared.references
        if reference.origin == SOFT_ORIGIN
    }


def _prepare_protected(
    segments: tuple[str, ...],
    structures: tuple[ProtectedStructure, ...],
    entries: tuple[TermEntry, ...] = GAME_TERMS,
) -> PreparedTerms:
    snapshot = build_lockable_snapshot({}, entries)
    return prepare_protected_terms(
        ProtectedText(segments, structures),
        lockable=snapshot.eligible_lockable,
        categories=snapshot.source_categories,
        reference_only=snapshot.reference_only_sources,
        to_chinese=True,
        allow_plural_inflection=True,
        placeholder_prefix="__P_",
        reference_candidates=snapshot.reference_candidates,
        soft_sources=snapshot.soft_sources,
        context_gated_reference_only=snapshot.context_gated_reference_only_sources,
        matcher=snapshot.matcher,
        extended_matcher_factory=snapshot.extended_matcher,
        soft_casing_index=snapshot.soft_casing_index,
    )


def test_lowercase_game_sentence_reaches_references_and_never_locks():
    text = "Equip this echo to your resonator and spend waveplates."

    prepared = _prepare(text)

    # No placeholder is produced: a casing relaxation may only hint.
    assert prepared.locks == ()
    assert prepared.locked_text == text
    assert _soft_sources(prepared) == {"echo", "resonator", "waveplates"}
    by_source = {
        reference.source: reference
        for reference in prepared.references
        if reference.origin == SOFT_ORIGIN
    }
    assert (by_source["echo"].zh, by_source["echo"].en, by_source["echo"].category) == (
        "声骸",
        "Echo",
        "core_term",
    )
    assert by_source["waveplates"].reason == "soft_casing"
    assert references_need_scope_instruction(prepared.references) is True
    # Every occurrence range is the text that was matched, so a later scoped
    # snippet can never point at different characters.
    for reference in prepared.references:
        for occurrence in reference.occurrences:
            assert text[occurrence.start : occurrence.end] == reference.source


def test_lowercase_multi_word_phrase_follows_the_same_gate():
    # "tacet" is a curated Wuthering Waves marker, so the paragraph qualifies
    # and the folded plural of the official "Tacet Field" reaches the model.
    prepared = _prepare("the tacet fields reset every week")

    assert prepared.locks == ()
    assert _soft_sources(prepared) == {"tacet fields"}
    assert prepared.references[0].en == "Tacet Field"


@pytest.mark.parametrize(
    "text",
    (
        "The sound echoed across the valley.",
        "Her voice was just an echo.",
        "She heard echoes of the argument in the hallway.",
        "A quiet, reserved old man sat by the fire.",
        "A single star appeared above the horizon.",
        "The crowd pushed toward the gate.",
    ),
)
def test_ordinary_english_sentence_stays_free_of_game_hints(text: str):
    prepared = _prepare(text)

    assert prepared.references == ()
    assert prepared.locks == ()
    assert prepared.locked_text == text


def test_one_lowercase_term_does_not_carry_its_paragraph_on_its_own():
    # "waveplates" is Wuthering Waves vocabulary, but nothing local separates a
    # lone lowercase English word from ordinary prose, so the paragraph gate
    # keeps it out until the paragraph says something else about the game.
    assert _prepare("How many waveplates do I need?").references == ()

    # The same word in a paragraph that names a resonator is admitted, and the
    # ordinary second paragraph of the same request stays clean.
    text = "Jinhsi needs waveplates.\n\nShe heard echoes in the hallway."
    prepared = _prepare(text)

    sources = {reference.source for reference in prepared.references}
    assert sources == {"Jinhsi", "waveplates"}
    waveplates = next(
        reference for reference in prepared.references if reference.source == "waveplates"
    )
    assert waveplates.occurrences[0].start < text.index("\n\n")


def test_everyday_word_phrases_need_context_like_every_other_spelling():
    # "old man" and "star" are ordinary English wherever they appear; only the
    # paragraph's own game context may turn them into a reference.
    ordinary = _prepare("A quiet, reserved old man watched the star.")
    assert _soft_sources(ordinary) == set()

    game = _prepare("A quiet, reserved old man watched Jinhsi.")
    assert _soft_sources(game) == {"old man"}


def test_dialogue_labels_and_generic_terms_cannot_authorize_soft_casing():
    entries = GAME_TERMS + (
        _entry(9, "speaker", "追逐", "Chase"),
        _entry(10, "speaker", "时刻", "Moments"),
        _entry(11, "speaker", "守卫", "Guard"),
        _entry(12, "speaker", "提示音", "Tone"),
        _entry(13, "core_term", "导电", "Electro"),
        _entry(14, "core_term", "超频", "Overclocking"),
        _entry(15, "core_term", "迅捷", "Speed"),
        _entry(16, "core_term", "共鸣效率", "Energy Regen"),
    )
    prose = "The old man spoke to the guard in a quiet tone for a few moments."
    for label in ("Chase", "Electro", "Waveplate", "Overclocking", "Speed", "Energy Regen"):
        prepared = _prepare(f"{label}: {prose}", entries)
        assert label in {ref.source for ref in prepared.references}
        assert not _soft_sources(prepared)
    assert _soft_sources(_prepare(f"Jinhsi: {prose}", entries)) == {
        "old man", "guard", "tone", "moments",
    }


def test_relaxed_multiword_hint_cannot_anchor_its_own_document():
    source = "In Genshin Impact, the support and healer wait by the gate."
    hint = term_preparation.TermReference(
        "support and healer", "生存治疗", "Support and Healer", "core_term",
        origin=SOFT_ORIGIN, reason="soft_casing",
    )
    render = assemble_domain_knowledge(source_text=source, references=(hint,), to_chinese=True)
    assert render.admitted_references == ()


def test_casing_relaxation_reuses_the_shared_plural_rule():
    # "Echo" takes "es", so "echoes" is admitted; the invented "echos" is not.
    prepared = _prepare("Jinhsi collects echos and echoes.")

    sources = {reference.source for reference in prepared.references}
    assert "echoes" in sources
    assert "echos" not in sources
    assert prepared.locks == ()


def test_excluded_and_derived_surfaces_are_not_case_relaxed():
    derived = _entry(
        9,
        "location",
        "拉贝尔学部",
        "Labelle Faculty",
        source_file="Textmaps/multi_text/MultiText.json",
        text_key="Area_41043_Title",
    )
    index = soft_casing_reference_index(
        GAME_TERMS + (derived,),
        frozenset({"Echo"}),
        uninflected=uninflected_english_surfaces(GAME_TERMS + (derived,)),
    )

    # The official-corpus census measured "Echo" as an ordinary word in free
    # text, so it keeps its silent treatment; a derived row already reaches the
    # model through the derived soft-casing channel.
    assert "echo" not in index.spellings
    assert "echoes" not in index.spellings
    assert "labelle faculty" not in index.spellings
    assert "waveplates" in index.spellings


def test_exact_casing_and_chinese_to_english_are_unchanged():
    # An exact official spelling is still matched, but G4 delivers it as a
    # soft reference in the en->zh direction.
    locked = _prepare("Equip this Echo.")
    assert locked.locks == ()
    assert [(ref.zh, ref.en) for ref in locked.references] == [("声骸", "Echo")]

    # The zh->en direction has no case-relaxed channel at all.
    english = _prepare("Equip this echo to your resonator.", to_chinese=False)
    assert english.references == ()
    assert english.locks == ()
    assert english.locked_text == "Equip this echo to your resonator."


def test_snapshot_bundle_carries_the_case_relaxed_channel(monkeypatch, tmp_path):
    # The channel is only useful if the runtime bundle reaches the en->zh path,
    # so this walks the route a request takes instead of hand-building the
    # index.
    monkeypatch.setenv("WUWATERM_OPENAI_BASE_URL", "http://127.0.0.1:4000/v1")
    monkeypatch.setenv("WUWATERM_OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "test-model")
    db_path = make_terms_db(
        tmp_path / "terms.db",
        (
            TermRecord("resonator", "fixture", "1", "1", "今汐", "Jinhsi"),
            TermRecord("core_term", "fixture", "2", "2", "声骸", "Echo"),
        ),
    )
    translator = SentenceTranslator(db_path)

    prepared = translator._lock_terms_with_references(
        "Jinhsi needs more echoes.",
        to_chinese=True,
        allow_plural_inflection=True,
    )

    assert prepared.locks == ()
    assert [
        (reference.source, reference.zh, reference.en, reference.reason)
        for reference in prepared.references
        if reference.origin == SOFT_ORIGIN
    ] == [("echoes", "声骸", "Echo", "soft_casing")]


def test_hyphenated_and_punctuated_surfaces_get_no_space_spelling():
    entries = GAME_TERMS + (
        _entry(10, "item", "某物", "Type-S Restorative"),
        _entry(11, "item", "另一物", "No. 1"),
    )
    index = soft_casing_reference_index(
        entries, uninflected=uninflected_english_surfaces(entries)
    )

    # The scan joins words with a single space, so a surface whose own words do
    # not rebuild it exactly must not become a spaced alias.
    assert "type-s restorative" not in index.spellings
    assert "type s restorative" not in index.spellings
    assert "no 1" not in index.spellings
    assert _prepare("the type-s restorative works", entries).references == ()


def test_a_visible_segment_boundary_is_not_a_word_boundary():
    index = soft_casing_reference_index(
        GAME_TERMS, uninflected=uninflected_english_surfaces(GAME_TERMS)
    )

    # "<b>Echo</b>s" splits into the visible segment "Echo" and a trailing "s"
    # that no structure hides, so the context reads "Echos" and the glued stem
    # is not a word of its own.
    assert index.matches("Echo", "Echos", 0) == ()
    # The neighbouring fullwidth letter becomes part of the same word.
    glued = _prepare_protected(("Ｘ", "Echo"), (ProtectedStructure("<b>"),))
    assert not glued.locks and not glued.references
    assert [match.spelling for match in index.matches("Echo", "Echo", 0)] == ["Echo"]


def test_protected_request_derives_paragraph_context_once(monkeypatch):
    # A protected request is many visible segments over one context. Deriving
    # the paragraph spans and official paragraphs per segment would rescan the
    # whole context once per segment, so the request must do it once.
    calls: list[int] = []
    original = term_preparation._paragraphs_with_official_terms

    def counting(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(
        term_preparation, "_paragraphs_with_official_terms", counting
    )
    prepared = _prepare_protected(
        ("Jinhsi needs more echoes.", "spend waveplates on echoes.", ""),
        (ProtectedStructure("<b>", " "), ProtectedStructure("</b>", " ")),
    )

    assert len(calls) == 1
    assert _soft_sources(prepared) == {"echoes", "waveplates"}


# The official 安魂/Lullaby row is a game term, but a lowercase "lullaby" in a
# singing or humming sentence is ordinary English. These cases pin the narrow
# exception: one pair, one exact spelling, one occurrence at a time.
LULLABY_TERMS = GAME_TERMS + (_entry(20, "item", "安魂", "Lullaby"),)


def _lullaby_pairs(prepared: PreparedTerms) -> set[tuple[str, str]]:
    return {
        (reference.zh, reference.en)
        for reference in prepared.references
        if reference.en == "Lullaby"
    }


@pytest.mark.parametrize(
    "text",
    (
        "Jinhsi was singing a lullaby.",
        "Jinhsi sang her a lullaby.",
        "Jinhsi heard the lullaby her mother used to sing.",
        "Jinhsi hummed mama’s lullaby.",
    ),
)
def test_singing_or_humming_lullaby_withholds_only_the_requiem_pair(text: str):
    index = soft_casing_reference_index(
        LULLABY_TERMS, uninflected=uninflected_english_surfaces(LULLABY_TERMS)
    )
    assert ("安魂", "Lullaby") in index.spellings["lullaby"]

    prepared = _prepare(text, LULLABY_TERMS)

    assert prepared.locks == ()
    assert _lullaby_pairs(prepared) == set()


@pytest.mark.parametrize(
    "text",
    (
        "Jinhsi said one word: lullaby.",
        "Jinhsi knows this lullaby.",
        "Jinhsi equipped the lullaby.",
        "Jinhsi equipped the lullaby her mother upgraded while humming.",
        # A song verb in the previous paragraph is not this occurrence's
        # grammar: the lookaround stays inside its own paragraph.
        "Jinhsi sang\n\nlullaby, Jinhsi noted.",
    ),
)
def test_lullaby_outside_song_grammar_keeps_the_requiem_reference(text: str):
    prepared = _prepare(text, LULLABY_TERMS)

    assert _lullaby_pairs(prepared) == {("安魂", "Lullaby")}


def test_official_casing_keeps_its_exact_locking():
    prepared = _prepare("Jinhsi heard Lullaby.", LULLABY_TERMS)

    assert prepared.locks == ()
    assert [(ref.zh, ref.en) for ref in prepared.references if ref.en == "Lullaby"] == [
        ("安魂", "Lullaby")
    ]


@pytest.mark.parametrize("verb", ["sang", "ｓａｎｇ"])
def test_lullaby_skip_is_per_occurrence_in_one_sentence(verb):
    text = f"Jinhsi equipped the lullaby, then {verb} a lullaby."
    prepared = _prepare(text, LULLABY_TERMS)

    partition = partition_references(prepared.locked_text, prepared.references)
    assert all(ref.en != "Lullaby" for ref in partition.global_refs)
    (ref,) = [r for r in partition.scoped_refs if (r.zh, r.en) == ("安魂", "Lullaby")]
    (occ,) = ref.occurrences
    assert occ.start == text.index("lullaby")
    assert occ.model_start == prepared.locked_text.index("lullaby")
    assert prepared.locked_text[occ.model_start : occ.model_end] == "lullaby"


def test_protected_grammar_uses_visible_context_and_original_coordinates():
    segments = ("㈱  Jinhsi equipped the ", "ｌｕｌｌａｂｙ, then ｓａｎｇ", " a lullaby.")
    prepared = _prepare_protected(
        segments, (ProtectedStructure("<b>"), ProtectedStructure("</b>")), LULLABY_TERMS
    )
    partition = partition_references(prepared.locked_text, prepared.references)
    ref, = [item for item in partition.scoped_refs if item.en == "Lullaby"]
    occ, = ref.occurrences
    assert (occ.segment_index, occ.start, occ.end) == (1, 0, 7)
    assert prepared.locked_text[occ.model_start:occ.model_end] == "ｌｕｌｌａｂｙ"
    assert occ.matched_text == segments[1][:7]


def test_a_second_lullaby_meaning_keeps_its_reference():
    entries = LULLABY_TERMS + (_entry(21, "core_term", "摇篮曲", "Lullaby"),)
    prepared = _prepare("Jinhsi was singing a lullaby.", entries)

    assert _lullaby_pairs(prepared) == {("摇篮曲", "Lullaby")}


def test_a_longer_official_name_keeps_its_reference():
    entries = LULLABY_TERMS + (_entry(22, "item", "星夜摇篮曲", "Starlit Lullaby"),)
    prepared = _prepare("Jinhsi played starlit lullaby.", entries)

    # The longer spelling owns the occurrence, so the standalone 安魂/Lullaby
    # pair is never attached to it.
    assert _lullaby_pairs(prepared) == set()
    assert any(
        (reference.zh, reference.en) == ("星夜摇篮曲", "Starlit Lullaby")
        for reference in prepared.references
    )


def test_singing_context_reads_across_protected_segments():
    prepared = _prepare_protected(
        ("Jinhsi was singing a ", "lullaby"),
        (ProtectedStructure("<b>"),),
        LULLABY_TERMS,
    )

    assert _lullaby_pairs(prepared) == set()
