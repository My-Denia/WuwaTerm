"""``WUWATERM_TRANSLATION_THINKING_ZH_EN`` / ``_EN_ZH``: the reasoning fields a request carries.

Every case reads the JSON body the real transport POSTs to an ``httpx.MockTransport`` model.

The mode is an instruction and is sent as written, in both directions. Both
default to ``disabled`` (into Chinese since the 2026-12-14 G4 decision: the
measured ``omit`` default, provider thinking, timed out long manuscripts).
"""

from __future__ import annotations

import asyncio
import logging

import httpx
import pytest

from tests.test_api_semantic_review import FakeModel, configure_llm
from wuwaterm import llm_transport, translation_plan
from wuwaterm.sentence import (
    TRANSLATION_THINKING_EN_ZH_DEFAULT,
    _call_llm_async,
)

ZH_EN = "WUWATERM_TRANSLATION_THINKING_ZH_EN"  # requests translating Chinese into English
EN_ZH = "WUWATERM_TRANSLATION_THINKING_EN_ZH"  # requests translating English into Chinese
DISABLED = {"thinking": {"type": "disabled"}}
LOW = {"thinking": {"type": "enabled"}, "reasoning_effort": "low"}
HIGH = {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}
OMIT: dict = {}
BODY_KEYS = ["model", "messages", "temperature"]  # the request before the setting existed


def _post(
    monkeypatch,
    to_chinese: bool,
    env: dict[str, str] | None = None,
) -> tuple[dict, dict]:
    """One translation: the JSON body the mock model received, and the kwargs the transport call got."""
    configure_llm(monkeypatch, semantic_enabled=False)
    for name in (ZH_EN, EN_ZH):
        monkeypatch.delenv(name, raising=False)
    for name, mode in (env or {}).items():
        monkeypatch.setenv(name, mode)
    model, kwargs, real = FakeModel("ok"), [], llm_transport.post_chat_completion

    async def spy(client, messages, **options):
        kwargs.append(options)
        return await real(client, messages, **options)  # still the real request path

    monkeypatch.setattr(llm_transport, "post_chat_completion", spy)
    asyncio.run(
        _call_llm_async("x", (), to_chinese=to_chinese, transport=httpx.MockTransport(model))
    )
    assert model.calls == len(kwargs) == 1
    return model.body(), kwargs[0]


def test_defaults_disable_thinking_in_both_directions(monkeypatch):
    zh_en, zh_en_kwargs = _post(monkeypatch, False)
    en_zh, en_zh_kwargs = _post(monkeypatch, True)

    assert list(zh_en) == [*BODY_KEYS, "thinking"] and zh_en["thinking"] == DISABLED["thinking"]
    assert "reasoning_effort" not in zh_en and "max_tokens" not in zh_en
    assert zh_en_kwargs == {"purpose": "translation", "extra_body": DISABLED}
    # The measured default since the G4 decision is disabled into Chinese too:
    # omit let the provider think and long en->zh samples timed out.
    assert TRANSLATION_THINKING_EN_ZH_DEFAULT == "disabled"
    assert list(en_zh) == [*BODY_KEYS, "thinking"] and en_zh["thinking"] == DISABLED["thinking"]
    assert en_zh_kwargs == {"purpose": "translation", "extra_body": DISABLED}


def test_the_default_into_chinese_is_the_explicit_disabled_request(monkeypatch):
    """Nothing set and ``=disabled`` are the same request, in body and in kwargs."""
    default, default_kwargs = _post(monkeypatch, True)
    disabled, disabled_kwargs = _post(monkeypatch, True, {EN_ZH: "disabled"})

    assert default == disabled
    assert default_kwargs == disabled_kwargs == {
        "purpose": "translation",
        "extra_body": DISABLED,
    }
    assert list(default) == [*BODY_KEYS, "thinking"]


