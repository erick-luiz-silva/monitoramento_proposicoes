# Inclusão de proposições do Senado — plano de implementação

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** quem inclui uma proposição no /legislativo escolhe Câmara ou Senado, e o sistema procura, grava e carrega só naquela casa.

**Architecture:** a casa viaja no prefixo da `chave_entrada` (`CD:`/`SF:`) gravada pelo app. O banco deriva a coluna `casa` dela e valida o id resolvido pela faixa da casa. O n8n `s5VeGvhDIwKaPPuZ` ganha um ramo "Buscar no Senado". O `pipeline_inclusao.py` passa a carregar também as acompanhadas do Senado ausentes. Entrega em ordem banco+pipeline → n8n → app; cada passo é compatível com o anterior.

**Tech Stack:** PostgreSQL (plpgsql, `sql/schema_gestao.sql`, `sql/schema_contratos.sql`), Python 3.14 + unittest, Next.js 16 + vitest (repo `banco-de-contatos-mailing`), n8n Cloud (MCP, Workflow SDK).

**Spec:** `docs/superpowers/specs/2026-12-04-inclusao-senado-design.md`

## Global Constraints

- Código, comentários, mensagens e docs em português.
- Chave do Senado = `1_000_000_000 + id do processo` (`config.chave_senado`); Câmara `0 < id < 1e9`; Senado `1e9 < id < 2e9`; `>= 2e9` (sessões do Plenário) nunca é proposição.
- `chave_entrada`: Câmara `CD:<SIGLA> <n>/<ano>` ou `CD:ID:<id>`; Senado `SF:<SIGLA> <n>/<ano>`, `SF:ID:<id do processo>` ou `SF:MATERIA:<codigoMateria>`.
- Assinatura de `gestao.solicitar_inclusao(text, text, uuid, text)` **não muda** (grants e app antigo seguem válidos).
- Ciclo do pedido (RF08) intocado: solicitada → localizando → carregando → concluída / falhou.
- Um pedido Senado nunca chega à API da Câmara e vice-versa (n8n e `pipeline_inclusao.py`).
- API do Senado: `https://legis.senado.leg.br/dadosabertos/processo`; 5xx/429/rede = falha temporária.
- Nenhum passo de produção (setup_db, publicar n8n, merge/espelho do app) sem "pode" explícito do Erick no momento. E-mails de teste só para abcsdata@.
- O rascunho do n8n tem cron alterado de 15 → 60 min, não publicado: preservar e perguntar ao Erick antes de publicar junto.
- Rodar Python local com `.venv/bin/python`, a partir da raiz (testes) ou de `src/` (scripts). Senado local exige `SENADO_TLS12=1`.

## Review Focus

1. Link do Senado com host parecido (`senado.leg.br.evil.test`, `www25.senado.leg.br:8443`, `user@`) → recusado como os da Câmara. Teste na Task 3.
2. Link da Câmara com casa Senado (ou o inverso) → mensagem pedindo para trocar a casa, nunca um pedido gravado na casa errada. Teste na Task 3.
3. Identificação idêntica nas duas casas (`PL 2613/2026` como CD e como SF) → dois pedidos distintos, sem `inclusao_duplicada` cruzada nem resposta "já existe" da outra casa. Testes nas Tasks 1 e 3.
4. Pedido `CD:` antigo (criado antes desta entrega) retomado com "Tentar agora" depois da mudança → continua `casa = 'CD'` e resolve na Câmara. Teste na Task 1.
5. Busca no Senado que traz o projeto **e** o substitutivo/requerimento com o mesmo número (`PL 699/2023` + `PL 699/2023 (Substitutivo-CD)` + `REQ 699/2023 - CDIR`) → resolve o projeto principal, sem "mais de uma"; link que aponta para substitutivo/emenda → falha permanente pedindo o projeto principal. Pin data na Task 4.
6. API do Senado devolvendo 200 com lista vazia, ou o processo com outra sigla (`PLS` em vez de `PL`) → falha permanente com "Não existe … no Senado. Com esse número existem: …", sem tentativa automática. Pin data na Task 4.

---

