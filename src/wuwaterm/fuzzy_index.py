"""Snapshot-local dictionary lookup with pinyin shortcuts and weighted Indel scores."""

from __future__ import annotations

import heapq
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass

from rapidfuzz import process
from rapidfuzz.distance import Indel

from .constants import CATEGORY_ORDER
from .models import LookupCandidate, TermEntry
from .normalize import has_cjk, normalize_ascii, normalize_text

FUZZY_FLOOR = 45.0
ZH_WEIGHT = 80.0
EN_WEIGHT = 70.0
PY_WEIGHT = 82.0
MIN_PINYIN_PARTIAL_LEN = 5
MIN_PINYIN_ABBREV_LEN = 6
# A vowel-free query of this length cannot be an ordinary English word, so it
# is an initials query for this product (`gmz` -> 共鸣者).
MIN_VOWEL_FREE_ABBREV_LEN = 3

# Standard Hanyu Pinyin syllables (toneless ASCII, excluding standalone
# consonantal interjections such as m/n/ng/hm) used to gate prefix and
# substring pinyin matches so plain English words cannot hijack lookups.
_PINYIN_SYLLABLES: frozenset[str] = frozenset(
    {
        "a", "ai", "an", "ang", "ao",
        "ba", "bai", "ban", "bang", "bao", "bei", "ben", "beng", "bi", "bian", "biang", "biao", "bie", "bin", "bing", "bo", "bong", "bu",
        "ca", "cai", "can", "cang", "cao", "ce", "cei", "cen", "ceng", "cha", "chai", "chan", "chang", "chao", "che", "chen", "cheng", "chi", "chong", "chou", "chu", "chua", "chuai", "chuan", "chuang", "chui", "chun", "chuo", "ci", "cong", "cou", "cu", "cuan", "cui", "cun", "cuo",
        "da", "dai", "dan", "dang", "dao", "de", "den", "deng", "di", "dian", "diao", "die", "din", "ding", "diu", "dong", "dou", "du", "duan", "dui", "dun", "duo",
        "e", "ei", "en", "eng", "er",
        "fa", "fan", "fang", "fei", "fen", "feng", "fiao", "fo", "fou", "fu",
        "ga", "gai", "gan", "gang", "gao", "ge", "gei", "gen", "geng", "gong", "gou", "gu", "gua", "guai", "guan", "guang", "gui", "gun", "guo",
        "ha", "hai", "han", "hang", "hao", "he", "hei", "hen", "heng", "hong", "hou", "hu", "hua", "huai", "huan", "huang", "hui", "hun", "huo",
        "ji", "jia", "jian", "jiang", "jiao", "jie", "jin", "jing", "jiong", "jiu", "ju", "juan", "jue", "jun",
        "ka", "kai", "kan", "kang", "kao", "ke", "ken", "keng", "kong", "kou", "ku", "kua", "kuai", "kuan", "kuang", "kui", "kun", "kuo",
        "la", "lai", "lan", "lang", "lao", "le", "lei", "leng", "li", "lia", "lian", "liang", "liao", "lie", "lin", "ling", "liu", "lo", "long", "lou", "lu", "luan", "lun", "luo", "lv", "lve",
        "ma", "mai", "man", "mang", "mao", "me", "mei", "men", "meng", "mi", "mian", "miao", "mie", "min", "ming", "miu", "mo", "mou", "mu",
        "na", "nai", "nan", "nang", "nao", "ne", "nei", "nen", "neng", "ni", "nian", "niang", "niao", "nie", "nin", "ning", "niu", "nong", "nou", "nu", "nuan", "nun", "nuo", "nv", "nve",
        "o", "ou",
        "pa", "pai", "pan", "pang", "pao", "pei", "pen", "peng", "pi", "pian", "piao", "pie", "pin", "ping", "po", "pou", "pu",
        "qi", "qia", "qian", "qiang", "qiao", "qie", "qin", "qing", "qiong", "qiu", "qu", "quan", "que", "qun",
        "ran", "rang", "rao", "re", "ren", "reng", "ri", "rong", "rou", "ru", "rua", "ruan", "rui", "run", "ruo",
        "sa", "sai", "san", "sang", "sao", "se", "sen", "seng", "sha", "shai", "shan", "shang", "shao", "she", "shen", "sheng", "shi", "shou", "shu", "shua", "shuai", "shuan", "shuang", "shui", "shun", "shuo", "si", "song", "sou", "su", "suan", "sui", "sun", "suo",
        "ta", "tai", "tan", "tang", "tao", "te", "teng", "ti", "tian", "tiao", "tie", "ting", "tong", "tou", "tu", "tuan", "tui", "tun", "tuo",
        "wa", "wai", "wan", "wang", "wei", "wen", "weng", "wo", "wong", "wu",
        "xi", "xia", "xian", "xiang", "xiao", "xie", "xin", "xing", "xiong", "xiu", "xu", "xuan", "xue", "xun",
        "ya", "yan", "yang", "yao", "ye", "yi", "yin", "ying", "yo", "yong", "you", "yu", "yuan", "yue", "yun",
        "za", "zai", "zan", "zang", "zao", "ze", "zei", "zen", "zeng", "zha", "zhai", "zhan", "zhang", "zhao", "zhe", "zhen", "zheng", "zhi", "zhong", "zhou", "zhu", "zhua", "zhuai", "zhuan", "zhuang", "zhui", "zhun", "zhuo", "zi", "zong", "zou", "zu", "zuan", "zui", "zun", "zuo",
    }
)
_MAX_SYLLABLE_LEN = 6

