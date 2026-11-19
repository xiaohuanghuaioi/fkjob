import asyncio
import shutil
from pathlib import Path

import pytest
import pytest_asyncio

from app.ai.provider import Provider
from app.composition import build_container
from app.core.config import Settings
from app.domain.greetings import REPORTS, report_context
from app.domain.profile import load_profile
from app.domain.resume import build_resume
from app.domain.resume_template import ADDITIONS_PATH, BASE_NAME, resume_html
from app.domain.schemas import SettingsInput, TaskInput
from app.domain.tailoring import job_focus
from app.infra.db import items, put, require

ROOT = Path("/Users/xiaohuanghua/Documents/hhh/2026/resume/misc/reports/resume-memect")


@pytest.mark.parametrize(
    ("title", "description", "expected"),
    [
        ("AI前端工程师", "对接 Python 服务与 Agent 接口", ["frontend", "ai_application"]),
        ("资深全栈工程师", "Vue 页面及 Python 数据处理服务", ["frontend", "backend"]),
        ("AI应用开发工程师", "模型接入与知识处理", ["ai_application"]),
        ("Agent应用工程师", "任务执行工具调用与恢复", ["agent"]),
        ("智能体全栈工程师", "任务执行与页面", ["frontend", "backend", "agent"]),
    ],
)
async def test_both_writers_receive_jd_positioning(
    tmp_path, monkeypatch, title, description, expected
):
    provider = Provider(tmp_path)
    fact = {"id": "f", "project": "P", "text": "主要负责项目交付", "tags": []}
    report = {"id": "r", "factIds": ["f"], "excerpt": "真实项目实现"}
    job = {"title": title, "description": description}
    calls = []

    async def fake(settings, system, data):
        assert data["jd"]["description"] == description
        assert data["positioning"]["evidenceAreas"] == expected
        calls.append(data["positioning"])
        statement = {
            "text": "负责实际产品工作台开发和服务端任务处理，交付可追踪的任务流程。",
            "factIds": ["f"],
            "sourceIds": ["r"],
        }
        return (
            {"summary": statement, "projects": [{"project": "P", "bullets": [statement]}]}
            if settings.get("writingResume")
            else statement
        )

    monkeypatch.setattr(provider, "call", fake)
    await provider.greeting({}, job, [fact], [report])
    await provider.resume({}, job, [fact], [report])
    assert calls[0] == calls[1]


def test_fullstack_retrieval_keeps_server_evidence_with_frontend_heavy_jd(tmp_path):
    job = {
        "title": "全栈开发工程师",
        "description": "React Vue TypeScript 前端交互组件状态管理工作台工程化，Python 后端接口和数据持久化。",
    }
    # The curated handbook passes every project. Check the ranked fallback separately.
    shutil.copytree(ROOT / "projects", tmp_path / "projects")
    shutil.copy2(ROOT / "project-ownership.json", tmp_path / "project-ownership.json")
    reports = report_context(tmp_path, job, load_profile(tmp_path)["facts"])
    assert any(
        any(term in r["excerpt"] for term in ("FastAPI", "Django", "SQLAlchemy"))
        for r in reports[:2]
    )
    assert job_focus({**job, "title": "前端开发工程师"})["evidenceAreas"] == ["frontend"]


@pytest_asyncio.fixture
async def resume_service(tmp_path, monkeypatch):
    c = await build_container(Settings(data_dir=tmp_path / "data"))
    s = c.jobs
    await s.create_task(TaskInput(prompt="上海前端或全栈22-30K", mode="demo"))
    s.config.reports_dir = tmp_path / "reports"
    projects = s.config.reports_dir / "projects"
    projects.mkdir(parents=True)
    shutil.copy2(ROOT / BASE_NAME, s.config.reports_dir / BASE_NAME)
    approved = tmp_path / "resume-projects.md"
    shutil.copy2(ADDITIONS_PATH, approved)
    monkeypatch.setattr("app.domain.resume_template.ADDITIONS_PATH", approved)
    (projects / REPORTS["fact_pdfapp_front"][0]).write_text(
        "# PDF2App\n## 前端\nReact TypeScript 任务工作台、创建和预览。"
    )
    (projects / REPORTS["fact_pdfapp_backend"][0]).write_text(
        "# 构建后端\n## 后端\nDjango Python 数据模型和异步任务处理。"
    )
    await s.save_settings(SettingsInput(apiKey="test-key"))
    job = next(j for j in (await s.dashboard("demo"))["jobs"] if len(j["description"]) >= 80)
    async with s.db.transaction() as session:
        job.update(mode="live", title="AI全栈工程师")
        await put(session, "job", job)

    async def pdf(content, path, chrome):
        path.write_bytes(b"%PDF-test")
        return resume_html(content), 2

    monkeypatch.setattr("app.domain.service.render_template_pdf", pdf)
    yield s, job
    await c.db.close()