## Preparação (uma vez)

- [ ] Monitoramento: `git worktree add ../monitoramento-inclusao-senado -b inclusao-senado main` (a `main` local tem alterações não commitadas do BI que não entram aqui). O commit do desenho (`94959bc`) já está na `main` local e vai junto.
- [ ] App: `cd ../banco-de-contatos-mailing && git fetch && git worktree add ../app-inclusao-senado -b legislativo-inclusao-senado abcs-data/main` (a cópia local está em `marketing-modulo` com alterações; `abcs-data` = org, `origin` = espelho pessoal que a Vercel publica). `npm ci` no worktree.
- [ ] Postgres local de teste: `eval "$(scripts/postgres_teste.sh)"` no worktree do monitoramento; `.venv/bin/python -m unittest tests.test_sql_local -v` verde antes de começar.

### Task 1: Banco aceita pedidos do Senado

**Files:**
- Modify: `sql/schema_gestao.sql:93-116` (tabela `gestao.inclusao_manual`)
- Modify: `sql/schema_contratos.sql` (`gestao.solicitar_inclusao` ~l.869, `gestao.registrar_inclusao_resolvida` ~l.1072, comentários do cabeçalho de erros ~l.540)
- Test: `tests/test_sql_local.py` (classe que contém `test_inclusao_duplicada_falha_e_retomada`)

**Interfaces:**
- Produces: `gestao.inclusao_manual.casa ∈ {'CD','SF'}`, derivada do prefixo; `registrar_inclusao_resolvida(p_id, p_id_proposicao)` aceita id SF em pedido SF. `contrato.vw_inclusao.casa` (já existe) passa a trazer `SF`.

- [ ] **Step 1: Escrever os testes que falham**

