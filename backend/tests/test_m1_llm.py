import json

import httpx
import pytest

from app.agent.llm import QwenLLMClient


@pytest.mark.asyncio
async def test_qwen_llm_json_extracts_fenced_payload_and_usage():
    async def handler(request):
        payload = json.loads(request.content)
        assert payload["response_format"] == {"type": "json_object"}
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "prefix\n```json\n{\"ok\": true}\n```"}}],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 3,
                "prompt_tokens_details": {"cached_tokens": 4},
            },
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        llm = QwenLLMClient("test", client=client)
        result, usage = await llm.chat_json([{"role": "user", "content": "hi"}], model="fake")
    assert result == {"ok": True}
    assert usage.prompt_tokens == 10
    assert usage.completion_tokens == 3
    assert usage.cached_tokens == 4


@pytest.mark.asyncio
async def test_qwen_llm_stream_yields_deltas_then_final_usage():
    body = "\n".join([
        'data: {"choices":[{"delta":{"content":"hello "}}]}',
        'data: {"choices":[{"delta":{"content":"world"}}]}',
        'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":2,"prompt_tokens_details":{"cached_tokens":1}}}',
        "data: [DONE]",
        "",
    ])

    async def handler(request):
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        llm = QwenLLMClient("test", client=client)
        chunks = [item async for item in llm.chat_stream([{"role": "user", "content": "hi"}], model="fake")]
    assert "".join(item.delta for item in chunks) == "hello world"
    assert chunks[-1].done is True
    assert chunks[-1].usage.prompt_tokens == 5
    assert chunks[-1].usage.cached_tokens == 1
