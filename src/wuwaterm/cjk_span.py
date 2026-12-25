"""Veto a multi-character CJK term when ordinary words cross both edges.

The lexicon is a derived slice of the jieba dictionary, not a copy of the
whole file and not part of the terms database.

Upstream: https://github.com/fxsjy/jieba
Commit: 67fa2e36e72f69d9134b8a1037b83fbb070b9775
File: jieba/dict.txt
This module does not import jieba. The upstream license notice follows:

The MIT License (MIT)

Copyright (c) 2013 Sun Junyi

Permission is hereby granted, free of charge, to any person obtaining a copy of
this software and associated documentation files (the "Software"), to deal in
the Software without restriction, including without limitation the rights to
use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of
the Software, and to permit persons to whom the Software is furnished to do so,
subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS
FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR
COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER
IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN
CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

Filter, applied to that commit's dict.txt: keep a word only when every
character is in U+3400–U+9FFF, its length is 2 through 8, and its frequency
is at least 24. The slice has 66315 words. MATCHER_REVISION is the SHA-256
of the canonical filter, commit, and sorted word list.

A term is removed only when one listed word crosses its start and one crosses
its end. Touching just one side is not enough, and the term's own exact span
is not a veto.

wuwaterm-cjk-matcher-v2 keeps the v1 slice and also gates review-v2 target
occurrences; review-v2 source mentions already did.

wuwaterm-cjk-matcher-v3 adds target-side compound qualification for actual
single-character resonator candidates. The pinned jieba slice and existing
crosses_cjk_word_boundary policy stay unchanged; source mention and sentence
locking admission retain their prior conservative policy.

wuwaterm-cjk-matcher-v4 adds bounded English plural admission to review-v2: an
en->zh source mention may appear as its orthodox plural, and a zh->en target
may answer with one. The lexicon slice, the CJK boundary policy and every
other MATCHER_REVISION input are unchanged; stored resolution contexts
carrying an older matcher hash become stale by the existing freshness rule.

wuwaterm-cjk-matcher-v5 aligns review-v2 source admission for single-character
resonator names with the reference set the translator is given: a character
counts as a mention unless an ordinary word covers it, instead of also
requiring the narrow sentence lock whitelist. 欢迎椿 and 快找椿 are referenced
in translation and were dropped from review, so a mistranslation there produced
no finding; 香椿, 臭椿, 椿树, 椿芽, 春椿, 椿木 and 椿皮 stay ordinary words on
both sides.

That widening holds only where the character is not an everyday standalone
noun. The 3.7 dictionary ships two single-character resonators, 椿 (Camellya)
and 心 (Hsin), and 心 is also the ordinary word for heart, mind or core. It
keeps the narrow name-context rule on both paths, so 心很重要 and 她的心很痛 are
neither referenced to the model nor reported by review. The everyday-character
set joins the compound supplement in the MATCHER_REVISION payload; the lexicon
slice is unchanged, and stored resolution contexts carrying v4 go stale by the
existing freshness rule.

wuwaterm-cjk-matcher-v6 lets a zh->en target answer with the singular of a
plural dictionary entry (海蚀 -> "Waveworn Phenomenon", 潮汐任务 -> "Main Quest")
in every category except resonator and speaker names, which keep the plural only
so the speaker Mars never answers to the month Mar. number_variants() strips
only a suffix that cannot belong to the stem, so Prizes becomes Prize and Toes
becomes Toe instead of Priz and To. Source admission is unchanged at the
sentence lock rule (one orthodox trailing s/es): review reads exactly the
spellings sentence.py references, and a reversed plural there would invent
mentions the translator never saw (Mar for Mars, Message for Messages). The
lexicon slice, the CJK boundary policy and the everyday-character set are
unchanged; resolution contexts carrying v5 go stale by the existing freshness
rule.

wuwaterm-cjk-matcher-v7 changes no matcher input. review-v2 now judges terms
through paragraph pairing when the source and target sentence counts differ
(a translation that writes the list marker "I." where the source has "一、"
no longer leaves every term unassessed), and a target occurrence inside an
occurrence of a longer form some mention still asserts, or of a longer form
among the mention's own candidates, no longer counts for the shorter one; a
dismissed term, an unresolved ordinary word and another mention's unselected
candidates reserve nothing. The same input gave a different report under v6,
so the basis must change. Stored resolution contexts and saved manuscript-v3
segment results carrying v6 go stale by the existing freshness rule and are
re-reviewed.

wuwaterm-cjk-matcher-v8 changes no matcher input. Every matcher function, the
lexicon slice and the single-character name rules are the v7 ones; what
changed is review-v2's attribution, so the basis label a stored resolution
context carries has to change with it. review-v2 now gives each mapped region
its own claim and allocation step, so a shortage credits no mention instead of
the first one a sweep reaches, and an inflection never answers a competing
official form; a numbering dot ("1.", "IV.") no longer ends a sentence; an
occurrence enclosed by a longer dictionary form is not a standalone hit for
the shorter one; a lowercase spelling of a capitalized official term is an
ordinary word; and a derived name surface asserts no constraint. The same
input gave a different report under v7, so stored resolution contexts and
saved manuscript-v3 segment results carrying v7 go stale by the existing
freshness rule and are re-reviewed.

wuwaterm-cjk-matcher-v9 also requires a plausible right word boundary for a
single-character source name. An unrecognized CJK continuation or a middle-dot
compound (红椿·蕾, 心·蕾, 红·椿) is not evidence of a standalone name. A
following known word, an honorific, a one-character particle, or the existing
name grammar still admits 欢迎椿来到, 椿却没有回应, 椿大人 and 心大人,
whereas 红椿蕊 and 红椿·蕾 do not yield the character inside them. Both
translation reference admission and review-v2 consult the same helper, and the
honorific and particle sets join the MATCHER_REVISION payload so stored v8
resolution contexts go stale and are re-reviewed.

wuwaterm-cjk-matcher-v10 refines single-character CJK mention judgment into an
explicit three-way classifier (``classify_single_character_mention`` returning
``name_mention``, ``ambiguous_mention``, or ``ordinary_word``). Both translation
reference admission and review-v2 keep exact ``name_mention`` gating while
distinguishing settled compounds and middle-dot terms from uncertain everyday or
unknown continuations.

wuwaterm-cjk-matcher-v11 changes no matcher input. Every matcher function, the
lexicon slice and the single-character name sets are the v10 ones. review-v2
gains the opt-in ``ambiguous-mention-v1`` feature: an ``ambiguous_mention``
one-character resonator name whose request-local evidence meets the
``single_char_context`` threshold is reported as a ``not_evaluated`` finding,
and a resolution may now name it. A review that does not ask for the feature
gives the v10 report, but the same request can now give a different report, so
stored resolution contexts and saved manuscript segment results carrying v10
go stale by the existing freshness rule and are re-reviewed.

wuwaterm-cjk-matcher-v12 changes no matcher input. Every matcher function, the
lexicon slice and the single-character name sets are the v11 ones. review-v2
without alignments now also pairs paragraphs when the paragraph counts differ
only because the target moved blank lines over the same non-empty lines (the
pair structural_checks.check_paragraph_structure calls regroupable), so the
same input can give a different report, and stored resolution contexts and
saved manuscript segment results carrying v11 go stale by the existing
freshness rule and are re-reviewed.

wuwaterm-cjk-matcher-v13 changes no matcher input. Every matcher function, the
lexicon slice and the single-character name sets are the v12 ones; what
changed is admission: a curated set of generic speaker labels
(``term_classification._GENERIC_SPEAKER_LABELS``, e.g. ``视界`` = The Eye,
``主角``, ``公告``) whose dictionary records are all speaker rows is no longer
asserted by review-v2, and the system/interface subset of that set is no
longer offered as a translation reference, so the model stops copying labels
such as ``视界 = The Eye (speaker)`` into ordinary prose. A role label stays a
soft reference, and a name that is also an ordinary word (``伤痕`` = Scar,
``白莲`` = Baizhi) stays admitted: it is not a generic label.

wuwaterm-cjk-matcher-v14 changes no input to the CJK matcher itself: the
lexicon slice, the single-character name sets and the boundary functions are
the v12 ones. Dictionary-surface admission moves instead. A surface keeps its
pure NFKC spelling, and a surface that stores ``·`` also adds that same string
written with ``・`` or halfwidth ``･``, once for the raw surface and once for
its NFKC spelling; each spelling is admitted on its own, so an excluded or
differently-owned one adds nothing while the surface keeps the others. Plain
translation, protected HTML translation and review-v2's source side all read
that set. review-v2 also accepts a lowercase leading ``the`` for an official
form beginning with ``The ``.

wuwaterm-cjk-matcher-v15 carries the v13 and v14 admission together; no
release carried either label on its own, so the pair moves the label once.
The v12 matcher functions, lexicon slice and single-character name sets are
unchanged. The same request can give a different prompt and a different
report than v12, so stored v12 resolution contexts and saved manuscript
segment results go stale by the existing freshness rule and are re-reviewed,
and translation cache keys change with the revision.

wuwaterm-cjk-matcher-v16 withdraws a two- or three-character name that only
cuts a longer, unrecorded name (卡洛 = Carlow inside 卡洛娅), see
``name_boundary``. Translation references, no-model locks, the knowledge
cards of a translation and review-v2's source side read the same decision;
/v1/knowledge/query does not. The matcher functions, lexicon slice and
single-character name sets are the v12 ones. The SHA-256 of
``name_boundary.json`` joins the MATCHER_REVISION payload, so a re-measured
table moves the revision like a new lexicon slice does.

wuwaterm-cjk-matcher-v17 stops withdrawing the complete name of a playable
character in player shorthand (切维里奈, 弗洛洛加专武, 夏空拉响). Beside such a
name, a character that official text rather uses as a word of its own decides
nothing, and a name with a character few other names have is never judged. Other
speakers keep the v16 rule. The matcher functions, lexicon slice and
single-character name sets are the v12 ones.

wuwaterm-cjk-matcher-v18 stops English singular/plural inflection on proper-name
categories (``resonator`` and ``speaker``-only entries) on both translation and
review paths, so an unrecorded name equal to ``<name> + s/es`` (``Eris`` vs
``Eri``) never matches an existing character while countable categories keep
their inflection. The matcher functions, lexicon slice and single-character name
sets are unchanged; stored v17 resolution contexts and saved manuscript segment
results go stale by the existing freshness rule.

wuwaterm-cjk-matcher-v19 also judges a one-character name by the Simplified
folding of its context, learned from pairs read alike only; v18 state goes stale.

wuwaterm-cjk-matcher-v20 has review-v2 treat a Chinese word whose English
official sentences write in lower case (``lowercase_english_pairs``) as an
ordinary word; zh->en references spell it that way. The matcher inputs are the
v19 ones.
"""