```python
def test_inclusao_senado_ponta_a_ponta(self):
    p = self.chamar("gestao.solicitar_inclusao", "PL 2613/2026", "SF:PL 2613/2026", ATOR, "Ana")
    self.cur.execute("SELECT casa FROM gestao.inclusao_manual WHERE id = %s", (p["id"],))
    self.assertEqual(self.cur.fetchone()[0], "SF")
    # mesma identificação na Câmara é outro pedido (Review Focus 3)
    cd = self.chamar("gestao.solicitar_inclusao", "PL 2613/2026", "CD:PL 2613/2026", ATOR, "Ana")
    self.assertNotEqual(cd["id"], p["id"])
    self.assertTrue(self.chamar("gestao.reivindicar_inclusao", p["id"])["reivindicado"])
    self.conn.commit()
    self.assertErroDominio("id_proposicao_invalido", "gestao.registrar_inclusao_resolvida", p["id"], 900099)      # id CD em pedido SF
    self.assertErroDominio("id_proposicao_invalido", "gestao.registrar_inclusao_resolvida", p["id"], 2000000001)  # sessão do Plenário
    r = self.chamar("gestao.registrar_inclusao_resolvida", p["id"], 1009053907)
    self.assertEqual(r["estado"], "carregando")
    self.cur.execute("SELECT origem FROM silver.proposicao_acompanhada WHERE id_proposicao = 1009053907")
    self.assertEqual(self.cur.fetchone()[0], "sistema")
    # chega ao cache como versão do Senado → conclui com SIM
    self.cur.execute("INSERT INTO silver.proposicao (id_proposicao, sigla_tipo, numero, ano, ementa, casa) "
                     "VALUES (1009053907, 'PL', 2613, 2026, 'Proíbe o abate do jumento', 'SF')")
    self.atualizar_cache()
    c = self.chamar("gestao.concluir_inclusoes")
    self.assertEqual((c["concluidas"], c["marcadas_sim"]), (1, 1))
    self.assertEqual(self.projeto(1009053907, "relevancia"), "SIM")

def test_inclusao_camara_recusa_id_do_senado_e_prefixo_invalido(self):
    p = self.chamar("gestao.solicitar_inclusao", "PL 99/2026", "CD:PL 99/2026", ATOR, "Ana")
    self.chamar("gestao.reivindicar_inclusao", p["id"])
    self.conn.commit()
    self.assertErroDominio("id_proposicao_invalido", "gestao.registrar_inclusao_resolvida", p["id"], 1009053907)
    self.assertErroDominio("entrada_invalida", "gestao.solicitar_inclusao", "PL 1/2026", "XX:PL 1/2026", ATOR, "Ana")
    self.assertErroDominio("entrada_invalida", "gestao.solicitar_inclusao", "PL 1/2026", "PL 1/2026", ATOR, "Ana")

def test_migracao_da_constraint_de_casa_em_banco_existente(self):  # Review Focus 4
    # simula a produção: tabela com o CHECK inline antigo e um pedido CD dentro; reaplica o schema
    self.cur.execute("ALTER TABLE gestao.inclusao_manual DROP CONSTRAINT IF EXISTS ck_inclusao_manual_casa")
    self.cur.execute("ALTER TABLE gestao.inclusao_manual ADD CONSTRAINT inclusao_manual_casa_check CHECK (casa = 'CD')")
    self.cur.execute("INSERT INTO gestao.inclusao_manual (entrada, chave_entrada, estado, erro) "
                     "VALUES ('PL 7/2026', 'CD:PL 7/2026', 'falhou', 'x') RETURNING id")
    pid = self.cur.fetchone()[0]
    from setup_db import aplicar_schemas
    aplicar_schemas(self.cur)
    self.cur.execute("SELECT conname FROM pg_constraint WHERE conrelid = 'gestao.inclusao_manual'::regclass "
                     "AND pg_get_constraintdef(oid) LIKE '%casa%'")
    self.assertEqual([r[0] for r in self.cur.fetchall()], ["ck_inclusao_manual_casa"])
    self.chamar("gestao.solicitar_inclusao", "PL 1/2026", "SF:PL 1/2026", ATOR, "Ana")       # aceito
    ret = self.chamar("gestao.solicitar_inclusao", "PL 7/2026", "CD:PL 7/2026", ATOR, "Ana")  # retomado, continua CD
    self.assertEqual((ret["id"], ret["retomado"]), (pid, True))
    self.cur.execute("SELECT casa FROM gestao.inclusao_manual WHERE id = %s", (pid,))
    self.assertEqual(self.cur.fetchone()[0], "CD")

def test_inclusao_senado_ja_monitorada_conclui_na_hora(self):
    # 1990000005: versão SF da fixture sintética (tests/fixtures/gestao/silver_sintetica.sql), já no cache
    p = self.chamar("gestao.solicitar_inclusao", "PL 5/2026", "SF:PL 5/2026", ATOR, "Ana")
    self.chamar("gestao.reivindicar_inclusao", p["id"])
    r = self.chamar("gestao.registrar_inclusao_resolvida", p["id"], 1990000005)
    self.assertEqual((r["estado"], r["ja_monitorada"]), ("concluida", True))
    self.assertEqual(self.contar("SELECT count(*) FROM silver.proposicao_acompanhada "
                                 "WHERE id_proposicao = 1990000005 AND origem = 'sistema'"), 0)

def test_nova_tentativa_apos_expirar_nao_vira_ja_monitorada(self):
    # pedido resolvido (carregando, ja_monitorada=false) expira; a carga diária põe o id no cache;
    # a nova tentativa resolve o MESMO id → segue para carregando e conclui com SIM (não "já monitorada")
    ...  # solicitar → reivindicar → registrar(900099) → forçar atualizado_em -61 min → concluir_inclusoes (expira)
         # → inserir silver.proposicao 900099 + atualizar_cache → tentar_inclusao_agora → reivindicar
         # → registrar(900099): estado 'carregando', ja_monitorada False → concluir_inclusoes: marcadas_sim 1
```

Os dois primeiros usam a classe com a fixture sintética carregada (a mesma de `test_inclusao_duplicada_falha_e_retomada`); conferir que `1990000005` está em `api_cache.vw_monitoramento` nela.


- [ ] **Step 2: Rodar e ver falhar**

Run: `.venv/bin/python -m unittest tests.test_sql_local -k inclusao -v`
Expected: FAIL (violação do CHECK `casa = 'CD'`, `id_proposicao_invalido` para 1009053907, duas constraints de casa, e a nova tentativa concluindo como `ja_monitorada`).

