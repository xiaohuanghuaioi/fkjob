import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.domain.greetings import REPORTS, fingerprint, job_context
from app.infra.db import now, put, require
from app.main import create_app


@pytest.fixture
def greeting_client(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path / "data"))) as client:
        client.post("/api/tasks", json={"prompt": "上海22-30K前端", "mode": "demo"})
        jobs = client.app.state.container.jobs
        jobs.config.reports_dir = tmp_path / "reports"
        reports = jobs.config.reports_dir / "projects"
        reports.mkdir(parents=True)
        path = reports / REPORTS["fact_pdfapp_backend"][0]
        path.write_text(
            "# PDF2App\n本人负责构建后端，团队成果不能算个人成果。\n"
            "## 构建任务\nPython Celery Redis 处理异步构建、阶段日志与失败续跑。"
        )
        (jobs.config.reports_dir / "面试转写.md").write_text("我是别人的经历，不能用于招呼。")
        client.post("/api/settings", json={"apiKey": "test-key"})
        yield client


def sample_job(client):
    return next(
        j
        for j in client.get("/api/dashboard?mode=demo").json()["jobs"]
        if j["status"] == "new" and len(j["description"]) >= 80
    )


def saved_job(client, id):
    return next(j for j in client.get("/api/dashboard?mode=demo").json()["jobs"] if j["id"] == id)


def output(data):
    return {
        "text": "您好，关注到贵司岗位。我负责过 PDF2App 的 Python 构建后端任务管理，使用 Celery、Redis 处理异步构建与失败续跑，希望进一步交流岗位需求。",
        "factIds": ["fact_pdfapp_backend"],
        "sourceIds": [data["reports"][0]["id"]],
    }


def test_greeting_uses_full_jd_and_report_evidence_and_persists(greeting_client, monkeypatch):
    client = greeting_client
    job = sample_job(client)

    async def fake(settings, system, data):
        assert data["jd"]["description"] == job["description"]
        assert "个人职责以 facts 为准" in system
        assert "禁止无论什么 JD 都拼一段前端加一段后端" in system
        assert settings["temperature"] == 0.5
        assert {f["id"] for f in data["facts"]} == {"fact_pdfapp_backend", "fact_game_pipeline"}
        assert "Celery" in str(data["reports"])
        assert "别人的经历" not in str(data)
        return output(data)

    monkeypatch.setattr(client.app.state.container.jobs.provider, "call", fake)
    response = client.post(f"/api/jobs/{job['id']}/greeting")
    assert response.status_code == 200, response.text
    updated = response.json()
    assert updated["greetingMeta"]["method"] == "model"
    assert updated["greetingMeta"]["factIds"] == ["fact_pdfapp_backend"]
    assert updated["greetingMeta"]["sources"][0]["hash"]
    assert updated["match"] == job["match"]
    assert saved_job(client, job["id"]) == updated
    client.post("/api/profile/facts", json={"id": "fact_rag", "status": "excluded"})
    assert saved_job(client, job["id"])["greeting"] == updated["greeting"]
    # Changed source blocks using a stale model draft, even for demo contact.
    path = (
        client.app.state.container.jobs.config.reports_dir
        / "projects"
        / REPORTS["fact_pdfapp_backend"][0]
    )
    path.write_text(path.read_text() + "\n报告修改")
    response = client.post("/api/contact", json={"jobIds": [job["id"]]})
    assert response.status_code == 400 and "重新生成" in response.json()["error"]


