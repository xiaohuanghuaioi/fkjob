import base64
from pathlib import Path

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.domain.greetings import model_draft_current
from app.domain.library import evidence_context
from app.domain.resume_template import resume_generation_current
from app.infra.db import put, require
from app.main import create_app


def test_imported_evidence_requires_confirmation_and_keeps_source_history(tmp_path):
    reports = tmp_path / "reports"
    settings = Settings(data_dir=tmp_path / "data", reports_dir=reports)
    text = "实现检索服务并维护部署流程。"
    job = {"title": "检索工程师", "description": "负责实现检索服务"}
    with TestClient(create_app(settings)) as client:
        content = f"# 项目资料\n\n{text}\n供应商负责售后。"
        body = {
            "filename": "检索项目.md",
            "fileData": base64.b64encode(content.encode()).decode(),
        }
        response = client.post("/api/library", json=body)
        assert response.status_code == 200
        document = response.json()
        assert client.post("/api/library", json=body).json()["id"] == document["id"]
        documents = client.get("/api/library").json()["documents"]
        assert next(row for row in documents if row["id"] == document["id"])["content"] == content

        url = f"/api/library/{document['id']}/evidence"
        evidence = {"project": "检索项目", "excerpt": text, "tags": ["RAG"]}
        assert client.post(url, json={**evidence, "excerpt": "资料里没有这句话"}).status_code == 400
        response = client.post(url, json=evidence)
        assert response.status_code == 200
        facts = response.json()["facts"]
        fact = facts[0]
        assert fact["status"] == "review"
        assert evidence_context(facts, job) == []

        confirm = {"id": fact["id"], "status": "confirmed"}
        response = client.post("/api/profile/facts", json=confirm)
        assert response.status_code == 200
        sources = evidence_context(response.json()["facts"], job)
        assert [source["excerpt"] for source in sources] == [text]
        assert client.post("/api/profile/reload").json()["facts"][0]["status"] == "confirmed"

        path = Path(document["source"])
        path.write_text("原文被修改")
        assert evidence_context(response.json()["facts"], job) == []
        assert client.post("/api/profile/facts", json=confirm).status_code == 400
        assert client.post("/api/profile/reload").json()["facts"][0]["status"] == "review"
        assert client.delete(f"/api/library/{document['id']}").json() == {"ok": True}
        assert not any(
            row["id"] == document["id"] for row in client.get("/api/library").json()["documents"]
        )
        assert client.get("/api/dashboard").json()["profile"]["facts"] == []


def test_library_starts_empty_and_excludes_local_resume_sources(tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "resume-ai.md").write_text("# Local resume\nBuilt the search service.\n")
    settings = Settings(data_dir=tmp_path / "data", reports_dir=reports)
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/library").json() == {"documents": []}


def test_import_rejects_non_markdown_files(tmp_path):
    settings = Settings(data_dir=tmp_path / "data", reports_dir=tmp_path / "reports")
    with TestClient(create_app(settings)) as client:
        response = client.post(
            "/api/library",
            json={"filename": "项目.pdf", "fileData": base64.b64encode(b"Project").decode()},
        )
        assert response.status_code == 400
        assert "只支持 Markdown" in response.json()["error"]

        pasted = client.post("/api/library", json={"filename": "项目.md", "content": "项目内容"})
        assert pasted.status_code == 422


def test_live_generation_uses_one_uploaded_document_without_local_files(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path / "data", reports_dir=tmp_path / "missing-reports")
    with TestClient(create_app(settings)) as client:
        client.post("/api/tasks", json={"prompt": "上海前端22-30K", "mode": "demo"})
        job = next(
            row
            for row in client.get("/api/dashboard?mode=demo").json()["jobs"]
            if row["status"] == "new" and len(row["description"]) >= 80
        )
        job_id = job["id"]
        service = client.app.state.container.jobs

        async def mark_live():
            async with service.db.transaction() as session:
                row = await require(session, "job", job_id)
                row["mode"] = "live"
                await put(session, "job", row)

        assert client.portal
        client.portal.call(mark_live)
        assert client.post("/api/settings", json={"apiKey": "test-key"}).status_code == 200
        job_url = f"/api/jobs/{job_id}"
        for action in ("analyze", "greeting", "resume"):
            response = client.post(f"{job_url}/{action}")
            assert response.status_code == 400
            assert "资料库" in response.json()["error"]

        experience = "独立维护 React 库存工作台，优化仓库调拨流程。"
        content = f"# 王小明\n\n{experience}\n\n[参考文档](projects/missing.md)"
        response = client.post(
            "/api/library",
            json={
                "filename": "任意文件名.md",
                "fileData": base64.b64encode(content.encode()).decode(),
            },
        )
        assert response.status_code == 200
        document = response.json()
        calls = []

        async def model(settings, system, data):
            assert data["jd"]["description"] == job["description"]
            assert experience in str(data)
            assert "Phoenix" not in str(data)
            if "materials" in data:
                calls.append("resume")
                assert data["materials"][0]["filename"] == "任意文件名.md"
                return {
                    "markdown": f"# 王小明\n\n- {experience}",
                    "sourceIds": [data["materials"][0]["id"]],
                }
            fact_id = data["facts"][0]["id"]
            if "reports" in data:
                calls.append("greeting")
                return {
                    "text": f"您好，我曾{experience}方便聊聊吗？",
                    "factIds": [fact_id],
                    "sourceIds": [data["reports"][0]["id"]],
                }
            calls.append("analyze")
            return {"reasons": [experience], "gaps": [], "factIds": [fact_id]}

        async def pdf(markdown, path, chrome):
            path.write_bytes(b"%PDF-test")
            return "<p>test</p>", 1

        monkeypatch.setattr(service.provider, "call", model)
        monkeypatch.setattr("app.domain.service.render_template_pdf", pdf)
        analysis = client.post(f"{job_url}/analyze")
        assert analysis.status_code == 200, analysis.text
        assert analysis.json()["match"]["reasons"] == [experience]
        greeting = client.post(f"{job_url}/greeting")
        assert greeting.status_code == 200, greeting.text
        generated = greeting.json()
        assert generated["greetingMeta"]["sources"][0]["section"] == "任意文件名.md"
        response = client.post(f"{job_url}/resume")
        assert response.status_code == 200, response.text
        resume = response.json()
        assert resume["state"] == "ready" and "王小明" in resume["content"]
        assert client.post(f"{job_url}/resume").json()["id"] == resume["id"]
        assert calls == ["analyze", "greeting", "resume"]

        profile = client.portal.call(service.profile)
        assert model_draft_current(generated, profile)
        assert resume_generation_current(generated, profile, resume)
        assert client.delete(f"/api/library/{document['id']}").status_code == 200
        profile = client.portal.call(service.profile)
        assert not model_draft_current(generated, profile)
        assert not resume_generation_current(generated, profile, resume)