- [ ] **Step 3: Implementar**
  - `schema_gestao.sql`: tirar o CHECK inline de `casa` no `CREATE TABLE` (fica `TEXT NOT NULL DEFAULT 'CD'`) e, depois dos `ALTER ... ADD COLUMN`, recriar idempotente:
    `ALTER TABLE gestao.inclusao_manual DROP CONSTRAINT IF EXISTS inclusao_manual_casa_check;` (nome gerado do CHECK inline atual — conferir com `\d gestao.inclusao_manual` no banco local antes),
    `ALTER TABLE gestao.inclusao_manual DROP CONSTRAINT IF EXISTS ck_inclusao_manual_casa;`
    `ALTER TABLE gestao.inclusao_manual ADD CONSTRAINT ck_inclusao_manual_casa CHECK (casa IN ('CD', 'SF'));` — comentário no padrão do `ck_decisao_prioridade_exige_sim`.
  - `solicitar_inclusao`: `v_casa := substring(p_chave_entrada from '^(CD|SF):')`; nulo → `entrada_invalida`; `INSERT ... (entrada, chave_entrada, casa, ...)`. Atualizar o comentário de cabeçalho (casa derivada do prefixo).
  - `registrar_inclusao_resolvida`, nova tentativa: se `v_pedido.id_proposicao = p_id_proposicao AND v_pedido.ja_monitorada IS FALSE` (o próprio pedido já gravou a acompanhada antes de expirar), pular o desvio "já monitorada" e seguir para `carregando`. Corrige um caso pré-existente que fica mais provável com o Senado e com o cron de 60 min.
  - `registrar_inclusao_resolvida`: trocar a faixa fixa por faixa da casa do pedido (ler o pedido antes da validação): CD `0 < id < 1e9`, SF `1e9 < id < 2e9`, senão `id_proposicao_invalido`. Atualizar o comentário "Só Câmara nesta entrega (RF08)".

- [ ] **Step 4: Rodar e ver passar (inclusive os testes antigos)**

Run: `.venv/bin/python -m unittest tests.test_sql_local -v`
Expected: PASS, sem skips.

- [ ] **Step 5: Commit**

```bash
git add sql/schema_gestao.sql sql/schema_contratos.sql tests/test_sql_local.py
git commit -m "gestao: inclusão aceita pedidos do Senado (casa pelo prefixo da chave)"
```

### Task 2: `pipeline_inclusao.py` carrega acompanhadas do Senado

**Files:**
- Modify: `src/pipeline_inclusao.py`
- Modify: `tests/test_senado.py` (`test_inclusao_nao_manda_id_do_senado_para_a_camara` e novos)

**Interfaces:**
- Consumes: `extract_incremental.carregar_ids_acompanhadas(conn, casa="SF")` (devolve chaves `>= 1e9`), `load_bronze_senado.carregar_processo(conn, id_processo) -> "ok"|"igual"|"erro: …"` (id **nativo**), `extract_senado.transformar_com_unicidade()`, `config.SENADO_OFFSET`.
- Consumes também: `extract_senado.carregar_acompanhadas_sf(conn) -> list[int]` (já devolve ids **nativos**).
- Produces: `pipeline_inclusao.ids_existentes_sf(conn, ids: list[int]) -> set[int]` (`SELECT DISTINCT id_processo FROM bronze.sf_processo_json WHERE id_processo = ANY(%s)`).

