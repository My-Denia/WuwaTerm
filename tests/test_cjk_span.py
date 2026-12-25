"""Both-edge CJK veto: lexicon pin, window, and lock/review agreement."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from wuwaterm.application import review_pair
from wuwaterm.cjk_span import (
    JIEBA_COMMIT,
    LEXICON_COUNT,
    LEXICON_FILTER,
    MATCHER_REVISION,
    MAX_WORD_LEN,
    SINGLE_CHAR_AMBIGUOUS_MENTION,
    SINGLE_CHAR_NAME_MENTION,
    SINGLE_CHAR_ORDINARY_WORD,
    _EVERYDAY_STANDALONE_CHARS,
    _SINGLE_NAME_COMPOUNDS,
    _SINGLE_NAME_HONORIFICS,
    _SINGLE_NAME_PARTICLES,
    _load_words_text,
    classify_single_character_mention,
    has_single_char_name_honorific,
    crosses_cjk_word_boundary,
    is_ordinary_cjk_word,
    native_lexicon_gate,
    single_character_compound_at,
    single_character_name_context_ok,
    span_inside_known_word,
)
from wuwaterm.lookup import TermService
from wuwaterm.review import RULE_VERSION_V2
from wuwaterm.sentence import SentenceTranslator

ROOT = Path(__file__).resolve().parents[1]

REQUIRED_WORDS = (
    "随遇而安",
    "可以",
    "平安",
    "可贵",
    "回声",
    "骸骨",
    "装备",
    "加入",
    "队伍",
    "使用",
    "中国",
    "和声",
)

# term, expected veto. None means the span stays: one-sided overlap is unresolved.
CASES = (
    ("随遇而安可以，但别放弃。", "安可", True),
    ("祝你平安可以吗？", "安可", True),
    ("平安可贵。", "安可", True),
    ("回声骸骨", "声骸", True),
    ("一声骸", "声骸", False),
    ("安可加入队伍。", "安可", False),
    ("今汐装备了声骸。", "今汐", False),
    ("今汐装备了声骸。", "声骸", False),
    ("给安可装备声骸。", "安可", False),
    ("给安可装备声骸。", "声骸", False),
    ("使用声骸。", "声骸", False),
    ("今汐的声骸很强。", "今汐", False),
    ("今汐的声骸很强。", "声骸", False),
    ("和安可一起。", "安可", False),
    ("角色提到香椿和声骸。", "声骸", False),
    ("没有声骸。", "声骸", False),
    ("她有声骸。", "声骸", False),
    ("强大声骸。", "声骸", False),
)


def test_lexicon_is_the_pinned_jieba_slice():
    words = _load_words_text().splitlines()
    assert MAX_WORD_LEN == 8
    assert len(words) == LEXICON_COUNT == 66315
    assert JIEBA_COMMIT == "67fa2e36e72f69d9134b8a1037b83fbb070b9775"
    assert LEXICON_FILTER == "U+3400-U+9FFF; length 2-8; frequency >= 24"
    assert is_ordinary_cjk_word("安可") is False
    for word in REQUIRED_WORDS:
        assert is_ordinary_cjk_word(word) is True
    payload = json.dumps(
        [
            "wuwaterm-cjk-matcher-v19",
            JIEBA_COMMIT,
            LEXICON_FILTER,
            sorted(words),
            sorted(_SINGLE_NAME_COMPOUNDS),
            sorted(_EVERYDAY_STANDALONE_CHARS),
            sorted(_SINGLE_NAME_HONORIFICS),
            sorted(_SINGLE_NAME_PARTICLES),
            hashlib.sha256(
                (ROOT / "src" / "wuwaterm" / "name_boundary.json").read_bytes()
            ).hexdigest(),
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
    assert MATCHER_REVISION == hashlib.sha256(payload).hexdigest()


@pytest.mark.parametrize(("text", "term", "veto"), CASES)
def test_both_edges_are_required(text, term, veto):
    start = text.find(term)
    assert start >= 0
    assert crosses_cjk_word_boundary(text, start, start + len(term)) is veto


def test_words_longer_than_the_window_do_not_veto(monkeypatch):
    from wuwaterm import native_kernel

    long_text = "甲乙丙丁戊己庚辛壬癸"
    assert len(long_text) > MAX_WORD_LEN
    monkeypatch.setattr(
        "wuwaterm.cjk_span._NATIVE_GATE",
        native_kernel.build_lexicon_gate(long_text),
    )
    assert crosses_cjk_word_boundary(long_text, 4, 6) is False

    covered = "甲乙丙丁戊己庚辛"
    assert len(covered) == MAX_WORD_LEN
    monkeypatch.setattr(
        "wuwaterm.cjk_span._NATIVE_GATE",
        native_kernel.build_lexicon_gate(covered),
    )
    assert crosses_cjk_word_boundary(covered, 3, 5) is True


def _locked_zh(translator: SentenceTranslator, text: str) -> set[str]:
    return {zh for _placeholder, zh, _en in translator.lock_terms(text).locks}


def _surfaces(service: TermService, text: str, version: str) -> set[str]:
    report = review_pair(service, text, "placeholder", "en", review_version=version)
    return {item.source_span.text for item in report.findings}


def test_locking_and_review_v2_agree_on_the_registered_sentences(sample_db):
    translator = SentenceTranslator(sample_db)
    service = TermService(sample_db)
    expected: dict[str, set[str]] = {}
    for text, term, veto in CASES:
        wanted = expected.setdefault(text, set())
        if not veto:
            wanted.add(term)
    for text, wanted in expected.items():
        locked = _locked_zh(translator, text)
        reviewed = _surfaces(service, text, RULE_VERSION_V2)
        assert locked == reviewed == wanted
    assert _locked_zh(translator, "今天天气不错。") == set()
    assert _surfaces(service, "今天天气不错。", "review-v1") == set()


def test_review_v1_still_reports_the_cross_word_spans(sample_db):
    service = TermService(sample_db)
    for text, term, veto in CASES:
        if not veto:
            continue
        assert term in _surfaces(service, text, "review-v1")


def test_derived_lexicon_retains_full_upstream_mit_notice():
    notice = (ROOT / "src/wuwaterm/cjk_span.py").read_text()
    assert "Copyright (c) 2013 Sun Junyi" in notice
    assert "Permission is hereby granted, free of charge" in notice
    assert "copies or substantial portions of the Software" in notice
    assert 'THE SOFTWARE IS PROVIDED "AS IS"' in notice


@pytest.mark.parametrize(
    ("text", "name", "compound"),
    [("香椿炒蛋。", "椿", True), ("椿树很好看。", "椿", True),
     ("这是一棵臭椿。", "椿", True), ("椿芽很香。", "椿", True),
     ("春椿茶庄开业了。", "椿", True), ("椿木很硬。", "椿", True),
     ("椿皮可以入药。", "椿", True),
     ("与椿组队。", "椿", False), ("椿加入队伍。", "椿", False),
     ("心情不错。", "心", True), ("与心组队。", "心", False)],
)
def test_target_single_character_compound_qualification(text, name, compound):
    start = text.index(name)
    assert single_character_compound_at(text, start, start + 1) is compound
    # The new helper is NOT a change to source/sentence CJK admission.
    assert crosses_cjk_word_boundary(text, start, start + 1) is False


@pytest.mark.parametrize(
    ("text", "name", "mention"),
    [
        # A one-character resonator name counts unless an ordinary word
        # covers it, which is what review-v2 source admission now asks too.
        ("欢迎椿来到黑海岸。", "椿", True),
        ("快找椿商量对策。", "椿", True),
        ("给椿。", "椿", True),
        ("香椿拌豆腐。", "椿", False),
        ("院子里的臭椿长高了。", "椿", False),
        ("老椿树发芽了。", "椿", False),
        ("春椿茶庄开业了。", "椿", False),
        ("椿芽很香。", "椿", False),
        ("椿木很硬。", "椿", False),
        ("椿皮可以入药。", "椿", False),
        # 心 is a resonator (Hsin) and the ordinary word for heart, so it
        # keeps the narrow name context: 心很重要 is not a name mention.
        ("心很重要。", "心", False),
        ("她的心很痛。", "心", False),
        ("和心一起。", "心", False),
        ("心里想着今汐。", "心", False),
        ("心，你回来了。", "心", True),
        ("心加入队伍。", "心", True),
        ("和心加入队伍。", "心", True),
        ("心", "心", True),
        # matcher v9: an honorific is grammar after a name, not a compound.
        ("心大人来了。", "心", True),
        ("椿大人，请。", "椿", True),
        ("椿前辈登场。", "椿", True),
        ("椿队长说话。", "椿", True),
        # A one-character function word after the name keeps the mention.
        ("椿却没有回应。", "椿", True),
        ("椿等共鸣者。", "椿", True),
        ("欢迎椿来到。", "椿", True),
        ("椿有极其优秀的。", "椿", True),
        ("香椿有香味。", "椿", False),
        ("心有不甘。", "心", False),
        # An unknown CJK continuation or a middle dot is a longer compound:
        # the character inside it is not a standalone mention.
        ("红椿蕊很强。", "椿", False),
        ("红椿·蕾很强。", "椿", False),
        ("椿的红椿蕊很强。", "椿", True),
        # Punctuation, markup and whitespace are boundaries.
        ("椿，我们走。", "椿", True),
        ("<b>椿</b>登场。", "椿", True),
    ],
)
def test_single_character_name_mention_qualification(text, name, mention):
    start = text.index(name)
    kind = classify_single_character_mention(text, start, start + 1)
    assert (kind == SINGLE_CHAR_NAME_MENTION) is mention


@pytest.mark.parametrize(
    "text",
    ("心·蕾", "释放「椿·蕾」", "红·椿", "红·椿绽放"),
)
def test_middle_dot_closes_both_boundaries(text):
    # The middle dot is not a CJK character, so the punctuation branch would
    # otherwise call it a boundary. Both helpers refuse it on either side,
    # which is what keeps one half of an invented compound out of the name set.
    character = "心" if "心" in text else "椿"
    start = text.index(character)
    assert (
        classify_single_character_mention(text, start, start + 1)
        == SINGLE_CHAR_ORDINARY_WORD
    )
    assert single_character_name_context_ok(text, start, start + 1) is False


def test_honorific_and_boundary_rule_share_one_admission():
    # The translator and review ask the same helper, so what one admits the
    # other reports. 心大人 is a name in both, while 心很重要 and 心情 are the
    # ordinary word in both.
    assert single_character_name_context_ok("心大人来了。", 0, 1) is True
    assert has_single_char_name_honorific("歡迎心閣下。", 3) is True
    assert single_character_name_context_ok("心很重要。", 0, 1) is False
    assert (
        classify_single_character_mention("心情不错。", 0, 1)
        == SINGLE_CHAR_ORDINARY_WORD
    )
    assert (
        classify_single_character_mention("心大人来了。", 0, 1)
        == SINGLE_CHAR_NAME_MENTION
    )


def test_span_inside_known_word_guards_longer_ordinary_words():
    assert span_inside_known_word("音乐家使用变奏曲并入场。", 5, 7) is True
    assert span_inside_known_word("切换角色触发变奏入场。", 6, 8) is False


@pytest.mark.parametrize(
    ("text", "target", "expected"),
    [
        ("欢迎椿来到。", "椿", SINGLE_CHAR_NAME_MENTION),
        ("椿大人，请。", "椿", SINGLE_CHAR_NAME_MENTION),
        ("心大人来了。", "心", SINGLE_CHAR_NAME_MENTION),
        ("心，你回来了。", "心", SINGLE_CHAR_NAME_MENTION),
        ("椿", "椿", SINGLE_CHAR_NAME_MENTION),
        ("心很重要。", "心", SINGLE_CHAR_AMBIGUOUS_MENTION),
        ("她的心很痛。", "心", SINGLE_CHAR_AMBIGUOUS_MENTION),
        ("红椿蕊很强。", "椿", SINGLE_CHAR_AMBIGUOUS_MENTION),
        ("心里想着今汐。", "心", SINGLE_CHAR_ORDINARY_WORD),
        ("香椿拌豆腐。", "椿", SINGLE_CHAR_ORDINARY_WORD),
        ("心情不错。", "心", SINGLE_CHAR_ORDINARY_WORD),
        ("红椿·蕾很强。", "椿", SINGLE_CHAR_ORDINARY_WORD),
        ("心·蕾", "心", SINGLE_CHAR_ORDINARY_WORD),
        # Traditional prose is judged like its Simplified writing, and the
        # written spelling still counts (著名 is a word, 着名 is not).
        ("專家進行交流。", "家", SINGLE_CHAR_ORDINARY_WORD),
        ("歡迎椿來到。", "椿", SINGLE_CHAR_NAME_MENTION),
        ("這是椿著名作品。", "椿", SINGLE_CHAR_NAME_MENTION),
        ("椿後退了一步。", "椿", SINGLE_CHAR_NAME_MENTION),
        ("秋後不可大意。", "秋", SINGLE_CHAR_ORDINARY_WORD),
    ],
)
def test_classify_single_character_mention_three_way(text, target, expected):
    start = text.index(target)
    end = start + 1
    assert classify_single_character_mention(text, start, end) == expected


def test_ambiguous_and_ordinary_single_char_stay_out_of_review_v2(sample_db):
    service = TermService(sample_db)
    for text in ("心很重要。", "红椿蕊很强。", "香椿拌豆腐。"):
        report = review_pair(
            service, text, "Ordinary translation.", "en", review_version=RULE_VERSION_V2
        )
        assert report.findings == ()


def test_external_lexicon_file_and_matcher_revision_consistency():
    lexicon_path = ROOT / "src" / "wuwaterm" / "cjk_words.txt"
    lines = lexicon_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == LEXICON_COUNT == 66315
    assert all(line and line == line.strip() for line in lines)
    assert lines == sorted(lines)
    assert native_lexicon_gate().word_count() == LEXICON_COUNT


def test_lexicon_is_loaded_lazily_on_first_use():
    script = """
