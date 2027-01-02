"""Snapshot-local dictionary lookup with pinyin shortcuts and weighted Indel scores."""

from __future__ import annotations

from bisect import bisect_left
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

_Posting = int | tuple[int, ...]
_MutablePosting = int | list[int]


def _append_posting(groups: dict[str, _MutablePosting], key: str, idx: int) -> None:
    existing = groups.get(key)
    if existing is None:
        groups[key] = idx
    elif isinstance(existing, int):
        groups[key] = [existing, idx]
    else:
        existing.append(idx)


def _freeze_postings(groups: dict[str, _MutablePosting]) -> dict[str, _Posting]:
    frozen: dict[str, _Posting] = {}
    for key, val in groups.items():
        frozen[key] = val if isinstance(val, int) else tuple(val)
    return frozen


def _length_bounds(m: int, cutoff: float) -> tuple[int, int]:
    """Lossless candidate length range [lo, hi] for Indel.normalized_similarity.

    For lengths m and n, max similarity is 1 - |m - n| / (m + n) = 2*min(m, n)/(m + n).
    Step cutoff down by 1 ULP before solving so Python/C++ float rounding can
    never exclude a boundary length.
    """
    c = math.nextafter(cutoff, 0.0)
    lo = max(1, math.ceil(m * c / (2.0 - c)))
    while lo > 1 and 1.0 - (m - (lo - 1)) / (m + (lo - 1)) >= c:
        lo -= 1
    hi = math.floor(m * (2.0 - c) / c)
    while 1.0 - ((hi + 1) - m) / (m + (hi + 1)) >= c:
        hi += 1
    return lo, hi


@dataclass(frozen=True, slots=True, eq=False)
class _FuzzyChannel:
    """Unique normalized surfaces ordered by length with static-rank postings."""

    surfaces: tuple[str, ...]
    postings: tuple[_Posting, ...]
    # len_offsets[L] is the first index in surfaces with len(s) >= L.
    len_offsets: tuple[int, ...]

    @classmethod
    def build(cls, grouped: dict[str, _MutablePosting] | dict[str, _Posting]) -> _FuzzyChannel:
        if not grouped:
            return cls((), (), (0,))
        surfaces_list = sorted(grouped, key=len)
        surfaces = tuple(surfaces_list)
        postings = tuple(
            val if isinstance(val, (int, tuple)) else tuple(val)
            for val in (grouped[s] for s in surfaces_list)
        )
        max_len = len(surfaces[-1])
        offsets = [0] * (max_len + 2)
        cur_len = 0
        for pos, surface in enumerate(surfaces):
            slen = len(surface)
            while cur_len < slen:
                cur_len += 1
                offsets[cur_len] = pos
        n = len(surfaces)
        for length in range(cur_len + 1, max_len + 2):
            offsets[length] = n
        return cls(surfaces, postings, tuple(offsets))

    def slice_bounds(self, min_len: int, max_len: int) -> tuple[int, int]:
        if not self.surfaces:
            return 0, 0
        max_stored = len(self.len_offsets) - 2
        if min_len > max_stored:
            return 0, 0
        lo = self.len_offsets[min_len]
        hi = self.len_offsets[min(max_len, max_stored) + 1]
        return lo, hi