- [ ] **Step 1: Escrever os testes que falham** (em `tests/test_senado.py`, mesmo estilo de `patch.object` do teste existente)
  - `test_inclusao_carrega_senado_ausente_so_no_carregador_do_senado`: acompanhadas CD `[2229763]`, `carregar_acompanhadas_sf` → `[9053907]`; existentes SF `set()` depois `{9053907}`; afirma `carregar_processo` chamado com `9053907` (nativo) e `carregar_ids` com `[2229763]`; `transformar_com_unicidade` chamado uma vez antes de `atualizar_api`.
  - `test_inclusao_sem_senado_ausente_nao_transforma_senado`: SF todas existentes → `carregar_processo` e `transformar_com_unicidade` não chamados.
  - `test_falha_do_senado_nao_impede_camara_e_levanta_no_fim`: `transformar_com_unicidade` levanta `RuntimeError("ids do Senado duplicados…")`; afirma `atualizar_api` chamado e a exceção sobe depois dele.
  - `test_nenhuma_ausente_carregada_nas_duas_casas_levanta`: CD ausente não chega à bronze **e** SF devolve `"erro: 503"` → `RuntimeError("Nenhuma proposição incluída pôde ser carregada.")`; se só uma das casas carregou, não levanta.
  - Ajustar `test_inclusao_nao_manda_id_do_senado_para_a_camara` ao novo fluxo (continua afirmando que `carregar_ids` recebe só `[2229763]`).

- [ ] **Step 2: Rodar e ver falhar**

Run: `.venv/bin/python -m unittest tests.test_senado -v`
Expected: FAIL (`ids_existentes_sf` inexistente; `carregar_processo` nunca chamado).

- [ ] **Step 3: Implementar**
  - Senado: `carregar_acompanhadas_sf(conn)` → ausentes = as que não estão em `ids_existentes_sf(conn, ids)` → `carregar_processo(conn, id)` para cada uma (laço simples, sem prazo; `ConexaoPerdida` sobe). Não reescrever o que `extract_senado` já tem.
  - `executar_pipeline_inclusao()`: Câmara como hoje; depois Senado; a checagem "nenhuma carregou" passa a considerar as ausentes das duas casas (reconsultando a bronze de cada uma). Se houve SF carregado (`"ok"`), roda `transformar_com_unicidade()` em `try`, guardando a exceção (padrão do `erro_deputados`); `executar_transformacao_silver()`, dims e `atualizar_api()` seguem; no fim levanta o primeiro erro guardado (Senado, depois deputados). Atualizar a docstring do módulo: as duas casas; diferente da carga diária (onde falha do Senado vira aviso), aqui falha do Senado depois da bronze deixa o job vermelho, por decisão do desenho; partido/UF de senador novo só chega na carga diária (`carregar_dim_senador` não roda aqui).
  - Ordem: `transformar_com_unicidade()` depois de `executar_transformacao_silver()` (a silver da Câmara não depende do Senado) e antes de `atualizar_api()`.

- [ ] **Step 4: Rodar a suíte inteira**

Run: `.venv/bin/python -m compileall -q src tests && .venv/bin/python -m unittest discover -s tests -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/pipeline_inclusao.py tests/test_senado.py
git commit -m "pipeline_inclusao: carrega acompanhadas do Senado ausentes"
```

### Task 3: App — seletor de casa, normalização e ação

Repo/worktree: `../app-inclusao-senado`.

**Files:**
- Modify: `lib/legislativo/identificacao.ts`
- Modify: `lib/legislativo/regras.test.ts` (describe de `normalizarIdentificacao`)
- Modify: `app/(app)/legislativo/actions.ts` (`solicitarInclusao`)
- Modify: `lib/legislativo/actions.test.ts`
- Modify: `lib/dados/legislativo/inclusao.ts` (`localizarExistente`)
- Modify: `app/(app)/legislativo/inclusao/formulario.tsx`, `app/(app)/legislativo/inclusao/page.tsx`
- Modify (se cobrir o fluxo de inclusão): `tests/legislativo/ca11.spec.ts`

**Interfaces:**
- Consumes: `gestao.solicitar_inclusao(entrada, chave, ator_id, ator_nome)` (assinatura igual; prefixo `SF:` agora aceito — Task 1).
- Produces: `type Casa = "CD" | "SF"`; `normalizarIdentificacao(entrada: string, casa: Casa): { chave_entrada: string; entrada_exibicao: string; id_proposicao: number | null; identificacao: string | null; casa: Casa }` (para `SF:ID:` o `id_proposicao` já vem somado de 1e9; para `SF:MATERIA:` é `null`); `solicitarInclusao(entrada: string, casa: Casa)`.

