import time

import psycopg

from . import config

SCHEMA = f"""
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS documents (
    tenant_id    TEXT NOT NULL,
    doc_id       TEXT NOT NULL,
    title        TEXT NOT NULL,
    content      TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, doc_id)
);

CREATE TABLE IF NOT EXISTS chunks (
    id        BIGSERIAL PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    doc_id    TEXT NOT NULL,
    doc_hash  TEXT NOT NULL,
    ordinal   INT NOT NULL,
    title     TEXT NOT NULL,
    content   TEXT NOT NULL,
    embedding VECTOR({config.EMBEDDING_DIMENSIONS}) NOT NULL
);

CREATE TABLE IF NOT EXISTS answer_cache (
    cache_key  TEXT PRIMARY KEY,
    tenant_id  TEXT NOT NULL,
    scope      TEXT NOT NULL,
    question   TEXT NOT NULL,
    response   JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS semantic_cache (
    id         BIGSERIAL PRIMARY KEY,
    tenant_id  TEXT NOT NULL,
    scope      TEXT NOT NULL,
    question   TEXT NOT NULL,
    embedding  VECTOR({config.EMBEDDING_DIMENSIONS}) NOT NULL,
    response   JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS knowledge_version (
    tenant_id  TEXT PRIMARY KEY,
    version    BIGINT NOT NULL DEFAULT 1,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_answer_cache_tenant ON answer_cache (tenant_id);
CREATE INDEX IF NOT EXISTS idx_semantic_cache_scope ON semantic_cache (scope);
CREATE INDEX IF NOT EXISTS idx_chunks_tenant_doc ON chunks (tenant_id, doc_id);
"""


def connect() -> psycopg.Connection:
    return psycopg.connect(config.DATABASE_URL, autocommit=True)


def init(retries: int = 30) -> None:
    for attempt in range(retries):
        try:
            with connect() as conn:
                conn.execute(SCHEMA)
            return
        except psycopg.OperationalError:
            if attempt == retries - 1:
                raise
            time.sleep(1)


def get_knowledge_version(tenant_id: str, conn: psycopg.Connection | None = None) -> int:
    """Versao monotona da base da empresa. Sem linha, vale 1."""
    if conn is not None:
        row = conn.execute("SELECT version FROM knowledge_version WHERE tenant_id = %s",
                           (tenant_id,)).fetchone()
    else:
        with connect() as read_conn:
            row = read_conn.execute("SELECT version FROM knowledge_version WHERE tenant_id = %s",
                                    (tenant_id,)).fetchone()
    return int(row[0]) if row else 1


def vector_literal(values: list[float]) -> str:
    return "[" + ",".join(f"{v:.6f}" for v in values) + "]"
