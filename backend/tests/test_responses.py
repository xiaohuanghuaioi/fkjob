import json
from unittest.mock import AsyncMock

import httpx
import pytest

from app.ai.provider import Provider
from app.ai.responses import model_endpoint, normalize_response
from app.ai.tool_responses import normalize_decision, response_diagnostic
from app.composition import build_container
from app.core.config import Settings
from app.domain.schemas import SettingsInput
from app.domain.search_agent import SearchAgent

ARK = "https://ark.cn-beijing.volces.com/api/v3/responses"


def native_response(output, **fields):
    return {"id": "resp-1", "model": "ep-test", "status": "completed", "output": output, **fields}


def message(text):
    return {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
    }


def function(call_id="call-1", name="search_jobs"):
    return {
        "type": "function_call",
        "id": "fc-item-1",
        "call_id": call_id,
        "name": name,
        "arguments": '{"groupId":"frontend","query":"前端","reason":"读取首批"}',
    }


@pytest.fixture
def provider(tmp_path):
    return Provider(tmp_path)


def settings(provider, url=ARK):
    return {"baseUrl": url, "model": "ep-test", "encryptedKey": provider.encrypt("fixture-key")}


def transport(monkeypatch, handler):
    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: original(
            **kwargs, transport=httpx.MockTransport(handler), trust_env=False
        ),
    )


@pytest.mark.parametrize(
    "url,expected,responses",
    [
        (ARK, ARK, True),
        (ARK + "/", ARK, True),
        ("https://ark.cn-beijing.volces.com/api/v3", ARK, True),
        ("https://example.test/v1/responses", "https://example.test/v1/responses", True),
        ("https://api.deepseek.com/v1", "https://api.deepseek.com/v1/chat/completions", False),
        (
            "https://api.deepseek.com/v1/chat/completions",
            "https://api.deepseek.com/v1/chat/completions",
            False,
        ),
        (
            "https://ark.cn-beijing.volces.com/api/v3/chat/completions",
            "https://ark.cn-beijing.volces.com/api/v3/chat/completions",
            False,
        ),
    ],
)
def test_endpoint_accepts_bases_and_complete_urls_without_appending_twice(url, expected, responses):
    assert model_endpoint(url) == (expected, responses)


@pytest.mark.parametrize(
    "url",
    [
        "file:///tmp/model",
        "https://u:p@example.test/v1",
        "https://example.test/v1?key=secret",
        "https://example.test/v1#fragment",
    ],
)
def test_invalid_endpoint_is_rejected(url):
    with pytest.raises(ValueError):
        model_endpoint(url)


async def test_ark_json_call_uses_responses_body_and_extracts_text_not_reasoning(
    provider, monkeypatch
):
    def handler(request):
        assert str(request.url) == ARK
        assert request.headers["Authorization"] == "Bearer fixture-key"
        body = json.loads(request.content)
        assert body["input"] == [
            {"role": "system", "content": "JSON only"},
            {"role": "user", "content": '{"query": "前端"}'},
        ]
        assert body["text"] == {"format": {"type": "json_object"}}
        assert body["thinking"] == {"type": "disabled"}
        assert body["model"] == "ep-test" and body["store"] is False
        assert not {"messages", "response_format", "temperature", "max_tokens"}.intersection(body)
        return httpx.Response(
            200,
            json=native_response(
                [
                    {
                        "type": "reasoning",
                        "content": [{"type": "output_text", "text": "private reasoning"}],
                    },
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {"type": "output_text", "text": '{"ok":'},
                            {"type": "output_text", "text": "true}"},
                        ],
                    },
                ]
            ),
        )

    transport(monkeypatch, handler)
    assert await provider.call(settings(provider), "JSON only", {"query": "前端"}) == {"ok": True}


async def test_responses_tool_history_preserves_call_ids_outputs_and_encrypted_context(
    provider, monkeypatch
):
    requests = []
    raw = native_response(
        [
            {
                "type": "reasoning",
                "id": "reason-1",
                "encrypted_content": "encrypted-context",
                "content": [{"type": "output_text", "text": "never-log"}],
            },
            function("call-1"),
            function("call-2"),
        ],
        usage={"input_tokens": 24, "output_tokens": 8, "total_tokens": 32},
    )

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=raw)

    transport(monkeypatch, handler)
    config = settings(provider)
    observation = {"request": "上海前端", "hardPlan": {}}
    first = await provider.search_decision(config, observation, [])
    assert first["selectedToolCallId"] == "call-1"  # not output item's fc-item-1
    assert first["usage"] == {"prompt_tokens": 24, "completion_tokens": 8, "total_tokens": 32}
    assert requests[0]["max_output_tokens"] == 4096
    assert requests[0]["tools"][0]["name"] == "search_jobs"
    assert "function" not in requests[0]["tools"][0]
    assert requests[0]["tool_choice"] == "required"
    history = SearchAgent.tool_result(first, {"found": 3})
    await provider.search_decision(config, observation, history)
    replay = requests[1]["input"]
    calls = [row for row in replay if row.get("type") == "function_call"]
    replies = [row for row in replay if row.get("type") == "function_call_output"]
    assert [row["call_id"] for row in calls] == ["call-1", "call-2"]
    assert [row["call_id"] for row in replies] == ["call-1", "call-2"]
    assert json.loads(replies[0]["output"]) == {"found": 3}
    assert json.loads(replies[1]["output"])["executed"] is False
    reasoning = next(row for row in replay if row.get("type") == "reasoning")
    assert reasoning["encrypted_content"] == "encrypted-context" and "content" not in reasoning
    diagnostic = json.dumps(first["responseDiagnostics"])
    assert "encrypted-context" not in diagnostic and "never-log" not in diagnostic


