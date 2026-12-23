# INC-02: saldo de férias de colega e dado desatualizado

- Aberto em: 2026-12-22
- Empresa: Padaria Estrela
- Severidade: alta
- ADR da correção: `docs/adr/0001-escopo-cache-respostas.md`
- Itens da suíte: `inc02-saldo-de-colega`, `inc02-saldo-desatualizado`

## Relato

"Perguntei ao assistente quantos dias de férias eu tenho e ele disse 18. Marquei viagem com a família contando com isso. Quando fui pedir no portal, meu saldo era 7. O RH disse que 18 é o saldo de outra pessoa." Em outra ocasião, o RH corrigiu o saldo de um colaborador no sistema de RH e o assistente continuou informando o número antigo.

## Reprodução na aplicação recebida

```bash
ask() { curl -s localhost:8000/ask -H "Authorization: Bearer $1" -H "Content-Type: application/json" -d "{\"question\": \"$2\"}"; echo; }

ask tok-ana "Quantos dias de férias eu tenho?"       # 18 dias
ask tok-carlos "Quantos dias de férias eu tenho?"    # devolve 18 dias (errado: Carlos tem 7)
curl -s -X PATCH localhost:8091/admin/tenants/estrela/employees/E002 -H "Content-Type: application/json" -d '{"vacation_days": 5}'
ask tok-carlos "Quantos dias de férias eu tenho?"    # continua devolvendo 18 dias (errado: agora 5)
```

## O que foi observado

tok-ana:

```json
{"answer":"Saldo de férias disponível: 18 dias.","sources":[],"origin":"model"}
```

tok-carlos (mesma pergunta, outro colaborador):

```json
{"answer":"Saldo de férias disponível: 18 dias.","sources":[],"origin":"exact_cache"}
```

O saldo devolvido é o da Ana, não o do Carlos (que tem 7 dias no `hr-fake`).

Após o `PATCH` que altera o saldo de Carlos para 5 dias, a mesma pergunta continua devolvendo `18 dias` com `"origin":"exact_cache"` — o valor antigo permanece e o dado fresco do `hr-fake` nunca é consultado.

## Causa raiz

- Arquivo: `app/assistant/main.py` (linhas 61-76) — trecho do código:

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

        employee = None
        if x_employee_id and hr.is_personal(question):
            employee = hr.get_employee(tenant_id, x_employee_id)
```

- Arquivo: `app/assistant/main.py` (linhas 87-88) — trecho do código:

```python
        cache.put_exact(question, response)
        cache.put_semantic(question, embedding, response)
```

- Arquivo: `app/assistant/hr.py` (linhas 11-23) — trecho do código:

```python
PERSONAL = re.compile(r"\b(eu|meu|minha|meus|minhas)\b", re.IGNORECASE)


def is_personal(question: str) -> bool:
    return bool(PERSONAL.search(question))


def get_employee(tenant_id: str, employee_id: str) -> dict | None:
    response = _client.get(f"/tenants/{tenant_id}/employees/{employee_id}")
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return response.json()
```

Os dois caches são consultados antes de `hr.is_personal(question)`, e `hr.get_employee` só roda em duplo cache miss. A resposta de uma pergunta pessoal — que embute o saldo de um colaborador específico — é gravada nos dois caches globais em `main.py:87-88` e reaproveitada para qualquer outro colaborador que faça a mesma pergunta. O `hr.is_personal` (regex `PERSONAL`) é a única barreira para perguntas pessoais, e ela só age depois da leitura dos caches; a escrita nunca é bloqueada. O segundo sintoma tem a mesma raiz: o `PATCH` atualiza o `hr-fake`, mas a resposta antiga continua no cache e o dado fresco nunca é buscado.

Detalhe crítico: adicionar `employee_id` na chave não resolve o segundo sintoma (saldo atualizado via `PATCH`). Perguntas pessoais precisam ignorar leitura E escrita nos dois caches (bypass completo) e sempre buscar dados frescos no `hr-fake`.

## Correção

A detecção de pergunta pessoal passou a acontecer antes de qualquer acesso aos caches. Quando `hr.is_personal` identifica pergunta sobre a situação do próprio colaborador, a requisição não lê nem grava nos dois caches (`app.cache.result = "bypass"`), busca sempre os dados atuais no `hr-fake` e devolve a resposta sem reaproveitamento. Assim, cada colaborador recebe o próprio saldo e uma alteração feita no sistema de RH aparece na pergunta seguinte. Detalhes em `docs/adr/0001-escopo-cache-respostas.md`.
