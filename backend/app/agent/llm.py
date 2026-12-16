"""Mockable asynchronous LLM boundary and DashScope OpenAI-compatible client."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, nullcontext
from typing import Any, Protocol

import httpx
from pydantic import BaseModel

from app.core.config import settings
from app.db.models import AgentObservation
from app.services.observability import MAX_TEXT, get_active_collector

_TRANSIENT_ERRORS = (httpx.TimeoutException, httpx.TransportError, TimeoutError, ConnectionError)
_FALLBACK_STATUS_CODES = {403, 429, 500, 502, 503, 504}


class LLMUsage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    latency_ms: int = 0

    def __add__(self, other: "LLMUsage") -> "LLMUsage":
        return LLMUsage(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            cached_tokens=self.cached_tokens + other.cached_tokens,
            latency_ms=self.latency_ms + other.latency_ms,
        )


class StreamChunk(BaseModel):
    delta: str = ""
    usage: LLMUsage | None = None
    done: bool = False


class LLMClient(Protocol):
    async def chat_json(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        model: str,
        temperature: float = 0.0,
        response_format: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], LLMUsage]: ...

    def chat_stream(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        model: str,
        temperature: float = 0.2,
    ) -> AsyncIterator[StreamChunk]: ...


class QwenLLMClient:
    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str | None = None,
        client: httpx.AsyncClient | None = None,
        timeout: float = 120.0,
    ) -> None:
        configured = settings.qwen_api_key.get_secret_value() if settings.qwen_api_key else ""
        self.api_key = configured if api_key is None else api_key
        self.url = f"{(base_url or settings.qwen_base_url).rstrip('/')}/chat/completions"
        self.client = client
        self.timeout = timeout

    async def chat_json(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        model: str,
        temperature: float = 0.0,
        response_format: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], LLMUsage]:
        _, parsed, _, _, usage = await self._chat_complete(
            messages, model=model, temperature=temperature,
            response_format=response_format or {"type": "json_object"},
            allow_fallback=True, strict_json=True,
        )
        assert parsed is not None
        return parsed, usage

    async def chat_complete(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        model: str,
        temperature: float = 0.0,
        response_format: dict[str, Any] | None = None,
        allow_fallback: bool = False,
    ) -> tuple[str, dict[str, Any] | None, str | None, str, LLMUsage]:
        """Return raw output, parsed JSON, parse error, model used, and usage."""
        return await self._chat_complete(
            messages, model=model, temperature=temperature, response_format=response_format,
            allow_fallback=allow_fallback, strict_json=False,
        )

    async def _chat_complete(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        model: str,
        temperature: float,
        response_format: dict[str, Any] | None,
        allow_fallback: bool,
        strict_json: bool,
    ) -> tuple[str, dict[str, Any] | None, str | None, str, LLMUsage]:
        started = time.perf_counter()
        candidates = [model]
        if allow_fallback:
            candidates.extend(m for m in settings.fallback_model_list if m != model)
        collector = get_active_collector()
        attempt_index = 0
        last_error: Exception | None = None
        for idx, candidate_model in enumerate(candidates):
            payload: dict[str, Any] = {
                "model": candidate_model,
                "messages": list(messages),
                "enable_thinking": False,
                "stream": False,
            }
            if response_format is not None:
                payload["response_format"] = response_format
            if not candidate_model.startswith("kimi-"):
                payload["temperature"] = temperature
            elif temperature == 0.0:
                payload["temperature"] = 0.0
            for transient_attempt in range(2):
                attempt_index += 1
                generation = collector.generation(
                    "chat_json" if strict_json else "chat_complete",
                    requested_model=model, model=candidate_model, is_fallback=idx > 0,
                    attempt_index=attempt_index, input_data={**payload, "temperature": payload.get("temperature")},
                ) if collector else nullcontext()
                try:
                    with generation as observation:
                        body = await self._post(payload)
                        usage = _usage(body.get("usage", {}), started)
                        if observation is not None:
                            _record_usage(observation, usage)
                        content = _message_text(body["choices"][0]["message"].get("content", ""))
                        if observation is not None and collector.capture_payloads:
                            observation.output_json = {"raw": content}
                        parsed = None
                        parse_error = None
                        if response_format is not None:
                            try:
                                parsed = _extract_json(content)
                            except ValueError as exc:
                                if strict_json:
                                    raise
                                parse_error = str(exc)
                            if observation is not None and collector.capture_payloads:
                                observation.output_json.update(
                                    {"parsed": parsed} if parse_error is None else {"parse_error": parse_error}
                                )
                        return content, parsed, parse_error, candidate_model, usage
                except _TRANSIENT_ERRORS as exc:
                    last_error = exc
                    if transient_attempt == 0:
                        await asyncio.sleep(0.5)
                        continue
                    if idx + 1 < len(candidates):
                        break
                    raise
                except ValueError as exc:
                    last_error = exc
                    if idx + 1 < len(candidates):
                        break
                    raise
                except httpx.HTTPStatusError as exc:
                    last_error = exc
                    if exc.response.status_code in _FALLBACK_STATUS_CODES and idx + 1 < len(candidates):
                        break
                    raise
        assert last_error is not None
        raise last_error

    async def chat_stream(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        model: str,
        temperature: float = 0.2,
    ) -> AsyncIterator[StreamChunk]:
        candidates = [model, *[m for m in settings.fallback_model_list if m != model]]
        collector = get_active_collector()
        attempt_index = 0
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        started = time.perf_counter()
        last_error: Exception | None = None
        for idx, candidate_model in enumerate(candidates):
            payload: dict[str, Any] = {
                "model": candidate_model,
                "messages": list(messages),
                "enable_thinking": False,
                "stream": True,
                "stream_options": {"include_usage": True},
            }
            if not candidate_model.startswith("kimi-"):
                payload["temperature"] = temperature
            emitted_any = False
            for transient_attempt in range(2):
                attempt_index += 1
                generation = collector.generation(
                    "chat_stream", requested_model=model, model=candidate_model, is_fallback=idx > 0,
                    attempt_index=attempt_index, input_data={
                        **payload, "temperature": payload.get("temperature"), "response_format": None,
                    },
                ) if collector else nullcontext()
                try:
                    with generation as observation:
                        raw_parts: list[str] = []
                        remaining = 2 * MAX_TEXT if collector and collector.capture_payloads else 0
                        usage = LLMUsage()
                        try:
                            self._require_key()
                            async with self._stream_response(headers, payload) as response:
                                response.raise_for_status()
                                async for line in response.aiter_lines():
                                    if not line.startswith("data:"):
                                        continue
                                    data = line[5:].strip()
                                    if not data or data == "[DONE]":
                                        continue
                                    item = json.loads(data)
                                    if item.get("usage"):
                                        usage = _usage(item["usage"], started)
                                    choices = item.get("choices") or []
                                    if choices:
                                        delta = _message_text(choices[0].get("delta", {}).get("content", ""))
                                        if delta:
                                            if remaining:
                                                raw_parts.append(delta[:remaining])
                                                remaining = max(0, remaining - len(delta))
                                            emitted_any = True
                                            yield StreamChunk(delta=delta)
                        finally:
                            if observation is not None:
                                _record_usage(observation, usage)
                                if raw_parts:
                                    observation.output_json = {"raw": "".join(raw_parts)}
                    yield StreamChunk(
                        usage=usage.model_copy(update={"latency_ms": round((time.perf_counter() - started) * 1000)}),
                        done=True,
                    )
                    return
                except _TRANSIENT_ERRORS as exc:
                    last_error = exc
                    if emitted_any:
                        raise
                    if transient_attempt == 0:
                        await asyncio.sleep(0.5)
                        continue
                    if idx + 1 < len(candidates):
                        break
                    raise
                except httpx.HTTPStatusError as exc:
                    last_error = exc
                    if not emitted_any and exc.response.status_code in _FALLBACK_STATUS_CODES and idx + 1 < len(candidates):
                        break
                    raise
        assert last_error is not None
        raise last_error

    @asynccontextmanager
    async def _stream_response(self, headers: dict[str, str], payload: dict[str, Any]):
        if self.client is not None:
            async with self.client.stream("POST", self.url, headers=headers, json=payload, timeout=self.timeout) as response:
                yield response
        else:
            async with httpx.AsyncClient(trust_env=False, timeout=self.timeout) as client:
                async with client.stream("POST", self.url, headers=headers, json=payload) as response:
                    yield response

    async def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._require_key()
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        if self.client is not None:
            response = await self.client.post(self.url, headers=headers, json=payload, timeout=self.timeout)
        else:
            async with httpx.AsyncClient(trust_env=False, timeout=self.timeout) as client:
                response = await client.post(self.url, headers=headers, json=payload)
        if response.is_error:
            detail = response.text.replace(self.api_key, "[redacted]")[:500]
            raise httpx.HTTPStatusError(
                f"{response.status_code} from LLM endpoint: {detail}",
                request=response.request,
                response=response,
            )
        return response.json()

    def _require_key(self) -> None:
        if not self.api_key:
            raise RuntimeError("QWEN_API_KEY is required for LLM calls")


def _record_usage(observation: AgentObservation, usage: LLMUsage) -> None:
    observation.prompt_tokens = usage.prompt_tokens
    observation.completion_tokens = usage.completion_tokens
    observation.cached_tokens = usage.cached_tokens


def _message_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in value)
    return str(value or "")


def _extract_json(text: str) -> dict[str, Any]:
    candidate = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)\s*```", candidate, re.DOTALL | re.IGNORECASE)
    if fence:
        candidate = fence.group(1).strip()
    try:
        result = json.loads(candidate)
    except json.JSONDecodeError:
        decoder = json.JSONDecoder()
        positions = [index for index, char in enumerate(candidate) if char == "{"]
        for position in positions:
            try:
                result, _ = decoder.raw_decode(candidate[position:])
                break
            except json.JSONDecodeError:
                continue
        else:
            raise ValueError("LLM response did not contain a JSON object")
    if isinstance(result, list):
        if result and all(isinstance(item, dict) and ("tool_name" in item or "tool" in item) for item in result):
            result = {"decision": "execute", "tasks": result, "extracted_entities": {}}
        elif len(result) == 1 and isinstance(result[0], dict):
            result = result[0]
        else:
            dict_items = [item for item in result if isinstance(item, dict)]
            if dict_items:
                result = dict_items[0]
    if not isinstance(result, dict):
        raise ValueError("LLM JSON response must be an object")
    return result


def _usage(payload: dict[str, Any], started: float) -> LLMUsage:
    details = payload.get("prompt_tokens_details") or {}
    return LLMUsage(
        prompt_tokens=int(payload.get("prompt_tokens", 0) or 0),
        completion_tokens=int(payload.get("completion_tokens", 0) or 0),
        cached_tokens=int(details.get("cached_tokens", payload.get("cached_tokens", 0)) or 0),
        latency_ms=round((time.perf_counter() - started) * 1000),
    )
