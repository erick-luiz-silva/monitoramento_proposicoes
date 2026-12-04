# Inclusão de proposições do Senado no /legislativo — desenho

Data: 04/12/2026. Aprovações do Erick: casa escolhida = único lugar de busca (opção 1); resolução no n8n com um ramo por casa (abordagem A).

## Por quê

Em 03/12/2026 a Ana pediu o PL 2613/2026 na aba Inclusão e o pedido falhou com "Não existe PL 2613/2026 na Câmara". É um projeto do Senado (proíbe o abate de jumento, id `1009053907`), que inclusive já está monitorado. A inclusão foi construída só para a Câmara (PRD, RF08: "Casa Senado fica explicitamente indisponível para inclusão até sua integração"; fase 6 do roteiro do Senado). Esta é essa fase 6.

A escolha da casa também resolve um risco silencioso: o mesmo número existe nas duas casas com projetos diferentes (o PL 2613/2026 da Câmara não existe, mas há REQ/RIC 2613/2026). Sem casa explícita, um pedido do Senado pode resolver para um homônimo da Câmara.

## Objetivos

- Quem inclui escolhe **Câmara** ou **Senado** (obrigatório) e informa a identificação (`PL 2613/2026`) ou um link oficial **daquela casa**.
- O sistema procura **só** na casa escolhida. Não achou: falha permanente com mensagem clara, como hoje na Câmara (incluindo "com esse número existem: …").
- Proposição do Senado já monitorada é tratada como hoje na Câmara: o app aponta onde ela está (fila, NÃO, histórico, carteira), sem pedido novo.
- Proposição do Senado nova entra em `silver.proposicao_acompanhada` (origem `sistema`), é carregada pelo `modo=inclusao` e concluída com SIM em nome de quem pediu, igual à Câmara.

## Não objetivos

- Não procurar na outra casa quando não achar (opção 2, recusada).
- Não mudar qual versão aparece como principal num projeto que tramita nas duas casas (opção 3, recusada). Agrupamento e vínculos continuam como estão.
- Não criar vínculo manual Câmara × Senado pela inclusão.
- Não mexer na carga diária do Senado: ela já recarrega todo dia as acompanhadas do Senado (`extract_senado.carregar_acompanhadas_sf`).

## Anti-objetivos

- Um pedido escolhido como Senado nunca pode chegar à API da Câmara, e vice-versa (nem no n8n, nem no `pipeline_inclusao.py`).
- A inclusão da Câmara não pode piorar: mesmas mensagens, mesmo ciclo, pedidos antigos (`CD:...`) continuam válidos.
- O app continua sem buscar URL nenhuma fornecida pela pessoa: o link só é analisado como texto.

## Restrições

- Ciclo do pedido do PRD (RF08) intocado: solicitada → localizando → carregando → concluída / falhou, com as mesmas regras de tentativa, expiração e deduplicação.
- API do Senado: `https://legis.senado.leg.br/dadosabertos/processo` (a `/materia` está depreciada). 503 intermitentes → falha **temporária**, com nova tentativa. O runner do Actions e o n8n Cloud não precisam forçar TLS 1.2 (o WSL precisa: `SENADO_TLS12=1`).
- Chave do Senado no banco = `1_000_000_000 + id do processo` (`config.chave_senado`).
- A homologação está fora do ar desde 23/11; testes de SQL no Postgres local (`tests/test_sql_local.py`), sem passos de produção sem "pode" do Erick.
- O n8n Cloud voltou a rodar cron e webhook (conferido em 04/12: execuções de 15 em 15 min, modo trigger). A verificação pode contar com o webhook do app e o cron; desligar os crons/contorno do Hermes é assunto separado.
- O rascunho atual do n8n `s5VeGvhDIwKaPPuZ` tem uma mudança não publicada (cron de 15 → 60 min). Preservar; publicar só com o Erick.
- Deploy da plataforma: merge na org não publica sozinho; sincronizar o espelho (`git push origin abcs-data/main:refs/heads/main`).

## Abordagens consideradas

- **A. Resolução no n8n, um ramo por casa — escolhida.** Espelha o desenho atual (fila, tentativas, mensagens) com mudanças pequenas no banco, no app, no n8n e no `pipeline_inclusao.py`.
- B. Resolução no app, na hora do pedido. Recusada: quebra a regra de o app não consultar fora, perde tentativas automáticas com os 503 do Senado e duplica lógica.
- C. Resolução no Python. Recusada: pedido ficaria "carregando" sem id e o "não existe" chegaria minutos depois; reescreve o contrato banco × n8n.