from __future__ import annotations

import hashlib
import json
import threading
from functools import lru_cache
from typing import Any, Literal

from . import native_kernel

_GATE_LOCK = threading.Lock()

MAX_WORD_LEN = 8
LEXICON_COUNT = 66315
JIEBA_COMMIT = "67fa2e36e72f69d9134b8a1037b83fbb070b9775"
JIEBA_DICT_PATH = "jieba/dict.txt"
LEXICON_FILTER = "U+3400-U+9FFF; length 2-8; frequency >= 24"


# The frequency-filtered slice omits ordinary plant and material names that
# end in the resonator character 椿: 香椿 (toon), 臭椿 (tree of heaven), 椿芽,
# 春椿, 椿木 and 椿皮. This explicit supplement is hashed with the target
# matcher contract; it does not change the pinned lexicon or source/sentence
# locking.
_SINGLE_NAME_COMPOUNDS = frozenset({"香椿", "臭椿", "椿芽", "春椿", "椿木", "椿皮"})

# A single-character dictionary surface that is also an everyday standalone
# noun. 心 (Hsin) names a resonator and is also the ordinary word for heart,
# mind or core, so it keeps the narrow name-context rule that the sentence
# lock has always applied; 心情 is an ordinary compound and 心很重要 is not a
# mention. Hashed with the compound supplement because it decides the same
# admission question.
_EVERYDAY_STANDALONE_CHARS = frozenset({"心"})

