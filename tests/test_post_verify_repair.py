"""One corrective call that makes an incomplete answer complete.

Only missing content and broken markup earn the call: a missing paragraph, a
lost ordinary placeholder, a lost or unbalanced tag. Wording never does. A
retry that does not strictly improve is thrown away, so a valid draft can
never become a failure. Paired tags have their own file,
``test_translation_tag_delivery.py``.
"""

from __future__ import annotations

import asyncio
import json
import re

import httpx
import pytest

from wuwaterm import request_trace
from wuwaterm.db import connect, initialize, insert_records
from wuwaterm.llm_transport import LLMTranslationError
from wuwaterm.models import TermRecord
from wuwaterm.protected_text import ProtectedStructure, ProtectedText
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.translation_plan import OperationExecutionBudget

SWITCH = "I guess {Male=he;Female=she} just arrived."


@pytest.fixture(autouse=True)
def _llm_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WUWATERM_OPENAI_BASE_URL", "https://llm.example.test/v1")
    monkeypatch.setenv("WUWATERM_OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "fixture")
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_ZH_EN", "omit")
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_EN_ZH", "omit")


def _record(zh: str, en: str, category: str = "resonator") -> TermRecord:
    return TermRecord(
        category=category,
        source_file="fixture.json",
        source_id=f"{zh}:{en}",
        text_key=f"{zh}:{en}",
        zh=zh,
        en=en,
    )


def _translator(
    tmp_path,
    records,
    answers,
    *,
    name="post-verify.db",
):
    path = tmp_path / name
    with connect(path) as conn:
        initialize(conn)
        conn.executemany(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            (("schema_version", "synthetic-v1"), ("source_commit", "fixture")),
        )
        insert_records(conn, records)
        conn.commit()
    calls: list[dict] = []
    scripted = list(answers)

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        calls.append(payload)
        answer = scripted[min(len(calls) - 1, len(scripted) - 1)]
        if callable(answer):
            answer = answer(payload)
        return httpx.Response(200, json={"choices": [{"message": {"content": answer}}]})

    translator = SentenceTranslator(
        path, llm_transport=httpx.MockTransport(handler)
    )
    return translator, calls


def _translate(translator, text: str, *, to_chinese: bool = True) -> str:
    async def run() -> str:
        try:
            return await translator.translate_async(text, to_chinese=to_chinese)
        finally:
            await translator.aclose()

    return asyncio.run(run())


def _traced(translator, call):
    """Run ``call`` inside one request trace and return ``(result, trace)``."""
    async def run():
        trace = request_trace.start()
        try:
            result = await call()
        finally:
            request_trace.reset()
            await translator.aclose()
        return result, trace

    return asyncio.run(run())


@pytest.mark.parametrize(("source", "draft"), [
    ("Wait .5 seconds.", "等待0.5秒。"),
    ("The odds are 50/50.", "概率五五开。"),
    ("Abby\n: Hello.", "阿布：你好。"),
    ("Hello. Goodbye.", "你好。\n\n再见。"),
    ("Jinhsi appears.", "她出现了。"),
    # A gender switch carries translated values: the official Chinese text
    # writes Chinese ones, and one wording may fit both.
    (SWITCH, "我想{Male=他；Female=她}刚到。"),
    (SWITCH, "我想{PlayerName}应该刚到。"),
    (SWITCH, "我想那个人刚到。"),
    # An invented token is not missing content, and no repair ever fixed one.
    ("Fusion damage rises.", "<Fusion>伤害提升。"),
    ("The skill deals damage.", "该技能造成{0}伤害。"),
])
def test_a_complete_draft_is_delivered_without_a_second_call(tmp_path, source, draft):
    translator, calls = _translator(tmp_path, (_record("今汐", "Jinhsi"),), (draft,))
    assert _translate(translator, source) == draft
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("source", "draft", "retry"),
    [
        ("Start.\n\nCollect 27 stones.\n\nFinish.", "开始。", "开始。\n\n收集27块石头。\n\n结束。"),
        # A dictionary name (Overclocking, Mars) used in its ordinary sense may
        # be worded either way: it never keeps a restored paragraph out.
        (
            'The player can use a skill by "Overclocking" the module.\n\nSetting',
            "玩家可以通过“Overclocking”该模块来使用技能。",
            "玩家可以通过“超频”该模块来使用技能。\n\n设定",
        ),
        (
            "The rover landed.\n\nMars has water.",
            "火星车着陆了。",
            "火星车着陆了。\n\n火星上有水。",
        ),
        # Neither does a gender switch written with Chinese values.
        (f"Start.\n\n{SWITCH}", "开始。", "开始。\n\n我想{Male=他；Female=她}刚到。"),
    ],
)
def test_a_retry_that_restores_missing_paragraphs_is_delivered(
    tmp_path, source, draft, retry
):
    translator, calls = _translator(
        tmp_path,
        (_record("超频", "Overclocking"), _record("马尔斯", "Mars")),
        (draft, retry),
    )
    assert _translate(translator, source) == retry
    assert len(calls) == 2
    repair_system = calls[1]["messages"][0]["content"]
    assert "paragraph_count_mismatch" in repair_system
    assert "{Male=" not in repair_system


def test_a_lost_ordinary_placeholder_is_restored(tmp_path):
    retry = "造成%s点伤害。"
    translator, calls = _translator(tmp_path, (), ("造成伤害。", retry))

    assert _translate(translator, "Deal %s damage.") == retry
    assert len(calls) == 2
    assert "lost the placeholder 「%s」" in calls[1]["messages"][0]["content"]


def test_a_repair_that_invents_a_new_token_is_reverted(tmp_path):
    draft = "造成伤害。"
    translator, calls = _translator(tmp_path, (), (draft, "造成%s点伤害{0}。"))

    assert _translate(translator, "Deal %s damage.") == draft
    assert len(calls) == 2


