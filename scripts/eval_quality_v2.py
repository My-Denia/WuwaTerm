#!/usr/bin/env python3
"""Quality-v2 three-arm same-model evaluation harness and frozen-corpus builder.

The harness answers one question: given the same model, the same databases and
the same source documents, does a candidate WuwaTerm build translate better
than the production build and than a strong Direct baseline? It is deliberately
offline-first: nothing here contacts a model unless ``run`` is called without
``--dry-run`` and with credentials.

Subcommands
-----------

``build-corpus``
    Build a layered corpus from local sources (de-identified channel posts,
    official bilingual game text, and a user-memory closed-loop probe set),
    split it into Dev/Holdout by family with zero leakage, and write a
    manifest with per-sample and whole-corpus SHA-256.

``run``
    Run the three arms (``direct``, ``prod``, ``candidate``) over a frozen
    corpus. The worst-case request count is computed for every document and
    every arm *before* the first request; a run that could exceed
    ``--max-requests`` exits without sending anything. ``--dry-run`` uses a
    local echo transport and needs no credentials.

``score-objective``
    Zero-LLM checks over a run: number/percentage/time retention, duplicated
    numeric qualifiers, negation-polarity asymmetry, ordinary-word false
    locks, cross-segment entity consistency, and resource/failure summaries.

``export-blind``
    Shuffle the three arms into anonymous A/B/C per document with a fixed
    seed and write packets plus a reversible key. When given ``--terms-db``,
    ``--knowledge-db`` or ``--fact-cards``, every packet carries the same
    objective official-fact card extracted from the source text, so no arm is
    favoured.

``aggregate``
    Apply the pre-registered judging rules to blind verdicts: win +1, tie 0,
    loss -1; a single failed arm scores -1, two failed arms are a 0 tie and are
    counted in each arm's failure rate; two agreeing judges are accepted, one
    win plus one tie is +/-0.5, one win plus one loss needs arbitration, and
    human arbitration is accounted separately from model arbitration. Reports
    document-equal-weight means with a 10,000-resample paired bootstrap 95%
    CI, stratified by layer and direction. With ``--annotations`` it also
    reports the problem-level human-edit burden metrics.

``score-burden``
    Aggregate problem-level human-edit burden annotations (severity, root
    cause, lookup burden, minimal edit characters, comparison outcome) per arm
    with a paired document bootstrap, including deliverable rates, must-fix
    density, net gain, destruction rate, lookup burden and cost/latency.

``score-agreement``
    Compare two independent judges' root-cause annotations: Cohen's kappa,
    paired agreement rate and a four-class divergence reconciliation table.
    Exits non-zero when kappa is below ``--min-kappa`` (default 0.6).

Privacy
-------
Real corpora and run artifacts belong in a local scratch directory, never in
this repository. Source texts are de-identified on ingest (links, mentions,
e-mail addresses and long numeric identifiers are replaced). API keys are read
into memory only and are never serialized: every result writer refuses to
write a payload containing the configured key or a key-shaped string.
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
from contextlib import ExitStack, contextmanager
import hashlib
import httpx
import inspect
import itertools
import json
import math
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

ROOT = Path(__file__).resolve().parents[1]

LAYERS = ("unseen_real", "official_bilingual", "user_memory_closed_loop")
SPLITS = ("dev", "holdout")
ARMS = ("direct", "prod", "candidate")
DIRECTIONS = ("zh->en", "en->zh")

CORPUS_SCHEMA = "eval-quality-v2-corpus-v2"
MANIFEST_SCHEMA = "eval-quality-v2-corpus-manifest-v2"
RUN_SCHEMA = "eval-quality-v2-run-v1"
RUN_SUMMARY_SCHEMA = "eval-quality-v2-run-summary-v1"
BUDGET_SCHEMA = "eval-quality-v2-budget-v1"
OBJECTIVE_SCHEMA = "eval-quality-v2-objective-v1"
BLIND_SCHEMA = "eval-quality-v2-blind-v1"
AGGREGATE_SCHEMA = "eval-quality-v2-aggregate-v1"
BURDEN_ANNOTATION_SCHEMA = "eval-quality-v2-burden-annotation-v1"
BURDEN_SCHEMA = "eval-quality-v2-burden-v1"
AGREEMENT_SCHEMA = "eval-quality-v2-agreement-v1"
FACT_CARD_SCHEMA = "eval-quality-v2-fact-card-v1"

STRATA = (
    "zh_long_article",
    "en_guide",
    "lore_commentary",
    "mechanics_analysis",
    "zh_hant_native",
    "community_slang",
    "structured_markup",
    "dialogue_narration_mix",
)
SCRIPTS = ("zh-Hans", "zh-Hant", "en")
SOURCE_PATHS = (
    "exact_lookup",
    "verbatim_reuse",
    "near_tm",
    "domain_knowledge",
    "unseen_generation",
)

SEVERITIES = ("must_fix", "polish", "resolved")
ROOT_CAUSE_CLASSES = (
    "official_name",
    "semantic_mechanics",
    "relation_identity",
    "attribution_reference",
    "faithfulness",
    "structure_tag",
)
COMPARISON_OUTCOMES = ("improved", "broken_regression", "unchanged", "new_error")
DIVERGENCE_CATEGORIES = (
    "counting_unit_or_dedupe",
    "severity_threshold",
    "official_fact_check_difference",
    "true_disagreement",
)
OFFICIAL_FACT_CLASSES = ("official_name", "attribution_reference")
DEFAULT_MIN_KAPPA = 0.6
_DIVERGENCE_ALIASES = {
    "counting_unit": "counting_unit_or_dedupe",
    "counting_unit_dedupe": "counting_unit_or_dedupe",
    "dedupe": "counting_unit_or_dedupe",
    "severity": "severity_threshold",
    "official_fact_check": "official_fact_check_difference",
    "official_facts": "official_fact_check_difference",
    "true": "true_disagreement",
}


def _normalize_divergence_category(value: Any, where: str) -> str:
    category = str(value or "").strip()
    category = _DIVERGENCE_ALIASES.get(category, category)
    if category not in DIVERGENCE_CATEGORIES:
        raise EvalError(
            f"{where}: divergence category {category!r} must be one of {DIVERGENCE_CATEGORIES}"
        )
    return category

SHINGLE_SIZE = 12
DEFAULT_SEED = 20261214
DEFAULT_MAX_REQUESTS = 400
DEFAULT_JUDGES = 2

# Frozen Direct baseline prompt. It carries the domain register and the
# invariants but no dictionary, KB, anchor, memory or repair: the point of the
# arm is what one strong prompt can do alone.
DIRECT_SYSTEM_PROMPT = (
    "You are a professional Wuthering Waves game translator. Translate the user "
    "text naturally into the requested target language. This is a game context: "
    "keep official names and invented terms consistent, and preserve every number, "
    "multiplier, percentage, timestamp, version string, negation and logical "
    "relation exactly. Keep the original formatting: line breaks, list markers, "
    "inline tags and placeholders verbatim. Output only the translation, with no "
    "notes, no explanation and no added text."
)


class EvalError(RuntimeError):
    """A configuration or integrity failure that must stop the command."""


class BudgetExceededError(EvalError):
    """Raised before any request when the worst-case bound exceeds the budget."""


class SecretLeakError(EvalError):
    """Raised when a payload about to be written contains a credential."""


# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _atomic_write_text(path: Path, text: str) -> None:
    """Write through a sibling temp file so a refused or failed write leaves
    no partial result behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def write_json(path: Path, value: Any) -> None:
    # Every write entry point checks first: a credential or key-shaped string
    # must never reach disk, including temporary job files of a worker.
    assert_no_secret(value)
    _atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2, sort_keys=False) + "\n")


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    count = 0
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            for row in rows:
                # Validate before the row (and the file) can land.
                assert_no_secret(row)
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
                count += 1
        temporary.replace(path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return count


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise EvalError(f"missing JSONL file: {path}")
    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, 1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise EvalError(f"{path}:{line_no}: invalid JSON ({exc})") from exc
            if not isinstance(row, dict):
                raise EvalError(f"{path}:{line_no}: expected an object")
            rows.append(row)
    return rows


def non_empty_scalars(text: str) -> int:
    """Count Unicode scalars that are not whitespace (Python str indices)."""
    return sum(1 for char in text if not char.isspace())


def _normalized(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


_MARKUP_RE = re.compile(r"<[^<>]{1,60}>|\{[0-9]+\}|__[A-Z][A-Z0-9_]*__")


def shingles(text: str, size: int = SHINGLE_SIZE) -> set[str]:
    """Character shingles of the prose, with markup and placeholders removed.

    Textmap entries repeat color tags and ``{0}`` placeholders verbatim; left
    in, one tag would union every document into one family component and
    destroy the Dev/Holdout split.
    """
    normalized = _normalized(_MARKUP_RE.sub(" ", text))
    normalized = _normalized(normalized)
    if len(normalized) <= size:
        return {normalized} if normalized else set()
    return {normalized[i : i + size] for i in range(len(normalized) - size + 1)}


def _cjk_ratio(text: str) -> float:
    cjk = sum(1 for char in text if "\u4e00" <= char <= "\u9fff")
    letters = sum(1 for char in text if char.isalpha())
    return cjk / letters if letters else 0.0


def direction_of(text: str) -> str:
    return "zh->en" if _cjk_ratio(text) >= 0.2 else "en->zh"


def source_overlap_band(count: int) -> str:
    if count <= 0:
        return "none"
    if count <= 2:
        return "low"
    if count <= 9:
        return "medium"
    return "high"


# Traditional-only characters that survive inside game prose. A single marker
# in a long Simplified article does not flip the script; the ratio keeps one
# stray character from mislabelling a whole document, while a short Traditional
# heading ("鸣潮" -> "鳴潮") still does.
_TRADITIONAL_MARKERS = frozenset(
    "們這個說時會後裡發現對與為國學體覺聲鳴長離來還過進開關無難變轉動"
    "務問飛風龍點戰擊殺傷數屬隊強裝備獲獎勵詳請見頁選擇確認設顯圖標"
    "記錄資庫網連線載儲刪結語簡灣"
)


def script_of(text: str) -> str:
    """Classify text as ``zh-Hans``, ``zh-Hant`` or ``en``.

    The label is a heuristic marker count, not a full script detector: it is
    used to stratify corpora and never to decide a translation request.
    """
    if _cjk_ratio(text) < 0.2:
        return "en"
    cjk = [char for char in text if "\u4e00" <= char <= "\u9fff"]
    if not cjk:
        return "en"
    traditional = sum(1 for char in cjk if char in _TRADITIONAL_MARKERS)
    if traditional >= 1 and (traditional >= 2 or traditional / len(cjk) >= 0.05):
        return "zh-Hant"
    return "zh-Hans"


_GUIDE_RE = re.compile(
    r"(?i)\b(?:guide|tutorial|how\s+to|walkthrough|announcement|maintenance|patch\s+notes|event)\b"
    r"|公告|指南|攻略|教程|活动|版本更新"
)
_MECHANICS_RE = re.compile(
    r"(?i)\b(?:damage|dmg|multiplier|cooldown|resonance|skill|rotation|stack|buff|debuff|crit|atk|def|hp)\b"
    r"|伤害|倍率|冷却|共鸣|技能|属性|数值|配队|连招|词条|命座"
)
_LORE_RE = re.compile(
    r"(?i)\b(?:lore|story|history|biography|legend|chronicle|character\s+profile)\b"
    r"|剧情|背景|故事|传说|人物|传记|纪传"
)
_SLANG_RE = re.compile(
    r"(?i)\b(?:dps|t0|t1|s0r1|meta|f2p|p2w|waifu|build)\b"
    r"|[0-9]+\+[0-9]+|配队|强度|抽卡|版本|队伍|毕业|平民|氪|肝"
)
_MARKUP_STRUCT_RE = re.compile(r"(?m)^\s*(?:#{1,6}\s|[-*+]\s|\d+\.\s|\||>)")
_DIALOGUE_RE = re.compile(r"(?m)^\s*[^\s:：]{1,30}[:：]")


def classify_strata(sample: dict[str, Any]) -> list[str]:
    """Return the additive strata labels that apply to one corpus sample.

    The eight labels are facets, not an exclusive partition: a Traditional
    Chinese mechanics post can carry both ``zh_hant_native`` and
    ``mechanics_analysis``, while ``en_guide`` is reserved for English
    guide/announcement sources.
    """
    source = str(sample.get("source") or "")
    text_class = str(sample.get("text_class") or "")
    script = script_of(source)
    labels: set[str] = set()
    if script.startswith("zh") and (
        bool(sample.get("is_long_document"))
        or len(source) >= 2000
        or text_class == "channel_long_post"
    ):
        labels.add("zh_long_article")
    if script == "en" and (_GUIDE_RE.search(source) or text_class == "announcement_rules"):
        labels.add("en_guide")
    if text_class in {"story_dialogue", "lore_commentary"} or _LORE_RE.search(source):
        labels.add("lore_commentary")
    if text_class == "skill_numbers_negation" or _MECHANICS_RE.search(source):
        labels.add("mechanics_analysis")
    if script == "zh-Hant":
        labels.add("zh_hant_native")
    if text_class == "channel_community" or _SLANG_RE.search(source):
        labels.add("community_slang")
    if _MARKUP_RE.search(source) or _MARKUP_STRUCT_RE.search(source):
        labels.add("structured_markup")
    if text_class == "story_dialogue" or _DIALOGUE_RE.search(source):
        labels.add("dialogue_narration_mix")
    return sorted(labels)


def _near_duplicate_digests(samples: Sequence[dict[str, Any]]) -> set[str]:
    """Source SHA-256 values that have a near-duplicate with different text.

    Exact-source reuse is tracked separately (``verbatim_reuse``), so two
    samples with the same digest do not make each other ``near_tm``.
    """
    shingles_by_digest: dict[str, set[str]] = defaultdict(set)
    for sample in samples:
        digest = str(sample.get("sha256") or sha256_text(str(sample.get("source") or "")))
        shingles_by_digest[digest] |= shingles(str(sample.get("source") or ""))
    owners: dict[str, list[str]] = defaultdict(list)
    for digest, values in shingles_by_digest.items():
        for value in values:
            owners[value].append(digest)
    shared: Counter[tuple[str, str]] = Counter()
    for digests in owners.values():
        if len(digests) < 2 or len(digests) > _FAMILY_COMMON_SHINGLE_CAP:
            continue
        for left_index, left in enumerate(digests):
            for right in digests[left_index + 1 :]:
                key = (left, right) if left < right else (right, left)
                shared[key] += 1
    near: set[str] = set()
    for (left, right), count in shared.items():
        smaller = min(len(shingles_by_digest[left]), len(shingles_by_digest[right]))
        if count >= _FAMILY_SHARED_SHINGLE_THRESHOLD or (
            smaller and count / smaller >= _FAMILY_CONTAINMENT_THRESHOLD
        ):
            near.update((left, right))
    return near


def assign_sample_metadata(samples: list[dict[str, Any]]) -> None:
    """Attach script, stratum labels and the five source-path classes.

    Ordering for ``source_path``: exact source reuse by a memory probe, then an
    exact dictionary lookup hit, then an approximate TM neighbour, then a
    knowledge-base surface hit, and finally truly unseen generation.
    """
    near = _near_duplicate_digests(samples)
    digests_by_layer: dict[str, set[str]] = defaultdict(set)
    for sample in samples:
        digests_by_layer[str(sample.get("layer") or "")].add(
            str(sample.get("sha256") or sha256_text(str(sample.get("source") or "")))
        )
    for sample in samples:
        source = str(sample.get("source") or "")
        digest = str(sample.get("sha256") or sha256_text(source))
        sample["script"] = script_of(source)
        sample["strata"] = classify_strata(sample)
        overlap = sample.get("source_overlap") or {}
        layer = str(sample.get("layer") or "")
        reused_elsewhere = any(
            digest in digests and other_layer != layer
            for other_layer, digests in digests_by_layer.items()
        )
        is_memory_probe = layer == "user_memory_closed_loop" or bool(sample.get("official_reference"))
        if is_memory_probe and reused_elsewhere:
            source_path = "verbatim_reuse"
        elif int(overlap.get("terms_db") or 0) > 0 or bool(sample.get("expected_terms")):
            source_path = "exact_lookup"
        elif digest in near:
            source_path = "near_tm"
        elif int(overlap.get("knowledge_db") or 0) > 0:
            source_path = "domain_knowledge"
        else:
            source_path = "unseen_generation"
        sample["source_path"] = source_path


# Every field that changes what an arm is asked to translate. Ids, split and
# the derived source hash are not inputs; everything here is.
_SAMPLE_INPUT_FIELDS = (
    "layer",
    "direction",
    "source",
    "reference",
    "text_class",
    "family",
    "split_group",
    "is_long_document",
    "source_overlap",
    "expected_terms",
    "forbidden_game_terms",
    "expected_pairs_kind",
    "user_glossary_references",
    "memory_references",
    "entity_profiles",
    "official_reference",
    "custom_reference",
    "conflict",
    "notes",
)


def sample_input_digest(doc: dict[str, Any]) -> str:
    """SHA-256 of the normalized sample input, not just its source text.

    Direction, layer, glossary, memory and profile fields all change the
    request, so a manifest that pins only the source could be edited into a
    different experiment without detection. Derived metadata (strata, script,
    source path) is included when present; older samples without it keep the
    original digest.
    """
    payload: dict[str, Any] = {"schema": CORPUS_SCHEMA, "split": doc.get("split")}
    for name in _SAMPLE_INPUT_FIELDS:
        payload[name] = doc.get(name)
    for name in ("strata", "script", "source_path"):
        if doc.get(name) is not None:
            payload[name] = doc.get(name)
    return sha256_text(canonical_json(payload))


# ---------------------------------------------------------------------------
# Credentials: in memory only, never serialized
# ---------------------------------------------------------------------------


class Secret:
    """A credential that cannot leak through repr/str/JSON by accident."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value or ""

    def __repr__(self) -> str:
        return "Secret(<redacted>)"

    __str__ = __repr__

    def __bool__(self) -> bool:
        return bool(self._value)

    def reveal(self) -> str:
        return self._value


_SECRET_SHAPES = (
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{8,}"),
)
# Every credential resolved in this process, so a later writer can refuse it
# even when the caller forgot to pass it. Values stay in memory only.
_SECRET_REGISTRY: list[Secret] = []


def register_secret(secret: Secret | None) -> None:
    if secret and all(existing is not secret for existing in _SECRET_REGISTRY):
        _SECRET_REGISTRY.append(secret)


def assert_no_secret(payload: Any, secrets: Sequence[Secret | str] = ()) -> None:
    """Fail closed if ``payload`` carries a credential or a key-shaped string."""
    text = payload if isinstance(payload, str) else canonical_json(payload)
    for secret in (*secrets, *_SECRET_REGISTRY):
        value = secret.reveal() if isinstance(secret, Secret) else str(secret)
        if value and value in text:
            raise SecretLeakError("refusing to write a payload containing the API key")
    for pattern in _SECRET_SHAPES:
        if pattern.search(text):
            raise SecretLeakError("refusing to write a payload containing a key-shaped string")


@dataclass(frozen=True)
class ModelConfig:
    """Resolved OpenAI-compatible endpoint. ``api_key`` never serializes."""

    base_url: str
    model: str
    api_key: Secret = field(default_factory=lambda: Secret(""), repr=False)
    provider: str = "opencode-go-2"

    def public(self) -> dict[str, str]:
        return {
            "provider": self.provider,
            "base_url": self.base_url,
            "model": self.model,
            "api_key": "<redacted>",
        }


@contextmanager
def _scoped_env(name: str, value: str | None):
    """Set one environment variable for a block, restoring it afterwards."""
    if value is None:
        yield
        return
    previous = os.environ.get(name)
    os.environ[name] = value
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = previous


def _scoped_llm_env(model_config: ModelConfig):
    """Expose the endpoint to wuwaterm for one run; the key stays in memory."""
    stack = ExitStack()
    stack.enter_context(_scoped_env("WUWATERM_OPENAI_BASE_URL", model_config.base_url))
    stack.enter_context(_scoped_env("WUWATERM_OPENAI_MODEL", model_config.model))
    if model_config.api_key:
        stack.enter_context(_scoped_env("WUWATERM_OPENAI_API_KEY", model_config.api_key.reveal()))
    # The three arms are pinned to thinking=disabled in both directions.
    stack.enter_context(_scoped_env("WUWATERM_TRANSLATION_THINKING_ZH_EN", "disabled"))
    stack.enter_context(_scoped_env("WUWATERM_TRANSLATION_THINKING_EN_ZH", "disabled"))
    return stack


def _read_json_if_present(path: Path | None) -> Any:
    if path is None or not path.is_file():
        return None
    try:
        return read_json(path)
    except (OSError, json.JSONDecodeError) as exc:
        raise EvalError(f"cannot read {path}: {exc}") from exc


def resolve_model_config(
    *,
    provider: str = "opencode-go-2",
    models_json: Path | None = None,
    auth_json: Path | None = None,
    environ: dict[str, str] | None = None,
) -> ModelConfig:
    """Resolve base URL, model id and key without ever echoing the key.

    Priority: ``WUWATERM_OPENAI_*`` environment variables, then the Pi
    provider registry (``models.json`` for the endpoint, ``auth.json`` for the
    key). A missing value is an error that names the field, never a guess.
    """
    env = os.environ if environ is None else environ
    models = _read_json_if_present(models_json)
    auth = _read_json_if_present(auth_json)
    provider_entry: dict[str, Any] = {}
    if isinstance(models, dict):
        providers = models.get("providers")
        if isinstance(providers, dict) and isinstance(providers.get(provider), dict):
            provider_entry = providers[provider]

    base_url = (env.get("WUWATERM_OPENAI_BASE_URL") or provider_entry.get("baseUrl") or "").strip()
    model = (env.get("WUWATERM_OPENAI_MODEL") or "").strip()
    if not model:
        model_entries = provider_entry.get("models")
        if isinstance(model_entries, list) and model_entries:
            first = model_entries[0]
            if isinstance(first, dict):
                model = str(first.get("id") or "")
    api_key = (env.get("WUWATERM_OPENAI_API_KEY") or "").strip()
    if not api_key and isinstance(auth, dict):
        auth_entry = auth.get(provider)
        if isinstance(auth_entry, dict):
            api_key = str(auth_entry.get("key") or "")
    if not base_url:
        raise EvalError(
            f"no base URL for provider {provider!r}: set WUWATERM_OPENAI_BASE_URL "
            "or configure it in models.json"
        )
    if not model:
        raise EvalError(
            f"no model id for provider {provider!r}: set WUWATERM_OPENAI_MODEL "
            "or configure it in models.json"
        )
    secret = Secret(api_key)
    register_secret(secret)
    return ModelConfig(base_url=base_url, model=model, api_key=secret, provider=provider)


# ---------------------------------------------------------------------------
# Corpus construction
# ---------------------------------------------------------------------------

_URL_RE = re.compile(r"(?:https?://|www\.|t\.me/)\S+", re.IGNORECASE)
_MENTION_RE = re.compile(r"@[A-Za-z0-9_]{2,}")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
# Numeric boundaries, not word boundaries: a digit run beside a CJK
# character is still an identifier (\b does not fire between 号 and 1).
_LONG_ID_RE = re.compile(r"(?<!\d)\d{7,}(?!\d)")
_INVITE_RE = re.compile(r"\b(?:t\.me|telegram\.me)/\+?\S+", re.IGNORECASE)


def deidentify(text: str) -> str:
    """Replace links, mentions, e-mails and long numeric ids with placeholders."""
    text = _INVITE_RE.sub("[链接]", text)
    text = _URL_RE.sub("[链接]", text)
    text = _EMAIL_RE.sub("[邮箱]", text)
    text = _MENTION_RE.sub("[用户]", text)
    text = _LONG_ID_RE.sub("[ID]", text)
    return re.sub(r"[ \t]+\n", "\n", text).strip()


def _contains_private_identifier(text: str) -> bool:
    return bool(
        _URL_RE.search(text)
        or _MENTION_RE.search(text)
        or _EMAIL_RE.search(text)
        or _LONG_ID_RE.search(text)
    )


@dataclass
class CorpusSources:
    """Local inputs for ``build-corpus``. Every path is explicit: the public
    repository never hardcodes a private checkout location."""

    channel_posts: Path | None = None
    channel_db_dir: Path | None = None
    textmaps: Path | None = None
    old_fixture: Path | None = None
    seed: int = DEFAULT_SEED
    max_official: int = 96
    max_long: int = 12
    max_channel: int = 64


_TEXTMAP_PLAN: dict[str, tuple[str, ...]] = {
    "announcement_rules": (
        "activity/Activity.json",
        "mail/Mail.json",
        "guide_new/GuideTutorialPage.json",
        "infodisplay/InfoDisplay.json",
        "hot_patch/HotPatchText.json",
        "loadingtips/LoadingTipsText.json",
        "help/HelpText.json",
    ),
    "skill_numbers_negation": (
        "phantom/PhantomSkill.json",
        "weapon/WeaponConf.json",
        "monster_Info/MonsterInfo.json",
        "role_reson/RoleResonance.json",
        "element_info/ElementalReaction.json",
        "skill/SkillDescription.json",
        "skillTree/RoleSkillTreeDesc.json",
    ),
    "story_dialogue": (
        "multi_text_1sthalf/MultiText.json",
        "multi_text_2ndhalf/MultiText.json",
        "subtitle_text/SubtitleText.json",
        "flow_text/FlowText.json",
        "speaker/Speaker.json",
        "favor/FavorWord.json",
        "quest_chapter/QuestChapter.json",
        "cgVideo/VideoCaption.json",
    ),
}
_LONG_TEXTMAP_FILES = (
    "multi_text_1sthalf/MultiText.json",
    "multi_text_2ndhalf/MultiText.json",
    "multi_text/MultiText.json",
    "flow_text/FlowText.json",
)


def _read_term_surfaces(terms_db: Path | None) -> tuple[list[tuple[str, str, str]], set[str]]:
    """Return ``(zh, en, category)`` rows and the set of lockable surfaces."""
    if terms_db is None or not terms_db.is_file():
        return [], set()
    try:
        import sqlite3

        connection = sqlite3.connect(f"file:{terms_db}?mode=ro", uri=True)
        try:
            rows = connection.execute(
                "SELECT zh, en, category FROM terms WHERE zh IS NOT NULL AND en IS NOT NULL"
            ).fetchall()
        finally:
            connection.close()
    except Exception as exc:  # sqlite errors carry no secret; report the path
        raise EvalError(f"cannot read terms database {terms_db}: {exc}") from exc
    pairs = [(str(zh), str(en), str(cat or "")) for zh, en, cat in rows if zh and en]
    surfaces = {zh for zh, _, _ in pairs} | {en for _, en, _ in pairs}
    return pairs, surfaces


def _read_kb_surfaces(knowledge_db: Path | None) -> set[str]:
    if knowledge_db is None or not knowledge_db.is_file():
        return set()
    try:
        import sqlite3

        connection = sqlite3.connect(f"file:{knowledge_db}?mode=ro", uri=True)
        try:
            surfaces: set[str] = set()
            for table, columns in (
                ("kb_entities", ("zh", "en")),
                ("kb_aliases", ("surface",)),
            ):
                try:
                    names = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
                    present = [name for name in columns if name in names]
                    if not present:
                        continue
                    query = f"SELECT {', '.join(present)} FROM {table}"
                    for row in connection.execute(query):
                        surfaces.update(str(value) for value in row if value)
                except Exception:
                    continue
            return surfaces
        finally:
            connection.close()
    except Exception as exc:
        raise EvalError(f"cannot read knowledge database {knowledge_db}: {exc}") from exc


def _count_surfaces(text: str, surfaces: Iterable[str]) -> int:
    """Count distinct known surfaces present, without scanning the whole
    dictionary against the text: enumerate the text's n-grams instead."""
    surface_list = [surface for surface in surfaces if surface]
    cjk = {surface for surface in surface_list if not surface.isascii()}
    ascii_surfaces = {surface.lower() for surface in surface_list if surface.isascii()}
    found: set[str] = set()
    if cjk:
        max_len = min(24, max(len(surface) for surface in cjk))
        for start in range(len(text)):
            for end in range(start + 2, min(len(text), start + max_len) + 1):
                chunk = text[start:end]
                if chunk in cjk:
                    found.add(chunk)
    if ascii_surfaces:
        words = re.findall(r"[A-Za-z0-9']+", text.lower())
        for size in range(1, 5):
            for start in range(len(words) - size + 1):
                chunk = " ".join(words[start : start + size])
                if chunk in ascii_surfaces:
                    found.add(chunk)
    return len(found)


def _overlap(source: str, terms: Sequence[tuple[str, str, str]], kb_surfaces: Iterable[str]) -> dict[str, Any]:
    term_surfaces = {zh for zh, _, _ in terms} | {en for _, en, _ in terms}
    terms_hits = _count_surfaces(source, term_surfaces)
    kb_hits = _count_surfaces(source, kb_surfaces)
    return {
        "terms_db": terms_hits,
        "knowledge_db": kb_hits,
        "band": source_overlap_band(max(terms_hits, kb_hits)),
    }


def _expected_pairs(source: str, reference: str, terms: Sequence[tuple[str, str, str]]) -> list[dict[str, str]]:
    """Dictionary pairs whose two sides land on the two texts."""
    pairs: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for zh, en, category in terms:
        if (zh, en) in seen:
            continue
        if (zh in source and en in reference) or (en in source and zh in reference):
            seen.add((zh, en))
            pairs.append({"source": zh if zh in source else en, "target": en if zh in source else zh, "category": category})
        if len(pairs) >= 16:
            break
    return pairs


def _old_fixture_sources(path: Path | None) -> list[str]:
    if path is None or not path.is_file():
        return []
    raw = read_json(path)
    items = raw.get("samples") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    return [str(item.get("source") or "") for item in items if isinstance(item, dict) and item.get("source")]


def _old_fixture_shingles(path: Path | None) -> list[set[str]]:
    return [shingles(source) for source in _old_fixture_sources(path) if source]


def _near_duplicate(left: set[str], right: set[str]) -> bool:
    if not left or not right:
        return False
    shared = len(left & right)
    smaller = min(len(left), len(right))
    return shared >= _FAMILY_SHARED_SHINGLE_THRESHOLD or (
        smaller > 0 and shared / smaller >= _FAMILY_CONTAINMENT_THRESHOLD
    )


def _overlaps_old(text: str, old_sets: Sequence[set[str]]) -> bool:
    values = shingles(text)
    return any(_near_duplicate(values, old) for old in old_sets)


def _classify_channel(text: str) -> str:
    if len(text) >= 800:
        return "channel_long_post"
    if re.search(r"公告|活动|版本|更新|announcement|event|update|maintenance", text, re.IGNORECASE):
        return "channel_announcement"
    return "channel_community"


def _channel_samples(
    sources: CorpusSources,
    terms: Sequence[tuple[str, str, str]],
    kb_surfaces: Iterable[str],
    old_shingles: Sequence[set[str]],
) -> tuple[list[dict[str, Any]], int]:
    if sources.channel_posts is None or not sources.channel_posts.is_file():
        return [], 0
    rows = read_jsonl(sources.channel_posts)
    samples: list[dict[str, Any]] = []
    skipped = 0
    for row in rows:
        text = deidentify(str(row.get("text") or ""))
        if len(text) < 40 or text.lower() == "channel created":
            skipped += 1
            continue
        if _contains_private_identifier(text):
            skipped += 1
            continue
        if _overlaps_old(text, old_shingles):
            skipped += 1
            continue
        # The raw post id is an external identifier; keep a stable hash only.
        identity = str(row.get("post_id") or sha256_text(text))
        family = f"channel-post:{sha256_text(identity)[:12]}"
        samples.append(
            {
                "layer": "unseen_real",
                "direction": direction_of(text),
                "source": text,
                "reference": None,
                "text_class": _classify_channel(text),
                "family": family,
                "is_long_document": len(text) > 2000,
                "source_overlap": _overlap(text, terms, kb_surfaces),
                "expected_terms": [],
                "forbidden_game_terms": [],
                "expected_pairs_kind": "dictionary_surface",
                "notes": "de-identified real channel post",
            }
        )
        if len(samples) >= sources.max_channel:
            break
    return samples, skipped


_NEGATIVE_CONTROLS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("echo", "The echo of footsteps faded down the empty corridor.", ("声骸",)),
    ("encore", "The encore broadcast of the interview drew a larger audience.", ("安可",)),
    ("core", "She cut away the apple core and sliced the rest.", ("核心",)),
    ("forte", "Chess has never been his forte; he plays for fun.", ("共鸣回路",)),
    ("intro", "The intro of the podcast is shorter than the episode.", ("变奏技能",)),
    ("outro", "The outro music played while the credits rolled.", ("延奏技能",)),
    ("tuner", "He used a tuner to bring the guitar back into pitch.", ("调谐器",)),
    ("resonance", "The doctor ordered a magnetic resonance scan of her knee.", ("共鸣",)),
    ("variation", "The second draft is just a variation on the first theme.", ("奇幻变奏",)),
    ("liberation", "The liberation of the city was celebrated for a week.", ("共鸣解放",)),
)


def _negative_controls() -> list[dict[str, Any]]:
    samples = []
    for index, (token, sentence, forbidden) in enumerate(_NEGATIVE_CONTROLS, 1):
        samples.append(
            {
                "layer": "unseen_real",
                "direction": "en->zh",
                "source": sentence,
                "reference": None,
                "text_class": "ordinary_word_negative",
                "family": f"negative-control:{token}",
                "is_long_document": False,
                "source_overlap": {"terms_db": 0, "knowledge_db": 0, "band": "none"},
                "expected_terms": [],
                "forbidden_game_terms": list(forbidden),
                "expected_pairs_kind": "none",
                "notes": f"ordinary-word anti-false-lock control: {token!r}",
            }
        )
    return samples


def _load_textmap_rows(path: Path) -> list[tuple[str, str]]:
    """Return ordered ``(id, content)`` rows of one textmap file."""
    data = read_json(path)
    if not isinstance(data, list):
        raise EvalError(f"{path}: expected a list of {{Id, Content}} rows")
    rows: list[tuple[str, str]] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        rows.append((str(entry.get("Id")), str(entry.get("Content") or "")))
    return rows


def _textmap_entries(textmaps: Path, rel: str) -> list[tuple[str, str, str]]:
    en_path, zh_path = textmaps / "en" / rel, textmaps / "zh-Hans" / rel
    if not en_path.is_file() or not zh_path.is_file():
        return []
    en_rows = _load_textmap_rows(en_path)
    zh_rows = _load_textmap_rows(zh_path)
    zh_map = dict(zh_rows)
    entries: list[tuple[str, str, str]] = []
    for key, en_text in en_rows:
        zh_text = zh_map.get(key, "")
        en_text, zh_text = en_text.strip(), zh_text.strip()
        if en_text and zh_text:
            entries.append((key, en_text, zh_text))
    return entries


def _textmap_class(rel: str) -> str:
    for text_class, files in _TEXTMAP_PLAN.items():
        if rel in files:
            return text_class
    return "general"


def _family_for_textmap(rel: str, key: str) -> str:
    stem = Path(rel).stem
    parts = re.split(r"[_\-.]", key)
    group = "_".join(parts[:2]) if len(parts) >= 2 else key
    if group.isdigit():
        group = f"bucket-{int(group) // 200}"
    return f"textmap:{stem}:{group}"


def _official_samples(
    sources: CorpusSources,
    terms: Sequence[tuple[str, str, str]],
    kb_surfaces: Iterable[str],
    old_shingles: Sequence[set[str]],
) -> list[dict[str, Any]]:
    if sources.textmaps is None or not sources.textmaps.is_dir():
        return []
    per_class_cap = max(1, math.ceil(sources.max_official / len(_TEXTMAP_PLAN)))
    pools: dict[str, list[tuple[str, str, str, str]]] = {text_class: [] for text_class in _TEXTMAP_PLAN}
    seen_hashes: set[str] = set()
    for text_class, files in _TEXTMAP_PLAN.items():
        for rel in files:
            if len(pools[text_class]) >= per_class_cap:
                break
            for key, en_text, zh_text in _textmap_entries(sources.textmaps, rel):
                if len(pools[text_class]) >= per_class_cap:
                    break
                if not (12 <= len(en_text) <= 1200 and 12 <= len(zh_text) <= 1200):
                    continue
                digest = sha256_text(en_text)
                if digest in seen_hashes:
                    continue
                if _overlaps_old(en_text, old_shingles) or _overlaps_old(zh_text, old_shingles):
                    continue
                seen_hashes.add(digest)
                pools[text_class].append((rel, key, en_text, zh_text))
    samples: list[dict[str, Any]] = []
    index = 0
    while len(samples) < sources.max_official and any(pools.values()):
        for text_class in _TEXTMAP_PLAN:
            if not pools[text_class] or len(samples) >= sources.max_official:
                continue
            rel, key, en_text, zh_text = pools[text_class].pop(0)
            direction = "en->zh" if index % 10 < 7 else "zh->en"
            source, reference = (en_text, zh_text) if direction == "en->zh" else (zh_text, en_text)
            if not 12 <= len(source) <= 1200:
                # The other direction still fits the same aligned pair.
                direction = "zh->en" if direction == "en->zh" else "en->zh"
                source, reference = (en_text, zh_text) if direction == "en->zh" else (zh_text, en_text)
            if not 12 <= len(source) <= 1200:
                continue
            index += 1
            samples.append(
                {
                    "layer": "official_bilingual",
                    "direction": direction,
                    "source": source,
                    "reference": reference,
                    "text_class": text_class,
                    "family": _family_for_textmap(rel, key),
                    "split_group": f"textmap:{rel}",
                    "is_long_document": False,
                    "source_overlap": _overlap(source, terms, kb_surfaces),
                    "expected_terms": _expected_pairs(source, reference, terms),
                    "forbidden_game_terms": [],
                    "expected_pairs_kind": "reference",
                    "notes": f"official bilingual {rel} id={key}",
                }
            )
    samples.extend(_official_long_documents(sources, terms, kb_surfaces, old_shingles, seen_hashes))
    return samples


def _official_long_documents(
    sources: CorpusSources,
    terms: Sequence[tuple[str, str, str]],
    kb_surfaces: Iterable[str],
    old_shingles: Sequence[set[str]],
    seen_hashes: set[str],
) -> list[dict[str, Any]]:
    if sources.textmaps is None or sources.max_long <= 0:
        return []
    long_samples: list[dict[str, Any]] = []
    for rel in _LONG_TEXTMAP_FILES:
        if len(long_samples) >= sources.max_long:
            break
        entries = _textmap_entries(sources.textmaps, rel)
        if not entries:
            continue
        chunk: list[tuple[str, str, str]] = []
        chunk_chars = 0
        family_index = 0

        def fit(entries: Sequence[tuple[str, str, str]], direction: str) -> tuple[str, str, int] | None:
            """Longest prefix within 4,000 scalars; None below 1,500."""
            working = list(entries)
            while working:
                source = "\n\n".join(item[1] if direction == "en->zh" else item[2] for item in working)
                if len(source) <= 4000:
                    if len(source) < 1500:
                        return None
                    reference = "\n\n".join(item[2] if direction == "en->zh" else item[1] for item in working)
                    return source, reference, len(working)
                working.pop()
            return None

        for key, en_text, zh_text in entries[:4000]:
            chunk.append((key, en_text, zh_text))
            chunk_chars += min(len(en_text), len(zh_text)) + 2
            if chunk_chars < 1500:
                continue
            # Alternate the direction per long document so the layer is not
            # one-directional just because one file supplied every manuscript.
            direction = "en->zh" if len(long_samples) % 2 == 0 else "zh->en"
            fitted = fit(chunk, direction)
            if fitted is None:
                direction = "zh->en" if direction == "en->zh" else "en->zh"
                fitted = fit(chunk, direction)
            if fitted is not None:
                joined_source, joined_reference, used = fitted
                digest = sha256_text(joined_source)
                if digest not in seen_hashes and not _overlaps_old(joined_source, old_shingles):
                    seen_hashes.add(digest)
                    family_index += 1
                    long_samples.append(
                        {
                            "layer": "official_bilingual",
                            "direction": direction,
                            "source": joined_source,
                            "reference": joined_reference,
                            "text_class": _textmap_class(rel),
                            "family": f"textmap:{Path(rel).stem}:long-{family_index}",
                            "split_group": f"textmap:{rel}",
                            "is_long_document": True,
                            "source_overlap": _overlap(joined_source, terms, kb_surfaces),
                            "expected_terms": _expected_pairs(joined_source, joined_reference, terms),
                            "forbidden_game_terms": [],
                            "expected_pairs_kind": "reference",
                            "notes": f"official bilingual long manuscript {rel} ({used} entries)",
                        }
                    )
                    chunk, chunk_chars = [], 0
                    if len(long_samples) >= sources.max_long:
                        break
                    continue
            if chunk_chars > 4000:
                chunk, chunk_chars = [], 0
    return long_samples


_MEMORY_OVERRIDES: tuple[tuple[str, str, str, str], ...] = (
    ("漂泊者", "Rover", "Wanderer", "漂泊客"),
    ("今汐", "Jinhsi", "Jinxi", "今夕"),
    ("声骸", "Echo", "Phantom Core", "幻核"),
    ("共鸣解放", "Resonance Liberation", "Ultimate", "终式"),
    ("星声", "Astrite", "Stellarite", "星晶"),
    ("黑海岸", "The Black Shores", "Blackshore", "黑海岸线"),
    ("贝币", "Shell Credit", "Shell Coin", "贝壳币"),
    ("今州", "Jinzhou", "Jinzou", "今洲"),
)


def _custom_target(official_target: str) -> str:
    """A plausible owner preference in the target language."""
    for zh, en, custom_en, custom_zh in _MEMORY_OVERRIDES:
        if official_target in (zh, en):
            return custom_en if official_target == en else custom_zh
    return f"{official_target} (custom)" if official_target.isascii() else f"{official_target}（自定义）"


def _memory_samples(
    official: Sequence[dict[str, Any]],
    seed: int,
) -> list[dict[str, Any]]:
    """Ten closed-loop probes: user glossary, confirmed memory, entity profile,
    and glossary-versus-official conflicts, kept out of the blank baseline."""
    # The pair already encodes the sample's own direction (source surface from
    # the source text, target from the reference), so a probe inherits both
    # instead of inventing a direction the text was not written in.
    pool: dict[str, list[tuple[dict[str, Any], dict[str, str]]]] = {"zh->en": [], "en->zh": []}
    for sample in official:
        for pair in sample.get("expected_terms") or []:
            if _present(str(pair["source"]), str(sample["source"])):
                pool.setdefault(str(sample["direction"]), []).append((sample, pair))
                break
    if not any(pool.values()):
        return []
    rng = random.Random(f"{seed}:memory")
    for rows in pool.values():
        rng.shuffle(rows)
    cases = (
        "glossary_preferred",
        "glossary_conflict",
        "memory_confirmed",
        "entity_profile",
        "glossary_conflict",
        "glossary_preferred",
        "memory_confirmed",
        "entity_profile",
        "glossary_conflict",
        "memory_confirmed",
    )
    samples: list[dict[str, Any]] = []
    used: Counter[str] = Counter()
    for index, case in enumerate(cases):
        wanted = "zh->en" if index % 2 == 0 else "en->zh"
        candidates = pool.get(wanted) or pool.get("zh->en" if wanted == "en->zh" else "en->zh") or []
        if not candidates:
            continue
        base, pair = candidates[used[wanted] % len(candidates)]
        used[wanted] += 1
        direction = str(base["direction"])
        official_source, official_target = str(pair["source"]), str(pair["target"])
        custom_target = _custom_target(official_target)
        glossary: list[dict[str, str]] = []
        memories: list[dict[str, str]] = []
        profiles: list[dict[str, str]] = []
        if case.startswith("glossary"):
            glossary.append(
                {
                    "source": official_source,
                    "target": custom_target,
                    "note": "owner preference" if case == "glossary_preferred" else "owner preference overrides the official name",
                }
            )
        elif case == "memory_confirmed":
            memories.append(
                {
                    "source": _normalized(str(base["source"]))[:60],
                    "target": _normalized(str(base.get("reference") or official_target))[:60],
                }
            )
        else:
            profiles.append(
                {
                    "name": official_target,
                    # A rendering that is not an official surface, plus a
                    # pronoun and a form of address: after Core strips a
                    # colliding rendering the profile still says something.
                    "rendering": _custom_target(official_target),
                    "pronoun": "they",
                    "address": "player",
                    "profile": "Player-facing character; keep the tone short and in-game.",
                }
            )
        samples.append(
            {
                "layer": "user_memory_closed_loop",
                "direction": direction,
                "source": base["source"],
                "reference": base.get("reference"),
                "text_class": f"memory_{case}",
                "family": f"memory:{case}:{index // 2}",
                "split_group": base.get("split_group") or base["family"],
                "is_long_document": False,
                "source_overlap": dict(base.get("source_overlap") or {"terms_db": 0, "knowledge_db": 0, "band": "none"}),
                "expected_terms": list(base.get("expected_terms") or []),
                "forbidden_game_terms": [],
                "expected_pairs_kind": "reference",
                "user_glossary_references": glossary,
                "memory_references": memories,
                "entity_profiles": profiles,
                "official_reference": {"source": official_source, "target": official_target},
                "custom_reference": custom_target if glossary else None,
                "conflict": bool(glossary) and custom_target != official_target,
                "notes": f"closed-loop probe: {case}",
            }
        )
    return samples


# --- splitting, integrity, manifest -----------------------------------------


class _UnionFind:
    def __init__(self) -> None:
        self.parent: dict[str, str] = {}

    def find(self, item: str) -> str:
        parent = self.parent.setdefault(item, item)
        while parent != item:
            item, parent = parent, self.parent[parent]
        return item

    def union(self, left: str, right: str) -> None:
        a, b = self.find(left), self.find(right)
        if a != b:
            self.parent[b] = a


_FAMILY_SHARED_SHINGLE_THRESHOLD = 40
_FAMILY_CONTAINMENT_THRESHOLD = 0.5
_FAMILY_COMMON_SHINGLE_CAP = 64


def _family_components(samples: Sequence[dict[str, Any]]) -> dict[str, str]:
    """Union families that are near-duplicates or share an exact source.

    Grouping by family alone is not enough: the same paragraph can appear under
    two template families, and a Dev/Holdout split across them would leak. A
    single shared 12-gram is not evidence either -- game boilerplate repeats it
    -- so two families are joined only when they share at least a threshold of
    shingles (or a quarter of the smaller one), and shingles spread across many
    families are ignored as boilerplate.
    """
    union = _UnionFind()
    family_shingles: dict[str, set[str]] = defaultdict(set)
    family_sources: dict[str, set[str]] = defaultdict(set)
    for sample in samples:
        family = str(sample.get("split_group") or sample["family"])
        union.find(family)
        family_shingles[family] |= shingles(str(sample["source"]))
        family_sources[family].add(str(sample["sha256"]))
    # Exact source reuse is always a link (memory probes deliberately reuse one).
    by_source: dict[str, str] = {}
    for family, digests in family_sources.items():
        for digest in digests:
            previous = by_source.setdefault(digest, family)
            union.union(previous, family)
    owners: dict[str, list[str]] = defaultdict(list)
    for family, values in family_shingles.items():
        for value in values:
            owners[value].append(family)
    shared: Counter[tuple[str, str]] = Counter()
    for families in owners.values():
        if len(families) < 2 or len(families) > _FAMILY_COMMON_SHINGLE_CAP:
            continue
        for left_index, left in enumerate(families):
            for right in families[left_index + 1 :]:
                shared[(left, right) if left < right else (right, left)] += 1
    for (left, right), count in shared.items():
        smaller = min(len(family_shingles[left]), len(family_shingles[right]))
        if count >= _FAMILY_SHARED_SHINGLE_THRESHOLD or (smaller and count / smaller >= _FAMILY_CONTAINMENT_THRESHOLD):
            union.union(left, right)
    return {family: union.find(family) for family in family_shingles}


def assign_splits(samples: list[dict[str, Any]], seed: int, dev_fraction: float = 1 / 3) -> None:
    """Assign Dev/Holdout per family component, keeping each layer represented.

    A component gets exactly one split even when it spans layers (a memory
    probe reuses an official source), so the layers cannot disagree and leak.
    """
    components = _family_components(samples)
    layers_of: dict[str, set[str]] = defaultdict(set)
    for sample in samples:
        layers_of[components[str(sample.get("split_group") or sample["family"])]].add(str(sample["layer"]))
    ordered = sorted(layers_of, key=lambda comp: hashlib.sha256(f"{seed}:split:{comp}".encode()).hexdigest())
    component_split: dict[str, str] = {}
    for layer in LAYERS:
        comps = [comp for comp in ordered if layer in layers_of[comp]]
        if not comps:
            continue
        target_dev = max(1, round(len(comps) * dev_fraction)) if len(comps) > 1 else 1
        already_dev = sum(1 for comp in comps if component_split.get(comp) == "dev")
        need = max(0, target_dev - already_dev)
        unassigned = [comp for comp in comps if comp not in component_split]
        for position, comp in enumerate(unassigned):
            component_split[comp] = "dev" if position < need else "holdout"
    for sample in samples:
        sample["split"] = component_split[components[str(sample.get("split_group") or sample["family"])]]
    # A layer with one component has no holdout; that is reported, not hidden.


def _shingle_split_leaks(samples: Sequence[dict[str, Any]]) -> int:
    """Count Dev/Holdout family pairs that are near-duplicates of each other."""
    by_split: dict[str, dict[str, set[str]]] = defaultdict(dict)
    for sample in samples:
        family = str(sample.get("family") or sample.get("id") or "")
        by_split[str(sample.get("split") or "")].setdefault(family, set()).update(
            shingles(str(sample.get("source") or ""))
        )
    leaks = 0
    for dev_family, dev_values in by_split.get("dev", {}).items():
        for holdout_family, holdout_values in by_split.get("holdout", {}).items():
            if dev_family != holdout_family and _near_duplicate(dev_values, holdout_values):
                leaks += 1
    return leaks


def split_leak_report(samples: Sequence[dict[str, Any]]) -> dict[str, int]:
    """Count Dev/Holdout identity and near-duplicate leaks for a sample set."""
    dev = [sample for sample in samples if str(sample.get("split")) == "dev"]
    holdout = [sample for sample in samples if str(sample.get("split")) == "holdout"]
    dev_digests = {sha256_text(str(s.get("source") or "")) for s in dev}
    holdout_digests = {sha256_text(str(s.get("source") or "")) for s in holdout}
    dev_entities = {str(s.get("family")) for s in dev}
    holdout_entities = {str(s.get("family")) for s in holdout}
    dev_groups = {str(s.get("split_group") or s.get("family")) for s in dev}
    holdout_groups = {str(s.get("split_group") or s.get("family")) for s in holdout}
    return {
        "dev_holdout_shingle_leaks": _shingle_split_leaks(samples),
        "dev_holdout_family_overlap": len(dev_entities & holdout_entities),
        "dev_holdout_split_group_overlap": len(dev_groups & holdout_groups),
        "dev_holdout_exact_source_leaks": len(dev_digests & holdout_digests),
    }


def split_digest(samples: Sequence[dict[str, Any]], split: str) -> str:
    """SHA-256 pin of one split's manifest entries (id, source and input)."""
    rows = [
        {
            "id": str(row.get("id")),
            "sha256": str(row.get("sha256")),
            "input_sha256": str(row.get("input_sha256") or ""),
        }
        for row in samples
        if str(row.get("split")) == split
    ]
    return sha256_text(canonical_json(sorted(rows, key=lambda row: str(row["id"]))))


def _old_fixture_overlap_count(samples: Sequence[dict[str, Any]], old_sets: Sequence[set[str]]) -> int:
    return sum(1 for sample in samples if _overlaps_old(str(sample["source"]), old_sets))


def _database_report(sources: CorpusSources) -> dict[str, Any]:
    report: dict[str, Any] = {"terms": None, "knowledge": None}
    if sources.channel_db_dir is None:
        return report
    terms_path = sources.channel_db_dir / "terms.db"
    kb_path = sources.channel_db_dir / "knowledge.db"
    if terms_path.is_file():
        report["terms"] = _sqlite_report(terms_path, "metadata", "schema_version")
    if kb_path.is_file():
        report["knowledge"] = _sqlite_report(kb_path, "kb_metadata", "kb_schema_version")
        entry = report["knowledge"]
        if entry is not None:
            entry["builder_version"] = _sqlite_metadata_value(kb_path, "kb_metadata", "kb_builder_version")
            entry["terms_db_revision"] = _sqlite_metadata_value(kb_path, "kb_metadata", "terms_db_revision")
    return report


def _sqlite_metadata_value(path: Path, table: str, key: str) -> str | None:
    try:
        import sqlite3

        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            row = connection.execute(f"SELECT value FROM {table} WHERE key = ?", (key,)).fetchone()
            return None if row is None else str(row[0])
        finally:
            connection.close()
    except Exception:
        return None


def _sqlite_report(path: Path, table: str, key: str) -> dict[str, Any]:
    return {
        "path": str(path),
        "size_bytes": path.stat().st_size,
        "sha256": sha256_file(path),
        "schema_version": _sqlite_metadata_value(path, table, key),
    }


def build_corpus(sources: CorpusSources, out_dir: Path) -> dict[str, Any]:
    """Build, split, verify and write the corpus. Returns the manifest."""
    terms, _ = _read_term_surfaces(sources.channel_db_dir / "terms.db" if sources.channel_db_dir else None)
    kb_surfaces = _read_kb_surfaces(sources.channel_db_dir / "knowledge.db" if sources.channel_db_dir else None)
    old_shingles = _old_fixture_shingles(sources.old_fixture)

    channel, skipped_posts = _channel_samples(sources, terms, kb_surfaces, old_shingles)
    negatives = _negative_controls() if sources.channel_posts is not None else []
    official = _official_samples(sources, terms, kb_surfaces, old_shingles)
    memory = _memory_samples(official, sources.seed)

    samples: list[dict[str, Any]] = []
    seen_hashes: set[tuple[str, str]] = set()
    for sample in [*channel, *negatives, *official, *memory]:
        digest = sha256_text(str(sample["source"]))
        # The memory probes intentionally reuse an official source; only a
        # repeat inside one layer is a duplicate. Cross-layer reuse is reported
        # and the split union keeps it in one split.
        identity = (str(sample["layer"]), digest)
        if identity in seen_hashes:
            continue
        seen_hashes.add(identity)
        sample["sha256"] = digest
        sample["chars"] = len(str(sample["source"]))
        samples.append(sample)
    if not samples:
        raise EvalError("no corpus samples were produced; check the source paths")

    # Deterministic ids per layer.
    counters: Counter[str] = Counter()
    for sample in samples:
        counters[str(sample["layer"])] += 1
        sample["id"] = f"{sample['layer'].replace('_', '-')}-{counters[str(sample['layer'])]:04d}"

    assign_splits(samples, sources.seed)
    assign_sample_metadata(samples)

    by_layer: dict[str, dict[str, Any]] = {}
    for layer in LAYERS:
        rows = [s for s in samples if s["layer"] == layer]
        by_layer[layer] = {
            "total": len(rows),
            **{f"split_{split}": sum(1 for s in rows if s["split"] == split) for split in SPLITS},
            **{f"dir_{direction}": sum(1 for s in rows if s["direction"] == direction) for direction in DIRECTIONS},
            "long_documents": sum(1 for s in rows if s["is_long_document"]),
            "overlap_band": dict(Counter(str(s["source_overlap"]["band"]) for s in rows)),
            "scripts": {name: sum(1 for s in rows if s["script"] == name) for name in SCRIPTS},
            "strata": {
                label: sum(1 for s in rows if label in s["strata"]) for label in STRATA
            },
            "source_paths": {
                name: sum(1 for s in rows if s["source_path"] == name) for name in SOURCE_PATHS
            },
        }
    integrity = {
        **split_leak_report(samples),
        "old_fixture_overlap": _old_fixture_overlap_count(samples, old_shingles),
        "duplicate_source_hashes_within_split": len(
            {
                digest
                for digest in {str(s["sha256"]) for s in samples}
                if len({s["split"] for s in samples if s["sha256"] == digest}) > 1
            }
        ),
        "reused_sources_across_layers": len(
            {
                digest
                for digest in {str(s["sha256"]) for s in samples}
                if len({s["layer"] for s in samples if s["sha256"] == digest}) > 1
            }
        ),
        "private_identifiers_remaining": sum(1 for s in samples if _contains_private_identifier(str(s["source"]))),
        "layers_without_dev_or_holdout": [
            layer for layer in LAYERS if by_layer[layer]["total"] and not (by_layer[layer]["split_dev"] and by_layer[layer]["split_holdout"])
        ],
    }
    manifest_samples = [
        {
            "id": s["id"],
            "layer": s["layer"],
            "split": s["split"],
            "direction": s["direction"],
            "family": s["family"],
            "split_group": s.get("split_group") or s["family"],
            "text_class": s["text_class"],
            "sha256": s["sha256"],
            "input_sha256": sample_input_digest(s),
            "chars": s["chars"],
            "is_long_document": s["is_long_document"],
            "overlap_band": s["source_overlap"]["band"],
            "strata": s["strata"],
            "script": s["script"],
            "source_path": s["source_path"],
        }
        for s in sorted(samples, key=lambda row: str(row["id"]))
    ]
    source_path_stats = {
        "overall": {name: sum(1 for s in samples if s["source_path"] == name) for name in SOURCE_PATHS},
        "by_layer": {
            layer: {name: by_layer[layer]["source_paths"][name] for name in SOURCE_PATHS}
            for layer in LAYERS
        },
        "by_split": {
            split: {
                name: sum(1 for s in samples if s["split"] == split and s["source_path"] == name)
                for name in SOURCE_PATHS
            }
            for split in SPLITS
        },
    }
    manifest: dict[str, Any] = {
        "schema": MANIFEST_SCHEMA,
        "corpus_schema": CORPUS_SCHEMA,
        "seed": sources.seed,
        "sources": {
            "channel_posts": str(sources.channel_posts) if sources.channel_posts else None,
            "textmaps": str(sources.textmaps) if sources.textmaps else None,
            "old_fixture": str(sources.old_fixture) if sources.old_fixture else None,
            "channel_posts_skipped": skipped_posts,
        },
        "layers": by_layer,
        "directions": {d: sum(1 for s in samples if s["direction"] == d) for d in DIRECTIONS},
        "splits": {sp: sum(1 for s in samples if s["split"] == sp) for sp in SPLITS},
        "text_classes": dict(sorted(Counter(str(s["text_class"]) for s in samples).items())),
        "scripts": {name: sum(1 for s in samples if s["script"] == name) for name in SCRIPTS},
        "strata": {label: sum(1 for s in samples if label in s["strata"]) for label in STRATA},
        "source_paths": source_path_stats,
        "integrity": integrity,
        "databases": _database_report(sources),
        "samples": manifest_samples,
        "manifest_sha256": hashlib.sha256(canonical_json(manifest_samples).encode("utf-8")).hexdigest(),
        "split_sha256": {split: split_digest(manifest_samples, split) for split in SPLITS},
    }
    leak_keys = (
        "dev_holdout_shingle_leaks",
        "dev_holdout_family_overlap",
        "dev_holdout_split_group_overlap",
        "dev_holdout_exact_source_leaks",
    )
    if any(integrity[key] for key in leak_keys):
        raise EvalError(f"corpus split leaks: {integrity}")
    if integrity["old_fixture_overlap"]:
        raise EvalError("corpus overlaps the frozen eval-vs-direct-v1 fixture")

    write_jsonl(out_dir / "corpus.jsonl", sorted(samples, key=lambda row: str(row["id"])))
    write_json(out_dir / "corpus_manifest.json", manifest)
    return manifest


# ---------------------------------------------------------------------------
# Worst-case request budget
# ---------------------------------------------------------------------------


def _ensure_candidate_src() -> None:
    """Put this checkout's ``src/`` first, even over an editable install."""
    candidate = str((ROOT / "src").resolve())
    while candidate in sys.path:
        sys.path.remove(candidate)
    sys.path.insert(0, candidate)


def import_origin(module_name: str = "wuwaterm") -> Path:
    import importlib

    module = importlib.import_module(module_name)
    module_file = getattr(module, "__file__", None)
    if not module_file:
        raise EvalError(f"{module_name} has no file origin")
    return Path(module_file).resolve().parent


def verify_import_origin(arm: str, expected_src: Path) -> Path:
    """Fail closed unless ``wuwaterm`` really comes from ``expected_src``.

    Both arms run with their own ``<checkout>/src`` at ``sys.path[0]``; a silent
    import of an installed package from another checkout would make `prod` and
    `candidate` the same code and every comparison meaningless.
    """
    origin = import_origin()
    expected = (expected_src / "wuwaterm").resolve()
    if origin != expected:
        raise EvalError(
            f"{arm} imported wuwaterm from {origin}, expected {expected}; "
            "the checkout's src/ must be sys.path[0]"
        )
    return origin


def prod_checkout_root(path: Path) -> Path:
    resolved = path.resolve()
    if (resolved / "src" / "wuwaterm").is_dir():
        return resolved
    if resolved.name == "src" and (resolved / "wuwaterm").is_dir():
        return resolved.parent
    raise EvalError(f"{path} is not a WuwaTerm checkout (no src/wuwaterm)")


class RecordingTransport(httpx.AsyncBaseTransport):
    """httpx transport adapter that enforces a budget and records attempts.

    One instance serves one document and arm. Both runners translate segments
    serially. Keep only answer evidence, never the request messages.
    """

    def __init__(self, inner: Any, *, max_requests: int, close_inner: bool = False) -> None:
        super().__init__()
        self.inner = inner
        self.max_requests = max_requests
        self.close_inner = close_inner
        self.requests_made = 0
        self.calls: list[dict[str, Any]] = []
        self.segments: list[dict[str, Any]] = []
        self.round_number = 0
        self.response_models: list[str] = []

    def start_segment(self) -> dict[str, Any]:
        self.round_number = 0
        segment: dict[str, Any] = {
            "first_response_raw": None,
            "corrective_requested": False,
            "segment_output": None,
        }
        self.segments.append(segment)
        return segment

    def before_model_call(self) -> None:
        # Core invokes this once per logical call, above HTTP retries.
        self.ensure_budget()
        self.round_number += 1

    def single_response(self, final: str) -> str | None:
        # A failed document may have stopped after just the first segment.
        if not final or len(self.segments) != 1:
            return None
        return self.segments[0]["first_response_raw"]

    def ensure_budget(self) -> None:
        if self.requests_made >= self.max_requests:
            raise BudgetExceededError(f"request budget exhausted: {self.requests_made}/{self.max_requests}")

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.ensure_budget()
        self.requests_made += 1
        arm, doc_id = _ACTIVE_CALL.get() or ("unknown", "unknown")
        started = time.perf_counter()
        prompt_tokens = completion_tokens = total_tokens = 0
        response_model = ""
        error = None
        segment = self.segments[-1] if self.segments and self.round_number else None
        kind = "unknown" if segment is None else "translation"
        try:
            # Both directions pin thinking off, excluding the auto-only
            # timeout fallback. HTTP retries stay in the same logical round.
            if segment is not None and self.round_number > 1:
                kind = "corrective"
                segment["corrective_requested"] = True
            response = await self.inner.handle_async_request(request)
            await response.aread()
            try:
                body = json.loads(response.content.decode("utf-8"))
                response_model = str(body.get("model") or "")
                choices = body.get("choices") or []
                if choices and response.is_success and kind == "translation" and segment is not None:
                    content = (choices[0].get("message") or {}).get("content")
                    if isinstance(content, str) and segment["first_response_raw"] is None:
                        segment["first_response_raw"] = content
                usage = body.get("usage") or {}
                prompt_tokens = int(usage.get("prompt_tokens") or 0)
                completion_tokens = int(usage.get("completion_tokens") or 0)
                total_tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))
            except (ValueError, UnicodeDecodeError, TypeError, AttributeError):
                pass
            if response_model:
                self.response_models.append(response_model)
            return response
        except BaseException as exc:  # recorded, then re-raised
            error = f"{type(exc).__name__}: {exc}"[:300]
            raise
        finally:
            self.calls.append(
                {
                    "arm": arm,
                    "doc_id": doc_id,
                    "kind": kind,
                    "segment_index": len(self.segments) - 1 if segment is not None else None,
                    "latency_ms": round((time.perf_counter() - started) * 1000.0, 3),
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": total_tokens,
                    "response_model": response_model,
                    "error": error,
                }
            )

    async def aclose(self) -> None:
        if self.close_inner:
            close = getattr(self.inner, "aclose", None)
            if close is not None:
                await close()


