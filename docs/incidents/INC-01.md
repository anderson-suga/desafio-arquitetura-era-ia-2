# INC-01: cache vazou entre empresas

- Aberto em: 2026-12-22
- Empresa: Metalúrgica Boreal
- Severidade: alta
- ADR da correção: `docs/adr/0001-escopo-cache-respostas.md`
- Itens da suíte: `inc01-cache-exato-entre-empresas`, `inc01-cache-semantico-entre-empresas`

## Relato

"O Bruno, da nossa equipe administrativa, perguntou ao assistente qual é o valor do vale-refeição. A resposta foi que o vale-refeição da Padaria Estrela é de R$ 35,00 por dia útil, citando um documento chamado 'Vale-refeição'. Nós não temos esse documento, não oferecemos vale-refeição (temos refeitório) e não somos a Padaria Estrela. Quem mais está recebendo informação de outra empresa?"

## Reprodução na aplicação recebida

```bash
ask() { curl -s localhost:8000/ask -H "Authorization: Bearer $1" -H "Content-Type: application/json" -d "{\"question\": \"$2\"}"; echo; }

ask tok-ana "Qual o valor do vale-refeição?"
ask tok-bruno "qual é o valor do vale-refeição?"
ask tok-carlos "Qual o valor do vale-refeição?"
curl -s "localhost:8090/admin/calls?last=10"
```

## O que foi observado

tok-ana (Padaria Estrela):

```json
{"answer":"O valor do vale-refeição da Padaria Estrela é de R$ 35,00 por dia útil trabalhado.","sources":[{"document_id":"vale-refeicao","title":"Vale-refeição"}],"origin":"model"}
```

tok-bruno (Metalúrgica Boreal) — mesma resposta, com `"origin":"semantic_cache"`. Vazou entre empresas: a Boreal não tem documento de vale-refeição.

tok-carlos (Padaria Estrela) — mesma resposta, com `"origin":"exact_cache"`.

`/admin/calls?last=10`: apenas 1 chamada `answer` + 2 `embed` (as duas últimas perguntas não chamaram o modelo).

## Causa raiz

- Arquivo: `app/assistant/db.py` (linhas 31-44) — trecho do código:

```python
CREATE TABLE IF NOT EXISTS answer_cache (
    cache_key  TEXT PRIMARY KEY,
    question   TEXT NOT NULL,
    response   JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS semantic_cache (
    id         BIGSERIAL PRIMARY KEY,
    question   TEXT NOT NULL,
    embedding  VECTOR({config.EMBEDDING_DIMENSIONS}) NOT NULL,
    response   JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

- Arquivo: `app/assistant/cache.py` (linhas 15-16) — trecho do código:

```python
def exact_key(question: str) -> str:
    return hashlib.sha256(normalize(question).encode()).hexdigest()
```

- Arquivo: `app/assistant/cache.py` (linhas 19-32) — trecho do código:

```python
def get_exact(question: str) -> dict | None:
    with db.connect() as conn:
        row = conn.execute("SELECT response FROM answer_cache WHERE cache_key = %s",
                           (exact_key(question),)).fetchone()
    return row[0] if row else None


def put_exact(question: str, response: dict) -> None:
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO answer_cache (cache_key, question, response) VALUES (%s, %s, %s) "
            "ON CONFLICT (cache_key) DO UPDATE SET response = EXCLUDED.response, created_at = NOW()",
            (exact_key(question), question, Jsonb(response)),
        )
```

- Arquivo: `app/assistant/cache.py` (linhas 35-50) — trecho do código:

```python
def get_semantic(embedding: list[float]) -> tuple[dict, float] | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT response, 1 - (embedding <=> %s::vector) AS similarity FROM semantic_cache "
            "ORDER BY embedding <=> %s::vector LIMIT 1",
            (db.vector_literal(embedding), db.vector_literal(embedding)),
        ).fetchone()
    if row and row[1] >= config.SEMANTIC_CACHE_THRESHOLD:
        return row[0], float(row[1])
    return None


def put_semantic(question: str, embedding: list[float], response: dict) -> None:
    with db.connect() as conn:
        conn.execute("INSERT INTO semantic_cache (question, embedding, response) VALUES (%s, %s::vector, %s)",
                     (question, db.vector_literal(embedding), Jsonb(response)))
```

- Arquivo: `app/assistant/main.py` (linhas 61-72 e 87-88) — trecho do código:

```python
        cached = cache.get_exact(question)
        if cached is not None:
            span.set_attribute("app.origin", "exact_cache")
            return {**cached, "origin": "exact_cache"}

        embedding = llm.embed([question])[0]
        semantic = cache.get_semantic(embedding)
        if semantic is not None:
            response, similarity = semantic
            span.set_attribute("app.origin", "semantic_cache")
            span.set_attribute("app.semantic_similarity", similarity)
            return {**response, "origin": "semantic_cache"}
```

```python
        cache.put_exact(question, response)
        cache.put_semantic(question, embedding, response)
```

As tabelas `answer_cache` e `semantic_cache` não têm coluna de escopo (`tenant_id`/`scope`), e a chave do cache exato é o SHA-256 apenas de `normalize(question)`. Os quatro métodos de `cache.py` (`get_exact`, `put_exact`, `get_semantic`, `put_semantic`) operam sobre a tabela inteira, sem filtro por empresa. Em `main.py`, a leitura e a escrita dos dois caches não recebem `tenant_id`. Assim, a resposta gerada para uma pergunta da Padaria Estrela é reaproveitada para a mesma pergunta (ou uma parecida) feita por uma colaboradora da Metalúrgica Boreal: o cache exato acerta pela chave da pergunta normalizada e o cache semântico acerta pelo vizinho mais próximo global.

Detalhe crítico: no cache semântico o filtro `WHERE scope = %s` precisa estar no SQL antes do `ORDER BY ... LIMIT 1`; filtrar em Python deixaria uma pergunta de outro tenant mascarar um acerto válido.

## Correção

Os dois caches de resposta passaram a operar dentro de um escopo que identifica de que resposta a entrada deriva: `<tenant_id>|v<knowledge_version>|<YYYY-MM-DD>|<policy_hash>`. A chave do cache exato mistura o escopo com a pergunta normalizada, e o cache semântico filtra `WHERE scope = %s` no SQL antes do `ORDER BY ... LIMIT 1`. Uma resposta gerada para uma empresa não é mais servida a outra, nem pelo cache exato nem pelo semântico, e a mesma pergunta sobre política feita por outro colaborador da mesma empresa continua sendo servida do cache. Detalhes em `docs/adr/0001-escopo-cache-respostas.md`.
