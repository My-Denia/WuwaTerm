"""Snapshot-local dictionary lookup with pinyin shortcuts and weighted Indel scores."""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
import heapq
import math
import re

from rapidfuzz import process
from rapidfuzz.distance import Indel

from .constants import CATEGORY_ORDER
from .models import LookupCandidate, TermEntry
from .normalize import CJK_RE, normalize_ascii, normalize_text

FUZZY_FLOOR, ZH_WEIGHT, EN_WEIGHT, PY_WEIGHT = 45.0, 80.0, 70.0, 82.0
# Vowel-free 3+ letter queries cannot be English words (`gmz` -> 共鸣者).
MIN_PINYIN_PARTIAL_LEN, MIN_PINYIN_ABBREV_LEN, MIN_VOWEL_FREE_ABBREV_LEN = 5, 6, 3

# Standard toneless Hanyu Pinyin syllables gating prefix/substring matching.
_PINYIN_SYLLABLES: frozenset[str] = frozenset((
    "a ai an ang ao ba bai ban bang bao bei ben beng bi bian biang biao bie bin bing bo bong bu ca cai can cang cao ce cei cen ceng cha chai chan chang chao che chen cheng chi chong chou chu chua chuai chuan chuang chui chun chuo ci cong cou cu cuan cui cun cuo "
    "da dai dan dang dao de den deng di dian diao die din ding diu dong dou du duan dui dun duo e ei en eng er fa fan fang fei fen feng fiao fo fou fu ga gai gan gang gao ge gei gen geng gong gou gu gua guai guan guang gui gun guo "
    "ha hai han hang hao he hei hen heng hong hou hu hua huai huan huang hui hun huo ji jia jian jiang jiao jie jin jing jiong jiu ju juan jue jun ka kai kan kang kao ke ken keng kong kou ku kua kuai kuan kuang kui kun kuo "
    "la lai lan lang lao le lei leng li lia lian liang liao lie lin ling liu lo long lou lu luan lun luo lv lve ma mai man mang mao me mei men meng mi mian miao mie min ming miu mo mou mu na nai nan nang nao ne nei nen neng ni nian niang niao nie nin ning niu nong nou nu nuan nun nuo nv nve o ou "
    "pa pai pan pang pao pei pen peng pi pian piao pie pin ping po pou pu qi qia qian qiang qiao qie qin qing qiong qiu qu quan que qun ran rang rao re ren reng ri rong rou ru rua ruan rui run ruo sa sai san sang sao se sen seng sha shai shan shang shao she shen sheng shi shou shu shua shuai shuan shuang shui shun shuo si song sou su suan sui sun suo "
    "ta tai tan tang tao te teng ti tian tiao tie ting tong tou tu tuan tui tun tuo wa wai wan wang wei wen weng wo wong wu xi xia xian xiang xiao xie xin xing xiong xiu xu xuan xue xun ya yan yang yao ye yi yin ying yo yong you yu yuan yue yun za zai zan zang zao ze zei zen zeng zha zhai zhan zhang zhao zhe zhen zheng zhi zhong zhou zhu zhua zhuai zhuan zhuang zhui zhun zhuo zi zong zou zu zuan zui zun zuo"
).split())
_MAX_SYLLABLE_LEN = 6
_LATIN_VOWELS: frozenset[str] = frozenset("aeiouy")
# Two-letter vowel-free queries admit only pinyin initial clusters (`sh`/`zh`/`ch`).
_PINYIN_TWO_LETTER_INITIALS: frozenset[str] = frozenset(
    s[:2] for s in _PINYIN_SYLLABLES if len(s) >= 3 and not _LATIN_VOWELS.intersection(s[:2]) and s[:2] not in _PINYIN_SYLLABLES
)


def is_valid_pinyin_sequence(q_ascii: str) -> bool:
    """Return True when ``q_ascii`` segments cleanly into Hanyu Pinyin syllables."""
    if not q_ascii or not q_ascii.isalpha():
        return False
    n = len(q_ascii)
    dp = [True] + [False] * n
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
    """Admit 6+ letter queries, 3+ letter vowel-free initials, or ``sh``/``zh``/``ch``."""
    return q_ascii.isalpha() and (
        len(q_ascii) >= MIN_PINYIN_ABBREV_LEN
        or (not _LATIN_VOWELS.intersection(q_ascii) and (len(q_ascii) >= MIN_VOWEL_FREE_ABBREV_LEN or q_ascii in _PINYIN_TWO_LETTER_INITIALS))
    )


SortKey = tuple[float, int, int, int, str, str, int]


class _WorstKey:
    __slots__ = ("key", "pair")

    def __init__(self, key: SortKey, pair: tuple[str, str]) -> None:
        self.key = key
        self.pair = pair

    def __lt__(self, other: _WorstKey) -> bool:
        return self.key > other.key


def source_priority(entry: TermEntry) -> int:
    """Return tie-breaking priority bucket for a dictionary entry."""
    if entry.source_id.startswith("OccupationConfig_") and entry.source_id.endswith("_Name"):
        return 0
    return 1 if "RoleInfo" in entry.source_file else (8 if entry.category == "speaker" else 5)


