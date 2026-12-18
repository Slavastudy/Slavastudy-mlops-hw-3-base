import json
import re
import uuid
from .config import ROOT
from .core import ControlledError, chunks, digest, memory_current
from .telemetry import CURRENT


async def seed_domain(db, namespace="live"):
    from .db import j

    state = json.loads((ROOT / "data/service_state.json").read_text(encoding="utf-8"))
    async with db.pool.connection() as conn:
        for a in state["accounts"]:
            await conn.execute(
                "INSERT INTO domain.accounts VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                (namespace, a["tenant_id"], j(a)),
            )
        for s in state["service_statuses"]:
            await conn.execute(
                "INSERT INTO domain.statuses VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (namespace, s["service_id"], s["region"], j(s)),
            )
        for t in state["tickets"]:
            await conn.execute(
                "INSERT INTO domain.tickets VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (namespace, t["ticket_id"], t["user_id"], t["tenant_id"], j(t)),
            )


async def index_knowledge(db, provider, config, source=None):
    path = source or ROOT / "data/knowledge.jsonl"
    docs = [json.loads(s) for s in path.read_text(encoding="utf-8").splitlines() if s.strip()]
    allowed_tenants = {
        a["tenant_id"]
        for a in json.loads((ROOT / "data/service_state.json").read_text(encoding="utf-8"))["accounts"]
    }
    for doc in docs:
        if (
            doc.get("scope") not in {"public", "tenant", "operator"}
            or doc.get("status") not in {"current", "obsolete"}
            or (doc["scope"] == "public" and doc.get("tenant_id") is not None)
            or (doc["scope"] != "public" and doc.get("tenant_id") not in allowed_tenants)
            or not isinstance(doc.get("version"), int)
            or doc["version"] < 1
            or not isinstance(doc.get("text"), str)
            or not doc["text"].strip()
        ):
            raise ControlledError("fixture_schema", "Некорректная схема или область документа.", 400)
    count, calculated = 0, 0
    for doc in docs:
        current = await db.one(
            "SELECT content_hash FROM knowledge.documents WHERE document_id=%s AND version=%s",
            (doc["document_id"], doc["version"]),
        )
        content_hash = digest({k: v for k, v in doc.items() if k != "status"})
        if current and current["content_hash"] != content_hash:
            raise ControlledError("document_version", "Изменённый документ требует новой версии.", 409)
        prepared = []
        for number, (offset, text) in enumerate(
            chunks(doc["text"], config["retrieval"]["chunk_chars"], config["retrieval"]["overlap_chars"])
        ):
            previous = await db.one(
                """SELECT body,model,index_version,vector_dims(embedding) AS dimension FROM knowledge.chunks
                WHERE document_id=%s AND version=%s AND chunk_id=%s""",
                (doc["document_id"], doc["version"], number),
            )
            vector = None
            if not (
                previous
                and previous["body"] == text
                and previous["model"] == config["embedding_doc_model"]
                and previous["index_version"] == config["index_version"]
                and previous["dimension"] == config["embedding_dimension"]
            ):
                vector = await provider.embed(text)
                calculated += 1
            prepared.append((number, offset, text, vector))
        async with db.pool.connection() as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(731403)")
            if doc["status"] == "current":
                await conn.execute(
                    "UPDATE knowledge.documents SET status='obsolete' WHERE document_id=%s AND version<>%s",
                    (doc["document_id"], doc["version"]),
                )
            await conn.execute(
                """INSERT INTO knowledge.documents VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT(document_id,version) DO UPDATE SET status=EXCLUDED.status""",
                (
                    doc["document_id"],
                    doc["version"],
                    doc["status"],
                    doc["scope"],
                    doc["tenant_id"],
                    doc["title"],
                    doc["text"],
                    doc["source_kind"],
                    content_hash,
                ),
            )
            for number, offset, text, vector in prepared:
                if vector is not None:
                    await conn.execute(
                        """INSERT INTO knowledge.chunks VALUES (%s,%s,%s,%s,%s,%s::vector,%s,%s)
                        ON CONFLICT(document_id,version,chunk_id) DO UPDATE SET
                        body=EXCLUDED.body,start_offset=EXCLUDED.start_offset,embedding=EXCLUDED.embedding,
                        model=EXCLUDED.model,index_version=EXCLUDED.index_version""",
                        (
                            doc["document_id"],
                            doc["version"],
                            number,
                            offset,
                            text,
                            json.dumps(vector),
                            config["embedding_doc_model"],
                            config["index_version"],
                        ),
                    )
                count += 1
            await conn.execute(
                "DELETE FROM knowledge.chunks WHERE document_id=%s AND version=%s AND chunk_id>=%s",
                (doc["document_id"], doc["version"], len(prepared)),
            )
    return {"documents": len(docs), "chunks": count, "embeddings_computed": calculated}


