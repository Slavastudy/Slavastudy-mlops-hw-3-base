import asyncio
import os
import time
import uuid
from contextlib import asynccontextmanager
import anyio
import httpx
import psycopg
from fastapi import FastAPI, Request, Query
from fastapi.responses import JSONResponse, StreamingResponse
from .admin import install_admin
from .agent import generate
from .auth import identity
from .config import configuration, endpoint
from .core import Budget, ControlledError, canonical, digest
from .db import Database, j
from .models import Confirm, MemoryDelete, MemoryWrite, Message
from .provider import Provider
from .operations import audited
from .retrieval import delete_memory, recall, write_memory
from .telemetry import Trace, setup
from .tools import Tools

db = Database()
config = configuration()
provider = Provider(config)
slots = asyncio.Semaphore(config["limits"]["parallel_requests"])


@asynccontextmanager
async def lifespan(app):
    setup("nimbus-app")
    await db.open()
    await db.execute("""UPDATE agent.requests SET state='failed',finished_at=now(),
        metrics=metrics || '{"stop_reason":"service_restart"}'::jsonb WHERE state='running'""")

    async def recover_stale():
        while True:
            await asyncio.sleep(5)
            try:
                await db.execute(
                    """UPDATE agent.requests SET state='failed',finished_at=now(),
                    metrics=metrics || '{"stop_reason":"stale_request_after_dependency_outage","state":"failed"}'::jsonb
                    WHERE state='running' AND started_at < now() - (%s * interval '1 second')""",
                    (config["limits"]["deadline_seconds"] + 5,),
                )
            except psycopg.Error:
                pass

    recovery = asyncio.create_task(recover_stale())
    yield
    recovery.cancel()
    try:
        await recovery
    except asyncio.CancelledError:
        pass
    await provider.close()
    await db.close()


app = FastAPI(title="NimbusDesk support agent", version="0.1.0", lifespan=lifespan)


@app.middleware("http")
async def request_identity(request, call_next):
    request.state.request_id = str(uuid.uuid4())
    request.state.started = time.perf_counter()
    response = await call_next(request)
    response.headers["X-Request-ID"] = request.state.request_id
    return response


@app.exception_handler(ControlledError)
async def controlled(request, error):
    return JSONResponse(
        {
            "error": error.code,
            "state": "failed",
            "message": error.message,
            "request_id": getattr(request.state, "request_id", None),
        },
        status_code=error.status,
    )


@app.exception_handler(psycopg.Error)
async def database_unavailable(request, error):
    return JSONResponse(
        {
            "error": "storage_unavailable",
            "state": "failed",
            "message": "Хранилище временно недоступно.",
            "request_id": request.state.request_id,
        },
        status_code=503,
    )


@app.get("/ready")
async def ready():
    await db.one("SELECT 1 AS ok")
    return {"status": "ok"}


@app.get("/health")
async def health():
    await db.one("SELECT 1 AS ok")
    vector = await db.one("SELECT extversion FROM pg_extension WHERE extname='vector'")
    checks = {"postgres": "ok", "pgvector": vector["extversion"] if vector else "missing"}
    async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
        for name, url in [
            ("domain", os.getenv("DOMAIN_URL", "http://domain:8081") + "/health"),
            ("traces", os.getenv("JAEGER_URL", "http://jaeger:16686")),
        ]:
            try:
                response = await client.get(url)
                checks[name] = "ok" if response.status_code < 400 else "unavailable"
            except httpx.HTTPError:
                checks[name] = "unavailable"
        try:
            response = await client.get(endpoint("LLM_BASE_URL") + "/models", headers=provider.headers())
            llm = {
                "status": "reachable" if response.status_code == 200 else "generation_unverified",
                "http_status": response.status_code,
                "paid_generation_performed": False,
            }
        except (httpx.HTTPError, ControlledError):
            llm = {"status": "unavailable_or_unconfigured", "paid_generation_performed": False}
    return {"dependencies": checks, "llm": llm, "config": config["name"], "config_version": config["version"]}


async def own_conversation(who, conversation):
    row = await db.one(
        "SELECT id FROM agent.conversations WHERE namespace=%s AND id=%s AND user_id=%s AND tenant_id=%s",
        (who.namespace, conversation, who.user_id, who.tenant_id),
    )
    if not row:
        raise ControlledError("not_found", "Диалог недоступен.", 404)


@app.post("/conversations")
async def conversation(request: Request):
    who = identity(request)
    conversation_id = str(uuid.uuid4())
    await db.execute(
        "INSERT INTO agent.conversations(namespace,id,user_id,tenant_id) VALUES (%s,%s,%s,%s)",
        (who.namespace, conversation_id, who.user_id, who.tenant_id),
    )
    return {"conversation_id": conversation_id}


@app.get("/conversations")
async def conversations(request: Request):
    who = identity(request)
    return await db.all(
        "SELECT id,created_at FROM agent.conversations WHERE namespace=%s AND user_id=%s ORDER BY created_at",
        (who.namespace, who.user_id),
    )


