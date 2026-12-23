# INC-04: custo triplicou sem erro por prefix cache quebrado

- Aberto em: 2026-12-22
- Empresa: plataforma (todas)
- Severidade: média
- ADR da correção: *(a preencher na etapa de decisões — `docs/adr/0003-prefixo-estavel-prompt.md`)*
- Itens da suíte: `inc04-prefix-cache-provider`

## Relato

"A fatura do provider de agosto veio muito acima da de julho, e setembro está pior. O volume de perguntas que chegam ao modelo é praticamente o mesmo. Não houve nenhum alerta, nenhum erro, nenhuma reclamação de indisponibilidade. Os colaboradores só comentaram que o assistente 'ficou um pouco mais lento'." A média de custo por dia saltou de US$ 1,59 (01/08 a 11/08) para US$ 5,43 (12/08 a 31/08), com volume de chamadas estável.

## Reprodução na aplicação recebida

```bash
ask() { curl -s localhost:8000/ask -H "Authorization: Bearer $1" -H "Content-Type: application/json" -d "{\"question\": \"$2\"}"; echo; }

curl -s -X POST localhost:8090/admin/reset
ask tok-daniela "Qual a operadora do plano de saúde?"
ask tok-daniela "As férias coletivas são descontadas do saldo?"
curl -s "localhost:8090/admin/calls?last=10"
```

## O que foi observado

Duas chamadas `answer`, ambas com `cached_tokens: 0` (o esperado na segunda chamada seria `cached_tokens >= 1024`):

```json
{"id":"9233659319d6","model":"gpt-fake-large","task":"answer","input_tokens":1645,"cached_tokens":0,"output_tokens":35}
{"id":"9051b7dd8f83","model":"gpt-fake-large","task":"answer","input_tokens":1643,"cached_tokens":0,"output_tokens":41}
```

O prefix cache do provider nunca acerta: o custo por chamada fica no máximo e não há erro ou alerta que denuncie o problema.

## Causa raiz

- Arquivo: `app/CHANGELOG.md` (feature de 2026-08-12) — trecho:

```
## 2026-08-12
- O assistente passa a receber a data e a hora atuais no início das instruções do modelo. Pedido do produto: responder perguntas que dependem do dia, como prazos de solicitação de férias.
```

- Arquivo: `app/assistant/prompt.py` (linhas 66-68) — trecho do código:

```python
def system_prompt() -> str:
    now = datetime.now(BRT).isoformat()
    return f"Data e hora atual: {now}\n\n{MANUAL}"
```

O `MANUAL` estático tem 5.759 caracteres (~1.439 tokens via `len//4`), acima de `CACHE_MIN_TOKENS = 1024` do provider. Com o timestamp `datetime.now(BRT).isoformat()` (com segundos e microssegundos) no COMEÇO do system prompt, o prefixo comum entre duas requisições morre em ~30 caracteres. O `provider-fake` faz match de prefixo (LCP) com blocos de 128 tokens e TTL de 300s; sem prefixo estável, `cached_tokens` é sempre 0 e todo o `MANUAL` é reenviado e recobrado a cada chamada. O sintoma começou exatamente na data da feature (12/08) e se mantém: volume estável, custo por dia triplicado, nenhum erro.

## Correção

Vamos reordenar o system prompt para que o prefixo comum entre requisições seja estável e o timestamp passe a ocupar a posição em que variação não destrua o prefix cache do provider, preservando o requisito de produto de responder perguntas dependentes da data. A decisão de posicionamento e as regras de estabilidade do prefixo serão detalhadas no ADR correspondente.
