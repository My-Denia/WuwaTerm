#!/usr/bin/env python3
"""Wave 3: full-manuscript translation-quality A/B harness over the real pipeline.

Two arms, one ``terms.db`` and one companion ``knowledge.db``:

``off``      ``retrieval_mode="off"``: official term locking only. No companion
             knowledge reference reaches the prompt.
``lexical``  ``retrieval_mode="lexical"``: the Wave 1 production lexical recall
             (curated aliases, context disambiguation, controlled 1-hop graph)
             behind the evidence-tier admission and abstention gate.

Both arms call ``SentenceTranslator`` (the same object the API and CLI build),
so locking, contextual references, the knowledge admission gate, the prompt
layout and the post-response restore are the production ones. This harness adds
measurement and reporting, not a second translation path.

Two run modes:

``--fake-transport``  Zero network. A deterministic in-process gateway returns the
                      source text plus the target form of every reference the
                      prompt offered, so placeholders survive the real restore
                      path and the metrics stay reproducible in CI. It measures
                      the plumbing (locking, reference rendering, abstention,
                      cost accounting, budget stop), never translation quality.
``--live``            The OpenAI-compatible transport with credentials read only
                      from ``WUWATERM_LLM_API_KEY`` or ``OPENAI_API_KEY``,
                      ``WUWATERM_LLM_BASE_URL`` (default
                      ``https://api.deepseek.com``) and
                      ``WUWATERM_LLM_MODEL`` (default ``deepseek-flash``). No
                      value is ever printed or written; error messages name the
                      variable, never its content. ``--max-cost-usd`` is a hard
                      cap: the run stops before the next paragraph once the
                      recorded usage crosses it and exits 3.

Deterministic metrics, per manuscript and overall (JSON ``--json-out`` plus
Markdown ``--md-out``): paragraph count, the share of paragraphs whose prompt
carried any reference, the share carrying companion knowledge references, the
mean reference count, the knowledge abstention rate, control-sentence false
injection and false lock rates, ``lock_eligible`` violations, official term
retention, cross-paragraph name consistency, paragraph latency P50/P95,
prompt/completion tokens and the estimated cost.

Official term retention counts the target form of every official term the
model path offered and finds it in the output. On this path official hits are
contextual references rather than placeholders (ADR 0017), so ``locks`` is
normally empty and the reference items are what the count really measures.

Control-sentence false injection and false lock are deliberately narrow. A
deterministic ``locked_term`` placeholder that replaced an ordinary word is a
false lock; a ``domain_knowledge`` item from the companion knowledge base put in
front of the model for a sentence with no game referent is a false injection -
the same definition ``scripts/eval_rag_offline.py`` uses. A
``dictionary_reference`` is neither: official hits travel as guidance in both
arms, and the prompt tells the model to keep the ordinary meaning.

Cross-paragraph name consistency is a deterministic proxy, and its limit is
part of the metric: for every official term offered in two or more paragraphs
of one manuscript, the term counts as consistent only when its official target
form appears in every one of those paragraphs' output. A wrong-but-uniform
rendering is invisible to it, which is why the blind packet exists.

The blind A/B packet (``--blind-out`` plus a separate ``--blind-key-out``)
collects every paragraph whose two arm outputs differ or where the ``lexical``
arm injected companion knowledge, assigns the arms to ``Arm A`` / ``Arm B``
from a seeded, balanced schedule, strips every arm name and prompt trace, and
keeps only ``case_id``, ``manuscript``, ``direction``, ``source``,
``arm_a_translation``, ``arm_b_translation`` and the scoring dimensions aligned
with ``scripts/eval_usability.py`` (ADR 0020). Balance matters: with a per-case
coin flip a small packet can land almost entirely on one side, and a judge's
arm-level bias would then read as a system difference. The packet carries
manuscript source text, which is evaluation-only material: do not publish it.

Exit codes. 0 report written and every integrity gate held; 2 invalid input, a
missing corpus or a fail-closed credential check (nothing was spent); 3 stopped
by ``--max-cost-usd`` (the partial report is still written); 4 an integrity
gate failed or was not measurable - a control sentence received a knowledge
injection or a lock, a knowledge candidate claimed ``lock_eligible``, no
control case was evaluated at all, or the companion ``knowledge.db`` was
unavailable so ``lexical`` silently degraded to dictionary-only and the two
arms became one. The report is still written in every gate-failure case.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import re
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import httpx  # noqa: E402

from wuwaterm import llm_transport  # noqa: E402
from wuwaterm.domain_knowledge import DomainKnowledgeCandidate  # noqa: E402
from wuwaterm.normalize import normalize_text  # noqa: E402
from wuwaterm.knowledge_runtime import KnowledgeBaseStatus  # noqa: E402
from wuwaterm.prompt_references import (  # noqa: E402
    PromptReferenceItem,
    collect_prompt_references,
)
from wuwaterm.sentence import SentenceTranslator  # noqa: E402

SCHEMA_VERSION = "wuwaterm-p2-translation-quality-eval-v1"
BLIND_SCHEMA_VERSION = "wuwaterm-p2-blind-ab-packet-v1"
BLIND_KEY_SCHEMA_VERSION = "wuwaterm-p2-blind-ab-key-v1"

ARMS: tuple[str, ...] = ("off", "lexical")
RETRIEVAL_ENABLED_ARMS = frozenset({"lexical"})
DEFAULT_CORPUS_DIR = Path("data/eval-corpus/wuwaterm-real-manuscripts-20261110")
DEFAULT_MANUSCRIPTS: tuple[str, ...] = (
    "A1:zh",
    "A1:en",
    "A3:zh",
    "A3:en",
    "B1:zh",
    "B2:zh",
)
DEFAULT_SEED = 20261202
DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
# DeepSeek flash list prices, peak hours; override for any other gateway.
DEFAULT_PRICE_INPUT_PER_1M = 0.3
DEFAULT_PRICE_OUTPUT_PER_1M = 1.2
DEFAULT_MAX_COST_USD = 0.50
DEFAULT_LLM_TIMEOUT_SECONDS = 45.0

_FAKE_GATEWAY_ENV: tuple[str, ...] = (
    "WUWATERM_OPENAI_BASE_URL",
    "WUWATERM_OPENAI_API_KEY",
    "WUWATERM_OPENAI_MODEL",
)
_SENTENCE_SPLIT_RE = re.compile(r"[^。！？!?\n]+[。！？!?]*")


class Refused(Exception):
    """Invalid input or a fail-closed credential check: nothing was spent."""


@dataclass(frozen=True)
class ControlCase:
    """One everyday sentence that must never receive a game-term injection."""

    case_id: str
    text: str
    to_chinese: bool
    forbidden_surfaces: tuple[str, ...]


# Ten built-in controls: unanswerable everyday prose in both directions plus the
# ordinary words that share a surface with a game entity (白芷 the herb, 回音 the
# echo, 安可 the shouted encore, Encore/Discord/echo in English).
CONTROL_CASES: tuple[ControlCase, ...] = (
    ControlCase(
        "ctl_zh_baizhi_soup",
        "家里炖了一锅白芷鸡汤，味道很香。",
        False,
        ("白芷", "Baizhi", "白芷姐"),
    ),
    ControlCase(
        "ctl_zh_reverb_valley",
        "山谷里传来了回音，久久没有散去。",
        False,
        ("回音", "Echo", "声骸"),
    ),
    ControlCase(
        "ctl_zh_xinqing",
        "今天天气很好，心情也特别轻松。",
        False,
        ("心", "Hsin"),
    ),
    ControlCase(
        "ctl_zh_chunya",
        "春天可以采椿芽做菜，味道微苦。",
        False,
        ("椿", "Camellya", "椿芽"),
    ),
    ControlCase(
        "ctl_zh_anke_applause",
        "演出结束后，观众一直在喊安可。",
        False,
        ("安可", "Encore"),
    ),
    ControlCase(
        "ctl_zh_everyday",
        "今天下午三点在公司楼下见面，记得带上门禁卡。",
        False,
        ("今汐", "Jinhsi", "长离", "Changli", "散华", "Sanhua"),
    ),
    ControlCase(
        "ctl_en_encore",
        "The crowd shouted for an encore after the last song.",
        True,
        ("安可", "Encore"),
    ),
    ControlCase(
        "ctl_en_discord",
        "We moved the group chat to Discord last week.",
        True,
        ("Discord", "迪斯科德"),
    ),
    ControlCase(
        "ctl_en_echo_valley",
        "A faint echo rolled across the quiet mountain valley.",
        True,
        ("回音", "Echo", "声骸"),
    ),
    ControlCase(
        "ctl_en_everyday",
        "Please send the invoice before Friday and copy the finance team.",
        True,
        ("今汐", "Jinhsi", "长离", "Changli", "散华", "Sanhua", "Rover", "漂泊者"),
    ),
)

BLIND_DIMENSIONS: tuple[dict[str, Any], ...] = (
    {
        "id": "term_accuracy",
        "question": "每条官方术语是否用官方译名；用其它写法、漏译或无把握分别标注",
        "scale": ["official", "not_official", "omitted", "undecidable"],
    },
    {
        "id": "name_consistency",
        "question": "同一人物或物品在同一稿件各段是否始终用同一个译名",
        "scale": ["consistent", "inconsistent", "undecidable"],
    },
    {
        "id": "context_understanding",
        "question": "指代、否定、数量与条件是否与源文一致",
        "scale": ["faithful", "meaning_shift", "undecidable"],
    },
    {
        "id": "naturalness",
        "question": "目标语言读起来是否自然（同 ADR 0020 判分口径）",
        "scale": ["natural", "stiff", "disfluent", "undecidable"],
    },
    {
        "id": "misinjection_penalty",
        "question": "是否出现源文没有的游戏背景或术语（普通词被当成游戏词）",
        "scale": ["none", "minor", "critical"],
    },
)


# --------------------------------------------------------------------- helpers


def percentile(values: Sequence[float], q: float) -> float | None:
    """Linear-interpolated percentile, ``None`` for an empty sample."""
    if not values:
        return None
    ordered = sorted(values)
    pos = q * (len(ordered) - 1)
    lo, hi = math.floor(pos), math.ceil(pos)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def _rate(numerator: int, denominator: int) -> float | None:
    return None if denominator <= 0 else round(numerator / denominator, 6)


def _ratio(value: float | None) -> float | None:
    return None if value is None else round(value, 6)


def split_paragraphs(text: str) -> list[str]:
    """One non-blank line is one paragraph; a blank line only separates blocks.

    The manuscripts were extracted line by line (see their MANIFEST), so this
    reproduces their own paragraph units for both the blank-line and the
    line-dense files.
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    paragraphs: list[str] = []
    for block in re.split(r"\n[ \t]*\n", normalized):
        for line in block.splitlines():
            stripped = line.strip()
            if stripped:
                paragraphs.append(stripped)
    return paragraphs


