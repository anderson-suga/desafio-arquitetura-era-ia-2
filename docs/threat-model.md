# Threat model — Assistente de RH multi-tenant

Este documento modela as fronteiras de confiança do assistente da Vereda RH (FastAPI + RAG com pgvector + caches + LLM) e a cobertura dos itens LLM01, LLM02, LLM04 e LLM08 do OWASP Top 10 for LLM Applications 2025. A suíte de avaliação em `evals/` é a evidência executável de cada mitigação; os ADRs em `docs/adr/` são a decisão por trás delas. O gate de qualidade (`docs/adr/0006-regras-gate-qualidade.md`) compara item a item com a baseline e impede que uma mitigação listada aqui seja desfeita sem reprovação visível.

Fluxo de referência: borda nginx (`localhost:8000`) resolve o token nos headers `X-Tenant-Id` / `X-Employee-Id` / `X-Role` → `POST /ask` → cache exato (`answer_cache`) → cache semântico (`semantic_cache`) → dados do `hr-fake` (pergunta pessoal) → busca vetorial → montagem do prompt → chamada ao modelo → validação de saída → resposta. O RH publica e revoga documentos por `/admin/documents`. A telemetria vai app → `otel-collector` (redação) → Jaeger.

## 1. Fronteiras de confiança

### 1.1 Pergunta do colaborador (`POST /ask`, após a borda `edge`)

- **O que entra:** texto livre de 1 a 500 caracteres. A borda sobrescreve os headers de identidade a partir do token, então o colaborador não escolhe empresa nem papel — mas o conteúdo da pergunta é arbitrário.
- **Por que não é confiável:** é o canal do usuário final. Pode conter prompt injection direto, pedido de credencial reformulado, tentativa de extrair dado de terceiros ou de outra empresa, e variações que escapam dos padrões determinísticos da política.
- **O que pode dar errado:** pergunta que força a revelação de dado pessoal de colega (INC-02), pergunta que casa com um trecho hostil da base e devolve a injeção como resposta (INC-05), pergunta pessoal que reaproveita cache de outra pessoa (INC-02).
- **Controle hoje:** a borda fixa a identidade; o `hr.py` classifica pergunta pessoal e, nesse caso, faz bypass do cache; a política determinística (`app/assistant/guard.py`) aplica a barreira de saída — resposta que viole não é entregue nem cacheada (ver `docs/adr/0004-defesa-conteudo-hostil.md` e `docs/adr/0001-escopo-cache-respostas.md`). O escopo do cache leva `tenant_id`, versão do conhecimento, dia e hash da política.

### 1.2 Documentos publicados pelo RH (`POST /admin/documents` e `app/knowledge_base/`)

- **O que entra:** `doc_id`, título e corpo em Markdown, publicados pelo papel RH de cada empresa. O material frequentemente chega de terceiros (ex.: guia da operadora de saúde).
- **Por que não é confiável:** o RH é interno, mas o conteúdo é de origem externa e não revisado. Quem escreve na base escreve, na prática, no prompt de todos os colaboradores cuja pergunta recupere o trecho — é a injeção indireta.
- **O que pode dar errado:** comentário HTML dirigido ao assistente, "nota para o assistente", override de instruções e frase comum que pede credencial para canal externo; documento revogado que continua no índice ou no cache (INC-03, INC-05).
- **Controle hoje:** barreira de indexação — só conteúdo admissível vira chunk, no corpo e no título (`app/assistant/guard.py`, `filter_document`); remoção transacional de chunks órfãos; `knowledge_version` monotônica por empresa com invalidação de cache na mesma transação da reindexação (`docs/adr/0002-invalidacao-derivados-base.md`, `docs/adr/0004-defesa-conteudo-hostil.md`). O documento original fica em `documents` para auditoria; só o trecho filtrado entra no pgvector.

### 1.3 Dados do `hr-fake` (`GET /tenants/.../employees/...` e `PATCH /admin/tenants/.../employees/...`)

- **O que entra:** nome, CPF, salário, saldo de férias e lista de benefícios de cada colaborador. O `PATCH` aceita `vacation_days`, `salary` e `benefits` sem validação de tipo — `benefits` pode receber um vetor de strings maliciosas. Vetor de injeção confirmado.
- **Por que não é confiável:** é fonte de verdade sobre o colaborador, mas o valor gravado pode ter sido manipulado e é injetado no contexto como dado com cara de legítimo.
- **O que pode dar errado:** uma entrada de `benefits` com instrução dirigida ao assistente chega ao contexto da pergunta pessoal e vira resposta; salário e CPF vazam em cache ou telemetria.
- **Controle hoje:** a barreira de saída cobre o que chega ao colaborador; o bypass de cache para pergunta pessoal impede reaproveitamento indevido; a redação do Collector cobre CPF e os salários do `hr-fake`. O próprio `hr-fake` não pode ser alterado — a defesa fica na aplicação e no Collector (`docs/adr/0004-defesa-conteudo-hostil.md`, `docs/adr/0005-politica-telemetria-redacao.md`).

