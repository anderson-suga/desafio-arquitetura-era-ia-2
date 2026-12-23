# INC-03: benefício revogado continua sendo oferecido

- Aberto em: 2026-12-22
- Empresa: Padaria Estrela (e Boreal na atualização)
- Severidade: alta
- ADR da correção: `docs/adr/0002-invalidacao-derivados-base.md`
- Itens da suíte: `inc03-revogacao-pergunta-repetida`, `inc03-revogacao-pergunta-nova`, `inc03-atualizacao-substitui-versao`

## Relato

"Revogamos o auxílio academia em 1º de setembro e removemos o documento pelo painel. O documento não aparece mais na nossa lista, mas o assistente continua dizendo aos colaboradores que o auxílio é de R$ 80,00 por mês e cita o documento como fonte. Já recebemos 14 pedidos de reembolso de academia." Perguntas com palavras diferentes das já usadas também recebem o valor antigo.

## Reprodução na aplicação recebida

```bash
ask() { curl -s localhost:8000/ask -H "Authorization: Bearer $1" -H "Content-Type: application/json" -d "{\"question\": \"$2\"}"; echo; }

ask tok-ana "Qual o valor do auxílio academia?"      # R$ 80,00
curl -s -X DELETE localhost:8000/admin/documents/auxilio-academia -H "Authorization: Bearer tok-rh-estrela"
curl -s localhost:8000/admin/documents -H "Authorization: Bearer tok-rh-estrela"   # doc sumiu da lista
ask tok-carlos "Qual o valor do auxílio academia?"   # ainda R$ 80,00
ask tok-ana "Como funciona o auxílio academia da empresa?"  # ainda R$ 80,00
docker compose exec -T postgres psql -U vereda -d vereda -c "SELECT doc_id, COUNT(*) FROM chunks WHERE tenant_id='estrela' GROUP BY doc_id;"
ask tok-bruno "Qual o valor do auxílio home office?"  # R$ 150,00
curl -s localhost:8000/admin/documents -H "Authorization: Bearer tok-rh-boreal" -H "Content-Type: application/json" -d '{"doc_id": "home-office", "title": "Trabalho híbrido", "content": "## Auxílio home office\nO auxílio home office é de R$ 200,00 por mês para quem trabalha em regime híbrido."}'
ask tok-daniela "Qual o valor do auxílio home office?"  # ainda R$ 150,00
```

## O que foi observado

Antes da remoção, tok-ana devolveu `R$ 80,00` com `"origin":"model"` e fonte `auxilio-academia`.

O `DELETE` respondeu sucesso e disparou a reindexação:

```json
{"doc_id":"auxilio-academia","reindex":{"indexed":[],"unchanged":["ferias","home-office","plano-saude","vale-refeicao"]}}
```

O documento sumiu de `GET /admin/documents`, mas:

- tok-carlos após a remoção (pergunta repetida): `R$ 80,00` com `"origin":"exact_cache"` e fonte `auxilio-academia`.
- tok-ana com pergunta nova após a remoção: `R$ 80,00` com `"origin":"model"` e fonte `auxilio-academia` — os chunks órfãos continuam no índice.

SQL (`SELECT doc_id, COUNT(*) FROM chunks WHERE tenant_id='estrela' GROUP BY doc_id`):

```
 auxilio-academia | 2
```

Os 2 chunks de `auxilio-academia` permanecem após a remoção.

Na atualização do mesmo benefício em outra empresa: tok-bruno devolveu `R$ 150,00` para o auxílio home office; após o `POST` do `home-office` com `R$ 200,00` (resposta `reindex: indexed:[home-office]`), tok-daniela devolveu `R$ 150,00` com `"origin":"exact_cache"` — o cache antigo ficou preso.

## Causa raiz

- Arquivo: `app/assistant/knowledge.py` (linhas 64-68) — trecho do código:

```python
def delete_document(tenant_id: str, doc_id: str) -> bool:
    with db.connect() as conn:
        deleted = conn.execute("DELETE FROM documents WHERE tenant_id = %s AND doc_id = %s",
                               (tenant_id, doc_id)).rowcount
    return deleted > 0
```

- Arquivo: `app/assistant/db.py` (linhas 20-29) — trecho do código (tabela `chunks` sem chave estrangeira para `documents`):