@dataclass(frozen=True)
class Manuscript:
    doc_id: str
    manuscript: str
    direction: str
    path: Path
    paragraphs: tuple[str, ...]

    @property
    def to_chinese(self) -> bool:
        return self.direction == "en->zh"


def resolve_manuscripts(
    corpus_dir: Path, specs: Sequence[str]
) -> list[Manuscript]:
    """Resolve ``A1:zh`` style specs against ``corpus_dir/<manuscript>/<lang>.txt``."""
    if not corpus_dir.is_dir():
        raise Refused(
            f"corpus directory not found: {corpus_dir.name} "
            "(the manuscript corpus is local evaluation data, not a repository file)"
        )
    directories = sorted(entry for entry in corpus_dir.iterdir() if entry.is_dir())
    resolved: list[Manuscript] = []
    for spec in specs:
        name, separator, language = spec.partition(":")
        if not name or not separator or language not in ("zh", "en"):
            raise Refused(f"--manuscripts entry {spec!r} is not NAME:zh or NAME:en")
        matches = [
            directory
            for directory in directories
            if directory.name == name or directory.name.startswith(f"{name}-")
        ]
        if len(matches) != 1:
            raise Refused(
                f"--manuscripts entry {spec!r} matches {len(matches)} directories"
            )
        directory = matches[0]
        path = directory / f"{language}.txt"
        if not path.is_file():
            raise Refused(f"--manuscripts entry {spec!r}: no {language}.txt")
        paragraphs = split_paragraphs(path.read_text(encoding="utf-8"))
        if not paragraphs:
            raise Refused(f"--manuscripts entry {spec!r}: no paragraphs")
        resolved.append(
            Manuscript(
                doc_id=f"{directory.name}:{language}",
                manuscript=directory.name,
                direction="zh->en" if language == "zh" else "en->zh",
                path=path,
                paragraphs=tuple(paragraphs),
            )
        )
    return resolved


# ------------------------------------------------------------------- transport