# Honorifics a speaker or narrator can put after a one-character name. They are
# grammar, not part of the name: 心大人 addresses the resonator Hsin exactly as
# 椿大人 addresses Camellya, while 心很重要 and 心情 remain ordinary words.
_SINGLE_NAME_HONORIFICS = (
    "大人",
    "小姐",
    "先生",
    "女士",
    "前辈",
    "阁下",
    "老师",
    "队长",
    "长官",
)

# One-character function words that can follow a name inside a clause: 椿却没有
# 回应, 椿等共鸣者, 欢迎椿来到, 椿有极其优秀的. They are particles, adverbs,
# prepositions and light verbs, not evidence that the character is part of a
# longer noun compound; the ordinary compound check above still runs first, so
# 心情, 椿树 and 香椿 stay excluded.
_SINGLE_NAME_PARTICLES = frozenset(
    "的和与在是也会要能都有却只又还已曾将正就才更很不没把被对向给跟同比让说问看等们呢吗吧啊"
)

# Multi-character followers that read as grammar after a one-character name.
_SINGLE_NAME_FOLLOWERS = (
    "的", "和", "与", "在", "是", "也", "会", "要", "能",
    "加入", "离开", "登场", "使用", "说",
)

_NATIVE_GATE: Any = None


def resource_text(name: str) -> str:
    import importlib.resources

    package = __package__ or "wuwaterm"
    return (
        importlib.resources.files(package)
        .joinpath(name)
        .read_text(encoding="utf-8")
    )