def resume_output(data):
    return {
        "port": False,
        "knowledge": False,
        "portEvidence": [],
        "knowledgeEvidence": [],
        "reason": "普通全栈岗位保留底稿原有项目。",
    }


async def test_resume_preserves_base_verbatim_and_coalesces_requests(resume_service, monkeypatch):
    s, job = resume_service
    started, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def fake(settings, system, data):
        nonlocal calls
        calls += 1
        assert data["jd"]["description"] == job["description"]
        assert data["baseResume"] == (ROOT / BASE_NAME).read_text()
        assert "Phoenix、PDF2App 固定保留" in system
        started.set()
        await release.wait()
        return resume_output(data)

    monkeypatch.setattr(s.provider, "call", fake)
    pending = asyncio.create_task(s.prepare_resume(job["id"]))
    await started.wait()
    other = await s.prepare_resume(job["id"])  # Also proves the model doesn't hold DB lock.
    assert other["state"] == "rendering"
    release.set()
    result = await pending
    assert result["id"] == other["id"] and result["state"] == "ready"
    profile = (await s.dashboard("live"))["profile"]
    assert f"# {profile['name']}" in result["content"]
    assert profile["email"] in result["content"]
    assert profile["employment"][0]["period"] in result["content"]
    assert result["content"] == (ROOT / BASE_NAME).read_text()
    assert result["generation"]["selection"]["port"] is False
    assert result["pageCount"] == 2
    assert (await s.prepare_resume(job["id"]))["id"] == result["id"]
    assert calls == 1
    source = Path(result["generation"]["sources"][0]["source"])
    source.write_text(source.read_text() + "\n报告改变")
    with pytest.raises(ValueError, match="重新生成"):
        await s.submit_resume(result["id"])


@pytest.mark.parametrize(
    "failure",
    [
        "rewrite",
        "string_bool",
        "source",
        "provider",
        "jd_changed",
        "base_changed",
        "approved_changed",
    ],
)
async def test_bad_or_stale_resume_never_becomes_ready(resume_service, monkeypatch, failure):
    s, job = resume_service

    async def fake(settings, system, data):
        output = resume_output(data)
        if failure == "rewrite":
            output["summary"] = "模型想重写简介"
        elif failure == "source":
            output.update(port=True, portEvidence=["JD中不存在的三维要求"])
        elif failure == "string_bool":
            output["port"] = "false"
        elif failure == "provider":
            raise ValueError("模型不可用")
        elif failure == "jd_changed":
            await s.patch_job(job["id"], {"title": "新 JD"})
        elif failure == "base_changed":
            source = s.config.reports_dir / BASE_NAME
            source.write_text(source.read_text() + "\n新底稿")
        else:
            source = s.config.reports_dir.parent / "resume-projects.md"
            source.write_text(source.read_text() + "\n项目补充改变")
        return output

    monkeypatch.setattr(s.provider, "call", fake)
    if failure in {"jd_changed", "base_changed", "approved_changed"}:
        result = await s.prepare_resume(job["id"])
        assert result["state"] == "failed" and not result["pdfPath"]
    else:
        with pytest.raises(ValueError):
            await s.prepare_resume(job["id"])
    async with s.db.transaction() as session:
        assert all(r["state"] == "failed" for r in await items(session, "resume"))
        assert (await require(session, "job", job["id"]))["status"] != "resume_ready"