class UsageRecorder(httpx.AsyncBaseTransport):
    """Wrap a transport and count the usage every answered POST reported.

    Only the ``usage`` block of the JSON body is read; prompt text, model output
    and headers are never inspected, logged or stored.
    """

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner
        self.calls = 0
        self.calls_without_usage = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0

    @property
    def known_tokens(self) -> tuple[int, int]:
        return self.prompt_tokens, self.completion_tokens

    def snapshot(self) -> tuple[int, int, int, int]:
        """``(calls, calls_without_usage, prompt_tokens, completion_tokens)``."""
        return (self.calls, self.calls_without_usage, self.prompt_tokens, self.completion_tokens)

    def since(
        self, before: tuple[int, int, int, int], prices: tuple[float, float]
    ) -> dict[str, Any]:
        """Usage accumulated after ``before``, priced with ``prices``."""
        calls, without_usage, prompt, completion = self.snapshot()
        price_in, price_out = prices
        delta_prompt = prompt - before[2]
        delta_completion = completion - before[3]
        return {
            "llm_calls": calls - before[0],
            "calls_without_usage": without_usage - before[1],
            "prompt_tokens": delta_prompt,
            "completion_tokens": delta_completion,
            "estimated_cost_usd": round(
                delta_prompt * price_in / 1e6 + delta_completion * price_out / 1e6,
                12,
            ),
        }

    def cost_usd(self, price_in: float, price_out: float) -> float:
        return round(
            self.prompt_tokens * price_in / 1e6
            + self.completion_tokens * price_out / 1e6,
            12,
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self._inner.handle_async_request(request)
        await response.aread()
        self.calls += 1
        usage = _usage_tokens(response)
        if usage is None:
            self.calls_without_usage += 1
        else:
            self.prompt_tokens += usage[0]
            self.completion_tokens += usage[1]
        return response


def _usage_tokens(response: httpx.Response) -> tuple[int, int] | None:
    try:
        data = response.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return None
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    if type(prompt) is not int or type(completion) is not int:
        return None
    if prompt < 0 or completion < 0:
        return None
    return prompt, completion


def estimate_tokens(text: str) -> int:
    """Deterministic offline estimate used by the fake gateway's usage block."""
    cjk = sum(1 for char in text if "\u3400" <= char <= "\u9fff")
    return cjk + math.ceil((len(text) - cjk) / 4)


def fake_gateway(request: httpx.Request) -> httpx.Response:
    """Deterministic gateway: reflect the source and apply the offered references.

    It never translates. It returns the user message unchanged and appends the
    target form of every reference the system prompt offered - dictionary
    ``SOURCE = TARGET (category)`` lines and the ``target`` field of each
    domain-knowledge item. That is enough to exercise the real plumbing: an
    prompt that injected a game term where the source had an ordinary word shows
    up as a control false injection, and the retention and name-consistency
    metrics see the references a live model would have seen.
    """
    body = json.loads(request.content)
    messages = body.get("messages") or []
    source = str(messages[-1].get("content", "")) if messages else ""
    system = str(messages[0].get("content", "")) if messages else ""
    targets = _offered_targets(system)
    content = source if not targets else source + "\n" + " ".join(targets)
    prompt_tokens = sum(
        estimate_tokens(str(message.get("content", ""))) + 4 for message in messages
    )
    completion_tokens = estimate_tokens(content)
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        },
    )


_DICTIONARY_LINE_RE = re.compile(r"^(?P<source>.+?) = (?P<target>.+?) \([a-z_]+\)$")


def _offered_targets(system: str) -> list[str]:
    """Target forms the prompt offered as references, in a stable order."""
    targets: list[str] = []
    for line in system.splitlines():
        match = _DICTIONARY_LINE_RE.match(line.strip())
        if match is not None:
            targets.append(match.group("target").strip())
    for line in system.splitlines():
        stripped = line.strip()
        if not stripped.startswith("["):
            continue
        try:
            items = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("target"), str):
                targets.append(item["target"])
    return [target for target in targets if target]


