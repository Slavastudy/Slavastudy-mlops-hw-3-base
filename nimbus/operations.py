import asyncio
import anyio
from .core import ControlledError
from .db import j
from .telemetry import Trace


async def audited(db, config, request, who, name, operation):
    state = "failed"
    with Trace(request.state.request_id, config) as trace:
        try:
            async with asyncio.timeout(max(0.001, config["limits"]["deadline_seconds"] - 3)):
                with trace.span("memory." + name):
                    result = await operation
            state = "completed"
            trace.event("memory.result", result=result)
            return result
        except TimeoutError as error:
            raise ControlledError("deadline", "Превышено время операции памяти.", 504) from error
        finally:
            with anyio.move_on_after(3, shield=True):
                await db.execute(
                    """INSERT INTO agent.events(namespace,id,user_id,operation,state,metrics)
                    VALUES (%s,%s,%s,%s,%s,%s)""",
                    (
                        who.namespace,
                        request.state.request_id,
                        who.user_id,
                        "memory." + name,
                        state,
                        j(trace.metrics(state)),
                    ),
                )
