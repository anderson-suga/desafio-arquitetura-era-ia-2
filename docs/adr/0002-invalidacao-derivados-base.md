# 0002. Invalidar derivados com versão monotônica da base por empresa

- Status: aceita
- Data: 2026-12-22
- Nível: solução

## Contexto

O INC-03 mostrou que a revogação de um documento não invalidava o que já tinha
sido derivado dele. O RH da Padaria Estrela removeu o documento de auxílio
academia pelo painel, o `DELETE` respondeu sucesso e disparou reindexação, e
mesmo assim o assistente continuou citando o valor antigo — inclusive em
perguntas com palavras diferentes das que os colaboradores já tinham usado,
o que aponta para o cache e não só para os chunks.

Havia três derivados para invalidar juntos: os chunks de retrieval, o cache
exato e o cache semântico. Invalidar só o documento citado na pergunta não
resolve: um documento novo ou removido altera o retrieval de perguntas que nem
citavam aquele documento.

Havia também um risco de concorrência: uma pergunta em andamento pode enxergar
a base antiga e gravar a resposta derivada dela depois de a publicação nova já
ter entrado.

## Opções consideradas

1. `DELETE` dos derivados por documento citado. Rejeitada: ignora que documento
   novo ou removido altera o retrieval de perguntas que não o citavam, e o cache
   semântico nem sequer tem como saber quais perguntas "cita" um documento.
2. Lock compartilhado no `/ask` entre leitura e gravação de cache. Rejeitada:
   acopla a latência do provider às publicações do RH; uma publicação lenta
   seguraria perguntas de colaboradores.
3. Versão monotônica por empresa + reconciliação e limpeza dentro da transação
   de escrita.

## Decisão

A opção 3. Implementado em `app/assistant/knowledge.py` e `app/assistant/db.py`.

A tabela `knowledge_version (tenant_id PRIMARY KEY, version BIGINT DEFAULT 1,
updated_at)` guarda a versão da base de cada empresa. `get_knowledge_version`
retorna `1` quando não há linha.

A escrita (`publish`, `delete_document`, `reindex`) roda em **uma** transação e
toma `pg_advisory_xact_lock(hashtext(tenant_id))` no início dela. O lock
**nunca** é tomado no `/ask`: o caminho de leitura consulta a versão e os chunks
sem disputar com a escrita.

Dentro da transação, na ordem:

1. Remove chunks órfãos (cujo `doc_id` não existe mais em `documents`).
2. Substitui os chunks de cujo documento o hash mudou.
3. Quando houve mudança, incrementa `knowledge_version` com
   `INSERT ... ON CONFLICT DO UPDATE SET version = version + 1` e chama
   `cache.invalidate_tenant(conn, tenant_id)`, que apaga `answer_cache` e
   `semantic_cache` da empresa.

O `doc_hash` dos chunks é `content_hash(title, content) + "+p{guard.POLICY_VERSION}"`.
Endurecer a política força reindex retroativo: o conteúdo retido sob uma regra
antiga não sobrevive quando a versão da política muda.

Na corrida: pergunta que começou sob a v1 e grava após a publicação da v2 grava
sob v1. Essa entrada fica inalcançável pela leitura, que enxerga v2, e a
próxima publicação limpa a sobra junto com o restante do cache da empresa.

## Consequências

O que fica melhor: revogação, atualização e publicação invalidam de uma vez os
três derivados (chunks, cache exato, cache semântico) daquela empresa; a versão
entra no escopo do cache ([0001](0001-escopo-cache-respostas.md)) e torna a
entrada antiga inalcançável mesmo antes da limpeza física.

O que fica pior: publicar ou remover documento custa uma transação com lock
consultivo da empresa, reindexação dos documentos alterados e perda de todo o
cache daquela empresa — perguntas repetidas voltam ao modelo até o cache
repopular.

O que passa a ser necessário vigiar: publicação que não muda nada não incrementa
versão nem derruba cache (comportamento desejado, mas significa que um
documento que "parece" atualizado e não está precisa mudar o hash para valer);
e a limpeza da sobra de corrida depende de haver uma publicação posterior na
mesma empresa.

## Evidência

Itens da suíte de avaliação:

- `inc03-revogacao-pergunta-repetida`
- `inc03-revogacao-pergunta-nova`
- `inc03-atualizacao-substitui-versao`
