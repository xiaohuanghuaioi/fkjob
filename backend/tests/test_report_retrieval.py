import json
import shutil
from pathlib import Path

import pytest

from app.ai.provider import Provider
from app.domain.greetings import fingerprint, job_context, model_draft_current, report_context
from app.domain.profile import load_profile, report_facts, sync_report_facts

ROOT = Path("/Users/xiaohuanghua/Documents/hhh/2026/resume/misc/reports/resume-memect")


@pytest.mark.parametrize(
    ("title", "description", "report"),
    [
        (
            "文档前端工程师",
            "Vue3 TypeScript PDF.js 坐标转换、原文双向定位和表格人工校正",
            "01-文档解析与OCR平台.md",
        ),
        (
            "AI应用全栈工程师",
            "Python FastAPI 文档语义分块、知识抽取、Skills生成、SKIP LOCKED 多实例调度和 Redis Lua 并发槽",
            "16-ToSkill后端-文档转Skills知识生产.md",
        ),
        (
            "音视频前端工程师",
            "React WebSocket 实时转写、录音、PCM 音频采集、WaveSurfer 时间轴",
            "08-会议助手.md",
        ),
        (
            "文档编辑器前端",
            "OnlyOffice TypeScript 插件、批注、修订、书签 Range 和 postMessage 跨窗口通信",
            "09-onlyoffice-审阅插件.md",
        ),
        (
            "AI应用开发工程师",
            "负责 Agent 核心架构设计，智能体任务规划与执行，优化多轮对话和模型调用链路，熟悉 LangChain 和 Prompt。",
            "17-Skills2App后端-PDF2App构建与Runtime平台.md",
        ),
    ],
)
def test_jd_retrieves_different_project_reports(tmp_path, title, description, report):
    # Keep coverage of the legacy report fallback when no handbook is configured.
    shutil.copytree(ROOT / "projects", tmp_path / "projects")
    shutil.copy2(ROOT / "project-ownership.json", tmp_path / "project-ownership.json")
    profile = load_profile(tmp_path)
    rows = report_context(tmp_path, {"title": title, "description": description}, profile["facts"])
    assert report in {Path(row["source"]).name for row in rows[:3]}
    assert len(rows) <= 10
    assert all("问答" not in row["section"] for row in rows)
    assert all("面试题" not in row["section"] for row in rows)
    assert all("面试讲述" not in row["section"] for row in rows)


def test_ownership_is_scoped_to_manifest_and_changes_require_review(tmp_path):
    projects = tmp_path / "projects"
    projects.mkdir()
    (projects / "owned.md").write_text("# 自有项目\n## 工作\nWebSocket 音频转写")
    (projects / "other.md").write_text("# 他人的项目\n所有技术都很厉害")
    manifest = tmp_path / "project-ownership.json"
    manifest.write_text(json.dumps({"reports": ["owned.md"], "statement": "本人主要负责"}))
    profile = {"facts": []}
    sync_report_facts(profile, tmp_path)
    assert len(profile["facts"]) == 1
    fact = profile["facts"][0]
    assert fact["status"] == "confirmed" and fact["ownership"] == "本人主要负责"
    fact["status"] = "excluded"
    sync_report_facts(profile, tmp_path)
    assert profile["facts"][0]["status"] == "excluded"
    fact = profile["facts"][0]
    fact["status"] = "confirmed"
    (projects / "owned.md").write_text("# 自有项目\n## 工作\n新的实现")
    sync_report_facts(profile, tmp_path)
    assert profile["facts"][0]["status"] == "review"
    assert (
        report_context(tmp_path, {"title": "前端", "description": "实现"}, profile["facts"]) == []
    )


def test_report_exclusion_cannot_be_bypassed_by_old_summary():
    profile = load_profile(ROOT)
    owned = next(f for f in profile["facts"] if f.get("reportFile") == "01-文档解析与OCR平台.md")
    owned["status"] = "excluded"
    rows = report_context(
        ROOT, {"title": "前端", "description": "PDF.js 原文坐标转换"}, profile["facts"]
    )
    assert all(
        row.get("projectReport", Path(row["source"]).name) != owned["reportFile"] for row in rows
    )


async def test_frontend_draft_does_not_require_unrelated_backend(tmp_path, monkeypatch):
    provider = Provider(tmp_path)
    facts = [
        {"id": "front", "project": "会议助手", "text": "主导实时转写前端", "tags": []},
        {"id": "fact_pdfapp_backend", "project": "PDF2App", "text": "负责构建后端", "tags": []},
    ]
    reports = [{"id": "audio", "factIds": ["front"], "excerpt": "录音 WebSocket WaveSurfer"}]

    async def fake(settings, system, data):
        assert settings["temperature"] == 0.5
        assert "一项主导前端的经历和一项负责后端模块" not in system
        return {
            "text": "您好，看到岗位关注实时音视频。我主导会议助手前端，处理录音接入、WebSocket 转写状态与音频时间轴联动，希望进一步沟通。",
            "factIds": ["front"],
            "sourceIds": ["audio"],
        }

    monkeypatch.setattr(provider, "call", fake)
    draft = await provider.greeting(
        {}, {"title": "音视频前端", "description": "实时转写"}, facts, reports
    )
    assert draft.factIds == ["front"]


def test_missing_generation_context_is_stale():
    assert not model_draft_current(
        {"greetingMeta": {"method": "model", "promptVersion": 2}}, {"facts": []}
    )


@pytest.mark.parametrize("version", [None, 1, 2, 3, 4, 5, 6, 7, 100])
def test_prompt_version_does_not_invalidate_a_draft_with_current_inputs(version):
    job = {"title": "快游戏前端工程师", "description": "负责快游戏接口开发与维护"}
    job["greetingMeta"] = {
        "method": "model",
        "promptVersion": version,
        "jdHash": fingerprint(job_context(job)),
    }
    assert model_draft_current(job, {"facts": []})
    job["description"] = "岗位职责已修改"
    assert not model_draft_current(job, {"facts": []})


def test_unconfirmed_directory_does_not_supply_personal_work(tmp_path):
    (tmp_path / "projects").mkdir()
    (tmp_path / "projects" / "notes.md").write_text("# 未确认\n他人的经历")
    assert report_facts(tmp_path) == []
