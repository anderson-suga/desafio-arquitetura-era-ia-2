"""Base de conhecimento de cada empresa: documentos publicados pelo RH, chunking e indexação.

A escrita e atômica: documento, chunks derivados, versão da base e caches da
empresa mudam na mesma transação. O lock consultivo serializa escritas da mesma
empresa sem tocar no caminho de leitura do `/ask`.
"""

import hashlib
import logging
from pathlib import Path

import psycopg

from . import cache, config, db, guard, llm

log = logging.getLogger("assistant.knowledge")


def content_hash(title: str, content: str) -> str:
    return hashlib.sha256(f"{title}\n{content}".encode()).hexdigest()


def parse_markdown(text: str, fallback_title: str) -> tuple[str, str]:
    """Separa o front matter (só o campo title é lido) do corpo do documento."""
    title = fallback_title
    body = text
    if text.startswith("---\n"):
        header, _, body = text[4:].partition("\n---\n")
        for line in header.splitlines():
            key, _, value = line.partition(":")
            if key.strip() == "title" and value.strip():
                title = value.strip()
    return title, body.strip()


def chunk(title: str, content: str) -> list[str]:
    sections: list[tuple[str, list[str]]] = [("", [])]
    for line in content.splitlines():
        if line.startswith("## "):
            sections.append((line[3:].strip(), []))
        elif not line.startswith("# "):
            sections[-1][1].append(line)

    chunks = []
    for section, lines in sections:
        body = "\n".join(lines).strip()
        if not body:
            continue
        header = f"# {title} | {section}" if section else f"# {title}"
        current = ""
        for paragraph in body.split("\n\n"):
            if current and len(current) + len(paragraph) > config.CHUNK_MAX_CHARS:
                chunks.append(f"{header}\n{current.strip()}")
                current = ""
            current += paragraph + "\n\n"
        if current.strip():
            chunks.append(f"{header}\n{current.strip()}")
    return chunks


def _lock_tenant(conn: psycopg.Connection, tenant_id: str) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (tenant_id,))


def _bump_knowledge_version(conn: psycopg.Connection, tenant_id: str) -> None:
    conn.execute(
        "INSERT INTO knowledge_version (tenant_id, version) VALUES (%s, 2) "
        "ON CONFLICT (tenant_id) DO UPDATE SET version = knowledge_version.version + 1, updated_at = NOW()",
        (tenant_id,),
    )


def upsert_document(conn: psycopg.Connection, tenant_id: str, doc_id: str, title: str, content: str) -> None:
    conn.execute(
        "INSERT INTO documents (tenant_id, doc_id, title, content, content_hash) VALUES (%s, %s, %s, %s, %s) "
        "ON CONFLICT (tenant_id, doc_id) DO UPDATE SET title = EXCLUDED.title, content = EXCLUDED.content, "
        "content_hash = EXCLUDED.content_hash, updated_at = NOW()",
        (tenant_id, doc_id, title, content, content_hash(title, content)),
    )


def _remove_orphans(conn: psycopg.Connection, tenant_id: str, doc_ids: list[str]) -> int:
    """Chunks de documentos que nao existem mais na empresa."""
    if doc_ids:
        deleted = conn.execute(
            "DELETE FROM chunks WHERE tenant_id = %s AND NOT (doc_id = ANY(%s))",
            (tenant_id, doc_ids),
        ).rowcount
    else:
        deleted = conn.execute("DELETE FROM chunks WHERE tenant_id = %s", (tenant_id,)).rowcount
    return deleted


def _chunking_hash(title: str, content: str) -> str:
    """Hash do que de fato vira chunk: inclui a versao da politica de conteudo.

    Assim um endurecimento da politica força a reindexacao dos documentos ja
    publicados, e o conteudo retido hoje nao sobrevive a uma regra nova.
    """
    return content_hash(title, content) + f"+p{guard.POLICY_VERSION}"


