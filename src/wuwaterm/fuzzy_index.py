"""Snapshot-local dictionary lookup with pinyin shortcuts and weighted Indel scores."""

from __future__ import annotations

from bisect import bisect_left
import heapq
import math
import re
from collections.abc import Callable, Iterator, Sequence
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
# consonantal interjections) used to gate pinyin-prefix/substring matching.
_PINYIN_SYLLABLES: frozenset[str] = frozenset((
    "a ai an ang ao ba bai ban bang bao bei ben beng bi bian biang biao bie bin bing bo bong bu "
    "ca cai can cang cao ce cei cen ceng cha chai chan chang chao che chen cheng chi chong chou chu chua chuai chuan chuang chui chun chuo ci cong cou cu cuan cui cun cuo "
    "da dai dan dang dao de den deng di dian diao die din ding diu dong dou du duan dui dun duo e ei en eng er "
    "fa fan fang fei fen feng fiao fo fou fu ga gai gan gang gao ge gei gen geng gong gou gu gua guai guan guang gui gun guo "
    "ha hai han hang hao he hei hen heng hong hou hu hua huai huan huang hui hun huo ji jia jian jiang jiao jie jin jing jiong jiu ju juan jue jun "
    "ka kai kan kang kao ke ken keng kong kou ku kua kuai kuan kuang kui kun kuo la lai lan lang lao le lei leng li lia lian liang liao lie lin ling liu lo long lou lu luan lun luo lv lve "
    "ma mai man mang mao me mei men meng mi mian miao mie min ming miu mo mou mu na nai nan nang nao ne nei nen neng ni nian niang niao nie nin ning niu nong nou nu nuan nun nuo nv nve o ou "
    "pa pai pan pang pao pei pen peng pi pian piao pie pin ping po pou pu qi qia qian qiang qiao qie qin qing qiong qiu qu quan que qun "
    "ran rang rao re ren reng ri rong rou ru rua ruan rui run ruo sa sai san sang sao se sen seng sha shai shan shang shao she shen sheng shi shou shu shua shuai shuan shuang shui shun shuo si song sou su suan sui sun suo "
    "ta tai tan tang tao te teng ti tian tiao tie ting tong tou tu tuan tui tun tuo wa wai wan wang wei wen weng wo wong wu xi xia xian xiang xiao xie xin xing xiong xiu xu xuan xue xun "
    "ya yan yang yao ye yi yin ying yo yong you yu yuan yue yun za zai zan zang zao ze zei zen zeng zha zhai zhan zhang zhao zhe zhen zheng zhi zhong zhou zhu zhua zhuai zhuan zhuang zhui zhun zhuo zi zong zou zu zuan zui zun zuo"
).split())
_MAX_SYLLABLE_LEN = 6
_LATIN_VOWELS: frozenset[str] = frozenset("aeiouy")

# Two-letter vowel-free queries admit only pinyin initial clusters (`sh`/`zh`/`ch`)
# derived from `_PINYIN_SYLLABLES`, rejecting English abbreviations (`hp`/`cd`/`st`).
_PINYIN_TWO_LETTER_INITIALS: frozenset[str] = frozenset(
    s[:2] for s in _PINYIN_SYLLABLES
    if len(s) >= 3 and not _LATIN_VOWELS.intersection(s[:2]) and s[:2] not in _PINYIN_SYLLABLES
)


def is_valid_pinyin_sequence(q_ascii: str) -> bool:
    """Return True when ``q_ascii`` segments cleanly into Hanyu Pinyin syllables."""
    if not q_ascii or not q_ascii.isalpha():
        return False
    n = len(q_ascii)
    dp = [False] * (n + 1)
    dp[0] = True
    for i in range(n):
        if dp[i]:
            for j in range(i + 1, min(n, i + _MAX_SYLLABLE_LEN) + 1):
                if q_ascii[i:j] in _PINYIN_SYLLABLES:
                    dp[j] = True
    return dp[n]


