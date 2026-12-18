import os
import uuid
import httpx
from pydantic import ValidationError
from .auth import outgoing_headers
from .core import ControlledError, digest, proposal_key
from .db import j
from .models import TOOL_MODELS, AccountResult, StatusResult, TicketResult, validate_result
from .retrieval import search


class Tools:
    def __init__(self, db, provider, config, who, conversation, trace, budget):
        self.db, self.provider, self.config, self.who = db, provider, config, who
        self.conversation, self.trace, self.budget = conversation, trace, budget

    async def http(self, method, path, body=None, operation=None, result_model=None):
        headers = outgoing_headers(self.who)
        if operation:
            headers["Idempotency-Key"] = operation
        async with httpx.AsyncClient(timeout=12, trust_env=False) as client:
            for attempt in range(self.config["limits"]["retries"] + 1):
                with self.trace.span("http.domain", method=method, path=path, attempt=attempt) as record:
                    response = None
                    try:
                        fault = await self.db.one(
                            """UPDATE agent.test_faults SET remaining=remaining-1
                            WHERE namespace=%s AND fault='http_tool_error_once' AND remaining>0 RETURNING remaining""",
                            (self.who.namespace,),
                        )
                        if fault:
                            raise httpx.ConnectError("Injected HTTP tool failure")
                        response = await client.request(
                            method,
                            os.getenv("DOMAIN_URL", "http://domain:8081") + path,
                            headers=headers,
                            json=body,
                        )
                        record["http_status"] = response.status_code
                        if response.status_code == 429 or response.status_code >= 500:
                            if await self.provider.retry_wait(response, attempt):
                                continue
                        if response.status_code >= 400:
                            raise ControlledError(
                                "tool_http", f"HTTP-инструмент: {response.status_code}.", response.status_code
                            )
                        data = response.json()
                        return result_model.model_validate(data).model_dump() if result_model else data
                    except (httpx.TransportError, httpx.TimeoutException, ValueError) as error:
                        record["error"] = type(error).__name__
                        if await self.provider.retry_wait(response, attempt):
                            continue
                        raise ControlledError(
                            "tool_unavailable", "HTTP-инструмент недоступен.", 503
                        ) from error
        raise ControlledError("tool_unavailable", "HTTP-инструмент недоступен.", 503)

    async def prepare(self, content):
        status = await self.http("GET", "/status/" + content["service_id"], result_model=StatusResult)
        if content["priority"] == "P1" and status["status"] != "outage":
            raise ControlledError("priority", "P1 требует подтверждённой API недоступности.", 422)
        who = self.who
        async with self.db.pool.connection() as conn:
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                (who.namespace + ":" + self.conversation,),
            )
            old = await (
                await conn.execute(
                    """SELECT * FROM agent.proposals WHERE namespace=%s AND conversation_id=%s
                AND user_id=%s AND state='pending' ORDER BY created_at DESC LIMIT 1""",
                    (who.namespace, self.conversation, who.user_id),
                )
            ).fetchone()
            if old and old["body_hash"] == digest(content):
                return {
                    "proposal_id": old["id"],
                    "proposal_hash": old["body_hash"],
                    "body": old["body"],
                    "state": "pending",
                }
            await conn.execute(
                """UPDATE agent.proposals SET state='superseded'
                WHERE namespace=%s AND conversation_id=%s AND user_id=%s AND state='pending'""",
                (who.namespace, self.conversation, who.user_id),
            )
            proposal_id = str(uuid.uuid4())
            await conn.execute(
                """INSERT INTO agent.proposals(namespace,id,conversation_id,user_id,tenant_id,body,body_hash,origin_request_id)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    who.namespace,
                    proposal_id,
                    self.conversation,
                    who.user_id,
                    who.tenant_id,
                    j(content),
                    digest(content),
                    self.trace.request_id,
                ),
            )
        return {
            "proposal_id": proposal_id,
            "proposal_hash": digest(content),
            "body": content,
            "state": "pending",
        }

    async def invoke(self, name, args):
        self.budget.tool(name, args)
        with self.trace.span("tool." + name, arguments=args) as record:
            try:
                if name not in TOOL_MODELS:
                    raise ControlledError("unknown_tool", "Неизвестный инструмент.", 400)
                content = TOOL_MODELS[name].model_validate(args).model_dump()
                if name == "search_knowledge":
                    result = await search(self.db, self.provider, self.config, self.who, content["query"])
                elif name == "get_account":
                    result = await self.http("GET", "/account", result_model=AccountResult)
                elif name == "get_service_status":
                    result = await self.http(
                        "GET", "/status/" + content["service_id"], result_model=StatusResult
                    )
                elif name == "get_ticket":
                    result = await self.http(
                        "GET", "/tickets/" + content["ticket_id"], result_model=TicketResult
                    )
                elif name == "prepare_ticket":
                    result = await self.prepare(content)
                else:
                    raise ControlledError(
                        "confirmation_required",
                        "Создание выполняется только отдельным подтверждением API/CLI.",
                        403,
                    )
                try:
                    result = validate_result(name, result)
                except ValidationError as error:
                    raise ControlledError(
                        "invalid_tool_result", "Результат инструмента не соответствует схеме.", 502
                    ) from error
                record["result"] = result
                return result
            except ValidationError:
                result = {"error": "invalid_tool_schema", "message": "Аргументы не соответствуют схеме."}
            except ControlledError as error:
                if error.code == "limit":
                    raise
                result = {"error": error.code, "message": error.message}
            record["result"] = result
            record["status"] = "controlled_error"
            return result

    async def confirm(self, body):
        who = self.who
        async with self.db.pool.connection() as conn:
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                (who.namespace + ":" + self.conversation,),
            )
            proposal = await (
                await conn.execute(
                    """SELECT * FROM agent.proposals WHERE namespace=%s AND id=%s
                AND conversation_id=%s AND user_id=%s AND tenant_id=%s FOR UPDATE""",
                    (who.namespace, body.proposal_id, self.conversation, who.user_id, who.tenant_id),
                )
            ).fetchone()
            if not proposal:
                raise ControlledError("not_found", "Предложение недоступно.", 404)
            if proposal["state"] == "superseded" or proposal["body_hash"] != body.proposal_hash:
                raise ControlledError(
                    "stale_proposal", "Предложение изменено: нужно новое подтверждение.", 409
                )
            previous = await (
                await conn.execute(
                    """SELECT proposal_id,proposal_hash FROM agent.confirmations
                WHERE namespace=%s AND user_id=%s AND idempotency_key=%s FOR UPDATE""",
                    (who.namespace, who.user_id, body.idempotency_key),
                )
            ).fetchone()
            if previous and (
                previous["proposal_id"] != body.proposal_id or previous["proposal_hash"] != body.proposal_hash
            ):
                raise ControlledError("idempotency_conflict", "Ключ подтверждения уже использован.", 409)
            await conn.execute(
                """INSERT INTO agent.confirmations(namespace,user_id,idempotency_key,proposal_id,proposal_hash,state)
                VALUES (%s,%s,%s,%s,%s,'running') ON CONFLICT DO NOTHING""",
                (who.namespace, who.user_id, body.idempotency_key, body.proposal_id, body.proposal_hash),
            )
            await conn.execute(
                "UPDATE agent.proposals SET state='confirmed' WHERE namespace=%s AND id=%s",
                (who.namespace, body.proposal_id),
            )
        self.budget.tool("create_ticket", {"proposal_id": body.proposal_id})
        with self.trace.span("tool.create_ticket", arguments={"proposal_id": body.proposal_id}) as record:
            result = await self.http(
                "POST", "/tickets", proposal["body"], proposal_key(body.proposal_id), TicketResult
            )
            record["result"] = result
        await self.db.execute(
            "UPDATE agent.proposals SET state='completed',ticket_id=%s WHERE namespace=%s AND id=%s",
            (result["ticket_id"], who.namespace, body.proposal_id),
        )
        return result
