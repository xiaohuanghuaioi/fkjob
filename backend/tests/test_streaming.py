"""Clock-free checks of streamed text, native tool boundaries and interruption."""

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from app.ai.provider import Provider
from app.ai.streaming import read_stream
from app.composition import build_container
from app.core.config import Settings
from app.domain.schemas import MessageInput, SettingsInput
from app.domain.sync import changes_after


def frame(value):
    return ("data: " + json.dumps(value, ensure_ascii=False) + "\n\n").encode()


def chunk(delta, finish=None):
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


class Frames(httpx.AsyncByteStream):
    def __init__(self, events):
        self.events = events

    async def __aiter__(self):
        for event in self.events:
            # Deliberately split UTF-8 and SSE frames across arbitrary packets.
            packet = frame(event)
            yield packet[:27]
            yield packet[27:]


def response(events):
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Frames(events))


async def test_chat_stream_delivers_cumulative_text_and_ignores_reasoning():
    sink = AsyncMock()
    result = await read_stream(
        response(
            [
                chunk({"reasoning_content": "private reasoning"}),
                chunk({"content": "今"}),
                chunk({"content": "天"}),
                chunk({}, "stop"),
            ]
        ),
        False,
        sink,
    )
    assert [call.args[0] for call in sink.await_args_list] == ["今", "今天"]
    assert result["choices"][0]["message"]["content"] == "今天"
    assert "private reasoning" not in str(result)


async def test_partial_tool_arguments_are_assembled_without_displaying_or_executing():
    sink = AsyncMock()
    result = await read_stream(
        response(
            [
                chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call-1",
                                "function": {
                                    "name": "get_application_status",
                                    "arguments": '{"period":',
                                },
                            }
                        ]
                    }
                ),
                chunk({"tool_calls": [{"index": 0, "function": {"arguments": '"today"}'}}]}),
                chunk({}, "tool_calls"),
            ]
        ),
        False,
        sink,
    )
    call = result["choices"][0]["message"]["tool_calls"][0]
    assert call["id"] == "call-1" and json.loads(call["function"]["arguments"]) == {
        "period": "today"
    }
    sink.assert_not_awaited()
    with pytest.raises(ValueError, match="未收到完成标记"):
        await read_stream(
            response(
                [
                    chunk(
                        {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "partial",
                                    "function": {"name": "search_jobs", "arguments": "{}"},
                                }
                            ]
                        }
                    )
                ]
            ),
            False,
            sink,
        )


async def test_responses_stream_preserves_completed_tool_items_without_exposing_reasoning():
    sink = AsyncMock()
    item = {
        "type": "function_call",
        "id": "fc1",
        "call_id": "call1",
        "name": "get_current_time",
        "arguments": "{}",
    }
    result = await read_stream(
        response(
            [
                {"type": "response.reasoning_text.delta", "delta": "private reasoning"},
                {"type": "response.output_item.done", "output_index": 0, "item": item},
                {
                    "type": "response.completed",
                    "response": {"status": "completed", "output": [item]},
                },
            ]
        ),
        True,
        sink,
    )
    call = result["choices"][0]["message"]["tool_calls"][0]
    assert call["function"]["name"] == "get_current_time"
    sink.assert_not_awaited()
    assert "private reasoning" not in str(result)


async def test_responses_stream_delivers_text_before_terminal_response():
    sink = AsyncMock()
    result = await read_stream(
        response(
            [
                {"type": "response.output_text.delta", "delta": "你"},
                {"type": "response.output_text.delta", "delta": "好"},
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "output": [
                            {
                                "type": "message",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": "你好"}],
                            }
                        ],
                    },
                },
            ]
        ),
        True,
        sink,
    )
    assert [call.args[0] for call in sink.await_args_list] == ["你", "你好"]
    assert result["choices"][0]["message"]["content"] == "你好"