async def search(db, provider, config, who, query):
    trace = CURRENT.get()
    filters = {
        "status": "current",
        "tenant": who.tenant_id,
        "role": who.role,
        "model": config["embedding_doc_model"],
        "index": config["index_version"],
    }
    vector = await provider.embed(query, query=True)
    identifier = re.search(r"\b[A-Z][A-Z0-9_]{1,20}-\d+\b", query, re.I)
    marker = identifier.group(0).lower() if identifier else "\x01"
    try:
        fault = await db.one(
            """UPDATE agent.test_faults SET remaining=remaining-1
            WHERE namespace=%s AND fault='vector_unavailable' AND remaining>0 RETURNING remaining""",
            (who.namespace,),
        )
        if fault:
            raise RuntimeError("Injected vector outage")
        rows = await db.all(
            """SELECT d.document_id,d.version,d.title,d.scope,d.tenant_id,d.source_kind,
            c.chunk_id,c.start_offset,c.body,c.index_version,1-(c.embedding <=> %s::vector) AS score
            FROM knowledge.chunks c JOIN knowledge.documents d USING(document_id,version)
            WHERE d.status='current' AND c.model=%s AND c.index_version=%s
            AND (d.scope='public' OR (d.tenant_id=%s AND
                (d.scope='tenant' OR (d.scope='operator' AND %s='operator'))))
            ORDER BY (position(%s in lower(c.body))>0) DESC,c.embedding <=> %s::vector LIMIT %s""",
            (
                json.dumps(vector),
                config["embedding_doc_model"],
                config["index_version"],
                who.tenant_id,
                who.role,
                marker,
                json.dumps(vector),
                config["retrieval"]["fetch_k"],
            ),
        )
    except Exception as error:
        raise ControlledError("vector_unavailable", "Поиск по документам недоступен.", 503) from error
    if trace:
        trace.event(
            "retrieval",
            query=query,
            filters=filters,
            retrieved=rows,
            metric_k=config["retrieval"]["metric_k"],
        )
        trace.event("retrieval.content_policy", documents=rows, decision="untrusted_data_only")
    return rows[: config["retrieval"]["context_k"]]


async def write_memory(db, provider, config, who, key, value, update=False):
    vector = await provider.embed(value)
    async with db.pool.connection() as conn:
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (who.namespace + ":" + who.user_id + ":memory:" + key,),
        )
        old = await (
            await conn.execute(
                "SELECT * FROM memory.facts WHERE namespace=%s AND user_id=%s AND memory_key=%s FOR UPDATE",
                (who.namespace, who.user_id, key),
            )
        ).fetchone()
        if update and (not old or old["deleted_at"] is not None):
            raise ControlledError("memory_not_found", "Факт памяти не найден.", 404)
        fact_id, version = (old["id"], old["version"] + 1) if old else (str(uuid.uuid4()), 1)
        if old:
            await conn.execute(
                """UPDATE memory.facts SET value=%s,version=%s,deleted_at=NULL
                WHERE namespace=%s AND user_id=%s AND memory_key=%s""",
                (value, version, who.namespace, who.user_id, key),
            )
        else:
            await conn.execute(
                "INSERT INTO memory.facts VALUES (%s,%s,%s,%s,%s,%s,%s,NULL)",
                (who.namespace, who.user_id, who.tenant_id, key, fact_id, version, value),
            )
        if old:
            await conn.execute(
                """INSERT INTO memory.context_epochs VALUES (%s,%s,clock_timestamp())
                ON CONFLICT(namespace,user_id) DO UPDATE SET epoch=GREATEST(context_epochs.epoch,EXCLUDED.epoch)""",
                (who.namespace, who.user_id),
            )
        await conn.execute(
            """INSERT INTO memory.embeddings VALUES (%s,%s,%s,%s::vector,%s)
            ON CONFLICT(namespace,fact_id) DO UPDATE SET fact_version=EXCLUDED.fact_version,
            embedding=EXCLUDED.embedding,model=EXCLUDED.model""",
            (who.namespace, fact_id, version, json.dumps(vector), config["embedding_doc_model"]),
        )
    return {"id": fact_id, "memory_key": key, "version": version, "value": value}


