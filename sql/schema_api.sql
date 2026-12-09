-- Camada lida pelo Power BI via Data API do Supabase (PostgREST, role anon).
-- A anon tem statement_timeout de 3 s e as views gold recalculam o regex de keywords
-- a cada chamada (2–4 s), então o BI lê cópias prontas:
--   api_cache: MATERIALIZED VIEWs sobre a gold, NÃO expostas na API, atualizadas no fim
--              de cada carga por load_api.atualizar_api() (REFRESH ... CONCURRENTLY, que
--              não bloqueia leitura; por isso cada uma tem índice único).
--   api:       views finas sobre o cache, as únicas expostas à anon. Colunas que dependem
--              do relógio (dias_sem_movimentacao, status_alerta) são calculadas aqui, na
--              leitura, para não congelarem no valor do último refresh.
-- Mesmos nomes da gold, para o modelo do Power BI só trocar o schema (Accept-Profile).
-- setup_db.py derruba os dois schemas ANTES de schema_gold.sql (drop_api.sql) e recria
-- tudo aqui: CREATE ... IF NOT EXISTS não aplicaria mudança de definição, e as MVs
-- impediriam alterar as views gold de que dependem. Os GRANTs vêm depois, porque o DROP
-- os apaga.

CREATE SCHEMA api_cache;
CREATE SCHEMA api;

CREATE MATERIALIZED VIEW api_cache.vw_monitoramento AS
SELECT id_proposicao, identificacao, ementa, autor_principal, tipo_autor_principal,
       partido_autor_principal, uf_autor_principal, situacao_atual, orgao_atual,
       nome_orgao_atual, ultima_movimentacao, data_ultima_movimentacao,
       keywords_encontradas, link_direto, acompanhada, em_radar, sigla_tipo, data_apresentacao,
       casa, chave_projeto, identificacao_casa, ids_vinculados
FROM gold.vw_monitoramento;
CREATE UNIQUE INDEX ON api_cache.vw_monitoramento (id_proposicao);

CREATE MATERIALIZED VIEW api_cache.vw_proposicao_keywords AS
SELECT id_proposicao, keywords_encontradas
FROM gold.vw_proposicao_keywords;
CREATE UNIQUE INDEX ON api_cache.vw_proposicao_keywords (id_proposicao);

CREATE MATERIALIZED VIEW api_cache.vw_proposicoes_sem_keyword AS
SELECT id_proposicao, identificacao, ementa, link_direto
FROM gold.vw_proposicoes_sem_keyword;
CREATE UNIQUE INDEX ON api_cache.vw_proposicoes_sem_keyword (id_proposicao);

-- Só as tramitações das proposições monitoradas (o relatório só as alcança pela relação
-- com vw_monitoramento): ~207 mil linhas viram alguns milhares. Filtra pelo cache, que
-- load_api atualiza antes deste na mesma transação.
CREATE MATERIALIZED VIEW api_cache.vw_tramitacoes AS
SELECT t.id_proposicao, t.identificacao, t.sequencia, t.data_hora, t.sigla_orgao,
       t.descricao_situacao, t.descricao_tramitacao, t.despacho, t.nome_orgao, t.casa,
       t.cod_tipo_tramitacao
FROM gold.vw_tramitacoes t
WHERE t.id_proposicao IN (SELECT id_proposicao FROM api_cache.vw_monitoramento);
CREATE UNIQUE INDEX ON api_cache.vw_tramitacoes (id_proposicao, sequencia);

-- Estado da última tramitação por versão, privado aos contratos. Uma 640 posterior à
-- 502 passa a ser a última e reabre a versão. Tramitação sem data nunca é a última
-- (decisão de 06/11: sem data não se sabe a ordem; a sequência só desempata o mesmo instante);
-- sequencia desempata informes no mesmo instante. Não filtra linhas do monitoramento.
CREATE MATERIALIZED VIEW api_cache.vw_ultima_tramitacao AS
SELECT DISTINCT ON (id_proposicao)
       id_proposicao, cod_tipo_tramitacao, descricao_tramitacao, data_hora,
       coalesce(CASE casa
           WHEN 'CD' THEN cod_tipo_tramitacao = '502'
           WHEN 'SF' THEN lower(extensions.unaccent(descricao_tramitacao)) ~ '\marquivad[ao]'
       END, false) AS arquivada
FROM api_cache.vw_tramitacoes
ORDER BY id_proposicao, data_hora DESC NULLS LAST, sequencia DESC;
CREATE UNIQUE INDEX ON api_cache.vw_ultima_tramitacao (id_proposicao);

