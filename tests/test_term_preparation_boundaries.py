"""Term preparation keeps matching, model guidance and structure in step."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys

import httpx
from tests._product_test_helpers import translation_source
import pytest

from wuwaterm.protected_text import ProtectedStructure, ProtectedText
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.term_preparation import _ShiftMap, prepare_protected_terms


def test_placeholder_offsets_include_replacements_ending_at_boundary():
    shifts = _ShiftMap([(2, 28), (8, 25), (15, -1)])
    assert [shifts.shifted(index) for index in (0, 1, 2, 7, 8, 15)] == [0, 1, 30, 35, 61, 67]
    assert _ShiftMap([]).shifted(7) == 7


def _fixed_llm_env(monkeypatch) -> None:
    """A fixed endpoint, key, model and placeholder nonce, so prompts are comparable."""
    monkeypatch.setenv("WUWATERM_OPENAI_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("WUWATERM_OPENAI_API_KEY", "fixture")
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "fixture")
    monkeypatch.setattr(secrets, "token_hex", lambda _size: "0123456789abcdef")


def _echo_transport(sink: list[dict]) -> httpx.MockTransport:
    """A transport that records each request body and echoes the user prompt back."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sink.append(body)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": translation_source(body["messages"][-1]["content"])}}]}
        )

    return httpx.MockTransport(handler)


def test_protected_translation_preserves_structure_and_deduplicates_references(
    monkeypatch, sample_db
):
    _fixed_llm_env(monkeypatch)
    calls: list[dict] = []
    translator = SentenceTranslator(sample_db, llm_transport=_echo_transport(calls))

    async def run():
        try:
            source = ProtectedText(
                ("椿的红椿蕊，今汐", "椿和今汐", "声骸", "椿"),
                (
                    ProtectedStructure("<b>"),
                    ProtectedStructure("</b>"),
                    ProtectedStructure("&amp;", "&"),
                ),
            )
            return (await translator.translate_protected_async(source)).render()
        finally:
            await translator.aclose()

    assert asyncio.run(run()) == "椿的红椿蕊，今汐<b>椿和今汐</b>声骸&amp;椿"
    (call,) = calls
    system, user = call["messages"]
    assert system["content"].count("椿 -> Camellya [共鸣者]") == 1
    assert "今汐 -> Jinhsi" in system["content"]
    assert "声骸 -> Echo" in system["content"]
    assert user["content"].count("__WUWA_HTML_") == 3
    assert "__WUWA_TERM_" not in user["content"]