def test_segment_spends_at_most_two_llm_calls(tmp_path):
    # A retry that is just as incomplete is dropped, and it earns no second
    # retry: the segment budget is one corrective call on top of the first.
    translator, calls = _translator(tmp_path, (), ("开始。", "开始了。"))

    result, trace = _traced(
        translator,
        lambda: translator.translate_async("Start.\n\nFinish.", to_chinese=True),
    )
    assert result == "开始。"
    assert len(calls) == 2
    assert trace.post_verify_repair_attempts == 1
    assert trace.post_verify_repair_succeeded == 0


def test_the_protected_path_restores_missing_content(tmp_path):
    source = ProtectedText(
        ("", "Deal %s damage.\n\nFinish.", ""),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    opener, closer = re.findall(r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model())
    translator, calls = _translator(
        tmp_path,
        (),
        (f"{opener}造成伤害。{closer}", f"{opener}造成%s点伤害。\n\n结束。{closer}"),
    )

    final, _trace = _traced(
        translator,
        lambda: translator.translate_protected_async(source, to_chinese=True),
    )
    assert final.render() == "<b>造成%s点伤害。\n\n结束。</b>"
    assert len(calls) == 2


def test_paragraph_repair_post_expiry_is_a_local_timeout(tmp_path, monkeypatch):
    draft = "开始。"
    translator, _ = _translator(tmp_path, (), (draft,))
    translator.llm_timeout_seconds = 0.1
    translator.llm_max_transient_retries = 2
    budget = OperationExecutionBudget.for_segments(1, timeout_seconds=20)
    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1
        if calls > 1:
            await asyncio.Event().wait()
        return httpx.Response(200, json={"choices": [{"message": {"content": draft}}]})

    monkeypatch.setattr(translator, "_llm_transport", httpx.MockTransport(handler))
    result, trace = _traced(
        translator,
        lambda: asyncio.wait_for(translator.translate_async(
            "Start.\n\nFinish.", to_chinese=True,
            execution_budget=budget, propagate_errors=True,
        ), 2),
    )
    assert result == draft
    assert calls == 2
    assert trace.llm_outcomes == {"ok": 1, "timeout": 1}
    assert not trace.cancelled
    assert trace.stage == request_trace.STAGE_INIT


@pytest.mark.parametrize(
    ("remaining", "calls_left", "cancelled", "reason"),
    [
        (20, 0, False, "operation_budget"),
        (12, 1, False, "timeout"),
        (0, 1, False, "timeout"),
        (0, 0, True, "cancelled"),
    ],
)
def test_post_verify_never_delivers_placeholder_loss_on_budget_stop(
    tmp_path, remaining, calls_left, cancelled, reason
):
    translator, calls = _translator(tmp_path, (), ())
    budget = OperationExecutionBudget.for_segments(
        1, timeout_seconds=remaining, max_corrective_calls=calls_left,
    )
    if cancelled:
        budget.cancel()

    source, draft = "Deal %s damage.", "造成伤害。"
    policy = translator.request_policy(to_chinese=True)

    async def verify_draft():
        with pytest.raises(LLMTranslationError) as error:
            await translator._post_verified_translation(
                source, draft,
                request=translator._segment_request(
                    translator._prepare_unit(source, to_chinese=True),
                    to_chinese=True, context=None, before_llm_call=None,
                    policy=policy, execution_budget=budget, llm_config=None,
                ),
                answer=draft, before_llm_call=None, policy=policy,
                budget=budget.segment_budget(), execution_budget=budget,
            )
        assert error.value.reason == reason

    _, trace = _traced(translator, verify_draft)
    assert trace.cancelled is cancelled
    assert trace.budget_exhausted == int(reason == "operation_budget")
    assert not calls


@pytest.mark.parametrize("case", ["queue", "short", "cancel", "placeholder", "tag"])
def test_document_deadline_only_preserves_a_readable_draft(tmp_path, monkeypatch, case):
    source, draft = {
        "placeholder": ("Deal %s damage.", "造成伤害。"),
        "tag": ("The <te href=1>lighthouse</te> is lit.", "灯塔亮着。"),
    }.get(case, ("Start.\n\nFinish.", "开始。"))
    translator, calls = _translator(tmp_path, (), (draft,))
    translator.llm_timeout_seconds = 0.1 if case != "cancel" else 45.0
    now = [0.0]
    budget = OperationExecutionBudget.for_segments(1, timeout_seconds=20, clock=lambda: now[0])
    entered = asyncio.Event()

    class Slots(asyncio.Semaphore):
        async def acquire(self):
            if calls:
                entered.set()
                if case == "short":
                    now[0] = 6.0  # Below the 15 s admission minimum, still above headroom.
                else:
                    await asyncio.Event().wait()
            return await super().acquire()

    slots = Slots(1)
    monkeypatch.setattr(translator, "_current_llm_slots", lambda: slots)

    async def scenario():
        task = asyncio.create_task(translator.translate_async(
            source, to_chinese=True, execution_budget=budget, propagate_errors=True
        ))
        await asyncio.wait_for(entered.wait(), 2)
        if case == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif case in ("placeholder", "tag"):
            with pytest.raises(LLMTranslationError) as error:
                await asyncio.wait_for(task, 2)
            assert error.value.reason in ("timeout", "invalid_response")
        else:
            assert await asyncio.wait_for(task, 2) == draft

    _, trace = _traced(translator, scenario)
    assert trace.stage == (
        request_trace.STAGE_LLM_SLOT_WAIT if case == "cancel" else request_trace.STAGE_INIT
    )
    assert len(calls) == 1
    assert budget.calls_used == 1
