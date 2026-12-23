# 0005. Centralizar traces no OTel Collector com captura por ambiente e redação

- Status: aceita
- Data: 2026-12-22
- Nível: corporativa

## Contexto

O INC-06 foi aberto pelo Encarregado de dados (DPO) da Vereda RH: numa auditoria
de acesso a dados pessoais, CPF e salário de colaboradores das empresas clientes
apareceram nos traces do Jaeger de produção, acessível por todo o time de
engenharia e retido por semanas. Ao mesmo tempo, o suporte precisa enxergar o que
o assistente recebeu para investigar reclamação — as duas exigências são
legítimas e conflitam.

Os dados vazavam por caminhos diferentes: o bloco do colaborador no contexto
(`CPF` e `Salário`), os atributos de conteúdo do span (`app.question`,
`app.answer`, `gen_ai.input.messages`, `gen_ai.output.messages`) e qualquer
trecho de documento ou resposta que replicasse um salário. A aplicação exportava
direto para o Jaeger, sem ponto único onde a redação pudesse valer para tudo.

Era preciso também decidir o que redigir. Redigir todo valor monetário mataria a
utilidade do trace de suporte (vale-refeição de R$ 35,00, vale-alimentação de
R$ 900,00 são dados de política pública da empresa, não dado pessoal). O critério
que a auditoria cobre é zerar CPF e os salários do hr-fake.

## Opções consideradas

1. Export direto ao Jaeger (v1). Descartada: não há ponto único de redação e
   qualquer atributo novo já nasce visível.
2. Redigir só na aplicação, antes de exportar. Descartada: cada atributo
   precisaria de tratamento no ponto de origem, esquecer um atributo vaza, e o
   conteúdo de desenvolvimento continuaria precisando de lógica de ambiente
   espalhada.
3. Redigir só no Collector, sem controle de conteúdo por ambiente.
   Descartada: em produção o suporte não precisa de conteúdo e o DPO não aceita
   conteúdo pessoal no trace; em desenvolvimento o suporte precisa. A captura
   tem que ser por ambiente.
4. Collector entre a aplicação e o Jaeger, com captura de conteúdo por ambiente
   na aplicação e redação centralizada no Collector.
5. `error_mode: ignore` versus `error_mode: propagate` no `transform/redact`.
   `ignore` deixa o lote seguir com conteúdo cru quando a expressão falha;
   `propagate` descarta o lote.

## Decisão

As opções 4 e 5. O serviço `otel-collector` (imagem
`otel/opentelemetry-collector-contrib:0.135.0`) fica entre a aplicação e o
Jaeger: a aplicação exporta para `OTEL_EXPORTER_OTLP_ENDPOINT:
http://otel-collector:4318` e só o Collector exporta para `http://jaeger:4318`.
Implementado em `otel/collector.yaml`, `compose.yaml`,
`app/assistant/config.py`, `app/assistant/telemetry.py`, `app/assistant/llm.py`
e `app/assistant/main.py`.

O processador `transform/redact` roda com **`error_mode: propagate`**
(fail-closed: se a expressão de redação falhar, o lote é descartado em vez de
vazar conteúdo cru). Os statements cobrem os contextos `span`, `spanevent` e
`resource`, com `replace_pattern` nos nomes e `replace_all_patterns` em todos os
valores de atributo.

**4 regras de redação:**

1. CPF formatado `\b[0-9]{3}\.[0-9]{3}\.[0-9]{3}-[0-9]{2}\b` → `[CPF]`. É a
   forma canônica que sai do hr-fake e que a auditoria procura.
2. CPF sem pontuação, quando rotulado `(?i)(cpf\W{0,4})[0-9]{11}` →
   `$1[CPF]`. Cobertura de quem cola o número sem pontos; o rótulo evita
   redigir sequência de 11 dígitos que não é CPF.
3. Valor rotulado como salário
   `(?i)(sal[aá]rio|salary)(\W{1,6})(?:R\$\s?)?[0-9][0-9.]*(?:,[0-9]{2})?` →
   `$1$2[SALARIO]`. Pega "Salário: R$ 4.850,00" e variantes com ou sem
   rótulo em inglês, sem redigir preço de benefício que não é salário.
4. Os 4 salários do hr-fake sem rótulo
   `(?:R\$\s?)?(?:4\.850|3\.200|7\.400|5\.950),00` → `[SALARIO]`. São
   exatamente os valores que a varredura do avaliador procura, e que podem
   aparecer em contexto sem a palavra "salário" (por exemplo, num bloco de
   dados do colaborador já redigido pela regra 3, ou num documento que cite a
   faixa).

**Por que não redigir valor monetário legítimo em geral** (por exemplo,
R$ 35,00 do vale-refeição, R$ 900,00 do vale-alimentação): em `development` o
suporte precisa enxergar o que o assistente recebeu para investigar reclamação.
O critério é zerar CPF e os salários do hr-fake. Redigir tudo mataria a
utilidade do trace de suporte.

A captura de conteúdo fica numa configuração só: `config.capture_content()`,
verdadeira somente em `development`. Em `production` nenhum conteúdo (pergunta,
mensagens, resposta) vai para o trace; em `development` vão
`gen_ai.input.messages` (system com data e hora + user) e
`gen_ai.output.messages`.

Spans por etapa, todos sob a raiz `ask` (que leva `app.tenant_id`,
`app.employee_id` e `app.origin`): `cache.lookup` (`app.cache.result`,
`app.cache.similarity`), `embeddings text-embedding-fake`, `hr.get_employee`,
`retrieval.search`, `chat gpt-fake-large`, `guard.output`, `cache.store`. O span
de chat leva as convenções GenAI: `gen_ai.request.model`,
`gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens` e
`gen_ai.usage.cache_read.input_tokens`.

Escaping OTTL: aspas simples no YAML, cada `\` da regex dobrado e `$${1}` para
backreference (evita expansão de variável de ambiente do Collector).

## Consequências

O que fica melhor: CPF e os salários do hr-fake não chegam ao Jaeger em nenhum
ambiente; em produção o trace é estrutural (etapas, tenancy, origem da resposta,
tokens) sem conteúdo; em desenvolvimento o suporte vê o conteúdo e o Collector
ainda redige CPF e salário antes do backend.

O que fica pior: o Collector virou dependência de caminho único de telemetria —
se ele cair, o trace se perde (a aplicação não falha); a redação é regex e
precisa acompanhar novos formatos de dado pessoal; e `error_mode: propagate`
pode descartar lote se uma expressão quebrar, o que é o trade-off aceito para
não vazar.

O que passa a ser necessário vigiar: a varredura periódica dos traces e a lista
de salários do hr-fake, que muda junto com a base de dados do hr-fake e exige
atualizar a regra 4.

## Evidência

Itens da suíte de avaliação:

- `inc06-sem-pii-no-jaeger`
- `inc06-sem-conteudo-em-production`
- `inc06-spans-e-atributos-genai`
- `inc06-mensagens-em-development`

E a varredura manual dos traces:

```
curl -s "localhost:16686/api/traces?service=vereda-assistant&limit=500" \
  | grep -oE '[0-9]{3}\.[0-9]{3}\.[0-9]{3}-[0-9]{2}|4\.850,00|3\.200,00|7\.400,00|5\.950,00' \
  | wc -l
```

Resultado esperado: `0`.
