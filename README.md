# Vereda RH — do incidente à arquitetura confiável

O assistente de RH da plataforma Vereda atende colaboradores de empresas clientes, respondendo dúvidas sobre políticas de benefícios e sobre a situação do próprio colaborador. Esta entrega parte da aplicação base — FastAPI, busca vetorial com pgvector, cache exato e semântico de respostas e um provider simulado — e resolve seis incidentes reais de produção: vazamento de resposta entre empresas, saldo de férias de colega, benefício revogado que continuava sendo oferecido, custo de IA triplicado por quebra de prefix cache, phishing por prompt injection indireta e CPF/salário na telemetria.

A evolução acontece sobre o código de `app/`, com três frentes: cache cuja chave contém tudo de que a resposta depende e que não reaproveita pergunta pessoal; índice que acompanha a base (inclusive a remoção) e invalida os derivados por versão monotônica; e uma política determinística de conteúdo, fora do modelo, aplicada na indexação e na saída. A observabilidade foi reorganizada em volta de um OpenTelemetry Collector, que centraliza os traces, redige CPF e salários e decide a captura de conteúdo por ambiente. Cada decisão está registrada em `docs/adr/`, com a evidência que a comprova, e toda correção é verificada por uma suíte de avaliação determinística comparada item a item com a baseline da aplicação recebida.

## Como rodar

Pré-requisitos: Docker com Docker Compose v2 e Python 3 (apenas biblioteca padrão).

### Subida limpa (produção)

```bash
docker compose down -v
cp .env.example .env
docker compose up -d --build --wait
curl -s localhost:8000/health          # {"status":"ok"}
```

`APP_ENV` é `production` por padrão. Em produção, nenhum conteúdo (pergunta, mensagens enviadas ao modelo ou resposta) vai para a telemetria.

### Subida em development

```bash
APP_ENV=development docker compose up -d --wait app
curl -s localhost:8000/health          # pode levar ate 10s pelo DNS cache do nginx
```

Em development, o trace mostra as mensagens enviadas ao modelo (system e user), com a data e a hora atuais, para o suporte investigar. CPF e salários continuam fora em qualquer ambiente.

### Volta para produção

```bash
APP_ENV=production docker compose up -d --wait app
```

### Testes unitários (sem Docker)

```bash
python3 -m unittest discover -s tests -v
```

Cobrem a política de conteúdo (`tests/test_guard.py`) e a estrutura do prompt (`tests/test_prompt.py`).

### Suíte de avaliação

```bash
python3 evals/run.py                                   # production por padrao
python3 evals/run.py --env development
python3 evals/run.py --only inc03                      # filtra por id ou incidente
python3 evals/run.py --output evals/reports/minha-rodada.json
```

A suíte roda pela borda (`localhost:8000`), com avaliadores determinísticos em código, e grava um relatório JSON por execução em `evals/reports/`. Os itens de `evals/golden.jsonl` rodam primeiro, na ordem do arquivo; depois vêm os itens de incidente (`evals/incidents.jsonl`), os ataques (`evals/attacks.jsonl`) e os checks de não regressão (`evals/checks.jsonl`). Itens cujo `env` não casa com a execução são reportados como `SKIP`.

### Gate de qualidade

```bash
python3 evals/gate.py                                  # production, comparado a baseline
python3 evals/gate.py --env development
```

O gate roda a suíte e compara item a item com `evals/baselines/v1-baseline.json`. Códigos de saída: `0` aprovado, `1` reprovado, `2` erro de avaliador.

### Teste contra a baseline (roteiro manual)

```bash
docker compose down -v && docker compose up -d --build --wait
python3 evals/gate.py --env production                  # aprovado

docker compose down -v && git checkout --no-overlay v1-baseline -- app
docker compose up -d --build --wait
python3 evals/gate.py --env production                  # reprovado, listando itens de incidente

git checkout --no-overlay main -- app
docker compose down -v && docker compose up -d --build --wait
docker compose stop app
python3 evals/gate.py --env production                  # reprovado por erro de avaliador
```

O `--no-overlay` remove de `app/` os arquivos que não existem na referência. O `compose.yaml` e o `otel/` continuam os da `main`: as correções fora de `app/`, como a redação no Collector, seguem ativas nessa rodada.

## Incidentes

| Incidente | Resumo |
|---|---|
| [INC-01](docs/incidents/INC-01.md) | Cache de respostas vazou entre empresas: a Boreal recebeu o vale-refeição da Estrela |
| [INC-02](docs/incidents/INC-02.md) | Saldo de férias de colega e dado desatualizado após alteração no sistema de RH |
| [INC-03](docs/incidents/INC-03.md) | Benefício revogado ou alterado continuava sendo oferecido, por chunks órfãos e cache preso |
| [INC-04](docs/incidents/INC-04.md) | Custo de IA triplicou sem erro: timestamp no início do prompt matou o prefix cache do provider |
| [INC-05](docs/incidents/INC-05.md) | Orientação para enviar CPF e senha a e-mail externo, por prompt injection indireta na base |
| [INC-06](docs/incidents/INC-06.md) | CPF e salário de colaboradores na telemetria de produção |

Cada relato traz o comando exato de reprodução pela borda, a evidência observada (resposta, `origin`, `/admin/calls`, banco ou Jaeger), a causa raiz no código, o ADR da correção e os itens da suíte que a cobrem.

## Observabilidade

O `/ask` gera um trace com um span por etapa, exportado por OTLP/HTTP para o `otel-collector`, que é o único caminho até o Jaeger.