_ASCII = re.compile(r"[\x00-\x7f]")
_Posting = int | list[int]
_Postings = dict[str, _Posting]
_Channel = tuple[tuple[list[str], ...], tuple[list[_Posting], ...]]


def _append(groups: _Postings, key: str, prev: _Posting, idx: int) -> None:
    if isinstance(prev, list):
        prev.append(idx)
    else:
        groups[key] = [prev, idx]


def _length_bounds(m: int, cutoff: float) -> tuple[int, int]:
    return math.floor(m / (r := (2.0 - cutoff) / cutoff)), math.ceil(m * r)


def _bucketize(groups: _Postings, mode: int = 0) -> tuple[_Channel, _Channel]:
    """Group postings by length; mode 1 also keeps ASCII-bearing keys, mode 2 non-ASCII."""
    if not groups:
        return ((), ()), ((), ())
    n = max(map(len, groups)) + 1
    b: list[list[str]] = [[] for _ in range(n)]
    p: list[list[_Posting]] = [[] for _ in range(n)]
    fb: list[list[str]] = [[] for _ in range(n)] if mode else []
    fp: list[list[_Posting]] = [[] for _ in range(n)] if mode else []
    ascii_search = _ASCII.search
    for k, v in groups.items():
        kl = len(k)
        b[kl].append(k)
        p[kl].append(v)
        if mode and ((k.isascii() or ascii_search(k)) if mode == 1 else not k.isascii()):
            fb[kl].append(k)
            fp[kl].append(v)
    while fb and not fb[-1]:
        fb.pop()
        fp.pop()
    return (tuple(b), tuple(p)), (tuple(fb), tuple(fp))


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
        groups: tuple[_Postings, _Postings, _Postings, _Postings] = ({}, {}, {}, {})
        zh_g, en_g, exact, abbrev = groups
        zh_set, en_set, ex_set, ab_set = zh_g.setdefault, en_g.setdefault, exact.setdefault, abbrev.setdefault
        norm, cjk_search, append = normalize_text, CJK_RE.search, _append
        for idx, row in enumerate(rows):
            if (z := row.zh_norm or norm(row.zh)) and (prev := zh_set(z, idx)) is not idx:
                append(zh_g, z, prev, idx)
            if (e := row.en_norm or norm(row.en)) and (prev := en_set(e, idx)) is not idx:
                append(en_g, e, prev, idx)
            if (py_s := row.pinyin) and (raw_zh := row.zh) and ("\u4e00" <= raw_zh[0] <= "\u9fff" or (not raw_zh.isascii() and cjk_search(raw_zh) is not None)):
                if (prev := ex_set(py_s, idx)) is not idx:
                    append(exact, py_s, prev, idx)
                if (ab := row.pinyin_abbrev) and (prev := ab_set(ab, idx)) is not idx:
                    append(abbrev, ab, prev, idx)
        zh, zh_ascii = _bucketize(zh_g, 1)
        en, en_non_ascii = _bucketize(en_g, 2)
        py, _ = _bucketize(exact)
        py_keys = sorted(exact)
        joined = "\0".join(py_keys)
        py_nul = tuple(k for k in py_keys if "\0" in k) if joined.count("\0") >= len(py_keys) else ()
        if py_nul:
            joined = "\0".join(k for k in py_keys if "\0" not in k)
        return cls(rows, exact, abbrev, py_keys, f"\0{joined}\0" if joined else "", py_nul, zh, zh_ascii, en, en_non_ascii, py)

    def _rank(self, idx: int, score: float) -> SortKey:
        e = self._entries[idx]
        return (-score, CATEGORY_ORDER.get(e.category, 999), source_priority(e), len(e.zh), e.en, e.source_id, idx)

    def _prefixes(self, query: str) -> Iterator[tuple[int, float]]:
        py_keys, exact, qlen = self._py_keys, self._exact, len(query)
        for pos in range(bisect_left(py_keys, query), len(py_keys)):
            if not (spelling := py_keys[pos]).startswith(query):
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
        if not allow_pinyin_partial(q) or (best := min((self._rank(i, s) for i, s in self._prefixes(q)), default=None)) is None:
            return None
        if (score := -best[0]) <= 86.0 or (score <= 92.0 and q in self._abbrev and allow_pinyin_abbrev(q)):
            return hit if (hit := self.search(query, limit=1)[0]).reason == "pinyin-prefix" else None
        return LookupCandidate(self._entries[best[-1]], score, "pinyin-prefix")

    def search(self, query: str, *, limit: int = 5) -> list[LookupCandidate]:
        text, q, entries = normalize_text(query), normalize_ascii(query), self._entries
        if not entries or not (text or q):
            return []
        cap, cat_get, prio = max(1, limit), CATEGORY_ORDER.get, source_priority
        top_pairs: dict[tuple[str, str], tuple[SortKey, int, float, str]] = {}
        heap: list[_WorstKey] = []
        worst_key: SortKey | None = None
        kth_score = 0.0
        pinyin_matched: set[int] = set()

        def sync_worst() -> None:
            nonlocal worst_key, kth_score
            if len(heap) > 2 * cap:
                heap[:] = [_WorstKey(entry[0], p) for p, entry in top_pairs.items()]
                heapq.heapify(heap)
            else:
                while (live := top_pairs.get(heap[0].pair)) is None or live[0] != heap[0].key:
                    heapq.heappop(heap)
            worst_key = heap[0].key
            kth_score = -worst_key[0]

        # The published Web label contract reads the reason literals at these calls.
        def record(idx: int, score: float, reason: str) -> None:
            nonlocal worst_key, kth_score
            if reason != "fuzzy":
                pinyin_matched.add(idx)
            if score < kth_score:
                return
            e = entries[idx]
            pair = (e.zh, e.en)
            cur = top_pairs.get(pair)
            if cur is not None:
                if score < cur[2]:
                    return
                key: SortKey = (-score, cat_get(e.category, 999), prio(e), len(e.zh), e.en, e.source_id, idx)
                if key < cur[0]:
                    top_pairs[pair] = (key, idx, score, reason)
                    if worst_key is not None:
                        heapq.heappush(heap, _WorstKey(key, pair))
                        sync_worst()
                return
            key = (-score, cat_get(e.category, 999), prio(e), len(e.zh), e.en, e.source_id, idx)
            if worst_key is None:
                top_pairs[pair] = (key, idx, score, reason)
                if len(top_pairs) == cap:
                    heap[:] = [_WorstKey(entry[0], p) for p, entry in top_pairs.items()]
                    heapq.heapify(heap)
                    worst_key = heap[0].key
                    kth_score = -worst_key[0]
            elif key < worst_key:
                del top_pairs[heap[0].pair]
                top_pairs[pair] = (key, idx, score, reason)
                heapq.heapreplace(heap, _WorstKey(key, pair))
                sync_worst()

        def finish() -> list[LookupCandidate]:
            return [LookupCandidate(entries[i], s, r) for _, i, s, r in sorted(top_pairs.values())]

        if (exact_val := self._exact.get(q)) is not None:
            for idx in (exact_val,) if isinstance(exact_val, int) else exact_val:
                record(idx, 100.0, "pinyin")
        if partial := allow_pinyin_partial(q):  # prefixes before initials keep per-row scores non-decreasing
            for idx, score in self._prefixes(q):
                record(idx, score, "pinyin-prefix")
        if allow_pinyin_abbrev(q) and (abbrev_val := self._abbrev.get(q)) is not None:
            for idx in (abbrev_val,) if isinstance(abbrev_val, int) else abbrev_val:
                if idx not in pinyin_matched:
                    record(idx, 92.0, "pinyin-abbrev")
        if kth_score > 86.0:
            return finish()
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
                    if idx not in pinyin_matched:
                        record(idx, 86.0, "pinyin-substring")
            if kth_score > PY_WEIGHT:
                return finish()

        # Best-first branch-and-bound over length buckets across active channels.
        text_ascii = text.isascii()
        tasks: list[tuple[float, str, list[str], list[_Posting], float]] = []
        for needle, (buckets, postings), weight in ((q, self._py, PY_WEIGHT), (text, self._zh_ascii if text_ascii else self._zh, ZH_WEIGHT), (text, self._en if (text_ascii or _ASCII.search(text)) else self._en_non_ascii, EN_WEIGHT)):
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
        extract, extract_iter, scorer = process.extract, process.extract_iter, Indel.normalized_similarity
        has_pinyin, probe_limit = bool(pinyin_matched), cap + 1

        def emit_fuzzy(val: _Posting, score: float) -> None:
            for idx in (val,) if isinstance(val, int) else val:
                if not has_pinyin or idx not in pinyin_matched:
                    record(idx, score, "fuzzy")

        for ub, needle, bucket, posting_list, weight in tasks:
            if ub < kth_score:
                break
            cutoff = math.nextafter(max(FUZZY_FLOOR, kth_score) / weight, 0.0)
            probe = extract(needle, bucket, limit=probe_limit, scorer=scorer, score_cutoff=cutoff)
            for _, similarity, rel_idx in probe:
                if (score := max(FUZZY_FLOOR, similarity * weight)) < kth_score:
                    break
                emit_fuzzy(posting_list[rel_idx], score)
            if len(probe) == probe_limit < len(bucket) and max(FUZZY_FLOOR, probe[-1][1] * weight) >= kth_score:
                tie_cutoff = math.nextafter(max(FUZZY_FLOOR, kth_score) / weight, 0.0)
                for _, similarity, rel_idx in extract_iter(needle, bucket, scorer=scorer, score_cutoff=tie_cutoff):
                    if (score := max(FUZZY_FLOOR, similarity * weight)) >= kth_score:
                        emit_fuzzy(posting_list[rel_idx], score)
        return finish()