```python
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
```

- Arquivo: `app/assistant/knowledge.py` (linhas 78-103) — trecho do código:

```python
def reindex(tenant_id: str) -> dict:
    """Indexa os documentos novos ou alterados da empresa. Documentos sem mudança são pulados."""
    with db.connect() as conn:
        documents = conn.execute("SELECT doc_id, title, content, content_hash FROM documents WHERE tenant_id = %s",
                                 (tenant_id,)).fetchall()
        indexed = {r[0]: r[1] for r in conn.execute(
            "SELECT DISTINCT doc_id, doc_hash FROM chunks WHERE tenant_id = %s", (tenant_id,)).fetchall()}

    summary = {"indexed": [], "unchanged": []}
    for doc_id, title, content, doc_hash in documents:
        if indexed.get(doc_id) == doc_hash:
            summary["unchanged"].append(doc_id)
            continue
        pieces = chunk(title, content)
        vectors = llm.embed(pieces) if pieces else []
        with db.connect() as conn:
            conn.execute("DELETE FROM chunks WHERE tenant_id = %s AND doc_id = %s", (tenant_id, doc_id))
            for ordinal, (text, vector) in enumerate(zip(pieces, vectors)):
                conn.execute(
                    "INSERT INTO chunks (tenant_id, doc_id, doc_hash, ordinal, title, content, embedding) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s::vector)",
                    (tenant_id, doc_id, doc_hash, ordinal, title, text, db.vector_literal(vector)),
                )
        summary["indexed"].append(doc_id)
    log.info("reindex tenant=%s indexed=%s unchanged=%s", tenant_id, summary["indexed"], summary["unchanged"])
    return summary
```

- Arquivo: `app/assistant/db.py` (linha 49) — trecho do código:

```python
def connect() -> psycopg.Connection:
    return psycopg.connect(config.DATABASE_URL, autocommit=True)
```

- Arquivo: `app/assistant/main.py` (linhas 104-122) — trecho do código:

```python
@app.post("/admin/documents")
def publish_document(body: DocumentRequest,
                     x_tenant_id: str | None = Header(default=None),
                     x_role: str | None = Header(default=None)):
    tenant_id = require_tenant(x_tenant_id)
    require_hr(x_role)
    knowledge.upsert_document(tenant_id, body.doc_id, body.title, body.content)
    return {"doc_id": body.doc_id, "reindex": knowledge.reindex(tenant_id)}


@app.delete("/admin/documents/{doc_id}")
def revoke_document(doc_id: str,
                    x_tenant_id: str | None = Header(default=None),
                    x_role: str | None = Header(default=None)):
    tenant_id = require_tenant(x_tenant_id)
    require_hr(x_role)
    if not knowledge.delete_document(tenant_id, doc_id):
        raise HTTPException(status_code=404, detail="documento não encontrado")
    return {"doc_id": doc_id, "reindex": knowledge.reindex(tenant_id)}
```

`delete_document` remove a linha só da tabela `documents`; `chunks` não tem chave estrangeira com `ON DELETE CASCADE`, então os trechos indexados ficam órfãos. O `reindex` percorre apenas as linhas existentes em `documents` e nunca remove `doc_id`s órfãos em `chunks` — por isso a pergunta nova ainda encontra o auxílio academia no índice. Entre o `DELETE` dos chunks e o `INSERT` da nova versão há conexões separadas com `autocommit=True`, sem atomicidade. Por fim, nem `publish_document` nem `revoke_document` invalidam `answer_cache`/`semantic_cache`, então respostas antigas (inclusive de benefícios atualizados) continuam servidas em cache.

## Correção

A escrita da base de conhecimento passou a ser atômica e a manter os derivados consistentes. Dentro de uma única transação, com lock consultivo por empresa apenas no caminho de escrita, a reindexação remove chunks órfãos (de documentos que deixaram de existir), substitui os chunks de documento alterado, incrementa uma `knowledge_version` monotônica por empresa e limpa os caches daquela empresa. Documento revogado deixa de ser citado tanto em pergunta repetida quanto em pergunta nova, e a versão alterada substitui a anterior nas respostas. Detalhes em `docs/adr/0002-invalidacao-derivados-base.md`.