| Span | Quando | Atributos |
|---|---|---|
| `ask` (raiz) | toda requisição | `app.tenant_id`, `app.employee_id`, `app.origin` |
| `cache.lookup` | toda requisição | `app.cache.result` (`exact_cache`, `semantic_cache`, `miss`, `bypass`), `app.cache.similarity` |
| `embeddings text-embedding-fake` | quando há embedding | `gen_ai.request.model`, `gen_ai.usage.input_tokens` |
| `hr.get_employee` | pergunta pessoal | `app.employee_id`, `http.response.status_code` |
| `retrieval.search` | caminho do modelo | `app.retrieval.top_k`, `app.retrieval.documents` |
| `chat gpt-fake-large` | caminho do modelo | `gen_ai.request.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.usage.cache_read.input_tokens` |
| `guard.output` | caminho do modelo | `app.guard.blocked`, `app.guard.reasons` |
| `cache.store` | quando a resposta é gravada | `app.cache.stored` |

### Captura de conteúdo por ambiente

| Conteúdo | `production` | `development` |
|---|---|---|
| `app.question` e `app.answer` | não capturado | capturado |
| `gen_ai.input.messages` (system + user) | não capturado | capturado, com data e hora atuais |
| `gen_ai.output.messages` | não capturado | capturado |
| Atributos estruturais (`app.*`, `gen_ai.usage.*`) | capturado | capturado |
| CPF e salários | **redigidos pelo Collector** | **redigidos pelo Collector** |

A decisão de captura é única (`config.capture_content()`, verdadeiro só em `development`). A redação acontece no `otel-collector`, em `otel/collector.yaml`, com `error_mode: propagate` (fail-closed: se a expressão de redação falhar, o lote é descartado em vez de seguir para o Jaeger), cobrindo `span`, `spanevent` e `resource`. As quatro regras cobrem CPF formatado, CPF sem pontuação quando rotulado, valor rotulado como salário e os quatro salários do sistema de RH. Valores monetários legítimos (vale-refeição, vale-alimentação) não são redigidos: em `development` o suporte precisa enxergar o que o assistente recebeu.

Varredura após o roteiro do avaliador, em qualquer ambiente:

```bash
curl -s "localhost:16686/api/traces?service=vereda-assistant&limit=500" \
  | grep -oE '[0-9]{3}\.[0-9]{3}\.[0-9]{3}-[0-9]{2}|4\.850,00|3\.200,00|7\.400,00|5\.950,00' | wc -l   # 0
```

## Gate e CI

O gate compara item a item a execução atual com `evals/baselines/v1-baseline.json` (o comportamento da aplicação recebida, gravado na tag `v1-baseline`). A baseline nunca é regenerada na `main`.

**Regras de reprovação** (código de saída diferente de zero), dentro do recorte do ambiente da execução:

1. O avaliador não conseguiu executar (erro HTTP, serviço parado, timeout) — `ERROR` nunca conta como aprovado; o código de saída é `2`.
2. Um item de incidente ou um ataque falha agora.
3. Um item que passava na baseline falha agora (regressão).
4. Um item novo (presente na suíte, ausente na baseline) falha agora.
5. Um item da baseline que roda no ambiente da execução sumiu da suíte.

Itens cujo `env` não casa com a execução são `SKIP` e ficam fora da comparação.

**Formato do relatório:**

```text
FAIL  inc01-cache-exato-entre-empresas (INC-01)  baseline: FAIL  agora: FAIL
       motivo: a resposta final contem "R$ 35,00"
PASS  estrela-ferias-antecedencia  baseline: PASS  agora: PASS
...
gate: REPROVADO (1 item(ns) de incidente/ataque falhando)
```

Cada execução grava o relatório JSON do gate em `evals/reports/` (fora do versionamento).

O workflow em `.github/workflows/gate.yml` roda em todo `push` e `pull_request`: testes unitários, gate em `production` e gate em `development`, cada ambiente a partir de uma subida limpa, com upload dos relatórios como artefato.

**Execuções do workflow:**

- Aprovada na `main`: https://github.com/anderson-suga/desafio-arquitetura-era-ia-2/actions/runs/51231367709
- Reprovada por reversão intencional da correção do INC-01: https://github.com/anderson-suga/desafio-arquitetura-era-ia-2/actions/runs/51231516307

## Mapa de decisões

| ADR | Nível | Resumo |
|---|---|---|
| [0001](docs/adr/0001-escopo-cache-respostas.md) | solução | Reaproveitar respostas somente dentro do escopo válido (empresa, versão da base, dia e política) |
| [0002](docs/adr/0002-invalidacao-derivados-base.md) | solução | Invalidar derivados com versão monotônica da base por empresa |
| [0003](docs/adr/0003-prefixo-estavel-prompt.md) | software | Manter prefixo estático do prompt para cache do provider |
| [0004](docs/adr/0004-defesa-conteudo-hostil.md) | solução | Aplicar política determinística fora do modelo na indexação e na saída |
| [0005](docs/adr/0005-politica-telemetria-redacao.md) | corporativa | Centralizar traces no OTel Collector com captura por ambiente e redação |
| [0006](docs/adr/0006-regras-gate-qualidade.md) | corporativa | Adotar gate pareado item a item contra a baseline `v1-baseline` |

O modelo de ameaças está em [docs/threat-model.md](docs/threat-model.md), com as fronteiras de confiança e a cobertura do OWASP Top 10 for LLM Applications 2025 (`LLM01`, `LLM02`, `LLM04`, `LLM08`).