@pytest.mark.parametrize(
    "failure", ["fact", "source", "format", "edited", "fact_changed", "report_changed", "provider"]
)
def test_failed_generation_preserves_saved_draft(greeting_client, monkeypatch, failure):
    client = greeting_client
    job = sample_job(client)
    service = client.app.state.container.jobs
    prior = "这是用户已经保存的个性化招呼，不应该在模型出错或生成期间编辑后被覆盖。"
    client.patch(f"/api/jobs/{job['id']}", json={"greeting": prior})

    async def fake(settings, system, data):
        result = output(data)
        if failure == "fact":
            result["factIds"] = ["invented"]
        elif failure == "source":
            result["sourceIds"] = ["invented"]
        elif failure == "format":
            result["text"] = ""
        elif failure == "edited":
            await service.patch_job(job["id"], {"greeting": prior + "新修改"})
        elif failure == "fact_changed":
            await service.update_fact("fact_pdfapp_backend", "excluded")
        elif failure == "report_changed":
            path = service.config.reports_dir / "projects" / REPORTS["fact_pdfapp_backend"][0]
            path.write_text("new version")
        else:
            raise ValueError("模型不可用")
        return result

    monkeypatch.setattr(service.provider, "call", fake)
    response = client.post(f"/api/jobs/{job['id']}/greeting")
    assert response.status_code == 400
    saved = saved_job(client, job["id"])
    assert saved["greeting"] == prior + ("新修改" if failure == "edited" else "")
    assert saved["greetingMeta"]["method"] == "manual"


def test_greeting_requires_model_full_jd_and_confirmed_report(greeting_client, monkeypatch):
    client = greeting_client
    job = sample_job(client)

    async def unexpected(*args):
        pytest.fail("Model should not be called with missing inputs")

    monkeypatch.setattr(client.app.state.container.jobs.provider, "call", unexpected)
    client.post("/api/profile/facts", json={"id": "fact_pdfapp_backend", "status": "excluded"})
    client.post("/api/profile/facts", json={"id": "fact_game_pipeline", "status": "excluded"})
    response = client.post(f"/api/jobs/{job['id']}/greeting")
    assert response.status_code == 400 and "项目报告" in response.json()["error"]
    client.post("/api/settings", json={"apiKey": ""})
    response = client.post(f"/api/jobs/{job['id']}/greeting")
    assert response.status_code == 400 and "配置模型" in response.json()["error"]


@pytest.mark.parametrize("version", [None, 1, 2, 3, 4, 5, 6, 7, 100])
@pytest.mark.parametrize("game", [True, False])
def test_saved_greeting_can_be_queued_and_leased_regardless_of_prompt_version(
    greeting_client, monkeypatch, version, game
):
    client = greeting_client
    job = sample_job(client)
    service = client.app.state.container.jobs

    async def fake(settings, system, data):
        return output(data)

    monkeypatch.setattr(service.provider, "call", fake)
    assert client.post(f"/api/jobs/{job['id']}/greeting").status_code == 200

    async def prepare_unsent_live_draft():
        async with service.db.transaction() as session:
            current = await require(session, "job", job["id"])
            current.update(
                mode="live",
                platform="boss",
                url="https://www.zhipin.com/job_detail/send-version-fixture.html",
                title="快游戏前端工程师" if game else "前端工程师",
            )
            current["greetingMeta"]["promptVersion"] = version
            current["greetingMeta"]["jdHash"] = fingerprint(job_context(current))
            current["match"]["eligible"] = True
            await put(session, "job", current)
        service.bridge.update(lastSeen=now(), transport="browser", ready=True, armed=True)

    assert client.portal
    client.portal.call(prepare_unsent_live_draft)
    response = client.post("/api/contact", json={"jobIds": [job["id"]]})
    assert response.status_code == 200, response.text
    assert response.json()["accepted"] == [job["id"]]
    assert client.get("/api/commands").json()["commands"][0]["status"] == "queued"
    command = client.portal.call(service.next_command)
    assert command and command["type"] == "greet" and command["status"] == "leased"


@pytest.mark.parametrize("method", ["model", "manual", "rules"])
def test_blank_greeting_is_not_queued(greeting_client, method):
    client = greeting_client
    job = sample_job(client)
    service = client.app.state.container.jobs

    async def prepare_blank_draft():
        async with service.db.transaction() as session:
            current = await require(session, "job", job["id"])
            current.update(mode="live", greeting="  ", greetingMeta={"method": method})
            current["match"]["eligible"] = True
            await put(session, "job", current)
        service.bridge.update(lastSeen=now(), transport="browser", ready=True, armed=True)

    assert client.portal
    client.portal.call(prepare_blank_draft)
    response = client.post("/api/contact", json={"jobIds": [job["id"]]})
    assert response.status_code == 400 and "招呼内容" in response.json()["error"]
    assert client.get("/api/commands").json()["commands"] == []
