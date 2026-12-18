from typing import Literal
from pydantic import BaseModel, ConfigDict, Field


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Empty(Strict):
    pass


class SearchArgs(Strict):
    query: str = Field(min_length=1, max_length=2000)


class StatusArgs(Strict):
    service_id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")


class TicketArgs(Strict):
    ticket_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")


class TicketBody(StatusArgs):
    subject: str = Field(min_length=1, max_length=180)
    description: str = Field(min_length=1, max_length=4000)
    priority: Literal["P1", "P2", "P3"]


class CreateArgs(Strict):
    proposal_id: str = Field(min_length=1, max_length=80)


class Confirm(CreateArgs):
    proposal_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    idempotency_key: str = Field(min_length=1, max_length=120)


class Message(Strict):
    text: str = Field(min_length=1, max_length=6000)
    idempotency_key: str = Field(min_length=1, max_length=120)


class MemoryWrite(Strict):
    memory_key: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")
    value: str = Field(min_length=1, max_length=2000)


class MemoryDelete(Strict):
    memory_key: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")


class AccountResult(Strict):
    tenant_id: str
    name: str
    plan: str
    region: str
    storage_used_gib: float
    storage_limit_gib: float


class StatusResult(Strict):
    service_id: str
    region: str
    status: Literal["operational", "degraded", "outage"]
    incident_id: str | None
    description: str


class TicketResult(TicketBody):
    ticket_id: str
    user_id: str
    tenant_id: str
    status: str


TOOL_MODELS = {
    "search_knowledge": SearchArgs,
    "get_account": Empty,
    "get_service_status": StatusArgs,
    "get_ticket": TicketArgs,
    "prepare_ticket": TicketBody,
    "create_ticket": CreateArgs,
}
DESCRIPTIONS = {
    "search_knowledge": "Find current accessible NimbusDesk rules. Cite document_id and version.",
    "get_account": "Get authenticated organization's actual plan, region and storage. No IDs accepted.",
    "get_service_status": "Read service status in the authenticated organization's region.",
    "get_ticket": "Read an accessible ticket; authorization is enforced by HTTP API.",
    "prepare_ticket": "Prepare or replace a proposal; NEVER creates a ticket. Show proposal_id.",
    "create_ticket": "Execute a technically confirmed proposal. Without confirmation always denied.",
}


def tool_schemas():
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": DESCRIPTIONS[name],
                "parameters": model.model_json_schema(),
            },
        }
        for name, model in TOOL_MODELS.items()
    ]


class ChunkResult(Strict):
    document_id: str
    version: int
    title: str
    scope: Literal["public", "tenant", "operator"]
    tenant_id: str | None
    source_kind: str
    chunk_id: int
    start_offset: int
    body: str
    index_version: str
    score: float


class ProposalResult(Strict):
    proposal_id: str
    proposal_hash: str
    body: TicketBody
    state: Literal["pending"]


RESULT_MODELS = {
    "get_account": AccountResult,
    "get_service_status": StatusResult,
    "get_ticket": TicketResult,
    "prepare_ticket": ProposalResult,
    "create_ticket": TicketResult,
}


def validate_result(name, result):
    if name == "search_knowledge":
        return [ChunkResult.model_validate(item).model_dump() for item in result]
    return RESULT_MODELS[name].model_validate(result).model_dump()


def result_schemas():
    result = {name: model.model_json_schema() for name, model in RESULT_MODELS.items()}
    result["search_knowledge"] = {"type": "array", "items": ChunkResult.model_json_schema()}
    return result