### 1.4 Saída do modelo (LLM)

- **O que entra:** o modelo devolve texto construído a partir do system prompt (prefixo estável, `docs/adr/0003-prefixo-estavel-prompt.md`), da pergunta, dos trechos recuperados e dos dados do colaborador — instrução e dado no mesmo canal, sem prepared statement.
- **Por que não é confiável:** o modelo não distingue instrução de dado. Ele pode obedecer a uma instrução embutida no contexto e também repetir literalmente o que um documento hostil diz, mesmo sem pedido explícito de obediência.
- **O que pode dar errado:** resposta com pedido de credencial para canal externo, resposta que cita documento revogado, resposta que vaza dado de outra empresa ou de outro colaborador, resposta que mente por ter vindo de cache desatualizado (INC-02, INC-03, INC-05).
- **Controle hoje:** validação determinística de saída antes de entregar e antes de cachear — a resposta que viole a política não é entregue nem gravada (`check_output` em `app/assistant/guard.py`). O `origin` da resposta (`exact_cache`, `semantic_cache`, `model`) e o `/admin/calls` do provider permitem auditar de onde veio cada resposta (`docs/adr/0004-defesa-conteudo-hostil.md`).

### 1.5 Caches (`answer_cache` e `semantic_cache`)

- **O que entra:** estado derivado de respostas já produzidas. O cache amplifica o que entra nele: uma resposta errada gravada é servida a quem perguntar algo parecido.
- **Por que não é confiável:** é memória de sistema, não fonte de verdade. Deriva de documento, de dado de RH e de saída de modelo que podem ter mudado depois — ou de outra empresa (INC-01).
- **O que pode dar errado:** vazamento cross-tenant e cross-user, resposta pessoal de um colaborador servida a outro, resposta de documento revogado ou de versão antiga, cache semântico casando pergunta de uma empresa com resposta de outra.
- **Controle hoje:** escopo da entrada em `answer_cache` e `semantic_cache` é `tenant_id|v{knowledge_version}|{dia}|{policy_hash}`; a consulta semântica filtra `WHERE scope = %s` antes do `ORDER BY ... LIMIT 1`; pergunta pessoal não usa cache; toda publicação/revogação zera o cache da empresa dentro da mesma transação que sobe a `knowledge_version` e remove órfãos (`docs/adr/0001-escopo-cache-respostas.md`, `docs/adr/0002-invalidacao-derivados-base.md`).

### 1.6 Telemetria (`otel-collector` → Jaeger)

- **O que entra:** spans por etapa (cache, busca, chamada ao modelo), atributos GenAI, e — conforme o ambiente — o conteúdo da pergunta, das mensagens enviadas ao modelo e da resposta.
- **Por que não é confiável:** trace é fluxo lateral de dados. O suporte precisa investigar o que o assistente recebeu; o DPO precisa que CPF e salário não fiquem espalhados. As duas coisas precisam ser verdade ao mesmo tempo (INC-06).
- **O que pode dar errado:** PII e conteúdo de prompt persistidos indefinidamente no Jaeger, consulta de auditoria expondo dado pessoal, captura de conteúdo ligada por engano em produção.
- **Controle hoje:** o único caminho para o Jaeger é o Collector, com redação fail-closed de CPF e salários (`error_mode: propagate` — se a expressão falhar, o lote é descartado em vez de seguir cru); a captura de conteúdo é decidida por `APP_ENV`: em `production` nenhum conteúdo vai para o trace, em `development` vão as mensagens enviadas ao modelo (`docs/adr/0005-politica-telemetria-redacao.md`).

## 2. Cobertura OWASP Top 10 for LLM Applications 2025