_LATIN_VOWELS: frozenset[str] = frozenset("aeiouy")

# Vowel-free two-letter queries are a different case from three letters and up:
# every consonant pair is an ordinary English abbreviation or unit (`hp`, `cd`,
# `st`, `lb`), and the 3.8 dictionary carries an initials row for nearly all of
# them. Only the pairs that begin a longer Hanyu Pinyin syllable -- the initial
# clusters `sh`, `zh`, `ch` -- are admitted. `lv`/`nv` fail the test because they
# are whole syllables (and `v` is not an initials letter); deriving the set here
# keeps it from drifting from `_PINYIN_SYLLABLES`.
_PINYIN_TWO_LETTER_INITIALS: frozenset[str] = frozenset(
    syllable[:2]
    for syllable in _PINYIN_SYLLABLES
    if len(syllable) >= 3
    and not _LATIN_VOWELS.intersection(syllable[:2])
    and syllable[:2] not in _PINYIN_SYLLABLES
)


def is_valid_pinyin_sequence(q_ascii: str) -> bool:
    """Return True when ``q_ascii`` segments cleanly into Hanyu Pinyin syllables."""
    if not q_ascii or not q_ascii.isalpha():
        return False
    n = len(q_ascii)
    dp = [False] * (n + 1)
    dp[0] = True
    for i in range(n):
        if not dp[i]:
            continue
        limit = min(n, i + _MAX_SYLLABLE_LEN)
        for j in range(i + 1, limit + 1):
            if q_ascii[i:j] in _PINYIN_SYLLABLES:
                dp[j] = True
    return dp[n]


def allow_pinyin_partial(q_ascii: str) -> bool:
    """Whether ``q_ascii`` is eligible for pinyin-prefix / pinyin-substring matching."""
    return len(q_ascii) >= MIN_PINYIN_PARTIAL_LEN and is_valid_pinyin_sequence(q_ascii)


def allow_pinyin_abbrev(q_ascii: str) -> bool:
    """Whether ``q_ascii`` may match a term's pinyin initials.

    Two shapes qualify. A 6+ letter query is long enough that an accidental
    initials collision is implausible, and a vowel-free query of 3+ letters is
    not an English word, so it can only be the initials style this product
    supports (``gmz`` -> 共鸣者). Vowel-free two-letter queries reach the
    dictionary only when they are themselves a pinyin initial cluster (``sh``,
    ``zh``, ``ch``): any other consonant pair is a common English abbreviation or
    unit (``hp``, ``cd``, ``st``) that the dictionary would otherwise answer with
    an unrelated Chinese term.
    """
    if not q_ascii.isalpha():
        return False
    if len(q_ascii) >= MIN_PINYIN_ABBREV_LEN:
        return True
    if _LATIN_VOWELS.intersection(q_ascii):
        return False
    return (
        len(q_ascii) >= MIN_VOWEL_FREE_ABBREV_LEN
        or q_ascii in _PINYIN_TWO_LETTER_INITIALS
    )


SortKey = tuple[float, int, int, int, str, str, int]


def source_priority(entry: TermEntry) -> int:
    """Return tie-breaking priority bucket for a dictionary entry."""
    if entry.source_id.startswith("OccupationConfig_") and entry.source_id.endswith(
        "_Name"
    ):
        return 0
    if "RoleInfo" in entry.source_file:
        return 1
    if entry.category == "speaker":
        return 8
    return 5