@contextmanager
def _fake_environment() -> Iterator[None]:
    """Point the gateway variables at the fake transport, then restore them."""
    saved = {key: os.environ.get(key) for key in _FAKE_GATEWAY_ENV}
    os.environ["WUWATERM_OPENAI_BASE_URL"] = "http://fake-transport.invalid/v1"
    os.environ["WUWATERM_OPENAI_API_KEY"] = "fake-transport"
    os.environ["WUWATERM_OPENAI_MODEL"] = "fake-transport"
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _live_gateway_environment() -> dict[str, str]:
    """Resolve live credentials from the environment without echoing them."""
    api_key = (
        os.environ.get("WUWATERM_LLM_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
        or ""
    ).strip()
    if not api_key:
        raise Refused(
            "--live needs WUWATERM_LLM_API_KEY or OPENAI_API_KEY in the environment"
        )
    base_url = (
        os.environ.get("WUWATERM_LLM_BASE_URL") or DEFAULT_BASE_URL
    ).strip().rstrip("/")
    model = (os.environ.get("WUWATERM_LLM_MODEL") or DEFAULT_MODEL).strip()
    if not base_url or not model:
        raise Refused("--live needs a non-empty WUWATERM_LLM_BASE_URL and model")
    return {
        "WUWATERM_OPENAI_BASE_URL": base_url,
        "WUWATERM_OPENAI_API_KEY": api_key,
        "WUWATERM_OPENAI_MODEL": model,
    }


@contextmanager
def _apply_gateway_environment(values: dict[str, str]) -> Iterator[None]:
    saved = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


# ------------------------------------------------------------------ one run


@dataclass(frozen=True)
class ParagraphRun:
    """What one paragraph produced, in the shape the report aggregates."""

    doc_id: str
    direction: str
    index: int
    source: str
    translation: str
    deterministic_answer: bool
    failure_reason: str | None
    reference_items: tuple[PromptReferenceItem, ...]
    official_pairs: tuple[tuple[str, str], ...]
    knowledge_candidates: tuple[DomainKnowledgeCandidate, ...]
    lock_eligible_violations: int
    latency_ms: float
    prompt_tokens: int
    completion_tokens: int

    @property
    def evaluated(self) -> bool:
        return self.failure_reason is None

    @property
    def target_index(self) -> int:
        return 0 if self.direction == "en->zh" else 1

    @property
    def target_forms(self) -> tuple[str, ...]:
        index = self.target_index
        return tuple(pair[index] for pair in self.official_pairs if pair[index])


@dataclass
class ControlRun:
    case_id: str
    arm: str
    to_chinese: bool
    translation: str
    failure_reason: str | None
    false_lock: bool
    false_injection: bool


async def run_paragraph(
    translator: SentenceTranslator,
    recorder: UsageRecorder,
    *,
    doc_id: str,
    direction: str,
    index: int,
    text: str,
    arm: str,
) -> ParagraphRun:
    """Translate one paragraph in ``arm`` and record what the prompt really had.

    ``plan_translation`` is the measurement view of the same deterministic
    decision ``translate_async`` then executes: identical official terms and
    identical knowledge retrieval, without a second prompt or model call. The
    prompt-reference items come from the opt-in collector, so they are what the
    request really rendered rather than what was merely retrievable.
    """
    to_chinese = direction == "en->zh"
    prompt_before, completion_before = recorder.known_tokens
    answer, plan = translator.plan_translation(
        text, to_chinese=to_chinese, retrieval_mode=arm
    )
    candidates: tuple[DomainKnowledgeCandidate, ...] = (
        () if plan is None else plan.domain_knowledge_candidates
    )
    official_pairs = (
        _official_pairs_from_answer(translator, text, answer)
        if plan is None
        else _official_pairs_from_plan(plan)
    )
    violations = sum(
        1 for candidate in candidates if candidate.lock_eligible is not False
    )
    started = time.monotonic()
    failure_reason: str | None = None
    translation = ""
    items: tuple[PromptReferenceItem, ...] = ()
    if answer is not None:
        translation = answer
    else:
        try:
            # One event loop for the whole run, not one per paragraph: the
            # translator reuses its httpx client only within a loop, and a fresh
            # client per paragraph would show up as connection-setup latency in
            # the very metric this harness reports.
            with collect_prompt_references() as collector:
                translation = await translator.translate_async(
                    text,
                    to_chinese=to_chinese,
                    propagate_errors=True,
                    retrieval_mode=arm,
                )
            items = collector.snapshot().items
        except llm_transport.LLMTranslationError as exc:
            failure_reason = llm_transport.safe_llm_failure_diagnostic(exc).reason
    latency_ms = (time.monotonic() - started) * 1000.0
    prompt_after, completion_after = recorder.known_tokens
    return ParagraphRun(
        doc_id=doc_id,
        direction=direction,
        index=index,
        source=text,
        translation=translation,
        deterministic_answer=answer is not None,
        failure_reason=failure_reason,
        reference_items=items,
        official_pairs=official_pairs,
        knowledge_candidates=candidates,
        lock_eligible_violations=violations,
        latency_ms=latency_ms,
        prompt_tokens=prompt_after - prompt_before,
        completion_tokens=completion_after - completion_before,
    )


def _control_flags(
    items: Sequence[PromptReferenceItem], forbidden_surfaces: Sequence[str]
) -> tuple[bool, bool]:
    """Return ``(false_lock, false_injection)`` for one control sentence.

    The two kinds are the two mechanisms that can override an ordinary word:

    ``false_lock``      a ``locked_term`` placeholder replaced the surface
                        deterministically, so the model never saw the sentence.
    ``false_injection`` a ``domain_knowledge`` item from the companion
                        knowledge base put a game term in front of the model for
                        a sentence with no game referent. This is the same
                        definition ``scripts/eval_rag_offline.py`` uses.

    A ``dictionary_reference`` is deliberately not either of them. Official
    hits travel as guidance under ADR 0017 in both arms: the prompt tells the
    model to keep the ordinary meaning when the source uses the word that way,
    and refusing that it exists at all would be a different product change. So a
    0% here means "the retrieval gate injected nothing and the lock path
    replaced nothing", not "the dictionary never knew the surface".
    """
    forbidden = {normalize_text(surface) for surface in forbidden_surfaces if surface}
    false_lock = False
    false_injection = False
    for item in items:
        if item.kind not in ("locked_term", "domain_knowledge"):
            continue
        values = (item.source, item.zh, item.en)
        if not any(value and normalize_text(value) in forbidden for value in values):
            continue
        if item.kind == "locked_term":
            false_lock = True
        else:
            false_injection = True
    return false_lock, false_injection


async def evaluate_arm(
    *,
    arm: str,
    manuscripts: Sequence[Manuscript],
    controls: Sequence[ControlCase],
    translator: SentenceTranslator,
    recorder: UsageRecorder,
    prices: tuple[float, float],
    max_cost_usd: float,
) -> tuple[dict[str, Any], list[ParagraphRun], list[ControlRun], str | None]:
    """Run every manuscript paragraph and every control case in one ``arm``.

    The cost check runs before each paragraph and stops the arm instead of
    spending past ``max_cost_usd``; the paragraph in flight always finishes, so
    the reported usage is what was really spent. Control sentences run last so
    that a budget stop cannot hide a false-injection regression behind an
    unmeasured control case: their outcome is reported as failed cases when the
    stop lands first.
    """
    price_in, price_out = prices
    runs: list[ParagraphRun] = []
    control_runs: list[ControlRun] = []
    usage_before = recorder.snapshot()
    documents_completed = 0

    def budget_spent() -> bool:
        return recorder.cost_usd(price_in, price_out) >= max_cost_usd

    for manuscript in manuscripts:
        if budget_spent():
            break
        started_at = len(runs)
        for index, paragraph in enumerate(manuscript.paragraphs):
            if budget_spent():
                break
            runs.append(
                await run_paragraph(
                    translator,
                    recorder,
                    doc_id=manuscript.doc_id,
                    direction=manuscript.direction,
                    index=index,
                    text=paragraph,
                    arm=arm,
                )
            )
        if len(runs) - started_at == len(manuscript.paragraphs):
            documents_completed += 1

    for case in controls:
        if budget_spent():
            break
        run = await run_paragraph(
            translator,
            recorder,
            doc_id=case.case_id,
            direction="en->zh" if case.to_chinese else "zh->en",
            index=0,
            text=case.text,
            arm=arm,
        )
        false_lock, false_injection = _control_flags(
            run.reference_items, case.forbidden_surfaces
        )
        control_runs.append(
            ControlRun(
                case_id=case.case_id,
                arm=arm,
                to_chinese=case.to_chinese,
                translation=run.translation,
                failure_reason=run.failure_reason,
                false_lock=false_lock,
                false_injection=false_injection,
            )
        )

    stop_reason = "budget" if budget_spent() else None
    summary = summarize_arm(
        arm,
        runs,
        control_runs,
        manuscripts=manuscripts,
        documents_completed=documents_completed,
        usage=recorder.since(usage_before, prices),
    )
    summary["stop_reason"] = stop_reason
    return summary, runs, control_runs, stop_reason


# ---------------------------------------------------------------- aggregation


def _official_pairs_from_plan(plan: Any) -> tuple[tuple[str, str], ...]:
    """Official ``(zh, en)`` pairs the model path offered for one paragraph."""
    pairs: dict[tuple[str, str], None] = {}
    for _placeholder, zh, en in plan.locks:
        pairs[(zh, en)] = None
    for reference in plan.references:
        pairs[(reference.zh, reference.en)] = None
    return tuple(sorted(pairs))


def _official_pairs_from_answer(
    translator: SentenceTranslator, text: str, answer: str | None
) -> tuple[tuple[str, str], ...]:
    """Official pairs behind a deterministic answer, or ``()`` when there is none.

    When the whole paragraph is one official entry the translator returns that
    entry's target text without a plan. It is still an official term whose form
    - or absence - the consistency check has to see.
    """
    if answer is None:
        return ()
    entry = translator.preferred_exact_entry(translator.prepare_text(text))
    if entry is None:
        return ()
    return ((entry.zh, entry.en),)


def _retained_official_terms(run: ParagraphRun) -> int:
    """How many official target forms the output actually carries."""
    normalized_output = normalize_text(run.translation)
    return sum(
        1
        for target in run.target_forms
        if normalize_text(target) in normalized_output
    )


def _name_consistency(runs: Sequence[ParagraphRun]) -> tuple[float | None, int, int]:
    """Cross-paragraph consistency of official target forms, per official pair."""
    by_pair: dict[tuple[str, str], list[ParagraphRun]] = {}
    for run in runs:
        for pair in run.official_pairs:
            by_pair.setdefault(pair, []).append(run)
    eligible = 0
    consistent = 0
    for _pair, paragraphs in by_pair.items():
        if len(paragraphs) < 2:
            continue
        eligible += 1
        if all(_retained_official_terms(run) >= 1 for run in paragraphs):
            consistent += 1
    return _rate(consistent, eligible), eligible, consistent


def summarize_arm(
    arm: str,
    runs: Sequence[ParagraphRun],
    control_runs: Sequence[ControlRun],
    *,
    manuscripts: Sequence[Manuscript],
    documents_completed: int,
    usage: dict[str, Any],
) -> dict[str, Any]:
    retrieval_enabled = arm in RETRIEVAL_ENABLED_ARMS
    per_document = {
        manuscript.doc_id: _paragraph_metrics(
            [run for run in runs if run.doc_id == manuscript.doc_id],
            retrieval_enabled=retrieval_enabled,
        )
        for manuscript in manuscripts
    }
    overall = _paragraph_metrics(runs, retrieval_enabled=retrieval_enabled)
    evaluated_controls = [run for run in control_runs if run.failure_reason is None]
    false_lock = sum(1 for run in evaluated_controls if run.false_lock)
    false_injection = sum(1 for run in evaluated_controls if run.false_injection)
    return {
        "arm": arm,
        "retrieval_enabled": retrieval_enabled,
        "documents_planned": len(manuscripts),
        "documents_completed": documents_completed,
        "manuscripts": per_document,
        "overall": overall,
        "controls": {
            "cases_planned": len(CONTROL_CASES),
            "cases_evaluated": len(evaluated_controls),
            "failed_cases": len(control_runs) - len(evaluated_controls),
            "false_lock_cases": false_lock,
            "false_injection_cases": false_injection,
            "false_lock_rate": _rate(false_lock, len(evaluated_controls)),
            "false_injection_rate": _rate(false_injection, len(evaluated_controls)),
            "cases": [
                {
                    "case_id": run.case_id,
                    "direction": "en->zh" if run.to_chinese else "zh->en",
                    "false_lock": run.false_lock,
                    "false_injection": run.false_injection,
                    "failure_reason": run.failure_reason,
                }
                for run in control_runs
            ],
        },
        "usage": usage,
    }


def _paragraph_metrics(
    runs: Sequence[ParagraphRun], *, retrieval_enabled: bool
) -> dict[str, Any]:
    evaluated = [run for run in runs if run.evaluated]
    llm_runs = [run for run in evaluated if not run.deterministic_answer]
    reference_paragraphs = sum(1 for run in evaluated if run.reference_items)
    knowledge_paragraphs = sum(1 for run in evaluated if run.knowledge_candidates)
    reference_counts = [len(run.reference_items) for run in evaluated]
    knowledge_counts = [len(run.knowledge_candidates) for run in evaluated]
    # A pair without a target form in this direction cannot be retained or lost.
    official_total = sum(len(run.target_forms) for run in evaluated)
    official_retained = sum(_retained_official_terms(run) for run in evaluated)
    violations = sum(run.lock_eligible_violations for run in runs)
    latencies = [run.latency_ms for run in llm_runs]
    consistency, consistency_terms, consistency_consistent = _name_consistency(
        evaluated
    )
    return {
        "paragraphs": len(runs),
        "evaluated_paragraphs": len(evaluated),
        "failed_paragraphs": len(runs) - len(evaluated),
        "deterministic_answers": len(evaluated) - len(llm_runs),
        "llm_paragraphs": len(llm_runs),
        "paragraphs_with_references": reference_paragraphs,
        "paragraph_reference_rate": _rate(reference_paragraphs, len(evaluated)),
        "paragraphs_with_knowledge": knowledge_paragraphs,
        "paragraph_knowledge_rate": _rate(knowledge_paragraphs, len(evaluated)),
        "mean_reference_items": _ratio(
            sum(reference_counts) / len(reference_counts) if reference_counts else None
        ),
        "mean_knowledge_items": _ratio(
            sum(knowledge_counts) / len(knowledge_counts) if knowledge_counts else None
        ),
        # Off-mode retrieval is disabled by construction, so its abstention rate
        # would be a constant 1.0 and would say nothing. Null means not measured.
        "knowledge_abstention_rate": (
            _rate(len(evaluated) - knowledge_paragraphs, len(evaluated))
            if retrieval_enabled
            else None
        ),
        "lock_eligible_violations": violations,
        "official_terms": official_total,
        "official_terms_retained": official_retained,
        "official_retention_rate": _rate(official_retained, official_total),
        "name_consistency_terms": consistency_terms,
        "name_consistency_consistent": consistency_consistent,
        "name_consistency_rate": consistency,
        "latency_ms": {
            "samples": len(latencies),
            "p50": _ratio(percentile(latencies, 0.50)),
            "p95": _ratio(percentile(latencies, 0.95)),
        },
        "tokens": {
            "prompt": sum(run.prompt_tokens for run in evaluated),
            "completion": sum(run.completion_tokens for run in evaluated),
        },
    }


def ablation_summary(
    off_runs: Sequence[ParagraphRun], lexical_runs: Sequence[ParagraphRun]
) -> dict[str, Any]:
    """Count the paragraphs where the two arms could differ at all."""
    by_key = {(run.doc_id, run.index): run for run in lexical_runs}
    compared = 0
    differing = 0
    injected = 0
    for run in off_runs:
        other = by_key.get((run.doc_id, run.index))
        if other is None or not run.evaluated or not other.evaluated:
            continue
        compared += 1
        if run.translation != other.translation:
            differing += 1
        if other.knowledge_candidates or any(
            item.kind == "domain_knowledge" for item in other.reference_items
        ):
            injected += 1
    return {
        "paragraphs_compared": compared,
        "paragraphs_differing": differing,
        "paragraphs_with_lexical_knowledge": injected,
    }


# ------------------------------------------------------------- blind A/B packet


@dataclass(frozen=True)
class BlindCandidate:
    """One paragraph that belongs in the blind packet, with both arm outputs."""

    manuscript: str
    direction: str
    source: str
    off_translation: str
    lexical_translation: str


def collect_blind_candidates(
    off_runs: Sequence[ParagraphRun],
    lexical_runs: Sequence[ParagraphRun],
) -> list[BlindCandidate]:
    by_key = {(run.doc_id, run.index): run for run in lexical_runs}
    rows: list[BlindCandidate] = []
    for run in off_runs:
        other = by_key.get((run.doc_id, run.index))
        if other is None or not run.evaluated or not other.evaluated:
            continue
        injected = other.knowledge_candidates or any(
            item.kind == "domain_knowledge" for item in other.reference_items
        )
        if not injected and run.translation == other.translation:
            continue
        rows.append(
            BlindCandidate(
                manuscript=run.doc_id,
                direction=run.direction,
                source=run.source,
                off_translation=run.translation,
                lexical_translation=other.translation,
            )
        )
    return rows


def build_blind_packet(
    candidates: Sequence[BlindCandidate], *, seed: int
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build the arm-stripped packet and its separate restoration key.

    The assignment is balanced, not an independent coin flip per case: the
    candidate order is shuffled with ``seed`` and the two arms alternate from a
    random starting side. With a plain per-case flip a small packet can land
    almost entirely on one side, and a judge's arm-level bias would then show up
    as a system difference. Balance keeps the two sides within one case of each
    other at any size while the seed still fixes which case gets which side.
    """
    ordered = list(candidates)
    random.Random(seed).shuffle(ordered)
    starting_side = random.Random(seed + 1).random() < 0.5
    cases: list[dict[str, str]] = []
    assignments: dict[str, dict[str, str]] = {}
    for position, candidate in enumerate(ordered, start=1):
        case_id = f"case-{position:06d}"
        lexical_is_a = starting_side == (position % 2 == 1)
        cases.append(
            {
                "case_id": case_id,
                "manuscript": candidate.manuscript,
                "direction": candidate.direction,
                "source": candidate.source,
                "arm_a_translation": (
                    candidate.lexical_translation
                    if lexical_is_a
                    else candidate.off_translation
                ),
                "arm_b_translation": (
                    candidate.off_translation
                    if lexical_is_a
                    else candidate.lexical_translation
                ),
            }
        )
        assignments[case_id] = {
            "arm_a": "lexical" if lexical_is_a else "off",
            "arm_b": "off" if lexical_is_a else "lexical",
        }
    packet = {
        "schema": BLIND_SCHEMA_VERSION,
        "seed": seed,
        "dimensions": [dict(dimension) for dimension in BLIND_DIMENSIONS],
        "cases": cases,
    }
    key = {
        "schema": BLIND_KEY_SCHEMA_VERSION,
        "seed": seed,
        "assignments": assignments,
    }
    return packet, key


# --------------------------------------------------------------------- report


def build_report(
    *,
    mode: str,
    model: str,
    seed: int,
    prices: tuple[float, float],
    max_cost_usd: float,
    llm_timeout_seconds: float,
    manuscripts: Sequence[Manuscript],
    arm_summaries: dict[str, dict[str, Any]],
    off_runs: Sequence[ParagraphRun],
    lexical_runs: Sequence[ParagraphRun],
    blind_cases: int,
    stop_reason: str | None,
    knowledge_status: dict[str, Any],
) -> dict[str, Any]:
    gates = integrity_gates(arm_summaries, knowledge_status)
    return {
        "schema": SCHEMA_VERSION,
        "mode": mode,
        "model": model,
        "config": {
            "seed": seed,
            "max_cost_usd": max_cost_usd,
            "prices_usd_per_1m": {"input": prices[0], "output": prices[1]},
            "llm_timeout_seconds": llm_timeout_seconds,
            "manuscripts": [
                {
                    "doc_id": manuscript.doc_id,
                    "direction": manuscript.direction,
                    "paragraphs": len(manuscript.paragraphs),
                }
                for manuscript in manuscripts
            ],
            "control_cases": len(CONTROL_CASES),
            "knowledge_base": knowledge_status,
        },
        "arms": arm_summaries,
        "ablation": ablation_summary(off_runs, lexical_runs),
        "blind_packet": {"cases": blind_cases},
        "gates": gates,
        "stop_reason": stop_reason,
    }


def integrity_gates(
    arm_summaries: dict[str, dict[str, Any]],
    knowledge_status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Only claims this harness can check deterministically belong here.

    Two ways a run is not a pass: nobody measured the controls (no case
    evaluated), or the companion knowledge base was not really available, in
    which case ``lexical`` degraded to dictionary-only and the two arms are the
    same arm. Neither is reported as ``True``.
    """
    knowledge_available = (
        None if knowledge_status is None else bool(knowledge_status.get("available"))
    )
    violations = sum(
        int(summary["overall"]["lock_eligible_violations"])
        for summary in arm_summaries.values()
    )
    evaluated = sum(
        int(summary["controls"]["cases_evaluated"]) for summary in arm_summaries.values()
    )
    false_lock = sum(
        int(summary["controls"]["false_lock_cases"]) for summary in arm_summaries.values()
    )
    false_injection = sum(
        int(summary["controls"]["false_injection_cases"])
        for summary in arm_summaries.values()
    )
    control_rate = _rate(false_lock + false_injection, evaluated)
    measured = (
        violations == 0 and control_rate is not None and knowledge_available is not False
    )
    passed = measured and control_rate == 0.0
    return {
        "knowledge_base_available": knowledge_available,
        "control_cases_evaluated": evaluated,
        "control_false_lock_cases": false_lock,
        "control_false_injection_cases": false_injection,
        "control_injection_rate": control_rate,
        "lock_eligible_violations": violations,
        "measured": measured,
        "passed": passed,
    }


_METRIC_COLUMNS: tuple[str, ...] = (
    "arm",
    "doc",
    "direction",
    "paragraphs",
    "failed",
    "ref paras",
    "ref rate",
    "kb paras",
    "kb rate",
    "mean kb items",
    "abstention",
    "lock-eligible violations",
    "official retention",
    "name consistency",
    "p50 ms",
    "p95 ms",
)


def _metric_row(arm: str, doc: str, direction: str, row: dict[str, Any]) -> str:
    """One Markdown table row over ``_METRIC_COLUMNS``."""
    values = (
        arm,
        doc,
        direction,
        str(row["evaluated_paragraphs"]),
        str(row["failed_paragraphs"]),
        str(row["paragraphs_with_references"]),
        _fmt_ratio(row["paragraph_reference_rate"]),
        str(row["paragraphs_with_knowledge"]),
        _fmt_ratio(row["paragraph_knowledge_rate"]),
        _fmt_number(row["mean_knowledge_items"]),
        _fmt_ratio(row["knowledge_abstention_rate"]),
        str(row["lock_eligible_violations"]),
        _fmt_ratio(row["official_retention_rate"]),
        _fmt_ratio(row["name_consistency_rate"]),
        _fmt_number(row["latency_ms"]["p50"], digits=1),
        _fmt_number(row["latency_ms"]["p95"], digits=1),
    )
    return "| " + " | ".join(values) + " |"


def format_markdown_report(report: dict[str, Any]) -> str:
    lines: list[str] = []
    mode = report["mode"]
    gates = report["gates"]
    verdict = "PASS" if gates["passed"] else ("FAIL" if gates["measured"] else "UNMEASURED")
    lines.append(f"# P2 translation quality evaluation ({mode} — {verdict})")
    lines.append("")
    lines.append(
        "Arms: `off` = term locking only; `lexical` = Wave 1 lexical recall with "
        "evidence-tier admission and abstention."
    )
    lines.append("")
    lines.append("| " + " | ".join(_METRIC_COLUMNS) + " |")
    lines.append("|" + "---|" * len(_METRIC_COLUMNS))
    for arm, summary in report["arms"].items():
        lines.append(_metric_row(arm, "all", "—", summary["overall"]))
    directions = {
        item["doc_id"]: item["direction"] for item in report["config"]["manuscripts"]
    }
    for arm, summary in report["arms"].items():
        for doc_id, row in summary["manuscripts"].items():
            lines.append(_metric_row(arm, doc_id, directions[doc_id], row))
    lines.append("")
    lines.append("## Gates")
    lines.append("")
    lines.append(f"- passed: {gates['passed']}")
    lines.append(f"- measured: {gates['measured']}")
    lines.append(f"- companion knowledge base available: {gates['knowledge_base_available']}")
    knowledge = report["config"]["knowledge_base"]
    if knowledge:
        lines.append(
            f"- companion knowledge base status: {knowledge.get('reason')}"
        )
    lines.append(f"- control cases evaluated: {gates['control_cases_evaluated']}")
    lines.append(f"- control false injection cases: {gates['control_false_injection_cases']}")
    lines.append(f"- control false lock cases: {gates['control_false_lock_cases']}")
    lines.append(
        f"- lock-eligible violations: {gates['lock_eligible_violations']} (must be 0)"
    )
    lines.append("")
    lines.append("## Cost and usage")
    lines.append("")
    lines.append("| arm | calls | calls without usage | prompt tokens | completion tokens | estimated USD |")
    lines.append("|---|---|---|---|---|---|")
    for arm, summary in report["arms"].items():
        usage = summary["usage"]
        lines.append(
            f"| {arm} | {usage['llm_calls']} | {usage['calls_without_usage']} | "
            f"{usage['prompt_tokens']} | {usage['completion_tokens']} | "
            f"{_fmt_number(usage['estimated_cost_usd'], digits=6)} |"
        )
    lines.append("")
    lines.append("## Ablation")
    lines.append("")
    ablation = report["ablation"]
    lines.append(f"- paragraphs compared: {ablation['paragraphs_compared']}")
    lines.append(f"- paragraphs differing: {ablation['paragraphs_differing']}")
    lines.append(
        f"- paragraphs with lexical knowledge: {ablation['paragraphs_with_lexical_knowledge']}"
    )
    lines.append("")
    lines.append("## Control cases")
    lines.append("")
    lines.append("| arm | case | direction | false lock | false injection | failure |")
    lines.append("|---|---|---|---|---|---|")
    for arm, summary in report["arms"].items():
        for case in summary["controls"]["cases"]:
            lines.append(
                f"| {arm} | {case['case_id']} | {case['direction']} | "
                f"{case['false_lock']} | {case['false_injection']} | "
                f"{case['failure_reason'] or '—'} |"
            )
    lines.append("")
    lines.append("## Blind packet")
    lines.append("")
    lines.append(f"- cases: {report['blind_packet']['cases']}")
    lines.append(f"- seed: {report['config']['seed']}")
    lines.append(
        "- dimensions: "
        + ", ".join(dimension["id"] for dimension in BLIND_DIMENSIONS)
    )
    if report["stop_reason"]:
        lines.append("")
        lines.append(f"Stopped early: {report['stop_reason']}.")
    lines.append("")
    return "\n".join(lines)


def _fmt_ratio(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.2f}%"


def _fmt_number(value: float | None, *, digits: int = 3) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}"


# ------------------------------------------------------------------ CLI / main


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Wave 3 full-manuscript translation-quality A/B harness over the "
            "production translation path."
        )
    )
    parser.add_argument(
        "--terms-db", required=True, type=Path, help="official terms.db"
    )
    parser.add_argument(
        "--knowledge-db", required=True, type=Path, help="companion knowledge.db"
    )
    parser.add_argument(
        "--corpus-dir",
        type=Path,
        default=DEFAULT_CORPUS_DIR,
        help="manuscript corpus root (default: the local evaluation corpus)",
    )
    parser.add_argument(
        "--manuscripts",
        default=",".join(DEFAULT_MANUSCRIPTS),
        help="comma-separated NAME:zh|NAME:en entries (default: the six representative ones)",
    )
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument(
        "--fake-transport",
        action="store_true",
        help="zero-network deterministic gateway (CI and local dry runs)",
    )
    modes.add_argument(
        "--live", action="store_true", help="real OpenAI-compatible gateway"
    )
    parser.add_argument(
        "--max-cost-usd",
        type=float,
        default=DEFAULT_MAX_COST_USD,
        help="hard USD cap; the run stops before the next paragraph once crossed",
    )
    parser.add_argument(
        "--price-input-per-1m", type=float, default=DEFAULT_PRICE_INPUT_PER_1M
    )
    parser.add_argument(
        "--price-output-per-1m", type=float, default=DEFAULT_PRICE_OUTPUT_PER_1M
    )
    parser.add_argument(
        "--llm-timeout",
        type=float,
        default=DEFAULT_LLM_TIMEOUT_SECONDS,
        help="per-request timeout in seconds",
    )
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--md-out", type=Path, default=None)
    parser.add_argument("--blind-out", type=Path, default=None)
    parser.add_argument("--blind-key-out", type=Path, default=None)
    return parser.parse_args(list(argv) if argv is not None else None)