def test_an_explicit_disabled_and_omit_send_what_they_always_sent(monkeypatch):
    disabled, disabled_kwargs = _post(monkeypatch, True, {EN_ZH: "disabled"})
    omitted, omitted_kwargs = _post(monkeypatch, True, {EN_ZH: "omit"})

    assert disabled_kwargs == {"purpose": "translation", "extra_body": DISABLED}
    assert list(disabled) == [*BODY_KEYS, "thinking"]
    assert omitted_kwargs == {"purpose": "translation"}  # no extra_body keyword at all
    assert list(omitted) == BODY_KEYS


@pytest.mark.parametrize("var", [ZH_EN, EN_ZH])
def test_omit_sends_no_reasoning_field_in_either_direction(monkeypatch, var):
    body, kwargs = _post(monkeypatch, var == EN_ZH, {var: "omit"})

    assert list(body) == BODY_KEYS
    assert kwargs == {"purpose": "translation"}


@pytest.mark.parametrize("var", [ZH_EN, EN_ZH])
@pytest.mark.parametrize(
    ("mode", "extra"),
    [
        ("disabled", DISABLED),
        ("low", {"thinking": {"type": "enabled"}, "reasoning_effort": "low"}),
        ("high", {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}),
    ],
)
def test_a_mode_reaches_only_its_own_direction(monkeypatch, var, mode, extra):
    own = var == EN_ZH  # the setting's direction, as to_chinese
    default, _ = _post(monkeypatch, own)
    other_default = _post(monkeypatch, not own)

    body, _ = _post(monkeypatch, own, {var: mode})
    other = _post(monkeypatch, not own, {var: mode})

    # model, messages and temperature unchanged; only the reasoning fields move,
    # and they are exactly the ones the named mode sends.
    reasoning = ("thinking", "reasoning_effort")
    assert {key: value for key, value in body.items() if key not in reasoning} == {
        key: value for key, value in default.items() if key not in reasoning
    }
    assert {key: value for key, value in body.items() if key in reasoning} == extra
    assert other == other_default  # the other direction's body and kwargs did not move


@pytest.mark.parametrize("var", [ZH_EN, EN_ZH])
def test_an_unknown_mode_warns_naming_the_variable_and_uses_that_directions_default(
    monkeypatch, caplog, var
):
    default = _post(monkeypatch, var == EN_ZH)
    fallback = TRANSLATION_THINKING_EN_ZH_DEFAULT if var == EN_ZH else "disabled"

    with caplog.at_level(logging.WARNING, logger="wuwaterm.sentence"):
        unknown = _post(monkeypatch, var == EN_ZH, {var: "medium-ish"})

    assert unknown == default  # body and transport kwargs both
    assert [r.getMessage() for r in caplog.records] == [f"unknown {var}; using {fallback}"]


@pytest.mark.parametrize("var", [ZH_EN, EN_ZH])
def test_a_deployment_still_naming_auto_runs_the_default_and_is_told_why(
    monkeypatch, caplog, var
):
    """Settings of the retired ``auto`` routing must not stop a deployment."""
    monkeypatch.setattr(translation_plan, "_reported_retired_settings", set())
    default = _post(monkeypatch, var == EN_ZH)
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_AUTO_MAX_EFFORT", "max")

    with caplog.at_level(logging.WARNING, logger="wuwaterm.sentence"):
        leftover = _post(monkeypatch, var == EN_ZH, {var: "auto"})
        again = _post(monkeypatch, var == EN_ZH, {var: "auto"})

    assert leftover == again == default  # body and transport kwargs both
    assert [r.getMessage() for r in caplog.records] == [
        f"{var}=auto is no longer supported; using disabled",
        "WUWATERM_TRANSLATION_THINKING_AUTO_MAX_EFFORT is no longer supported and has no effect",
    ]


@pytest.mark.parametrize("var", [ZH_EN, EN_ZH])
def test_a_blank_mode_is_that_directions_default(monkeypatch, var):
    assert _post(monkeypatch, var == EN_ZH, {var: "  "}) == _post(monkeypatch, var == EN_ZH)