- [ ] **Step 1: Escrever os testes que falham** (`regras.test.ts`)

```ts
it("identificação no Senado", () =>
  expect(normalizarIdentificacao(" pl2613/2026 ", "SF")).toMatchObject({
    chave_entrada: "SF:PL 2613/2026", identificacao: "PL 2613/2026", casa: "SF", id_proposicao: null }));
it("mesma identificação gera chaves distintas por casa", () =>
  expect(normalizarIdentificacao("PL 2613/2026", "CD").chave_entrada).not.toBe(
    normalizarIdentificacao("PL 2613/2026", "SF").chave_entrada));
it("link de matéria do Senado", () =>
  expect(normalizarIdentificacao("https://www25.senado.leg.br/web/atividade/materias/-/materia/174320", "SF"))
    .toMatchObject({ chave_entrada: "SF:MATERIA:174320", id_proposicao: null }));
it("link de processo do Senado", () =>
  expect(normalizarIdentificacao("https://legis.senado.leg.br/dadosabertos/processo/9053907", "SF"))
    .toMatchObject({ chave_entrada: "SF:ID:9053907", id_proposicao: 1009053907 }));
it("link da Câmara com casa Senado pede para trocar", () =>
  expect(() => normalizarIdentificacao("https://www.camara.leg.br/proposicoesWeb/fichadetramitacao?idProposicao=12345", "SF"))
    .toThrow("Esse link é da Câmara. Escolha Câmara."));
it("link do Senado com casa Câmara pede para trocar", () =>
  expect(() => normalizarIdentificacao("https://www25.senado.leg.br/web/atividade/materias/-/materia/174320", "CD"))
    .toThrow("Esse link é do Senado. Escolha Senado."));
it.each([
  "https://senado.leg.br.evil.test/web/atividade/materias/-/materia/1",
  "https://www25.senado.leg.br:8443/web/atividade/materias/-/materia/1",
  "https://user@www25.senado.leg.br/web/atividade/materias/-/materia/1",
  "https://www25.senado.leg.br/web/atividade/materias/-/materia/abc",
  "https://legis.senado.leg.br/dadosabertos/processo/1000000000",
])("recusa link inválido do Senado %s", (s) => expect(() => normalizarIdentificacao(s, "SF")).toThrow());
```

Os testes existentes passam a chamar com `"CD"` e continuam iguais (`CD:PL 1234/2025`, `CD:ID:12345`).
Em `actions.test.ts`: a chamada da lista vira `actions.solicitarInclusao("inválido", "CD")`, e um teste novo afirma que `casa` fora de `"CD" | "SF"` devolve falha sem chamar `localizarExistente` nem `escritas.solicitar`.

- [ ] **Step 2: Rodar e ver falhar**

Run: `npx vitest run lib/legislativo/regras.test.ts lib/legislativo/actions.test.ts`
Expected: FAIL.

- [ ] **Step 3: Implementar**
  - `identificacao.ts`: hosts Câmara (os de hoje) e Senado `www25.senado.leg.br`, `www.senado.leg.br`, `legis.senado.leg.br`; um link de uma casa com a outra escolhida lança a mensagem fixa acima (copy exata). Senado: `/web/atividade/materias/-/materia/<1..9 dígitos>` → `SF:MATERIA:`; `/dadosabertos/processo/<1..9 dígitos>/?` → `SF:ID:` (`id < 1e9`). Outros links do Senado: "O link precisa identificar uma matéria do Senado." Mensagem de link inválido genérica: "Informe uma identificação ou um link válido da <casa>." Identificação: regra atual com o prefixo da casa.
  - `actions.ts`: `solicitarInclusao(entrada: string, casa: Casa)`, valida `casa` com `z.enum(["CD","SF"])` ("Escolha a casa."). Mensagem de entrada vazia sem "da Câmara".
  - `inclusao.ts` (`localizarExistente`): `v.casa = ${entrada.casa}`; `SF:MATERIA:` (sem id e sem identificação) devolve `null` sem consultar.
  - Rótulo fixo (decisão desta revisão; o desenho foi alinhado):
  - `formulario.tsx`: grupo de rádio "Casa" (Câmara | Senado), padrão Câmara, obrigatório, acima do campo; rótulo do campo "Identificação ou link oficial"; placeholder `PL 1234/2025`; passa `casa` à ação. Não há rádio em `components/ui/`: usar `<fieldset>` com `<input type="radio">` nativos + `Label`, estilizados com as classes do app (sem dependência nova).
  - `page.tsx`: mostrar a casa do pedido ("Câmara"/"Senado") ao lado da identificação na lista.