def _echo_transport() -> Any:
    """Offline transport: echoes the last user message, never opens a socket."""

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        messages = payload.get("messages") or []
        text = str(messages[-1].get("content") or "") if messages else ""
        prompt = max(1, len(json.dumps(messages, ensure_ascii=False)) // 4)
        completion = max(1, len(text) // 8)
        return httpx.Response(
            200,
            json={
                "model": "dry-run-echo",
                "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": prompt,
                    "completion_tokens": completion,
                    "total_tokens": prompt + completion,
                },
            },
        )

    return httpx.MockTransport(handler)


def _dry_run_databases(root: Path) -> tuple[Path, Path]:
    """A small but real terms.db + matching knowledge.db for dry runs."""
    _ensure_candidate_src()
    from wuwaterm.constants import get_source_profile
    from wuwaterm.data_source import SourceProvenance
    from wuwaterm.db import create_database
    from wuwaterm.knowledge_builder import EntitySpec, create_knowledge_database
    from wuwaterm.knowledge_db import compute_terms_db_revision
    from wuwaterm.models import TermRecord

    fixture = (
        ("今汐", "Jinhsi", "resonator"),
        ("长离", "Changli", "resonator"),
        ("漂泊者", "Rover", "core_term"),
        ("声骸", "Echo", "core_term"),
        ("共鸣解放", "Resonance Liberation", "core_term"),
        ("黑海岸", "The Black Shores", "location"),
        ("星声", "Astrite", "item"),
        ("贝币", "Shell Credit", "item"),
    )
    terms_path, kb_path = root / "terms.db", root / "knowledge.db"
    provenance = SourceProvenance("arikatsu", "https://example.invalid", "0" * 40, "3.7", "1", "1")
    create_database(
        terms_path,
        [
            TermRecord(zh=zh, en=en, category=category, source_file="eval_fixture.json", source_id=str(index), text_key=f"Eval_{index}")
            for index, (zh, en, category) in enumerate(fixture, 1)
        ],
        source_profile=get_source_profile("arikatsu"),
        source_provenance=provenance,
    )
    create_knowledge_database(
        kb_path,
        terms_db_revision=compute_terms_db_revision(terms_path),
        source_provenance=provenance,
        entities=[
            EntitySpec("resonator:1304", "resonator", "role.json", "1304", "今汐", "Jinhsi", context_gloss="今州令尹 / Magistrate of Jinzhou"),
            EntitySpec("resonator:1603", "resonator", "role.json", "1603", "椿", "Camellya"),
        ],
        aliases=[],
        contexts=[],
        relations=[],
    )
    return terms_path, kb_path


def _memory_context(doc: dict[str, Any]) -> Any:
    """Build the explicit context: glossary, memory and entity profiles."""
    _ensure_candidate_src()
    from wuwaterm.application import TranslationContext
    from wuwaterm.document_anchor import DocumentAnchor, EntityProfile
    from wuwaterm.termbase import UserGlossaryReference
    from wuwaterm.translation_plan import MemoryReference

    glossary = tuple(
        UserGlossaryReference(
            id=f"glossary-{index}",
            source=str(entry["source"]),
            target=str(entry["target"]),
            direction="zh" if _cjk_ratio(str(entry["source"])) else "en",
            kind="preferred_term",
            note=str(entry.get("note") or ""),
        )
        for index, entry in enumerate(doc.get("user_glossary_references") or [], 1)
    )
    memories = tuple(
        MemoryReference(source=str(entry["source"]), target=str(entry["target"]), match_kind="similar")
        for entry in (doc.get("memory_references") or [])
        if str(entry.get("source") or "").strip() and str(entry.get("target") or "").strip()
    )
    profiles = tuple(
        EntityProfile(
            name=str(entry.get("name") or ""),
            rendering=str(entry.get("rendering") or ""),
            pronoun=str(entry.get("pronoun") or ""),
            address=str(entry.get("address") or ""),
        )
        for entry in (doc.get("entity_profiles") or [])
        if str(entry.get("name") or "").strip()
    )
    if not glossary and not memories and not profiles:
        return None
    anchor = DocumentAnchor(entity_profiles=profiles) if profiles else None
    return TranslationContext(
        user_glossary_references=glossary,
        memory_references=memories,
        document_anchor=anchor,
    )


# --- Direct arm request construction ----------------------------------------


@dataclass(frozen=True)
class DirectPiece:
    """One segmentation piece: separators are kept outside the translated core."""

    leading: str
    core: str
    trailing: str


def segmentation_pieces(text: str) -> list[DirectPiece] | None:
    """Core's segmentation as pieces, or ``None`` when the native kernel is absent."""
    try:
        from wuwaterm.segmentation import segment_text

        segments = segment_text(text)
    except Exception:
        return None
    pieces: list[DirectPiece] = []
    cursor = 0
    for segment in segments:
        pieces.append(
            DirectPiece(
                leading=text[segment.start : segment.core_start],
                core=text[segment.core_start : segment.core_end],
                trailing=text[segment.core_end : segment.end],
            )
        )
        cursor = segment.end
    if cursor < len(text):
        pieces.append(DirectPiece("", text[cursor:], ""))
    return pieces


def _approximate_pieces(text: str) -> list[DirectPiece]:
    """Dry-run fallback when the kernel is missing: no separators to preserve."""
    return [DirectPiece("", text[start : start + 1800], "") for start in range(0, len(text), 1800)] or [DirectPiece("", text, "")]


def build_direct_user_message(before: str, core: str) -> str:
    """Keep read-only context visibly separate from the text to translate."""
    if not before:
        return core
    return (
        "[Read-only preceding context -- do not translate, repeat, or continue it]\n"
        f"{before}\n\n"
        "[Current paragraph -- translate only this]\n"
        f"{core}"
    )


def direct_pieces(doc: dict[str, Any], policy: RequestPolicyConfig) -> list[DirectPiece] | None:
    source = str(doc["source"])
    if len(source) <= policy.direct_input_limit:
        return None
    return segmentation_pieces(source) or _approximate_pieces(source)


def direct_request_inputs(doc: dict[str, Any], policy: RequestPolicyConfig) -> list[str]:
    """The Direct arm's user messages for one document."""
    source = str(doc["source"])
    pieces = direct_pieces(doc, policy)
    if pieces is None:
        return [source]
    inputs: list[str] = []
    before = ""
    for piece in pieces:
        if not piece.core:
            continue
        inputs.append(build_direct_user_message(before[-policy.before_scalars :], piece.core))
        before = piece.core
    return inputs or [source]


def reassemble_direct(pieces: Sequence[DirectPiece], outputs: Sequence[str]) -> str:
    """Put per-segment answers back on the original boundaries and separators."""
    translated = iter(outputs)
    parts: list[str] = []
    for piece in pieces:
        if piece.core:
            parts.append(piece.leading + next(translated, "") + piece.trailing)
        else:
            parts.append(piece.leading + piece.trailing)
    return "".join(parts)


# --- Worst-case request budget ---------------------------------------------


@dataclass(frozen=True)
class RequestPolicyConfig:
    """One run's request knobs. The worst case is computed from these."""

    max_retries: int = 0
    max_corrective_calls_per_segment: int = 1
    direct_input_limit: int = 2000
    before_scalars: int = 400
    long_text_input_limit: int = 4096
    candidate_parallel_examples: bool = False

    def parallel_examples_for(self, arm: str) -> bool:
        return arm == "candidate" and self.candidate_parallel_examples

    def public(self) -> dict[str, int]:
        return {
            "max_retries": self.max_retries,
            "max_corrective_calls_per_segment": self.max_corrective_calls_per_segment,
            "direct_input_limit": self.direct_input_limit,
            "before_scalars": self.before_scalars,
            "long_text_input_limit": self.long_text_input_limit,
            "candidate_parallel_examples": self.candidate_parallel_examples,
        }


def segment_texts(text: str) -> list[str] | None:
    """Core's segmentation, or ``None`` when the native kernel is unavailable."""
    try:
        from wuwaterm.segmentation import segment_text

        return [text[segment.core_start : segment.core_end] for segment in segment_text(text)]
    except Exception:
        return None


def _upper_bound_segments(text: str) -> int:
    """Conservative segment estimate when the native kernel is missing."""
    return max(1, math.ceil(len(text) / 1800) + text.count("\n"))


def worst_case_for_document(
    doc: dict[str, Any],
    *,
    policy: RequestPolicyConfig,
    segmentation: str = "native",
) -> dict[str, Any]:
    """Exact worst-case request bound for one document.

    Core-like arms: ``segments x (1 + corrective per segment) x (1 + retries)``.
    Direct: ``direct_calls x (1 + retries)`` -- it has no corrective call, and
    its call count is one per request input (one for a text that fits).
    """
    source = str(doc["source"])
    segments = segment_texts(source)
    if segments is None:
        segmentation = "upper_bound"
        segment_count = _upper_bound_segments(source)
    else:
        segment_count = max(1, sum(1 for core in segments if core))
    direct_calls = len(direct_request_inputs(doc, policy))
    core_calls = segment_count * (1 + policy.max_corrective_calls_per_segment) * (1 + policy.max_retries)
    direct = direct_calls * (1 + policy.max_retries)
    return {
        "doc_id": str(doc["id"]),
        "layer": str(doc["layer"]),
        "segmentation": segmentation,
        "segments": segment_count,
        "direct_calls": direct_calls,
        "core_arm_calls": core_calls,
        "direct_arm_calls": direct,
        "total": 2 * core_calls + direct,
    }


def precheck_budget(
    docs: Sequence[dict[str, Any]],
    *,
    policy: RequestPolicyConfig,
    max_requests: int,
    raise_on_exceed: bool = True,
) -> dict[str, Any]:
    """Compute every arm/document bound before the first request.

    Raises :class:`BudgetExceededError` when the sum exceeds ``max_requests``:
    the caller must not send a partial run just because the early documents
    fit.
    """
    if max_requests < 0:
        raise EvalError("--max-requests must be non-negative")
    per_doc = [worst_case_for_document(doc, policy=policy) for doc in docs]
    per_arm = {
        "direct": sum(row["direct_arm_calls"] for row in per_doc),
        "prod": sum(row["core_arm_calls"] for row in per_doc),
        "candidate": sum(row["core_arm_calls"] for row in per_doc),
    }
    per_layer: dict[str, int] = defaultdict(int)
    for row in per_doc:
        per_layer[row["layer"]] += row["total"]
    total = sum(per_arm.values())
    report = {
        "schema": BUDGET_SCHEMA,
        "max_requests": max_requests,
        "worst_case_total": total,
        "within_budget": total <= max_requests,
        "per_arm": per_arm,
        "per_layer": dict(sorted(per_layer.items())),
        "policy": policy.public(),
        "segmentation": "native" if all(row["segmentation"] == "native" for row in per_doc) else "upper_bound",
        "per_document": per_doc,
    }
    if total > max_requests and raise_on_exceed:
        raise BudgetExceededError(
            f"worst-case request bound {total} exceeds --max-requests {max_requests}; "
            "no request was sent (lower the corpus or raise the budget)"
        )
    return report


# --- Arm execution ---------------------------------------------------------


_ACTIVE_CALL: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar(
    "quality_v2_active_call", default=None
)


def _arm_order(doc_id: str, seed: int) -> list[str]:
    order = list(ARMS)
    random.Random(f"arm-order:{seed}:{doc_id}").shuffle(order)
    return order


def _failure_reason(value: Any) -> str | None:
    """Return a plain-string LLM failure reason, or ``None``."""
    try:
        reason = getattr(value, "reason", None)
    except Exception:
        return None
    return reason if type(reason) is str else None


def _is_timeout_exception(exc: BaseException) -> bool:
    """Classify model/client/outer timeouts without equating every LLM error."""
    if isinstance(exc, (asyncio.TimeoutError, httpx.TimeoutException)):
        return True
    if _failure_reason(exc) == "timeout":
        return True
    try:
        diagnostic = getattr(exc, "diagnostic", None)
    except Exception:
        diagnostic = None
    return _failure_reason(diagnostic) == "timeout"


def _outcome_failure_reason(outcome: Any) -> str | None:
    """The safe diagnostic reason on a Core outcome, when present."""
    if outcome is None:
        return None
    try:
        failure = getattr(outcome, "llm_failure", None)
    except Exception:
        return None
    return _failure_reason(failure)


async def _run_direct_arm(
    doc: dict[str, Any],
    *,
    model_config: ModelConfig,
    policy: RequestPolicyConfig,
    transport: RecordingTransport,
    timeout_seconds: float,
) -> dict[str, Any]:
    from wuwaterm.llm_transport import LLMTranslationError, post_chat_completion

    to_chinese = doc["direction"] == "en->zh"
    target_language = "Simplified Chinese" if to_chinese else "English"
    system = DIRECT_SYSTEM_PROMPT
    pieces = direct_pieces(doc, policy)
    inputs = direct_request_inputs(doc, policy)
    outputs: list[str] = []
    failure: str | None = None
    failure_detail: str | None = None
    timed_out = False
    started = time.perf_counter()
    token = _ACTIVE_CALL.set(("direct", str(doc["id"])))
    try:
        async with httpx.AsyncClient(transport=transport, timeout=timeout_seconds) as client:
            for user_text in inputs:
                segment = transport.start_segment()
                transport.before_model_call()
                messages = [
                    {"role": "system", "content": f"{system} Target language: {target_language}."},
                    {"role": "user", "content": user_text},
                ]
                try:
                    outputs.append(
                        await asyncio.wait_for(
                            post_chat_completion(
                                client,
                                messages,
                                purpose="eval_quality_v2_direct",
                                model=model_config.model,
                                temperature=0.0,
                                extra_body={"thinking": {"type": "disabled"}},
                                max_transient_retries=policy.max_retries,
                                timeout_seconds=timeout_seconds,
                            ),
                            timeout=timeout_seconds,
                        )
                    )
                    segment["segment_output"] = outputs[-1].strip()
                except (LLMTranslationError, asyncio.TimeoutError, Exception) as exc:  # one failed call ends the arm
                    timed_out = _is_timeout_exception(exc)
                    failure = "timeout" if isinstance(exc, asyncio.TimeoutError) else type(exc).__name__
                    failure_detail = str(exc)[:300]
                    break
    finally:
        _ACTIVE_CALL.reset(token)
    latency = round((time.perf_counter() - started) * 1000.0, 3)
    if failure is not None:
        final = ""
    elif pieces is None:
        final = outputs[0].strip() if outputs else ""
    else:
        final = reassemble_direct(pieces, [output.strip() for output in outputs]).strip()
    calls = [call for call in transport.calls if call["arm"] == "direct" and call["doc_id"] == doc["id"]]
    return {
        "final_output": final,
        "first_pass_output": transport.single_response(final),
        "segments": transport.segments,
        "failed": failure is not None or not final,
        "timeout": failure == "timeout" or timed_out,
        "error_code": failure or (None if final else "empty_output"),
        "error_detail": failure_detail,
        "request_timeout_seconds": float(timeout_seconds),
        "document_timeout_seconds": None,
        "llm_calls": len(calls),
        "prompt_tokens": sum(int(call["prompt_tokens"]) for call in calls),
        "completion_tokens": sum(int(call["completion_tokens"]) for call in calls),
        "total_tokens": sum(int(call["total_tokens"]) for call in calls),
        "e2e_latency_ms": latency,
        "response_models": sorted({str(call["response_model"]) for call in calls if call["response_model"]}),
    }


def _legacy_g4_options(translator_cls: type) -> dict[str, Any]:
    """Explicit G4 switches for a production checkout that predates the fix.

    The isolated ``prod`` checkout is pinned to a build whose ``en_zh_soft_all``
    and ``post_verify_repair`` constructor defaults are ``False``. Omitting
    them would silently run ``prod`` with softer ``en->zh`` guidance and no
    post-verify repair, so the comparison against ``candidate`` would no longer
    measure the policy the protocol pins. A checkout that already fixes the
    policy on (or no longer accepts the arguments) gets nothing.
    """
    parameters = inspect.signature(translator_cls.__init__).parameters
    return {
        name: True
        for name in ("en_zh_soft_all", "post_verify_repair")
        if name in parameters and parameters[name].default is False
    }


async def _run_core_arm(
    doc: dict[str, Any],
    *,
    arm: str,
    model_config: ModelConfig,
    policy: RequestPolicyConfig,
    terms_db: Path,
    knowledge_db: Path,
    transport: RecordingTransport,
    timeout_seconds: float,
) -> dict[str, Any]:
    from wuwaterm.application import TranslationJob, translate_request_async
    from wuwaterm.lookup import TermService
    from wuwaterm.sentence import SentenceTranslator
    from wuwaterm.translation_plan import OperationExecutionBudget

    service = TermService(terms_db)
    # The isolated prod checkout predates this constructor argument.
    candidate_options: dict[str, Any] = {}
    if arm == "candidate":
        candidate_options["parallel_examples_enabled"] = policy.parallel_examples_for(arm)
    # The pinned prod build still defaults the retired G4 switches to off;
    # the candidate checkout has the policy fixed on and gets no such argument.
    prod_options = _legacy_g4_options(SentenceTranslator) if arm == "prod" else {}
    # Both checkouts enter translate_async once per actual core, including
    # exact dictionary hits. Counting HTTP calls would shift later segments.
    class RecordingTranslator(SentenceTranslator):
        async def translate_async(self, text: str, **kwargs: Any) -> str:
            segment = transport.start_segment()
            output = await super().translate_async(text, **kwargs)
            segment["segment_output"] = output
            return output

    translator = RecordingTranslator(
        terms_db,
        service=service,
        knowledge_db_path=knowledge_db,
        en_zh_protocol=True,
        llm_transport=transport,
        llm_max_transient_retries=policy.max_retries,
        llm_timeout_seconds=timeout_seconds,
        **candidate_options,
        **prod_options,
    )
    # Read back the effective value from the live translator so the run
    # records the timeout the translator actually owns, and fail closed if it
    # would silently keep the 45 s constructor default.
    request_timeout_seconds = float(getattr(translator, "llm_timeout_seconds", 0.0))
    expected_request_timeout = max(0.1, float(timeout_seconds))
    if request_timeout_seconds != expected_request_timeout:
        translator.close_knowledge_reader()
        raise EvalError(
            f"{arm}: translator request timeout {request_timeout_seconds} "
            f"does not match --timeout {timeout_seconds}"
        )
    kb_status = translator.knowledge_base_status()
    if not kb_status.available:
        translator.close_knowledge_reader()
        raise EvalError(f"{arm}: knowledge.db is not available/matching (reason={kb_status.reason})")
    context = _memory_context(doc)
    segments = segment_texts(str(doc["source"])) or [str(doc["source"])]
    # Neither Core checkout has HTTP middleware to arm a request trace.
    # Give both the same deadline as the outer document guard.
    budget = OperationExecutionBudget.for_segments(
        max(1, len(segments)),
        max_corrective_calls_per_segment=policy.max_corrective_calls_per_segment,
        timeout_seconds=timeout_seconds,
    )
    started = time.perf_counter()
    token = _ACTIVE_CALL.set((arm, str(doc["id"])))
    outcome = None
    failure: str | None = None
    failure_detail: str | None = None
    timed_out = False
    try:
        try:
            outcome = await asyncio.wait_for(
                translate_request_async(
                    service,
                    translator,
                    TranslationJob(
                        text=str(doc["source"]),
                        forced_to_chinese=(doc["direction"] == "en->zh"),
                        context=context,
                    ),
                    input_limit=policy.long_text_input_limit,
                    before_llm_call=transport.before_model_call,
                    execution_budget=budget,
                    retrieval_mode="auto",
                ),
                timeout=timeout_seconds,
            )
            timed_out = _outcome_failure_reason(outcome) == "timeout"
        except asyncio.TimeoutError:
            failure = "timeout"
            timed_out = True
        except Exception as exc:
            failure = type(exc).__name__
            failure_detail = str(exc)[:300]
            timed_out = _is_timeout_exception(exc)
    finally:
        _ACTIVE_CALL.reset(token)
        await translator.aclose()
    latency = round((time.perf_counter() - started) * 1000.0, 3)
    calls = [call for call in transport.calls if call["arm"] == arm and call["doc_id"] == doc["id"]]
    final = outcome.text if outcome is not None and not outcome.failed else ""
    return {
        "final_output": final,
        "first_pass_output": transport.single_response(final),
        "segments": transport.segments,
        "failed": failure is not None or outcome is None or outcome.failed,
        "timeout": failure == "timeout" or timed_out,
        "error_code": failure or (outcome.error_code if outcome is not None else "no_outcome"),
        "error_detail": failure_detail,
        "request_timeout_seconds": request_timeout_seconds,
        "document_timeout_seconds": float(timeout_seconds),
        "llm_calls": len(calls),
        "prompt_tokens": sum(int(call["prompt_tokens"]) for call in calls),
        "completion_tokens": sum(int(call["completion_tokens"]) for call in calls),
        "total_tokens": sum(int(call["total_tokens"]) for call in calls),
        "e2e_latency_ms": latency,
        "response_models": sorted({str(call["response_model"]) for call in calls if call["response_model"]}),
    }


def _record_from_result(
    doc: dict[str, Any],
    arm: str,
    model_config: ModelConfig,
    policy: RequestPolicyConfig,
    result: dict[str, Any],
    calls: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """The one record shape shared by in-process and isolated workers."""
    return {
        "schema": RUN_SCHEMA,
        "doc_id": doc["id"],
        "layer": doc["layer"],
        "split": doc["split"],
        "direction": doc["direction"],
        "arm": arm,
        "base_url": model_config.base_url,
        "requested_model": model_config.model,
        "response_model": (result["response_models"] or [None])[0],
        "response_models": result["response_models"],
        "policy": {
            **policy.public(),
            "parallel_examples_enabled": policy.parallel_examples_for(arm),
            "thinking": {"zh_en": "disabled", "en_zh": "disabled"},
        },
        "first_pass_output": result["first_pass_output"],
        "segments": result.get("segments"),
        "final_output": result["final_output"],
        "llm_calls": result["llm_calls"],
        "prompt_tokens": result["prompt_tokens"],
        "completion_tokens": result["completion_tokens"],
        "total_tokens": result["total_tokens"],
        "e2e_latency_ms": result["e2e_latency_ms"],
        "failed": result["failed"],
        "timeout": result["timeout"],
        "error_code": result["error_code"],
        "error_detail": result.get("error_detail"),
        "request_timeout_seconds": result.get("request_timeout_seconds"),
        "document_timeout_seconds": result.get("document_timeout_seconds"),
        "memory_context_available": bool(
            doc.get("user_glossary_references")
            or doc.get("memory_references")
            or doc.get("entity_profiles")
        ),
        # Direct never receives glossary, memory or entity profiles.
        "memory_context_used": bool(
            arm != "direct"
            and (
                doc.get("user_glossary_references")
                or doc.get("memory_references")
                or doc.get("entity_profiles")
            )
        ),
        "source_chars": len(str(doc["source"])),
        "source_non_empty_scalars": non_empty_scalars(str(doc["source"])),
        "calls": list(calls),
    }


async def _run_one_arm(
    doc: dict[str, Any],
    arm: str,
    *,
    model_config: ModelConfig,
    policy: RequestPolicyConfig,
    terms_db: Path,
    knowledge_db: Path,
    inner_transport: Any,
    timeout_seconds: float,
    max_requests: int,
) -> dict[str, Any]:
    """One arm, one fresh transport/context, bounded by its own worst case."""
    transport = RecordingTransport(inner_transport, max_requests=max_requests)
    if arm == "direct":
        result = await _run_direct_arm(
            doc,
            model_config=model_config,
            policy=policy,
            transport=transport,
            timeout_seconds=timeout_seconds,
        )
    else:
        result = await _run_core_arm(
            doc,
            arm=arm,
            model_config=model_config,
            policy=policy,
            terms_db=terms_db,
            knowledge_db=knowledge_db,
            transport=transport,
            timeout_seconds=timeout_seconds,
        )
    return _record_from_result(
        doc,
        arm,
        model_config,
        policy,
        result,
        [call for call in transport.calls if call["arm"] == arm and call["doc_id"] == doc["id"]],
    )


# --- Prod isolation worker -------------------------------------------------


def _prod_worker_command(
    *,
    prod_python: str,
    prod_src: Path,
    job_path: Path,
    out_path: Path,
) -> list[str]:
    return [
        prod_python,
        str(Path(__file__).resolve()),
        "_arm-worker",
        "--prod-src",
        str(prod_src),
        "--job",
        str(job_path),
        "--out",
        str(out_path),
    ]


def _verify_prod_revision(prod_root: Path, expected: str | None) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(prod_root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise EvalError(f"cannot read the prod checkout revision at {prod_root}: {exc}") from exc
    revision = result.stdout.strip()
    if expected and not revision.startswith(expected) and not expected.startswith(revision):
        raise EvalError(f"prod checkout is {revision}, expected {expected}")
    return revision


def _run_prod_document(
    doc: dict[str, Any],
    *,
    model_config: ModelConfig,
    policy: RequestPolicyConfig,
    terms_db: Path,
    knowledge_db: Path,
    prod_python: str,
    prod_root: Path,
    timeout_seconds: float,
    max_requests: int,
    tmp_dir: Path,
    dry_run: bool,
) -> dict[str, Any]:
    job = {
        "doc": doc,
        "terms_db": str(terms_db),
        "knowledge_db": str(knowledge_db),
        "model": model_config.model,
        "base_url": model_config.base_url,
        "policy": policy.public(),
        "timeout_seconds": timeout_seconds,
        "max_requests": max_requests,
        "dry_run": dry_run,
        "arm": "prod",
    }
    job_path = tmp_dir / f"job-{doc['id']}.json"
    out_path = tmp_dir / f"out-{doc['id']}.json"
    # write_json refuses a payload carrying a credential before it hits disk.
    write_json(job_path, job)
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, [str((prod_root / "src").resolve()), env.get("PYTHONPATH")])
    )
    env["WUWATERM_OPENAI_BASE_URL"] = model_config.base_url
    env["WUWATERM_OPENAI_MODEL"] = model_config.model
    if model_config.api_key and not dry_run:
        env["WUWATERM_OPENAI_API_KEY"] = model_config.api_key.reveal()
    result = subprocess.run(
        _prod_worker_command(prod_python=prod_python, prod_src=prod_root, job_path=job_path, out_path=out_path),
        capture_output=True,
        text=True,
        env=env,
        timeout=max(60.0, timeout_seconds * (max_requests + 2)),
    )
    if result.returncode != 0 or not out_path.is_file():
        stderr = (result.stderr or "").strip()[-800:]
        raise EvalError(f"prod worker failed for {doc['id']} (exit {result.returncode}): {stderr}")
    record = read_json(out_path)
    if not isinstance(record, dict):
        raise EvalError(f"prod worker returned a non-object for {doc['id']}")
    return record


def arm_worker_main(args: argparse.Namespace) -> int:
    """Subprocess entry: import wuwaterm from the prod checkout and run one arm."""
    prod_root = prod_checkout_root(Path(args.prod_src))
    prod_src_path = str((prod_root / "src").resolve())
    while prod_src_path in sys.path:
        sys.path.remove(prod_src_path)
    sys.path.insert(0, prod_src_path)
    verify_import_origin("prod", prod_root / "src")

    job = read_json(Path(args.job))
    doc = job["doc"]
    policy = RequestPolicyConfig(**job["policy"])
    dry_run = bool(job.get("dry_run"))
    api_key = Secret(
        "dry-run-key" if dry_run else os.environ.get("WUWATERM_OPENAI_API_KEY", "")
    )
    if not dry_run:
        register_secret(api_key)
    model_config = ModelConfig(
        base_url=str(job["base_url"]),
        model=str(job["model"]),
        api_key=api_key,
    )

    async def execute() -> dict[str, Any]:
        # A dry run must never construct a real HTTP transport.
        inner: Any = _echo_transport() if dry_run else httpx.AsyncHTTPTransport()
        transport = RecordingTransport(
            inner,
            max_requests=int(job["max_requests"]),
            close_inner=True,
        )
        try:
            result = await _run_core_arm(
                doc,
                arm="prod",
                model_config=model_config,
                policy=policy,
                terms_db=Path(job["terms_db"]),
                knowledge_db=Path(job["knowledge_db"]),
                transport=transport,
                timeout_seconds=float(job["timeout_seconds"]),
            )
        finally:
            await transport.aclose()
        return _record_from_result(
            doc,
            "prod",
            model_config,
            policy,
            result,
            [call for call in transport.calls if call["arm"] == "prod" and call["doc_id"] == doc["id"]],
        )

    record = asyncio.run(execute())
    write_json(Path(args.out), record)
    return 0


# --- Corpus verification and the run dispatcher ----------------------------


def _verify_corpus(
    corpus_path: Path,
    manifest_path: Path,
    *,
    expected_manifest_sha256: str | None = None,
    expected_split_sha256: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    manifest = read_json(manifest_path)
    if not isinstance(manifest, dict):
        raise EvalError("corpus manifest must be a JSON object")
    if manifest.get("schema") != MANIFEST_SCHEMA:
        raise EvalError(
            f"corpus manifest schema {manifest.get('schema')!r} is not {MANIFEST_SCHEMA!r}"
        )
    if manifest.get("corpus_schema") not in (None, CORPUS_SCHEMA):
        raise EvalError(
            f"corpus schema {manifest.get('corpus_schema')!r} is not {CORPUS_SCHEMA!r}"
        )
    docs = read_jsonl(corpus_path)
    if not docs:
        raise EvalError("corpus is empty")
    doc_ids = [str(doc.get("id")) for doc in docs]
    if len(doc_ids) != len(set(doc_ids)):
        raise EvalError("corpus contains duplicate sample ids")
    manifest_ids = [str(row.get("id")) for row in manifest.get("samples") or []]
    if len(manifest_ids) != len(set(manifest_ids)):
        raise EvalError("corpus manifest contains duplicate sample ids")
    if set(doc_ids) != set(manifest_ids):
        missing = sorted(set(manifest_ids) - set(doc_ids))
        extra = sorted(set(doc_ids) - set(manifest_ids))
        raise EvalError(f"corpus and manifest disagree on sample ids (missing={missing[:5]}, extra={extra[:5]})")
    by_id = {str(row["id"]): row for row in manifest.get("samples") or []}
    for doc in docs:
        entry = by_id.get(str(doc.get("id")))
        if entry is None:
            raise EvalError(f"corpus sample {doc.get('id')!r} is not in the manifest")
        if doc.get("split") not in SPLITS:
            raise EvalError(f"corpus sample {doc.get('id')!r} has no valid split")
        for name in ("split", "layer", "direction", "family"):
            if name not in entry or entry.get(name) in (None, ""):
                raise EvalError(
                    f"corpus manifest sample {doc.get('id')!r} is missing required field {name}"
                )
        if entry.get("split") not in SPLITS:
            raise EvalError(
                f"corpus manifest sample {doc.get('id')!r} has invalid split {entry.get('split')!r}"
            )
        if sha256_text(str(doc.get("source") or "")) != entry.get("sha256"):
            raise EvalError(f"corpus sample {doc.get('id')!r} does not match its manifest SHA-256")
        if "sha256" in doc and doc.get("sha256") != entry.get("sha256"):
            raise EvalError(
                f"corpus sample {doc.get('id')!r} carries a sha256 field disagreeing with the manifest"
            )
        if sample_input_digest(doc) != entry.get("input_sha256"):
            raise EvalError(
                f"corpus sample {doc.get('id')!r} does not match its manifest input SHA-256 "
                "(direction, layer, memory or profile field changed)"
            )
        for name in ("split", "layer", "direction", "family"):
            if entry.get(name) != doc.get(name):
                raise EvalError(
                    f"corpus sample {doc.get('id')!r} disagrees with the manifest on {name}"
                )
        for name in ("strata", "script", "source_path"):
            if name in entry and entry.get(name) != doc.get(name):
                raise EvalError(
                    f"corpus sample {doc.get('id')!r} disagrees with the manifest on derived metadata {name}"
                )
    samples = manifest.get("samples") or []
    expected_manifest_sha = sha256_text(canonical_json(samples))
    if manifest.get("manifest_sha256") != expected_manifest_sha:
        raise EvalError("corpus manifest SHA-256 does not match its sample list")
    if expected_manifest_sha256 is not None and expected_manifest_sha256 != expected_manifest_sha:
        raise EvalError(
            f"corpus manifest SHA-256 {expected_manifest_sha} does not match the pinned {expected_manifest_sha256}"
        )
    recorded_splits = manifest.get("split_sha256")
    if not isinstance(recorded_splits, dict) or any(split not in recorded_splits for split in SPLITS):
        raise EvalError("corpus manifest is missing per-split SHA-256 pins (dev/holdout)")
    recomputed_splits = {split: split_digest(samples, split) for split in SPLITS}
    for split in SPLITS:
        if recorded_splits.get(split) != recomputed_splits[split]:
            raise EvalError(
                f"corpus {split} split SHA-256 does not match its manifest entries"
            )
        if expected_split_sha256 and expected_split_sha256.get(split) is not None:
            if expected_split_sha256[split] != recomputed_splits[split]:
                raise EvalError(
                    f"corpus {split} split SHA-256 {recomputed_splits[split]} does not match the pinned "
                    f"{expected_split_sha256[split]}"
                )
    leaks = split_leak_report(docs)
    leaked = {name: count for name, count in leaks.items() if count}
    if leaked:
        raise EvalError(f"corpus split leaks detected: {leaked}")
    integrity = manifest.get("integrity") or {}
    if int(integrity.get("old_fixture_overlap") or 0):
        raise EvalError("corpus overlaps the frozen eval-vs-direct-v1 fixture")
    return docs, manifest


def _expected_database_sha(
    label: str,
    explicit: str | None,
    manifest: dict[str, Any],
) -> str:
    recorded_entry = (manifest.get("databases") or {}).get(label) or {}
    recorded = recorded_entry.get("sha256")
    if explicit and recorded and explicit != recorded:
        raise EvalError(
            f"explicit {label} SHA-256 disagrees with the corpus manifest "
            f"({explicit} vs {recorded})"
        )
    expected = explicit or recorded
    if not expected:
        raise EvalError(
            f"the {label} database SHA-256 must be pinned: pass --{label}-sha256 "
            "or build the corpus manifest with --channel-db-dir"
        )
    return str(expected)


async def _run_all_documents(
    docs: Sequence[dict[str, Any]],
    *,
    budget: dict[str, Any],
    model_config: ModelConfig,
    policy: RequestPolicyConfig,
    terms_db: Path,
    knowledge_db: Path,
    inner: Any,
    timeout_seconds: float,
    prod_root: Path | None,
    prod_python: str,
    tmp_dir: Path,
    seed: int,
    dry_run: bool,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    try:
        for doc in docs:
            bound = next(row for row in budget["per_document"] if row["doc_id"] == doc["id"])
            # One common shuffle: no arm systematically gets the first slot.
            for arm in _arm_order(str(doc["id"]), seed):
                if arm == "prod" and prod_root is not None:
                    records.append(
                        _run_prod_document(
                            doc,
                            model_config=model_config,
                            policy=policy,
                            terms_db=terms_db,
                            knowledge_db=knowledge_db,
                            prod_python=prod_python,
                            prod_root=prod_root,
                            timeout_seconds=timeout_seconds,
                            max_requests=bound["core_arm_calls"],
                            tmp_dir=tmp_dir,
                            dry_run=dry_run,
                        )
                    )
                else:
                    records.append(
                        await _run_one_arm(
                            doc,
                            arm,
                            model_config=model_config,
                            policy=policy,
                            terms_db=terms_db,
                            knowledge_db=knowledge_db,
                            inner_transport=inner,
                            timeout_seconds=timeout_seconds,
                            max_requests=bound["direct_arm_calls"] if arm == "direct" else bound["core_arm_calls"],
                        )
                    )
    finally:
        await inner.aclose()
    return records


def run_command(args: argparse.Namespace) -> int:
    # Before the budget precheck can import the segmentation kernel.
    _ensure_candidate_src()
    verify_import_origin("candidate", ROOT / "src")
    docs, manifest = _verify_corpus(
        args.corpus,
        args.manifest,
        expected_manifest_sha256=getattr(args, "manifest_sha256", None),
        expected_split_sha256={
            "dev": getattr(args, "dev_sha256", None),
            "holdout": getattr(args, "holdout_sha256", None),
        },
    )
    if args.layers:
        requested = set(args.layers)
        docs = [doc for doc in docs if doc["layer"] in requested]
    if not docs:
        raise EvalError("no documents left after --layers filtering")
    policy = RequestPolicyConfig(
        max_retries=args.max_retries,
        max_corrective_calls_per_segment=args.max_corrective_calls_per_segment,
        long_text_input_limit=args.long_text_input_limit,
        candidate_parallel_examples=args.parallel_examples,
    )
    budget = precheck_budget(docs, policy=policy, max_requests=args.max_requests, raise_on_exceed=False)
    write_json(args.out_dir / "budget_precheck.json", budget)
    if not budget["within_budget"]:
        raise BudgetExceededError(
            f"worst-case request bound {budget['worst_case_total']} exceeds --max-requests "
            f"{args.max_requests}; no request was sent"
        )

    prod_root: Path | None = None
    if args.dry_run:
        model_config = ModelConfig(
            base_url="https://dry-run.invalid/v1",
            model=args.model or "dry-run-model",
            api_key=Secret("dry-run-key"),
        )
        if args.prod_src is not None:
            prod_root = prod_checkout_root(Path(args.prod_src))
    else:
        if budget["segmentation"] != "native":
            raise EvalError(
                "live run needs the native segmentation kernel for an exact worst-case bound; "
                "install it or lower the corpus"
            )
        resolved = resolve_model_config(
            provider=args.provider,
            models_json=args.models_json,
            auth_json=args.auth_json,
        )
        model_config = ModelConfig(
            base_url=args.base_url or resolved.base_url,
            model=args.model or resolved.model,
            api_key=resolved.api_key,
            provider=args.provider,
        )
        if args.prod_src is None:
            raise EvalError("live run requires --prod-src (the isolated v0.28.0 checkout)")
        prod_root = prod_checkout_root(Path(args.prod_src))
        _verify_prod_revision(prod_root, args.prod_rev)

    with tempfile.TemporaryDirectory(prefix="eval-quality-v2-") as tmp:
        tmp_dir = Path(tmp)
        if args.terms_db is not None:
            terms_db, knowledge_db = args.terms_db, args.knowledge_db
        elif args.dry_run:
            terms_db, knowledge_db = _dry_run_databases(tmp_dir)
        else:
            raise EvalError("live run requires --terms-db and --knowledge-db")
        if knowledge_db is None:
            raise EvalError("--knowledge-db is required beside --terms-db")
        database_sha: dict[str, str] = {}
        if args.terms_db is not None or not args.dry_run:
            expected_terms = _expected_database_sha("terms", args.terms_sha256, manifest)
            expected_knowledge = _expected_database_sha("knowledge", args.knowledge_sha256, manifest)
            for label, path, expected in (
                ("terms", terms_db, expected_terms),
                ("knowledge", knowledge_db, expected_knowledge),
            ):
                if not path.is_file():
                    raise EvalError(f"{label} database is missing: {path}")
                actual = sha256_file(path)
                if actual != expected:
                    raise EvalError(
                        f"{label} database SHA-256 {actual} does not match the pinned {expected}"
                    )
                database_sha[label] = actual
        else:
            # A dry run that built its own fixture DBs records what it used.
            database_sha = {"terms": sha256_file(terms_db), "knowledge": sha256_file(knowledge_db)}
        inner: Any = _echo_transport() if args.dry_run else _live_transport()
        with _scoped_llm_env(model_config):
            records = asyncio.run(
                _run_all_documents(
                    docs,
                    budget=budget,
                    model_config=model_config,
                    policy=policy,
                    terms_db=terms_db,
                    knowledge_db=knowledge_db,
                    inner=inner,
                    timeout_seconds=args.timeout,
                    prod_root=prod_root,
                    prod_python=args.prod_python,
                    tmp_dir=tmp_dir,
                    seed=args.seed,
                    dry_run=args.dry_run,
                )
            )
    assert_no_secret(records, [model_config.api_key])
    ordered = sorted(records, key=lambda row: (str(row["doc_id"]), ARMS.index(str(row["arm"]))))
    write_jsonl(args.out_dir / "runs.jsonl", ordered)
    summary = {
        "schema": RUN_SUMMARY_SCHEMA,
        "dry_run": bool(args.dry_run),
        "corpus_manifest_sha256": manifest.get("manifest_sha256"),
        "model": model_config.public(),
        "databases": database_sha,
        "policy": {
            **policy.public(),
            "thinking": {"zh_en": "disabled", "en_zh": "disabled"},
        },
        "prod": {
            "isolated_subprocess": prod_root is not None,
            "prod_src": str(prod_root) if prod_root is not None else None,
        },
        "timeouts": {
            arm: {
                "request_seconds": (
                    float(args.timeout)
                    if arm == "direct"
                    else max(0.1, float(args.timeout))
                ),
                "document_seconds": None if arm == "direct" else float(args.timeout),
            }
            for arm in ARMS
        },
        "budget": {key: budget[key] for key in ("max_requests", "worst_case_total", "within_budget", "per_arm", "per_layer", "segmentation")},
        "arms": {
            arm: {
                "samples": sum(1 for row in ordered if row["arm"] == arm),
                "failed": sum(1 for row in ordered if row["arm"] == arm and row["failed"]),
                "llm_calls": sum(int(row["llm_calls"]) for row in ordered if row["arm"] == arm),
                "total_tokens": sum(int(row["total_tokens"]) for row in ordered if row["arm"] == arm),
            }
            for arm in ARMS
        },
    }
    assert_no_secret(summary, [model_config.api_key])
    write_json(args.out_dir / "run_summary.json", summary)
    print(json.dumps(summary["budget"], ensure_ascii=False))
    return 0


def _live_transport() -> Any:
    return httpx.AsyncHTTPTransport()


# ---------------------------------------------------------------------------
# Objective scoring
# ---------------------------------------------------------------------------

_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*(?:%|％)?")
_NEGATION_ZH = ("没有", "不能", "不会", "不要", "不再", "并非", "禁止", "无法", "不", "没", "无", "未")
_NEGATION_EN = re.compile(r"\b(?:no|not|never|none|without|unless|cannot|can't|won't|isn't|aren't|doesn't|don't|didn't|nothing|nobody)\b", re.IGNORECASE)


def _numbers(text: str) -> Counter[str]:
    return Counter(match.group(0).replace("％", "%").replace(",", "") for match in _NUMBER_RE.finditer(text))


def _negation_counts(text: str) -> tuple[int, int]:
    zh = sum(text.count(cue) for cue in _NEGATION_ZH)
    en = len(_NEGATION_EN.findall(text))
    return zh, en


def variant_map(terms: Sequence[tuple[str, str, str]]) -> dict[str, set[str]]:
    """Surface -> every other surface the dictionary pairs it with."""
    variants: dict[str, set[str]] = defaultdict(set)
    for zh, en, _ in terms:
        variants[zh].add(en)
        variants[en].add(zh)
    return dict(variants)


def _present(term: str, text: str) -> bool:
    if not term:
        return False
    if term.isascii():
        return re.search(rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])", text, re.IGNORECASE) is not None
    return term in text


def score_record(
    record: dict[str, Any],
    doc: dict[str, Any],
    variants: dict[str, set[str]],
) -> dict[str, Any]:
    source = str(doc["source"])
    target = str(record.get("final_output") or "")
    failed = bool(record.get("failed"))
    src_numbers, tgt_numbers = _numbers(source), _numbers(target)
    matched = sum(min(count, tgt_numbers[value]) for value, count in src_numbers.items())
    source_total = sum(src_numbers.values())
    duplicate_numeric = sum(max(0, tgt_numbers[value] - src_numbers[value]) for value in tgt_numbers)
    src_zh_neg, src_en_neg = _negation_counts(source)
    tgt_zh_neg, tgt_en_neg = _negation_counts(target)
    negation_mismatch = (src_zh_neg + src_en_neg > 0) != (tgt_zh_neg + tgt_en_neg > 0)
    false_locks = [term for term in doc.get("forbidden_game_terms") or [] if _present(str(term), target)]
    pairs = [pair for pair in doc.get("expected_terms") or [] if isinstance(pair, dict)]
    term_hits = sum(1 for pair in pairs if _present(str(pair["target"]), target))
    mixed_entities: list[str] = []
    for pair in pairs:
        if not _present(str(pair["source"]), source):
            continue
        known = variants.get(str(pair["source"]), set()) | variants.get(str(pair["target"]), set())
        if _present(str(pair["target"]), target):
            others = [variant for variant in known if variant != pair["target"] and _present(variant, target)]
            if others:
                mixed_entities.append(str(pair["source"]))
    glossary = doc.get("user_glossary_references") or []
    glossary_hits = sum(1 for entry in glossary if _present(str(entry["target"]), target))
    official = doc.get("official_reference") or {}
    official_used = bool(official) and _present(str(official.get("target") or ""), target)
    major_errors = (
        int(duplicate_numeric > 0)
        + int(negation_mismatch)
        + len(false_locks)
        + len(mixed_entities)
        + int(failed)
    )
    return {
        "doc_id": doc["id"],
        "layer": doc["layer"],
        "direction": doc["direction"],
        "arm": record["arm"],
        "failed": failed,
        "number_total": source_total,
        "number_matched": matched,
        "number_recall": round(matched / source_total, 4) if source_total else None,
        "duplicate_numeric_qualifiers": duplicate_numeric,
        "negation_source": {"zh": src_zh_neg, "en": src_en_neg},
        "negation_target": {"zh": tgt_zh_neg, "en": tgt_en_neg},
        "negation_mismatch": negation_mismatch,
        "false_lock_hits": false_locks,
        "expected_term_total": len(pairs),
        "expected_term_hits": term_hits,
        "mixed_entity_variants": mixed_entities,
        "glossary_total": len(glossary),
        "glossary_hits": glossary_hits,
        "official_reference_used": official_used,
        "major_errors": major_errors,
        "llm_calls": int(record.get("llm_calls") or 0),
        "total_tokens": int(record.get("total_tokens") or 0),
        "e2e_latency_ms": float(record.get("e2e_latency_ms") or 0.0),
        "source_non_empty_scalars": non_empty_scalars(source),
    }


def _percentile(values: Sequence[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    low, high = math.floor(position), math.ceil(position)
    if low == high:
        return round(ordered[low], 3)
    return round(ordered[low] + (ordered[high] - ordered[low]) * (position - low), 3)


def summarize_scores(scores: Sequence[dict[str, Any]]) -> dict[str, Any]:
    latencies = [float(row["e2e_latency_ms"]) for row in scores]
    chars = sum(int(row["source_non_empty_scalars"]) for row in scores)
    major = sum(int(row["major_errors"]) for row in scores)
    term_total = sum(int(row["expected_term_total"]) for row in scores)
    return {
        "samples": len(scores),
        "failed": sum(1 for row in scores if row["failed"]),
        "failure_rate": round(sum(1 for row in scores if row["failed"]) / len(scores), 4) if scores else 0.0,
        "llm_calls": sum(int(row["llm_calls"]) for row in scores),
        "total_tokens": sum(int(row["total_tokens"]) for row in scores),
        "latency_ms_p50": _percentile(latencies, 0.5),
        "latency_ms_p95": _percentile(latencies, 0.95),
        "number_recall": round(
            sum(int(row["number_matched"]) for row in scores) / max(1, sum(int(row["number_total"]) for row in scores)),
            4,
        ),
        "duplicate_numeric_qualifiers": sum(int(row["duplicate_numeric_qualifiers"]) for row in scores),
        "negation_mismatches": sum(1 for row in scores if row["negation_mismatch"]),
        "false_lock_hits": sum(len(row["false_lock_hits"]) for row in scores),
        "mixed_entity_variants": sum(len(row["mixed_entity_variants"]) for row in scores),
        "expected_term_rate": round(sum(int(row["expected_term_hits"]) for row in scores) / term_total, 4) if term_total else None,
        "major_errors": major,
        "source_non_empty_scalars": chars,
        "major_errors_per_1k_source_scalars": round(major / (chars / 1000.0), 4) if chars else None,
    }


def score_objective_command(args: argparse.Namespace) -> int:
    docs = {str(doc["id"]): doc for doc in read_jsonl(args.corpus)}
    records = read_jsonl(args.runs)
    terms, _ = _read_term_surfaces(args.terms_db)
    variants = variant_map(terms)
    scores = [score_record(record, docs[str(record["doc_id"])], variants) for record in records if str(record["doc_id"]) in docs]
    report = {
        "schema": OBJECTIVE_SCHEMA,
        "by_arm": {
            arm: summarize_scores([row for row in scores if row["arm"] == arm]) for arm in ARMS
        },
        "by_arm_layer": {
            f"{arm}:{layer}": summarize_scores([row for row in scores if row["arm"] == arm and row["layer"] == layer])
            for arm in ARMS
            for layer in LAYERS
            if any(row["arm"] == arm and row["layer"] == layer for row in scores)
        },
        "by_arm_direction": {
            f"{arm}:{direction}": summarize_scores([row for row in scores if row["arm"] == arm and row["direction"] == direction])
            for arm in ARMS
            for direction in DIRECTIONS
            if any(row["arm"] == arm and row["direction"] == direction for row in scores)
        },
        "samples": scores,
    }
    write_json(args.out, report)
    return 0


# ---------------------------------------------------------------------------
# Blind export and pre-registered aggregation
# ---------------------------------------------------------------------------


def export_blind(runs: Sequence[dict[str, Any]], seed: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    by_doc: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for record in runs:
        by_doc[str(record["doc_id"])][str(record["arm"])] = record
    packets: list[dict[str, Any]] = []
    key: dict[str, Any] = {"schema": BLIND_SCHEMA, "seed": seed, "documents": {}}
    for index, doc_id in enumerate(sorted(by_doc), 1):
        arms = by_doc[doc_id]
        missing = [arm for arm in ARMS if arm not in arms]
        if missing:
            raise EvalError(f"document {doc_id} is missing arms: {missing}")
        letters = list("ABC")
        arm_order = list(ARMS)
        random.Random(f"blind-arms:{seed}:{doc_id}").shuffle(arm_order)
        mapping = {letter: arm for letter, arm in zip(letters, arm_order)}
        blind_id = f"blind-{index:04d}"
        packets.append(
            {
                "blind_id": blind_id,
                "layer": arms[ARMS[0]]["layer"],
                "direction": arms[ARMS[0]]["direction"],
                "source": None,
                "candidates": {
                    letter: {"output": str(arms[mapping[letter]].get("final_output") or "")}
                    for letter in letters
                },
            }
        )
        metadata = {}
        for name in ("layer", "direction", "split"):
            values = {str(arms[arm].get(name) or "") for arm in ARMS}
            if len(values) != 1:
                raise EvalError(f"document {doc_id} has inconsistent {name} across arms: {sorted(values)}")
            metadata[name] = values.pop()
        source = str(arms[ARMS[0]].get("source") or "")
        key["documents"][blind_id] = {
            "doc_id": doc_id,
            **metadata,
            "source_sha256": sha256_text(source) if source else None,
            "source_non_empty_scalars": non_empty_scalars(source) if source else None,
            "mapping": mapping,
            "failed": {arm: bool(arms[arm].get("failed")) for arm in ARMS},
            "output_sha256": {arm: sha256_text(str(arms[arm].get("final_output") or "")) for arm in ARMS},
        }
    return packets, key


def unblind(key: dict[str, Any], blind_id: str, letter: str) -> str:
    return str(key["documents"][blind_id]["mapping"][letter])


def _pair_key(left: str, right: str) -> str:
    return f"{left}:{right}" if left < right else f"{right}:{left}"


def _normalized_letter_pair(
    entry: dict[str, Any], letter_pair: str
) -> tuple[str | None, str | None]:
    """Map an ``A:B`` judge pair to a sorted real-arm pair and its first arm."""
    letters = str(letter_pair).split(":")
    if len(letters) != 2:
        return None, None
    mapping = entry.get("mapping") or {}
    if any(letter not in mapping for letter in letters):
        return None, None
    arms = sorted(str(mapping[letter]) for letter in letters)
    return _pair_key(arms[0], arms[1]), arms[0]


def _normalized_letter_verdict(
    verdict: str, entry: dict[str, Any], letter_pair: str
) -> tuple[str | None, int | None]:
    """Convert a letter verdict into a value from the sorted pair's first arm.

    This is the sign fix: a verdict is about the *arm* behind a letter, never
    about the letter's position in the fixed arm tuple.
    """
    arm_pair, first = _normalized_letter_pair(entry, letter_pair)
    if arm_pair is None or first is None:
        return None, None
    if verdict == "tie":
        return arm_pair, 0
    mapping = entry.get("mapping") or {}
    winner = mapping.get(verdict)
    if winner is None:
        raise EvalError(f"judge verdict {verdict!r} is not 'tie' or one of the mapping {sorted(mapping)}")
    contenders = {mapping[letter] for letter in str(letter_pair).split(":")}
    if winner not in contenders:
        raise EvalError(
            f"judge verdict {verdict!r} names {winner!r}, which is not in the pair {letter_pair!r}"
        )
    return arm_pair, 1 if winner == first else -1


def merge_judge_verdicts(left: int | None, right: int | None) -> tuple[float | None, str]:
    """Pre-registered merge of two judges. Returns ``(value, status)``."""
    if left is None or right is None:
        return None, "missing_judge"
    if left == right:
        return float(left), "agreed"
    if {left, right} == {1, 0}:
        return 0.5, "half"
    if {left, right} == {-1, 0}:
        return -0.5, "half"
    return None, "needs_arbitration"


def _document_metadata(
    key_documents: dict[str, Any],
    corpus: Sequence[dict[str, Any]],
) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, bool]]]:
    """Layer/direction/split and failure flags from the key, cross-checked with
    the corpus. The key is authoritative: aggregation must work without runs
    or corpus files."""
    corpus_by_id = {str(doc["id"]): doc for doc in corpus}
    metadata: dict[str, dict[str, str]] = {}
    failed: dict[str, dict[str, bool]] = {}
    for blind_id, entry in key_documents.items():
        doc_id = str(entry["doc_id"])
        meta = {name: entry.get(name) for name in ("layer", "direction", "split")}
        match = corpus_by_id.get(doc_id)
        if corpus:
            if match is None:
                raise EvalError(f"blind key names {doc_id}, which is not in the corpus")
            for name in ("layer", "direction", "split"):
                if meta[name] is not None and match.get(name) is not None and meta[name] != match.get(name):
                    raise EvalError(f"blind key and corpus disagree on {name} for {doc_id}")
                meta[name] = meta[name] or match.get(name)
        if not meta["layer"] or not meta["direction"]:
            raise EvalError(f"blind key for {doc_id} lacks layer/direction metadata")
        metadata[doc_id] = {name: str(value) for name, value in meta.items() if value}
        failed[doc_id] = {arm: bool((entry.get("failed") or {}).get(arm, False)) for arm in ARMS}
    return metadata, failed


def aggregate_judgments(
    *,
    key: dict[str, Any],
    judge_records: Sequence[dict[str, Any]],
    arbitration_records: Sequence[dict[str, Any]] = (),
    runs: Sequence[dict[str, Any]] = (),
    corpus: Sequence[dict[str, Any]] = (),
    seed: int = DEFAULT_SEED,
    bootstrap: int = 10_000,
) -> dict[str, Any]:
    """Apply the pre-registered rules and return the stratified report."""
    key_documents: dict[str, Any] = key["documents"]
    metadata, key_failed = _document_metadata(key_documents, corpus)
    if runs:
        run_failed: dict[str, dict[str, bool]] = {}
        for record in runs:
            run_failed.setdefault(str(record["doc_id"]), {})[str(record["arm"])] = bool(record.get("failed"))
        for doc_id, flags in key_failed.items():
            if doc_id not in run_failed:
                raise EvalError(f"runs are missing document {doc_id} from the blind key")
            for arm, flag in flags.items():
                if run_failed[doc_id].get(arm) != flag:
                    raise EvalError(f"runs and blind key disagree on failure for {doc_id}/{arm}")
        failed = run_failed
    else:
        failed = key_failed

    judges: dict[tuple[str, str], dict[str, int]] = defaultdict(dict)
    for record in judge_records:
        blind_id = str(record.get("blind_id"))
        entry = key_documents.get(blind_id)
        if entry is None:
            raise EvalError(f"judge record names unknown blind id {blind_id}")
        for letter_pair, verdict in (record.get("verdicts") or {}).items():
            arm_pair, judge_value = _normalized_letter_verdict(str(verdict), entry, str(letter_pair))
            if arm_pair is not None and judge_value is not None:
                judges[(blind_id, arm_pair)][str(record.get("judge_id"))] = judge_value

    arbitrations: dict[tuple[str, str], dict[str, int]] = defaultdict(dict)
    for record in arbitration_records:
        blind_id = str(record.get("blind_id"))
        entry = key_documents.get(blind_id)
        if entry is None:
            raise EvalError(f"arbitration record names unknown blind id {blind_id}")
        arm_pair, arb_value = _normalized_letter_verdict(
            str(record.get("verdict")), entry, str(record.get("pair"))
        )
        kind = "human" if record.get("arbiter_kind") == "human" else "model"
        if arm_pair is not None and arb_value is not None:
            arbitrations[(blind_id, arm_pair)][kind] = arb_value

    counts: Counter[str] = Counter()
    failure_tally: Counter[str] = Counter()
    arbitration_tally: Counter[str] = Counter()
    per_doc: list[dict[str, Any]] = []
    for blind_id, entry in sorted(key_documents.items()):
        doc_id = str(entry["doc_id"])
        doc_failed = failed.get(doc_id, {})
        arm_scores: dict[str, list[float]] = defaultdict(list)
        for left, right in itertools.combinations(sorted(ARMS), 2):
            pair = _pair_key(left, right)
            left_failed, right_failed = doc_failed.get(left, False), doc_failed.get(right, False)
            merged: float | None
            if left_failed and right_failed:
                value, status = 0.0, "both_failed"
                failure_tally[left] += 1
                failure_tally[right] += 1
            elif left_failed:
                value, status = -1.0, "single_fail"
            elif right_failed:
                value, status = 1.0, "single_fail"
            else:
                values: list[int | None] = list(judges.get((blind_id, pair), {}).values())
                while len(values) < DEFAULT_JUDGES:
                    values.append(None)
                merged, status = merge_judge_verdicts(values[0], values[1])
                if status == "needs_arbitration":
                    arbitration = arbitrations.get((blind_id, pair), {})
                    if "human" in arbitration:
                        merged = float(arbitration["human"])
                        arbitration_tally["human"] += 1
                    elif "model" in arbitration:
                        merged = float(arbitration["model"])
                        arbitration_tally["model"] += 1
                    else:
                        merged = 0.0
                        arbitration_tally["unresolved"] += 1
                value = merged if merged is not None else 0.0
            counts[status] += 1
            arm_scores[left].append(value)
            arm_scores[right].append(-value)
        per_doc.append(
            {
                "doc_id": doc_id,
                "layer": metadata[doc_id].get("layer", "unknown"),
                "direction": metadata[doc_id].get("direction", "unknown"),
                "split": metadata[doc_id].get("split"),
                **{arm: round(sum(arm_scores[arm]) / len(arm_scores[arm]), 6) for arm in ARMS},
            }
        )

    def _bootstrap(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
        if not rows:
            return {arm: {"mean": None, "ci95": [None, None]} for arm in ARMS}
        rng = random.Random(seed)
        means: dict[str, list[float]] = {arm: [] for arm in ARMS}
        n = len(rows)
        for _ in range(bootstrap):
            sample = [rows[rng.randrange(n)] for _ in range(n)]
            for arm in ARMS:
                means[arm].append(sum(float(row[arm]) for row in sample) / n)
        result = {}
        for arm in ARMS:
            values = sorted(means[arm])
            point = sum(float(row[arm]) for row in rows) / n
            low = values[int(0.025 * (len(values) - 1))]
            high = values[int(0.975 * (len(values) - 1))]
            result[arm] = {"mean": round(point, 4), "ci95": [round(low, 4), round(high, 4)]}
        return result

    def _table(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
        return {
            "documents": len(rows),
            "arms": _bootstrap(rows),
            "failure_rate": {
                arm: round(sum(1 for row in rows if failed.get(str(row["doc_id"]), {}).get(arm, False)) / len(rows), 4)
                if rows
                else None
                for arm in ARMS
            },
        }

    table_names = {
        "overall": per_doc,
        "unseen_real": [row for row in per_doc if row["layer"] == "unseen_real"],
        "official_bilingual": [row for row in per_doc if row["layer"] == "official_bilingual"],
        "user_memory_closed_loop": [row for row in per_doc if row["layer"] == "user_memory_closed_loop"],
        "en_to_zh": [row for row in per_doc if row["direction"] == "en->zh"],
        "zh_to_en": [row for row in per_doc if row["direction"] == "zh->en"],
    }
    return {
        "schema": AGGREGATE_SCHEMA,
        "seed": seed,
        "bootstrap_resamples": bootstrap,
        "preregistered": {
            "win": 1,
            "tie": 0,
            "loss": -1,
            "single_arm_failure": -1,
            "both_arms_failed": "0 (tie), counted in each arm's failure rate",
            "two_judges_agree": "accepted",
            "one_win_one_tie": "+/-0.5",
            "one_win_one_loss": "needs_arbitration",
            "arbitration": "human and model arbiters accounted separately",
            "document_weight": "equal",
            "bootstrap": "paired over documents, 95% percentile CI",
            "major_error_density": "per 1,000 non-empty source scalars",
        },
        "pair_status_counts": dict(sorted(counts.items())),
        "failure_pair_tally": dict(sorted(failure_tally.items())),
        "arbitration_tally": dict(sorted(arbitration_tally.items())),
        "tables": {name: _table(rows) for name, rows in table_names.items()},
        "documents": per_doc,
    }


def aggregate_command(args: argparse.Namespace) -> int:
    key = read_json(args.key)
    judges = read_jsonl(args.judges)
    arbitrations = read_jsonl(args.arbitrations) if args.arbitrations else []
    runs = read_jsonl(args.runs) if args.runs else []
    corpus = read_jsonl(args.corpus) if args.corpus else []
    report = aggregate_judgments(
        key=key,
        judge_records=judges,
        arbitration_records=arbitrations,
        runs=runs,
        corpus=corpus,
        seed=args.seed,
        bootstrap=args.bootstrap,
    )
    if args.objective:
        objective = read_json(args.objective)
        report["major_error_density"] = {
            name: {
                "major_errors": table["major_errors"],
                "source_non_empty_scalars": table["source_non_empty_scalars"],
                "per_1k": table["major_errors_per_1k_source_scalars"],
            }
            for name, table in objective.get("by_arm", {}).items()
        }
    if getattr(args, "annotations", None):
        annotations = read_jsonl(args.annotations)
        report["burden"] = aggregate_burden(
            annotations,
            runs=runs,
            corpus=corpus,
            judge_id=getattr(args, "judge_id", None),
            seed=args.seed,
            bootstrap=args.bootstrap,
        )
    write_json(args.out, report)
    return 0


# ---------------------------------------------------------------------------
# Problem-level human-edit burden annotations and aggregation
# ---------------------------------------------------------------------------


def _annotation_metadata(
    record: dict[str, Any], where: str
) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "layer": None,
        "direction": None,
        "split": None,
        "strata": None,
        "source_chars": None,
    }
    if record.get("layer") is not None:
        layer = str(record["layer"])
        if layer not in LAYERS:
            raise EvalError(f"{where}: unknown layer {layer!r}")
        meta["layer"] = layer
    if record.get("direction") is not None:
        direction = str(record["direction"])
        if direction not in DIRECTIONS:
            raise EvalError(f"{where}: unknown direction {direction!r}")
        meta["direction"] = direction
    if record.get("split") is not None:
        split = str(record["split"])
        if split not in SPLITS:
            raise EvalError(f"{where}: unknown split {split!r}")
        meta["split"] = split
    if record.get("strata") is not None:
        raw_strata = record["strata"]
        if not isinstance(raw_strata, list) or any(str(item) not in STRATA for item in raw_strata):
            raise EvalError(f"{where}: strata must be a list of known {STRATA}")
        meta["strata"] = sorted({str(item) for item in raw_strata})
    if record.get("source_chars") is not None:
        value = record["source_chars"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise EvalError(f"{where}: source_chars must be a non-negative integer")
        meta["source_chars"] = value
    return meta


def _annotation_problem(raw: Any, where: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise EvalError(f"{where}: problem must be an object")
    severity = str(raw.get("severity") or "").strip()
    if severity not in SEVERITIES:
        raise EvalError(f"{where}: severity {severity!r} must be one of {SEVERITIES}")
    root_cause_class = str(raw.get("root_cause_class") or "").strip()
    if root_cause_class not in ROOT_CAUSE_CLASSES:
        raise EvalError(
            f"{where}: root_cause_class {root_cause_class!r} must be one of {ROOT_CAUSE_CLASSES}"
        )
    root_cause_id = str(raw.get("root_cause_id") or "").strip()
    if not root_cause_id:
        raise EvalError(f"{where}: root_cause_id is required")
    needs_lookup = raw.get("needs_lookup")
    if not isinstance(needs_lookup, bool):
        raise EvalError(f"{where}: needs_lookup must be a boolean")
    occurrence_count = raw.get("occurrence_count", 1)
    if isinstance(occurrence_count, bool) or not isinstance(occurrence_count, int) or occurrence_count < 1:
        raise EvalError(f"{where}: occurrence_count must be an integer >= 1")
    minimal_edit_chars = raw.get("minimal_edit_chars")
    if (
        isinstance(minimal_edit_chars, bool)
        or not isinstance(minimal_edit_chars, int)
        or minimal_edit_chars < 0
    ):
        raise EvalError(f"{where}: minimal_edit_chars must be an integer >= 0")
    comparison_outcome = str(raw.get("comparison_outcome") or "").strip()
    if comparison_outcome not in COMPARISON_OUTCOMES:
        raise EvalError(
            f"{where}: comparison_outcome {comparison_outcome!r} must be one of {COMPARISON_OUTCOMES}"
        )
    if severity == "resolved" and comparison_outcome != "improved":
        raise EvalError(
            f"{where}: severity 'resolved' requires comparison_outcome 'improved'"
        )
    divergence_category = raw.get("divergence_category")
    if divergence_category is not None:
        divergence_category = _normalize_divergence_category(
            divergence_category, f"{where} divergence_category"
        )
    return {
        "severity": severity,
        "root_cause_class": root_cause_class,
        "root_cause_id": root_cause_id,
        "occurrence_count": occurrence_count,
        "needs_lookup": needs_lookup,
        "minimal_edit_chars": minimal_edit_chars,
        "comparison_outcome": comparison_outcome,
        "divergence_category": divergence_category,
    }


def normalize_burden_annotations(
    records: Sequence[dict[str, Any]],
    *,
    default_judge_id: str | None = None,
) -> dict[str, Any]:
    """Validate and group problem-level annotations by judge/document/arm.

    A record is either a document-level row with ``problems`` (an empty list
    means a deliverable document with no issues) or a single flat problem row.
    Duplicate ``root_cause_id`` entries inside one judge/document/arm are
    merged: occurrences and edit characters sum, while the classification
    fields must agree or the input fails closed.
    """
    by_judge: dict[str, dict[tuple[str, str], dict[str, Any]]] = defaultdict(dict)
    for index, record in enumerate(records, 1):
        where = f"record {index}"
        if not isinstance(record, dict):
            raise EvalError(f"{where}: annotation must be an object")
        judge_id = str(record.get("judge_id") or default_judge_id or "default").strip()
        if not judge_id:
            raise EvalError(f"{where}: judge_id must not be empty")
        doc_id = str(record.get("doc_id") or "").strip()
        if not doc_id:
            raise EvalError(f"{where}: doc_id is required")
        arm = str(record.get("arm") or "").strip()
        if arm not in ARMS:
            raise EvalError(f"{where}: arm {arm!r} must be one of {ARMS}")
        if "problems" in record:
            raw_problems = record["problems"]
            if not isinstance(raw_problems, list):
                raise EvalError(f"{where}: problems must be a list")
        elif any(key in record for key in ("severity", "root_cause_class", "root_cause_id")):
            raw_problems = [record]
        else:
            raise EvalError(f"{where}: annotation needs a problems list or problem fields")
        meta = _annotation_metadata(record, where)
        key = (doc_id, arm)
        entry = by_judge[judge_id].get(key)
        if entry is None:
            entry = {
                "doc_id": doc_id,
                "arm": arm,
                "judge_id": judge_id,
                **meta,
                "problems": {},
            }
            by_judge[judge_id][key] = entry
        else:
            for name in ("layer", "direction", "split", "strata", "source_chars"):
                value = meta[name]
                if value is None:
                    continue
                existing = entry.get(name)
                if existing is None:
                    entry[name] = value
                elif existing != value:
                    raise EvalError(f"{where}: annotation disagrees on {name} for {doc_id}/{arm}")
        for raw_problem in raw_problems:
            problem = _annotation_problem(raw_problem, f"{where} ({doc_id}/{arm})")
            root_id = str(problem["root_cause_id"])
            existing = entry["problems"].get(root_id)
            if existing is None:
                entry["problems"][root_id] = problem
                continue
            for name in (
                "severity",
                "root_cause_class",
                "needs_lookup",
                "comparison_outcome",
                "divergence_category",
            ):
                if existing[name] != problem[name]:
                    raise EvalError(
                        f"{where}: conflicting {name} for duplicate root cause {root_id!r} "
                        f"in {doc_id}/{arm}"
                    )
            existing["occurrence_count"] += int(problem["occurrence_count"])
            existing["minimal_edit_chars"] += int(problem["minimal_edit_chars"])
    return {
        "judge_ids": sorted(by_judge),
        "by_judge": {judge: dict(entries) for judge, entries in by_judge.items()},
    }


_BURDEN_VECTOR_KEYS = (
    "n",
    "n_run",
    "chars",
    "zero_must",
    "at_most_one_polish",
    "deliverable",
    "must_root",
    "must_occ",
    "polish_root",
    "polish_occ",
    "improved_root",
    "broken_root",
    "unchanged_root",
    "new_root",
    "improved_occ",
    "broken_occ",
    "unchanged_occ",
    "new_occ",
    "lookup_must_root",
    "lookup_must_occ",
    "lookup_improved_root",
    "lookup_broken_root",
    "lookup_unchanged_root",
    "lookup_new_root",
    "edit_chars",
    "tokens",
    "calls",
    "failed",
    "timeout",
    "abstention",
)
_BURDEN_VECTOR_INDEX = {name: index for index, name in enumerate(_BURDEN_VECTOR_KEYS)}

_BURDEN_DERIVED_KEYS = (
    "zero_must_fix_rate",
    "at_most_one_polish_rate",
    "deliverable_rate",
    "must_fix_root_causes_total",
    "must_fix_occurrences_total",
    "must_fix_root_causes_per_1k_source_scalars",
    "must_fix_occurrences_per_1k_source_scalars",
    "polish_root_causes_total",
    "polish_occurrences_total",
    "improved_root_causes",
    "broken_regression_root_causes",
    "unchanged_root_causes",
    "new_error_root_causes",
    "net_gain_root_causes",
    "destruction_rate_root_causes",
    "improved_occurrences",
    "broken_regression_occurrences",
    "unchanged_occurrences",
    "new_error_occurrences",
    "net_gain_occurrences",
    "destruction_rate_occurrences",
    "lookup_must_fix_root_causes_total",
    "lookup_must_fix_root_causes_per_1k_source_scalars",
    "lookup_improved_root_causes",
    "lookup_broken_regression_root_causes",
    "lookup_unchanged_root_causes",
    "lookup_new_error_root_causes",
    "lookup_net_change_root_causes",
    "minimal_edit_chars_total",
    "minimal_edit_chars_per_1k_source_scalars",
    "total_tokens",
    "total_llm_calls",
    "tokens_per_document",
    "llm_calls_per_document",
    "latency_ms_p50",
    "latency_ms_p95",
    "failure_rate",
    "timeout_rate",
    "abstention_rate",
)


def _burden_vector(
    entry: dict[str, Any],
    chars: int,
    run: dict[str, Any] | None,
) -> tuple[int, ...]:
    problems = list(entry["problems"].values())
    must = [problem for problem in problems if problem["severity"] == "must_fix"]
    polish = [problem for problem in problems if problem["severity"] == "polish"]
    outcomes = ("improved", "broken_regression", "unchanged", "new_error")
    root_by_outcome = {
        outcome: sum(1 for problem in problems if problem["comparison_outcome"] == outcome)
        for outcome in outcomes
    }
    occ_by_outcome = {
        outcome: sum(
            int(problem["occurrence_count"])
            for problem in problems
            if problem["comparison_outcome"] == outcome
        )
        for outcome in outcomes
    }
    lookup_problems = [problem for problem in problems if problem["needs_lookup"]]
    lookup_must = [problem for problem in must if problem["needs_lookup"]]
    run_present = run is not None
    failed = bool(run and run.get("failed"))
    timeout = bool(run and run.get("timeout"))
    values = {
        "n": 1,
        "n_run": 1 if run_present else 0,
        "chars": chars,
        "zero_must": 1 if not must else 0,
        "at_most_one_polish": 1 if len(polish) <= 1 else 0,
        "deliverable": 1 if (not must and len(polish) <= 1) else 0,
        "must_root": len(must),
        "must_occ": sum(int(problem["occurrence_count"]) for problem in must),
        "polish_root": len(polish),
        "polish_occ": sum(int(problem["occurrence_count"]) for problem in polish),
        "improved_root": root_by_outcome["improved"],
        "broken_root": root_by_outcome["broken_regression"],
        "unchanged_root": root_by_outcome["unchanged"],
        "new_root": root_by_outcome["new_error"],
        "improved_occ": occ_by_outcome["improved"],
        "broken_occ": occ_by_outcome["broken_regression"],
        "unchanged_occ": occ_by_outcome["unchanged"],
        "new_occ": occ_by_outcome["new_error"],
        "lookup_must_root": len(lookup_must),
        "lookup_must_occ": sum(int(problem["occurrence_count"]) for problem in lookup_must),
        "lookup_improved_root": sum(
            1 for problem in lookup_problems if problem["comparison_outcome"] == "improved"
        ),
        "lookup_broken_root": sum(
            1 for problem in lookup_problems if problem["comparison_outcome"] == "broken_regression"
        ),
        "lookup_unchanged_root": sum(
            1 for problem in lookup_problems if problem["comparison_outcome"] == "unchanged"
        ),
        "lookup_new_root": sum(
            1 for problem in lookup_problems if problem["comparison_outcome"] == "new_error"
        ),
        "edit_chars": sum(int(problem["minimal_edit_chars"]) for problem in problems),
        "tokens": int(run.get("total_tokens") or 0) if run_present else 0,
        "calls": int(run.get("llm_calls") or 0) if run_present else 0,
        "failed": 1 if failed else 0,
        "timeout": 1 if timeout else 0,
        "abstention": 1 if (failed and not timeout) else 0,
    }
    return tuple(int(values[name]) for name in _BURDEN_VECTOR_KEYS)


def _sum_burden_vectors(
    vectors: Sequence[tuple[int, ...]], indices: Sequence[int]
) -> dict[str, int]:
    selected = [vectors[index] for index in indices]
    if not selected:
        return {name: 0 for name in _BURDEN_VECTOR_KEYS}
    totals = [sum(column) for column in zip(*selected)]
    return dict(zip(_BURDEN_VECTOR_KEYS, totals))


def _burden_derived(
    totals: dict[str, int], latencies: Sequence[float]
) -> dict[str, Any]:
    n = totals["n"]
    chars = totals["chars"]
    scale = chars / 1000.0

    def rate(count: int) -> float:
        return count / n if n else 0.0

    def density(count: int) -> float | None:
        return count / scale if scale else None

    improved_root = totals["improved_root"]
    broken_root = totals["broken_root"]
    improved_occ = totals["improved_occ"]
    broken_occ = totals["broken_occ"]
    lookup_improved = totals["lookup_improved_root"]
    lookup_broken = totals["lookup_broken_root"]
    has_runs = totals["n_run"] > 0
    if has_runs and latencies:
        latency_p50: float | None = _percentile(latencies, 0.5)
        latency_p95: float | None = _percentile(latencies, 0.95)
    else:
        latency_p50 = None
        latency_p95 = None
    return {
        "zero_must_fix_rate": rate(totals["zero_must"]),
        "at_most_one_polish_rate": rate(totals["at_most_one_polish"]),
        "deliverable_rate": rate(totals["deliverable"]),
        "must_fix_root_causes_total": totals["must_root"],
        "must_fix_occurrences_total": totals["must_occ"],
        "must_fix_root_causes_per_1k_source_scalars": density(totals["must_root"]),
        "must_fix_occurrences_per_1k_source_scalars": density(totals["must_occ"]),
        "polish_root_causes_total": totals["polish_root"],
        "polish_occurrences_total": totals["polish_occ"],
        "improved_root_causes": improved_root,
        "broken_regression_root_causes": broken_root,
        "unchanged_root_causes": totals["unchanged_root"],
        "new_error_root_causes": totals["new_root"],
        "net_gain_root_causes": improved_root - broken_root,
        "destruction_rate_root_causes": broken_root / improved_root if improved_root else None,
        "improved_occurrences": improved_occ,
        "broken_regression_occurrences": broken_occ,
        "unchanged_occurrences": totals["unchanged_occ"],
        "new_error_occurrences": totals["new_occ"],
        "net_gain_occurrences": improved_occ - broken_occ,
        "destruction_rate_occurrences": broken_occ / improved_occ if improved_occ else None,
        "lookup_must_fix_root_causes_total": totals["lookup_must_root"],
        "lookup_must_fix_root_causes_per_1k_source_scalars": density(totals["lookup_must_root"]),
        "lookup_improved_root_causes": lookup_improved,
        "lookup_broken_regression_root_causes": lookup_broken,
        "lookup_unchanged_root_causes": totals["lookup_unchanged_root"],
        "lookup_new_error_root_causes": totals["lookup_new_root"],
        "lookup_net_change_root_causes": lookup_improved - lookup_broken,
        "minimal_edit_chars_total": totals["edit_chars"],
        "minimal_edit_chars_per_1k_source_scalars": density(totals["edit_chars"]),
        "total_tokens": totals["tokens"] if has_runs else None,
        "total_llm_calls": totals["calls"] if has_runs else None,
        "tokens_per_document": totals["tokens"] / n if has_runs and n else None,
        "llm_calls_per_document": totals["calls"] / n if has_runs and n else None,
        "latency_ms_p50": latency_p50,
        "latency_ms_p95": latency_p95,
        "failure_rate": rate(totals["failed"]) if has_runs else None,
        "timeout_rate": rate(totals["timeout"]) if has_runs else None,
        "abstention_rate": rate(totals["abstention"]) if has_runs else None,
    }


def _round_metric_value(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return round(value, 4)
    return value


def _burden_arm_report(
    point: dict[str, Any],
    distribution: dict[str, list[float | int]],
) -> dict[str, Any]:
    def metric(key: str) -> dict[str, Any]:
        values = sorted(value for value in distribution.get(key, []) if value is not None)
        if values:
            low = values[int(0.025 * (len(values) - 1))]
            high = values[int(0.975 * (len(values) - 1))]
            ci95: list[Any] = [_round_metric_value(low), _round_metric_value(high)]
        else:
            ci95 = [None, None]
        return {"value": _round_metric_value(point.get(key)), "ci95": ci95}

    return {
        "deliverable": {
            "zero_must_fix_rate": metric("zero_must_fix_rate"),
            "at_most_one_polish_rate": metric("at_most_one_polish_rate"),
            "deliverable_rate": metric("deliverable_rate"),
        },
        "must_fix": {
            "root_causes_total": metric("must_fix_root_causes_total"),
            "occurrences_total": metric("must_fix_occurrences_total"),
            "root_causes_per_1k_source_scalars": metric(
                "must_fix_root_causes_per_1k_source_scalars"
            ),
            "occurrences_per_1k_source_scalars": metric(
                "must_fix_occurrences_per_1k_source_scalars"
            ),
        },
        "polish": {
            "root_causes_total": metric("polish_root_causes_total"),
            "occurrences_total": metric("polish_occurrences_total"),
        },
        "comparison": {
            "by_root_causes": {
                "improved": metric("improved_root_causes"),
                "broken_regression": metric("broken_regression_root_causes"),
                "unchanged": metric("unchanged_root_causes"),
                "new_error": metric("new_error_root_causes"),
                "net_gain": metric("net_gain_root_causes"),
                "destruction_rate": metric("destruction_rate_root_causes"),
            },
            "by_occurrences": {
                "improved": metric("improved_occurrences"),
                "broken_regression": metric("broken_regression_occurrences"),
                "unchanged": metric("unchanged_occurrences"),
                "new_error": metric("new_error_occurrences"),
                "net_gain": metric("net_gain_occurrences"),
                "destruction_rate": metric("destruction_rate_occurrences"),
            },
        },
        "lookup_burden": {
            "must_fix_root_causes_total": metric("lookup_must_fix_root_causes_total"),
            "must_fix_root_causes_per_1k_source_scalars": metric(
                "lookup_must_fix_root_causes_per_1k_source_scalars"
            ),
            "lookup_improved_root_causes": metric("lookup_improved_root_causes"),
            "lookup_broken_regression_root_causes": metric(
                "lookup_broken_regression_root_causes"
            ),
            "lookup_unchanged_root_causes": metric("lookup_unchanged_root_causes"),
            "lookup_new_error_root_causes": metric("lookup_new_error_root_causes"),
            "net_change_root_causes": metric("lookup_net_change_root_causes"),
        },
        "minimal_edit_chars": {
            "total": metric("minimal_edit_chars_total"),
            "per_1k_source_scalars": metric("minimal_edit_chars_per_1k_source_scalars"),
            "note": "minimal character edit distance; not a measure of work time",
        },
        "efficiency": {
            "total_tokens": metric("total_tokens"),
            "total_llm_calls": metric("total_llm_calls"),
            "tokens_per_document": metric("tokens_per_document"),
            "llm_calls_per_document": metric("llm_calls_per_document"),
            "latency_ms_p50": metric("latency_ms_p50"),
            "latency_ms_p95": metric("latency_ms_p95"),
            "failure_rate": metric("failure_rate"),
            "timeout_rate": metric("timeout_rate"),
            "abstention_rate": metric("abstention_rate"),
        },
    }


def _burden_table(
    doc_ids: Sequence[str],
    vectors_by_arm: dict[str, dict[str, tuple[int, ...]]],
    latencies_by_arm: dict[str, dict[str, float | None]],
    *,
    seed: int,
    bootstrap: int,
) -> dict[str, Any]:
    arms = [arm for arm in ARMS if arm in vectors_by_arm]
    n = len(doc_ids)
    if n == 0 or not arms:
        return {"documents": 0, "arms": {}}
    point: dict[str, dict[str, Any]] = {}
    totals_by_arm: dict[str, dict[str, int]] = {}
    vectors = {
        arm: [vectors_by_arm[arm][doc_id] for doc_id in doc_ids] for arm in arms
    }
    latency_values = {
        arm: [latencies_by_arm[arm][doc_id] for doc_id in doc_ids] for arm in arms
    }
    distribution: dict[str, dict[str, list[float | int]]] = {
        arm: {key: [] for key in _BURDEN_DERIVED_KEYS} for arm in arms
    }
    rng = random.Random(seed)
    for arm in arms:
        latencies = [value for value in latency_values[arm] if value is not None]
        totals = _sum_burden_vectors(vectors[arm], list(range(n)))
        totals_by_arm[arm] = totals
        point[arm] = _burden_derived(totals, latencies)
    for _ in range(bootstrap):
        indices = [rng.randrange(n) for _ in range(n)]
        for arm in arms:
            totals = _sum_burden_vectors(vectors[arm], indices)
            sampled_latencies = [
                latency_values[arm][index]
                for index in indices
                if latency_values[arm][index] is not None
            ]
            derived = _burden_derived(totals, sampled_latencies)
            for key in _BURDEN_DERIVED_KEYS:
                value = derived[key]
                if value is not None:
                    distribution[arm][key].append(value)
    return {
        "documents": n,
        "arms": {
            arm: {
                "documents": n,
                "source_non_empty_scalars": totals_by_arm[arm]["chars"],
                "runs": totals_by_arm[arm]["n_run"],
                **_burden_arm_report(point[arm], distribution[arm]),
            }
            for arm in arms
        },
    }


def aggregate_burden(
    records: Sequence[dict[str, Any]],
    *,
    runs: Sequence[dict[str, Any]] = (),
    corpus: Sequence[dict[str, Any]] = (),
    judge_id: str | None = None,
    seed: int = DEFAULT_SEED,
    bootstrap: int = 10_000,
) -> dict[str, Any]:
    """Aggregate problem-level annotations with paired document bootstrap."""
    if isinstance(bootstrap, bool) or not isinstance(bootstrap, int) or bootstrap < 1:
        raise EvalError("bootstrap resamples must be a positive integer")
    normalized = normalize_burden_annotations(records)
    judge_ids = list(normalized["judge_ids"])
    if judge_id is not None:
        if judge_id not in judge_ids:
            raise EvalError(f"judge {judge_id!r} is not in annotations {judge_ids}")
    elif len(judge_ids) == 1:
        judge_id = judge_ids[0]
    else:
        raise EvalError(
            f"annotations contain judges {judge_ids}; select one with --judge-id"
        )
    docs = normalized["by_judge"][str(judge_id)]
    if not docs:
        raise EvalError(f"no burden annotations for judge {judge_id!r}")
    arms = sorted({arm for (_, arm) in docs}, key=lambda arm: ARMS.index(arm))
    doc_sets = {
        arm: {doc_id for (doc_id, candidate_arm) in docs if candidate_arm == arm} for arm in arms
    }
    if any(doc_sets[arm] != doc_sets[arms[0]] for arm in arms):
        raise EvalError("burden arms must cover the same documents for paired bootstrap")
    doc_ids = sorted(doc_sets[arms[0]])

    corpus_by_id = {str(doc.get("id")): doc for doc in corpus}
    runs_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for record in runs:
        key = (str(record.get("doc_id")), str(record.get("arm")))
        if key in runs_by_key:
            raise EvalError(f"duplicate run record for {key[0]}/{key[1]}")
        runs_by_key[key] = record
    if runs:
        for arm in arms:
            run_docs = {
                doc_id for (doc_id, candidate_arm) in runs_by_key if candidate_arm == arm
            }
            if run_docs != doc_sets[arm]:
                missing_annotations = sorted(run_docs - doc_sets[arm])
                missing_runs = sorted(doc_sets[arm] - run_docs)
                raise EvalError(
                    f"runs and annotations disagree on documents for arm {arm} "
                    f"(missing annotations={missing_annotations[:5]}, "
                    f"missing runs={missing_runs[:5]})"
                )

    def _metadata_value(values: Sequence[Any], meta_name: str, doc_id: str) -> Any:
        present = [value for value in values if value is not None]
        if len({repr(value) for value in present}) > 1:
            raise EvalError(f"metadata disagree on {meta_name} for document {doc_id}")
        return present[0] if present else None

    doc_meta: dict[str, dict[str, Any]] = {}
    source_chars_by_key: dict[tuple[str, str], int] = {}
    for doc_id in doc_ids:
        layer_values: list[Any] = []
        direction_values: list[Any] = []
        split_values: list[Any] = []
        strata_values: list[Any] = []
        if corpus:
            if doc_id not in corpus_by_id:
                raise EvalError(f"burden annotation names document {doc_id}, not in the corpus")
            corpus_doc = corpus_by_id[doc_id]
            layer_values.append(corpus_doc.get("layer"))
            direction_values.append(corpus_doc.get("direction"))
            split_values.append(corpus_doc.get("split"))
            strata_values.append(corpus_doc.get("strata"))
        for arm in arms:
            entry = docs[(doc_id, arm)]
            layer_values.append(entry.get("layer"))
            direction_values.append(entry.get("direction"))
            split_values.append(entry.get("split"))
            strata_values.append(entry.get("strata"))
            run = runs_by_key.get((doc_id, arm))
            if run is not None:
                layer_values.append(run.get("layer"))
                direction_values.append(run.get("direction"))
                split_values.append(run.get("split"))
            chars_candidates: list[int] = []
            if entry.get("source_chars") is not None:
                chars_candidates.append(int(entry["source_chars"]))
            if run is not None and run.get("source_non_empty_scalars") is not None:
                chars_candidates.append(int(run["source_non_empty_scalars"]))
            if corpus:
                chars_candidates.append(
                    non_empty_scalars(str(corpus_by_id[doc_id].get("source") or ""))
                )
            if not chars_candidates:
                raise EvalError(
                    f"source character count is unavailable for {doc_id}/{arm}; "
                    "pass --runs or --corpus, or set source_chars in annotations"
                )
            if len(set(chars_candidates)) > 1:
                raise EvalError(
                    f"source character counts disagree for {doc_id}/{arm}: {chars_candidates}"
                )
            source_chars_by_key[(doc_id, arm)] = chars_candidates[0]
        doc_meta[doc_id] = {
            "layer": _metadata_value(layer_values, "layer", doc_id),
            "direction": _metadata_value(direction_values, "direction", doc_id),
            "split": _metadata_value(split_values, "split", doc_id),
            "strata": _metadata_value(strata_values, "strata", doc_id),
        }

    vectors_by_arm: dict[str, dict[str, tuple[int, ...]]] = {}
    latencies_by_arm: dict[str, dict[str, float | None]] = {}
    documents: list[dict[str, Any]] = []
    for arm in arms:
        vectors_by_arm[arm] = {}
        latencies_by_arm[arm] = {}
        for doc_id in doc_ids:
            entry = docs[(doc_id, arm)]
            run = runs_by_key.get((doc_id, arm))
            chars = source_chars_by_key[(doc_id, arm)]
            vector = _burden_vector(entry, chars, run)
            vectors_by_arm[arm][doc_id] = vector
            latency = None
            if run is not None and run.get("e2e_latency_ms") is not None:
                latency = float(run["e2e_latency_ms"])
            latencies_by_arm[arm][doc_id] = latency
            documents.append(
                {
                    "doc_id": doc_id,
                    "arm": arm,
                    "layer": doc_meta[doc_id]["layer"],
                    "direction": doc_meta[doc_id]["direction"],
                    "split": doc_meta[doc_id]["split"],
                    "strata": doc_meta[doc_id]["strata"],
                    "source_non_empty_scalars": chars,
                    "must_fix_root_causes": vector[_BURDEN_VECTOR_INDEX["must_root"]],
                    "must_fix_occurrences": vector[_BURDEN_VECTOR_INDEX["must_occ"]],
                    "polish_root_causes": vector[_BURDEN_VECTOR_INDEX["polish_root"]],
                    "lookup_must_fix_root_causes": vector[
                        _BURDEN_VECTOR_INDEX["lookup_must_root"]
                    ],
                    "minimal_edit_chars": vector[_BURDEN_VECTOR_INDEX["edit_chars"]],
                    "root_cause_ids": sorted(entry["problems"]),
                }
            )

    def table_for(subset: Sequence[str]) -> dict[str, Any]:
        return _burden_table(
            subset,
            vectors_by_arm,
            latencies_by_arm,
            seed=seed,
            bootstrap=bootstrap,
        )

    tables: dict[str, Any] = {"overall": table_for(doc_ids)}
    for layer in LAYERS:
        subset = [doc_id for doc_id in doc_ids if doc_meta[doc_id]["layer"] == layer]
        if subset:
            tables[f"layer:{layer}"] = table_for(subset)
    for direction in DIRECTIONS:
        subset = [doc_id for doc_id in doc_ids if doc_meta[doc_id]["direction"] == direction]
        if subset:
            tables[f"direction:{direction}"] = table_for(subset)
    for split in SPLITS:
        subset = [doc_id for doc_id in doc_ids if doc_meta[doc_id]["split"] == split]
        if subset:
            tables[f"split:{split}"] = table_for(subset)
    for label in STRATA:
        subset = [
            doc_id
            for doc_id in doc_ids
            if isinstance(doc_meta[doc_id]["strata"], (list, tuple))
            and label in doc_meta[doc_id]["strata"]
        ]
        if subset:
            tables[f"strata:{label}"] = table_for(subset)
    return {
        "schema": BURDEN_SCHEMA,
        "seed": seed,
        "bootstrap_resamples": bootstrap,
        "judge_id": judge_id,
        "arms": arms,
        "preregistered": {
            "document_weight": "equal",
            "bootstrap": "paired over documents, 95% percentile CI",
            "must_fix_density": "per 1,000 non-empty source scalars",
            "deliverable": "zero must-fix root causes and at most one polish root cause",
            "net_gain": "improved - broken_regression",
            "lookup_burden": "must_fix root causes with needs_lookup true",
            "minimal_edit_chars": "character edit distance, not work time",
        },
        "by_arm": tables["overall"]["arms"],
        "tables": tables,
        "documents": documents,
    }


def score_burden_command(args: argparse.Namespace) -> int:
    annotations = read_jsonl(args.annotations)
    runs = read_jsonl(args.runs) if args.runs else []
    corpus = read_jsonl(args.corpus) if args.corpus else []
    report = aggregate_burden(
        annotations,
        runs=runs,
        corpus=corpus,
        judge_id=args.judge_id,
        seed=args.seed,
        bootstrap=args.bootstrap,
    )
    write_json(args.out, report)
    return 0


# ---------------------------------------------------------------------------
# Two-judge root-cause agreement and divergence reconciliation
# ---------------------------------------------------------------------------


def _cohen_kappa(
    labels_a: Sequence[str], labels_b: Sequence[str], categories: Sequence[str]
) -> tuple[float, float]:
    """Return ``(observed_agreement, cohen_kappa)`` for paired labels."""
    if len(labels_a) != len(labels_b):
        raise EvalError("agreement labels must have the same length")
    n = len(labels_a)
    if n == 0:
        return 1.0, 1.0
    observed = sum(1 for left, right in zip(labels_a, labels_b) if left == right) / n
    expected = 0.0
    for category in categories:
        left = sum(1 for label in labels_a if label == category) / n
        right = sum(1 for label in labels_b if label == category) / n
        expected += left * right
    if abs(1.0 - expected) < 1e-12:
        # A degenerate margin: perfect agreement is the only informative value.
        return observed, 1.0 if observed == 1.0 else 0.0
    return observed, (observed - expected) / (1.0 - expected)


def _load_agreement_annotations(
    args: argparse.Namespace,
) -> tuple[dict[str, Any], str, str]:
    if args.annotations:
        normalized = normalize_burden_annotations(read_jsonl(args.annotations))
        judge_ids = list(normalized["judge_ids"])
        if len(judge_ids) != 2:
            raise EvalError(
                f"score-agreement needs exactly two judges in --annotations; found {judge_ids}"
            )
        judge_a = args.judge_a or judge_ids[0]
        judge_b = args.judge_b or judge_ids[1]
        if judge_a not in judge_ids or judge_b not in judge_ids or judge_a == judge_b:
            raise EvalError(f"judge selection {judge_a!r}/{judge_b!r} is not the pair {judge_ids}")
        return normalized, str(judge_a), str(judge_b)
    if args.annotations_a and args.annotations_b:
        judge_a = str(args.judge_a or "judge-a")
        judge_b = str(args.judge_b or "judge-b")
        if judge_a == judge_b:
            raise EvalError("judge-a and judge-b must differ")
        rows_a = [{**row, "judge_id": judge_a} for row in read_jsonl(args.annotations_a)]
        rows_b = [{**row, "judge_id": judge_b} for row in read_jsonl(args.annotations_b)]
        return normalize_burden_annotations([*rows_a, *rows_b]), judge_a, judge_b
    raise EvalError(
        "score-agreement needs --annotations with two judges, or --annotations-a and --annotations-b"
    )


_RESIDUAL_SEVERITY_LABELS = ("must_fix", "polish", "absent")
_RESIDUAL_SEVERITY_RANK = {"polish": 1, "must_fix": 2}


def _residual_class_label(problems: dict[str, Any], root_cause_class: str) -> str:
    """Highest residual severity of one class; resolved is not residual."""
    best = "absent"
    best_rank = 0
    for problem in problems.values():
        if problem["root_cause_class"] != root_cause_class:
            continue
        severity = str(problem["severity"])
        rank = _RESIDUAL_SEVERITY_RANK.get(severity, 0)
        if rank > best_rank:
            best = severity
            best_rank = rank
    return best


def _judge_annotation_counts(
    docs: dict[tuple[str, str], dict[str, Any]]
) -> dict[str, int]:
    problems = [problem for entry in docs.values() for problem in entry["problems"].values()]
    must = [problem for problem in problems if problem["severity"] == "must_fix"]
    polish = [problem for problem in problems if problem["severity"] == "polish"]
    resolved = [problem for problem in problems if problem["severity"] == "resolved"]
    return {
        "documents": len({doc_id for (doc_id, _arm) in docs}),
        "document_arms": len(docs),
        "must_fix_root_causes": len(must),
        "must_fix_occurrences": sum(int(problem["occurrence_count"]) for problem in must),
        "polish_root_causes": len(polish),
        "polish_occurrences": sum(int(problem["occurrence_count"]) for problem in polish),
        "resolved_root_causes": len(resolved),
        "resolved_occurrences": sum(int(problem["occurrence_count"]) for problem in resolved),
        "must_fix_lookup_root_causes": sum(
            1 for problem in must if problem["needs_lookup"]
        ),
        "minimal_edit_chars": sum(int(problem["minimal_edit_chars"]) for problem in problems),
    }


def _divergence_category(
    *,
    problem_a: dict[str, Any] | None,
    problem_b: dict[str, Any] | None,
    other_problems: dict[str, Any],
    explicit: str | None,
) -> str | None:
    if explicit:
        return explicit
    if problem_a and problem_b:
        if int(problem_a["occurrence_count"]) != int(problem_b["occurrence_count"]):
            return "counting_unit_or_dedupe"
        if problem_a["severity"] != problem_b["severity"]:
            return "severity_threshold"
        if (
            problem_a["needs_lookup"] != problem_b["needs_lookup"]
            or problem_a["comparison_outcome"] != problem_b["comparison_outcome"]
        ):
            if (
                problem_a["needs_lookup"]
                or problem_b["needs_lookup"]
                or problem_a["root_cause_class"] in OFFICIAL_FACT_CLASSES
                or problem_b["root_cause_class"] in OFFICIAL_FACT_CLASSES
            ):
                return "official_fact_check_difference"
            return "true_disagreement"
        if problem_a["root_cause_class"] != problem_b["root_cause_class"]:
            return "true_disagreement"
        if int(problem_a["minimal_edit_chars"]) != int(problem_b["minimal_edit_chars"]):
            return "true_disagreement"
        return None
    problem = problem_a or problem_b
    if problem is None:
        return None
    if any(
        candidate["root_cause_class"] == problem["root_cause_class"]
        for candidate in other_problems.values()
    ):
        return "counting_unit_or_dedupe"
    if problem["root_cause_class"] in OFFICIAL_FACT_CLASSES or problem["needs_lookup"]:
        return "official_fact_check_difference"
    if problem["severity"] == "polish":
        return "severity_threshold"
    return "true_disagreement"


def score_agreement(
    records: Sequence[dict[str, Any]],
    *,
    judge_a: str | None = None,
    judge_b: str | None = None,
    min_kappa: float = DEFAULT_MIN_KAPPA,
    reconciliation: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Compare two judges at root-cause level and reconcile their divergences."""
    normalized = normalize_burden_annotations(records)
    judge_ids = list(normalized["judge_ids"])
    selected_a = str(judge_a or (judge_ids[0] if judge_ids else ""))
    selected_b = str(judge_b or (judge_ids[1] if len(judge_ids) > 1 else ""))
    if selected_a == selected_b or selected_a not in judge_ids or selected_b not in judge_ids:
        raise EvalError(f"score-agreement needs two distinct judges; found {judge_ids}")
    docs_a = normalized["by_judge"][selected_a]
    docs_b = normalized["by_judge"][selected_b]
    if set(docs_a) != set(docs_b):
        missing_a = sorted(set(docs_b) - set(docs_a))
        missing_b = sorted(set(docs_a) - set(docs_b))
        raise EvalError(
            "judges must annotate the same documents/arms "
            f"(missing from A={missing_a[:5]}, missing from B={missing_b[:5]})"
        )
    root_units: list[dict[str, Any]] = []
    for key in sorted(docs_a):
        problems_a = docs_a[key]["problems"]
        problems_b = docs_b[key]["problems"]
        for root_id in sorted(set(problems_a) | set(problems_b)):
            problem_a = problems_a.get(root_id)
            problem_b = problems_b.get(root_id)
            root_units.append(
                {
                    "doc_id": key[0],
                    "arm": key[1],
                    "root_cause_id": root_id,
                    "problem_a": problem_a,
                    "problem_b": problem_b,
                }
            )
    matched_units = [
        unit for unit in root_units if unit["problem_a"] and unit["problem_b"]
    ]
    only_a_units = [
        unit for unit in root_units if unit["problem_a"] and not unit["problem_b"]
    ]
    only_b_units = [
        unit for unit in root_units if unit["problem_b"] and not unit["problem_a"]
    ]
    union_count = len(root_units)
    match_rate: float | None = (
        len(matched_units) / union_count if union_count else None
    )
    f1: float | None = (
        2.0 * len(matched_units)
        / (2.0 * len(matched_units) + len(only_a_units) + len(only_b_units))
        if union_count
        else None
    )
    attribute_agreement_rate: float | None = None
    matched_kappa: float | None = None
    if matched_units:
        attribute_agree = sum(
            1
            for unit in matched_units
            if unit["problem_a"]["severity"] == unit["problem_b"]["severity"]
            and unit["problem_a"]["root_cause_class"]
            == unit["problem_b"]["root_cause_class"]
        )
        attribute_agreement_rate = attribute_agree / len(matched_units)
        matched_kappa = _cohen_kappa(
            [str(unit["problem_a"]["severity"]) for unit in matched_units],
            [str(unit["problem_b"]["severity"]) for unit in matched_units],
            ["must_fix", "polish", "resolved"],
        )[1]
    grid_labels_a: list[str] = []
    grid_labels_b: list[str] = []
    for key in sorted(docs_a):
        problems_a = docs_a[key]["problems"]
        problems_b = docs_b[key]["problems"]
        for root_cause_class in ROOT_CAUSE_CLASSES:
            grid_labels_a.append(_residual_class_label(problems_a, root_cause_class))
            grid_labels_b.append(_residual_class_label(problems_b, root_cause_class))
    grid_count = len(grid_labels_a)
    confusion: dict[str, dict[str, int]] = {
        left: {right: 0 for right in _RESIDUAL_SEVERITY_LABELS}
        for left in _RESIDUAL_SEVERITY_LABELS
    }
    for label_a, label_b in zip(grid_labels_a, grid_labels_b):
        confusion[label_a][label_b] += 1
    if union_count == 0:
        observed: float | None = None
        kappa: float | None = None
    else:
        observed, kappa = _cohen_kappa(
            grid_labels_a, grid_labels_b, list(_RESIDUAL_SEVERITY_LABELS)
        )

    explicit_map: dict[tuple[str, str, str], str] = {}
    for index, row in enumerate(reconciliation, 1):
        if not isinstance(row, dict):
            raise EvalError(f"reconciliation row {index} must be an object")
        category = _normalize_divergence_category(
            row.get("category"), f"reconciliation row {index}"
        )
        key = (
            str(row.get("doc_id") or ""),
            str(row.get("arm") or ""),
            str(row.get("root_cause_id") or "").strip(),
        )
        if not all(key):
            raise EvalError(f"reconciliation row {index}: doc_id, arm and root_cause_id are required")
        explicit_map[key] = category
    unit_keys = {
        (unit["doc_id"], unit["arm"], unit["root_cause_id"])
        for unit in root_units
    }
    unknown_reconciliation = sorted(set(explicit_map) - unit_keys)
    if unknown_reconciliation:
        raise EvalError(
            f"reconciliation names unknown root causes: {unknown_reconciliation[:5]}"
        )

    divergence_rows: list[dict[str, Any]] = []
    for unit in root_units:
        problem_a = unit["problem_a"]
        problem_b = unit["problem_b"]
        explicit = explicit_map.get(
            (unit["doc_id"], unit["arm"], unit["root_cause_id"])
        )
        category_a = problem_a.get("divergence_category") if problem_a else None
        category_b = problem_b.get("divergence_category") if problem_b else None
        if category_a and category_b and category_a != category_b:
            raise EvalError(
                f"conflicting divergence_category for {unit['doc_id']}/{unit['arm']}/"
                f"{unit['root_cause_id']}: {category_a!r} vs {category_b!r}"
            )
        if explicit is None:
            explicit = str(category_a or category_b) if (category_a or category_b) else None
        key = (unit["doc_id"], unit["arm"])
        if problem_a:
            own_problems = docs_a[key]["problems"]
            other_problems_all = docs_b[key]["problems"]
        else:
            own_problems = docs_b[key]["problems"]
            other_problems_all = docs_a[key]["problems"]
        other_unmatched = {
            root_id: candidate
            for root_id, candidate in other_problems_all.items()
            if root_id not in own_problems
        }
        category = _divergence_category(
            problem_a=problem_a,
            problem_b=problem_b,
            other_problems=other_unmatched,
            explicit=explicit,
        )
        if category is None:
            continue
        divergence_rows.append(
            {
                "doc_id": unit["doc_id"],
                "arm": unit["arm"],
                "root_cause_id": unit["root_cause_id"],
                "category": category,
                "present_in": "both" if problem_a and problem_b else ("a" if problem_a else "b"),
                "severity_a": problem_a["severity"] if problem_a else None,
                "severity_b": problem_b["severity"] if problem_b else None,
                "class_a": problem_a["root_cause_class"] if problem_a else None,
                "class_b": problem_b["root_cause_class"] if problem_b else None,
                "needs_lookup_a": problem_a["needs_lookup"] if problem_a else None,
                "needs_lookup_b": problem_b["needs_lookup"] if problem_b else None,
                "outcome_a": problem_a["comparison_outcome"] if problem_a else None,
                "outcome_b": problem_b["comparison_outcome"] if problem_b else None,
                "occurrence_count_a": problem_a["occurrence_count"] if problem_a else None,
                "occurrence_count_b": problem_b["occurrence_count"] if problem_b else None,
            }
        )
    by_category = {category: 0 for category in DIVERGENCE_CATEGORIES}
    for row in divergence_rows:
        by_category[str(row["category"])] += 1
    counts_a = _judge_annotation_counts(docs_a)
    counts_b = _judge_annotation_counts(docs_b)
    difference = {
        key: counts_b[key] - counts_a[key]
        for key in counts_a
        if key != "documents" and key != "document_arms"
    }
    passed = kappa is not None and kappa >= min_kappa
    document_count = len({doc_id for (doc_id, _arm) in docs_a})
    if kappa is None:
        gate_message = (
            "no annotated problem units; annotate the calibration set before release"
        )
    elif passed:
        gate_message = "agreement meets the rubric gate"
    else:
        gate_message = (
            "root-cause agreement is below the kappa gate; calibrate the rubric before release"
        )
    return {
        "schema": AGREEMENT_SCHEMA,
        "judges": {"a": selected_a, "b": selected_b},
        "documents": document_count,
        "document_arms": len(docs_a),
        "units": union_count,
        "grid_units": grid_count,
        "fixed_grid": {
            "unit": "(doc_id, arm, root_cause_class)",
            "classes": list(ROOT_CAUSE_CLASSES),
            "labels": list(_RESIDUAL_SEVERITY_LABELS),
            "rule": "highest residual severity per class; resolved is not residual and labels absent",
        },
        "confusion": confusion,
        "cohen_kappa": round(kappa, 4) if kappa is not None else None,
        "pair_agreement_rate": round(observed, 4) if observed is not None else None,
        "root_cause_match_rate": round(match_rate, 4) if match_rate is not None else None,
        "root_cause_f1": round(f1, 4) if f1 is not None else None,
        "root_cause_id_counts": {
            "matched": len(matched_units),
            "only_a": len(only_a_units),
            "only_b": len(only_b_units),
            "union": union_count,
        },
        "matched_unit_attribute_agreement_rate": (
            round(attribute_agreement_rate, 4)
            if attribute_agreement_rate is not None
            else None
        ),
        "matched_only_kappa": round(matched_kappa, 4) if matched_kappa is not None else None,
        "min_kappa": min_kappa,
        "gate": {"passed": passed, "message": gate_message},
        "counts": {"judge_a": counts_a, "judge_b": counts_b, "difference_b_minus_a": difference},
        "divergence": {
            "total": len(divergence_rows),
            "by_category": by_category,
            "rows": divergence_rows,
        },
    }


def score_agreement_command(args: argparse.Namespace) -> int:
    if not 0.0 <= args.min_kappa <= 1.0:
        raise EvalError("--min-kappa must be between 0 and 1")
    normalized, judge_a, judge_b = _load_agreement_annotations(args)
    reconciliation = read_jsonl(args.reconciliation) if args.reconciliation else []
    rows = [
        {**entry, "judge_id": judge}
        for judge in (judge_a, judge_b)
        for entry in _judge_entries_as_rows(normalized, judge)
    ]
    report = score_agreement(
        rows,
        judge_a=judge_a,
        judge_b=judge_b,
        min_kappa=args.min_kappa,
        reconciliation=reconciliation,
    )
    write_json(args.out, report)
    if not report["gate"]["passed"]:
        if report["cohen_kappa"] is None:
            print(
                "error: no annotated problem units in the calibration set; "
                "annotate the calibration set before release",
                file=sys.stderr,
            )
        else:
            print(
                f"error: Cohen's kappa {report['cohen_kappa']} is below {args.min_kappa}; "
                "calibrate the burden rubric before release",
                file=sys.stderr,
            )
        return 3
    return 0


def _judge_entries_as_rows(normalized: dict[str, Any], judge_id: str) -> list[dict[str, Any]]:
    """Re-expand normalized judge entries for the shared agreement function."""
    rows: list[dict[str, Any]] = []
    for entry in normalized["by_judge"][judge_id].values():
        rows.append(
            {
                "doc_id": entry["doc_id"],
                "arm": entry["arm"],
                "judge_id": judge_id,
                "layer": entry.get("layer"),
                "direction": entry.get("direction"),
                "split": entry.get("split"),
                "strata": entry.get("strata"),
                "source_chars": entry.get("source_chars"),
                "problems": list(entry["problems"].values()),
            }
        )
    return rows


# ---------------------------------------------------------------------------
# Objective official-fact cards for blind review
# ---------------------------------------------------------------------------

_FACT_CARD_LIMIT = 64
_FACT_CARD_MATCH_FIELDS = ("surface", "source", "zh", "en", "term", "name")
_FACT_KIND_PRIORITY = {"entity": 0, "term": 1, "alias": 2}


def _fact_sort_key(fact: dict[str, Any]) -> tuple[int, int, str]:
    kind = str(fact.get("kind") or "card")
    priority = _FACT_KIND_PRIORITY.get(kind, 3)
    if kind == "alias":
        surfaces = [str(fact.get("surface") or "")]
    elif kind in ("entity", "term"):
        surfaces = [str(fact.get("zh") or ""), str(fact.get("en") or "")]
    else:
        surfaces = [str(fact.get(name) or "") for name in _FACT_CARD_MATCH_FIELDS]
    surface_length = max((len(value) for value in surfaces), default=0)
    return (priority, -surface_length, canonical_json(fact))


def _read_kb_fact_rows(
    knowledge_db: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read entity and alias rows from a read-only knowledge database."""
    if not knowledge_db.is_file():
        raise EvalError(f"knowledge database is missing: {knowledge_db}")
    try:
        import sqlite3

        connection = sqlite3.connect(f"file:{knowledge_db}?mode=ro", uri=True)
        try:
            def rows(table: str, columns: Sequence[str]) -> list[dict[str, Any]]:
                names = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
                present = [column for column in columns if column in names]
                if not present:
                    return []
                query = f"SELECT {', '.join(present)} FROM {table} ORDER BY {present[0]}"
                return [dict(zip(present, row)) for row in connection.execute(query)]

            entities = rows(
                "kb_entities",
                ("entity_id", "entity_type", "zh", "en", "context_gloss", "trust_tier"),
            )
            aliases = rows(
                "kb_aliases",
                ("entity_id", "alias_surface", "lang", "alias_kind", "trust_tier"),
            )
            return entities, aliases
        finally:
            connection.close()
    except EvalError:
        raise
    except Exception as exc:
        raise EvalError(f"cannot read knowledge database {knowledge_db}: {exc}") from exc


def load_fact_card_sources(
    *,
    terms_db: Path | None = None,
    knowledge_db: Path | None = None,
    fact_cards: Path | None = None,
) -> dict[str, Any]:
    """Load arm-independent official facts used to build blind fact cards."""
    sources: dict[str, Any] = {
        "schema": FACT_CARD_SCHEMA,
        "terms": [],
        "kb_entities": [],
        "kb_aliases": [],
        "cards": [],
    }
    if terms_db is not None:
        if not terms_db.is_file():
            raise EvalError(f"terms database is missing: {terms_db}")
        pairs, _surfaces = _read_term_surfaces(terms_db)
        sources["terms"] = pairs
    if knowledge_db is not None:
        sources["kb_entities"], sources["kb_aliases"] = _read_kb_fact_rows(knowledge_db)
    if fact_cards is not None:
        rows = read_jsonl(fact_cards)
        for index, row in enumerate(rows, 1):
            if not isinstance(row, dict):
                raise EvalError(f"fact card row {index} must be an object")
            if not any(row.get(name) for name in _FACT_CARD_MATCH_FIELDS):
                raise EvalError(
                    f"fact card row {index} needs one of {_FACT_CARD_MATCH_FIELDS}"
                )
        sources["cards"] = rows
    return sources


def build_fact_card(source: str, sources: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract only the official facts whose surface occurs in ``source``.

    The result depends on the source and the read-only reference data alone;
    it never reads an arm's output, so every blind judge sees the same card.
    """
    facts: list[dict[str, Any]] = []
    for zh, en, category in sources.get("terms") or []:
        if not (_present(str(zh), source) or _present(str(en), source)):
            continue
        facts.append(
            {
                "kind": "term",
                "zh": str(zh),
                "en": str(en),
                "category": str(category or ""),
            }
        )
    for entity in sources.get("kb_entities") or []:
        zh, en = str(entity.get("zh") or ""), str(entity.get("en") or "")
        if not (_present(zh, source) or _present(en, source)):
            continue
        facts.append(
            {
                "kind": "entity",
                "entity_id": str(entity.get("entity_id") or ""),
                "entity_type": str(entity.get("entity_type") or ""),
                "zh": zh,
                "en": en,
                "context_gloss": str(entity.get("context_gloss") or ""),
                "trust_tier": str(entity.get("trust_tier") or ""),
            }
        )
    for alias in sources.get("kb_aliases") or []:
        surface = str(alias.get("alias_surface") or "")
        if not _present(surface, source):
            continue
        facts.append(
            {
                "kind": "alias",
                "entity_id": str(alias.get("entity_id") or ""),
                "surface": surface,
                "lang": str(alias.get("lang") or ""),
                "alias_kind": str(alias.get("alias_kind") or ""),
                "trust_tier": str(alias.get("trust_tier") or ""),
            }
        )
    for row in sources.get("cards") or []:
        if not any(_present(str(row.get(name) or ""), source) for name in _FACT_CARD_MATCH_FIELDS):
            continue
        fact = {str(key): value for key, value in row.items()}
        fact.setdefault("kind", "card")
        facts.append(fact)
    unique: dict[str, dict[str, Any]] = {}
    for fact in facts:
        unique.setdefault(canonical_json(fact), fact)
    ordered = sorted(unique.values(), key=_fact_sort_key)
    return ordered[:_FACT_CARD_LIMIT]


def export_blind_command(args: argparse.Namespace) -> int:
    runs = read_jsonl(args.runs)
    packets, key = export_blind(runs, seed=args.seed)
    corpus = {str(doc["id"]): doc for doc in read_jsonl(args.corpus)} if args.corpus else {}
    fact_sources: dict[str, Any] | None = None
    if args.terms_db or args.knowledge_db or args.fact_cards:
        if not args.corpus:
            raise EvalError("--corpus is required when exporting official fact cards")
        fact_sources = load_fact_card_sources(
            terms_db=args.terms_db,
            knowledge_db=args.knowledge_db,
            fact_cards=args.fact_cards,
        )
    for packet in packets:
        entry = key["documents"][packet["blind_id"]]
        doc = corpus.get(entry["doc_id"])
        if doc is not None:
            packet["source"] = doc["source"]
        elif fact_sources is not None:
            raise EvalError(
                f"blind key document {entry['doc_id']} is not in the corpus"
            )
        if fact_sources is not None:
            facts = build_fact_card(str(packet.get("source") or ""), fact_sources)
            packet["official_facts"] = facts
            entry["official_facts_sha256"] = sha256_text(canonical_json(facts))
    packed = json.dumps(packets, ensure_ascii=False)
    for arm in ARMS:
        if re.search(rf'"{re.escape(arm)}"', packed):
            raise EvalError(f"blind packets leak the arm name {arm!r}")
    write_jsonl(args.out, packets)
    write_json(args.key_out, key)
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _add_common_output(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--out", type=Path, required=True, help="output file or directory")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    build = sub.add_parser("build-corpus", help="build and freeze the layered corpus")
    build.add_argument("--channel-posts", type=Path, default=None)
    build.add_argument("--channel-db-dir", type=Path, default=None)
    build.add_argument("--textmaps", type=Path, default=None)
    build.add_argument("--old-fixture", type=Path, default=None)
    build.add_argument("--seed", type=int, default=DEFAULT_SEED)
    build.add_argument("--max-official", type=int, default=96)
    build.add_argument("--max-long", type=int, default=12)
    build.add_argument("--max-channel", type=int, default=64)
    build.add_argument("--out-dir", type=Path, required=True)

    run = sub.add_parser("run", help="run the three arms")
    run.add_argument("--corpus", type=Path, required=True)
    run.add_argument("--manifest", type=Path, required=True)
    run.add_argument("--out-dir", type=Path, required=True)
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--max-requests", type=int, default=DEFAULT_MAX_REQUESTS)
    run.add_argument("--max-retries", type=int, default=0)
    run.add_argument("--max-corrective-calls-per-segment", type=int, default=1)
    run.add_argument("--long-text-input-limit", type=int, default=4096)
    run.add_argument("--base-url", default="")
    run.add_argument("--model", default="")
    run.add_argument("--provider", default="opencode-go-2")
    run.add_argument("--models-json", type=Path, default=Path.home() / ".pi" / "agent" / "models.json")
    run.add_argument("--auth-json", type=Path, default=Path.home() / ".pi" / "agent" / "auth.json")
    run.add_argument("--terms-db", type=Path, default=None)
    run.add_argument("--knowledge-db", type=Path, default=None)
    run.add_argument(
        "--parallel-examples", action="store_true",
        help="Enable bilingual passage retrieval for the candidate arm only.",
    )
    run.add_argument("--terms-sha256", default=None)
    run.add_argument("--knowledge-sha256", default=None)
    run.add_argument("--manifest-sha256", default=None)
    run.add_argument("--dev-sha256", default=None)
    run.add_argument("--holdout-sha256", default=None)
    run.add_argument("--prod-python", default=sys.executable)
    run.add_argument("--prod-src", type=Path, default=None)
    run.add_argument("--prod-rev", default="a8588cc5")
    run.add_argument("--timeout", type=float, default=45.0)
    run.add_argument("--seed", type=int, default=DEFAULT_SEED)
    run.add_argument("--layers", nargs="*", choices=LAYERS, default=None)

    objective = sub.add_parser("score-objective", help="zero-LLM objective checks")
    objective.add_argument("--runs", type=Path, required=True)
    objective.add_argument("--corpus", type=Path, required=True)
    objective.add_argument("--terms-db", type=Path, default=None)
    _add_common_output(objective)

    blind = sub.add_parser("export-blind", help="export anonymous A/B/C packets")
    blind.add_argument("--runs", type=Path, required=True)
    blind.add_argument("--corpus", type=Path, default=None)
    blind.add_argument("--terms-db", type=Path, default=None)
    blind.add_argument("--knowledge-db", type=Path, default=None)
    blind.add_argument("--fact-cards", type=Path, default=None)
    blind.add_argument("--seed", type=int, default=DEFAULT_SEED)
    blind.add_argument("--key-out", type=Path, required=True)
    _add_common_output(blind)

    aggregate = sub.add_parser("aggregate", help="apply the pre-registered judging rules")
    aggregate.add_argument("--key", type=Path, required=True)
    aggregate.add_argument("--judges", type=Path, required=True)
    aggregate.add_argument("--arbitrations", type=Path, default=None)
    aggregate.add_argument("--runs", type=Path, default=None)
    aggregate.add_argument("--corpus", type=Path, default=None)
    aggregate.add_argument("--objective", type=Path, default=None)
    aggregate.add_argument("--annotations", type=Path, default=None)
    aggregate.add_argument("--judge-id", default=None)
    aggregate.add_argument("--seed", type=int, default=DEFAULT_SEED)
    aggregate.add_argument("--bootstrap", type=int, default=10_000)
    _add_common_output(aggregate)

    burden = sub.add_parser("score-burden", help="aggregate problem-level human-edit burden")
    burden.add_argument("--annotations", type=Path, required=True)
    burden.add_argument("--runs", type=Path, default=None)
    burden.add_argument("--corpus", type=Path, default=None)
    burden.add_argument("--judge-id", default=None)
    burden.add_argument("--seed", type=int, default=DEFAULT_SEED)
    burden.add_argument("--bootstrap", type=int, default=10_000)
    _add_common_output(burden)

    agreement = sub.add_parser(
        "score-agreement",
        aliases=["reconcile-judges"],
        help="check two judges' root-cause agreement and reconcile divergences",
    )
    agreement.add_argument("--annotations", type=Path, default=None)
    agreement.add_argument("--annotations-a", type=Path, default=None)
    agreement.add_argument("--annotations-b", type=Path, default=None)
    agreement.add_argument("--judge-a", default=None)
    agreement.add_argument("--judge-b", default=None)
    agreement.add_argument("--reconciliation", type=Path, default=None)
    agreement.add_argument("--min-kappa", type=float, default=DEFAULT_MIN_KAPPA)
    _add_common_output(agreement)

    worker = sub.add_parser("_arm-worker", help=argparse.SUPPRESS)
    worker.add_argument("--prod-src", required=True)
    worker.add_argument("--job", required=True)
    worker.add_argument("--out", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "build-corpus":
            sources = CorpusSources(
                channel_posts=args.channel_posts,
                channel_db_dir=args.channel_db_dir,
                textmaps=args.textmaps,
                old_fixture=args.old_fixture,
                seed=args.seed,
                max_official=args.max_official,
                max_long=args.max_long,
                max_channel=args.max_channel,
            )
            manifest = build_corpus(sources, args.out_dir)
            print(json.dumps({"layers": manifest["layers"], "integrity": manifest["integrity"], "manifest_sha256": manifest["manifest_sha256"]}, ensure_ascii=False))
            return 0
        if args.command == "run":
            return run_command(args)
        if args.command == "score-objective":
            return score_objective_command(args)
        if args.command == "export-blind":
            return export_blind_command(args)
        if args.command == "aggregate":
            return aggregate_command(args)
        if args.command == "score-burden":
            return score_burden_command(args)
        if args.command in ("score-agreement", "reconcile-judges"):
            return score_agreement_command(args)
        if args.command == "_arm-worker":
            return arm_worker_main(args)
    except (EvalError, SecretLeakError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    raise AssertionError(f"unhandled command {args.command!r}")


if __name__ == "__main__":
    raise SystemExit(main())