import wuwaterm.cjk_span as cjk_span

assert cjk_span._NATIVE_GATE is None
assert cjk_span.MATCHER_REVISION == "0d430b11626eaa558e0ad76ddbc6edb404a60d5a13792af2fa3173036f0b897d"
assert cjk_span._NATIVE_GATE is None
assert cjk_span.crosses_cjk_word_boundary("随遇而安可以，但别放弃。", 3, 5) is True
assert cjk_span._NATIVE_GATE is not None
assert cjk_span._NATIVE_GATE.word_count() == cjk_span.LEXICON_COUNT
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{ROOT / 'src'}{os.pathsep}{env.get('PYTHONPATH', '')}"
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_concurrent_first_load_initializes_gate_once(monkeypatch):
    import wuwaterm.cjk_span as cjk_span

    real_load = cjk_span._load_words_text
    load_calls = 0
    monkeypatch.setattr(cjk_span, "_NATIVE_GATE", None)

    def slow_load() -> str:
        nonlocal load_calls
        load_calls += 1
        time.sleep(0.02)
        return real_load()

    monkeypatch.setattr(cjk_span, "_load_words_text", slow_load)

    barrier = threading.Barrier(2)
    results: list[tuple[bool, object]] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=5)
            matched = span_inside_known_word("音乐家使用变奏曲并入场。", 5, 7)
            results.append((matched, cjk_span.native_lexicon_gate()))
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()

    assert not errors
    assert load_calls == 1
    assert len(results) == 2
    assert results[0][0] is True and results[1][0] is True
    assert results[0][1] is results[1][1] is cjk_span._NATIVE_GATE