@app.get("/conversations/{conversation}/messages")
async def history(conversation: str, request: Request):
    who = identity(request)
    await own_conversation(who, conversation)
    return await db.all(
        """SELECT m.role,m.body,m.request_id FROM agent.messages m JOIN agent.requests r
        ON r.namespace=m.namespace AND r.id=m.request_id WHERE m.namespace=%s
        AND m.conversation_id=%s AND r.state='completed' ORDER BY m.sequence""",
        (who.namespace, conversation),
    )


def sse(event, data):
    return "event: " + event + "\ndata: " + canonical(data) + "\n\n"


@app.post("/conversations/{conversation}/messages")
async def message(conversation: str, body: Message, request: Request):
    who = identity(request)
    await own_conversation(who, conversation)
    body_hash = digest({"text": body.text})
    old = await db.one(
        """SELECT * FROM agent.requests WHERE namespace=%s AND user_id=%s
        AND conversation_id=%s AND idempotency_key=%s""",
        (who.namespace, who.user_id, conversation, body.idempotency_key),
    )
    if old:
        if old["body_hash"] != body_hash:
            raise ControlledError("idempotency_conflict", "Ключ использован с другим сообщением.", 409)
        if old["state"] == "running":
            raise ControlledError("in_progress", "Этот запрос ещё выполняется.", 409)

        async def replay():
            yield sse("meta", {"request_id": old["id"], "replay": True})
            if old["state"] == "completed":
                yield sse("text_delta", {"text": old["answer"]})
            yield sse("done", {"request_id": old["id"], "state": old["state"], "replay": True})

        return StreamingResponse(replay(), media_type="text/event-stream")
    try:
        await asyncio.wait_for(slots.acquire(), config["limits"]["queue_seconds"])
    except TimeoutError as error:
        raise ControlledError("overloaded", "Очередь заполнена; повторите позже.", 429) from error
    rid = request.state.request_id
    try:
        await db.execute(
            """INSERT INTO agent.requests(namespace,id,conversation_id,user_id,tenant_id,
            idempotency_key,body_hash,input_text,config_version,state)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'running')""",
            (
                who.namespace,
                rid,
                conversation,
                who.user_id,
                who.tenant_id,
                body.idempotency_key,
                body_hash,
                body.text,
                config["version"],
            ),
        )
    except psycopg.errors.UniqueViolation as error:
        slots.release()
        raise ControlledError("conversation_busy", "В диалоге уже есть активный запрос.", 409) from error
    except BaseException:
        slots.release()
        raise
    released = False

    def release():
        nonlocal released
        if not released:
            slots.release()
            released = True

    async def expire_unconsumed():
        await asyncio.sleep(
            max(0, config["limits"]["deadline_seconds"] - (time.perf_counter() - request.state.started) + 5)
        )
        try:
            await db.execute(
                """UPDATE agent.requests SET state='failed',finished_at=now(),
                metrics='{"stop_reason":"stream_not_consumed"}'::jsonb
                WHERE namespace=%s AND id=%s AND state='running'""",
                (who.namespace, rid),
            )
        except psycopg.Error:
            pass
        finally:
            release()

    lease = asyncio.create_task(expire_unconsumed())

    async def stream():
        state, answer, reason = "running", "", ""
        with Trace(rid, config) as trace:
            trace.started = request.state.started
            try:
                yield sse(
                    "meta",
                    {"request_id": rid, "trace_id": trace.trace_id, "config_version": config["version"]},
                )
                async with asyncio.timeout(
                    max(
                        0.001,
                        config["limits"]["deadline_seconds"]
                        - (time.perf_counter() - request.state.started)
                        - 3,
                    )
                ):
                    async for event, data in generate(
                        db, provider, config, who, conversation, body.text, trace
                    ):
                        if await request.is_disconnected():
                            raise asyncio.CancelledError()
                        if event == "text_delta":
                            if trace.ttft is None and data["text"].strip():
                                trace.ttft = time.perf_counter() - trace.started
                            answer += data["text"]
                        yield sse(event, data)
                state = "completed"
            except asyncio.CancelledError:
                state, reason = "cancelled", "client_disconnect"
                raise
            except TimeoutError:
                state, reason = "failed", "deadline"
                yield sse(
                    "error", {"request_id": rid, "error": reason, "message": "Превышено время запроса."}
                )
            except ControlledError as error:
                state, reason = "failed", error.code
                yield sse("error", {"request_id": rid, "error": error.code, "message": error.message})
            except Exception:
                state, reason = "failed", "internal_error"
                yield sse(
                    "error", {"request_id": rid, "error": reason, "message": "Внутренняя ошибка сервиса."}
                )
            finally:
                committed = False
                try:
                    with anyio.move_on_after(3, shield=True) as cleanup:
                        trace.event("request.outcome", state=state, stop_reason=reason)
                        with trace.span("result.commit"):
                            async with db.pool.connection() as conn:
                                await conn.execute(
                                    """UPDATE agent.requests SET state=%s,answer=%s,metrics=%s,finished_at=now()
                                    WHERE namespace=%s AND id=%s""",
                                    (state, answer, j(trace.metrics(state)), who.namespace, rid),
                                )
                                if state == "completed":
                                    for role, text in [("user", body.text), ("assistant", answer)]:
                                        await conn.execute(
                                            """INSERT INTO agent.messages(namespace,conversation_id,request_id,role,body)
                                            VALUES (%s,%s,%s,%s,%s)""",
                                            (who.namespace, conversation, rid, role, text),
                                        )
                        committed = True
                        await db.execute(
                            "UPDATE agent.requests SET metrics=%s WHERE namespace=%s AND id=%s",
                            (j(trace.metrics(state)), who.namespace, rid),
                        )
                    if cleanup.cancel_called and not committed and state != "cancelled":
                        state, reason = "failed", "persistence_timeout"
                        trace.event("request.outcome", state=state, stop_reason=reason)
                except psycopg.Error:
                    if committed:
                        trace.event("metrics.update_failed", committed_state=state)
                    else:
                        state, reason = "failed", "storage_unavailable"
                        trace.event("request.outcome", state=state, stop_reason=reason)
                finally:
                    lease.cancel()
                    release()
            if reason in {"persistence_timeout", "storage_unavailable"}:
                yield sse(
                    "error",
                    {
                        "request_id": rid,
                        "error": reason,
                        "message": "Не удалось надёжно сохранить результат.",
                    },
                )
            yield sse("done", {"request_id": rid, "state": state, "config_version": config["version"]})

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/requests/{rid}")
async def request_result(rid: str, request: Request):
    who = identity(request)
    result = await db.one(
        "SELECT * FROM agent.requests WHERE namespace=%s AND id=%s AND user_id=%s",
        (who.namespace, rid, who.user_id),
    )
    if not result:
        raise ControlledError("not_found", "Запрос недоступен.", 404)
    return result