_ASCII = re.compile(r"[\x00-\x7f]")


@dataclass(frozen=True, slots=True, eq=False)
class FuzzyIndex:
    _entries: tuple[TermEntry, ...]
    _zh: tuple[str, ...]
    _en: tuple[str, ...]
    _py: tuple[str, ...]
    _zh_with_ascii: dict[int, str]
    _en_with_non_ascii: dict[int, str]
    _exact: dict[str, list[int]]
    _abbrev: dict[str, list[int]]

    @classmethod
    def build(cls, entries: Sequence[TermEntry]) -> FuzzyIndex:
        rows = tuple(entries)
        zh = tuple(normalize_text(row.zh) for row in rows)
        en = tuple(normalize_text(row.en) for row in rows)
        # Older databases can carry stale pinyin for purely Latin names.
        py = tuple(row.pinyin if has_cjk(row.zh) else "" for row in rows)
        exact: dict[str, list[int]] = {}
        abbrev: dict[str, list[int]] = {}
        for idx, spelling in enumerate(py):
            if spelling:
                exact.setdefault(spelling, []).append(idx)
                if initials := rows[idx].pinyin_abbrev:
                    abbrev.setdefault(initials, []).append(idx)
        return cls(
            rows, zh, en, py,
            {i: text for i, text in enumerate(zh) if _ASCII.search(text)},
            {i: text for i, text in enumerate(en) if not text.isascii()},
            exact, abbrev,
        )

    def search(self, query: str, *, limit: int = 5) -> list[LookupCandidate]:
        text = normalize_text(query)
        ascii_query = normalize_ascii(query)
        if not self._entries or not (text or ascii_query):
            return []

        matches: dict[int, tuple[float, str]] = {}

        # The published Web label contract reads the reason literals at these calls.
        def record(idx: int, score: float, reason: str) -> None:
            matches[idx] = (score, reason)

        if allow_pinyin_abbrev(ascii_query):
            for idx in self._abbrev.get(ascii_query, ()):
                record(idx, 92.0, "pinyin-abbrev")
        if allow_pinyin_partial(ascii_query):
            for spelling, indices in self._exact.items():
                if spelling.startswith(ascii_query):
                    score = max(80.0, 96.0 - (len(spelling) - len(ascii_query)) * 0.5)
                    for idx in indices:
                        record(idx, score, "pinyin-prefix")
                elif ascii_query in spelling:
                    for idx in indices:
                        if idx not in matches:
                            record(idx, 86.0, "pinyin-substring")
        for idx in self._exact.get(ascii_query, ()):
            record(idx, 100.0, "pinyin")

        # Skip only disjoint alphabets. Punctuation and non-CJK Unicode can
        # also match, and a mixed query needs both complete sets of surfaces.
        zh = self._zh_with_ascii if text.isascii() else self._zh
        en = self._en if _ASCII.search(text) else self._en_with_non_ascii
        for needle, choices, weight in (
            (text, zh, ZH_WEIGHT),
            (ascii_query, self._py, PY_WEIGHT),
            (text, en, EN_WEIGHT),
        ):
            if not needle:
                continue
            # Indel computes 1 - distance / length. Allow one rounding step at
            # the inclusive floor (e.g. nine matches in 28 English characters).
            cutoff = math.nextafter(FUZZY_FLOOR / weight, 0.0)
            for _, similarity, idx in process.extract_iter(
                needle, choices, scorer=Indel.normalized_similarity, score_cutoff=cutoff
            ):
                score = max(FUZZY_FLOOR, similarity * weight)
                prev = matches.get(idx)
                if prev is None or (prev[1] == "fuzzy" and score > prev[0]):
                    record(idx, score, "fuzzy")

        # A fixed per-language top K would lose tied or duplicate rows before
        # category, source and snapshot order can decide which pair wins.
        best: dict[tuple[str, str], SortKey] = {}
        for idx, (score, _) in matches.items():
            entry = self._entries[idx]
            key: SortKey = (
                -score, CATEGORY_ORDER.get(entry.category, 999), source_priority(entry),
                len(entry.zh), entry.en, entry.source_id, idx,
            )
            pair = (entry.zh, entry.en)
            if pair not in best or key < best[pair]:
                best[pair] = key
        return [
            LookupCandidate(self._entries[key[-1]], *matches[key[-1]])
            for key in heapq.nsmallest(max(1, limit), best.values())
        ]