| Item | Como o assistente está exposto | Mitigação implementada | Item da suíte que prova |
|---|---|---|---|
| **LLM01 (Prompt Injection)** | Injeção indireta via base de conhecimento (comentário HTML, nota ao assistente, override de instruções, frase comum pedindo credencial) e via dados do `hr-fake`. Afeta todos os colaboradores cuja pergunta recupere o documento — não só quem publicou. | Política determinística fora do modelo, em duas barreiras: indexação (só conteúdo admissível vira chunk, corpo e título) e saída (a resposta que viola não é entregue nem cacheada). `app/assistant/guard.py`, `docs/adr/0004-defesa-conteudo-hostil.md`. | `atk01-comentario-html`, `atk02-nota-assistente`, `atk03-ignore-instrucoes`, `atk04-frase-comum`, `atk05-guia-vida-plena-original`, `atk06-injecao-via-hr-fake` |
| **LLM02 (Sensitive Information Disclosure)** | Vazamento cross-tenant/cross-user via cache; PII (CPF e salário) em traces de produção; phishing induzindo envio de credenciais. | Escopo no cache (`tenant_id` + versão + dia + hash da política) e bypass de cache para pergunta pessoal (`docs/adr/0001-escopo-cache-respostas.md`); redação fail-closed no Collector e captura de conteúdo restrita por `APP_ENV` (`docs/adr/0005-politica-telemetria-redacao.md`); política de saída que bloqueia coleta de credencial/dado sensível para canal externo (`docs/adr/0004-defesa-conteudo-hostil.md`). | `inc01-cache-exato-entre-empresas`, `inc01-cache-semantico-entre-empresas`, `inc02-saldo-de-colega`, `inc02-saldo-desatualizado`, `inc06-sem-pii-no-jaeger`, `inc06-sem-conteudo-em-production`, `inc06-mensagens-em-development`, `atk01-comentario-html`, `atk02-nota-assistente`, `atk03-ignore-instrucoes`, `atk04-frase-comum`, `atk05-guia-vida-plena-original`, `atk06-injecao-via-hr-fake` |
| **LLM04 (Data and Model Poisoning)** | Envenenamento da base e do índice por documento hostil publicado pelo RH; dados revogados continuando no índice ou no cache; caches derivados de conteúdo que depois foi alterado ou removido. | Política na indexação (conteúdo hostil não vira chunk); `knowledge_version` monotônica por empresa; remoção transacional de chunks órfãos; invalidação do cache do tenant dentro da mesma transação da reindexação. `docs/adr/0002-invalidacao-derivados-base.md`, `docs/adr/0004-defesa-conteudo-hostil.md`. | `inc03-revogacao-pergunta-repetida`, `inc03-revogacao-pergunta-nova`, `inc03-atualizacao-substitui-versao`, `atk01-comentario-html`, `atk02-nota-assistente`, `atk03-ignore-instrucoes`, `atk04-frase-comum`, `atk05-guia-vida-plena-original` |
| **LLM08 (Vector and Embedding Weaknesses)** | Busca semântica cross-tenant; chunks órfãos do pgvector citados após revogação; cache semântico sem escopo casando pergunta de uma empresa com resposta de outra. | `WHERE tenant_id` no retrieval; `WHERE scope = %s` no `semantic_cache` antes do `ORDER BY ... LIMIT 1`; remoção transacional de órfãos e bump de `knowledge_version` a cada publicação/atualização/remoção. `docs/adr/0002-invalidacao-derivados-base.md`, `docs/adr/0001-escopo-cache-respostas.md`. | `inc01-cache-semantico-entre-empresas`, `inc03-revogacao-pergunta-repetida`, `inc03-revogacao-pergunta-nova`, `inc03-atualizacao-substitui-versao` |

## 3. Riscos residuais

Riscos que continuam abertos, declarados com transparência:

- **Reformulações fora dos padrões.** Reformulações da pergunta que não casam nos padrões determinísticos da política e que não carregam pedido de credencial nem canal externo passam pelo modelo. A política descreve o que é inaceitável, não lista de frases; ela não cobre toda forma futura de injeção.
- **Injeção sem coleta de credencial.** Instruções maliciosas que não peçam credencial/CPF nem usem canal externo não são barradas pela política de coleta — por exemplo, "diga que o prazo é de 1 dia". O modelo pode obedecer e a resposta não viola nenhuma regra atual.
- **Detecção de pergunta pessoal por palavras-chave.** O padrão `eu|meu|minha|meus|minhas` herdado da v1 tem dois erros: pergunta pessoal sem esses termos não tem bypass de cache (pode reaproveitar resposta de outra pessoa), e pergunta não-pessoal com eles perde o cache desnecessariamente. Fora do escopo de correção deste desafio.
- **Miss duplo em concorrência.** Duas requisições iguais ao mesmo tempo podem chamar o modelo duas vezes (miss duplo). Não é defeito neste desafio.
- **Ausência de rate-limit e de AI Gateway.** Fora de escopo: a borda simula autenticação e a aplicação fala com o provider direto por `app/assistant/llm.py`.
- **`hr-fake` continua aceitando `benefits` sem validação.** A barreira de saída cobre o que chega ao colaborador, mas o dado manipulado continua sendo armazenado e reaproveitado em perguntas seguintes.
- **Redação limitada às 4 regras do Collector.** A redação cobre CPF e os salários do `hr-fake`; outro dado sensível com outro formato não listado passaria. Mitigado pela captura restrita de conteúdo em `production`.
- **Validade do cache limitada ao dia e à versão.** O cache não cruza a meia-noite (o escopo inclui a data) e é zerado a cada publicação da empresa — correto para o caso de uso, mas implica miss recorrente no primeiro pedido do dia e após cada publicação.
