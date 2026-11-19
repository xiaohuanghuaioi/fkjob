from pathlib import Path

import pytest

from app.ai.provider import Provider
from app.domain.greetings import report_context
from app.domain.profile import report_facts
from app.domain.tailoring import job_focus

JD = """1.精通快游戏开发流程，负责快游戏各种接口设计、开发和维护；
2.有多款快游戏开发经验，精通各种快应用技术关键点；
3.精通HTML5/CSS3/JQuery等多款相关技术；
4.有良好的学习能力，能够适应工作压力；
5.有良好的沟通技能与团队合作能力；
6.对新技术充满热情，热衷尝试各种新技术。"""
BAD = "我主导过 PDF2App 前端工作台，负责 React/TypeScript 页面、异步构建任务、预览与任务恢复；在会议助手中维护 WebSocket 实时转写。快游戏接口与发布链路我尚无直接项目经验，但上述经验可迁移。"
GOOD = "您好，我主导 PDF2App 前端，负责小游戏模板与生成接口接入，覆盖知识问答、推理侦探和图鉴收集，并接入 OpenGame 与 Phaser/Vite 脚手架，支持游戏生成后的构建检查、预览和发布，希望进一步沟通。"


@pytest.mark.parametrize(
    ("title", "description", "expected"),
    [
        ("快游戏前端工程师", JD, ["frontend", "game"]),
        ("游戏全栈工程师", "游戏生成和前后端接口", ["frontend", "backend", "game"]),
        ("AI前端工程师", "负责小游戏开发及模型接入", ["frontend", "ai_application", "game"]),
        ("软件工程师", JD, ["game"]),
        ("前端工程师", "React 管理后台，为游戏公司客户提供财务报表", ["frontend"]),
    ],
)
def test_game_direction_comes_from_role_and_responsibilities(title, description, expected):
    assert job_focus({"title": title, "description": description})["evidenceAreas"] == expected


def test_game_retrieval_prefers_implementation_and_keeps_knowledge_quiz_heading(tmp_path):
    projects = tmp_path / "projects"
    projects.mkdir()
    (projects / "game.md").write_text(
        "# PDF2App\n## 知识问答游戏模板\n"
        "负责知识问答、推理侦探、图鉴收集的游戏模板接入，OpenGame 生成与 Phaser/Vite 脚手架。\n"
        "## 面试问答\n不能检索的面试答案。\n"
    )
    (projects / "audio.md").write_text(
        "# 会议助手\n## 工作台\n"
        + "React 前端接口开发维护 HTML5 CSS3 JQuery WebSocket 会议转写。" * 30
    )
    (tmp_path / "project-ownership.json").write_text(
        '{"reports":["game.md","audio.md"],"statement":"本人主要负责"}'
    )
    rows = report_context(
        tmp_path, {"title": "快游戏前端工程师", "description": JD}, report_facts(tmp_path)
    )
    assert any("知识问答游戏模板" in row["section"] for row in rows[:2])
    assert any(Path(r["source"]).name == "game.md" for r in rows[:2])
    assert not any("不能检索的面试答案" in r["excerpt"] for r in rows)


def inputs():
    facts = [
        {"id": "front", "project": "PDF2App", "text": "主导前端", "tags": []},
        {"id": "game", "project": "PDF2App", "text": "负责游戏生成", "tags": []},
    ]
    reports = [
        {"id": "workspace", "factIds": ["front"], "excerpt": "React 工作台和异步状态"},
        {
            "id": "game-source",
            "factIds": ["game"],
            "excerpt": "OpenGame、Phaser/Vite 游戏生成，知识问答与图鉴收集模板",
        },
    ]
    return facts, reports


async def test_unrelated_game_greeting_is_corrected_using_game_evidence_once(tmp_path, monkeypatch):
    provider = Provider(tmp_path)
    facts, reports = inputs()
    calls = []

    async def fake(settings, system, data):
        calls.append(data)
        if len(calls) == 1:
            return {"text": BAD, "factIds": ["front"], "sourceIds": ["workspace"]}
        assert "游戏相关实现" in data["validationFeedback"]
        return {"text": GOOD, "factIds": ["game"], "sourceIds": ["game-source"]}

    monkeypatch.setattr(provider, "call", fake)
    result = await provider.greeting(
        {}, {"title": "快游戏前端工程师", "description": JD}, facts, reports
    )
    assert result.text == GOOD and len(calls) == 2
    assert result.sourceIds == ["game-source"]


async def test_repeated_unrelated_drafts_are_rejected_instead_of_saved(tmp_path, monkeypatch):
    provider = Provider(tmp_path)
    facts, reports = inputs()
    calls = 0

    async def fake(*args):
        nonlocal calls
        calls += 1
        return {"text": BAD, "factIds": ["front"], "sourceIds": ["workspace"]}

    monkeypatch.setattr(provider, "call", fake)
    with pytest.raises(ValueError, match="游戏相关实现"):
        await provider.greeting(
            {}, {"title": "快游戏前端工程师", "description": JD}, facts, reports
        )
    assert calls == 2


async def test_game_evidence_is_not_forced_into_unrelated_frontend_roles(tmp_path, monkeypatch):
    provider = Provider(tmp_path)
    facts, reports = inputs()

    async def fake(*args):
        return {
            "text": "您好，我主导 PDF2App 前端工作台，负责复杂页面、异步状态与任务恢复，希望进一步沟通。",
            "factIds": ["front"],
            "sourceIds": ["workspace"],
        }

    monkeypatch.setattr(provider, "call", fake)
    result = await provider.greeting(
        {}, {"title": "前端工程师", "description": "React 工作台和状态管理"}, facts, reports
    )
    assert result.factIds == ["front"]


async def test_resume_uses_the_same_game_evidence_requirement(tmp_path, monkeypatch):
    provider = Provider(tmp_path)
    facts, reports = inputs()
    calls = 0

    async def fake(settings, system, data):
        nonlocal calls
        calls += 1
        statement = (
            {"text": BAD, "factIds": ["front"], "sourceIds": ["workspace"]}
            if calls == 1
            else {"text": GOOD, "factIds": ["game"], "sourceIds": ["game-source"]}
        )
        return {"summary": statement, "projects": [{"project": "PDF2App", "bullets": [statement]}]}

    monkeypatch.setattr(provider, "call", fake)
    result = await provider.resume(
        {}, {"title": "快游戏前端工程师", "description": JD}, facts, reports
    )
    assert result.projects[0].bullets[0].sourceIds == ["game-source"] and calls == 2
