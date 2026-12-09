import json
import shutil

from app.ai.provider import Provider
from app.core.config import Settings
from app.domain.greetings import PROJECT_HANDBOOK, report_context
from app.domain.profile import load_profile
from app.domain.service import JobService
from app.infra.db import Database, put

FRONT = "resume-front.md"
AI = "resume-ai.md"


def test_profile_uses_selected_resumes_and_keeps_both_rag_responsibilities(
    tmp_path, sample_reports
):
    for filename in ("facts.json", "fact-reports.json"):
        shutil.copy2(sample_reports / filename, tmp_path)
    (tmp_path / FRONT).write_text(
        "# 前端姓名\n### 研发知识库\n- 主导知识库前端研发，支持文件上传、分段预览和失败重试。\n"
    )
    (tmp_path / AI).write_text(
        "# AI姓名\n### 研发知识库\n"
        "- 负责知识库检索问答，结合 Milvus 向量检索和 Elasticsearch 关键词检索。\n"
    )
    # Old files may remain on disk but must not supply the active profile.
    (tmp_path / "old-resume.md").write_text("# 旧前端姓名\n产品参数：主导平台前端\n")
    (tmp_path / "older-resume.md").write_text("# 旧全栈姓名\n参与游戏生成与模板接入\n")
    profile = load_profile(tmp_path)
    assert profile["name"] == "AI姓名"
    facts = {f["id"]: f for f in profile["facts"]}
    assert set(facts) == {"fact_rag", "fact_rag_backend"}
    assert facts["fact_rag"]["source"] == str(tmp_path / FRONT)
    assert facts["fact_rag_backend"]["source"] == str(tmp_path / AI)
    assert all(f["status"] == "confirmed" for f in facts.values())

    (tmp_path / PROJECT_HANDBOOK).write_text(
        "# 项目总表\n## P15 企业知识库\nRAG 检索问答与知识库前端。\n[知识库](projects/rag.md)\n"
    )
    reports = report_context(
        tmp_path, {"title": "AI应用工程师", "description": "RAG"}, profile["facts"]
    )
    assert len(reports) == 1
    assert set(reports[0]["factIds"]) == {"fact_rag", "fact_rag_backend"}


def test_old_resumes_alone_cannot_supply_active_experience(tmp_path):
    (tmp_path / "old-resume.md").write_text("# 旧姓名\n主导文档／QA 两类知识库前端建设\n")
    profile = load_profile(tmp_path)
    assert profile["facts"] == []
    assert profile["years"] == 0


async def test_reload_keeps_project_confirmations_when_manifest_adds_another_report(tmp_path):
    projects = tmp_path / "projects"
    projects.mkdir()
    names = ["owned.md", "excluded.md", "changed.md"]
    for name in names:
        (projects / name).write_text(f"# {name}\n本人负责的项目")
    manifest = tmp_path / "project-ownership.json"
    manifest.write_text(json.dumps({"reports": names, "statement": "本人主要负责"}))
    profile = load_profile(tmp_path)
    profile["facts"][1]["status"] = "excluded"
    original_hash = profile["facts"][0]["ownershipHash"]

    db = Database("sqlite+aiosqlite:///:memory:")
    await db.initialize()
    try:
        async with db.transaction() as session:
            await put(session, "meta", profile)
        names.append("new.md")
        (projects / "new.md").write_text("# 新项目\n本人负责")
        (projects / "changed.md").write_text("# 已修改的项目\n新的职责范围")
        manifest.write_text(json.dumps({"reports": names, "statement": "本人主要负责"}))
        service = JobService(
            db, Settings(data_dir=tmp_path, reports_dir=tmp_path), Provider(tmp_path)
        )
        fresh = await service.reload_profile()
        facts = {f["reportFile"]: f for f in fresh["facts"]}
        assert facts["owned.md"]["status"] == "confirmed"
        assert facts["owned.md"]["ownershipHash"] == original_hash
        assert facts["excluded.md"]["status"] == "excluded"
        assert facts["changed.md"]["status"] == "review"
        assert facts["new.md"]["status"] == "confirmed"
    finally:
        await db.close()
