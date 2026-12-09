import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.domain.schemas import JobInput, TaskInput
from app.infra.db import now
from app.main import create_app


def test_api_health_origin_bridge_and_validation(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        assert client.get("/api/health").json()["backend"] == "Python / FastAPI"
        assert client.get("/api/dashboard").json()["jobs"] == []
        assert client.get("/api/bridge/next").status_code == 401
        assert (
            client.get(
                "/api/bridge/pairing", headers={"Origin": "https://evil.example"}
            ).status_code
            == 403
        )
        assert (
            client.get(
                "/api/bridge/pairing", headers={"Origin": "chrome-extension://" + "a" * 32}
            ).status_code
            == 403
        )
        token = client.get("/api/bridge/pairing").json()["token"]
        auth = {"Authorization": "Bearer " + token, "Origin": "chrome-extension://" + "a" * 32}
        assert (
            client.post(
                "/api/bridge/heartbeat",
                headers=auth,
                json={"tabUrl": "https://www.zhipin.com", "version": "0.1.0", "armed": False},
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/tasks", json={"prompt": "上海", "criteria": {"budget": 151}}
            ).status_code
            == 422
        )
        assert client.post("/api/settings", json={"dailyBudget": 0}).status_code == 422
        settings = client.get("/api/settings").json()
        assert "encryptedKey" not in settings
        demo = client.post(
            "/api/tasks", json={"prompt": "上海前端或全栈22-30K", "mode": "demo"}
        ).json()
        assert demo["status"] == "completed"
        assert client.get("/api/dashboard?mode=live").json()["jobs"] == []
        assert client.get("/api/dashboard?mode=demo").json()["stats"]["matched"] > 0


def test_boss_connection_api_origin_and_permission_gate(tmp_path):
    with TestClient(
        create_app(Settings(data_dir=tmp_path, chrome_path="/missing/chrome"))
    ) as client:
        assert client.get("/api/connectors/boss").json()["status"] == "disconnected"
        for origin in ("https://evil.example", "chrome-extension://" + "a" * 32):
            assert (
                client.post(
                    "/api/connectors/boss/connect", headers={"Origin": origin}, json={}
                ).status_code
                == 403
            )
        assert client.post("/api/connectors/boss/connect", json={}).status_code == 400
        assert (
            client.post("/api/connectors/boss/permission", json={"armed": True}).status_code == 400
        )
        assert client.post("/api/connectors/boss/permission", json={}).status_code == 422
        assert not client.post("/api/connectors/boss/disconnect", json={}).json()["connected"]


def test_liepin_import_updates_listing_with_jd_without_queueing_boss_work(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        path = "/api/bridge/liepin/import"
        token = client.get("/api/bridge/pairing").json()["token"]
        origin = "chrome-extension://" + "a" * 32
        auth = {"Authorization": f"Bearer {token}", "Origin": origin}
        row = {
            "platform": "liepin",
            "externalId": "tracking-id",
            "url": "https://www.liepin.com/job/123.shtml?tracking=1",
            "title": "大模型应用工程师",
            "company": "测试公司",
            "city": "上海",
            "salaryText": "25-40k",
        }
        assert (
            client.post(path, json={"jobs": [row]}, headers={"Origin": origin}).status_code == 401
        )
        fake = {**row, "url": "https://www.liepin.com.evil.example/job/123.shtml"}
        assert client.post(path, json={"jobs": [fake]}, headers=auth).status_code == 400

        response = client.post(path, json={"jobs": [row, row]}, headers=auth)
        assert response.status_code == 200
        task = response.json()["task"]
        assert task["counts"] == {"collected": 1, "detailed": 0, "matched": 0}
        transcript = client.get(f"/api/conversations/{task['conversationId']}").json()
        assert transcript["tasks"][0]["id"] == task["id"]
        original = client.get("/api/dashboard").json()["jobs"][0]

        description = "参与 AI 应用研发，设计并维护基于检索增强生成的业务工作流。" * 5
        detail = {**row, "externalId": "123", "description": description}
        assert client.post(path, json={"jobs": [detail]}, headers=auth).status_code == 200
        assert client.post(path, json={"jobs": [row]}, headers=auth).status_code == 200
        jobs = client.get("/api/dashboard").json()["jobs"]
        assert len(jobs) == 1
        job = jobs[0]
        assert job["id"] == original["id"]
        assert job["url"] == "https://www.liepin.com/job/123.shtml"
        assert job["description"] == description
        assert job["match"]["eligible"]
        blocked = client.post("/api/contact", json={"jobIds": [job["id"]]})
        assert blocked.status_code == 200
        assert blocked.json()["accepted"] == []
        assert blocked.json()["skipped"] == [job["id"]]
        assert "招呼" in blocked.json()["batch"]["items"][0]["message"]
        assert client.get("/api/commands").json()["commands"] == []


def test_extension_heartbeat_syncs_verified_platform_quota_separately_from_local_sends(tmp_path):
    from app.infra.db import today

    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        token = client.get("/api/bridge/pairing").json()["token"]
        response = client.post(
            "/api/bridge/heartbeat",
            headers={"Authorization": "Bearer " + token},
            json={
                "tabUrl": "https://www.zhipin.com",
                "version": "test",
                "accountId": "a",
                "communicationQuota": {
                    "accountId": "a",
                    "day": today(),
                    "used": 120,
                    "remaining": 30,
                    "message": "您今天已与120位BOSS沟通，还可沟通30位",
                },
            },
        )
        assert response.status_code == 200
        quota = client.get("/api/dashboard").json()["quota"]
        assert quota["confirmed"] == quota["uncertain"] == 0
        assert quota["platform"]["used"] == 120
        assert quota["remaining"] == 30


def test_contact_api_returns_actionable_send_permission_error_without_queuing(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, chrome_path="/missing/chrome"))
    with TestClient(app) as client:

        async def seed_live_job():
            service = app.state.container.jobs
            await service.create_task(TaskInput(prompt="上海22-30K前端", mode="demo"))
            job = next(
                j for j in (await service.dashboard("demo"))["jobs"] if j["match"]["eligible"]
            )
            row = JobInput.model_validate({k: job[k] for k in JobInput.model_fields})
            row.url = "https://www.zhipin.com/job_detail/permission-fixture.html"
            row.externalId = "permission-fixture"
            await service.import_jobs([row], None)
            live_job = (await service.dashboard("live"))["jobs"][0]
            await service.patch_job(live_job["id"], {"greeting": live_job["greeting"]})
            service.bridge.update(lastSeen=now(), transport="browser", ready=True, armed=False)
            return live_job["id"]

        assert client.portal
        job_id = client.portal.call(seed_live_job)
        response = client.post("/api/contact", json={"jobIds": [job_id]})
        assert response.status_code == 400
        assert response.json()["code"] == "BOSS_SEND_PERMISSION_REQUIRED"
        assert "BOSS 已连接" in response.json()["error"]
        assert "扩展" not in response.json()["error"]
        assert client.get("/api/commands").json()["commands"] == []
        assert client.get("/api/dashboard").json()["quota"]["reserved"] == 0


def test_conversation_delete_api_persists_after_restart_and_checks_origin(tmp_path):
    config = Settings(data_dir=tmp_path)
    with TestClient(create_app(config)) as client:
        first = client.post("/api/tasks", json={"prompt": "上海前端22-30K", "mode": "demo"}).json()
        other = client.post("/api/tasks", json={"prompt": "上海全栈25-35K", "mode": "demo"}).json()
        path = "/api/conversations/" + first["conversationId"]
        assert client.delete(path, headers={"Origin": "https://evil.example"}).status_code == 403
        preflight = client.options(
            path,
            headers={"Origin": "http://127.0.0.1:5178", "Access-Control-Request-Method": "DELETE"},
        )
        assert preflight.status_code == 200
        assert client.delete(path, headers={"Origin": "http://127.0.0.1:5178"}).json()["ok"]
        assert client.delete(path).json()["ok"]
        assert client.get(path).status_code == 404
    with TestClient(create_app(config)) as client:
        assert [
            c["id"] for c in client.get("/api/dashboard?mode=demo").json()["conversations"]
        ] == [other["conversationId"]]
        assert client.get(path).status_code == 404


def test_conversation_search_matches_title_and_messages_without_deleted_or_other_mode(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        first = client.post("/api/tasks", json={"prompt": "上海前端工程师", "mode": "demo"}).json()
        second = client.post("/api/tasks", json={"prompt": "深圳后端工程师", "mode": "demo"}).json()
        client.post("/api/tasks", json={"prompt": "上海前端工程师", "mode": "live"})

        response = client.get("/api/conversations/search", params={"mode": "demo", "q": "前端"})
        assert response.status_code == 200
        assert [item["id"] for item in response.json()["results"]] == [first["conversationId"]]
        assert response.json()["results"][0]["snippet"] == "上海前端工程师"
        message_hit = client.get(
            "/api/conversations/search", params={"mode": "demo", "q": "已收集"}
        ).json()["results"]
        assert first["conversationId"] in [item["id"] for item in message_hit]
        assert any("已收集" in item["snippet"] for item in message_hit)

        recent = client.get("/api/conversations/search", params={"mode": "demo"}).json()["results"]
        assert {item["id"] for item in recent} == {
            first["conversationId"],
            second["conversationId"],
        }
        client.delete("/api/conversations/" + first["conversationId"])
        assert (
            client.get("/api/conversations/search", params={"mode": "demo", "q": "前端"}).json()[
                "results"
            ]
            == []
        )
        assert (
            client.get(
                "/api/conversations/search", params={"mode": "demo", "q": "x" * 121}
            ).status_code
            == 422
        )
        assert (
            client.get(
                "/api/conversations/search", params={"mode": "demo", "limit": 51}
            ).status_code
            == 422
        )


def test_conversation_rename_persists_and_searches_without_rewriting_history(tmp_path):
    config = Settings(data_dir=tmp_path)
    with TestClient(create_app(config)) as client:
        task = client.post("/api/tasks", json={"prompt": "上海前端22-30K", "mode": "demo"}).json()
        path = "/api/conversations/" + task["conversationId"]
        before = client.get(path).json()
        response = client.patch(path, json={"title": "  十一月  上海前端  "})
        assert response.status_code == 200
        assert response.json()["title"] == "十一月 上海前端"
        after = client.get(path).json()
        assert after["title"] == "十一月 上海前端"
        assert after["tasks"] == before["tasks"] and after["messages"] == before["messages"]
        assert after["createdAt"] == before["createdAt"]
        result = client.get(
            "/api/conversations/search", params={"mode": "demo", "q": "十一月"}
        ).json()["results"]
        assert result[0]["id"] == task["conversationId"] and result[0]["titleMatch"]
        client.post(
            "/api/tasks",
            json={"prompt": "只看全栈", "mode": "demo", "conversationId": task["conversationId"]},
        )
        assert client.get(path).json()["title"] == "十一月 上海前端"
    with TestClient(create_app(config)) as client:
        assert client.get(path).json()["title"] == "十一月 上海前端"
        dashboard = client.get("/api/dashboard?mode=demo").json()
        assert dashboard["conversations"][0]["title"] == "十一月 上海前端"
        client.delete(path)
        assert client.patch(path, json={"title": "不能恢复已删除对话"}).status_code == 404
        assert client.patch("/api/conversations/missing", json={"title": "标题"}).status_code == 404


def test_conversation_rename_rejects_blank_long_unknown_and_foreign_origin(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        task = client.post("/api/tasks", json={"prompt": "上海前端22-30K", "mode": "demo"}).json()
        path = "/api/conversations/" + task["conversationId"]
        for title in ("", "  \t\n", "字" * 121):
            assert client.patch(path, json={"title": title}).status_code == 422
        assert client.patch(path, json={"title": "标题", "mode": "live"}).status_code == 422
        assert (
            client.patch(
                path, json={"title": "标题"}, headers={"Origin": "https://evil.example"}
            ).status_code
            == 403
        )
        assert client.get(path).json()["title"] == "上海前端22-30K"


def test_model_analysis_accepts_all_confirmed_facts_and_persists_explanation(tmp_path, monkeypatch):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        client.post("/api/tasks", json={"prompt": "上海22-30K前端", "mode": "demo"})
        before = client.get("/api/dashboard?mode=demo").json()
        job = before["jobs"][0]
        ids = [f["id"] for f in before["profile"]["facts"] if f["status"] == "confirmed"]
        assert len(ids) > 8

        async def fake(settings, system, data):
            assert "各最多 8 条" in system
            assert [f["id"] for f in data["facts"]] == ids
            return {
                "reasons": ["理由0", " 理由0 "] + [f"理由{i}" for i in range(1, 11)],
                "gaps": [" "] + [f"待核实{i}" for i in range(10)],
                "factIds": ids + ids[:2],
            }

        monkeypatch.setattr(client.app.state.container.jobs.provider, "call", fake)
        response = client.post(f"/api/jobs/{job['id']}/analyze")
        assert response.status_code == 200
        updated = response.json()
        assert updated["match"]["factIds"] == ids
        assert updated["match"]["reasons"] == [f"理由{i}" for i in range(8)]
        assert updated["match"]["gaps"] == list(
            dict.fromkeys(job["match"]["gaps"] + [f"待核实{i}" for i in range(8)])
        )
        assert updated["match"]["method"] == "model"
        for field in ("score", "eligible"):
            assert updated["match"][field] == job["match"][field]
        saved = next(
            j for j in client.get("/api/dashboard?mode=demo").json()["jobs"] if j["id"] == job["id"]
        )
        assert saved["match"] == updated["match"]


@pytest.mark.parametrize("failure", ["invented_fact_at_end", "invalid_list_item", "invalid_shape"])
def test_model_analysis_rejects_invalid_output_without_overwriting_match(
    tmp_path, monkeypatch, failure
):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        client.post("/api/tasks", json={"prompt": "上海22-30K前端", "mode": "demo"})
        data = client.get("/api/dashboard?mode=demo").json()
        job = data["jobs"][0]
        ids = [f["id"] for f in data["profile"]["facts"] if f["status"] == "confirmed"]

        async def fake(*args):
            result = {"reasons": [f"理由{i}" for i in range(10)], "gaps": [], "factIds": ids}
            if failure == "invented_fact_at_end":
                result["factIds"] = ids + ["invented-experience"]
            elif failure == "invalid_list_item":
                result["reasons"] = result["reasons"] + [{"text": "格式错误"}]
            else:
                result["reasons"] = "格式错误"
            return result

        monkeypatch.setattr(client.app.state.container.jobs.provider, "call", fake)
        response = client.post(f"/api/jobs/{job['id']}/analyze")
        assert response.status_code == 400
        message = response.json()["error"]
        assert ("不存在" if failure == "invented_fact_at_end" else "字符串数组") in message
        assert "pydantic" not in message and "validation error" not in message
        saved = next(
            j for j in client.get("/api/dashboard?mode=demo").json()["jobs"] if j["id"] == job["id"]
        )
        assert saved["match"] == job["match"]