@pytest.mark.parametrize("responses", [True, False])
async def test_provider_requests_real_streaming_in_both_protocols(tmp_path, monkeypatch, responses):
    provider = Provider(tmp_path)
    events = (
        [
            {"type": "response.output_text.delta", "delta": "你好"},
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "你好"}],
                        }
                    ],
                },
            },
        ]
        if responses
        else [chunk({"content": "你好"}), chunk({}, "stop")]
    )
    original = httpx.AsyncClient

    def handler(request):
        assert json.loads(request.content)["stream"] is True
        return response(events)

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: original(
            **kwargs, transport=httpx.MockTransport(handler), trust_env=False
        ),
    )
    settings = {
        "baseUrl": "https://model.test/v1/" + ("responses" if responses else "chat/completions"),
        "model": "fixture-model",
        "encryptedKey": provider.encrypt("fixture-key"),
    }
    sink = AsyncMock()
    result = await provider.request(
        settings, {"messages": [{"role": "user", "content": "你好"}]}, on_text=sink
    )
    assert result["choices"][0]["message"]["content"] == "你好"
    sink.assert_awaited_with("你好")


async def test_text_is_persisted_and_available_for_sse_before_generation_finishes(
    tmp_path, monkeypatch
):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs
    entered, finish = asyncio.Event(), asyncio.Event()

    async def model(settings, payload, *, on_text):
        await on_text("今天已确认")
        entered.set()
        await finish.wait()
        return {
            "choices": [{"message": {"content": "今天已确认成功 95 条。"}, "finish_reason": "stop"}]
        }

    try:
        await jobs.save_settings(SettingsInput(apiKey="fixture-key"))

        async def current_status(decision, value):
            return "", [
                {
                    "tool": "get_application_status",
                    "period": "today",
                    "scope": "account",
                    "asOf": "2026-11-24T22:00:00+08:00",
                    "counts": {
                        "greet": {
                            "completed": 95,
                            "uncertain": 0,
                            "failed": 0,
                            "queued": 0,
                            "leased": 0,
                            "canceled": 0,
                        },
                        "resume": {
                            "completed": 0,
                            "uncertain": 0,
                            "failed": 0,
                            "queued": 0,
                            "leased": 0,
                            "canceled": 0,
                        },
                    },
                }
            ]

        monkeypatch.setattr(jobs.chat, "read_status", current_status)
        monkeypatch.setattr(jobs.provider, "request", model)
        ack = await jobs.chat.accept(
            MessageInput(prompt="今天发了多少", requestId="streaming_message_1")
        )
        cursor = jobs.db.revision
        work = asyncio.create_task(jobs.chat.process(ack["id"]))
        await asyncio.wait_for(entered.wait(), timeout=1)
        assert not work.done()
        message = (await jobs.conversation(ack["conversationId"]))["messages"][-1]
        assert message["text"] == "今天已确认" and message["status"] == "in_progress"
        update = await changes_after(jobs.db, cursor)
        assert any(
            p["kind"] == "message" and p["data"].get("text") == "今天已确认"
            for p in update["changes"]
        )
        finish.set()
        await work
        message = (await jobs.conversation(ack["conversationId"]))["messages"][-1]
        assert message["text"] == "今天已确认成功 95 条。" and message["status"] == "completed"
    finally:
        finish.set()
        await jobs.db.close()


async def test_interrupted_stream_preserves_partial_text_and_explicit_retry_clears_it(
    tmp_path, monkeypatch
):
    container = await build_container(Settings(data_dir=tmp_path))
    jobs = container.jobs

    async def model(settings, payload, *, on_text):
        await on_text("已经收到的文字")
        raise ValueError("模型流式输出中断")

    try:
        await jobs.save_settings(SettingsInput(apiKey="fixture-key"))
        monkeypatch.setattr(jobs.provider, "request", model)
        ack = await jobs.chat.accept(MessageInput(prompt="你好", requestId="streaming_message_2"))
        result = await jobs.chat.process(ack["id"])
        assert result["kind"] == "error"
        assert result["text"].startswith("已经收到的文字\n\n") and "流式输出中断" in result["text"]
        await jobs.chat.retry(ack["id"])
        message = (await jobs.conversation(ack["conversationId"]))["messages"][-1]
        assert message["text"] == "" and message["status"] == "queued"
    finally:
        await jobs.db.close()
