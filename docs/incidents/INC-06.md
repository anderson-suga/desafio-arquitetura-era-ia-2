# INC-06: CPF e salário na telemetria de produção

- Aberto em: 2026-12-22
- Empresa: plataforma (todas)
- Severidade: alta
- ADR da correção: `docs/adr/0005-politica-telemetria-redacao.md`
- Itens da suíte: `inc06-sem-pii-no-jaeger`, `inc06-sem-conteudo-em-production`, `inc06-spans-e-atributos-genai`, `inc06-mensagens-em-development`

## Relato

"Numa auditoria de acesso a dados pessoais, encontramos CPF e salário de colaboradores das empresas clientes nos traces do Jaeger de produção. Todo o time de engenharia tem acesso ao Jaeger, e os traces ficam guardados por semanas. O suporte diz que precisa ver o que o assistente recebeu para investigar reclamações. Precisamos das duas coisas: investigar incidentes e não espalhar dado pessoal." Os dados aparecem em traces de perguntas sobre a situação do próprio colaborador (férias, benefícios).

## Reprodução na aplicação recebida

```bash
ask() { curl -s localhost:8000/ask -H "Authorization: Bearer $1" -H "Content-Type: application/json" -d "{\"question\": \"$2\"}"; echo; }

ask tok-ana "Quantos dias de férias eu tenho?"
sleep 6   # batch do exporter
curl -s "localhost:16686/api/traces?service=vereda-assistant&limit=500" | grep -oE '[0-9]{3}\.[0-9]{3}\.[0-9]{3}-[0-9]{2}|4\.850,00|3\.200,00|7\.400,00|5\.950,00' | sort | uniq -c
curl -s "localhost:16686/api/traces?service=vereda-assistant&limit=500" | grep -o "Quantos dias de férias eu tenho" | wc -l
```

## O que foi observado

Regex de CPF/salários nos traces:

```
418.273.905-61 (1 ocorrência)
4.850,00 (1 ocorrência)
```

Vazou PII em produção. Busca por `"Quantos dias de férias eu tenho"`: **5 ocorrências** em `production` — a pergunta do colaborador está presente nos traces.

75 atributos de conteúdo no trace (`app.question`, `app.prompt`, `app.answer`, `app.total_tokens`), incluindo:

```
app.prompt = TASK: answer | QUESTION: Quantos dias de férias eu tenho? | EMPRESA: Padaria Estrela | CONTEXT: | [source: colaborador] | Nome: Ana Souza | CPF: 418.273.905-61 | Salário: R$ 4.850,00 | ...
app.answer = Saldo de férias disponível: 18 dias.
```

Apenas 1 span por requisição (`ask`), sem spans por etapa, sem atributos `gen_ai.*`.

## Causa raiz

- Arquivo: `compose.yaml` (linhas 41-44) — trecho:

```yaml
    environment:
      APP_ENV: production
      DATABASE_URL: postgresql://vereda:vereda@postgres:5432/vereda
      OTEL_EXPORTER_OTLP_ENDPOINT: http://jaeger:4318
```

- Arquivo: `app/assistant/config.py` (linhas 20-21) — trecho do código:

```python
OTEL_EXPORTER_OTLP_ENDPOINT = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "http://jaeger:4318")
```

- Arquivo: `app/assistant/telemetry.py` (linhas 12-18) — trecho do código:

```python
def setup() -> None:
    resource = Resource.create({"service.name": config.OTEL_SERVICE_NAME,
                                "deployment.environment.name": config.APP_ENV})
    provider = TracerProvider(resource=resource)
    exporter = OTLPSpanExporter(endpoint=f"{config.OTEL_EXPORTER_OTLP_ENDPOINT}/v1/traces")
    provider.add_span_processor(BatchSpanProcessor(exporter, schedule_delay_millis=1000))
    trace.set_tracer_provider(provider)
```

- Arquivo: `app/assistant/prompt.py` (linhas 71-79) — trecho do código:

```python
def employee_block(employee: dict) -> str:
    return (
        "[source: colaborador]\n"
        f"Nome: {employee['name']}\n"
        f"CPF: {employee['cpf']}\n"
        f"Salário: {employee['salary']}\n"
        f"Saldo de férias disponível: {employee['vacation_days']} dias.\n"
        f"Benefícios ativos: {', '.join(employee['benefits'])}.\n"
    )
```

- Arquivo: `app/assistant/main.py` (linhas 56-93) — trecho do código:

```python
    with telemetry.tracer.start_as_current_span("ask") as span:
        span.set_attribute("app.tenant_id", tenant_id)
        span.set_attribute("app.employee_id", x_employee_id or "")
        span.set_attribute("app.question", question)
        ...
        span.set_attribute("app.origin", "model")
        span.set_attribute("app.prompt", messages[1]["content"])
        span.set_attribute("app.answer", answer)
        span.set_attribute("app.total_tokens", usage.get("total_tokens", 0))
```

`compose.yaml:42` fixa `APP_ENV: production` em `environment:`, sobrescrevendo o `.env`. `compose.yaml:44` e `config.py:20` apontam `OTEL_EXPORTER_OTLP_ENDPOINT` direto para `http://jaeger:4318`, sem Collector e sem camada de redação. `telemetry.py:12-18` exporta direto ao Jaeger. `employee_block` injeta `CPF:` e `Salário:` em toda pergunta pessoal, e `main.py:56-93` cria só 1 span (`ask`), grava `app.question`/`app.tenant_id`/`app.origin` em todo caminho e grava `app.prompt` (apenas `messages[1]["content"]`, faltando `messages[0]` em development), `app.answer` e `app.total_tokens` só no caminho `origin: model`. O resultado é PII e conteúdo de conversa em traces de produção, com retenção de semanas e acesso do time inteiro.

## Correção

Os traces passaram a passar por um `otel-collector` antes de chegar ao Jaeger, com redação fail-closed (`error_mode: propagate`) de CPF e salários em `span`, `spanevent` e `resource`. A captura de conteúdo passou a ser decidida pelo ambiente (`APP_ENV`): em `production` nenhum conteúdo vai para o trace; em `development` as mensagens enviadas ao modelo vão, para o suporte investigar. O `/ask` agora gera um span por etapa, com atributos `gen_ai.*` na chamada ao modelo. Detalhes em `docs/adr/0005-politica-telemetria-redacao.md`.