- [ ] **Step 4: Verificar**

Run: `npx vitest run && npx tsc --noEmit && npm run lint`
Expected: tudo verde.

- [ ] **Step 5: Ver na tela**

Subir o app contra o banco local da Task 1 (ou homologação, se estiver no ar) e conferir com print: seletor, mensagem de casa errada, pedido Senado aparecendo na lista com "Senado". Pedido de aprovação visual ao Erick antes do merge (memória "pausar antes de visual").

- [ ] **Step 6: Commit**

```bash
git add lib/legislativo app/\(app\)/legislativo lib/dados/legislativo
git commit -m "legislativo: inclusão escolhe a casa (Câmara ou Senado)"
```

### Task 4: n8n — ramo "Buscar no Senado"

**Files:** workflow `s5VeGvhDIwKaPPuZ` (rascunho). Antes: skills `n8n-skills:using-n8n-skills-official`, `n8n-workflow-lifecycle-official`, `n8n-node-configuration-official`, `n8n-code-nodes-official`; `get_user_preferences`; `get_workflow_sdk_reference`.

**Interfaces:**
- Consumes: `gestao.reivindicar_inclusao(id)` → `r.chave_entrada` (a casa sai do prefixo `SF:`/`CD:`); `registrar_inclusao_resolvida(pedido, id)` aceita `1e9 + id` em pedido SF (Task 1).
- Produces: os dois classificadores devolvem `{ pedido, id_proposicao?, erro?, temporaria? }` e ligam direto em "Encontrada?"; "Registrar Proposição Resolvida" e "Registrar Falha" passam a ler `$('Encontrada?').item.json` (hoje leem `$('Classificar Resposta da Câmara')`).

- [ ] **Step 1: Exportar o rascunho atual** (`get_workflow_details`) e guardar em `.superpowers/sdd/2026-12-04-inclusao-senado/s5Ve-antes.json` (reversão). Conferir que o cron do rascunho está em 60 min e o publicado em 15.
- [ ] **Step 2: Montar a alteração** (SDK, `update_workflow`):
  - IF "Casa do Pedido" após "Pedido Reivindicado?": `chave_entrada` começa com `SF:` → ramo Senado; senão o caminho atual, sem mudança de lógica.
  - "Buscar no Senado" (HTTP GET, `Accept: application/json`, timeout 30000, `fullResponse` + `neverError`, `onError: continueRegularOutput`): `SF:ID:<id>` → `/processo/<id>`; `SF:MATERIA:<cod>` → `/processo?codigoMateria=<cod>`; `SF:<SIGLA> <n>/<ano>` → `/processo?numero=<n>&ano=<ano>`.
  - "Classificar Resposta do Senado" (Code, por item) — mesmas regras e textos da Câmara trocando a casa, nesta ordem:
    1. decidir pelo **status antes do corpo**: 404 → não encontrada; 5xx/429/rede → temporária; outro 4xx → recusada (o 404 de `/processo/<id>` traz um objeto `{status, title}`, que não é processo);
    2. corpo array (busca) ou objeto (`/processo/<id>`); descartar itens com `objetivo` `Substitutivo` ou `Emenda` (o campo pode faltar: ausente = manter) — a silver do Senado os descarta, então nunca concluiriam;
    3. por identificação, comparar por **igualdade** `identificacao === "<SIGLA> <n>/<ano>"` (a lista traz também `RQS 699/2023`, `REQ 699/2023 - CDIR`, `PL 699/2023 (Substitutivo-CD)`);
    4. exigir `Number.isInteger(p.id)`; 1 → `id_proposicao = 1000000000 + id`;
    5. link (`SF:ID`/`SF:MATERIA`) que só aponta para substitutivo/emenda → permanente "Esse link é de um substitutivo ou emenda. Inclua o projeto principal."; >1 → "Mais de uma proposição encontrada no Senado. Confira o número."; nenhum igual mas outros → "Não existe X n/ano no Senado. Com esse número existem: <siglas>. Confira o tipo e inclua de novo." (siglas = `identificacao.split(' ')[0]`, sem repetição, ordenadas — a lista do Senado não tem `siglaTipo`; `numero=1&ano=2025` traz 54 itens); vazio/404 → "Não encontrada no Senado. Confira o número (ex.: PL 1234/2025)."; outro 4xx (≠429) → "O Senado recusou a consulta (HTTP n)." permanente; resto → "Senado indisponível (HTTP n). Nova tentativa automática." temporária.
  - Grupo "Localizar na Câmara" → "Localizar na casa"; descrição do workflow cita as duas casas. Cron do rascunho (60 min) intocado.