## O desenho

### 1. App (`banco-de-contatos-mailing`)

**Tela** (`app/(app)/legislativo/inclusao/formulario.tsx`):

```
Casa   (•) Câmara  ( ) Senado
Identificação ou link oficial
[ PL 1234/2025                         ] [Incluir]
```

- Seletor de duas opções, obrigatório. Padrão: Câmara (a maioria dos pedidos), decisão minha. Rótulo fixo "Identificação ou link oficial" (simplificado na revisão do plano).
- A lista de pedidos mostra a casa de cada pedido (coluna ou selo "Câmara"/"Senado").

**Normalização** (`lib/legislativo/identificacao.ts`): `normalizarIdentificacao(entrada, casa)`.
- Identificação: mesma regra de hoje → `chave_entrada = "<CASA>:<SIGLA> <n>/<ano>"`, com `CASA ∈ {CD, SF}`.
- Link da Câmara: igual a hoje, aceito só com casa = Câmara.
- Link do Senado (só com casa = Senado), hosts `www25.senado.leg.br`, `www.senado.leg.br`, `legis.senado.leg.br`:
  - matéria: `/web/atividade/materias/-/materia/<codigoMateria>` → `chave_entrada = "SF:MATERIA:<codigo>"`;
  - processo da API: `/dadosabertos/processo/<id>` → `chave_entrada = "SF:ID:<id>"`, `id_proposicao = 1e9 + id`.
- Link da casa errada → erro "Esse link é do Senado; escolha Senado" (e o inverso).
- Mesmas proteções de hoje (sem usuário/senha/porta, id numérico limitado).

**Ação** (`app/(app)/legislativo/actions.ts`, `solicitarInclusao(entrada, casa)`): valida `casa` com zod (`"CD" | "SF"`). `localizarExistente` passa a filtrar `v.casa = <casa>` (hoje fixo em `'CD'`) e, no link de matéria do Senado, não tem como localizar antes da resolução — segue para o pedido (a resolução trata "já monitorada").

### 2. Banco (`monitoramento_proposicoes`, `sql/schema_gestao.sql` e `sql/schema_contratos.sql`)

- `gestao.inclusao_manual.casa`: CHECK passa a `casa IN ('CD','SF')`. Como a tabela já existe, por `ALTER TABLE ... DROP CONSTRAINT IF EXISTS` + `ADD CONSTRAINT` idempotente (o `CREATE TABLE IF NOT EXISTS` não reaplica).
- `gestao.solicitar_inclusao`: **assinatura mantida**; a casa é derivada do prefixo de `p_chave_entrada` (`CD:`/`SF:`), prefixo desconhecido → `entrada_invalida`. Assim grants, papéis e o app antigo continuam funcionando. Decisão minha.
- `gestao.registrar_inclusao_resolvida`: aceita id da casa do pedido — CD: `0 < id < 1e9`; SF: `1e9 < id < 2e9` (sessões do Plenário, `2e9+`, nunca). Id da casa errada → `id_proposicao_invalido`. O restante (já monitorada, duplicada, acompanhada `sistema`) não muda.
- `contrato.vw_inclusao` já expõe `casa`; nada a mudar. `concluir_inclusoes` já funciona por id (usa `vw_versao`/`api_cache.vw_monitoramento`).
- Testes em `tests/test_sql_local.py`: pedido SF ponta a ponta (solicitar → reivindicar → registrar SF → carregando → concluir com SIM), SF já monitorada conclui na hora, id CD em pedido SF e vice-versa recusados, chave com prefixo inválido recusada, pedidos `CD:` antigos intactos.

### 3. Pipeline (`src/pipeline_inclusao.py`)

- Além das acompanhadas da Câmara ausentes, carrega as acompanhadas do **Senado** ausentes da bronze do Senado, reaproveitando `load_bronze_senado.carregar_processo` (ou `extract_senado._carregar`) e a transformação do Senado (`extract_senado.transformar_com_unicidade`) antes de `atualizar_api()`.
- Mesma semântica de falha de hoje: um id ruim não bloqueia os outros; só levanta se nenhuma ausente (somando as duas casas) chegou à bronze. Falha do Senado não deve impedir a Câmara do mesmo disparo, e vice-versa.
- Falha do Senado depois da bronze (p.ex. `transformar_com_unicidade()` levanta por duplicata na gold) segue o padrão do `DimDeputadoIncompleta`: guarda o erro, roda `atualizar_api()` para a Câmara chegar ao cache, e levanta no fim (job vermelho, e-mail de falha só para o mantenedor). Decisão minha.
- Continua sem registrar nada em `controle_execucao`.
- Testes em `tests/` (mockados): id SF vai só para o carregador do Senado, id CD só para o da Câmara; falha só do Senado com Câmara ok não levanta; nenhum carregado levanta.

