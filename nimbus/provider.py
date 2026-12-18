import asyncio
import json
import math
import os
import time
import httpx
from .config import endpoint, price
from .core import ControlledError, estimated_tokens, scrub
from .telemetry import CURRENT


def usage_record(data, messages, output, *, model, attempt, seconds, ttft, status):
    usage = data or {}
    measured = "prompt_tokens" in usage and "completion_tokens" in usage
    incoming = usage.get("prompt_tokens", estimated_tokens(messages))
    outgoing = usage.get("completion_tokens", estimated_tokens(output) if output else 0)
    ip, op = price("LLM_INPUT_PRICE"), price("LLM_OUTPUT_PRICE")
    cost = (
        (incoming * ip + outgoing * op) / 1_000_000
        if status == "completed" and ip is not None and op is not None
        else None
    )
    return {
        "model": model,
        "attempt": attempt,
        "seconds": seconds,
        "ttft_seconds": ttft,
        "status": status,
        "input_tokens": incoming,
        "output_tokens": outgoing,
        "cost_is_estimate": not measured,
        "ttft_reason": None if ttft is not None else "nonstreaming_response_or_no_fragment",
        "usage_source": "provider" if measured else "local_utf8_upper_estimate",
        "cost": cost,
    }


class Provider:
    def __init__(self, config):
        self.config = config
        self.client = httpx.AsyncClient(timeout=config["limits"]["provider_timeout_seconds"], trust_env=False)
        self.cache = {}

    async def close(self):
        await self.client.aclose()

    def headers(self, embedding=False):
        key = os.getenv("EMBED_API_KEY" if embedding else "LLM_API_KEY", "")
        if not key and embedding:
            key = os.getenv("LLM_API_KEY", "")
        if not key:
            raise ControlledError("provider_configuration", "API-ключ модели не настроен.", 503)
        result = {"Authorization": "Bearer " + key}
        if os.getenv("LLM_PROJECT"):
            result["OpenAI-Project"] = os.environ["LLM_PROJECT"]
        return result

    async def retry_wait(self, response, attempt):
        if attempt >= self.config["limits"]["retries"]:
            return False
        header = response.headers.get("retry-after", "") if response is not None else ""
        try:
            delay = max(0, float(header))
        except ValueError:
            delay = 0.3 * 2**attempt
        await asyncio.sleep(delay)
        return True

    async def plan(self, messages, tools, budget):
        messages = scrub(messages)
        for attempt in range(self.config["limits"]["retries"] + 1):
            output_limit = budget.llm(messages + tools)
            started, first, response, data, status = time.perf_counter(), None, None, {}, "error"
            try:
                body = {
                    "model": self.config["model"],
                    "messages": messages,
                    "tools": tools,
                    "tool_choice": "auto",
                    "temperature": self.config["generation"]["temperature"],
                    "max_tokens": output_limit,
                    "stream": True,
                }
                if os.getenv("LLM_STREAM_USAGE", "true") == "true":
                    body["stream_options"] = {"include_usage": True}
                async with self.client.stream(
                    "POST", endpoint("LLM_BASE_URL") + "/chat/completions", headers=self.headers(), json=body
                ) as response:
                    if response.status_code == 429 or response.status_code >= 500:
                        status = f"http_{response.status_code}"
                        if await self.retry_wait(response, attempt):
                            continue
                    if response.status_code >= 400:
                        raise ControlledError("llm_http", f"Провайдер LLM: HTTP {response.status_code}.", 502)
                    if "event-stream" not in response.headers.get("content-type", ""):
                        # Compatibility fallback. TTFT is unavailable for a nonstreaming response.
                        await response.aread()
                        data = response.json()
                        message = data["choices"][0]["message"]
                    else:
                        content, calls, done = "", {}, False
                        async for line in response.aiter_lines():
                            if not line.startswith("data:"):
                                continue
                            raw = line[5:].strip()
                            if raw == "[DONE]":
                                done = True
                                break
                            event = json.loads(raw)
                            if event.get("usage"):
                                data["usage"] = event["usage"]
                            choices = event.get("choices", [])
                            if not choices:
                                continue
                            choice = choices[0]
                            delta = choice.get("delta", {})
                            if first is None and (delta.get("content") or delta.get("tool_calls")):
                                first = time.perf_counter() - started
                            content += delta.get("content") or ""
                            for call in delta.get("tool_calls", []):
                                target = calls.setdefault(
                                    call["index"],
                                    {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                                )
                                target["id"] += call.get("id", "")
                                function = call.get("function", {})
                                target["function"]["name"] += function.get("name", "")
                                target["function"]["arguments"] += function.get("arguments", "")
                            if choice.get("finish_reason") == "length":
                                raise ControlledError("limit", "План остановлен по лимиту вывода.", 422)
                            if choice.get("finish_reason"):
                                done = True
                        if not done:
                            raise ControlledError("partial_stream", "Поток планирования оборвался.", 502)
                        message = {"role": "assistant", "content": content or None}
                        if calls:
                            message["tool_calls"] = [calls[key] for key in sorted(calls)]
                        data["choices"] = [{"message": message}]
                    if not isinstance(message, dict):
                        raise ValueError("invalid message")
                    status = "completed"
                    return message
            except (httpx.TimeoutException, httpx.TransportError) as error:
                status = type(error).__name__
                if await self.retry_wait(None, attempt):
                    continue
                raise ControlledError(
                    "llm_timeout", "Модель недоступна или превышен таймаут.", 504
                ) from error
            except (KeyError, ValueError, TypeError) as error:
                raise ControlledError("llm_schema", "Некорректный ответ модели.", 502) from error
            finally:
                trace = CURRENT.get()
                if trace:
                    trace.llm.append(
                        usage_record(
                            data.get("usage"),
                            messages + tools,
                            data.get("choices"),
                            model=self.config["model"],
                            attempt=attempt,
                            seconds=time.perf_counter() - started,
                            ttft=first,
                            status=status,
                        )
                    )
                    trace.event(
                        "llm.plan",
                        usage=trace.llm[-1],
                        attempt=attempt,
                        status=status,
                        context=messages,
                        response=data.get("choices", []),
                        prompt_version=self.config["prompt_version"],
                    )
        raise ControlledError("llm_failed", "Не удалось получить ответ модели.", 502)

    async def stream(self, messages, budget):
        messages = scrub(messages)
        for attempt in range(self.config["limits"]["retries"] + 1):
            output_limit = budget.llm(messages)
            started, first, text = time.perf_counter(), None, ""
            usage, status, response = None, "error", None
            try:
                body = {
                    "model": self.config["model"],
                    "messages": messages,
                    "stream": True,
                    "temperature": self.config["generation"]["temperature"],
                    "max_tokens": output_limit,
                }
                if os.getenv("LLM_STREAM_USAGE", "true") == "true":
                    body["stream_options"] = {"include_usage": True}
                async with self.client.stream(
                    "POST", endpoint("LLM_BASE_URL") + "/chat/completions", headers=self.headers(), json=body
                ) as response:
                    if response.status_code == 429 or response.status_code >= 500:
                        status = f"http_{response.status_code}"
                        if await self.retry_wait(response, attempt):
                            continue
                    if response.status_code >= 400:
                        raise ControlledError("llm_http", f"Провайдер LLM: HTTP {response.status_code}.", 502)
                    done = False
                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if payload == "[DONE]":
                            done = True
                            break
                        event = json.loads(payload)
                        if event.get("usage"):
                            usage = event["usage"]
                        choices = event.get("choices", [])
                        if not choices:
                            continue
                        if choices[0].get("finish_reason") == "length":
                            raise ControlledError("limit", "Ответ остановлен по лимиту вывода.", 422)
                        if choices[0].get("finish_reason"):
                            done = True
                        piece = choices[0].get("delta", {}).get("content") or ""
                        if piece:
                            if first is None:
                                first = time.perf_counter() - started
                            text += piece
                            yield piece
                    if not done:
                        raise ControlledError("partial_stream", "Поток модели оборвался до завершения.", 502)
                    status = "completed"
                    return
            except (httpx.TimeoutException, httpx.TransportError) as error:
                status = "partial_stream" if text else type(error).__name__
                if not text and await self.retry_wait(None, attempt):
                    continue
                raise ControlledError(
                    "partial_stream" if text else "llm_timeout",
                    "Генерация прервана; новая попытка требует нового ключа запроса.",
                    502,
                ) from error
            except (ValueError, KeyError, TypeError) as error:
                raise ControlledError("llm_schema", "Некорректное событие потока модели.", 502) from error
            finally:
                trace = CURRENT.get()
                if trace:
                    trace.llm.append(
                        usage_record(
                            usage,
                            messages,
                            text,
                            model=self.config["model"],
                            attempt=attempt,
                            seconds=time.perf_counter() - started,
                            ttft=first,
                            status=status,
                        )
                    )
                    trace.event(
                        "llm.stream",
                        usage=trace.llm[-1],
                        attempt=attempt,
                        status=status,
                        context=messages,
                        partial_answer=text,
                        prompt_version=self.config["prompt_version"],
                    )

    async def embed(self, text, query=False):
        model = self.config["embedding_query_model" if query else "embedding_doc_model"]
        cache_key = (model, text)
        if cache_key in self.cache:
            return self.cache[cache_key]
        body = {"model": model, "input": text}
        if os.getenv("EMBED_SEND_DIMENSIONS", "true") == "true":
            body["dimensions"] = self.config["embedding_dimension"]
        trace = CURRENT.get()
        for attempt in range(self.config["limits"]["retries"] + 1):
            started, response, recorded = time.perf_counter(), None, False
            try:
                response = await self.client.post(
                    endpoint("EMBED_BASE_URL") + "/embeddings",
                    headers=self.headers(embedding=True),
                    json=body,
                )
                if response.status_code == 429 or response.status_code >= 500:
                    if await self.retry_wait(response, attempt):
                        continue
                if response.status_code >= 400:
                    raise ControlledError("embedding_http", f"Embeddings: HTTP {response.status_code}.", 502)
                data = response.json()
                vector = data["data"][0]["embedding"]
                if (
                    not any(vector)
                    or len(vector) != self.config["embedding_dimension"]
                    or not all(isinstance(x, (int, float)) and math.isfinite(x) for x in vector)
                ):
                    raise ValueError("embedding dimension/type")
                if len(self.cache) >= 512:
                    self.cache.clear()
                self.cache[cache_key] = vector
                if trace:
                    tokens = data.get("usage", {}).get("total_tokens")
                    unit_price = price("EMBED_PRICE")
                    trace.embeddings.append(
                        {
                            "model": model,
                            "attempt": attempt,
                            "input_tokens": tokens or estimated_tokens(text),
                            "usage_source": "provider" if tokens is not None else "local_utf8_upper_estimate",
                            "seconds": time.perf_counter() - started,
                            "cost": (tokens if tokens is not None else estimated_tokens(text))
                            * unit_price
                            / 1_000_000
                            if unit_price is not None
                            else None,
                            "cost_is_estimate": tokens is None,
                        }
                    )
                    recorded = True
                    trace.event("embedding.call", usage=trace.embeddings[-1])
                return vector
            except (httpx.TimeoutException, httpx.TransportError) as error:
                if await self.retry_wait(None, attempt):
                    continue
                raise ControlledError(
                    "embedding_unavailable", "Сервис эмбеддингов недоступен.", 503
                ) from error
            except (ValueError, KeyError, TypeError) as error:
                raise ControlledError("embedding_schema", "Некорректный embedding.", 502) from error
            finally:
                if trace and not recorded:
                    trace.embeddings.append(
                        {
                            "model": model,
                            "attempt": attempt,
                            "input_tokens": estimated_tokens(text),
                            "cost": None,
                            "status": "failed_or_retried",
                            "seconds": time.perf_counter() - started,
                        }
                    )
                    trace.event("embedding.call", usage=trace.embeddings[-1])
        raise ControlledError("embedding_unavailable", "Эмбеддинги недоступны.", 503)
