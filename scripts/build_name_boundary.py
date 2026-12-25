"""Measure ``src/wuwaterm/name_boundary.json`` on the pinned game data.

Part of every game-data upgrade (docs/data-refresh.md): run it on the refreshed
checkout and the candidate ``terms.db`` built from it. ``scripts/verify_db.py``
fails while the file still records another commit.

The file holds counts turned into character sets, never an official sentence.
For each character the measurement compares how many official names carry it from
their third character on with how many complete names it directly follows in the
official text (and the mirror image on the left). ``word_chars`` are those of
them (切, 加) that official text uses as a word of its own more often than names
carry them. Curated shorthand (深塔) joins the two-character pieces: players
write it beside a name, so counting official text cannot find it.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

from pypinyin import Style, pinyin

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wuwaterm.builder import load_arikatsu_localization_texts, load_json  # noqa: E402
from wuwaterm.cjk_span import MAX_WORD_LEN, _load_words_text  # noqa: E402
from wuwaterm.data_source import DataSourceError, inspect_data_source  # noqa: E402
from wuwaterm.lookup import TermService  # noqa: E402
from wuwaterm.name_boundary import (  # noqa: E402
    NAME_CATEGORIES,
    TABLE_RESOURCE,
    TERM_CATEGORIES,
    boundary_words,
    is_cjk_text,
    surface_categories,
)
from wuwaterm.term_matching import TermSpanMatcher  # noqa: E402

# Frozen on 3.8 names and checked on held-out ones and on player text; see the
# pull requests that touched them before moving any.
THRESHOLD = 2.0
STRONG_THRESHOLD = 5.0
MIN_PIECE_NEIGHBOURS = 5
MIN_NAME_CHAR_COUNT = 6
MIN_FOLD_SHARE = 0.6
MIN_TRADITIONAL_RATIO = 5
MAX_LOWERCASE_SHARE = 0.05

_RUN_RE = re.compile(r"[\u3400-\u9fff]+")
_LATIN_RE = re.compile(r"[A-Za-z]+")


def official_texts(data_dir: Path) -> dict[str, dict[str, str]]:
    """Cleaned official text by language and key, masked rows read from their table."""
    main = load_json(data_dir / "Textmaps" / "zh-Hans" / "multi_text" / "MultiText.json")
    keys = {str(row["Id"]) for row in main if isinstance(row, dict) and "Id" in row}
    del main
    return {
        lang: load_arikatsu_localization_texts(data_dir, lang, keys)
        for lang in ("zh-Hans", "en", "zh-Hant")
    }


def read_alike(first: str, second: str) -> bool:
    """Whether two characters share a pronunciation, tones aside."""
    a, b = (pinyin(c, style=Style.NORMAL, heteronym=True)[0] for c in (first, second))
    return not set(a).isdisjoint(b)


def learn_fold(hant: Mapping[str, str], hans: Mapping[str, str]) -> dict[str, str]:
    """Traditional -> simplified characters read off equally long parallel lines.

    The two texts also differ in wording, which pairs 组 with 块 and 透 with 通, so
    a pair alone proves nothing: only a character that is mostly written in
    traditional text folds.
    """
    pairs: dict[str, Counter[str]] = defaultdict(Counter)
    in_hant = Counter(char for line in hant.values() for char in line)
    in_hans = Counter(char for line in hans.values() for char in line)
    for key, traditional in hant.items():
        simplified = hans.get(key)
        if simplified is None or len(simplified) != len(traditional):
            continue
        for a, b in zip(traditional, simplified, strict=True):
            if is_cjk_text(a) and is_cjk_text(b):
                pairs[a][b] += 1
    fold = {}
    for char, seen in pairs.items():
        # A pair read differently is another word (很夯 for 很火, 聯絡 for 联系),
        # not a spelling, so it says nothing about how the character folds.
        counts = Counter({other: n for other, n in seen.items() if read_alike(char, other)})
        if not counts:
            continue
        best, count = counts.most_common(1)[0]
        if (
            best != char
            and count >= MIN_FOLD_SHARE * sum(counts.values())
            and in_hant[char] > MIN_TRADITIONAL_RATIO * in_hans[char]
        ):
            fold[char] = best
    return fold


def split_words(run: str, words: set[str]) -> list[str]:
    """Fewest pieces, then fewest single characters."""
    best: list[tuple[int, int, int]] = [(0, 0, 0)]
    for end in range(1, len(run) + 1):
        pieces, singles, _ = best[end - 1]
        choice = (pieces + 1, singles + 1, end - 1)
        for size in range(2, min(MAX_WORD_LEN, end) + 1):
            if run[end - size : end] in words:
                pieces, singles, _ = best[end - size]
                if (pieces + 1, singles) < choice[:2]:
                    choice = (pieces + 1, singles, end - size)
        best.append(choice)
    out = []
    end = len(run)
    while end:
        start = best[end][2]
        out.append(run[start:end])
        end = start
    return out[::-1]


def standalone_use(
    lines: Iterable[str], words: set[str], names: set[str]
) -> tuple[dict[str, int], dict[str, int], dict[str, float]]:
    """How often single characters stand between plain words instead of in a name.

    Two-character pieces (拉起, 托我) that start after, or end before, a plain word,
    and characters (切, 加) with a plain word or nothing on both sides, each by how
    many different neighbours it was seen with.
    """
    after: dict[str, set[str]] = defaultdict(set)
    before: dict[str, set[str]] = defaultdict(set)
    alone: dict[str, tuple[set[str], set[str]]] = defaultdict(lambda: (set(), set()))

    def plain(word: str) -> bool:
        return not word or (len(word) > 1 and word not in names)

    for line in lines:
        for run in _RUN_RE.findall(line):
            pieces = split_words(run, words)
            for index, piece in enumerate(pieces):
                if len(piece) != 1:
                    continue
                previous = pieces[index - 1] if index else ""
                following = pieces[index + 1] if index + 1 < len(pieces) else ""
                if following and plain(previous):
                    after[piece + following[0]].add(previous)
                if previous and plain(following):
                    before[previous[-1] + piece].add(following)
                if (previous or following) and plain(previous) and plain(following):
                    alone[piece][0].add(previous)
                    alone[piece][1].add(following)
    return (
        {piece: len(found) for piece, found in after.items()},
        {piece: len(found) for piece, found in before.items()},
        # The geometric mean: 罗 stands before one word only, the 伊人 of 罗伊人.
        {char: math.sqrt(len(one) * len(other)) for char, (one, other) in alone.items()},
    )


def carries_english(line: str, english: str) -> bool:
    english = english.strip("\"'“”‘’«»「」 ")
    return bool(english) and re.search(
        r"(?<![A-Za-z])" + re.escape(english) + r"(?:s|es|'s|’s)?(?![A-Za-z])", line, re.I
    ) is not None


def player_shorthand() -> set[str]:
    """Curated two-character names for things that are not people.

    A character's nickname stays out: it would vouch for the very fragment under
    question.
    """
    curated = load_json(ROOT / "src" / "wuwaterm" / "curated_aliases.json")["entries"]
    return {
        entry["alias_surface"]
        for entry in curated
        if len(entry["alias_surface"]) == 2
        and is_cjk_text(entry["alias_surface"])
        and not entry["entity_id"].startswith("resonator:")
    }


def measure(
    db_path: Path, texts: Mapping[str, Mapping[str, str]]
) -> dict[str, Any]:
    with closing(TermService(db_path)) as service:
        snapshot = service.snapshot()
        entries, hant = snapshot.entries, snapshot.zh_hant_surfaces
        bundle = snapshot.lockable_snapshot()
    # Measured on every hit, so the matcher here must not withdraw any itself.
    matcher = TermSpanMatcher.build(
        bundle.eligible_lockable,
        nfkc_spellings=bundle.nfkc_spellings,
        uninflected=bundle.uninflected_sources,
        official_equivalent_sources=bundle.hant_official_sources,
    )
    hans, english = texts["zh-Hans"], texts["en"]
    fold_chars = learn_fold(texts["zh-Hant"], hans)
    fold = str.maketrans(fold_chars)
    lexicon = set(_load_words_text().split())
    categories = surface_categories(entries, hant)
    words = lexicon | boundary_words(categories, fold)

    lower: Counter[str] = Counter()
    total: Counter[str] = Counter()
    for line in set(english.values()):
        for word in _LATIN_RE.findall(line):
            total[word.lower()] += 1
            lower[word.lower()] += word[0].islower()

    def proper(value: str) -> bool:
        found = [word.lower() for word in _LATIN_RE.findall(value)]
        return bool(found) and all(
            lower[word] <= MAX_LOWERCASE_SHARE * max(1, total[word]) for word in found
        )

    english_of: dict[str, set[str]] = defaultdict(set)
    forms: dict[str, set[str]] = defaultdict(set)
    hant_by_id = {term_id: surface for term_id, surface, _normalized in hant}
    for entry in entries:
        for surface in {entry.zh, hant_by_id.get(entry.id, entry.zh)}:
            english_of[surface].add(entry.en)
            if entry.category in NAME_CATEGORIES and is_cjk_text(surface):
                forms[entry.zh].add(surface)
    names = {surface for found in forms.values() for surface in found}
    proper_names = {n for n in names if any(map(proper, english_of[n]))}

    # A character inside a name, from its third character on (mirrored on the left).
    inside_right: dict[str, set[str]] = defaultdict(set)
    inside_left: dict[str, set[str]] = defaultdict(set)
    for owner, found in forms.items():
        for surface in found & proper_names:
            folded = surface.translate(fold)
            for index, char in enumerate(folded):
                if index >= 2:
                    inside_right[char].add(owner)
                if index <= len(folded) - 3:
                    inside_left[char].add(owner)

    # The same character right after (before) a complete name, no word starting there.
    follows: dict[str, set[str]] = defaultdict(set)
    precedes: dict[str, set[str]] = defaultdict(set)
    complete: set[str] = set()
    for source, target in {(z, english[k]) for k, z in hans.items() if k in english}:
        text = unicodedata.normalize("NFKC", source)
        for span in matcher.select_spans(
            text, text, 0, nfkc_spellings=bundle.nfkc_spellings
        ):
            name = text[span.start : span.end]
            if (
                name not in proper_names
                or categories[name] & TERM_CATEGORIES
                or not any(carries_english(target, value) for value in english_of[name])
            ):
                continue
            owner = span.official[0]
            complete.add(owner)
            after = text[span.end : span.end + MAX_WORD_LEN]
            before = text[max(0, span.start - MAX_WORD_LEN) : span.start]
            if after and is_cjk_text(after[0]) and not any(
                after[:n] in words for n in range(2, len(after) + 1)
            ):
                follows[after[:2]].add(owner)
            if before and is_cjk_text(before[-1]) and not any(
                before[-n:] in words for n in range(2, len(before) + 1)
            ):
                precedes[before[-2:]].add(owner)

    segment_words = lexicon | {n for n in english_of if len(n) >= 2}
    right_pieces, left_pieces, alone = standalone_use(
        set(hans.values()), segment_words, names
    )
    # A name counts once for each side a character can continue it on.
    in_names = Counter(
        {char: len(owners) for char, owners in inside_right.items()}
    ) + Counter({char: len(owners) for char, owners in inside_left.items()})

    def by_char(
        found: Mapping[str, set[str]], pieces: Mapping[str, int], index: int
    ) -> dict[str, set[str]]:
        out: dict[str, set[str]] = defaultdict(set)
        for pair, owners in found.items():
            if len(pair) < 2 or pieces.get(pair, 0) < MIN_PIECE_NEIGHBOURS:
                out[pair[index]] |= owners
        return out

    after_names = by_char(follows, right_pieces, 0)
    before_names = by_char(precedes, left_pieces, -1)

    def pick(
        inside: Mapping[str, set[str]], beside: Mapping[str, set[str]], threshold: float
    ) -> list[str]:
        size = len({owner for owners in inside.values() for owner in owners})
        return sorted(
            char
            for char, owners in inside.items()
            if math.log((len(owners) + 0.5) / (size + 1))
            - math.log((len(beside.get(char, ())) + 0.5) / (len(complete) + 1))
            > threshold
        )

    right = pick(inside_right, after_names, THRESHOLD)
    left = pick(inside_left, before_names, THRESHOLD)
    shorthand = player_shorthand()

    def set_apart(found: Mapping[str, int]) -> set[str]:
        return shorthand | {
            piece for piece, count in found.items() if count >= MIN_PIECE_NEIGHBOURS
        }

    return {
        "right": "".join(right),
        "left": "".join(left),
        "right_strong": "".join(pick(inside_right, after_names, STRONG_THRESHOLD)),
        "right_pieces": sorted(
            piece
            for piece in set_apart(right_pieces)
            if piece[0] in right and piece not in words
        ),
        "left_pieces": sorted(
            piece
            for piece in set_apart(left_pieces)
            if piece[1] in left and piece not in words
        ),
        "word_chars": "".join(
            char
            for char in sorted({*right, *left})
            if in_names[char] < alone.get(char, 0) + 1
        ),
        "name_chars": "".join(
            sorted(c for c, count in in_names.items() if count >= MIN_NAME_CHAR_COUNT)
        ),
        "fold": fold_chars,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("db", type=Path, help="terms.db built from the checkout")
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data" / "wutheringdata")
    parser.add_argument(
        "--output", type=Path, default=ROOT / "src" / "wuwaterm" / TABLE_RESOURCE
    )
    args = parser.parse_args()
    with closing(TermService(args.db)) as service:
        commit = service.metadata().get("source_commit")
    if not commit:
        parser.error(f"{args.db} records no source_commit")
    # The recorded commit is what verify_db.py trusts, so the text must be its text.
    try:
        inspect_data_source(args.data_dir, source_commit=commit)
    except DataSourceError as exc:
        parser.error(f"{args.data_dir} is not the data {args.db} was built from: {exc}")
    table = {"source_commit": commit, **measure(args.db, official_texts(args.data_dir))}
    args.output.write_text(
        json.dumps(table, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    print(
        f"{args.output}: source {commit}, {len(table['right'])} right and "
        f"{len(table['left'])} left characters, {args.output.stat().st_size} bytes"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
