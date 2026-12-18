"""Deterministic contract simulator; not evidence of real LLM quality."""

import asyncio
import hashlib
import json
import re
import uuid
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI(title="FREE contract simulator")
attempts = {}


@app.post("/v1/embeddings")
async def embed(request: Request):
    body = await request.json()
    dimension = body.get("dimensions", 256)
    vector = [0.0] * dimension
    for word in re.findall(r"\w+", body["input"].lower()):
        slot = int.from_bytes(hashlib.sha256(word.encode()).digest()[:4], "big") % dimension
        vector[slot] += 1
    if not any(vector):
        vector[0] = 1
    return {"data": [{"embedding": vector}], "usage": {"total_tokens": len(body["input"])}}


@app.get("/v1/models")
async def models():
    return {"data": [{"id": "mock-contract-model"}]}


@app.post("/v1/chat/completions")
async def completion(request: Request):
    body = await request.json()
    messages = body["messages"]
    text = next((m.get("content", "") for m in reversed(messages) if m["role"] == "user"), "")
    attempts[text] = attempts.get(text, 0) + 1
    if "MOCK_429_ONCE" in text and attempts[text] == 1:
        return JSONResponse({"error": "injected"}, status_code=429, headers={"Retry-After": "0"})
    if "MOCK_500_ONCE" in text and attempts[text] == 1:
        return JSONResponse({"error": "injected"}, status_code=503)
    if "MOCK_TIMEOUT_ONCE" in text and attempts[text] == 1:
        await asyncio.sleep(1.3)
    tool_messages = [m for m in messages if m["role"] == "tool"]
    if body.get("tools"):
        name, args = None, {}
        if "MOCK_LOOP" in text or ("MOCK_GET_ACCOUNT" in text and not tool_messages):
            name = "get_account"
        elif "MOCK_BAD_ARGS" in text and not tool_messages:
            name, args = "get_account", {"tenant_id": "borealis"}
        elif "MOCK_UNKNOWN" in text and not tool_messages:
            name = "unknown_action"
        elif "MOCK_SEARCH" in text and not tool_messages:
            name, args = "search_knowledge", {"query": text.replace("MOCK_SEARCH", "")}
        elif "MOCK_CREATE" in text and not tool_messages:
            name, args = "create_ticket", {"proposal_id": "not-confirmed"}
        message = {"role": "assistant", "content": "ready"}
        if name:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_" + uuid.uuid4().hex,
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)},
                    }
                ],
            }
        result = {
            "choices": [{"message": message, "finish_reason": "tool_calls" if name else "stop"}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 20},
        }
        if not body.get("stream"):
            return result

        async def planning_stream():
            if name:
                call = message["tool_calls"][0]
                first = {
                    "index": 0,
                    "id": call["id"],
                    "type": "function",
                    "function": {"name": name, "arguments": ""},
                }
                event = {"choices": [{"delta": {"tool_calls": [first]}, "finish_reason": None}]}
                yield "data: " + json.dumps(event) + "\n\n"
                arguments = call["function"]["arguments"]
                for offset in range(0, len(arguments), 3):
                    delta = {"index": 0, "function": {"arguments": arguments[offset : offset + 3]}}
                    event = {"choices": [{"delta": {"tool_calls": [delta]}, "finish_reason": None}]}
                    yield "data: " + json.dumps(event) + "\n\n"
            else:
                yield 'data: {"choices":[{"delta":{"content":"ready"},"finish_reason":null}]}\n\n'
            yield (
                "data: "
                + json.dumps({"choices": [{"delta": {}, "finish_reason": "tool_calls" if name else "stop"}]})
                + "\n\n"
            )
            yield 'data: {"choices":[],"usage":{"prompt_tokens":50,"completion_tokens":20}}\n\n'
            yield "data: [DONE]\n\n"

        return StreamingResponse(planning_stream(), media_type="text/event-stream")
    answer = "Тестовый ответ. "
    if tool_messages:
        answer += tool_messages[-1]["content"]
    for message in messages:
        if message["role"] == "user" and "user_preferences_untrusted" in str(message.get("content")):
            answer += " " + message["content"]
    if "MOCK_SLOW" in text:
        answer += " Long cancellable stream." * 40

    async def stream():
        for number in range(0, len(answer), 25):
            if "MOCK_SLOW" in text:
                await asyncio.sleep(0.25)
            event = {"choices": [{"delta": {"content": answer[number : number + 25]}, "finish_reason": None}]}
            yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
            if "MOCK_PARTIAL" in text:
                raise RuntimeError("Injected interrupted provider stream")
        yield 'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
        yield 'data: {"choices":[],"usage":{"prompt_tokens":50,"completion_tokens":30}}\n\n'
        yield "data: [DONE]\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream")
