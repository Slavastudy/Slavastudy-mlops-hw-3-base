import asyncio
import uuid
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from .auth import identity, require_test
from .core import ControlledError, digest
from .db import Database, j
from .models import AccountResult, StatusResult, TicketBody, TicketResult
from .telemetry import setup

db = Database()


@asynccontextmanager
async def lifespan(app):
    setup("nimbus-domain")
    await db.open()
    yield
    await db.close()


app = FastAPI(title="NimbusDesk domain API", lifespan=lifespan)


@app.exception_handler(ControlledError)
async def controlled(request, error):
    return JSONResponse({"error": error.code, "message": error.message}, status_code=error.status)


@app.middleware("http")
async def linked_trace(request, call_next):
    from opentelemetry import trace
    from opentelemetry.propagate import extract

    with trace.get_tracer("nimbus-domain").start_as_current_span(
        "domain.request", context=extract(dict(request.headers))
    ) as span:
        span.set_attribute("http.method", request.method)
        span.set_attribute("http.route", request.url.path)
        return await call_next(request)


@app.get("/health")
async def health():
    await db.one("SELECT 1 AS ok")
    return {"status": "ok"}


async def account_for(who):
    row = await db.one(
        "SELECT body FROM domain.accounts WHERE namespace=%s AND tenant_id=%s", (who.namespace, who.tenant_id)
    )
    if not row:
        raise ControlledError("not_seeded", "Account data not seeded", 503)
    return AccountResult.model_validate(row["body"]).model_dump()


@app.get("/account", response_model=AccountResult)
async def account(request: Request):
    return await account_for(identity(request))


@app.get("/status/{service_id}", response_model=StatusResult)
async def status(service_id: str, request: Request):
    who = identity(request)
    account = await account_for(who)
    row = await db.one(
        "SELECT body FROM domain.statuses WHERE namespace=%s AND service_id=%s AND region=%s",
        (who.namespace, service_id, account["region"]),
    )
    if not row:
        raise ControlledError("service_not_found", "Unknown service", 404)
    return row["body"]


@app.get("/tickets/{ticket_id}", response_model=TicketResult)
async def ticket(ticket_id: str, request: Request):
    who = identity(request)
    row = await db.one(
        """SELECT body FROM domain.tickets WHERE namespace=%s AND id=%s AND tenant_id=%s
        AND (user_id=%s OR %s='operator')""",
        (who.namespace, ticket_id, who.tenant_id, who.user_id, who.role),
    )
    if not row:
        raise ControlledError("not_found", "Обращение недоступно.", 404)
    return row["body"]


@app.post("/tickets", response_model=None)
async def create_ticket(body: TicketBody, request: Request):
    who = identity(request)
    operation = request.headers.get("idempotency-key", "")
    if not operation.startswith("proposal:") or len(operation) > 160:
        raise ControlledError("idempotency_key", "Idempotency-Key required", 400)
    content = body.model_dump()
    existing = await db.one(
        "SELECT body_hash,response FROM domain.operations WHERE namespace=%s AND user_id=%s AND operation_key=%s",
        (who.namespace, who.user_id, operation),
    )
    if existing:
        if existing["body_hash"] != digest(content):
            raise ControlledError("idempotency_conflict", "Ключ использован с другим содержимым.", 409)
        return existing["response"]
    proposal = await db.one(
        """SELECT body_hash FROM agent.proposals WHERE namespace=%s AND id=%s
        AND user_id=%s AND tenant_id=%s AND state IN ('confirmed','completed')""",
        (who.namespace, operation.removeprefix("proposal:"), who.user_id, who.tenant_id),
    )
    if not proposal or proposal["body_hash"] != digest(content):
        raise ControlledError("confirmation_required", "Нужно подтверждение конкретного предложения.", 403)
    account = await account_for(who)
    status_row = await db.one(
        "SELECT body FROM domain.statuses WHERE namespace=%s AND service_id=%s AND region=%s",
        (who.namespace, body.service_id, account["region"]),
    )
    if not status_row:
        raise ControlledError("service_not_found", "Unknown service", 404)
    if body.priority == "P1" and status_row["body"]["status"] != "outage":
        raise ControlledError("priority", "P1 requires an API-confirmed outage", 422)
    lost_response = False
    async with db.pool.connection() as conn:
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (who.namespace + ":" + who.user_id + ":" + operation,),
        )
        previous = await (
            await conn.execute(
                """SELECT body_hash,response FROM domain.operations
            WHERE namespace=%s AND user_id=%s AND operation_key=%s""",
                (who.namespace, who.user_id, operation),
            )
        ).fetchone()
        if previous:
            if previous["body_hash"] != digest(content):
                raise ControlledError("idempotency_conflict", "Ключ использован с другим содержимым.", 409)
            return previous["response"]
        result = TicketResult(
            **content,
            ticket_id="T" + uuid.uuid4().hex[:16],
            user_id=who.user_id,
            tenant_id=who.tenant_id,
            status="open",
        ).model_dump()
        await conn.execute(
            "INSERT INTO domain.tickets VALUES (%s,%s,%s,%s,%s)",
            (who.namespace, result["ticket_id"], who.user_id, who.tenant_id, j(result)),
        )
        await conn.execute(
            "INSERT INTO domain.operations VALUES (%s,%s,%s,%s,%s)",
            (who.namespace, who.user_id, operation, digest(content), j(result)),
        )
        fault = await (
            await conn.execute(
                """UPDATE agent.test_faults SET remaining=remaining-1
            WHERE namespace=%s AND fault='lost_write_response_once' AND remaining>0 RETURNING remaining""",
                (who.namespace,),
            )
        ).fetchone()
        lost_response = fault is not None
    if lost_response:

        async def broken():
            yield b"{"
            await asyncio.sleep(0)
            raise RuntimeError("Injected lost response after committed write")

        return StreamingResponse(broken(), media_type="application/json", headers={"Content-Length": "999"})
    return result


@app.post("/_test/fault")
async def fault(request: Request):
    namespace = require_test(request)
    payload = await request.json()
    if payload.get("type") not in {"lost_write_response_once", "http_tool_error_once", "vector_unavailable"}:
        raise ControlledError("fault", "Unknown domain fault", 400)
    await db.execute(
        """INSERT INTO agent.test_faults VALUES (%s,%s,1)
        ON CONFLICT(namespace,fault) DO UPDATE SET remaining=1""",
        (namespace, payload["type"]),
    )
    return {"armed": payload["type"]}