def allow_pinyin_partial(q_ascii: str) -> bool:
    """Whether ``q_ascii`` is eligible for pinyin-prefix / pinyin-substring matching."""
    return len(q_ascii) >= MIN_PINYIN_PARTIAL_LEN and is_valid_pinyin_sequence(q_ascii)


def allow_pinyin_abbrev(q_ascii: str) -> bool:
    """Whether ``q_ascii`` may match a term's pinyin initials.

    Admits 6+ letter queries, 3+ letter vowel-free initials (``gmz`` -> 共鸣者),
    and the two-letter pinyin initial clusters (``sh``, ``zh``, ``ch``).
    """
    if not q_ascii.isalpha():
        return False
    if len(q_ascii) >= MIN_PINYIN_ABBREV_LEN:
        return True
    if _LATIN_VOWELS.intersection(q_ascii):
        return False
    return len(q_ascii) >= MIN_VOWEL_FREE_ABBREV_LEN or q_ascii in _PINYIN_TWO_LETTER_INITIALS


SortKey = tuple[float, int, int, int, str, str, int]


def source_priority(entry: TermEntry) -> int:
    """Return tie-breaking priority bucket for a dictionary entry."""
    if entry.source_id.startswith("OccupationConfig_") and entry.source_id.endswith("_Name"):
        return 0
    if "RoleInfo" in entry.source_file:
        return 1
    return 8 if entry.category == "speaker" else 5


_ASCII = re.compile(r"[\x00-\x7f]")
_Posting = int | list[int]
_Postings = dict[str, _Posting]
_Channel = tuple[tuple[list[str], ...], tuple[list[_Posting], ...]]


def _add(groups: _Postings, key: str, idx: int) -> None:
    if (prev := groups.setdefault(key, idx)) is not idx:
        if isinstance(prev, list):
            prev.append(idx)
        else:
            groups[key] = [prev, idx]


def _length_bounds(m: int, cutoff: float) -> tuple[int, int]:
    ratio = (2.0 - cutoff) / cutoff
    return math.floor(m / ratio), math.ceil(m * ratio)


def _bucketize(groups: _Postings) -> _Channel:
    if not groups:
        return (), ()
    n = max(map(len, groups)) + 1
    buckets: list[list[str]] = [[] for _ in range(n)]
    postings: list[list[_Posting]] = [[] for _ in range(n)]
    for k, v in groups.items():
        kl = len(k)
        buckets[kl].append(k)
        postings[kl].append(v)
    return tuple(buckets), tuple(postings)


def _filter_channel(ch: _Channel, pred: Callable[[str], object], *, invert: bool = False) -> _Channel:
    pairs = [[(k, v) for k, v in zip(bk, bp) if bool(pred(k)) ^ invert] for bk, bp in zip(ch[0], ch[1])]
    while pairs and not pairs[-1]:
        pairs.pop()
    return tuple([k for k, _ in p] for p in pairs), tuple([v for _, v in p] for p in pairs)


