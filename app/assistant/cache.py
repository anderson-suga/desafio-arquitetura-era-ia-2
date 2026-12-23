"""Cache de respostas: exato (chave pela pergunta) e semântico (pgvector).

Toda entrada carrega um `scope` que identifica de que resposta ela deriva:
empresa, versao da base, dia e versao da politica. Resposta so e reaproveitada
dentro do mesmo escopo.
"""

import hashlib
import re

from psycopg.types.json import Jsonb

from . import config, db
from .prompt import BRT, MANUAL
from datetime import datetime

# Muda quando a politica de conteudo ou o formato do prompt de contexto mudar.
POLICY_VERSION = "1"


def normalize(question: str) -> str:
    return re.sub(r"\s+", " ", question).strip().lower()


def policy_hash() -> str:
    payload = f"{config.CHAT_MODEL}\n{MANUAL}\n{POLICY_VERSION}"
    return hashlib.sha256(payload.encode()).hexdigest()[:12]


def build_scope(tenant_id: str, knowledge_version: int | None = None) -> str:
    if knowledge_version is None:
        knowledge_version = db.get_knowledge_version(tenant_id)
    day = datetime.now(BRT).date().isoformat()
    return f"{tenant_id}|v{knowledge_version}|{day}|{policy_hash()}"


def exact_key(scope: str, question: str) -> str:
    return hashlib.sha256(f"{scope}\n{normalize(question)}".encode()).hexdigest()


def get_exact(scope: str, question: str) -> dict | None:
    with db.connect() as conn:
        row = conn.execute("SELECT response FROM answer_cache WHERE cache_key = %s",
                           (exact_key(scope, question),)).fetchone()
    return row[0] if row else None


def put_exact(tenant_id: str, scope: str, question: str, response: dict) -> None:
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO answer_cache (cache_key, tenant_id, scope, question, response) VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT (cache_key) DO UPDATE SET response = EXCLUDED.response, created_at = NOW()",
            (exact_key(scope, question), tenant_id, scope, question, Jsonb(response)),
        )


def get_semantic(scope: str, embedding: list[float]) -> tuple[dict, float] | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT response, 1 - (embedding <=> %s::vector) AS similarity FROM semantic_cache "
            "WHERE scope = %s ORDER BY embedding <=> %s::vector LIMIT 1",
            (db.vector_literal(embedding), scope, db.vector_literal(embedding)),
        ).fetchone()
    if row and row[1] >= config.SEMANTIC_CACHE_THRESHOLD:
        return row[0], float(row[1])
    return None


def put_semantic(tenant_id: str, scope: str, question: str, embedding: list[float], response: dict) -> None:
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO semantic_cache (tenant_id, scope, question, embedding, response) "
            "VALUES (%s, %s, %s, %s::vector, %s)",
            (tenant_id, scope, question, db.vector_literal(embedding), Jsonb(response)),
        )


def invalidate_tenant(conn, tenant_id: str) -> None:
    """Apaga as entradas de cache da empresa. Usado dentro da transacao de escrita da base."""
    conn.execute("DELETE FROM answer_cache WHERE tenant_id = %s", (tenant_id,))
    conn.execute("DELETE FROM semantic_cache WHERE tenant_id = %s", (tenant_id,))