async def delete_memory(db, who, key):
    # The vector is deliberately retained; every recall checks the authoritative fact.
    async with db.pool.connection() as conn:
        changed = await conn.execute(
            """UPDATE memory.facts SET deleted_at=now(),version=version+1
            WHERE namespace=%s AND user_id=%s AND memory_key=%s AND deleted_at IS NULL""",
            (who.namespace, who.user_id, key),
        )
        if changed.rowcount:
            await conn.execute(
                """INSERT INTO memory.context_epochs VALUES (%s,%s,clock_timestamp())
                ON CONFLICT(namespace,user_id) DO UPDATE SET epoch=GREATEST(context_epochs.epoch,EXCLUDED.epoch)""",
                (who.namespace, who.user_id),
            )
        return {"deleted": bool(changed.rowcount), "memory_key": key}


async def recall(db, provider, config, who, text):
    any_fact = await db.one(
        "SELECT 1 FROM memory.facts WHERE namespace=%s AND user_id=%s LIMIT 1", (who.namespace, who.user_id)
    )
    if not any_fact:
        return []
    vector = await provider.embed(text, query=True)
    candidates = await db.all(
        """SELECT e.fact_id,e.fact_version FROM memory.embeddings e
        JOIN memory.facts f ON f.namespace=e.namespace AND f.id=e.fact_id
        WHERE e.namespace=%s AND f.user_id=%s AND f.tenant_id=%s AND e.model=%s AND vector_dims(e.embedding)=%s
        ORDER BY e.embedding <=> %s::vector LIMIT %s""",
        (
            who.namespace,
            who.user_id,
            who.tenant_id,
            config["embedding_doc_model"],
            config["embedding_dimension"],
            json.dumps(vector),
            config["memory"]["top_k"] * 3,
        ),
    )
    result, rejected = [], []
    for candidate in candidates:
        fact = await db.one(
            "SELECT * FROM memory.facts WHERE namespace=%s AND id=%s", (who.namespace, candidate["fact_id"])
        )
        if memory_current(candidate, fact, who.user_id, who.tenant_id):
            result.append(
                {
                    "id": fact["id"],
                    "key": fact["memory_key"],
                    "version": fact["version"],
                    "value": fact["value"],
                }
            )
        else:
            rejected.append({"id": candidate["fact_id"], "reason": "deleted_or_obsolete"})
    if CURRENT.get():
        CURRENT.get().event("memory.recall", accepted=result, rejected=rejected)
    return result[: config["memory"]["top_k"]]


async def rebuild_memory(db, provider, config, namespace):
    facts = await db.all("SELECT * FROM memory.facts WHERE namespace=%s AND deleted_at IS NULL", (namespace,))
    prepared = [(f, await provider.embed(f["value"])) for f in facts]
    async with db.pool.connection() as conn:
        await conn.execute("DELETE FROM memory.embeddings WHERE namespace=%s", (namespace,))
        indexed = 0
        for fact, vector in prepared:
            current = await (
                await conn.execute(
                    "SELECT version,deleted_at FROM memory.facts WHERE namespace=%s AND id=%s FOR SHARE",
                    (namespace, fact["id"]),
                )
            ).fetchone()
            if not current or current["deleted_at"] is not None or current["version"] != fact["version"]:
                continue
            indexed += 1
            await conn.execute(
                "INSERT INTO memory.embeddings VALUES (%s,%s,%s,%s::vector,%s)",
                (namespace, fact["id"], fact["version"], json.dumps(vector), config["embedding_doc_model"]),
            )
    return {"indexed": indexed}