- [ ] **Step 3: `validate_workflow` e `get_workflow_details`** — conferir o objeto `connections` (IF com as duas saídas ligadas, os dois classificadores no nó comum).
- [ ] **Step 4: Testar com pin data** (`prepare_workflow_pin_data` + `test_workflow`). **Fixar todos os nós com efeito externo**: os Postgres **e** "Consultar Fila do GitHub" e "Disparar Carga na Produção" (senão o caso "encontrado", com `estado = carregando`, faz POST real de `modo=inclusao` em produção). Casos: SF encontrado (PL 2613/2026 → 1009053907); SF com projeto + substitutivo + REQ/RQS do mesmo número (PL 699/2023 → 8372754); SF vazio; SF só com `PLS` (Review Focus 6); SF 503 (temporária); `/processo/<id>` objeto único; `/processo/<id>` 404 com corpo `{status:404}`; `SF:MATERIA` vazio; link para substitutivo; CD encontrado (regressão). Conferir na execução que os nós do GitHub não rodaram de verdade.
- [ ] **Step 5: Publicar — só com "pode" do Erick**, perguntando se o cron de 60 min sai junto. `publish_workflow`; anotar o versionId no ledger.

### Task 5: Produção, verificação e documentação

- [ ] **Step 1: PR do monitoramento** (Tasks 1–2 + docs abaixo): CI verde; merge com "pode". Docs: PRD RF08 (`docs/superpowers/monitoramento-legislativo/prd.md:163-165` — tirar "Casa Senado fica explicitamente indisponível…", descrever a escolha da casa); `CLAUDE.md` (parágrafo do `/legislativo` e da linha do `pipeline_inclusao.py`: duas casas).
- [ ] **Step 2: `setup_db.py` em produção** (com "pode"); conferir `\d gestao.inclusao_manual` (constraint nova) e que pedidos antigos seguem `CD`.
- [ ] **Step 3: n8n** — Task 4, Step 5.
- [ ] **Step 4: App** — PR na org, CI, merge com "pode"; `git push origin abcs-data/main:refs/heads/main` para o espelho; conferir o deploy na Vercel.
- [ ] **Step 5: Verificação ponta a ponta** (como Erick): a inclusão grava SIM e acompanhada sem caminho de volta, e as movimentações dela vão para o e-mail diário da Ana. Por isso o projeto do teste é **escolhido com o Erick**: um do Senado realmente relevante e ainda não monitorado (nunca um aleatório). Incluir pelo app → solicitada → carregando → `modo=inclusao` verde → concluída com SIM e aparecendo na carteira com "(Senado)". Reenviar PL 2613/2026 como Senado → app aponta onde o projeto está, sem pedido novo. Reenviar uma da Câmara → igual a antes.
- [ ] **Step 6: Mensagem para a Ana** (sem jargão, memória "comunicação com o negócio"): agora dá para escolher a casa; o PL 2613/2026 já estava sendo acompanhado. Rascunho para o Erick aprovar.
- [ ] **Step 7: Memória** `inclusao-senado.md` atualizada com o que foi ao ar.
