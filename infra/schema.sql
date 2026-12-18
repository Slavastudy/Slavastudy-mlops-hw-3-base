CREATE EXTENSION IF NOT EXISTS vector;
CREATE SCHEMA IF NOT EXISTS agent;
CREATE SCHEMA IF NOT EXISTS knowledge;
CREATE SCHEMA IF NOT EXISTS memory;
CREATE SCHEMA IF NOT EXISTS domain;

CREATE TABLE IF NOT EXISTS knowledge.documents (
 document_id text NOT NULL, version int NOT NULL, status text NOT NULL,
 scope text NOT NULL, tenant_id text, title text NOT NULL, body text NOT NULL,
 source_kind text NOT NULL, content_hash text NOT NULL,
 PRIMARY KEY(document_id,version)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_current_document ON knowledge.documents(document_id)
 WHERE status='current';
CREATE TABLE IF NOT EXISTS knowledge.chunks (
 document_id text NOT NULL, version int NOT NULL, chunk_id int NOT NULL,
 start_offset int NOT NULL, body text NOT NULL, embedding vector NOT NULL,
 model text NOT NULL, index_version text NOT NULL,
 PRIMARY KEY(document_id,version,chunk_id),
 FOREIGN KEY(document_id,version) REFERENCES knowledge.documents(document_id,version)
);
CREATE TABLE IF NOT EXISTS agent.conversations (
 namespace text NOT NULL, id text NOT NULL, user_id text NOT NULL, tenant_id text NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(namespace,id)
);
CREATE TABLE IF NOT EXISTS agent.requests (
 namespace text NOT NULL, id text NOT NULL, conversation_id text NOT NULL,
 user_id text NOT NULL, tenant_id text NOT NULL, idempotency_key text NOT NULL,
 body_hash text NOT NULL, input_text text NOT NULL, config_version text NOT NULL,
 state text NOT NULL, answer text NOT NULL DEFAULT '', metrics jsonb NOT NULL DEFAULT '{}',
 started_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz,
 PRIMARY KEY(namespace,id),
 UNIQUE(namespace,user_id,conversation_id,idempotency_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_running_per_conversation
 ON agent.requests(namespace,conversation_id) WHERE state='running';
CREATE TABLE IF NOT EXISTS agent.messages (
 sequence bigserial PRIMARY KEY, namespace text NOT NULL, conversation_id text NOT NULL,
 request_id text NOT NULL, role text NOT NULL, body text NOT NULL
);
CREATE TABLE IF NOT EXISTS agent.proposals (
 namespace text NOT NULL, id text NOT NULL, conversation_id text NOT NULL,
 user_id text NOT NULL, tenant_id text NOT NULL, body jsonb NOT NULL, body_hash text NOT NULL,
 state text NOT NULL DEFAULT 'pending', ticket_id text, origin_request_id text,
 created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(namespace,id)
);
CREATE TABLE IF NOT EXISTS memory.facts (
 namespace text NOT NULL, user_id text NOT NULL, tenant_id text NOT NULL,
 memory_key text NOT NULL, id text NOT NULL, version int NOT NULL, value text NOT NULL,
 deleted_at timestamptz, PRIMARY KEY(namespace,user_id,memory_key),
 UNIQUE(namespace,id)
);
CREATE TABLE IF NOT EXISTS memory.context_epochs (
 namespace text NOT NULL,user_id text NOT NULL,epoch timestamptz NOT NULL,
 PRIMARY KEY(namespace,user_id)
);
CREATE TABLE IF NOT EXISTS memory.embeddings (
 namespace text NOT NULL, fact_id text NOT NULL, fact_version int NOT NULL,
 embedding vector NOT NULL, model text NOT NULL, PRIMARY KEY(namespace,fact_id)
);
CREATE TABLE IF NOT EXISTS domain.accounts (
 namespace text NOT NULL, tenant_id text NOT NULL, body jsonb NOT NULL,
 PRIMARY KEY(namespace,tenant_id)
);
CREATE TABLE IF NOT EXISTS domain.statuses (
 namespace text NOT NULL, service_id text NOT NULL, region text NOT NULL, body jsonb NOT NULL,
 PRIMARY KEY(namespace,service_id,region)
);
CREATE TABLE IF NOT EXISTS domain.tickets (
 namespace text NOT NULL, id text NOT NULL, user_id text NOT NULL, tenant_id text NOT NULL,
 body jsonb NOT NULL, PRIMARY KEY(namespace,id)
);
CREATE TABLE IF NOT EXISTS domain.operations (
 namespace text NOT NULL, user_id text NOT NULL, operation_key text NOT NULL,
 body_hash text NOT NULL, response jsonb NOT NULL,
 PRIMARY KEY(namespace,user_id,operation_key)
);
CREATE TABLE IF NOT EXISTS agent.test_faults (
 namespace text NOT NULL, fault text NOT NULL, remaining int NOT NULL DEFAULT 1,
 PRIMARY KEY(namespace,fault)
);

CREATE TABLE IF NOT EXISTS agent.confirmations (
 namespace text NOT NULL,user_id text NOT NULL,idempotency_key text NOT NULL,
 proposal_id text NOT NULL,proposal_hash text NOT NULL,state text NOT NULL,
 metrics jsonb NOT NULL DEFAULT '{}',PRIMARY KEY(namespace,user_id,idempotency_key)
);
CREATE TABLE IF NOT EXISTS agent.events (
 namespace text NOT NULL,id text NOT NULL,user_id text NOT NULL,operation text NOT NULL,
 state text NOT NULL,metrics jsonb NOT NULL,PRIMARY KEY(namespace,id)
);
