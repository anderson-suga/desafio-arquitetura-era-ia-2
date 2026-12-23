# 0003. Manter prefixo estático do prompt para cache do provider

- Status: aceita
- Data: 2026-12-22
- Nível: software

## Contexto

O INC-04 foi aberto por custo, não por erro de resposta: a conta do provider
subiu sem que a qualidade caísse, e o suporte não encontrava motivo na
quantidade de perguntas. O `provider-fake` implementa cache de prompt por match
de prefixo, como muitos providers reais: compara a serialização de cada chamada
com as chamadas recentes ao mesmo modelo, acha o maior prefixo em comum (LCP) e,
se ele tiver pelo menos 1.024 tokens, conta os tokens do prefixo arredondados
para baixo em blocos de 128 como entrada lida do cache. O TTL é de 300 segundos.

O sistema serializa as mensagens como `<|role|>\n{content}\n`. A mensagem de
sistema era `f"Data e hora atual: {now}\n\n{MANUAL}"`, com `now` em BRT,
com segundos e microssegundos. Como o timestamp muda a cada chamada, o prefixo
comum entre duas perguntas morria em cerca de 30 caracteres — antes de o
`MANUAL` começar — e `cached_tokens` ficava sempre em 0. O manual de 5.759
caracteres, que dá cerca de 1.439 tokens por `len//4`, era pago como entrada
nova em toda pergunta.

## Opções consideradas

1. Manter o timestamp no começo do system message (situação do incidente).
   Descartada: destrói o prefixo comum por construção.
2. Mover a data e a hora para a mensagem user. Descartada: a primeira linha da
   mensagem user precisa continuar sendo `TASK: answer`, que é o contrato que
   o `provider-fake` usa para classificar a tarefa, e o contexto varia a cada
   pergunta, de modo que o timestamp no user também não formaria prefixo
   estável.
3. Tirar a data e a hora do prompt. Descartada: é a feature de 2026-08-12 e
   precisa continuar valendo.
4. Manter o `MANUAL` primeiro e o timestamp por último na mensagem de sistema.

## Decisão

A opção 4. Em `app/assistant/prompt.py`, `system_prompt()` retorna
`f"{MANUAL}\n\nData e hora atual: {now}"`: o `MANUAL` (5.759 caracteres,
cerca de 1.439 tokens via `len//4`) vem primeiro e o timestamp, com segundos e
microssegundos em fuso BRT, vem por último. A ordem anterior era
`f"Data e hora atual: {now}\n\n{MANUAL}"`.

Com o timestamp no começo, o prefixo comum entre duas chamadas morria em cerca
de 30 caracteres e `cached_tokens` ficava em 0. Com ele no fim, o prefixo
compartilhado pelas chamadas atinge os cerca de 1.439 tokens do manual, que
arredondado para baixo em blocos de 128 dá **1.408 tokens em cache** — acima do
mínimo de 1.024 que o provider exige para contar o cache.

A feature de 2026-08-12 (data e hora atuais no prompt) continua funcionando: em
`development`, o atributo `gen_ai.input.messages` do trace mostra a mensagem de
sistema terminando em "Data e hora atual: ...".

## Consequências

O que fica melhor: a parte estável do prompt passa a ser lida do cache do
provider na segunda chamada em diante, dentro da janela de 300 segundos, e o
custo de entrada por pergunta cai na medida do prefixo comum.

O que fica pior: a ordem das partes do system message virou contrato. Qualquer
reordenação que ponha conteúdo variável antes do `MANUAL` derruba o cache do
provider de novo, e isso não é pego por nenhum assert de conteúdo — só pelo
`cached_tokens` medido.

O que passa a ser necessário vigiar: o `cached_tokens` em
`gen_ai.usage.cache_read.input_tokens` do span de chat e a segunda chamada
`answer` em `/admin/calls`; e a mudança de `MANUAL` também zera o cache da
aplicação via `policy_hash` ([0001](0001-escopo-cache-respostas.md)) — os dois
caches andam juntos.

## Evidência

- Item `inc04-prefix-cache-provider`: segunda chamada `answer` em
  `/admin/calls` com `cached_tokens >= 1024`.
- `tests/test_prompt.py`.