def _load_words_text() -> str:
    return resource_text("cjk_words.txt")


@lru_cache(maxsize=1)
def hant_fold_table() -> dict[int, str]:
    """Traditional character -> Simplified, one for one, so offsets never move."""
    return str.maketrans(json.loads(resource_text("name_boundary.json"))["fold"])


def fold_hant(text: str) -> str:
    """Fold Traditional Chinese characters 1-to-1 to Simplified without shifting offsets."""
    return text if text.isascii() else text.translate(hant_fold_table())


def native_lexicon_gate() -> Any:
    """Return the shared Rust FST lexicon gate (built lazily on first use)."""
    global _NATIVE_GATE
    gate = _NATIVE_GATE
    if gate is not None:
        return gate
    with _GATE_LOCK:
        if _NATIVE_GATE is None:
            _NATIVE_GATE = native_kernel.build_lexicon_gate(
                _load_words_text(),
                single_name_compounds=_SINGLE_NAME_COMPOUNDS,
                everyday_standalone=_EVERYDAY_STANDALONE_CHARS,
                honorifics=_SINGLE_NAME_HONORIFICS,
                particles=_SINGLE_NAME_PARTICLES,
                name_followers=_SINGLE_NAME_FOLLOWERS,
            )
        return _NATIVE_GATE


def is_ordinary_cjk_word(word: str) -> bool:
    """Return True when ``word`` belongs to the pinned ordinary CJK word lexicon."""
    if not word:
        return False
    return bool(native_lexicon_gate().contains_word(word))


def has_single_char_name_honorific(text: str, end: int) -> bool:
    """Return True when ``text`` immediately follows ``end`` with a name honorific."""
    tail = fold_hant(text[end : end + MAX_WORD_LEN])
    return 0 <= end < len(text) and tail.startswith(_SINGLE_NAME_HONORIFICS)


def single_character_name_context_ok(text: str, start: int, end: int) -> bool:
    """Whether a one-character span sits in a bounded Chinese name context.

    Only newly eligible one-character surfaces use this conservative rule.
    Unlisted contexts (for example 欢迎椿) may remain unlocked; multi-character
    names retain the existing matching policy.

    A middle dot on either side closes the question before any other rule: it
    is not a CJK character, so without this check the ordinary punctuation
    branch would count it as a boundary and admit 红·椿, 心·蕾 or the 椿 of
    「椿·蕾」 as a standalone name.
    """
    if start < 0 or end < 0:
        return False
    return bool(native_lexicon_gate().single_character_name_context_ok(text, start, end))


