"""A name that only cuts a longer, unrecorded name reaches no channel."""

from __future__ import annotations

import re

import pytest

from wuwaterm.lookup import build_lockable_snapshot
from wuwaterm.models import TermEntry
from wuwaterm.name_boundary import load_name_boundary_table
from wuwaterm.review import _ReviewIndex
from wuwaterm.term_preparation import prepare_term_segment, without_cut_names

ENTRIES = tuple(
    TermEntry(index, category, "fixture", str(index), f"Key_{index}", zh, en, "", "")
    for index, (category, zh, en) in enumerate(
        (
            ("speaker", "卡洛", "Carlow"),
            ("speaker", "塞维", "Sevi"),
            ("resonator", "安可", "Encore"),
            ("resonator", "莉莉", "Lily"),
            ("resonator", "夏空", "Ciaccona"),
            ("speaker", "小发", "Fa"),
        ),
        1,
    )
)
ZH_HANT = ((2, "塞維", "塞維"),)


@pytest.mark.parametrize(
    ("text", "names"),
    [
        ("卡洛娅把灯关了。", {}),
        ("塞維尼把燈關了。", {}),
        ("卡洛内娅来了。", {}),
        ("阿卡洛来了。", {}),
        ("卡洛威胁我。", {0: "卡洛"}),
        ("卡洛伯爵来了。", {0: "卡洛"}),
        ("伶俐安可来了。", {2: "安可"}),
        ("安可说她很累。", {0: "安可"}),
        ("卡洛娅来了，卡洛也来了。", {6: "卡洛"}),
        ("小发明修好了。", {}),
        # Player text puts playable characters beside any verb.
        ("切莉莉加一层盾。", {1: "莉莉"}),
        ("莉莉娅来了。", {}),
        ("夏空拉响了警报。", {0: "夏空"}),
        # So does player shorthand for a place: 深塔 is curated, not official.
        ("深塔莉莉来了。", {2: "莉莉"}),
    ],
)
def test_every_channel_drops_only_the_cut_occurrence(text, names):
    bundle = build_lockable_snapshot({}, ENTRIES, zh_hant_surfaces=ZH_HANT)

    def prepare(to_chinese):
        return prepare_term_segment(
            text,
            lockable=bundle.eligible_lockable,
            context_text=text,
            context_offset=0,
            categories=bundle.source_categories,
            reference_only=bundle.reference_only_sources,
            to_chinese=to_chinese,
            allow_plural_inflection=False,
            nfkc_spellings=bundle.nfkc_spellings,
            placeholder_prefix="__WUWA_TERM_0123456789abcdef_",
            matcher=bundle.matcher,
        )

    referenced = {
        occurrence.start: occurrence.matched_text
        for reference in prepare(False).references
        for occurrence in reference.occurrences
    }
    assert referenced == names

    # Without a model every lock is written out in English: 小发明 -> Fa明.
    locked = text
    for start, name in sorted(names.items(), reverse=True):
        locked = locked[:start] + "#" + locked[start + len(name) :]
    assert re.sub(r"__WUWA_TERM_\w+?__", "#", prepare(None).locked_text) == locked

    retrieval_text = without_cut_names(text, bundle.matcher)
    assert len(retrieval_text) == len(text)
    assert {
        start: name
        for name in ("卡洛", "塞維", "安可", "莉莉", "夏空", "小发")
        for start in range(len(text))
        if retrieval_text.startswith(name, start)
    } == names

    mentions = _ReviewIndex.build(
        ENTRIES, zh_hant_surfaces=ZH_HANT
    ).collect_mentions(text, apply_v2_gates=True, include_hant=True)
    assert {mention.start: mention.source for mention in mentions} == names


def test_a_folded_character_never_folds_again():
    """组 -> 块 beside 組 -> 组 was a difference in wording, not in script."""
    fold = load_name_boundary_table().fold

    assert not set(map(ord, fold.values())) & set(fold)
    # So were 很夯 beside 很火 and 聯絡 beside 联系.
    assert ord("夯") not in fold and fold[ord("絡")] == "络"
