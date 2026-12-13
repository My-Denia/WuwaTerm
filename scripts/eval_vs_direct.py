#!/usr/bin/env python3
"""Minimal reproducible offline/live harness: Direct baseline vs WuwaTerm default."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
import contextvars
from dataclasses import asdict, dataclass
import json
import math
import os
from pathlib import Path
import random
import re
import sys
from tempfile import TemporaryDirectory
import time
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from wuwaterm.application import TranslationJob, review_pair, translate_request_async  # noqa: E402
from wuwaterm.constants import get_source_profile  # noqa: E402
from wuwaterm.data_source import SourceProvenance  # noqa: E402
from wuwaterm.db import create_database  # noqa: E402
from wuwaterm.english_plural import plural_forms  # noqa: E402
from wuwaterm.knowledge_builder import AliasSpec, EntitySpec, RelationSpec, create_knowledge_database  # noqa: E402
from wuwaterm.knowledge_db import compute_terms_db_revision  # noqa: E402
from wuwaterm.llm_transport import post_chat_completion  # noqa: E402
from wuwaterm.lookup import TermService  # noqa: E402
from wuwaterm.models import TermRecord  # noqa: E402
from wuwaterm.sentence import SentenceTranslator  # noqa: E402
from wuwaterm.structural_checks import check_segment_structure  # noqa: E402
from wuwaterm.translation_plan import OperationExecutionBudget  # noqa: E402

ARMS = ("direct_baseline", "wuwaterm_default")
VALID_DIRECTIONS = frozenset({"zh->en", "en->zh"})
_LOCK_LINE_RE = re.compile(r"^(__WUWA_TERM_[0-9a-f]{16}_\d+__) = (.+)$", re.MULTILINE)
_ACTIVE_CALL: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar("eval_active_call", default=None)


class BudgetExceededError(RuntimeError):
    """Raised immediately (fail-closed) when requests would exceed --max-requests."""


@dataclass(frozen=True)
class EvalSample:
    id: str
    category: str
    direction: str
    source: str
    expected_terms: tuple[str, ...]
    forbidden_terms: tuple[str, ...]
    notes: str


@dataclass(frozen=True)
class RequestTelemetry:
    arm: str
    sample_id: str
    latency_ms: float
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


class BudgetedTransport(httpx.AsyncBaseTransport):
    """Async transport enforcing --max-requests and recording token/latency telemetry."""

    def __init__(self, inner: httpx.AsyncBaseTransport, *, max_requests: int) -> None:
        self.inner, self.max_requests = inner, max_requests
        self.requests_made = 0
        self.records: list[RequestTelemetry] = []

    def ensure_budget(self) -> None:
        if self.requests_made >= self.max_requests:
            raise BudgetExceededError(f"request budget exhausted: {self.requests_made}/{self.max_requests}")

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.ensure_budget()
        self.requests_made += 1
        arm, sample_id = _ACTIVE_CALL.get() or ("unknown", "unknown")
        started = time.perf_counter()
        response = await self.inner.handle_async_request(request)
        body = await response.aread()
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        ptok = ctok = ttok = 0
        try:
            usage = json.loads(body.decode("utf-8")).get("usage") or {}
            ptok, ctok = int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)
            ttok = int(usage.get("total_tokens") or (ptok + ctok))
        except (ValueError, UnicodeDecodeError, TypeError):
            pass
        self.records.append(RequestTelemetry(arm, sample_id, elapsed_ms, ptok, ctok, ttok))
        return httpx.Response(status_code=response.status_code, headers=response.headers, content=body, request=request)

    async def aclose(self) -> None:
        await self.inner.aclose()


def load_dataset(path: Path) -> list[EvalSample]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    items = raw["samples"] if isinstance(raw, dict) and "samples" in raw else raw
    if not isinstance(items, list) or not items:
        raise ValueError(f"dataset {path} must contain a non-empty sample list")
    samples: list[EvalSample] = []
    seen_ids: set[str] = set()
    seen_sources: set[str] = set()
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"sample[{idx}] must be an object")
        for key in ("id", "category", "direction", "source", "notes"):
            if not isinstance(item.get(key), str) or (key != "notes" and not item[key].strip()):
                raise ValueError(f"sample[{idx}] missing valid string {key!r}")
        if item["direction"] not in VALID_DIRECTIONS:
            raise ValueError(f"sample[{idx}] invalid direction {item['direction']!r}")
        if item["id"] in seen_ids or item["source"] in seen_sources:
            raise ValueError(f"duplicate sample id/source at {item['id']!r}")
        seen_ids.add(item["id"])
        seen_sources.add(item["source"])
        expected, forbidden = item.get("expected_terms") or [], item.get("forbidden_terms")
        if not isinstance(expected, list) or not all(isinstance(x, str) and x for x in expected):
            raise ValueError(f"sample {item['id']!r} expected_terms must be a list of non-empty strings")
        if not isinstance(forbidden, list) or not all(isinstance(x, str) and x for x in forbidden):
            raise ValueError(f"sample {item['id']!r} forbidden_terms must be a list of non-empty strings")
        samples.append(EvalSample(item["id"], item["category"], item["direction"], item["source"], tuple(expected), tuple(forbidden), item["notes"]))
    return samples


_DRY_RUN_TERMS: tuple[tuple[str, str, str], ...] = (
    ("今汐", "Jinhsi", "resonator"), ("长离", "Changli", "resonator"), ("守岸人", "Shorekeeper", "resonator"), ("椿", "Camellya", "resonator"),
    ("心", "Hsin", "resonator"), ("忌炎", "Jiyan", "resonator"), ("吟霖", "Yinlin", "resonator"), ("维里奈", "Verina", "resonator"),
    ("卡卡罗", "Calcharo", "resonator"), ("相里要", "Xiangli Yao", "resonator"), ("折枝", "Zhezhi", "resonator"), ("珂莱塔", "Carlotta", "resonator"),
    ("菲比", "Phoebe", "resonator"), ("布兰特", "Brant", "resonator"), ("坎特蕾拉", "Cantarella", "resonator"), ("赞妮", "Zani", "resonator"),
    ("卡提希娅", "Cartethyia", "resonator"), ("漂泊者", "Rover", "core_term"), ("秧秧", "Yangyang", "resonator"), ("炽霞", "Chixia", "resonator"),
    ("秋水", "Aalto", "resonator"), ("桃祈", "Taoqi", "resonator"), ("散华", "Sanhua", "resonator"), ("丹瑾", "Danjin", "resonator"),
    ("凌阳", "Lingyang", "resonator"), ("安可", "Encore", "resonator"), ("渊武", "Yuanwu", "resonator"), ("白芷", "Baizhi", "resonator"),
    ("洛可可", "Roccia", "resonator"), ("夏空", "Ciaccona", "resonator"), ("露帕", "Lupa", "resonator"), ("莫特斐", "Mortefi", "resonator"),
    ("岁光", "Jué", "resonator"), ("先锋幼岩", "Vanguard Junrock", "echo"), ("声骸", "Echo", "core_term"), ("共鸣者", "Resonator", "core_term"),
    ("共鸣技能", "Resonance Skill", "core_term"), ("共鸣解放", "Resonance Liberation", "core_term"), ("变奏技能", "Intro Skill", "core_term"),
    ("延奏技能", "Outro Skill", "core_term"), ("谐度破坏", "Tune Break", "core_term"), ("今州", "Jinzhou", "location"),
    ("瑝珑", "Huanglong", "location"), ("黑海岸", "The Black Shores", "location"), ("黎那汐塔", "Rinascita", "location"),
    ("纹秋", "Autumntrace", "weapon"), ("奇幻变奏", "Variation", "weapon"), ("凝夜白霜", "Freezing Frost", "sonata_effect"),
    ("熔山裂谷", "Molten Rift", "sonata_effect"), ("彻空冥雷", "Void Thunder", "sonata_effect"), ("隐世回光", "Rejuvenating Glow", "sonata_effect"),
    ("星声", "Astrite", "item"), ("贝币", "Shell Credit", "item"),
)
_DRY_RUN_DEFAULT_OUTPUTS: dict[str, str] = {
    "zh-en-term-01": "Jinhsi and Changli met at the Jinzhou council hall to coordinate their Resonance Skill timing.",
    "zh-en-term-02": "Shorekeeper reminded Rover to verify Echo resonance effects before casting Resonance Liberation in The Black Shores.",
    "zh-en-term-03": "Jiyan equipped Autumntrace and cast Intro Skill, then swapped to Yinlin to trigger the Void Thunder set effect.",
    "zh-en-term-04": "Verina paired Rejuvenating Glow Echoes with Variation to provide steady healing and Outro Skill buffs.",
    "en-zh-term-01": "珂莱塔与菲比在黎那汐塔调查遗迹后施放了共鸣技能。",
    "en-zh-term-02": "布兰特施放共鸣解放，同时赞妮准备接续变奏技能。",
    "en-zh-term-03": "相里要与卡卡罗搭配彻空冥雷声骸组成双导电轮换。",
    "en-zh-term-04": "折枝装备凝夜白霜并触发延奏技能，为队友提供增益。",
    "zh-en-schar-01": "Camellya waited in the garden of The Black Shores for Rover and demonstrated her Resonance Skill.",
    "zh-en-schar-02": "Fresh toona sprouts mixed with tofu taste crisp around Qingming; simply cook with attentive heat control.",
    "zh-en-schar-03": "Resonator Hsin served as vanguard in this drill, and her Resonance Liberation boosts Electro DMG.",
    "zh-en-schar-04": "No matter what difficulties arise, keeping a kind and calm heart matters most.",
    "en-zh-schar-01": "椿在黑海岸的崖边等待与漂泊者切磋。",
    "en-zh-schar-02": "雨后，老院子里的红色山茶花早早盛开了。",
    "en-zh-schar-03": "心在进入模拟训练室前调整了声骸配置。",
    "en-zh-schar-04": "解决复杂工程缺陷时，保持镇定与专注最为重要。",
    "zh-en-lore-01": "Jinzhou Magistrate Jinhsi traveled with her mentor Changli to Mt. Firmament to investigate anomalies around Jué.",
    "zh-en-lore-02": "The Shorekeeper in The Black Shores logged every Tune Break reading and synced it with Rover.",
    "zh-en-lore-03": "Clear echoes rang through the empty cavern as the wandering traveler paused to listen.",
    "zh-en-lore-04": "Cantarella shares deep family ties with Cartethyia across the secret histories of Rinascita.",
    "en-zh-lore-01": "在瑝珑，忌炎负责协调防线，白芷则分析野外样本。",
    "en-zh-lore-02": "守岸人将谐度破坏遥测记录归档至黑海岸数据库供漂泊者查阅。",
    "en-zh-lore-03": "远处雷声隆隆响彻空旷峡谷，独行的旅人悄然走过。",
    "en-zh-lore-04": "坎特蕾拉与莫特斐比对了在黎那汐塔各地收集的历史共鸣记录。",
    "zh-en-num-01": "After Jinhsi casts her Resonance Skill, Spectro DMG increases by {0}% and ATK rises by +24.5% for 12s.",
    "zh-en-num-02": "<color=#FFD700>Camellya</color> gains 35% Resonance Liberation scaling, uses {0} energy, and reduces cooldown by -2.5s.",
    "zh-en-num-03": "Equipping 5-piece <color=#4FC3F7>Freezing Frost</color> increases Glacio DMG by 10% for 15s, stacking up to 3 times.",
    "zh-en-num-04": "This update requires 1800 MB of storage and raises the Resonator level cap to 90 (+10 levels).",
    "en-zh-num-01": "长离施放变奏技能后，热熔伤害提升{0}%，暴击率提高+18.5%，持续14秒。",
    "en-zh-num-02": "<color=#9C27B0>吟霖</color>使延奏技能倍率提升42%，消耗{0}点能量，并将延迟缩短-1.5秒。",
    "en-zh-num-03": "装备2件<color=#FF7043>熔山裂谷</color>套装可在20秒内提供+10%热熔伤害加成，覆盖4波攻击。",
    "en-zh-num-04": "服务器维护持续420分钟，补偿300星声与60000贝币。",
    "zh-en-dlg-01": "Yangyang: Rover, the Jinzhou watchtower is ahead; let us check our Echoes first.\n\nRover: Understood. Jiyan also sent word that Jinhsi is waiting in the council hall.",
    "zh-en-dlg-02": "Shorekeeper: The array in The Black Shores detected a new frequency anomaly.\n\nCamellya: Sounds fun—let us see how Rover handles it this time.",
    "zh-en-dlg-03": "Changli: Zhezhi, these scroll patterns match ancient Huanglong records.\n\nZhezhi: Yes, I will bring them back for Verina and Baizhi to inspect.",
    "zh-en-dlg-04": "Carlotta: Watch for Phoebe's clues while operating in Rinascita.\n\nZani: Relax, Brant is already waiting at the harbor.",
    "en-zh-dlg-01": "炽霞：漂泊者，补给车队已提前抵达今州。\n\n漂泊者：太好了，天黑前请秋水和桃祈一起清点货箱。",
    "en-zh-dlg-02": "散华：今汐大人，外面的暴雪已经封住了北侧隘口。\n\n今汐：明白了，通知丹瑾和凌阳改去内门巡逻。",
    "en-zh-dlg-03": "安可：卡卡罗说今天先锋幼岩声骸格外躁动。\n\n维里奈：趁渊武还没到，我们先测一下它们的频率读数。",
    "en-zh-dlg-04": "洛可可：夏空在黎那汐塔的舞台旁留下了一张新曲谱。\n\n露帕：先保管好，等坎特蕾拉核对完宾客名单再说。",
    "zh-en-gen-01": "A light rain fell this morning, leaving the plane trees along the street bright green.",
    "zh-en-gen-02": "Please verify third-quarter travel invoices and tax rate details before submitting the financial report.",
    "zh-en-gen-03": "The third-floor library study room closes at 9 PM every Friday; please gather your belongings in advance.",
    "zh-en-gen-04": "Slice the potatoes evenly and soak them in cold water for ten minutes so they stir-fry crisper.",
    "en-zh-gen-01": "清晨下了一场小雨，大道两旁的梧桐树显得格外翠绿。",
    "en-zh-gen-02": "提交报告前请再次核对第三季度的差旅票据和税费明细。",
    "en-zh-gen-03": "三楼阅览室每周五晚9点准时关闭。",
    "en-zh-gen-04": "把土豆均匀切片后用冷水浸泡十分钟再下锅翻炒。",
}
_DRY_RUN_DIRECT_OVERRIDES: dict[str, str] = {
    "zh-en-term-01": "Jinxi and Changli met in Jinzhou council hall to discuss resonance skill timing.",
    "zh-en-term-03": "Jiyan equipped Wenqiu and used Intro Skill, then switched to Yinlin for Thunder set.",
    "en-zh-term-01": "卡洛塔和菲比在里纳希塔调查遗迹后使用了共鸣技。",
    "zh-en-schar-02": "Fresh Camellya sprouts with tofu taste great around Qingming; cook with Hsin.",
    "zh-en-schar-03": "Resonator Xin served as vanguard in this drill, boosting Electro damage.",
    "en-zh-schar-02": "春雨过后，老院子里红色的椿早早盛开了。",
    "zh-en-lore-03": "Clear Echo rang through the empty cavern as the Rover paused to listen.",
    "zh-en-num-02": "Camellya gains 35% Resonance Liberation scaling, uses 0 energy, and cuts cooldown by 2.5s.",
}


def _build_dry_run_dbs(root: Path) -> tuple[Path, Path]:
    db_path, kb_path = root / "terms.db", root / "knowledge.db"
    prov = SourceProvenance("arikatsu", "https://example.invalid", "0" * 40, "3.7", "1", "1")
    records = [TermRecord(zh=z, en=e, category=c, source_file="eval_fixture.json", source_id=str(i), text_key=f"Eval_{i}") for i, (z, e, c) in enumerate(_DRY_RUN_TERMS, 1)]
    create_database(db_path, records, source_profile=get_source_profile("arikatsu"), source_provenance=prov)
    create_knowledge_database(
        kb_path, terms_db_revision=compute_terms_db_revision(db_path), source_provenance=prov,
        entities=[
            EntitySpec("resonator:1304", "resonator", "role.json", "1304", "今汐", "Jinhsi", context_gloss="今州令尹 / Magistrate of Jinzhou"),
            EntitySpec("resonator:1603", "resonator", "role.json", "1603", "椿", "Camellya", context_gloss="黑海岸共鸣者 / Black Shores Resonator"),
            EntitySpec("resonator:1311", "resonator", "role.json", "1311", "心", "Hsin", context_gloss="共鸣者 / Resonator"),
        ],
        aliases=[AliasSpec("resonator:1304", "今州令尹", "zh", "title")], contexts=[],
        relations=[RelationSpec("resonator:1304", "mentor", "resonator:1304", "lore.json", "Jinhsi_Changli")],
    )
    return db_path, kb_path


def _build_dry_run_transport() -> httpx.AsyncBaseTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        messages = payload.get("messages") or []
        sys_msg = str(messages[0].get("content") or "") if messages else ""
        user_msg = str(messages[-1].get("content") or "") if messages else ""
        arm, sample_id = _ACTIVE_CALL.get() or ("direct_baseline", "")
        text = _DRY_RUN_DIRECT_OVERRIDES[sample_id] if arm == "direct_baseline" and sample_id in _DRY_RUN_DIRECT_OVERRIDES else _DRY_RUN_DEFAULT_OUTPUTS.get(sample_id, user_msg)
        if arm == "wuwaterm_default":
            for placeholder, target_term in _LOCK_LINE_RE.findall(sys_msg):
                text = text.replace(target_term, placeholder, 1) if target_term in text else f"{text} {placeholder}"
        ptok, ctok = max(16, len(json.dumps(messages, ensure_ascii=False)) // 3), max(8, len(text) // 2)
        return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": "stop"}], "usage": {"prompt_tokens": ptok, "completion_tokens": ctok, "total_tokens": ptok + ctok}})
    return httpx.MockTransport(handler)


@contextmanager
def _scoped_llm_env(*, base_url: str, api_key: str, model: str):
    keys = ("WUWATERM_OPENAI_BASE_URL", "WUWATERM_OPENAI_API_KEY", "WUWATERM_OPENAI_MODEL")
    prev = {k: os.environ.get(k) for k in keys}
    os.environ["WUWATERM_OPENAI_BASE_URL"], os.environ["WUWATERM_OPENAI_API_KEY"], os.environ["WUWATERM_OPENAI_MODEL"] = base_url, api_key, model
    try:
        yield
    finally:
        for k, v in prev.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def _term_present(term: str, target: str, *, allow_plural: bool = False) -> bool:
    if not term.isascii():
        return term in target
    variants = (term, *plural_forms(term)) if allow_plural else (term,)
    return any(re.search(rf"(?<![A-Za-z0-9]){re.escape(v)}(?![A-Za-z0-9])", target, flags=re.IGNORECASE) is not None for v in variants)


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    pos = (len(sorted_vals) - 1) * (pct / 100.0)
    lo, hi = math.floor(pos), math.ceil(pos)
    return round(sorted_vals[lo] if lo == hi else sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo), 3)


def _score_sample(service: TermService, sample: EvalSample, target: str) -> dict[str, Any]:
    report = review_pair(service, sample.source, target, "en" if sample.direction == "zh->en" else "zh", review_version="review-v2")
    verdicts = {k: sum(1 for f in report.findings if f.verdict == v) for k, v in (("verified", "verified_constraint"), ("conflict", "confirmed_conflict"), ("needs_review", "needs_review"), ("not_evaluated", "not_evaluated"))}
    struct_rules = [f.rule_id for f in check_segment_structure(sample.source, target).findings]
    return {
        "output": target, "review_v2": verdicts,
        "expected_hits": sum(1 for t in sample.expected_terms if _term_present(t, target, allow_plural=True)),
        "expected_total": len(sample.expected_terms),
        "forbidden_hits": [t for t in sample.forbidden_terms if _term_present(t, target)],
        "structure_pass": not struct_rules, "structure_findings": struct_rules,
    }


def _aggregate_arm(samples: list[EvalSample], scores: dict[str, dict[str, Any]], telemetry: list[RequestTelemetry], arm: str) -> dict[str, Any]:
    ids = {s.id for s in samples}
    tel = [t for t in telemetry if t.arm == arm and t.sample_id in ids]
    lat = sorted(t.latency_ms for t in tel)
    ver = sum(scores[s.id]["review_v2"]["verified"] for s in samples)
    con = sum(scores[s.id]["review_v2"]["conflict"] for s in samples)
    nr = sum(scores[s.id]["review_v2"]["needs_review"] for s in samples)
    ne = sum(scores[s.id]["review_v2"]["not_evaluated"] for s in samples)
    ev, eh, et = ver + con + nr, sum(scores[s.id]["expected_hits"] for s in samples), sum(scores[s.id]["expected_total"] for s in samples)
    fs = [s for s in samples if s.forbidden_terms]
    fh = sum(1 for s in fs if scores[s.id]["forbidden_hits"])
    sp = sum(1 for s in samples if scores[s.id]["structure_pass"])
    return {
        "samples": len(samples), "requests": len(tel),
        "prompt_tokens": sum(t.prompt_tokens for t in tel), "completion_tokens": sum(t.completion_tokens for t in tel), "total_tokens": sum(t.total_tokens for t in tel),
        "latency_ms_p50": _percentile(lat, 50.0), "latency_ms_p95": _percentile(lat, 95.0),
        "review_verified": ver, "review_conflict": con, "review_needs_review": nr, "review_not_evaluated": ne,
        "term_accuracy": round(ver / ev, 4) if ev else None,
        "expected_term_hits": eh, "expected_term_total": et, "expected_term_rate": round(eh / et, 4) if et else None,
        "forbidden_hit_samples": fh, "forbidden_checked_samples": len(fs), "forbidden_hit_rate": round(fh / len(fs), 4) if fs else 0.0,
        "structure_pass_count": sp, "structure_pass_rate": round(sp / len(samples), 4) if samples else 0.0,
    }


def _compute_paired_diff(samples: list[EvalSample], per_arm: dict[str, dict[str, dict[str, Any]]], summaries: dict[str, dict[str, Any]]) -> dict[str, Any]:
    a, b = summaries["direct_baseline"]["overall"], summaries["wuwaterm_default"]["overall"]
    rank = lambda sc: (1 if sc["structure_pass"] else 0, 1 if not sc["forbidden_hits"] else 0, sc["expected_hits"] - sc["review_v2"]["conflict"] - sc["review_v2"]["needs_review"], sc["review_v2"]["verified"])  # noqa: E731
    wins = losses = ties = 0
    for s in samples:
        ra, rb = rank(per_arm["direct_baseline"][s.id]), rank(per_arm["wuwaterm_default"][s.id])
        wins, losses, ties = wins + (rb > ra), losses + (rb < ra), ties + (rb == ra)
    delta = lambda k: None if a[k] is None or b[k] is None else round(b[k] - a[k], 4)  # noqa: E731
    return {
        "term_accuracy_delta": delta("term_accuracy"), "expected_term_rate_delta": delta("expected_term_rate"),
        "forbidden_hit_rate_delta": round(b["forbidden_hit_rate"] - a["forbidden_hit_rate"], 4),
        "structure_pass_rate_delta": round(b["structure_pass_rate"] - a["structure_pass_rate"], 4),
        "requests_delta": b["requests"] - a["requests"], "total_tokens_delta": b["total_tokens"] - a["total_tokens"],
        "latency_ms_p50_delta": round(b["latency_ms_p50"] - a["latency_ms_p50"], 3), "wins": wins, "losses": losses, "ties": ties,
    }


def build_blind_packets(samples: list[EvalSample], per_arm: dict[str, dict[str, dict[str, Any]]], *, seed: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rng = random.Random(seed)
    order = list(samples)
    rng.shuffle(order)
    items, keys = [], []
    for idx, sample in enumerate(order, 1):
        bid = f"blind-{idx:03d}"
        pair = [("direct_baseline", per_arm["direct_baseline"][sample.id]["output"]), ("wuwaterm_default", per_arm["wuwaterm_default"][sample.id]["output"])]
        rng.shuffle(pair)
        items.append({"blind_id": bid, "category": sample.category, "direction": sample.direction, "source": sample.source, "candidate_a": pair[0][1], "candidate_b": pair[1][1]})
        keys.append({"blind_id": bid, "sample_id": sample.id, "candidate_a_arm": pair[0][0], "candidate_b_arm": pair[1][0]})
    return items, keys


def render_markdown(report: dict[str, Any]) -> str:
    meta, diff, a, b = report["meta"], report["paired_diff"], report["arms"]["direct_baseline"]["overall"], report["arms"]["wuwaterm_default"]["overall"]
    lines = [
        f"# WuwaTerm vs Direct Baseline ({'dry-run' if meta['dry_run'] else 'live'}, model={meta['model']})", "",
        f"Samples: {meta['sample_count']} | Max requests: {meta['max_requests']} | Total requests: {meta['total_requests']}", "",
        "| Metric | Direct Baseline | WuwaTerm Default | Delta (B - A) |", "| --- | ---: | ---: | ---: |",
        f"| review-v2 term accuracy | {a['term_accuracy']} | {b['term_accuracy']} | {diff['term_accuracy_delta']} |",
        f"| Expected term rate | {a['expected_term_rate']} | {b['expected_term_rate']} | {diff['expected_term_rate_delta']} |",
        f"| Forbidden hit rate | {a['forbidden_hit_rate']} | {b['forbidden_hit_rate']} | {diff['forbidden_hit_rate_delta']} |",
        f"| Structure pass rate | {a['structure_pass_rate']} | {b['structure_pass_rate']} | {diff['structure_pass_rate_delta']} |",
        f"| Requests | {a['requests']} | {b['requests']} | {diff['requests_delta']} |",
        f"| Total tokens | {a['total_tokens']} | {b['total_tokens']} | {diff['total_tokens_delta']} |",
        f"| Latency p50 / p95 (ms) | {a['latency_ms_p50']} / {a['latency_ms_p95']} | {b['latency_ms_p50']} / {b['latency_ms_p95']} | {diff['latency_ms_p50_delta']} (p50) |",
        "", f"Paired outcomes (WuwaTerm vs Direct): wins={diff['wins']}, losses={diff['losses']}, ties={diff['ties']}", "",
        "## By Direction", "", "| Direction | Arm | Term Acc | Expected | Forbidden | Structure | Requests | Tokens |", "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for direction in ("zh->en", "en->zh"):
        for arm in ARMS:
            r = report["arms"][arm]["by_direction"][direction]
            lines.append(f"| {direction} | {arm} | {r['term_accuracy']} | {r['expected_term_rate']} | {r['forbidden_hit_rate']} | {r['structure_pass_rate']} | {r['requests']} | {r['total_tokens']} |")
    return "\n".join(lines) + "\n"


async def _run_arms_async(samples: list[EvalSample], *, db_path: Path, knowledge_db_path: Path | None, transport: BudgetedTransport, model: str) -> tuple[dict[str, dict[str, dict[str, Any]]], list[RequestTelemetry]]:
    service = TermService(db_path)
    translator = SentenceTranslator(db_path, service=service, knowledge_db_path=knowledge_db_path, llm_transport=transport)
    per_arm: dict[str, dict[str, dict[str, Any]]] = {arm: {} for arm in ARMS}
    try:
        async with httpx.AsyncClient(transport=transport, timeout=45.0) as direct_client:
            for sample in samples:
                target_lang = "English" if sample.direction == "zh->en" else "Simplified Chinese"
                token = _ACTIVE_CALL.set(("direct_baseline", sample.id))
                try:
                    transport.ensure_budget()
                    direct_out = await post_chat_completion(
                        direct_client,
                        [{"role": "system", "content": f"You are a professional translator. Translate the user text faithfully into {target_lang}. Preserve line breaks, numbers, units, and inline tags/placeholders verbatim. Output only the translation."}, {"role": "user", "content": sample.source}],
                        purpose="eval_direct_baseline", model=model, temperature=0.0,
                    )
                finally:
                    _ACTIVE_CALL.reset(token)
                per_arm["direct_baseline"][sample.id] = _score_sample(service, sample, direct_out)

                token = _ACTIVE_CALL.set(("wuwaterm_default", sample.id))
                try:
                    transport.ensure_budget()
                    outcome = await translate_request_async(
                        service, translator, TranslationJob(text=sample.source, forced_to_chinese=(sample.direction == "en->zh")),
                        before_llm_call=transport.ensure_budget, execution_budget=OperationExecutionBudget.for_segments(1),
                        retrieval_mode="auto" if knowledge_db_path is not None else "off",
                    )
                    if outcome.failed:
                        raise RuntimeError(f"wuwaterm_default failed for {sample.id}: {outcome.error_code}")
                finally:
                    _ACTIVE_CALL.reset(token)
                per_arm["wuwaterm_default"][sample.id] = _score_sample(service, sample, outcome.text)
    finally:
        translator.close_knowledge_reader()
    return per_arm, transport.records


def run_evaluation(*, dataset_path: Path, dry_run: bool, db_path: Path | None, knowledge_db_path: Path | None, base_url: str | None, model: str, max_requests: int, seed: int = 0) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    if max_requests < 0:
        raise ValueError("--max-requests must be non-negative")
    samples = load_dataset(dataset_path)
    with TemporaryDirectory(prefix="wuwaterm-eval-") as tmp:
        active_db, active_kb = db_path, knowledge_db_path
        if active_db is None:
            if not dry_run:
                raise ValueError("--db is required in live mode")
            active_db, auto_kb = _build_dry_run_dbs(Path(tmp))
            active_kb = active_kb or auto_kb
        resolved_base = "https://dry-run.invalid/v1" if dry_run else (base_url or os.getenv("WUWATERM_OPENAI_BASE_URL") or os.getenv("OPENAI_BASE_URL") or "").strip()
        resolved_key = "dry-run-key" if dry_run else (os.getenv("WUWATERM_OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY") or "").strip()
        if not resolved_base or not resolved_key:
            raise ValueError("live mode requires --base-url (or WUWATERM_OPENAI_BASE_URL) and WUWATERM_OPENAI_API_KEY")
        transport = BudgetedTransport(_build_dry_run_transport() if dry_run else httpx.AsyncHTTPTransport(), max_requests=max_requests)
        with _scoped_llm_env(base_url=resolved_base, api_key=resolved_key, model=model):
            per_arm_scores, telemetry = asyncio.run(_run_arms_async(samples, db_path=active_db, knowledge_db_path=active_kb, transport=transport, model=model))
    categories = sorted({s.category for s in samples})
    arm_summaries = {
        arm: {
            "overall": _aggregate_arm(samples, per_arm_scores[arm], telemetry, arm),
            "by_direction": {d: _aggregate_arm([s for s in samples if s.direction == d], per_arm_scores[arm], telemetry, arm) for d in ("zh->en", "en->zh")},
            "by_category": {c: _aggregate_arm([s for s in samples if s.category == c], per_arm_scores[arm], telemetry, arm) for c in categories},
        }
        for arm in ARMS
    }
    blind_items, blind_key = build_blind_packets(samples, per_arm_scores, seed=seed)
    report = {
        "schema": "eval-vs-direct-report-v1",
        "meta": {"dry_run": dry_run, "model": model, "sample_count": len(samples), "max_requests": max_requests, "total_requests": transport.requests_made, "seed": seed},
        "arms": arm_summaries,
        "paired_diff": _compute_paired_diff(samples, per_arm_scores, arm_summaries),
        "samples": [{**asdict(s), "direct_baseline": per_arm_scores["direct_baseline"][s.id], "wuwaterm_default": per_arm_scores["wuwaterm_default"][s.id]} for s in samples],
    }
    return report, blind_items, blind_key


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate Direct Baseline vs WuwaTerm Default.")
    parser.add_argument("--dataset", type=Path, default=ROOT / "tests/fixtures/eval-vs-direct-v1.json")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--knowledge-db", type=Path, default=None)
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--model", default="deepseek-chat")
    parser.add_argument("--max-requests", type=int, default=200)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--md-out", type=Path, default=None)
    parser.add_argument("--blind-out", type=Path, default=None)
    parser.add_argument("--blind-key-out", type=Path, default=None)
    args = parser.parse_args(argv)
    try:
        report, blind_items, blind_key = run_evaluation(
            dataset_path=args.dataset, dry_run=args.dry_run, db_path=args.db, knowledge_db_path=args.knowledge_db,
            base_url=args.base_url, model=args.model, max_requests=args.max_requests, seed=args.seed,
        )
    except (BudgetExceededError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    md_text = render_markdown(report)
    for out_path, content in (
        (args.json_out, json.dumps(report, ensure_ascii=False, indent=2) + "\n"),
        (args.md_out, md_text),
        (args.blind_out, json.dumps(blind_items, ensure_ascii=False, indent=2) + "\n"),
        (args.blind_key_out, json.dumps(blind_key, ensure_ascii=False, indent=2) + "\n"),
    ):
        if out_path is not None:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(content, encoding="utf-8")
    if args.md_out is None:
        print(md_text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