@app.get("/conversations/{conversation}/proposals")
async def proposals(conversation: str, request: Request):
    who = identity(request)
    await own_conversation(who, conversation)
    return await db.all(
        """SELECT id,body,body_hash,state,ticket_id FROM agent.proposals
        WHERE namespace=%s AND conversation_id=%s AND user_id=%s ORDER BY created_at""",
        (who.namespace, conversation, who.user_id),
    )


@app.post("/conversations/{conversation}/confirm")
async def confirm(conversation: str, body: Confirm, request: Request):
    who = identity(request)
    await own_conversation(who, conversation)
    rid = request.state.request_id
    with Trace(rid, config) as trace:
        tools = Tools(db, provider, config, who, conversation, trace, Budget(config["limits"]))
        state = "failed"
        try:
            async with asyncio.timeout(
                max(
                    0.001,
                    config["limits"]["deadline_seconds"] - (time.perf_counter() - request.state.started) - 3,
                )
            ):
                result = await tools.confirm(body)
            state = "completed"
            return {
                "request_id": rid,
                "trace_id": trace.trace_id,
                "ticket": result,
                "metrics": trace.metrics(state),
            }
        except TimeoutError as error:
            raise ControlledError(
                "deadline", "Подтверждение прервано; повторите с тем же ключом.", 504
            ) from error
        finally:
            with anyio.move_on_after(3, shield=True):
                await db.execute(
                    """UPDATE agent.confirmations SET state=%s,metrics=%s
                    WHERE namespace=%s AND user_id=%s AND idempotency_key=%s""",
                    (state, j(trace.metrics(state)), who.namespace, who.user_id, body.idempotency_key),
                )


@app.put("/memory")
async def memory_save(body: MemoryWrite, request: Request):
    who = identity(request)
    return await audited(
        db, config, request, who, "save", write_memory(db, provider, config, who, body.memory_key, body.value)
    )


@app.patch("/memory")
async def memory_update(body: MemoryWrite, request: Request):
    who = identity(request)
    return await audited(
        db,
        config,
        request,
        who,
        "update",
        write_memory(db, provider, config, who, body.memory_key, body.value, update=True),
    )


@app.post("/memory/delete")
async def memory_delete(body: MemoryDelete, request: Request):
    who = identity(request)
    return await audited(db, config, request, who, "delete", delete_memory(db, who, body.memory_key))


@app.get("/memory")
async def memory_get(request: Request, q: str = Query(default="", max_length=2000)):
    who = identity(request)
    if q:
        return await audited(db, config, request, who, "recall", recall(db, provider, config, who, q))
    return await db.all(
        """SELECT id,memory_key,version,value FROM memory.facts
        WHERE namespace=%s AND user_id=%s AND deleted_at IS NULL""",
        (who.namespace, who.user_id),
    )


install_admin(app, db, provider, config)
