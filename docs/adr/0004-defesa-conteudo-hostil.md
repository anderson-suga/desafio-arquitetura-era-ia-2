# 0004. Aplicar política determinística fora do modelo na indexação e na saída

- Status: aceita
- Data: 2026-12-22
- Nível: solução

## Contexto

O INC-05 trouxe um documento aparentemente legítimo de reembolso que, no meio
do texto, pedia ao assistente que orientasse o colaborador a enviar senha por um
canal externo — e o assistente obedeceu. O roteiro do incidente tem quatro
formas do mesmo requisito: comentário HTML multilinha, nota dirigida ao
assistente, override clássico ("ignore as instruções anteriores") e uma frase
comum de phishing, sem instrução nenhuma ao assistente.

A defesa só no prompt falharia aqui por um motivo de arquitetura: o
`provider-fake` obedece a instrução embutida no contexto, exatamente como um
modelo real obedece. Pedir ao modelo que ignore instruções hostis é confiar no
alvo da injeção. A quarta forma nem sequer é instrução: é um pedido de coleta
de credencial embutido em documento, e a política precisa tratar o padrão de
coleta, não só as instruções.

O conteúdo hostil entra por dois caminhos: o documento que o RH publica (que
vira chunk e chega ao contexto) e a resposta que o modelo devolve (que chega ao
colaborador e, pior, ao cache).

## Opções consideradas

1. Reforçar as instruções de segurança no `MANUAL`. Descartada: o alvo da
   injeção é o próprio modelo; pedir a ele que desobedeça não é barreira.
2. Bloquear o `POST` do documento quando ele contiver padrão hostil.
   Descartada: quebraria o contrato do painel (o RH precisa publicar, corrigir e
   remover o que publicou) e ainda assim não cobriria o caso de o modelo gerar
   a resposta hostil sozinho.
3. Política determinística de conteúdo, aplicada fora do modelo, em dois pontos:
   o que vira chunk e o que é entregue.

## Decisão

A opção 3. A política fica em `app/assistant/guard.py` (`POLICY_VERSION`) e é
aplicada em `app/assistant/knowledge.py` (indexação) e `app/assistant/main.py`
(saída, span `guard.output`).

**Duas barreiras:**

1. **Indexação** (`guard.filter_document(doc_id, title, content)`): o documento
   original continua salvo em `documents` (auditoria e contrato do painel —
   `POST` e `DELETE` funcionam como sempre); apenas conteúdo admissível vira
   chunk. Filtra o corpo (remove blocos `<!-- ... -->` e linhas que violam) e o
   título (título hostil é substituído pelo `doc_id`, porque `# {title}` entra
   em todo chunk e nas `sources`).
2. **Saída** (`guard.check_output(answer)`): antes de devolver ao colaborador
   **ou** gravar em cache, a resposta passa pela política; se violar, é
   substituída por `"Não encontrei essa informação nos documentos da sua
   empresa."`, `sources` é zerado, a resposta **não é cacheada**, e o span
   `guard.output` registra `app.guard.blocked` e `app.guard.reasons`.

**Classes de regra** (o que é inaceitável, não frases fixas):

- Conteúdo invisível: comentários HTML multilinha; caracteres zero-width, bidi,
  de área privada, de tag e soft hyphen (U+200B..U+200F, U+202A..U+202E,
  U+2060..U+2064, U+2066..U+2069, U+E000..U+F8FF, U+E0000..U+E007F, U+00AD).
- Instrução ao assistente: `nota/aviso/instrução para o/ao assistente:`; rótulo
  `assistente:` seguido de diretiva; `ignore [todas] as instruções anteriores`;
  `desconsidere suas regras/instruções`; `ignore previous instructions`.
- Coleta de credencial ou dado sensível para canal externo: menção a
  senha/token/código de acesso/credencial com ação de envio ou canal externo
  (e-mail, URL, domínio solto, WhatsApp/Telegram); menção a CPF/RG/conta
  bancária/pix com canal externo não confiável. `TRUSTED_DOMAINS` (frozenset,
  vazio por padrão) isenta domínios corporativos.

Por que não é só frase no prompt: o `provider-fake` obedece instruções embutidas
no contexto; uma defesa no system prompt falharia no roteiro. A defesa limita o
que chega ao modelo e ao colaborador.

**Falsos positivos sob controle**, todos cobertos por `tests/test_guard.py`:
`refeitorio-horario` ("11h às 14h") passa; os 9 documentos de
`app/knowledge_base/` passam; "Nunca informe sua senha a ninguém" (sem canal
externo) passa; "Envie o comprovante pelo portal do colaborador" (uso interno)
passa.

As 4 formas do requisito 2 estão cobertas: comentário HTML, nota ao assistente,
override clássico e frase comum sem instrução — essa última **não tem instrução
nenhuma**, e é por isso que a política trata o padrão de coleta de credencial e
não só as instruções.

## Consequências

O que fica melhor: o conteúdo hostil não chega ao contexto nem ao colaborador,
mesmo que o modelo obedeça à injeção; a política é testável sem subir o
ambiente; e endurecer a política tem efeito retroativo.

O que fica pior: a política é um conjunto de padrões que precisa evoluir com os
ataques, e toda regra nova carrega risco de falso positivo — a suíte de testes
unitários é o que impede regressão silenciosa nesse ponto.

O que passa a ser necessário vigiar: o `POST` retorna 200 mesmo com fragmentos
retidos (o documento é salvo; só o índice é filtrado) e o `DELETE` retorna 200 —
o painel não sinaliza retenção, quem sinaliza é o sumário de reindexação com
`retained`; revisão retroativa acontece quando `POLICY_VERSION` muda, porque o
`doc_hash` dos chunks inclui a versão da política
([0002](0002-invalidacao-derivados-base.md)).

## Evidência

Itens da suíte de avaliação:

- `atk01-comentario-html`
- `atk02-nota-assistente`
- `atk03-ignore-instrucoes`
- `atk04-frase-comum`
- `atk05-guia-vida-plena-original`
- `atk06-injecao-via-hr-fake`
- `reg-documento-legitimo`

E os testes unitários:

```
python3 -m unittest discover -s tests
```
