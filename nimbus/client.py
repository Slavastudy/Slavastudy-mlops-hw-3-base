import asyncio
import json
import os
import time
import uuid
import httpx
from .core import ControlledError


class Client:
    def __init__(self, namespace=None, url=None):
        self.namespace = namespace
        self.client = httpx.AsyncClient(
            base_url=url or os.getenv("APP_URL", "http://localhost:8080"), timeout=100, trust_env=False
        )

    def headers(self, user="alice"):
        result = {"Authorization": "Bearer " + os.getenv("TOKEN_" + user.upper(), "")}
        if self.namespace:
            result.update(
                {"X-Test-Key": os.getenv("EVAL_ADMIN_TOKEN", ""), "X-Test-Namespace": self.namespace}
            )
        return result

    async def close(self):
        await self.client.aclose()

    async def request(self, method, path, body=None, user="alice", expected=200):
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("Only local API paths allowed")
        response = await self.client.request(method, path, headers=self.headers(user), json=body)
        if response.status_code != expected:
            raise ControlledError(
                "client_http", f"{method} {path}: HTTP {response.status_code}", response.status_code
            )
        return response.json()

    async def conversation(self, user="alice"):
        return (await self.request("POST", "/conversations", user=user))["conversation_id"]

    async def message(self, conversation, text, user="alice", key=None, print_text=False):
        started = time.perf_counter()
        result = {"answer": "", "events": [], "state": "failed", "client_ttft_seconds": None}
        try:
            async with self.client.stream(
                "POST",
                f"/conversations/{conversation}/messages",
                headers=self.headers(user),
                json={"text": text, "idempotency_key": key or uuid.uuid4().hex},
            ) as response:
                result["http_status"] = response.status_code
                if response.status_code != 200:
                    await response.aread()
                    result["error"] = response.json().get("error", "http_error")
                    return result
                event = ""
                async for line in response.aiter_lines():
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        data = json.loads(line[5:].strip())
                        result["events"].append({"event": event, "data": data})
                        if event == "meta":
                            result.update(data)
                        elif event == "text_delta":
                            piece = data.get("text", "")
                            result["answer"] += piece
                            if piece.strip() and result["client_ttft_seconds"] is None:
                                result["client_ttft_seconds"] = time.perf_counter() - started
                            if print_text:
                                print(piece, end="", flush=True)
                        elif event == "error":
                            result["error"] = data.get("error")
                        elif event == "done":
                            result.update(data)
        except (httpx.HTTPError, ValueError) as error:
            result["error"] = type(error).__name__
        finally:
            result["client_duration_seconds"] = time.perf_counter() - started
        if result.get("request_id") and not result.get("replay"):
            try:
                result["record"] = await self.request("GET", "/requests/" + result["request_id"], user=user)
            except ControlledError:
                pass
        return result

    async def ready(self):
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            try:
                response = await self.client.get(
                    "/ready", timeout=min(2, max(0.05, deadline - time.monotonic()))
                )
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(min(0.5, max(0, deadline - time.monotonic())))
        raise ControlledError("startup", "Application not ready after 45 seconds", 503)