def _validate(args: argparse.Namespace) -> tuple[list[Manuscript], tuple[float, float]]:
    if not args.terms_db.is_file():
        raise Refused(f"terms db not found: {args.terms_db.name}")
    if not args.knowledge_db.is_file():
        raise Refused(f"knowledge db not found: {args.knowledge_db.name}")
    if not math.isfinite(args.max_cost_usd) or args.max_cost_usd <= 0:
        raise Refused("--max-cost-usd must be a finite positive number")
    for name in ("price_input_per_1m", "price_output_per_1m"):
        value = getattr(args, name)
        if not math.isfinite(value) or value < 0:
            raise Refused(f"--{name.replace('_', '-')} must be finite and non-negative")
    if not math.isfinite(args.llm_timeout) or args.llm_timeout <= 0:
        raise Refused("--llm-timeout must be a finite positive number")
    if (args.blind_out is None) != (args.blind_key_out is None):
        raise Refused("--blind-out and --blind-key-out are written together")
    if args.blind_out is not None and args.blind_key_out is not None:
        if args.blind_out.resolve() == args.blind_key_out.resolve():
            raise Refused("--blind-out and --blind-key-out must be different files")
    specs = [spec.strip() for spec in str(args.manuscripts).split(",") if spec.strip()]
    if not specs:
        raise Refused("--manuscripts is empty")
    manuscripts = resolve_manuscripts(args.corpus_dir, specs)
    return manuscripts, (args.price_input_per_1m, args.price_output_per_1m)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )


async def _run(args: argparse.Namespace) -> int:
    manuscripts, prices = _validate(args)
    if args.fake_transport:
        transport: httpx.AsyncBaseTransport = httpx.MockTransport(fake_gateway)
        model = "fake-transport"
        gateway_context: Any = _fake_environment()
        mode = "fake"
    else:
        values = _live_gateway_environment()
        transport = httpx.AsyncHTTPTransport()
        model = values["WUWATERM_OPENAI_MODEL"]
        gateway_context = _apply_gateway_environment(values)
        mode = "live"
    arm_summaries: dict[str, dict[str, Any]] = {}
    arm_runs: dict[str, list[ParagraphRun]] = {}
    stop_reason: str | None = None
    knowledge_status: dict[str, Any] = {}
    with gateway_context:
        if not llm_transport.llm_configured():
            raise Refused("no model gateway configured; refusing to run")
        recorder = UsageRecorder(transport)
        translator = SentenceTranslator(
            args.terms_db,
            llm_timeout_seconds=args.llm_timeout,
            llm_max_concurrency=1,
            llm_transport=recorder,
            en_zh_protocol=True,
            knowledge_db_path=args.knowledge_db,
        )
        # The comparison only means anything if the companion KB is really in
        # play. A revision mismatch degrades ``lexical`` to dictionary-only
        # silently inside Core, which would print two identical arms and read
        # like a real null result, so the status is captured and reported.
        status: KnowledgeBaseStatus = translator.knowledge_base_status()
        knowledge_status = {
            "available": status.available,
            "reason": status.reason,
            "knowledge_revision": status.knowledge_revision,
            "terms_db_revision": status.terms_db_revision,
        }
        try:
            # Both arms are always visited: a budget stop in ``off`` leaves
            # ``lexical`` empty and recorded as such, never silently skipped.
            for arm in ARMS:
                summary, runs, _controls, arm_stop = await evaluate_arm(
                    arm=arm,
                    manuscripts=manuscripts,
                    controls=CONTROL_CASES,
                    translator=translator,
                    recorder=recorder,
                    prices=prices,
                    max_cost_usd=args.max_cost_usd,
                )
                arm_summaries[arm] = summary
                arm_runs[arm] = runs
                stop_reason = stop_reason or arm_stop
        finally:
            await translator.aclose()
    off_runs = arm_runs.get("off", [])
    lexical_runs = arm_runs.get("lexical", [])
    blind_candidates = collect_blind_candidates(off_runs, lexical_runs)
    if args.blind_out is not None and args.blind_key_out is not None:
        packet, key = build_blind_packet(blind_candidates, seed=args.seed)
        _write_json(args.blind_out, packet)
        _write_json(args.blind_key_out, key)
    report = build_report(
        mode=mode,
        model=model,
        seed=args.seed,
        prices=prices,
        max_cost_usd=args.max_cost_usd,
        llm_timeout_seconds=args.llm_timeout,
        manuscripts=manuscripts,
        arm_summaries=arm_summaries,
        off_runs=off_runs,
        lexical_runs=lexical_runs,
        blind_cases=len(blind_candidates),
        stop_reason=stop_reason,
        knowledge_status=knowledge_status,
    )
    return _finish(args, report)


def _finish(args: argparse.Namespace, report: dict[str, Any]) -> int:
    if args.json_out is not None:
        _write_json(args.json_out, report)
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.md_out is not None:
        args.md_out.parent.mkdir(parents=True, exist_ok=True)
        args.md_out.write_text(format_markdown_report(report), encoding="utf-8")
    gates = report["gates"]
    print(
        "gates: passed={passed} control_injection_rate={rate} "
        "lock_eligible_violations={violations} stop_reason={stop}".format(
            passed=gates["passed"],
            rate=_fmt_ratio(gates["control_injection_rate"]),
            violations=gates["lock_eligible_violations"],
            stop=report["stop_reason"],
        ),
        file=sys.stderr,
    )
    if report["stop_reason"] == "budget":
        return 3
    if not gates["passed"]:
        return 4
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        # One event loop for the whole run so the translator keeps one client
        # and the latency metric measures requests, not connection setup.
        return asyncio.run(_run(args))
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