@dataclass(frozen=True, slots=True, eq=False)
class FuzzyIndex:
    _entries: tuple[TermEntry, ...]
    _exact: _Postings
    _abbrev: _Postings
    _py_keys: list[str]
    _py_blob: str
    _py_nul_keys: tuple[str, ...]
    _zh: _Channel
    _zh_ascii: _Channel
    _en: _Channel
    _en_non_ascii: _Channel
    _py: _Channel

    @classmethod
    def build(cls, entries: Sequence[TermEntry]) -> FuzzyIndex:
        rows = tuple(entries)
        zh_g: _Postings = {}
        en_g: _Postings = {}
        exact: _Postings = {}
        abbrev: _Postings = {}
        norm, cjk = normalize_text, has_cjk
        for idx, row in enumerate(rows):
            if z := norm(row.zh):
                _add(zh_g, z, idx)
            if e := norm(row.en):
                _add(en_g, e, idx)
            if (py_s := row.pinyin) and cjk(row.zh):  # skip stale Latin-only pinyin
                _add(exact, py_s, idx)
                if ab := row.pinyin_abbrev:
                    _add(abbrev, ab, idx)
        zh, en = _bucketize(zh_g), _bucketize(en_g)
        del zh_g, en_g
        py_keys = sorted(exact)
        py_nul = tuple(k for k in py_keys if "\0" in k)
        blob_keys = [k for k in py_keys if "\0" not in k] if py_nul else py_keys
        py_blob = ("\0" + "\0".join(blob_keys) + "\0") if blob_keys else ""
        return cls(
            rows, exact, abbrev, py_keys, py_blob, py_nul, zh, _filter_channel(zh, _ASCII.search),
            en, _filter_channel(en, str.isascii, invert=True), _bucketize(exact),
        )

    def _rank(self, idx: int, score: float) -> SortKey:
        e = self._entries[idx]
        return (-score, CATEGORY_ORDER.get(e.category, 999), source_priority(e), len(e.zh), e.en, e.source_id, idx)

    def _prefixes(self, query: str) -> Iterator[tuple[int, float]]:
        py_keys, exact, qlen = self._py_keys, self._exact, len(query)
        for pos in range(bisect_left(py_keys, query), len(py_keys)):
            spelling = py_keys[pos]
            if not spelling.startswith(query):
                break
            if spelling != query:
                score = max(80.0, 96.0 - (len(spelling) - qlen) * 0.5)
                val = exact[spelling]
                for idx in (val,) if isinstance(val, int) else val:
                    yield idx, score

    def lookup_trusted_pinyin(self, query: str) -> LookupCandidate | None:
        """Avoid fuzzy work for misses and unambiguous pinyin winners."""
        q = normalize_ascii(query)
        if (exact := self._exact.get(q)) is not None:
            idx = exact if isinstance(exact, int) else min(exact, key=lambda i: self._rank(i, 100.0))
            return LookupCandidate(self._entries[idx], 100.0, "pinyin")
        if not allow_pinyin_partial(q):
            return None
        if (best := min((self._rank(i, s) for i, s in self._prefixes(q)), default=None)) is None:
            return None
        score = -best[0]
        if score <= 86.0 or (score <= 92.0 and q in self._abbrev and allow_pinyin_abbrev(q)):
            hit = self.search(query, limit=1)[0]
            return hit if hit.reason == "pinyin-prefix" else None
        return LookupCandidate(self._entries[best[-1]], score, "pinyin-prefix")

    def search(self, query: str, *, limit: int = 5) -> list[LookupCandidate]:
        text, q, entries = normalize_text(query), normalize_ascii(query), self._entries
        if not entries or not (text or q):
            return []
        cap, matches = max(1, limit), {}
        # Maintain cap-th distinct (zh, en) score in O(1) on ties / O(log cap) amortized.
        top_scores: dict[tuple[str, str], float] = {}
        top_heap: list[tuple[float, tuple[str, str]]] = []
        kth_score = 0.0
        # The published Web label contract reads the reason literals at these calls.
        def record(idx: int, score: float, reason: str) -> None:
            nonlocal kth_score
            matches[idx] = (score, reason)
            if score <= kth_score:
                return
            pair = (entries[idx].zh, entries[idx].en)
            if score <= top_scores.get(pair, 0.0):
                return
            top_scores[pair] = score
            heapq.heappush(top_heap, (score, pair))
            if len(top_scores) > cap:
                del top_scores[heapq.heappop(top_heap)[1]]
            if len(top_heap) > 2 * cap:
                top_heap[:] = [(s, p) for p, s in top_scores.items()]
                heapq.heapify(top_heap)
            if len(top_scores) == cap:
                while top_heap[0][0] != top_scores.get(top_heap[0][1]):
                    heapq.heappop(top_heap)
                kth_score = top_heap[0][0]
        if (exact_val := self._exact.get(q)) is not None:
            for idx in (exact_val,) if isinstance(exact_val, int) else exact_val:
                record(idx, 100.0, "pinyin")
        partial = allow_pinyin_partial(q)
        if partial:  # prefixes before initials keep per-row scores non-decreasing
            for idx, score in self._prefixes(q):
                record(idx, score, "pinyin-prefix")
        if allow_pinyin_abbrev(q) and (abbrev_val := self._abbrev.get(q)) is not None:
            for idx in (abbrev_val,) if isinstance(abbrev_val, int) else abbrev_val:
                if idx not in matches:
                    record(idx, 92.0, "pinyin-abbrev")
        if kth_score > 86.0:
            return self._top(matches, cap, kth_score)
        if partial:
            blob, exact, qlen = self._py_blob, self._exact, len(q)
            sub_keys = [k for k in self._py_nul_keys if len(k) > qlen and q in k] if self._py_nul_keys else []
            pos = blob.find(q)
            while pos != -1:
                end, start = blob.find("\0", pos + qlen), blob.rfind("\0", 0, pos)
                if pos > start + 1:
                    sub_keys.append(blob[start + 1 : end])
                pos = blob.find(q, end + 1)
            for spelling in sub_keys:
                val = exact[spelling]
                for idx in (val,) if isinstance(val, int) else val:
                    if idx not in matches:
                        record(idx, 86.0, "pinyin-substring")
            if kth_score > PY_WEIGHT:
                return self._top(matches, cap, kth_score)

        # Best-first branch-and-bound over length buckets across active channels.
        zh = self._zh_ascii if text.isascii() else self._zh
        en = self._en if _ASCII.search(text) else self._en_non_ascii
        tasks: list[tuple[float, str, list[str], list[_Posting], float]] = []
        for needle, (buckets, postings), weight in (
            (q, self._py, PY_WEIGHT), (text, zh, ZH_WEIGHT), (text, en, EN_WEIGHT),
        ):
            if not needle or not buckets or kth_score > weight:
                continue
            min_score, m = max(FUZZY_FLOOR, kth_score), len(needle)
            lo, hi = _length_bounds(m, math.nextafter(min_score / weight, 0.0))
            for length in range(max(1, lo), min(len(buckets) - 1, hi) + 1):
                if bucket := buckets[length]:
                    ub = math.nextafter(1.0 - abs(m - length) / (m + length), math.inf) * weight
                    if ub >= min_score:
                        tasks.append((ub, needle, bucket, postings[length], weight))
        tasks.sort(key=lambda t: t[0], reverse=True)
        extract, scorer = process.extract, Indel.normalized_similarity
        for ub, needle, bucket, posting_list, weight in tasks:
            if ub < kth_score:
                break
            cutoff = math.nextafter(max(FUZZY_FLOOR, kth_score) / weight, 0.0)
            for _, similarity, rel_idx in extract(needle, bucket, limit=None, scorer=scorer, score_cutoff=cutoff):
                if (score := max(FUZZY_FLOOR, similarity * weight)) < kth_score:
                    break
                val = posting_list[rel_idx]
                for idx in (val,) if isinstance(val, int) else val:
                    prev = matches.get(idx)
                    if prev is None or (prev[1] == "fuzzy" and score > prev[0]):
                        record(idx, score, "fuzzy")
        return self._top(matches, cap, kth_score)

    def _top(self, matches: dict[int, tuple[float, str]], cap: int, floor: float) -> list[LookupCandidate]:
        entries, cat_get, prio = self._entries, CATEGORY_ORDER.get, source_priority
        heap = [
            (-score, cat_get(e.category, 999), prio(e), len(e.zh), e.en, e.source_id, idx)
            for idx, (score, _) in matches.items() if score >= floor for e in (entries[idx],)
        ]
        heapq.heapify(heap)
        out: list[LookupCandidate] = []
        seen: set[tuple[str, str]] = set()
        while heap and len(out) < cap:
            e = entries[idx := heapq.heappop(heap)[-1]]
            if (pair := (e.zh, e.en)) not in seen:
                seen.add(pair)
                out.append(LookupCandidate(e, *matches[idx]))
        return out
