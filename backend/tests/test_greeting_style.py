from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.ai.provider import GreetingDraft, Provider


@pytest.mark.parametrize("prefix", ["", "你好，", "您好，"])
def test_salutation_is_present_exactly_once(prefix):
    body = "我主导过港口照明系统前端，用 Three.js 做三维展示，用 GSAP 做动画。方便聊聊吗？"
    draft = GreetingDraft(text="  " + prefix + body + "  ", factIds=["f"], sourceIds=["r"])
    assert draft.text == (prefix or "您好，") + body
    assert draft.text.startswith(("你好", "您好"))


def test_salutation_does_not_bypass_length_or_type_validation():
    for text in ("", "太短了", 123, "我" * 350):
        with pytest.raises(ValidationError):
            GreetingDraft(text=text, factIds=["f"], sourceIds=["r"])


async def test_plain_style_repairs_corporate_copy_once_without_changing_evidence(
    tmp_path, monkeypatch
):
    provider = Provider(tmp_path)
    calls = []
    direct = "你好，我主导过港口照明系统前端，用 Three.js 做三维展示，动画用 GSAP，也做了设备状态更新和远程控制。想了解一下这个岗位。"

    async def fake(settings, system, data):
        assert "第一条微信" in system and "100—180" in system
        assert "技术栈要明确写出来" in system and "不要为了简短省掉 JD 核心" in system
        assert "先识别 JD" in system and "个人职责以 facts 为准" in system
        calls.append(data)
        return {
            "text": direct
            if len(calls) > 1
            else "您好，我的技术能力与岗位高度契合，可赋能团队，完成全链路交付。",
            "factIds": ["f"],
            "sourceIds": ["r"],
        }

    monkeypatch.setattr(provider, "call", fake)
    facts = [{"id": "f", "project": "港口", "text": "主导前端", "tags": []}]
    reports = [{"id": "r", "factIds": ["f"], "excerpt": "Three.js GSAP"}]
    result = await provider.greeting(
        {}, {"title": "3D前端工程师", "description": "Three.js GSAP"}, facts, reports
    )
    assert result.text == direct and result.factIds == ["f"] and result.sourceIds == ["r"]
    assert len(calls) == 2 and "套话" in calls[1]["validationFeedback"]


async def test_missing_salutation_is_fixed_without_an_extra_model_call(tmp_path, monkeypatch):
    call = AsyncMock(
        return_value={
            "text": "我主导过港口照明系统前端，用 Three.js 做三维展示，动画用 GSAP。想了解一下这个岗位。",
            "factIds": ["f"],
            "sourceIds": ["r"],
        }
    )
    provider = Provider(tmp_path)
    monkeypatch.setattr(provider, "call", call)
    result = await provider.greeting(
        {},
        {"title": "前端", "description": "3D"},
        [{"id": "f", "project": "港口", "text": "主导前端", "tags": []}],
        [{"id": "r", "factIds": ["f"], "excerpt": "Three.js GSAP"}],
    )
    assert result.text.startswith("您好，")
    call.assert_awaited_once()


async def test_unsupported_tenure_is_rewritten_without_losing_stack(tmp_path, monkeypatch):
    provider = Provider(tmp_path)
    call = AsyncMock(
        side_effect=[
            {
                "text": "您好，我有五年前端经验，用 React 和 TypeScript 做过金融平台，也用 Three.js 做过港口三维展示。",
                "factIds": ["f"],
                "sourceIds": ["r"],
            },
            {
                "text": "您好，我用 React 和 TypeScript 做过金融平台，也用 Three.js 做过港口三维展示。方便聊聊吗？",
                "factIds": ["f"],
                "sourceIds": ["r"],
            },
        ]
    )
    monkeypatch.setattr(provider, "call", call)
    result = await provider.greeting(
        {},
        {"title": "前端", "description": "React TypeScript Three.js"},
        [{"id": "f", "project": "项目", "text": "主导前端", "tags": []}],
        [{"id": "r", "factIds": ["f"], "excerpt": "React TypeScript Three.js"}],
    )
    assert "五年" not in result.text
    assert all(stack in result.text for stack in ("React", "TypeScript", "Three.js"))
    assert "年限" in call.await_args.args[2]["validationFeedback"]
