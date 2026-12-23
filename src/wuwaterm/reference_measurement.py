"""Count official renderings once per aligned line and source form."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
import json
import re

from .cancellation import CANCEL_CHECK_BATCH, observe_cancellation
from .english_plural import number_variants
from .native_kernel import TermScanner
from .reference_evidence import (
    CASE_KEY,
    PAIR_KEY,
    Evidence,
    ReferencePolicy,
    source_key,
)

_WORD = re.compile(r"[A-Za-z0-9À-ÿ]+(?:['’\-][A-Za-z0-9À-ÿ]+)*")
_BREAK = re.compile(r"[.!?;:,]")
_INITIAL = re.compile(r"""(?:^|[.!?…:;"“”'‘’\-—\[(*]\s*|\n)$""")
_TAG = re.compile(r"<[^<>]{1,80}>")
_QUOTES = """"'“”‘’「」『』《》"""
_ZH_QUOTES = '"“”「」『』《》'
_CJK = re.compile(r"[\u3400-\u9fff]")
_LATIN = re.compile("[a-zA-Z]")


def census_text(text: str) -> str:
    """Keep comparison operators and long delimited dialogue intact."""
    return _TAG.sub("", text).replace("\\n", " ").strip()


def _target_pattern(en: str) -> re.Pattern[str]:
    core = en.strip(_QUOTES)
    forms = sorted({core, *number_variants(core)}, key=len, reverse=True)
    return re.compile(
        r"(?<![A-Za-z])(?:"
        + "|".join(map(re.escape, forms))
        + r")(?:'s|es|s)?(?![A-Za-z])",
        re.I,
    )


def _matches(
    scanner: TermScanner, keys: list[str], text: str
) -> Iterator[tuple[str, int, int]]:
    # Leftmost, longest at that position. Native emission order is by end.
    end = 0
    for start, stop, index in sorted(
        scanner.find_all(text), key=lambda hit: (hit[0], -hit[1])
    ):
        if start >= end:
            yield keys[index], start, stop
            end = stop


def _inherit(rows: dict[str, dict[str, Evidence]]) -> None:
    # Credit a nested term only when the longer rendering contains its
    # translation too. Visit short keys first so inherited hits never cascade.
    keys = [key for key in rows if len(key) >= 2]
    if not keys:
        return
    scan = TermScanner(keys)
    for parent in sorted(rows, key=len):
        chinese = _CJK.search(parent)
        children = {
            keys[i]
            for a, b, i in scan.find_all(parent)
            if keys[i] != parent
            and (
                chinese
                or (
                    (not a or parent[a - 1] == " ")
                    and (b == len(parent) or parent[b] == " ")
                )
            )
        }
        for child in children:
            credit = 0
            for row in rows[child].values():
                core = row.target.strip(_QUOTES).lower()
                forms = (core, *number_variants(core))
                count = max(
                    (
                        r.written
                        for r in rows[parent].values()
                        if any(v in r.target.strip(_QUOTES).lower() for v in forms)
                    ),
                    default=0,
                )
                row.written += count
                credit = max(credit, count)
            for row in rows[child].values():
                row.occurrences += credit


def measure_reference_evidence(
    pairs: Iterable[tuple[str, str, bool]],
    lines: Iterable[tuple[str, str]],
    check_cancelled: Callable[[], None] | None = None,
) -> list[Evidence]:
    rows: dict[str, dict[str, Evidence]] = defaultdict(dict)
    reverse: dict[str, dict[str, Evidence]] = defaultdict(dict)
    for z, e, term in pairs:
        z, e = z.strip(), e.strip()
        if not _CJK.search(z) or not _LATIN.search(e):
            continue
        rows[z].setdefault(e, Evidence(z, e, term)).term |= term
        reverse[e].setdefault(z, Evidence(source_key(e), z, term)).term |= term
    if not rows:
        return []
    zh_keys = [z for z in rows if len(z) >= 2]
    zh_scan = TermScanner(zh_keys)
    spellings: dict[str, list[str]] = defaultdict(list)
    for e in reverse:
        key = " ".join(_WORD.findall(e)).lower()
        if key:
            spellings[key].append(e)
    # A word starting a longer dictionary phrase reserves that spelling.
    # Do not treat it as a plural fallback for another source.
    starts = {key.split(" ", 1)[0] for key in spellings}
    names = {key: key for key in spellings}
    for suffix in ("es", "s"):
        for key in spellings:
            if key + suffix not in starts:
                names.setdefault(key + suffix, key)
    en_keys = [" " + key + " " for key in names]
    en_scan = TermScanner(en_keys)
    patterns: dict[str, re.Pattern[str]] = {}
    for i, (zh, en) in enumerate(lines):
        if i % CANCEL_CHECK_BATCH == 0:
            observe_cancellation(check_cancelled)
        if not zh or not en:
            continue
        # The census excludes documents and retains their short parallel side.
        zh, en = " ".join(zh.split()), " ".join(en.split())
        if len(zh) < 400:
            for z in {key for key, _, _ in _matches(zh_scan, zh_keys, zh)}:
                if zh.strip(_ZH_QUOTES) == z.strip(_ZH_QUOTES):
                    continue
                for row in rows[z].values():
                    row.occurrences += 1
                    e = row.target
                    if e not in patterns:
                        patterns[e] = _target_pattern(e)
                    found = False
                    for match in patterns[e].finditer(en):
                        found = True
                        if match[0][:1].islower():
                            row.lowercase += 1
                        elif not _INITIAL.search(
                            en[max(0, match.start() - 3) : match.start()]
                        ):
                            row.capitals += 1
                    row.written += found
        if len(en) >= 1200:
            continue
        seen: set[tuple[str, bool]] = set()
        for clause in _BREAK.split(en):
            words = _WORD.findall(clause)
            if not words:
                continue
            text = " " + " ".join(words) + " "
            end = 0
            for a, b, index in sorted(
                en_scan.find_all(text.lower()), key=lambda h: (h[0], -h[1])
            ):
                if a < end:
                    continue
                end = b - 1
                for e in spellings[names[en_keys[index][1:-1]]]:
                    form = e, text.startswith(e, a + 1)
                    if form in seen or en.strip("\"'“”. ").lower() == e.lower():
                        continue
                    seen.add(form)
                    for z, row in reverse[e].items():
                        row.occurrences += 1
                        row.written += z.strip(_ZH_QUOTES).replace(
                            "·", ""
                        ) in zh.replace("·", "")

    # Casing variants share observations. Distinct article forms contribute
    # separately to the folded source and its alternatives.
    totals: dict[str, dict[str, int]] = defaultdict(dict)
    hits: dict[tuple[str, str], dict[str, int]] = defaultdict(dict)
    for e, alternatives in reverse.items():
        k, spelling = source_key(e), e.lower()
        for z, row in alternatives.items():
            totals[k][spelling] = max(totals[k].get(spelling, 0), row.occurrences)
            h = hits[k, z]
            h[spelling] = max(h.get(spelling, 0), row.written)
            rows[k].setdefault(z, Evidence(k, z, row.term)).term |= row.term
    for (k, z), h in hits.items():
        rows[k][z].occurrences = sum(totals[k].values())
        rows[k][z].written = sum(h.values())
    _inherit(rows)
    return [row for targets in rows.values() for row in targets.values()]


def prompt_metadata(policy: ReferencePolicy, *, dictionary: bool) -> dict[str, str]:
    blocked = policy.blocked
    if dictionary:
        blocked = {pair for pair in blocked if pair[0] not in policy.excluded}
    return {
        CASE_KEY: json.dumps(
            sorted(policy.lowercase), ensure_ascii=False, separators=(",", ":")
        ),
        PAIR_KEY: json.dumps(
            sorted(blocked), ensure_ascii=False, separators=(",", ":")
        ),
    }