def test_builder_measures_real_term_spans_without_importing_translator(sample_db):
    # Fresh interpreter: an import already made by another test cannot mask a
    # builder -> sentence dependency. Exercise both corpus-measurement paths.
    source = Path(__file__).resolve().parents[1] / "src"
    env = dict(os.environ, PYTHONPATH=str(source), PYTHONDONTWRITEBYTECODE="1")
    code = '''
import json
import sys
from wuwaterm.builder import measure_free_text_exclusions, measure_free_text_zh_exclusions
assert "wuwaterm.sentence" not in sys.modules
english = {"example": "Jinhsi found Echo."}
chinese = {"example": "今汐找到了声骸。"}
for measure in (measure_free_text_exclusions, measure_free_text_zh_exclusions):
    assert json.loads(measure(sys.argv[1], english, chinese))["surfaces"] == []
assert "wuwaterm.sentence" not in sys.modules
'''
    result = subprocess.run(
        [sys.executable, "-c", code, str(sample_db)],
        cwd=source.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_prepare_protected_terms_batches_visible_segments_in_one_call(sample_db: Path) -> None:
    from wuwaterm.term_matching import TermSpanMatcher, select_term_spans

    bundle = SentenceTranslator(sample_db)._lockable_bundle()
    protected = ProtectedText(
        ("Echo ", "Camellya and Echoes ", "use 声骸 ", "in Black Shores"),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>"), ProtectedStructure("&amp;", "&")),
    )
    expected_ctx = "Echo Camellya and Echoes use 声骸 &in Black Shores"
    expected_segs = [("Echo ", 0), ("Camellya and Echoes ", 5), ("use 声骸 ", 25), ("in Black Shores", 33)]
    baseline_matcher = TermSpanMatcher.build(
        bundle.eligible_lockable,
        nfkc_spellings=bundle.nfkc_spellings,
        include_plural=True,
        uninflected=bundle.matcher.uninflected,
    )
    expected_seg_spans = [
        select_term_spans(seg, bundle.eligible_lockable, expected_ctx, off, allow_plural_inflection=True, nfkc_spellings=bundle.nfkc_spellings, uninflected=bundle.matcher.uninflected, matcher=baseline_matcher)
        for seg, off in expected_segs
    ]
    batch_calls: list[tuple[str, list[tuple[str, int]]]] = []
    real_native = bundle.matcher._native

    class _NativeProxy:
        def pattern_count(self) -> int:
            return real_native.pattern_count()

        def state_count(self) -> int:
            return real_native.state_count()

        def select_spans(self, *args, **kwargs):
            raise AssertionError("unexpected per-segment select_spans")

        def select_spans_batch(self, ctx, segs, allow_plural, want_nfkc, nfkc_filter):
            batch_calls.append((ctx, list(segs)))
            return real_native.select_spans_batch(ctx, segs, allow_plural, want_nfkc, nfkc_filter)

    batched_matcher = TermSpanMatcher(
        lockable=bundle.eligible_lockable, nfkc_spellings=bundle.nfkc_spellings,
        include_plural=True, uninflected=bundle.matcher.uninflected, native=_NativeProxy(),
    )
    def _run(matcher: TermSpanMatcher):
        return prepare_protected_terms(
            protected, reference_only=bundle.reference_only_sources, allow_plural_inflection=True,
            placeholder_prefix="__WUWA_TERM_0123456789abcdef_",
            matcher=matcher, nfkc_spellings=bundle.nfkc_spellings,
        )

    assert _run(batched_matcher) == _run(baseline_matcher)
    assert batch_calls == [(expected_ctx, expected_segs)]
    assert batched_matcher.select_spans_batch(expected_ctx, expected_segs, allow_plural_inflection=True, nfkc_spellings=bundle.nfkc_spellings) == expected_seg_spans


def test_matcher_cache_lru_preserves_touched_entry_across_superset_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import wuwaterm.term_matching as tm

    class _StubMatcher:
        def __init__(self, lockable, include_plural: bool) -> None:
            self.lockable = lockable
            self.include_plural = include_plural

        def can_serve(
            self,
            *,
            allow_plural_inflection: bool,
            nfkc_spellings: frozenset[str],
            uninflected: frozenset[str],
        ) -> bool:
            return (not allow_plural_inflection or self.include_plural) and not nfkc_spellings and not uninflected

    built_calls: list[int] = []

    def fake_build(lockable, *, nfkc_spellings, include_plural, uninflected):
        built_calls.append(id(lockable))
        return _StubMatcher(lockable, include_plural)

    monkeypatch.setattr(tm.TermSpanMatcher, "build", staticmethod(fake_build))
    monkeypatch.setattr(tm, "_MATCHER_CACHE", tm.OrderedDict())

    lockables = [((f"Term{i}", (f"词{i}", f"Term{i}")),) for i in range(9)]
    # Fill all 8 slots with plural-capable matchers.
    first_eight = [
        tm._get_or_build_matcher(
            lockables[i],
            allow_plural_inflection=True,
            nfkc_spellings=frozenset(),
            uninflected=frozenset(),
        )
        for i in range(8)
    ]
    assert len(built_calls) == 8

    # Superset-hit entry #0 (non-plural query served by entry #0's plural matcher).
    reused = tm._get_or_build_matcher(
        lockables[0],
        allow_plural_inflection=False,
        nfkc_spellings=frozenset(),
        uninflected=frozenset(),
    )
    assert reused is first_eight[0]
    assert len(built_calls) == 8

    # Insert entry #8 (9th entry): entry #0 must stay cached, entry #1 must be evicted.
    tm._get_or_build_matcher(
        lockables[8],
        allow_plural_inflection=True,
        nfkc_spellings=frozenset(),
        uninflected=frozenset(),
    )
    assert len(built_calls) == 9

    assert (
        tm._get_or_build_matcher(
            lockables[0],
            allow_plural_inflection=True,
            nfkc_spellings=frozenset(),
            uninflected=frozenset(),
        )
        is first_eight[0]
    )
    assert len(built_calls) == 9  # entry #0 stayed in cache

    rebuilt_second = tm._get_or_build_matcher(
        lockables[1],
        allow_plural_inflection=True,
        nfkc_spellings=frozenset(),
        uninflected=frozenset(),
    )
    assert rebuilt_second is not first_eight[1]
    assert len(built_calls) == 10  # entry #1 was evicted as LRU


def test_protected_placeholder_width_is_per_placeholder():
    count = 10_001
    protected = ProtectedText(("",) * (count + 1), (ProtectedStructure("<b>"),) * count)
    assert protected.placeholder_lengths[-1] == protected.placeholder_lengths[0] + 1