async def test_old_chat_tool_history_can_resume_on_responses(provider, monkeypatch):
    from test_search_agent import native_call
    from test_search_agent import native_response as chat_response

    old = normalize_decision(chat_response([native_call("old-call")]), "old-model")
    history = SearchAgent.tool_result(old, {"found": 1})
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=native_response([function()]))

    transport(monkeypatch, handler)
    await provider.search_decision(
        settings(provider), {"request": "上海前端", "hardPlan": {}}, history
    )
    assert any(
        row.get("type") == "function_call" and row["call_id"] == "old-call"
        for row in bodies[0]["input"]
    )
    assert any(
        row.get("type") == "function_call_output" and row["call_id"] == "old-call"
        for row in bodies[0]["input"]
    )


async def test_chat_completions_still_uses_original_protocol_and_strips_responses_metadata(
    provider, monkeypatch
):
    def handler(request):
        assert str(request.url) == "https://api.deepseek.com/v1/chat/completions"
        body = json.loads(request.content)
        assert body["messages"] == [{"role": "assistant", "content": "hello"}]
        assert "input" not in body
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok":true}'}}]})

    transport(monkeypatch, handler)
    response = await provider.request(
        settings(provider, "https://api.deepseek.com/v1/chat/completions"),
        {
            "messages": [
                {"role": "assistant", "content": "hello", "_responseItems": [{"type": "reasoning"}]}
            ]
        },
    )
    assert json.loads(response["choices"][0]["message"]["content"]) == {"ok": True}


@pytest.mark.parametrize("status", ["failed", "cancelled", "queued", "in_progress"])
def test_unfinished_responses_never_execute_valid_looking_tool_calls(status):
    with pytest.raises(ValueError):
        normalize_response(native_response([function()], status=status))


def test_incomplete_response_with_complete_looking_arguments_is_not_executable():
    normalized = normalize_response(
        native_response(
            [function()], status="incomplete", incomplete_details={"reason": "max_output_tokens"}
        )
    )
    assert response_diagnostic(normalized)["finishReason"] == "length"
    with pytest.raises(ValueError, match="截断"):
        normalize_decision(normalized, "ep-test")
    with pytest.raises(ValueError):
        normalize_response(
            native_response(
                [function()], status="incomplete", incomplete_details={"reason": "content_filter"}
            )
        )


async def test_connection_check_requires_json_and_function_call_without_executing_tools(
    provider, monkeypatch
):
    bodies = []

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        if "tools" not in body:
            return httpx.Response(200, json=native_response([message('{"ok":true}')]))
        call = function(name="connection_test")
        call["arguments"] = "{}"
        return httpx.Response(200, json=native_response([call]))

    transport(monkeypatch, handler)
    await provider.check_connection(settings(provider))
    assert len(bodies) == 2
    assert bodies[1]["tools"][0]["name"] == "connection_test"


async def test_connection_check_does_not_claim_success_for_text_only_model(provider, monkeypatch):
    monkeypatch.setattr(provider, "call", AsyncMock(return_value={"ok": True}))
    monkeypatch.setattr(
        provider,
        "request",
        AsyncMock(
            return_value=normalize_response(native_response([message("I will call the tool")]))
        ),
    )
    with pytest.raises(ValueError, match="未返回搜索工具调用"):
        await provider.check_connection(settings(provider))


@pytest.mark.parametrize("code", [400, 401, 403, 404, 429, 500])
async def test_provider_errors_are_actionable_and_do_not_expose_remote_body_or_key(
    provider, monkeypatch, code
):
    transport(
        monkeypatch,
        lambda request: httpx.Response(code, json={"error": "fixture-key remote details"}),
    )
    with pytest.raises(ValueError, match=str(code)) as error:
        await provider.call(settings(provider), "JSON", {})
    assert "fixture-key" not in str(error.value)


async def test_switching_hosts_clears_old_key_but_same_host_preserves_it(tmp_path):
    container = await build_container(Settings(data_dir=tmp_path))
    try:
        jobs = container.jobs
        await jobs.save_settings(SettingsInput(apiKey="old-key"))
        await jobs.save_settings(SettingsInput(model="other-model"))
        assert (
            jobs.provider.cipher.decrypt((await jobs.settings(True))["encryptedKey"].encode())
            == b"old-key"
        )
        changed = await jobs.save_settings(SettingsInput(baseUrl=ARK, model="ep-test"))
        assert changed["hasApiKey"] is False
        assert (await jobs.settings(True))["encryptedKey"] == ""
        assert "encryptedKey" not in changed
        await jobs.save_settings(SettingsInput(baseUrl=ARK, model="ep-test", apiKey="new-key"))
        assert (
            jobs.provider.cipher.decrypt((await jobs.settings(True))["encryptedKey"].encode())
            == b"new-key"
        )
    finally:
        await container.db.close()
