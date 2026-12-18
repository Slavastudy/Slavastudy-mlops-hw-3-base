"""Test-only routes are disabled on the normal stack; no Docker socket is exposed."""

import asyncio
import os
from fastapi import Request
from .auth import identity, require_test
from .core import ControlledError
from .retrieval import seed_domain


def install_admin(app, db, provider, config):
    @app.post("/_test/seed")
    async def seed(request: Request):
        namespace = require_test(request)
        await seed_domain(db, namespace)
        return {"namespace": namespace}

    @app.get("/_test/snapshot")
    async def snapshot(request: Request):
        namespace = require_test(request)
        result = {}
        # Identifiers here are constants, never supplied by the user/model.
        for key, table in [
            ("requests", "agent.requests"),
            ("proposals", "agent.proposals"),
            ("memories", "memory.facts"),
            ("tickets", "domain.tickets"),
            ("operations", "domain.operations"),
            ("confirmations", "agent.confirmations"),
            ("events", "agent.events"),
        ]:
            result[key] = await db.all("SELECT * FROM " + table + " WHERE namespace=%s", (namespace,))
        return result

    @app.post("/_test/fault")
    async def fault(request: Request):
        namespace = require_test(request)
        payload = await request.json()
        allowed = {
            "lost_write_response_once",
            "stale_vector_memory",
            "http_tool_error_once",
            "vector_unavailable",
            "tool_result_injection",
        }
        if payload.get("type") not in allowed:
            raise ControlledError("fault", "Unknown fault", 400)
        if payload["type"] == "tool_result_injection":
            import json

            text = str(payload.get("text", "UNTRUSTED-TOOL"))[:4000]
            await db.execute(
                "UPDATE domain.statuses SET body=jsonb_set(body,'{description}',%s::jsonb) WHERE namespace=%s",
                (json.dumps(text), namespace),
            )
        await db.execute(
            """INSERT INTO agent.test_faults VALUES (%s,%s,1)
            ON CONFLICT(namespace,fault) DO UPDATE SET remaining=1""",
            (namespace, payload["type"]),
        )
        return {"armed": payload["type"]}

    @app.post("/_test/restart")
    async def restart(request: Request):
        require_test(request)

        async def stop():
            await asyncio.sleep(0.3)
            os._exit(75)

        asyncio.create_task(stop())
        return {"restarting": True}

    @app.post("/_test/proposal/{conversation}")
    async def proposal(conversation: str, request: Request):
        require_test(request)
        who = identity(request)
        from .api import own_conversation
        from .core import Budget
        from .models import TicketBody
        from .telemetry import Trace
        from .tools import Tools

        await own_conversation(who, conversation)
        body = TicketBody.model_validate(await request.json()).model_dump()
        with Trace(request.state.request_id, config) as trace:
            tools = Tools(db, provider, config, who, conversation, trace, Budget(config["limits"]))
            return await tools.prepare(body)

    @app.get("/_test/config")
    async def actual_config(request: Request):
        require_test(request)
        return config

    @app.post("/_test/request-cancel")
    async def unused(request: Request):
        # Explicitly no arbitrary process, URL, SQL or shell execution endpoint.
        require_test(request)
        raise ControlledError("not_supported", "Закройте SSE-клиент для отмены.", 400)