def single_character_compound_at(text: str, start: int, end: int) -> bool:
    """Whether an ordinary word covers this single-character target form.

    Called only for one-character resonator candidates, never as a global
    ban on one-character official forms. A 2..8-char ordinary word covering
    this span extends at least one edge (香椿, 臭椿, 椿芽 and 春椿 end with the
    character; 椿树, 椿木 and 椿皮 begin with it). It is not a general Chinese
    word segmenter or a sentence-meaning check.
    """
    if not (0 <= start < end <= len(text) and end - start == 1):
        return False
    return bool(native_lexicon_gate().single_character_compound_at(text, start, end))


def span_inside_known_word(text: str, start: int, end: int) -> bool:
    """Whether a longer ordinary lexicon word covers text[start:end].

    Returns True only when a listed word spans [start, end) and extends past
    at least one edge (e.g. 变奏 inside 变奏曲). The span's own exact text is
    not a veto.
    """
    if not (0 <= start < end <= len(text)):
        return False
    return bool(native_lexicon_gate().span_inside_known_word(text, start, end))


SINGLE_CHAR_NAME_MENTION: Literal["name_mention"] = "name_mention"
SINGLE_CHAR_AMBIGUOUS_MENTION: Literal["ambiguous_mention"] = "ambiguous_mention"
SINGLE_CHAR_ORDINARY_WORD: Literal["ordinary_word"] = "ordinary_word"
SingleCharMentionKind = Literal["name_mention", "ambiguous_mention", "ordinary_word"]


def classify_single_character_mention(
    text: str, start: int, end: int
) -> SingleCharMentionKind:
    """Classify a one-character CJK span as name, ambiguous, or ordinary word.

    Returns ``ordinary_word`` when the span is invalid, joined by a middle dot
    compound marker (``·``), or covered by a known 2..8-character compound.
    Returns ``name_mention`` when the character appears in an admitted name
    context or has a clear right word/particle/honorific boundary. Otherwise
    returns ``ambiguous_mention`` (for everyday standalone characters outside
    explicit name grammar, or unrecognized CJK continuations).
    """
    if (
        start < 0
        or end - start != 1
        or end > len(text)
        or not ("\u3400" <= text[start] <= "\u9fff")
    ):
        return SINGLE_CHAR_ORDINARY_WORD
    # The lexicon and grammar sets are Simplified, so the folded spelling is read
    # too and the lower code wins (ordinary 0, name 1, ambiguous 2).
    lo = max(0, start - MAX_WORD_LEN)
    window = text[lo : end + MAX_WORD_LEN]
    gate = native_lexicon_gate()
    kind = min(
        int(gate.classify_single_character_mention(spelling, start - lo, end - lo))
        for spelling in {window, fold_hant(window)}
    )
    return (
        SINGLE_CHAR_NAME_MENTION
        if kind == 1
        else SINGLE_CHAR_AMBIGUOUS_MENTION
        if kind == 2
        else SINGLE_CHAR_ORDINARY_WORD
    )


def crosses_cjk_word_boundary(text: str, start: int, end: int) -> bool:
    """Return whether ordinary words cross both edges of text[start:end]."""
    if start < 0 or end > len(text) or end - start < 2:
        return False
    return bool(native_lexicon_gate().crosses_cjk_word_boundary(text, start, end))


def compute_matcher_revision() -> str:
    """SHA-256 of every matcher input; ``MATCHER_REVISION`` records its value.

    A literal is kept so that importing this module reads none of those inputs.
    ``scripts/bump_game_data.py`` writes it when the game data moves.
    """
    payload = json.dumps(
        [
            "wuwaterm-cjk-matcher-v20",
            JIEBA_COMMIT,
            LEXICON_FILTER,
            sorted(_load_words_text().splitlines()),
            sorted(_SINGLE_NAME_COMPOUNDS),
            sorted(_EVERYDAY_STANDALONE_CHARS),
            sorted(_SINGLE_NAME_HONORIFICS),
            sorted(_SINGLE_NAME_PARTICLES),
            hashlib.sha256(resource_text("name_boundary.json").encode()).hexdigest(),
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(payload).hexdigest()


MATCHER_REVISION = "518f9d5599212c7a5e9a380955009bc317ec882ff8cbbc88f9b526e15c00ba4e"