-- Base analisada do Retrato da base (/legislativo, aba Indicadores), privada aos contratos:
-- proposições da silver por casa e dia de Brasília da PRIMEIRA extração no bronze
-- (data_extracao é o now() da sessão UTC, sem fuso) (Câmara: proposicoes_json; Senado: sf_processo_json, chave 1e9 + id_processo).
-- Materializada para a aba não varrer o bronze a cada abertura. Sem registro no bronze,
-- dia NULL (conta só no total). O app soma o total e filtra "novas desde o lançamento".
-- _id posicional só para o índice único do REFRESH CONCURRENTLY.
CREATE MATERIALIZED VIEW api_cache.vw_base_analisada AS
WITH primeira AS (
    SELECT id_proposicao, min(data_extracao) AS em
    FROM bronze.proposicoes_json GROUP BY id_proposicao
    UNION ALL
    SELECT 1000000000 + id_processo, min(data_extracao)
    FROM bronze.sf_processo_json GROUP BY id_processo
),
por_dia AS (
    SELECT p.casa,
           ((pr.em AT TIME ZONE 'UTC') AT TIME ZONE 'America/Sao_Paulo')::date AS dia_primeira_captura,
           count(*) AS qtd_proposicoes
    FROM silver.proposicao p
    LEFT JOIN primeira pr ON pr.id_proposicao = p.id_proposicao
    GROUP BY 1, 2
)
SELECT row_number() OVER (ORDER BY casa, dia_primeira_captura) AS _id,
       casa, dia_primeira_captura, qtd_proposicoes
FROM por_dia;
CREATE UNIQUE INDEX ON api_cache.vw_base_analisada (_id);

-- Item de pauta não tem chave estável (silver.evento_pauta é apagada e reinserida):
-- _id posicional, só para o índice único do REFRESH CONCURRENTLY e ordem de paginação.
CREATE MATERIALIZED VIEW api_cache.vw_pautas_monitoradas AS
SELECT row_number() OVER (ORDER BY id_evento, id_proposicao, topico, titulo, nome_relator, situacao_item) AS _id,
       id_evento, data_hora_inicio, sigla_orgao, nome_orgao, descricao_tipo, situacao_evento,
       topico, titulo, identificacao, ementa, nome_relator, partido_relator, uf_relator,
       uri_votacao, situacao_item, votado, id_proposicao, acompanhada, em_radar, casa, chave_projeto
FROM gold.vw_pautas_monitoradas;
CREATE UNIQUE INDEX ON api_cache.vw_pautas_monitoradas (_id);

CREATE MATERIALIZED VIEW api_cache.vw_audiencias_de_interesse AS
SELECT id_evento, data_hora_inicio, sigla_orgao, nome_orgao, situacao_evento, assunto,
       keywords_encontradas, url_registro, casa
FROM gold.vw_audiencias_de_interesse;
CREATE UNIQUE INDEX ON api_cache.vw_audiencias_de_interesse (id_evento);

-- Views expostas. Rodam com os privilégios do dono, então a anon só precisa de SELECT
-- nelas, nunca no api_cache. As regras de relógio repetem as da gold — mantenha iguais.
-- A sessão do banco é UTC e os horários da Câmara são de Brasília sem fuso: o relógio
-- é sempre now() AT TIME ZONE 'America/Sao_Paulo', senão uma pauta vira "encerrada"
-- 3 h antes de começar.
CREATE VIEW api.vw_monitoramento AS
SELECT id_proposicao, identificacao, ementa, autor_principal, tipo_autor_principal,
       partido_autor_principal, uf_autor_principal, situacao_atual, orgao_atual,
       nome_orgao_atual, ultima_movimentacao, data_ultima_movimentacao,
       ((now() AT TIME ZONE 'America/Sao_Paulo')::date - data_ultima_movimentacao::date) AS dias_sem_movimentacao,
       keywords_encontradas, link_direto, acompanhada, em_radar, sigla_tipo, data_apresentacao,
       casa, chave_projeto, identificacao_casa, ids_vinculados
FROM api_cache.vw_monitoramento;

CREATE VIEW api.vw_proposicao_keywords AS
SELECT id_proposicao, keywords_encontradas FROM api_cache.vw_proposicao_keywords;

CREATE VIEW api.vw_proposicoes_sem_keyword AS
SELECT id_proposicao, identificacao, ementa, link_direto FROM api_cache.vw_proposicoes_sem_keyword;