@pytest.mark.parametrize("port,knowledge", [(True, False), (False, True), (True, True)])
async def test_real_resume_entry_uses_fixed_blocks_not_the_old_full_rewriter(
    resume_service, monkeypatch, port, knowledge
):
    s, job = resume_service
    job["description"] = (
        "负责 React 和 Python Web 应用开发。" * 8 + "Three.js 三维可视化及知识库 RAG。"
    )
    async with s.db.transaction() as session:
        await put(session, "job", job)

    async def decide(settings, system, data):
        return {
            "port": port,
            "knowledge": knowledge,
            "portEvidence": ["Three.js"] if port else [],
            "knowledgeEvidence": ["知识库 RAG"] if knowledge else [],
            "reason": "选择 JD 对应的真实项目。",
        }

    async def forbidden(*args):
        raise AssertionError("不能调用从头重写简历的旧入口")

    monkeypatch.setattr(s.provider, "call", decide)
    monkeypatch.setattr(s.provider, "resume", forbidden)
    result = await s.prepare_resume(job["id"])
    assert result["state"] == "ready"
    main, other = result["content"].split("## 其他相关项目")
    assert ("### 港口机械智能照明系统" in main) == port
    assert ("### 研发知识库" in main) == knowledge
    assert "### Phoenix" in main and "### PDF2App" in main
    assert "- **投资 Wiki 知识生产与质量验证**" in other
    assert "### 投资 Wiki" not in main


async def test_old_resume_can_be_viewed_but_cannot_be_submitted(resume_service, monkeypatch):
    s, job = resume_service

    async def decide(settings, system, data):
        return resume_output(data)

    monkeypatch.setattr(s.provider, "call", decide)
    result = await s.prepare_resume(job["id"])
    result.pop("generation")
    async with s.db.transaction() as session:
        await put(session, "resume", result)
    with pytest.raises(ValueError, match="14号底稿重新生成"):
        await s.submit_resume(result["id"])
    new = await s.prepare_resume(job["id"])
    assert new["id"] != result["id"]
    assert new["content"] == (ROOT / BASE_NAME).read_text()
    async with s.db.transaction() as session:
        assert (await require(session, "resume", result["id"]))["content"] == result["content"]


async def test_resume_fails_closed_when_base_missing_instead_of_searching_reports(resume_service):
    s, job = resume_service
    (s.config.reports_dir / BASE_NAME).unlink()
    with pytest.raises(ValueError, match="未找到简历底稿"):
        await s.prepare_resume(job["id"])


def test_tailored_resume_escapes_all_generated_text():
    profile = load_profile(ROOT)
    content, html = build_resume(
        {"title": "全栈工程师"},
        profile,
        profile["facts"][:1],
        {
            "summary": {"text": "<script>alert(1)</script>"},
            "projects": [
                {"project": "<img src=x>", "bullets": [{"text": "<script>bad()</script>"}]}
            ],
        },
    )
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "<img src=x>" not in html
    assert "项目内容来自已确认经历" not in content


async def test_resume_accepts_project_aliases_from_shared_report_and_corrects_once(
    tmp_path, monkeypatch
):
    provider = Provider(tmp_path)
    facts = [
        {"id": "summary", "project": "PDF2App", "text": "主要负责", "tags": []},
        {"id": "detail", "project": "Skills2App后端", "text": "主要负责", "tags": []},
        {"id": "other", "project": "其他项目", "text": "主要负责", "tags": []},
    ]
    reports = [{"id": "r", "factIds": ["summary", "detail"]}, {"id": "s", "factIds": ["other"]}]
    calls = []

    async def fake(settings, system, data):
        calls.append(data["validationFeedback"])
        statement = {
            "text": "负责构建与任务管理，支持应用交付和运行状态查询。",
            "factIds": ["detail"],
            "sourceIds": ["r"],
        }
        if len(calls) == 1:
            statement["text"] = "参与构建与任务管理，支持应用交付和运行状态查询。"
        return {"summary": statement, "projects": [{"project": "PDF2App", "bullets": [statement]}]}

    monkeypatch.setattr(provider, "call", fake)
    result = await provider.resume({}, {"title": "全栈", "description": "研发"}, facts, reports)
    assert result.projects[0].project == "PDF2App"
    assert len(calls) == 2 and "参与" in calls[-1]

    async def unrelated(settings, system, data):
        statement = {
            "text": "负责其他项目的任务和状态管理，引用不能挪给本项目。",
            "factIds": ["other"],
            "sourceIds": ["s"],
        }
        return {"summary": statement, "projects": [{"project": "PDF2App", "bullets": [statement]}]}

    monkeypatch.setattr(provider, "call", unrelated)
    with pytest.raises(ValueError, match="不对应"):
        await provider.resume({}, {"title": "全栈", "description": "研发"}, facts, reports)