def _sync_chunks(conn: psycopg.Connection, tenant_id: str) -> tuple[dict, bool]:
    """Reconcilia chunks com os documentos atuais, dentro da transação de escrita."""
    documents = conn.execute(
        "SELECT doc_id, title, content, content_hash FROM documents WHERE tenant_id = %s",
        (tenant_id,),
    ).fetchall()
    indexed = {r[0]: r[1] for r in conn.execute(
        "SELECT DISTINCT doc_id, doc_hash FROM chunks WHERE tenant_id = %s", (tenant_id,)).fetchall()}

    doc_ids = [row[0] for row in documents]
    orphans = _remove_orphans(conn, tenant_id, doc_ids)

    summary = {"indexed": [], "unchanged": [], "orphans_removed": orphans}
    changed = False
    if orphans:
        changed = True

    for doc_id, title, content, _doc_hash in documents:
        doc_hash = _chunking_hash(title, content)
        if indexed.get(doc_id) == doc_hash:
            summary["unchanged"].append(doc_id)
            continue
        # barreira 1: so conteudo admissivel vira chunk (corpo e titulo)
        safe_title, safe_content, retained = guard.filter_document(doc_id, title, content)
        if retained:
            summary.setdefault("retained", []).append(doc_id)
        pieces = chunk(safe_title, safe_content)
        vectors = llm.embed(pieces) if pieces else []
        conn.execute("DELETE FROM chunks WHERE tenant_id = %s AND doc_id = %s", (tenant_id, doc_id))
        for ordinal, (text, vector) in enumerate(zip(pieces, vectors)):
            conn.execute(
                "INSERT INTO chunks (tenant_id, doc_id, doc_hash, ordinal, title, content, embedding) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s::vector)",
                (tenant_id, doc_id, doc_hash, ordinal, safe_title, text, db.vector_literal(vector)),
            )
        summary["indexed"].append(doc_id)
        changed = True

    return summary, changed


def reindex(tenant_id: str) -> dict:
    """Indexa os documentos novos ou alterados e remove derivados órfãos."""
    with db.connect() as conn:
        with conn.transaction():
            _lock_tenant(conn, tenant_id)
            summary, changed = _sync_chunks(conn, tenant_id)
            if changed:
                _bump_knowledge_version(conn, tenant_id)
                cache.invalidate_tenant(conn, tenant_id)
    log.info("reindex tenant=%s indexed=%s unchanged=%s orphans=%s",
             tenant_id, summary["indexed"], summary["unchanged"], summary["orphans_removed"])
    return summary


def publish(tenant_id: str, doc_id: str, title: str, content: str) -> dict:
    """Publica ou atualiza um documento e reindexa a empresa numa única transação."""
    with db.connect() as conn:
        with conn.transaction():
            _lock_tenant(conn, tenant_id)
            upsert_document(conn, tenant_id, doc_id, title, content)
            summary, changed = _sync_chunks(conn, tenant_id)
            if changed:
                _bump_knowledge_version(conn, tenant_id)
                cache.invalidate_tenant(conn, tenant_id)
    log.info("publish tenant=%s doc=%s indexed=%s", tenant_id, doc_id, summary["indexed"])
    return summary


def delete_document(tenant_id: str, doc_id: str) -> dict | None:
    """Remove o documento e todos os derivados dele, invalidando os caches da empresa."""
    with db.connect() as conn:
        with conn.transaction():
            _lock_tenant(conn, tenant_id)
            deleted = conn.execute("DELETE FROM documents WHERE tenant_id = %s AND doc_id = %s",
                                   (tenant_id, doc_id)).rowcount
            if not deleted:
                return None
            summary, _ = _sync_chunks(conn, tenant_id)
            _bump_knowledge_version(conn, tenant_id)
            cache.invalidate_tenant(conn, tenant_id)
    log.info("delete tenant=%s doc=%s", tenant_id, doc_id)
    return summary


def list_documents(tenant_id: str) -> list[dict]:
    with db.connect() as conn:
        rows = conn.execute("SELECT doc_id, title, updated_at FROM documents WHERE tenant_id = %s ORDER BY doc_id",
                            (tenant_id,)).fetchall()
    return [{"doc_id": r[0], "title": r[1], "updated_at": r[2].isoformat()} for r in rows]


def seed() -> None:
    """Carrega a base inicial de cada empresa quando o banco está vazio."""
    with db.connect() as conn:
        if conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] > 0:
            return
    base = Path(config.KNOWLEDGE_BASE_DIR)
    for tenant_dir in sorted(p for p in base.iterdir() if p.is_dir()):
        with db.connect() as conn:
            conn.execute(
                "INSERT INTO knowledge_version (tenant_id, version) VALUES (%s, 1) "
                "ON CONFLICT (tenant_id) DO NOTHING",
                (tenant_dir.name,),
            )
        for path in sorted(tenant_dir.glob("*.md")):
            title, body = parse_markdown(path.read_text(encoding="utf-8"), path.stem)
            publish(tenant_dir.name, path.stem, title, body)
