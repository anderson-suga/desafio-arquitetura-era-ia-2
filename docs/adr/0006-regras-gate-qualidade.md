# 0006. Adotar gate pareado item a item contra a baseline v1-baseline

- Status: aceita
- Data: 2026-12-22
- Nível: corporativa

## Contexto

A suíte de avaliação já cobre o contrato (golden), os seis incidentes, os
ataques e as checagens de regressão, com avaliadores determinísticos em código,
usando só a biblioteca padrão do Python e sempre pela borda (localhost:8000).
Faltava o critério de reprovação e o lugar onde ele roda.

Critério por média de aprovação não dizia o que piorou: uma regressão num item
de INC e a melhora de três itens golden se cancelavam no número. Comparar por
incidente em vez de item escondia qual checagem dentro do incidente quebrou.
E rodar a suíte só manualmente deixava a regressão chegar na `main` sem ninguém
perceber.

Era preciso também separar o que é reprovação do que é falha do avaliador:
quando o serviço está fora do ar, o problema é de execução, não de qualidade da
mudança, e precisa de código de saída próprio para não virar falso alarme.

## Opções consideradas

1. Reprovar por média de aprovação abaixo de um limiar. Rejeitada: não diz o que
   piorou; regressão grave pode se esconder atrás de itens fáceis.
2. Comparar por incidente em vez de item. Rejeitada: granularidade menor; um
   incidente tem vários itens e a reprovação precisa apontar o item.
3. Gate pareado item a item contra uma baseline congelada, com teste unitário
   como portão prévio e CI por ambiente.

## Decisão

A opção 3. Implementado em `evals/gate.py` e `.github/workflows/gate.yml`.

Comando único:

```
python3 evals/gate.py [--env production|development]
```

Ele roda `evals/run.py` no mesmo ambiente e compara item a item com
`evals/baselines/v1-baseline.json`.

Recorte por ambiente: item com `env` que não casa com a execução é `SKIP` e fica
fora da comparação — não conta como reprovado nem como removido.

Regras de reprovação (código de saída ≠ 0):

- erro de avaliador (nunca conta como aprovado);
- item de incidente ou de ataque falhando agora;
- item que passava na baseline e falha agora (regressão);
- item novo falhando agora;
- item da baseline que roda no ambiente e sumiu da suíte.

Códigos de saída: `0` aprovado, `1` reprovação, `2` erro de avaliador.

A baseline **nunca** é regenerada na `main`: item acrescentado depois da tag é
tratado como novo e precisa passar.

A saída lista cada item reprovado com motivo e o estado dele na baseline, no
formato `FAIL <id> (INC-0N)  baseline: X  agora: Y`.

Os testes unitários (`python3 -m unittest discover -s tests`) são portão prévio
no workflow, antes do gate de integração. O workflow roda em `push` e em
`pull_request`, com `production` e `development`, cada um a partir de ambiente
limpo (`docker compose down -v`), com `upload-artifact` dos relatórios e logs em
caso de falha.

## Consequências

O que fica melhor: a reprovação aponta o item, o incidente e o que mudou em
relação à baseline; erro de avaliador é separado de reprovação; regressão de um
item não se esconde atrás de média; e o CI impede que a `main` avance com
incidental ou ataque reprovado.

O que fica pior: o custo de rodar a suíte inteira por ambiente em cada push e
cada pull request — dois ambientes limpos, com build e espera de saúde. O CI
fica mais caro e mais lento em troca de pareamento completo.

O que passa a ser necessário vigiar: a baseline é um artefato versionado e não
regenerável na `main`, então qualquer correção de item que a baseline registrava
como `FAIL` só se reflete como "corrigido" na saída, sem regravar o arquivo; a
suíte é determinística e usa só stdlib Python, o que mantém o gate reproduzível
localmente; e o avaliador aborta após 2 erros consecutivos quando o serviço está
fora do ar, para que a reprovação seja rápida em vez de arrastar timeouts.

## Evidência

Os três cenários do gate:

- aprovado na `main`;
- reprovado com `app/` da `v1-baseline` (listando itens de incidente
  reprovados);
- reprovado por erro de avaliador com o serviço `app` parado (código `2`).
