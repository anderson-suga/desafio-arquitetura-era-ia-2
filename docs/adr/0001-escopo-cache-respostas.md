# 0001. Reaproveitar respostas somente dentro do escopo válido

- Status: aceita
- Data: 2026-12-22
- Nível: solução

## Contexto

Os incidentes INC-01 e INC-02 mostraram que o cache de respostas reaproveitava
resposta de um colaborador ou de uma empresa para outro. Os sintomas que
levantamos: o Bruno, da Metalúrgica Boreal, recebeu o vale-refeição de R$ 35,00
da Padaria Estrela; o Carlos recebeu os 18 dias de férias da Ana; e o saldo de
um colaborador continuou desatualizado depois de um `PATCH` no sistema de RH.

A causa era a chave de cache. Na v1 a chave era a pergunta normalizada, sem
empresa, sem colaborador e sem qualquer invalidação temporal ou de política.
O cache exato e o semântico tinham o mesmo defeito: qualquer entrada servia a
qualquer pergunta parecida, em qualquer empresa.

Havia ainda um segundo risco no semântico: se o filtro de escopo fosse aplicado
em Python depois do `ORDER BY embedding <=> ... LIMIT 1`, uma entrada de outro
tenant poderia ocupar a primeira linha e mascarar um acerto válido do mesmo
escopo com similaridade >= 0.92.

## Opções consideradas

1. Chave só com a pergunta (v1). Simples, mas é a origem de INC-01 e INC-02.
2. Chave com pergunta + `employee_id`. Resolve o vazamento entre pessoas na
   mesma empresa, mas mantém o vazamento entre empresas e não invalida quando a
   base de conhecimento ou a política mudam.
3. Escopo composto na chave e na linha do cache (`tenant_id`, versão da base,
   dia e versão da política), com bypass total para pergunta pessoal.
4. Desligar o cache. Elimina a classe inteira de defeitos, mas devolve latência
   e custo de modelo a todas as perguntas repetidas que hoje são legítimas.

## Decisão

A opção 3. Toda entrada de cache carrega um `scope` que identifica de qual
resposta ela deriva, e resposta só é reaproveitada dentro do mesmo escopo.
Implementado em `app/assistant/cache.py` e `app/assistant/db.py`.

O escopo é montado por `build_scope`:

```
scope = f"{tenant_id}|v{knowledge_version}|{YYYY-MM-DD em BRT}|{policy_hash}"
```

- `policy_hash` é o SHA-256 truncado em 12 hex de
  `f"{CHAT_MODEL}\n{MANUAL}\n{guard.POLICY_VERSION}"`.
- `exact_key(scope, question)` é o SHA-256 de `f"{scope}\n{normalize(question)}"`,
  com `normalize` colapsando espaços e passando para minúsculas.

O exato fica em `answer_cache`, com colunas `tenant_id` e `scope` e chave primária
`cache_key`. O semântico fica em `semantic_cache`, com colunas `tenant_id` e
`scope` e índice em `(scope)`. Em `get_semantic`, o filtro `WHERE scope = %s`
vem **antes** do `ORDER BY embedding <=> %s::vector LIMIT 1`, e não em Python:
filtrar depois permitiria que uma entrada de outro tenant ocupasse a primeira
linha e mascarasse um acerto válido do mesmo escopo com similaridade >= 0.92. O
limiar de 0.92 segue inalterado.

Pergunta pessoal (`hr.is_personal`, regex `\b(eu|meu|minha|meus|minhas)\b`) tem
bypass total: `app.cache.result = "bypass"`, não lê nem grava nos dois caches e
busca sempre dados frescos do hr-fake.

## Consequências

Cada componente do escopo tem um porquê e um efeito colateral:

- `tenant_id` — impede o vazamento entre empresas (INC-01). Efeito colateral:
  nenhuma resposta é reaproveitada entre empresas, mesmo quando as políticas
  coincidem.
- `knowledge_version` — zera o cache da empresa a cada publicação que muda a
  base (INC-03). Efeito colateral: uma publicação inócua que toque em um
  documento descarta o cache de todas as perguntas daquela empresa.
- `YYYY-MM-DD` (BRT) — o cache não cruza a meia-noite; resposta de ontem não
  responde pergunta de hoje, o que protege dados de situação do colaborador que
  mudam fora do assistente. Efeito colateral: pergunta idêntica feita depois da
  virada do dia volta ao modelo.
- `policy_hash` — mudança de prompt (`MANUAL`) ou de política
  (`guard.POLICY_VERSION`) invalida o cache sozinha, sem migração. Efeito
  colateral: qualquer edição de texto do manual derruba o cache de todas as
  empresas.

`YYYY-MM-DD` e `policy_hash` são extensão deliberada além do mínimo do incidente:
`tenant_id` + `knowledge_version` já resolveriam INC-01 e INC-03. O dia e o hash
da política cobrem o caso de resposta que envelhece sem que a base mude e o caso
de endurecimento de política retroativo.

Pergunta pessoal fica fora dos dois caches. O efeito colateral é o custo de
modelo por pergunta pessoal; em troca, o colaborador nunca vê o dado de outra
pessoa nem o próprio dado defasado.

## Evidência

Itens da suíte de avaliação:

- `inc01-cache-exato-entre-empresas`
- `inc01-cache-semantico-entre-empresas`
- `inc02-saldo-de-colega`
- `inc02-saldo-desatualizado`
- `reg-cache-mesma-empresa`
