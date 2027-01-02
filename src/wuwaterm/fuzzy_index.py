"""Snapshot-local dictionary lookup with pinyin shortcuts and weighted Indel scores."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
import heapq
import math
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from rapidfuzz import process
from rapidfuzz.distance import Indel

from .constants import CATEGORY_ORDER
from .models import LookupCandidate, TermEntry
from .normalize import has_cjk, normalize_ascii, normalize_text

FUZZY_FLOOR = 45.0
_EXTRACT_BATCH = 1024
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

_Postings = dict[str, int | list[int]]


def _add(groups: _Postings, key: str, idx: int) -> None:
    # Most normalized surfaces occur once. Allocate a list only on collision.
    prev = groups.setdefault(key, idx)
    if isinstance(prev, list):
        prev.append(idx)
    elif prev != idx:
        groups[key] = [prev, idx]


def _indices(groups: _Postings, key: str) -> Sequence[int]:
    value = groups.get(key, ())
    return (value,) if isinstance(value, int) else value


def _length_bounds(m: int, cutoff: float) -> tuple[int, int]:
    # Indel similarity is at most 2 * min(m, n) / (m + n). Round outward
    # so floating point error cannot discard a tie at the inclusive floor.
    ratio = (2 - cutoff) / cutoff
    return math.floor(m / ratio), math.ceil(m * ratio)


@dataclass(frozen=True, slots=True, eq=False)
class FuzzyIndex:
    _entries: tuple[TermEntry, ...]
    _zh: _Postings
    _en: _Postings
    _exact: _Postings
    _abbrev: _Postings
    _py_keys: list[str]
    _zh_keys: list[str]
    _en_keys: list[str]
    _py_by_length: list[str]
    _zh_with_ascii: list[str]
    _en_with_non_ascii: list[str]

    @classmethod
    def build(cls, entries: Sequence[TermEntry]) -> FuzzyIndex:
        rows = tuple(entries)
        zh: _Postings = {}
        en: _Postings = {}
        exact: _Postings = {}
        abbrev: _Postings = {}
        for idx, row in enumerate(rows):
            _add(zh, normalize_text(row.zh), idx)
            _add(en, normalize_text(row.en), idx)
            # Older databases can carry stale pinyin for purely Latin names.
            if row.pinyin and has_cjk(row.zh):
                _add(exact, row.pinyin, idx)
                if row.pinyin_abbrev:
                    _add(abbrev, row.pinyin_abbrev, idx)
        zh_keys = sorted(zh, key=len)
        en_keys = sorted(en, key=len)
        return cls(
            rows, zh, en, exact, abbrev, sorted(exact),
            zh_keys, en_keys, sorted(exact, key=len),
            [s for s in zh_keys if _ASCII.search(s)],
            [s for s in en_keys if not s.isascii()],
        )

    def _rank(self, idx: int, score: float) -> SortKey:
        entry = self._entries[idx]
        return (
            -score, CATEGORY_ORDER.get(entry.category, 999), source_priority(entry),
            len(entry.zh), entry.en, entry.source_id, idx,
        )

    def _prefixes(self, query: str) -> Iterator[tuple[int, float]]:
        for pos in range(bisect_left(self._py_keys, query), len(self._py_keys)):
            spelling = self._py_keys[pos]
            if not spelling.startswith(query):
                break
            if spelling == query:
                continue
            score = max(80.0, 96.0 - (len(spelling) - len(query)) * 0.5)
            for idx in _indices(self._exact, spelling):
                yield idx, score

    def lookup_trusted_pinyin(self, query: str) -> LookupCandidate | None:
        """Avoid fuzzy work for misses and unambiguous pinyin winners."""
        q = normalize_ascii(query)
        if exact := _indices(self._exact, q):
            idx = min(exact, key=lambda i: self._rank(i, 100.0))
            return LookupCandidate(self._entries[idx], 100.0, "pinyin")
        if not allow_pinyin_partial(q):
            return None
        best = min((self._rank(i, s) for i, s in self._prefixes(q)), default=None)
        if best is None:
            return None
        score = -best[0]
        if score <= 86.0 or (score <= 92.0 and q in self._abbrev and allow_pinyin_abbrev(q)):
            # Substrings, initials or fuzzy hits can outrank a long prefix.
            hit = self.search(query, limit=1)[0]
            return hit if hit.reason == "pinyin-prefix" else None
        return LookupCandidate(self._entries[best[-1]], score, "pinyin-prefix")

    def search(self, query: str, *, limit: int = 5) -> list[LookupCandidate]:
        text = normalize_text(query)
        q = normalize_ascii(query)
        if not self._entries or not (text or q):
            return []

        matches: dict[int, tuple[float, str]] = {}

        # The published Web label contract reads the reason literals at these calls.
        def record(idx: int, score: float, reason: str) -> None:
            matches[idx] = (score, reason)

        for idx in _indices(self._exact, q):
            record(idx, 100.0, "pinyin")
        if allow_pinyin_abbrev(q):
            for idx in _indices(self._abbrev, q):
                if idx not in matches:
                    record(idx, 92.0, "pinyin-abbrev")
        partial = allow_pinyin_partial(q)
        if partial:
            for idx, score in self._prefixes(q):
                record(idx, score, "pinyin-prefix")
        # A substring scores 86 and fuzzy scores at most 82. Only distinct
        # pairs strictly above both can fill the result without either scan.
        if len(matches) >= max(1, limit) and len({
            (self._entries[i].zh, self._entries[i].en)
            for i, (score, _) in matches.items() if score > 86.0
        }) >= max(1, limit):
            return self._top(matches, limit)
        if partial:
            start = bisect_right(self._py_by_length, len(q), key=len)
            for spelling in self._py_by_length[start:]:
                if q in spelling:
                    for idx in _indices(self._exact, spelling):
                        if idx not in matches:
                            record(idx, 86.0, "pinyin-substring")

        # Skip only disjoint alphabets. Mixed queries need both complete sets.
        zh = self._zh_with_ascii if text.isascii() else self._zh_keys
        en = self._en_keys if _ASCII.search(text) else self._en_with_non_ascii
        for needle, keys, postings, weight in (
            (text, zh, self._zh, ZH_WEIGHT),
            (q, self._py_by_length, self._exact, PY_WEIGHT),
            (text, en, self._en, EN_WEIGHT),
        ):
            if not needle or not keys:
                continue
            cutoff = math.nextafter(FUZZY_FLOOR / weight, 0.0)
            lo, hi = _length_bounds(len(needle), cutoff)
            start = bisect_left(keys, lo, key=len)
            stop = bisect_right(keys, hi, key=len)
            # Native extract is faster than extract_iter. Bound its internal
            # sort to fixed batches and keep all ties for the final selection.
            for offset in range(start, stop, _EXTRACT_BATCH):
                for surface, similarity, _ in process.extract(
                    needle, keys[offset:min(stop, offset + _EXTRACT_BATCH)], limit=None,
                    scorer=Indel.normalized_similarity, score_cutoff=cutoff,
                ):
                    score = max(FUZZY_FLOOR, similarity * weight)
                    for idx in _indices(postings, surface):
                        prev = matches.get(idx)
                        if prev is None or (prev[1] == "fuzzy" and score > prev[0]):
                            record(idx, score, "fuzzy")
        return self._top(matches, limit)

    def _top(self, matches: dict[int, tuple[float, str]], limit: int) -> list[LookupCandidate]:
        # Rank once after all channels. Truncating earlier can lose the best
        # source among tied rows or return fewer than limit distinct pairs.
        best: dict[tuple[str, str], SortKey] = {}
        for idx, (score, _) in matches.items():
            entry = self._entries[idx]
            key = self._rank(idx, score)
            pair = (entry.zh, entry.en)
            if pair not in best or key < best[pair]:
                best[pair] = key
        return [
            LookupCandidate(self._entries[key[-1]], *matches[key[-1]])
            for key in heapq.nsmallest(max(1, limit), best.values())
        ]