@dataclass(frozen=True, slots=True, eq=False)
class FuzzyIndex:
    _entries: tuple[TermEntry, ...]
    _static_rank: tuple[int, ...]
    _pair_ids: tuple[int, ...]
    _zh: _FuzzyChannel
    _zh_with_ascii: _FuzzyChannel
    _en: _FuzzyChannel
    _en_with_non_ascii: _FuzzyChannel
    _py: _FuzzyChannel
    _exact: dict[str, _Posting]
    _abbrev: dict[str, _Posting]
    _py_keys: tuple[str, ...]
    _py_key_postings: tuple[_Posting, ...]

    @classmethod
    def build(cls, entries: Sequence[TermEntry]) -> FuzzyIndex:
        rows = tuple(entries)
        n = len(rows)
        if not n:
            empty = _FuzzyChannel.build({})
            return cls((), (), (), empty, empty, empty, empty, empty, {}, {}, (), ())

        rank_order = sorted(
            range(n),
            key=lambda idx: (
                CATEGORY_ORDER.get(rows[idx].category, 999),
                source_priority(rows[idx]),
                len(rows[idx].zh),
                rows[idx].en,
                rows[idx].source_id,
                idx,
            ),
        )
        static_rank = [0] * n
        pair_map: dict[tuple[str, str], int] = {}
        pair_ids = [0] * n

        zh_groups: dict[str, _MutablePosting] = {}
        zh_ascii_groups: dict[str, _MutablePosting] = {}
        en_groups: dict[str, _MutablePosting] = {}
        en_non_ascii_groups: dict[str, _MutablePosting] = {}
        py_groups: dict[str, _MutablePosting] = {}
        abbrev_groups: dict[str, _MutablePosting] = {}

        # Iterating in ascending static_rank order makes every posting list
        # pre-sorted by static_rank without per-surface sorting.
        for rank, idx in enumerate(rank_order):
            static_rank[idx] = rank
            row = rows[idx]
            pair = (row.zh, row.en)
            pid = pair_map.get(pair)
            if pid is None:
                pid = len(pair_map)
                pair_map[pair] = pid
            pair_ids[idx] = pid

            z = normalize_text(row.zh)
            if z:
                _append_posting(zh_groups, z, idx)
                if _ASCII.search(z):
                    _append_posting(zh_ascii_groups, z, idx)

            e = normalize_text(row.en)
            if e:
                _append_posting(en_groups, e, idx)
                if not e.isascii():
                    _append_posting(en_non_ascii_groups, e, idx)

            # Older databases can carry stale pinyin for purely Latin names.
            if has_cjk(row.zh):
                spelling = row.pinyin
                if spelling:
                    _append_posting(py_groups, spelling, idx)
                    if initials := row.pinyin_abbrev:
                        _append_posting(abbrev_groups, initials, idx)

        del pair_map, rank_order
        zh_channel = _FuzzyChannel.build(zh_groups)
        del zh_groups
        zh_ascii_channel = _FuzzyChannel.build(zh_ascii_groups)
        del zh_ascii_groups
        en_channel = _FuzzyChannel.build(en_groups)
        del en_groups
        en_non_ascii_channel = _FuzzyChannel.build(en_non_ascii_groups)
        del en_non_ascii_groups
        exact = _freeze_postings(py_groups)
        del py_groups
        abbrev = _freeze_postings(abbrev_groups)
        del abbrev_groups
        py_channel = _FuzzyChannel.build(exact)
        py_keys = tuple(sorted(exact))
        py_key_postings = tuple(exact[k] for k in py_keys)

        return cls(
            rows,
            tuple(static_rank),
            tuple(pair_ids),
            zh_channel,
            zh_ascii_channel,
            en_channel,
            en_non_ascii_channel,
            py_channel,
            exact,
            abbrev,
            py_keys,
            py_key_postings,
        )

    def lookup_trusted_pinyin(self, query: str) -> LookupCandidate | None:
        """Fast zero-fuzzy lookup for exact pinyin or valid pinyin-prefix hits.

        Matches ``search(query, limit=5)[0]`` whenever that top hit would be a
        trusted ``pinyin`` or ``pinyin-prefix`` match, and returns ``None``
        without running fuzzy edit distance for ordinary unmatched words.
        """
        if not self._entries:
            return None
        ascii_query = normalize_ascii(query)
        if not ascii_query:
            return None

        exact_posting = self._exact.get(ascii_query)
        if exact_posting is not None:
            idx = exact_posting if isinstance(exact_posting, int) else exact_posting[0]
            return LookupCandidate(self._entries[idx], 100.0, "pinyin")

        if not allow_pinyin_partial(ascii_query):
            return None

        py_keys = self._py_keys
        pos = bisect_left(py_keys, ascii_query)
        n_keys = len(py_keys)
        q_len = len(ascii_query)
        best_score = -1.0
        best_rank = 0
        best_idx = -1
        static_rank = self._static_rank
        py_key_postings = self._py_key_postings

        while pos < n_keys:
            spelling = py_keys[pos]
            if not spelling.startswith(ascii_query):
                break
            score = max(80.0, 96.0 - (len(spelling) - q_len) * 0.5)
            posting = py_key_postings[pos]
            first_idx = posting if isinstance(posting, int) else posting[0]
            rank = static_rank[first_idx]
            if score > best_score or (score == best_score and rank < best_rank):
                best_score = score
                best_rank = rank
                best_idx = first_idx
            pos += 1

        if best_idx < 0:
            return None
        if best_score > 92.0:
            return LookupCandidate(self._entries[best_idx], best_score, "pinyin-prefix")
        if best_score > 86.0:
            if allow_pinyin_abbrev(ascii_query):
                abbrev_posting = self._abbrev.get(ascii_query)
                if abbrev_posting is not None:
                    indices = (
                        (abbrev_posting,)
                        if isinstance(abbrev_posting, int)
                        else abbrev_posting
                    )
                    entries = self._entries
                    for idx in indices:
                        # A pinyin-prefix hit on the same row overrides pinyin-abbrev.
                        if entries[idx].pinyin.startswith(ascii_query):
                            continue
                        if 92.0 > best_score or static_rank[idx] < best_rank:
                            return None
                        break
            return LookupCandidate(self._entries[best_idx], best_score, "pinyin-prefix")

        # Very long prefix tail (score 80..86): confirm substring/fuzzy does not beat it.
        hits = self.search(query, limit=1)
        if hits and hits[0].reason in ("pinyin", "pinyin-prefix"):
            return hits[0]
        return None

    def search(self, query: str, *, limit: int = 5) -> list[LookupCandidate]:
        text = normalize_text(query)
        ascii_query = normalize_ascii(query)
        if not self._entries or not (text or ascii_query):
            return []

        cap = max(1, limit)
        static_rank = self._static_rank
        pair_ids = self._pair_ids
        matches: dict[int, tuple[float, str]] = {}
        # pair_id -> (-score, static_rank, idx)
        best: dict[int, tuple[float, int, int]] = {}
        kth_score = 0.0

        def refresh_kth() -> None:
            nonlocal kth_score
            if len(best) >= cap:
                kth_score = -heapq.nsmallest(cap, best.values())[-1][0]

        # The published Web label contract reads the reason literals at these calls.
        def record(idx: int, score: float, reason: str) -> None:
            matches[idx] = (score, reason)
            pid = pair_ids[idx]
            key = (-score, static_rank[idx], idx)
            prev_best = best.get(pid)
            if prev_best is None or key < prev_best:
                best[pid] = key

        # 1. Exact pinyin (100.0)
        if ascii_query:
            exact_posting = self._exact.get(ascii_query)
            if exact_posting is not None:
                if isinstance(exact_posting, int):
                    record(exact_posting, 100.0, "pinyin")
                else:
                    for idx in exact_posting:
                        record(idx, 100.0, "pinyin")
                refresh_kth()
                if kth_score >= 100.0:
                    return [
                        LookupCandidate(self._entries[key[2]], *matches[key[2]])
                        for key in heapq.nsmallest(cap, best.values())
                    ]

        partial_allowed = allow_pinyin_partial(ascii_query)

        # 2. Pinyin prefix (80.0..95.5) via sorted keys + bisect_left.
        # Runs before pinyin-abbrev so a row matching both keeps pinyin-prefix.
        if partial_allowed:
            py_keys = self._py_keys
            py_key_postings = self._py_key_postings
            n_keys = len(py_keys)
            q_len = len(ascii_query)
            pos = bisect_left(py_keys, ascii_query)
            if pos < n_keys and py_keys[pos] == ascii_query:
                pos += 1
            while pos < n_keys:
                spelling = py_keys[pos]
                if not spelling.startswith(ascii_query):
                    break
                score = max(80.0, 96.0 - (len(spelling) - q_len) * 0.5)
                posting = py_key_postings[pos]
                if isinstance(posting, int):
                    record(posting, score, "pinyin-prefix")
                else:
                    for idx in posting:
                        record(idx, score, "pinyin-prefix")
                pos += 1
            refresh_kth()

        # 3. Pinyin initials (92.0); skips rows already matched by exact or prefix.
        if kth_score <= 92.0 and allow_pinyin_abbrev(ascii_query):
            abbrev_posting = self._abbrev.get(ascii_query)
            if abbrev_posting is not None:
                if isinstance(abbrev_posting, int):
                    if abbrev_posting not in matches:
                        record(abbrev_posting, 92.0, "pinyin-abbrev")
                else:
                    for idx in abbrev_posting:
                        if idx not in matches:
                            record(idx, 92.0, "pinyin-abbrev")
                refresh_kth()

        # 4. Pinyin substring (86.0); only needs spellings strictly longer than query.
        if kth_score <= 86.0 and partial_allowed:
            py_channel = self._py
            q_len = len(ascii_query)
            max_stored = len(py_channel.len_offsets) - 2
            if q_len + 1 <= max_stored:
                start_off = py_channel.len_offsets[q_len + 1]
                py_surfaces = py_channel.surfaces
                py_postings = py_channel.postings
                for pos in range(start_off, len(py_surfaces)):
                    spelling = py_surfaces[pos]
                    if ascii_query in spelling and not spelling.startswith(ascii_query):
                        posting = py_postings[pos]
                        if isinstance(posting, int):
                            if posting not in matches:
                                record(posting, 86.0, "pinyin-substring")
                        else:
                            for idx in posting:
                                if idx not in matches:
                                    record(idx, 86.0, "pinyin-substring")
                refresh_kth()

        # 5. Fuzzy channels: two-phase lossless banding (core length band around
        # len(needle) first across all active channels to raise kth_score fast,
        # then only the surviving outer length wings).
        # Skip only disjoint alphabets. Punctuation and non-CJK Unicode can
        # also match, and a mixed query needs both complete sets of surfaces.
        def scan_slice(
            needle: str, channel: _FuzzyChannel, weight: float, min_len: int, max_len: int, cutoff: float
        ) -> None:
            lo, hi = channel.slice_bounds(min_len, max_len)
            if lo >= hi:
                return
            hits = process.extract(
                needle,
                channel.surfaces[lo:hi],
                scorer=Indel.normalized_similarity,
                score_cutoff=cutoff,
                limit=None,
            )
            if not hits:
                return
            postings = channel.postings
            changed = False
            for _, similarity, rel_idx in hits:
                score = max(FUZZY_FLOOR, similarity * weight)
                if kth_score > score:
                    break
                posting = postings[lo + rel_idx]
                if isinstance(posting, int):
                    prev = matches.get(posting)
                    if prev is None or (prev[1] == "fuzzy" and score > prev[0]):
                        record(posting, score, "fuzzy")
                        changed = True
                else:
                    for idx in posting:
                        prev = matches.get(idx)
                        if prev is None or (prev[1] == "fuzzy" and score > prev[0]):
                            record(idx, score, "fuzzy")
                            changed = True
                if changed and len(best) >= cap:
                    refresh_kth()
                    changed = False
            if changed:
                refresh_kth()

        zh = self._zh_with_ascii if text.isascii() else self._zh
        en = self._en if _ASCII.search(text) else self._en_with_non_ascii
        channels = (
            (ascii_query, self._py, PY_WEIGHT),
            (text, zh, ZH_WEIGHT),
            (text, en, EN_WEIGHT),
        )
        # Phase A: narrow core band [m - delta, m + delta] per channel.
        wings: list[tuple[str, _FuzzyChannel, float, int, int]] = []
        for needle, channel, weight in channels:
            if not needle or not channel.surfaces or kth_score > weight:
                continue
            min_score = max(FUZZY_FLOOR, kth_score)
            # Indel computes 1 - distance / length. Allow one rounding step at
            # the inclusive floor (e.g. nine matches in 28 English characters).
            cutoff = math.nextafter(min_score / weight, 0.0)
            m = len(needle)
            full_lo, full_hi = _length_bounds(m, cutoff)
            delta = 1 if m <= 5 else 2
            core_lo = max(full_lo, m - delta)
            core_hi = min(full_hi, m + delta)
            scan_slice(needle, channel, weight, core_lo, core_hi, cutoff)
            if full_lo < core_lo or full_hi > core_hi:
                wings.append((needle, channel, weight, core_lo, core_hi))

        # Phase B: outer wings, re-pruned with the tightened kth_score.
        for needle, channel, weight, core_lo, core_hi in wings:
            if kth_score > weight:
                continue
            min_score = max(FUZZY_FLOOR, kth_score)
            cutoff = math.nextafter(min_score / weight, 0.0)
            w_lo, w_hi = _length_bounds(len(needle), cutoff)
            if w_lo < core_lo:
                scan_slice(needle, channel, weight, w_lo, core_lo - 1, cutoff)
            if kth_score <= weight and w_hi > core_hi:
                min_score = max(FUZZY_FLOOR, kth_score)
                cutoff = math.nextafter(min_score / weight, 0.0)
                _, w_hi = _length_bounds(len(needle), cutoff)
                if w_hi > core_hi:
                    scan_slice(needle, channel, weight, core_hi + 1, w_hi, cutoff)

        return [
            LookupCandidate(self._entries[key[2]], *matches[key[2]])
            for key in heapq.nsmallest(cap, best.values())
        ]