### 4. n8n "Legislativo — inclusão" (`s5VeGvhDIwKaPPuZ`)

- Depois de "Pedido Reivindicado?", um IF pela casa (`r.casa` ou prefixo da `chave_entrada`): CD segue o caminho atual sem mudança; SF vai para:
  - **Buscar no Senado** (HTTP, `neverError`, timeout 30 s): `SF:ID:<id>` → `/processo/<id>`; `SF:MATERIA:<cod>` → `/processo?codigoMateria=<cod>`; `SF:<SIGLA> <n>/<ano>` → `/processo?numero=<n>&ano=<ano>` (traz todos os tipos; o tipo é filtrado no código, como na Câmara).
  - **Classificar Resposta do Senado** (Code): ignora substitutivos e emendas (a silver do Senado os descarta) e compara a identificação por igualdade; um resultado → `id_proposicao = 1e9 + id`; mais de um → falha permanente "Mais de uma proposição encontrada no Senado"; nenhum com a sigla mas outros tipos com o número → "Não existe X n/ano no Senado. Com esse número existem: …"; lista vazia/404 → "Não encontrada no Senado. Confira o número (ex.: PL 1234/2025)."; 5xx/429/rede → "Senado indisponível. Nova tentativa automática." (temporária).
  - Converge no "Encontrada?" existente (os nós seguintes passam a ler do nó de classificação da casa certa — p.ex. um nó "Resultado da Busca" comum que os dois ramos alimentam).
- Disparo `modo=inclusao`, fila do GitHub e conclusão: sem mudança.
- Grupo de nós "Localizar na Câmara" vira "Localizar na casa", e a descrição/notas do workflow passam a citar o Senado.

### 5. Ordem de entrega

Cada passo é compatível com o anterior:
1. Banco (`setup_db.py` em produção, com "pode") + `pipeline_inclusao.py` mesclado na `main`. Pedidos `CD:` seguem iguais.
2. n8n com o ramo SF publicado (preservando a mudança de cron pendente, combinada com o Erick).
3. App com o seletor (merge + sincronizar o espelho). Só aqui um pedido SF pode nascer.
4. Verificação: incluir pelo app um projeto do Senado ainda não monitorado (escolher um na hora) e reenviar o PL 2613/2026 como Senado (deve responder "já monitorado"/apontar onde está). E-mails de teste só para abcsdata@.

### 6. Documentação

- PRD RF08: remover "Casa Senado fica explicitamente indisponível" e descrever a escolha da casa.
- `CLAUDE.md` (seção do `/legislativo` e do `pipeline_inclusao.py`): inclusão aceita as duas casas.
- Mensagem curta para a Ana (sem jargão) quando estiver no ar, incluindo que o PL 2613/2026 já estava sendo acompanhado.

## Decisões minhas (para conferir)

- Padrão do seletor = Câmara.
- Casa derivada do prefixo da `chave_entrada` dentro de `solicitar_inclusao` (assinatura mantida).
- Aceitar link de matéria do Senado (`codigoMateria`) além do link de processo da API.
- Mais de um resultado no Senado com a mesma sigla → falha permanente (não escolher sozinho). Nas amostras (PL 2475/2025 revisora, PL 4262/2025, PL 2613/2026) a API devolveu um único processo.

- Pedido "Senado" de um projeto cuja versão da Câmara já é monitorada, mas cuja versão do Senado ainda não chegou: vira inclusão normal (a versão SF entra como acompanhada e se junta ao grupo do projeto; relevância já decidida, inclusive NÃO, não é sobrescrita). Caso raro, porque a carga diária já traz os gêmeos; não vale SQL extra para buscar o grupo pelo número.
- Siglas antigas do Senado (PLS, PLC) passam pela mesma regra de identificação (2–8 letras), sem tratamento especial.

## Deixado para quem constrói

- Nomes exatos dos nós novos e layout no n8n; forma de convergir os dois ramos.
- Componente visual do seletor (radio, segmented control) dentro do padrão do app.
- Como exibir a casa na lista de pedidos.