CREATE VIEW api.vw_tramitacoes AS
SELECT id_proposicao, identificacao, sequencia, data_hora, sigla_orgao, descricao_situacao,
       descricao_tramitacao, despacho, nome_orgao, casa
FROM api_cache.vw_tramitacoes;

CREATE VIEW api.vw_pautas_monitoradas AS
SELECT _id, id_evento, data_hora_inicio, sigla_orgao, nome_orgao, descricao_tipo, situacao_evento,
       topico, titulo, identificacao, ementa, nome_relator, partido_relator, uf_relator,
       uri_votacao, situacao_item,
       CASE
           WHEN situacao_evento = 'Cancelada' THEN 'Cancelada'
           WHEN situacao_evento = 'Adiada' THEN 'Adiada'
           WHEN data_hora_inicio > (now() AT TIME ZONE 'America/Sao_Paulo') THEN 'Agendado'
           WHEN votado THEN 'Votado'
           ELSE 'Encerrado sem votação'
       END AS status_alerta,
       id_proposicao, acompanhada, em_radar, casa, chave_projeto
FROM api_cache.vw_pautas_monitoradas;

CREATE VIEW api.vw_audiencias_de_interesse AS
SELECT id_evento, data_hora_inicio, sigla_orgao, nome_orgao, situacao_evento, assunto,
       keywords_encontradas, url_registro,
       CASE
           WHEN situacao_evento = 'Cancelada' THEN 'Cancelada'
           WHEN situacao_evento = 'Adiada' THEN 'Adiada'
           WHEN data_hora_inicio > (now() AT TIME ZONE 'America/Sao_Paulo') THEN 'Agendada'
           ELSE 'Realizada'
       END AS status_alerta,
       casa
FROM api_cache.vw_audiencias_de_interesse;

-- "Dados atualizados em" do relatório: a última carga que terminou bem, não a hora do
-- refresh do Power BI (que roda mesmo se o pipeline falhar). Sem cache: lê
-- controle_execucao direto, poucas linhas. executado_em é gravado em UTC (sessão UTC).
-- data_referencia é o "hoje" de Brasília no momento da leitura, para o relatório não
-- usar TODAY() (UTC no Service).
CREATE VIEW api.vw_ultima_carga AS
SELECT
    (max(executado_em) FILTER (WHERE tipo_carga = 'incremental')
        AT TIME ZONE 'UTC') AT TIME ZONE 'America/Sao_Paulo' AS ultima_carga_diaria,
    (max(executado_em) FILTER (WHERE tipo_carga = 'eventos')
        AT TIME ZONE 'UTC') AT TIME ZONE 'America/Sao_Paulo' AS ultima_carga_pautas,
    (now() AT TIME ZONE 'America/Sao_Paulo')::date AS data_referencia,
    (max(executado_em) FILTER (WHERE tipo_carga = 'incremental_senado')
        AT TIME ZONE 'UTC') AT TIME ZONE 'America/Sao_Paulo' AS ultima_carga_senado,
    (max(executado_em) FILTER (WHERE tipo_carga = 'eventos_senado')
        AT TIME ZONE 'UTC') AT TIME ZONE 'America/Sao_Paulo' AS ultima_carga_pautas_senado,
    -- frescor do próprio cache (RF10): gravado por load_api na transação dos REFRESH
    (max(executado_em) FILTER (WHERE tipo_carga = 'atualizacao_api')
        AT TIME ZONE 'UTC') AT TIME ZONE 'America/Sao_Paulo' AS ultima_atualizacao_api
FROM bronze.controle_execucao;

REVOKE ALL ON SCHEMA api_cache FROM PUBLIC;
GRANT USAGE ON SCHEMA api TO anon;
GRANT SELECT ON ALL TABLES IN SCHEMA api TO anon;

-- A gold também está exposta na Data API (leitura de diagnóstico, ex.: BI/teste_api.py),
-- e o Supabase concede ALL à anon/authenticated nos schemas expostos, inclusive em objetos
-- futuros. A chave anon está no repositório público (modelo do Power BI): só leitura.
REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER
    ON ALL TABLES IN SCHEMA gold FROM anon, authenticated;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA gold
    REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER, MAINTAIN ON TABLES FROM anon, authenticated;

-- O Supabase já recarrega o cache do PostgREST em DDL; o NOTIFY garante (sai no commit).
NOTIFY pgrst, 'reload schema';
