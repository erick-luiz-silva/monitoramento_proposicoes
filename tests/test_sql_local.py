"""Testes de SQL contra um Postgres real e descartável (sem credenciais reais).

Pulam sem TEST_DATABASE_URL. Localmente: eval "$(scripts/postgres_teste.sh)". Em CI, service postgres:17.
Cada teste recebe um banco limpo (schemas derrubados) com setup_db.aplicar_schemas aplicado.
"""

import os
import sys
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

SCHEMAS = ("api", "api_cache", "gold", "silver", "bronze", "gestao", "contrato")


def _validar_destino():
    """Os testes derrubam schemas: só rodam em banco local e nunca em produção/homologação."""
    from urllib.parse import urlsplit

    host = urlsplit(TEST_DATABASE_URL).hostname
    if host not in ("localhost", "127.0.0.1"):
        raise RuntimeError("TEST_DATABASE_URL precisa apontar para localhost/127.0.0.1.")
    for nome in ("DATABASE_URL", "DATABASE_URL_HOMOLOGACAO"):
        if os.getenv(nome) and os.getenv(nome) == TEST_DATABASE_URL:
            raise RuntimeError(f"TEST_DATABASE_URL não pode ser igual a {nome}.")


def conectar():
    _validar_destino()
    import psycopg2

    return psycopg2.connect(TEST_DATABASE_URL)


def criar_banco_limpo(cur):
    """Derruba os schemas do projeto e reaplica tudo. Ponto de extensão para as próximas camadas."""
    for esquema in SCHEMAS:
        cur.execute(f"DROP SCHEMA IF EXISTS {esquema} CASCADE;")
    from setup_db import aplicar_schemas

    aplicar_schemas(cur)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL não definida")
class BancoLimpoTests(unittest.TestCase):
    def setUp(self):
        self.conn = conectar()
        self.cur = self.conn.cursor()
        criar_banco_limpo(self.cur)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_estado_bronze_identifica_faltas_validade_e_primeira_aparicao_da_versao(self):
        from psycopg2.extras import Json
        from load_bronze import carregar_estado_bronze

        def inserir(tabela, id_prop, payload, dias):
            self.cur.execute(
                f"INSERT INTO bronze.{tabela} (id_proposicao, payload, data_extracao) "
                "VALUES (%s, %s, now() - %s * interval '1 day')",
                (id_prop, Json(payload), dias),
            )

        # (idade dos detalhes, idade dos autores, idade dos temas, precisa atualizar).
        casos = {
            1: (3, 2, 2, False),   # Repetir detalhes iguais hoje não invalida autores recentes.
            2: (1, 2, 2, True),    # Falha anterior: ambos anteriores à versão atual.
            3: (1, 2, 0.5, True),  # Só autores anteriores à versão atual.
            4: (1, 0.5, 2, True),  # Só temas anteriores à versão atual.
            5: (9, 8, 1, True),    # Autores vencidos há mais de 7 dias.
            6: (9, 1, 8, True),    # Temas vencidos há mais de 7 dias.
            7: (2, None, 1, True), # Autores ausentes.
            8: (2, 1, None, True), # Temas ausentes.
            9: (2, None, None, True),
            10: (8, 7, 7, False),  # Exatamente 7 dias ainda está dentro do prazo.
            11: (2, 1, 1, False),  # Snapshots antigos não vencem as últimas cargas.
            12: (1, 1, 1, False),  # Igual à primeira aparição é suficiente.
        }
        for id_prop, (detalhes, autores, temas, _) in casos.items():
            if id_prop == 2:
                inserir("proposicoes_json", id_prop, {"id": id_prop, "versao": "anterior"}, 4)
            inserir("proposicoes_json", id_prop, {"id": id_prop}, detalhes)
            for tabela, dias in (("autores_json", autores), ("temas_json", temas)):
                if dias is not None:
                    if id_prop == 11:
                        inserir(tabela, id_prop, [], 10)
                    inserir(tabela, id_prop, [], dias)
        inserir("proposicoes_json", 1, {"id": 1}, 0)
        inserir("autores_json", 13, [], 1)  # Sem detalhes, não entra no estado.
        inserir("temas_json", 13, [], 1)
        # Empate de timestamp: o último insert é o snapshot atual.
        inserir("proposicoes_json", 14, {"id": 14, "versao": "anterior"}, 1)
        inserir("proposicoes_json", 14, {"id": 14}, 1)
        inserir("autores_json", 14, [], 0)
        inserir("temas_json", 14, [], 0)

        # A→B→A: autores/temas gravados durante B não valem para o A que voltou (15);
        # gravados depois da volta de A, valem (16).
        for id_prop, dias_cargas in ((15, 2), (16, 0.5)):
            inserir("proposicoes_json", id_prop, {"id": id_prop}, 5)
            inserir("proposicoes_json", id_prop, {"id": id_prop, "versao": "B"}, 3)
            inserir("proposicoes_json", id_prop, {"id": id_prop}, 1)
            inserir("proposicoes_json", id_prop, {"id": id_prop}, 0)
            inserir("autores_json", id_prop, [], dias_cargas)
            inserir("temas_json", id_prop, [], dias_cargas)

        estado = carregar_estado_bronze(self.conn, list(range(1, 17)))
        self.assertEqual(estado, {
            **{id_prop: ({"id": id_prop}, precisa) for id_prop, (_, _, _, precisa) in casos.items()},
            14: ({"id": 14}, False),
            15: ({"id": 15}, True),
            16: ({"id": 16}, False),
        })

    def test_schemas_existem(self):
        self.cur.execute("SELECT nspname FROM pg_namespace WHERE nspname = ANY(%s)", (["bronze", "silver", "gold", "api", "api_cache"],))
        self.assertEqual({l[0] for l in self.cur.fetchall()}, {"bronze", "silver", "gold", "api", "api_cache"})

    def test_aplicar_schemas_e_idempotente(self):
        from setup_db import aplicar_schemas

        aplicar_schemas(self.cur)
        self.conn.commit()

    def test_alerta_pauta_distingue_o_status_avisado(self):
        # Pauta avisada como Agendado de manhã e que vira Adiada no mesmo horário precisa sair de novo.
        # O fluxo antigo grava sem status: o padrão é 'Agendado'.
        self.cur.execute("""INSERT INTO bronze.alerta_pauta (dia, id_evento, id_proposicao, data_hora_inicio)
            VALUES (current_date, 1, 2, '2026-11-06 10:00')""")
        self.cur.execute("""INSERT INTO bronze.alerta_pauta (dia, id_evento, id_proposicao, data_hora_inicio, status_alerta)
            VALUES (current_date, 1, 2, '2026-11-06 10:00', 'Adiada')""")
        self.cur.execute("SELECT status_alerta FROM bronze.alerta_pauta ORDER BY status_alerta")
        self.assertEqual([r[0] for r in self.cur.fetchall()], ["Adiada", "Agendado"])
        self.conn.commit()

    def test_alerta_pauta_migra_a_chave_antiga(self):
        # Banco já em produção tem a chave sem status: o setup_db migra sem perder linhas.
        from setup_db import aplicar_schemas

        self.cur.execute("ALTER TABLE bronze.alerta_pauta DROP CONSTRAINT alerta_pauta_pkey")
        self.cur.execute("ALTER TABLE bronze.alerta_pauta DROP COLUMN status_alerta")
        self.cur.execute("ALTER TABLE bronze.alerta_pauta ADD PRIMARY KEY (dia, id_evento, id_proposicao, data_hora_inicio)")
        self.cur.execute("""INSERT INTO bronze.alerta_pauta (dia, id_evento, id_proposicao, data_hora_inicio)
            VALUES (current_date, 1, 2, '2026-11-06 10:00')""")
        self.conn.commit()
        aplicar_schemas(self.cur)
        self.conn.commit()
        self.cur.execute("SELECT status_alerta FROM bronze.alerta_pauta")
        self.assertEqual(self.cur.fetchall(), [("Agendado",)])
        self.cur.execute("""SELECT array_agg(a.attname::text ORDER BY a.attname) FROM pg_constraint c
            JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
            WHERE c.conrelid = 'bronze.alerta_pauta'::regclass AND c.contype = 'p'""")
        self.assertEqual(self.cur.fetchone()[0], ["data_hora_inicio", "dia", "id_evento", "id_proposicao", "status_alerta"])

    def test_gestao_sobrevive_a_novo_setup(self):
        from setup_db import aplicar_schemas

        self.cur.execute("INSERT INTO gestao.projeto (uuid) VALUES ('00000000-0000-0000-0000-000000000001')")
        self.cur.execute("INSERT INTO gestao.decisao_projeto (uuid_projeto, relevancia, prioridade) VALUES ('00000000-0000-0000-0000-000000000001', 'SIM', true)")
        self.conn.commit()
        aplicar_schemas(self.cur)
        self.conn.commit()
        self.cur.execute("SELECT relevancia, prioridade FROM gestao.decisao_projeto")
        self.assertEqual(self.cur.fetchall(), [("SIM", True)])
        self.cur.execute("SELECT count(*) FROM gestao.situacao_encerramento")
        self.assertEqual(self.cur.fetchone()[0], 6)

    def test_historico_imutavel(self):
        import psycopg2

        self.cur.execute("INSERT INTO gestao.projeto (uuid) VALUES ('00000000-0000-0000-0000-000000000001')")
        self.cur.execute("INSERT INTO gestao.historico_alteracao (uuid_projeto, operacao, origem) VALUES ('00000000-0000-0000-0000-000000000001', 'criar', 'aplicacao')")
        self.conn.commit()
        for comando in ("UPDATE gestao.historico_alteracao SET operacao = 'x'", "DELETE FROM gestao.historico_alteracao", "TRUNCATE gestao.historico_alteracao"):
            with self.assertRaises(psycopg2.Error, msg=comando):
                self.cur.execute(comando)
            self.conn.rollback()
        self.cur.execute("SELECT count(*) FROM gestao.historico_alteracao")
        self.assertEqual(self.cur.fetchone()[0], 1)

    def test_anon_sem_acesso_a_gestao(self):
        import psycopg2

        self.cur.execute("SET ROLE anon")
        with self.assertRaises(psycopg2.errors.InsufficientPrivilege):
            self.cur.execute("SELECT * FROM gestao.projeto")
        self.conn.rollback()
        for papel in ("anon", "authenticated"):
            self.cur.execute("SELECT has_table_privilege(%s, 'gestao.projeto', 'SELECT')", (papel,))
            self.assertFalse(self.cur.fetchone()[0], papel)

    def test_prioridade_exige_relevancia_sim(self):
        import psycopg2

        self.cur.execute("INSERT INTO gestao.projeto (uuid) VALUES ('00000000-0000-0000-0000-000000000001')")
        with self.assertRaises(psycopg2.errors.CheckViolation):
            self.cur.execute("INSERT INTO gestao.decisao_projeto (uuid_projeto, relevancia, prioridade) VALUES ('00000000-0000-0000-0000-000000000001', 'NAO', true)")
        self.conn.rollback()
        # relevância pendente (NULL) também não admite prioridade
        with self.assertRaises(psycopg2.errors.CheckViolation):
            self.cur.execute("INSERT INTO gestao.decisao_projeto (uuid_projeto, relevancia, prioridade) VALUES ('00000000-0000-0000-0000-000000000001', NULL, true)")
        self.conn.rollback()

    def test_unaccent_disponivel(self):
        self.cur.execute("SELECT extensions.unaccent('suínos')")
        self.assertEqual(self.cur.fetchone()[0], "suinos")



FIXTURE_GESTAO = Path(__file__).resolve().parent / "fixtures" / "gestao" / "silver_sintetica.sql"
ATOR = "00000000-0000-0000-0000-0000000000aa"
FUNCOES_APP = (
    "gestao.confirmar_movimentacoes(uuid, jsonb, uuid, text)",
    "gestao.salvar_decisao(uuid, bigint, int, jsonb, uuid, text)",
    "gestao.avaliar(bigint, text, int, uuid, text)",
    "gestao.desfazer_avaliacao(bigint, uuid, text)",
    "gestao.solicitar_inclusao(text, text, uuid, text)",
    "gestao.tentar_inclusao_agora(bigint, uuid, text)",
)
FUNCOES_N8N = (
    "gestao.reivindicar_inclusao(bigint)",
    "gestao.registrar_inclusao_resolvida(bigint, bigint)",
    "gestao.concluir_inclusoes()",
    "gestao.falhar_inclusao(bigint, text, boolean)",
)
FUNCOES_INTERNAS = FUNCOES_N8N + (
    "gestao.gravar_decisao(uuid, bigint, int, jsonb, uuid, text, text)",
    "gestao.aplicar_falha_inclusao(bigint, text, boolean)",
)
COLUNAS_PAINEL = ["id_proposicao", "casa", "uuid_projeto", "relevancia", "posicao", "prioridade", "em_carteira"]


def uuid_teste(n):
    return f"00000000-0000-0000-0000-{n:012d}"


class _ComDados(unittest.TestCase):
    """Banco limpo + silver sintética + cache atualizado (como no fim de uma carga)."""

    def setUp(self):
        self.conn = conectar()
        self.cur = self.conn.cursor()
        criar_banco_limpo(self.cur)
        self.cur.execute(FIXTURE_GESTAO.read_text(encoding="utf-8"))
        self.atualizar_cache()
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def atualizar_cache(self):
        import load_api

        load_api.atualizar_cache(self.cur)

    def decidir(self, uuid, ids, relevancia=None, prioridade=None, posicao=None):
        """Decisão gravada direto nas tabelas (como a migração), para montar cenários."""
        self.cur.execute("INSERT INTO gestao.projeto (uuid) VALUES (%s) ON CONFLICT DO NOTHING", (uuid,))
        for id_prop in ids:
            self.cur.execute(
                "INSERT INTO gestao.projeto_proposicao (id_proposicao, uuid_projeto, origem) VALUES (%s, %s, 'migracao')",
                (id_prop, uuid))
        self.cur.execute(
            "INSERT INTO gestao.decisao_projeto (uuid_projeto, relevancia, prioridade, posicao) VALUES (%s, %s, %s, %s)",
            (uuid, relevancia, prioridade, posicao))

    def projeto(self, id_proposicao, *colunas):
        self.cur.execute(
            f"SELECT {', '.join(colunas)} FROM contrato.vw_projeto WHERE %s = ANY(ids_proposicao)", (id_proposicao,))
        linhas = self.cur.fetchall()
        self.assertEqual(len(linhas), 1, f"projeto de {id_proposicao}")
        return linhas[0] if len(colunas) > 1 else linhas[0][0]

    def chamar(self, funcao, *args):
        from psycopg2.extras import Json

        args = [Json(a) if isinstance(a, dict) else a for a in args]
        self.cur.execute(f"SELECT {funcao}({', '.join(['%s'] * len(args))})", args)
        return self.cur.fetchone()[0]

    def assertErroDominio(self, mensagem, funcao, *args):
        import psycopg2

        with self.assertRaises(psycopg2.Error) as ctx:
            self.chamar(funcao, *args)
        self.conn.rollback()
        self.assertEqual(ctx.exception.pgcode, "P0001")
        self.assertEqual(ctx.exception.diag.message_primary, mensagem)

    def contar(self, sql, *params):
        self.cur.execute(sql, params)
        return self.cur.fetchone()[0]


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL não definida")
class ContratosTests(_ComDados):
    def test_corte_de_12_meses_e_elegibilidade(self):
        # CA04: prioridade antiga continua ativa; parado sai; volta com movimento recente
        self.decidir(uuid_teste(1), [900001], "SIM", True)
        self.decidir(uuid_teste(2), [900002], "SIM")
        self.decidir(uuid_teste(3), [900003], "SIM")
        self.decidir(uuid_teste(4), [900004], "NAO")
        cols = ("elegivel", "em_carteira", "motivo_historico")
        self.assertEqual(self.projeto(900001, *cols), (True, True, None))
        self.assertEqual(self.projeto(900002, *cols), (True, False, "parado há mais de 12 meses"))
        self.assertEqual(self.projeto(900003, *cols), (True, False, "sem data"))
        self.assertEqual(self.projeto(900004, *cols), (False, False, "marcado NÃO"))
        # acompanhada sem decisão é elegível pelo acompanhamento; keyword antiga sem decisão não aparece
        self.assertEqual(self.projeto(900032, "uuid_projeto", "em_carteira"), (None, True))
        self.assertEqual(self.projeto(900033, *cols, "pendente_avaliacao"), (False, False, None, False))

        self.cur.execute("UPDATE silver.proposicao SET data_ultima_movimentacao = (now() AT TIME ZONE 'America/Sao_Paulo') - interval '1 day' WHERE id_proposicao = 900002")
        self.atualizar_cache()
        self.cur.execute(f"UPDATE gestao.decisao_projeto SET prioridade = true WHERE uuid_projeto = '{uuid_teste(3)}'")
        self.assertEqual(self.projeto(900002, *cols), (True, True, None))
        self.assertEqual(self.projeto(900003, *cols), (True, True, None))  # prioridade sem data fica ativa

    def test_encerramento_entre_casas(self):
        # sem UUID nem acompanhamento: remessa/divergência não poluem a lista do mantenedor
        self.assertFalse(self.projeto(900007, "a_conferir"))
        self.decidir(uuid_teste(5), [900005, 1990000005], "SIM")
        self.decidir(uuid_teste(6), [900006], "SIM", True)
        self.decidir(uuid_teste(16), [1990000016], "SIM")
        self.decidir(uuid_teste(7), [900007], "NAO")  # conferência independe de relevância/elegibilidade
        self.decidir(uuid_teste(8), [900008, 1990000008], "SIM")
        cols = ("encerrado", "em_carteira", "motivo_historico", "motivos_conferencia")
        # CA05: versão arquivada não esconde a versão ativa da outra casa
        self.assertEqual(self.projeto(900005, *cols), (False, True, None, []))
        # efetivamente encerrado vai ao histórico, mesmo prioritário
        self.assertEqual(self.projeto(900006, *cols), (True, False, "encerrado", []))
        # Senado casa por texto, sem caixa nem acento
        self.assertEqual(self.projeto(1990000016, *cols), (True, False, "encerrado", []))
        self.assertEqual(self.projeto(900007, *cols), (False, False, "marcado NÃO", ["remessa sem a versão da outra casa carregada"]))
        self.assertEqual(self.projeto(900008, *cols), (False, True, None, ["encerramento divergente entre as versões"]))
        self.cur.execute("SELECT uuid_projeto::text, motivo FROM contrato.vw_conferencia ORDER BY 1")
        self.assertEqual(self.cur.fetchall(), [
            (uuid_teste(7), "remessa sem a versão da outra casa carregada"),
            (uuid_teste(8), "encerramento divergente entre as versões")])

    def test_associacao_pelo_grupo_e_alias(self):
        self.decidir(uuid_teste(11), [900011], "SIM")
        self.cur.execute("SELECT id_proposicao, uuid_projeto::text, chave_agrupamento, associada FROM contrato.vw_versao WHERE chave_projeto = 900011 ORDER BY 1")
        self.assertEqual(self.cur.fetchall(), [
            (900011, uuid_teste(11), uuid_teste(11), True),
            (1990000011, uuid_teste(11), uuid_teste(11), False)])  # inequívoca: associada na leitura
        self.assertEqual(self.projeto(900011, "ids_proposicao", "relevancia"), ([900011, 1990000011], "SIM"))
        # sem UUID: chave derivada 'k' || chave_projeto
        self.assertEqual(self.projeto(900021, "chave_agrupamento", "uuid_projeto", "revisao"), ("k900021", None, 0))
        # alias da reconciliação: segue substituido_por
        self.decidir(uuid_teste(15), [], "SIM")
        self.decidir(uuid_teste(14), [900014], "NAO")
        self.cur.execute(f"UPDATE gestao.projeto SET substituido_por = '{uuid_teste(15)}' WHERE uuid = '{uuid_teste(14)}'")
        self.assertEqual(self.projeto(900014, "uuid_projeto::text", "relevancia"), (uuid_teste(15), "SIM"))

    def test_conferencia_de_uuids_divergentes(self):
        # CA14: UUIDs diferentes no mesmo grupo; UUID com versões em grupos diferentes
        self.decidir(uuid_teste(12), [900012], "SIM", True)
        self.decidir(uuid_teste(13), [1990000012], "NAO")
        self.decidir(uuid_teste(20), [900013, 1990000013], "SIM")
        self.cur.execute("SELECT uuid_projeto::text, ids_proposicao, relevancia, motivos_conferencia FROM contrato.vw_projeto WHERE a_conferir ORDER BY 1")
        self.assertEqual(self.cur.fetchall(), [
            (uuid_teste(12), [900012], "SIM", ["versões do grupo com projetos diferentes"]),
            (uuid_teste(13), [1990000012], "NAO", ["versões do grupo com projetos diferentes"]),
            (uuid_teste(20), [900013, 1990000013], "SIM", ["projeto com versões em grupos diferentes"])])

    def test_vinculo_novo_entre_projetos_nao_funde_decisoes(self):
        self.decidir(uuid_teste(11), [900011], "SIM", True, "A favor")
        self.decidir(uuid_teste(12), [900012], "NAO", None, "Contra")
        self.conn.commit()
        # o pipeline liga os dois grupos (vínculo novo): nada é fundido, tudo vai à conferência
        self.cur.execute("INSERT INTO silver.proposicao_vinculo VALUES (900012, 1990000011, 'revisora')")
        self.atualizar_cache()
        self.conn.commit()
        self.cur.execute("SELECT chave_agrupamento, relevancia, posicao, a_conferir FROM contrato.vw_projeto WHERE 900011 = ANY(chaves_projeto) ORDER BY 1")
        self.assertEqual(self.cur.fetchall(), [
            (uuid_teste(11), "SIM", "A favor", True),
            (uuid_teste(12), "NAO", "Contra", True),
            ("k900011", None, None, True)])  # versões sem associação não escolhem lado
        self.assertErroDominio("projeto_a_conferir", "gestao.salvar_decisao", None, 1990000011, 0, {"relevancia": "SIM"}, ATOR, "Ana")
        # editar pela versão associada vale só para o seu UUID e não puxa as versões soltas do grupo
        r = self.chamar("gestao.salvar_decisao", None, 900011, 1, {"acao": "Conferir vínculo"}, ATOR, "Ana")
        self.assertEqual((r["uuid_projeto"], r["revisao"]), (uuid_teste(11), 2))
        self.assertEqual(self.contar("SELECT count(*) FROM gestao.projeto_proposicao WHERE id_proposicao >= 1000000000"), 0)
        self.conn.rollback()
        self.cur.execute("SELECT uuid_projeto::text, relevancia, prioridade, revisao FROM gestao.decisao_projeto ORDER BY 1")
        self.assertEqual(self.cur.fetchall(), [(uuid_teste(11), "SIM", True, 1), (uuid_teste(12), "NAO", None, 1)])

    def test_urgencia_por_pauta(self):
        self.decidir(uuid_teste(9), [900009], "SIM")
        self.assertFalse(self.projeto(900009, "urgente_pauta"))  # sem prioridade
        self.cur.execute(f"UPDATE gestao.decisao_projeto SET prioridade = true WHERE uuid_projeto = '{uuid_teste(9)}'")
        urgente, quando, orgao = self.projeto(900009, "urgente_pauta", "proxima_pauta_em", "proxima_pauta_orgao")
        self.assertTrue(urgente)
        self.assertEqual(orgao, "CAPADR")
        self.assertEqual(quando.hour, 10)
        hoje = "(now() AT TIME ZONE 'America/Sao_Paulo')::date"
        casos = [
            ("Adiada", f"{hoje} + 3 + time '10:00'", False),
            ("Cancelada", f"{hoje} + 3 + time '10:00'", False),
            ("Convocada", f"({hoje} + 15)::timestamp", False),       # fim exclusivo
            ("Convocada", f"({hoje} + 15)::timestamp - interval '1 minute'", True),
            ("Convocada", f"{hoje}::timestamp", True),               # início de hoje, inclusivo
            (None, f"{hoje} + 3 + time '10:00'", False),             # sem status não é agendada
            ("Encerrada", f"{hoje} + 3 + time '10:00'", False),
            ("Encerrada (Final)", f"{hoje} + 3 + time '10:00'", False),
            ("Realizada", f"{hoje} + 3 + time '10:00'", False),
            ("Convocada", f"{hoje}::timestamp - interval '1 minute'", False),
        ]
        for situacao, inicio, esperado in casos:
            self.cur.execute(f"UPDATE silver.evento SET situacao = %s, data_hora_inicio = {inicio} WHERE id_evento = 9100001", (situacao,))
            self.atualizar_cache()
            self.assertEqual(self.projeto(900009, "urgente_pauta"), esperado, (situacao, inicio))
        # pauta da vw_pauta com o status na leitura
        self.cur.execute("SELECT chave_agrupamento, status_alerta FROM contrato.vw_pauta")
        self.assertEqual(self.cur.fetchall(), [(uuid_teste(9), "Encerrado sem votação")])

    def test_conferencia_suspende_urgencia(self):
        self.decidir(uuid_teste(9), [900009], "SIM", True)
        self.assertTrue(self.projeto(900009, "urgente_pauta"))
        # a versão passa a "remessa" sem a outra casa carregada: vai à conferência, sem urgência automática
        self.cur.execute("UPDATE silver.proposicao SET cod_situacao = 926 WHERE id_proposicao = 900009")
        self.atualizar_cache()
        self.assertEqual(self.projeto(900009, "a_conferir", "urgente_pauta", "em_carteira"), (True, False, True))

    def test_agenda_futura_nao_aplica_corte(self):
        # RN06: elegível, sem prioridade, parado há 2 anos, com pauta agendada daqui a 40 dias → Ativas
        self.decidir(uuid_teste(2), [900002], "SIM")
        self.assertFalse(self.projeto(900002, "em_carteira"))
        self.cur.execute("""INSERT INTO silver.evento (id_evento, data_hora_inicio, descricao_tipo, situacao, sigla_orgao)
            SELECT 9100002, (now() AT TIME ZONE 'America/Sao_Paulo')::date + 40 + time '14:00', 'Reunião Deliberativa', 'Convocada', 'CCJC'""")
        self.cur.execute("INSERT INTO silver.evento_pauta (id_evento, ordem, id_proposicao, votado) VALUES (9100002, 1, 900002, false)")
        self.atualizar_cache()
        self.assertEqual(self.projeto(900002, "em_carteira", "motivo_historico", "urgente_pauta", "proxima_pauta_orgao"),
                         (True, None, False, "CCJC"))
        # reunião que não está agendada (encerrada) não segura o projeto nas Ativas
        self.cur.execute("UPDATE silver.evento SET situacao = 'Encerrada' WHERE id_evento = 9100002")
        self.atualizar_cache()
        self.assertEqual(self.projeto(900002, "em_carteira", "motivo_historico"), (False, "parado há mais de 12 meses"))

    def test_fila_de_avaliacao(self):
        self.assertEqual(self.projeto(900031, "pendente_avaliacao", "em_carteira", "id_proposicao_recente"), (True, False, 900031))
        self.assertFalse(self.projeto(900032, "pendente_avaliacao"))  # acompanhada: elegível, não pendente
        self.assertFalse(self.projeto(900033, "pendente_avaliacao"))  # fora do radar
        resultado = self.chamar("gestao.avaliar", 900031, "SIM", 0, ATOR, "Ana")
        self.assertEqual((resultado["relevancia"], resultado["revisao"], resultado["criado"]), ("SIM", 1, True))
        self.assertEqual(self.projeto(900031, "pendente_avaliacao", "em_carteira"), (False, True))


    def test_frescor(self):
        self.cur.execute("INSERT INTO bronze.controle_execucao (tipo_carga, data_inicio_janela, data_fim_janela, executado_em) VALUES ('incremental', current_date, current_date, now() + interval '1 minute'), ('incremental_senado', current_date, current_date, now())")
        self.cur.execute("SELECT falha_diaria, falha_senado, falha_api FROM contrato.vw_frescor")
        self.assertEqual(self.cur.fetchone(), (False, False, True))  # cache anterior à carga diária
        self.conn.commit()
        self.atualizar_cache()
        self.cur.execute("UPDATE bronze.controle_execucao SET executado_em = now() + interval '2 minutes' WHERE tipo_carga = 'atualizacao_api' AND executado_em = now()")
        self.cur.execute("SELECT falha_api, ultima_atualizacao_api IS NOT NULL FROM contrato.vw_frescor")
        self.assertEqual(self.cur.fetchone(), (False, True))
        self.cur.execute("SELECT ultima_atualizacao_api IS NOT NULL FROM api.vw_ultima_carga")
        self.assertTrue(self.cur.fetchone()[0])


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL não definida")
class LinksOficiaisTests(_ComDados):
    def test_link_oficial_por_versao_nas_views_do_app(self):
        # O app mostra o número como link para o site oficial em todas as listas (feedback F1).
        self.cur.execute("""UPDATE silver.proposicao SET link_direto =
            'https://www.camara.leg.br/propostas-legislativas/' || id_proposicao WHERE casa = 'CD'""")
        self.atualizar_cache()
        for view in ("contrato.vw_tramitacao", "contrato.vw_pauta",
                     "contrato.vw_movimentacao_maior", "contrato.vw_inclusao"):
            divergentes = self.contar(f"""SELECT count(*) FROM {view} x
                JOIN contrato.vw_versao v USING (id_proposicao)
                WHERE x.link_direto IS DISTINCT FROM v.link_direto""")
            self.assertEqual(divergentes, 0, view)
        for view in ("contrato.vw_tramitacao", "contrato.vw_movimentacao_maior"):
            self.assertGreater(self.contar(f"SELECT count(*) FROM {view} WHERE link_direto IS NOT NULL"), 0, view)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL não definida")
class ArquivamentoTests(_ComDados):
    def test_502_encerra_e_640_devolve_a_carteira(self):
        self.decidir(uuid_teste(41), [900041], "SIM", True)
        self.decidir(uuid_teste(42), [900042], "SIM")
        self.assertEqual(self.projeto(900041, "encerrado", "em_carteira", "motivo_historico"),
                         (True, False, "encerrado"))
        self.assertEqual(self.projeto(900042, "encerrado", "em_carteira"), (False, True))
        quantidade = self.contar("SELECT count(*) FROM api_cache.vw_monitoramento")
        self.cur.execute("""INSERT INTO silver.tramitacao
            (id_proposicao, sequencia, casa, data_hora, cod_tipo_tramitacao, descricao_tramitacao)
            SELECT 900041, 2, 'CD', data_hora + interval '1 hour', '640', 'Desarquivamento'
            FROM silver.tramitacao WHERE id_proposicao = 900041 AND sequencia = 1""")
        self.atualizar_cache()
        self.assertEqual(self.projeto(900041, "encerrado", "em_carteira"), (False, True))
        self.assertEqual(self.contar("SELECT count(*) FROM api_cache.vw_monitoramento"), quantidade)
        # O arquivamento antigo continua registrado como movimento maior não confirmado
        # (se entra na fila depende da referência do projeto, coberta nos testes de movimentações).
        self.assertEqual(self.contar("""SELECT count(*) FROM contrato.vw_movimentacao_maior
            WHERE id_proposicao = 900041 AND sequencia = 1 AND NOT confirmada"""), 1)

    def test_versao_ativa_na_outra_casa_e_remessa_mantem_projeto_ativo(self):
        self.decidir(uuid_teste(43), [900043, 1990000043], "SIM")
        self.decidir(uuid_teste(44), [900044], "SIM")
        for id_prop in (900043, 900044):
            self.assertEqual(self.projeto(id_prop, "encerrado", "em_carteira"), (False, True), id_prop)
        self.cur.execute("SELECT tipo_encerramento FROM contrato.vw_versao WHERE id_proposicao = 900044")
        self.assertEqual(self.cur.fetchone()[0], "remessa")

    def test_senado_usa_texto_da_ultima_tramitacao_sem_falsos_positivos(self):
        casos = ((1990000041, True), (1990000042, False), (1990000044, False),
                 (1990000045, True), (1990000046, False))
        for numero, (id_prop, encerrado) in enumerate(casos, 101):
            with self.subTest(id_proposicao=id_prop):
                self.decidir(uuid_teste(numero), [id_prop], "SIM")
                self.assertEqual(self.projeto(id_prop, "encerrado", "em_carteira"),
                                 (encerrado, not encerrado))
        self.cur.execute("""INSERT INTO silver.tramitacao
            (id_proposicao, sequencia, casa, data_hora, descricao_tramitacao)
            SELECT 1990000042, 2, 'SF', data_hora + interval '1 hour', 'ARQUÍVADO ao final'
            FROM silver.tramitacao WHERE id_proposicao = 1990000042 AND sequencia = 1""")
        self.atualizar_cache()
        self.assertTrue(self.projeto(1990000042, "encerrado"))
        self.cur.execute("""INSERT INTO silver.tramitacao
            (id_proposicao, sequencia, casa, data_hora, descricao_tramitacao)
            SELECT 1990000042, 3, 'SF', data_hora, 'Desarquivada'
            FROM silver.tramitacao WHERE id_proposicao = 1990000042 AND sequencia = 2""")
        self.atualizar_cache()
        self.assertFalse(self.projeto(1990000042, "encerrado"))

    def test_encerrada_nao_fica_pendente_nem_some_do_cache(self):
        self.assertEqual(self.projeto(900041, "em_radar", "encerrado", "pendente_avaliacao"),
                         (True, True, False))
        self.assertEqual(self.contar("SELECT count(*) FROM api_cache.vw_monitoramento"),
                         self.contar("SELECT count(*) FROM gold.vw_monitoramento"))
        self.assertEqual(self.contar("SELECT count(*) FROM api_cache.vw_monitoramento WHERE id_proposicao = 900041"), 1)
        self.cur.execute("UPDATE silver.proposicao SET cod_situacao = 923 WHERE id_proposicao = 900031")
        self.atualizar_cache()
        self.assertEqual(self.projeto(900031, "encerrado", "pendente_avaliacao"), (True, False))

    def test_ultima_tramitacao_ordena_por_data_e_desempata_por_sequencia(self):
        # Sequência maior com data antiga não supera a 640; NULL também não supera data conhecida.
        self.cur.execute("""INSERT INTO silver.tramitacao
            (id_proposicao, sequencia, casa, data_hora, cod_tipo_tramitacao, descricao_tramitacao)
            SELECT 900042, 3, 'CD', data_hora - interval '1 day', '502', 'Arquivamento antigo'
            FROM silver.tramitacao WHERE id_proposicao = 900042 AND sequencia = 2""")
        self.atualizar_cache()
        self.assertFalse(self.projeto(900042, "encerrado"))
        self.cur.execute("""INSERT INTO silver.tramitacao
            (id_proposicao, sequencia, casa, data_hora, cod_tipo_tramitacao, descricao_tramitacao)
            SELECT 900042, 4, 'CD', data_hora, '502', 'Novo arquivamento'
            FROM silver.tramitacao WHERE id_proposicao = 900042 AND sequencia = 2""")
        self.cur.execute("""INSERT INTO silver.tramitacao
            (id_proposicao, sequencia, casa, cod_tipo_tramitacao)
            VALUES (900042, 5, 'CD', '640')""")
        self.atualizar_cache()
        self.assertTrue(self.projeto(900042, "encerrado"))
        self.cur.execute("""SELECT u.cod_tipo_tramitacao, u.descricao_tramitacao,
                   u.data_hora = t.data_hora, u.arquivada
            FROM api_cache.vw_ultima_tramitacao u JOIN silver.tramitacao t USING (id_proposicao)
            WHERE u.id_proposicao = 900042 AND t.sequencia = 4""")
        self.assertEqual(self.cur.fetchall(), [("502", "Novo arquivamento", True, True)])
        # O código novo foi acrescentado ao final da gold, preservando as colunas existentes.
        self.cur.execute("SELECT * FROM gold.vw_tramitacoes LIMIT 0")
        self.assertEqual(self.cur.description[-1].name, "cod_tipo_tramitacao")
        self.assertIsNone(self.contar("SELECT to_regclass('api.vw_ultima_tramitacao')"))

    def test_projecao_n8n_privada_com_estado_do_projeto(self):
        import psycopg2

        self.decidir(uuid_teste(43), [900043, 1990000043], "SIM")
        self.conn.commit()
        self.cur.execute("SET ROLE legislativo_n8n_leitura")
        self.cur.execute("""SELECT id_proposicao, chave_agrupamento, uuid_projeto::text,
                   encerrado, data_ultima_tramitacao IS NOT NULL
            FROM contrato.vw_encerramento_n8n WHERE id_proposicao IN (900043, 1990000043)
            ORDER BY id_proposicao""")
        self.assertEqual(self.cur.fetchall(), [
            (900043, uuid_teste(43), uuid_teste(43), False, True),
            (1990000043, uuid_teste(43), uuid_teste(43), False, True)])
        self.cur.execute("RESET ROLE")
        for papel in ("anon", "authenticated", "legislativo_app", "legislativo_n8n"):
            self.assertFalse(self.contar("SELECT has_table_privilege(%s, 'contrato.vw_encerramento_n8n', 'SELECT')", papel))
            self.cur.execute(f"SET ROLE {papel}")
            with self.assertRaises(psycopg2.errors.InsufficientPrivilege):
                self.cur.execute("SELECT * FROM contrato.vw_encerramento_n8n")
            self.conn.rollback()


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL não definida")
class SnapshotCarteiraTests(_ComDados):
    def foto(self):
        self.cur.execute("""SELECT chave_agrupamento, uuid_projeto::text, em_carteira, motivo_historico
            FROM contrato.vw_snapshot_carteira
            WHERE dia = (now() AT TIME ZONE 'America/Sao_Paulo')::date ORDER BY 1""")
        return self.cur.fetchall()

    def test_dia_e_de_brasilia_independente_do_fuso_da_sessao(self):
        self.cur.execute("SET TIME ZONE 'Pacific/Kiritimati'")
        self.chamar("gestao.gravar_snapshot_carteira")
        self.cur.execute("""SELECT DISTINCT dia, dia = (now() AT TIME ZONE 'America/Sao_Paulo')::date
            FROM gestao.snapshot_carteira""")
        linhas = self.cur.fetchall()
        self.assertEqual(len(linhas), 1)
        self.assertTrue(linhas[0][1])

    def test_foto_repete_sem_duplicar_e_reflete_o_ultimo_estado(self):
        self.decidir(uuid_teste(2), [900002], "SIM")
        self.chamar("gestao.gravar_snapshot_carteira")
        primeira = self.foto()
        self.assertIn(("k900032", None, True, None), primeira)  # acompanhada sem UUID
        self.assertIn((uuid_teste(2), uuid_teste(2), False, "parado há mais de 12 meses"), primeira)
        self.chamar("gestao.gravar_snapshot_carteira")
        self.assertEqual(self.foto(), primeira)
        self.cur.execute("UPDATE gestao.decisao_projeto SET prioridade = true WHERE uuid_projeto = %s", (uuid_teste(2),))
        self.chamar("gestao.gravar_snapshot_carteira")
        self.assertEqual(len(self.foto()), len(primeira))
        self.assertIn((uuid_teste(2), uuid_teste(2), True, None), self.foto())
        self.cur.execute("""SELECT chave_agrupamento, uuid_projeto::text, em_carteira, motivo_historico
            FROM contrato.vw_projeto ORDER BY 1""")
        atual = self.cur.fetchall()
        self.assertEqual(self.foto(), atual)

    def test_substitui_foto_inteira_apos_reconciliar_e_preserva_dias_anteriores(self):
        self.decidir(uuid_teste(11), [900011], "SIM")
        self.decidir(uuid_teste(12), [900012], "SIM")
        self.cur.execute("""INSERT INTO gestao.snapshot_carteira (dia, chave_agrupamento, em_carteira)
            VALUES ((now() AT TIME ZONE 'America/Sao_Paulo')::date - 1, 'antigo', false)""")
        self.chamar("gestao.gravar_snapshot_carteira")
        self.assertIn(uuid_teste(11), [r[0] for r in self.foto()])
        self.cur.execute("UPDATE gestao.projeto SET substituido_por = %s WHERE uuid = %s", (uuid_teste(12), uuid_teste(11)))
        self.chamar("gestao.gravar_snapshot_carteira")
        self.assertNotIn(uuid_teste(11), [r[0] for r in self.foto()])
        self.assertEqual([r[0] for r in self.foto()].count(uuid_teste(12)), 1)
        self.assertEqual(self.contar("SELECT count(*) FROM gestao.snapshot_carteira WHERE chave_agrupamento = 'antigo'"), 1)

    def envelhecer_foto(self):
        """A foto de hoje passa a ser a de ontem (cenário de fotos de dias diferentes)."""
        self.cur.execute("UPDATE gestao.snapshot_carteira SET dia = dia - 1 "
                         "WHERE dia = (now() AT TIME ZONE 'America/Sao_Paulo')::date")

    def chaves_atuais(self, gravada):
        self.cur.execute("SELECT chave_atual FROM contrato.vw_snapshot_chave_atual "
                         "WHERE chave_agrupamento = %s", (gravada,))
        return [r[0] for r in self.cur.fetchall()]

    def test_chave_atual_de_hoje_e_a_chave_gravada(self):
        self.decidir(uuid_teste(2), [900002], "SIM")
        self.chamar("gestao.gravar_snapshot_carteira")
        self.assertEqual(self.contar("""SELECT count(*) FROM contrato.vw_snapshot_carteira s
            JOIN contrato.vw_snapshot_chave_atual USING (chave_agrupamento)
            WHERE chave_atual IS DISTINCT FROM chave_agrupamento"""), 0)
        self.assertEqual(self.contar("SELECT count(*) FROM contrato.vw_snapshot_chave_atual"),
                         self.contar("SELECT count(DISTINCT chave_agrupamento) FROM contrato.vw_snapshot_carteira"))

    def test_chave_atual_segue_o_projeto_que_ganhou_uuid_depois_da_foto(self):
        # Acompanhada sem UUID entra na foto como 'k900032' e só depois ganha UUID.
        self.chamar("gestao.gravar_snapshot_carteira")
        self.envelhecer_foto()
        self.decidir(uuid_teste(40), [900032], "SIM")
        self.chamar("gestao.gravar_snapshot_carteira")
        self.assertEqual(self.projeto(900032, "chave_agrupamento"), uuid_teste(40))
        self.assertEqual(self.chaves_atuais("k900032"), [uuid_teste(40)])
        self.assertEqual(self.chaves_atuais(uuid_teste(40)), [uuid_teste(40)])

    def test_chave_atual_segue_o_uuid_que_substituiu_o_gravado(self):
        self.decidir(uuid_teste(11), [900011], "SIM")
        self.decidir(uuid_teste(12), [900012], "SIM")
        self.cur.execute("""INSERT INTO gestao.snapshot_carteira (dia, chave_agrupamento, em_carteira)
            VALUES ((now() AT TIME ZONE 'America/Sao_Paulo')::date - 9, 'antigo', false)""")
        self.chamar("gestao.gravar_snapshot_carteira")
        self.envelhecer_foto()
        self.cur.execute("UPDATE gestao.projeto SET substituido_por = %s WHERE uuid = %s", (uuid_teste(12), uuid_teste(11)))
        self.chamar("gestao.gravar_snapshot_carteira")
        self.assertEqual(self.chaves_atuais(uuid_teste(11)), [uuid_teste(12)])
        # Chave sem UUID que não é de nenhuma versão conhecida fica como foi gravada.
        self.assertEqual(self.chaves_atuais("antigo"), ["antigo"])

    def test_chave_atual_app_le_e_anon_nao_le(self):
        visao = "contrato.vw_snapshot_chave_atual"
        self.assertTrue(self.contar("SELECT has_table_privilege('legislativo_app', %s, 'SELECT')", visao))
        for papel in ("anon", "authenticated"):
            self.assertFalse(self.contar("SELECT has_table_privilege(%s, %s, 'SELECT')", papel, visao), papel)

    def test_dois_setups_preservam_tabela_foto_e_funcao(self):
        from setup_db import aplicar_schemas

        self.chamar("gestao.gravar_snapshot_carteira")
        primeira = self.foto()
        oid = self.contar("SELECT 'gestao.snapshot_carteira'::regclass::oid")
        self.conn.commit()
        for _ in range(2):
            aplicar_schemas(self.cur)
            self.atualizar_cache()
            self.conn.commit()
            self.assertEqual(self.contar("SELECT 'gestao.snapshot_carteira'::regclass::oid"), oid)
            self.assertEqual(self.foto(), primeira)
            self.chamar("gestao.gravar_snapshot_carteira")
            self.assertEqual(self.foto(), primeira)

    def test_falha_no_insert_reverte_tambem_o_delete(self):
        import psycopg2

        self.chamar("gestao.gravar_snapshot_carteira")
        primeira = self.foto()
        # Simula falha de escrita depois do DELETE, preservando as linhas já existentes.
        self.cur.execute("""ALTER TABLE gestao.snapshot_carteira ADD CONSTRAINT falha_foto
            CHECK (chave_agrupamento <> 'k900032') NOT VALID""")
        self.cur.execute("SAVEPOINT antes_da_foto")
        with self.assertRaises(psycopg2.errors.CheckViolation):
            self.chamar("gestao.gravar_snapshot_carteira")
        self.cur.execute("ROLLBACK TO SAVEPOINT antes_da_foto")
        self.assertEqual(self.foto(), primeira)

    def test_permissoes_da_foto(self):
        import psycopg2

        assinatura = "gestao.gravar_snapshot_carteira()"
        self.assertTrue(self.contar("SELECT has_function_privilege(current_user, %s, 'EXECUTE')", assinatura))
        self.cur.execute("SET ROLE gestao_dono")
        self.chamar("gestao.gravar_snapshot_carteira")  # dono tem SELECT/DELETE/INSERT necessários
        self.cur.execute("RESET ROLE")
        self.cur.execute("SET ROLE legislativo_app")
        self.cur.execute("SELECT count(*) FROM contrato.vw_snapshot_carteira")
        self.assertGreater(self.cur.fetchone()[0], 0)
        self.cur.execute("RESET ROLE")
        self.conn.commit()
        for papel in ("anon", "authenticated", "legislativo_app", "legislativo_n8n", "legislativo_n8n_leitura"):
            self.assertFalse(self.contar("SELECT has_function_privilege(%s, %s, 'EXECUTE')", papel, assinatura))
            for privilegio in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                self.assertFalse(self.contar("SELECT has_table_privilege(%s, 'gestao.snapshot_carteira', %s)", papel, privilegio))
            self.cur.execute(f"SET ROLE {papel}")
            with self.assertRaises(psycopg2.errors.InsufficientPrivilege):
                self.chamar("gestao.gravar_snapshot_carteira")
            self.conn.rollback()
        # Objetos novos desta fase: nada visível pela chave pública (anon/authenticated).
        for papel in ("anon", "authenticated"):
            for objeto in ("contrato.vw_snapshot_carteira", "contrato.vw_encerramento_n8n",
                           "api_cache.vw_ultima_tramitacao"):
                self.assertFalse(self.contar("SELECT has_table_privilege(%s, %s, 'SELECT')", papel, objeto),
                                 (papel, objeto))



@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL não definida")
class FuncoesGestaoTests(_ComDados):
    def test_primeira_decisao_cria_uuid_associa_grupo_e_audita(self):
        r = self.chamar("gestao.salvar_decisao", None, 900021, 0, {"relevancia": "SIM", "posicao": "A favor"}, ATOR, "Ana")
        self.assertTrue(r["criado"])
        self.assertEqual((r["revisao"], r["relevancia"], r["posicao"], r["prioridade"]), (1, "SIM", "A favor", None))
        self.cur.execute("SELECT id_proposicao, uuid_projeto::text, origem FROM gestao.projeto_proposicao ORDER BY 1")
        self.assertEqual(self.cur.fetchall(), [(900021, r["uuid_projeto"], "aplicacao"), (1990000021, r["uuid_projeto"], "aplicacao")])
        self.cur.execute("SELECT operacao, diferencas, origem, ator_id::text, ator_nome, revisao FROM gestao.historico_alteracao")
        self.assertEqual(self.cur.fetchall(), [("salvar_decisao", {
            "relevancia": {"de": None, "para": "SIM"}, "posicao": {"de": None, "para": "A favor"}},
            "aplicacao", ATOR, "Ana", 1)])
        self.assertEqual(self.projeto(900021, "uuid_projeto::text", "revisao", "em_carteira"), (r["uuid_projeto"], 1, True))

    def test_conflito_de_revisao_nao_grava_nada(self):
        # CA02
        r = self.chamar("gestao.salvar_decisao", None, 900021, 0, {"relevancia": "SIM"}, ATOR, "Ana")
        self.conn.commit()
        self.assertErroDominio("conflito_revisao", "gestao.salvar_decisao", None, 900021, 0, {"posicao": "Contra"}, ATOR, "Outra")
        self.assertErroDominio("conflito_revisao", "gestao.salvar_decisao", r["uuid_projeto"], None, 2, {"posicao": "Contra"}, ATOR, "Outra")
        self.assertEqual(self.contar("SELECT count(*) FROM gestao.historico_alteracao"), 1)
        self.assertEqual(self.contar("SELECT count(*) FROM gestao.projeto"), 1)
        r2 = self.chamar("gestao.salvar_decisao", r["uuid_projeto"], None, 1, {"acao": "Falar com o relator"}, ATOR, "Ana")
        self.assertEqual(r2["revisao"], 2)
        self.assertEqual(r2["diferencas"], {"acao": {"de": None, "para": "Falar com o relator"}})
        # sem mudança efetiva: nada gravado, revisão mantida
        r3 = self.chamar("gestao.salvar_decisao", r["uuid_projeto"], None, 2, {"acao": "Falar com o relator"}, ATOR, "Ana")
        self.assertEqual((r3["alterado"], r3["revisao"], r3["historico_id"]), (False, 2, None))
        self.assertEqual(self.contar("SELECT count(*) FROM gestao.historico_alteracao"), 2)

    def test_erro_no_meio_nao_deixa_rastro(self):
        self.assertErroDominio("posicao_invalida", "gestao.salvar_decisao", None, 900021, 0, {"relevancia": "SIM", "posicao": "Talvez"}, ATOR, "Ana")
        self.assertErroDominio("campo_invalido", "gestao.salvar_decisao", None, 900021, 0, {"parecer_x": "a"}, ATOR, "Ana")
        self.assertErroDominio("ator_obrigatorio", "gestao.salvar_decisao", None, 900021, 0, {"relevancia": "SIM"}, None, "Ana")
        self.assertErroDominio("proposicao_nao_encontrada", "gestao.salvar_decisao", None, 123, 0, {"relevancia": "SIM"}, ATOR, "Ana")
        for tabela in ("projeto", "projeto_proposicao", "decisao_projeto", "historico_alteracao"):
            self.assertEqual(self.contar(f"SELECT count(*) FROM gestao.{tabela}"), 0, tabela)

    def test_primeiras_decisoes_simultaneas_criam_um_so_projeto(self):
        import threading

        import psycopg2

        self.chamar("gestao.salvar_decisao", None, 900021, 0, {"relevancia": "SIM"}, ATOR, "Ana")  # transação aberta
        resultado = {}

        def outra_sessao():
            conn = conectar()
            try:
                # entra pela outra versão do mesmo grupo
                conn.cursor().execute("SELECT gestao.salvar_decisao(NULL, 1990000021, 0, '{\"relevancia\": \"NAO\"}', %s, 'Outra')", (ATOR,))
                conn.commit()
                resultado["ok"] = True
            except psycopg2.Error as erro:
                resultado["erro"] = erro.diag.message_primary
            finally:
                conn.close()

        t = threading.Thread(target=outra_sessao)
        t.start()
        t.join(1.5)
        self.assertTrue(t.is_alive(), "a segunda sessão deveria esperar a trava do grupo")
        self.conn.commit()
        t.join(10)
        self.assertEqual(resultado, {"erro": "conflito_revisao"})
        self.assertEqual(self.contar("SELECT count(*) FROM gestao.projeto"), 1)
        self.assertEqual(self.contar("SELECT count(*) FROM gestao.decisao_projeto WHERE relevancia = 'SIM'"), 1)

    def test_rn05_prioridade_e_nao(self):
        self.assertErroDominio("prioridade_exige_sim", "gestao.salvar_decisao", None, 900021, 0, {"prioridade": True}, ATOR, "Ana")
        r = self.chamar("gestao.salvar_decisao", None, 900021, 0, {"relevancia": "SIM", "prioridade": True}, ATOR, "Ana")
        self.conn.commit()
        self.assertEqual(self.contar("SELECT count(*) FROM gestao.decisao_projeto WHERE prioridade_desde IS NOT NULL"), 1)
        self.assertErroDominio("confirmar_retirada_prioridade", "gestao.salvar_decisao", r["uuid_projeto"], None, 1, {"relevancia": "NAO"}, ATOR, "Ana")
        self.assertErroDominio("prioridade_exige_sim", "gestao.salvar_decisao", r["uuid_projeto"], None, 1, {"relevancia": None}, ATOR, "Ana")
        r2 = self.chamar("gestao.salvar_decisao", r["uuid_projeto"], None, 1, {"relevancia": "NAO", "retirar_prioridade": True}, ATOR, "Ana")
        self.assertEqual((r2["relevancia"], r2["prioridade"], r2["revisao"]), ("NAO", False, 2))
        self.assertEqual(r2["diferencas"], {"relevancia": {"de": "SIM", "para": "NAO"}, "prioridade": {"de": True, "para": False}})
        self.assertEqual(self.contar("SELECT count(*) FROM gestao.decisao_projeto WHERE prioridade_desde IS NULL"), 1)

    def test_avaliar_e_desfazer(self):
        a = self.chamar("gestao.avaliar", 900031, "SIM", 0, ATOR, "Ana")
        self.conn.commit()
        d = self.chamar("gestao.desfazer_avaliacao", a["historico_id"], ATOR, "Ana")
        self.assertEqual((d["relevancia"], d["revisao"]), (None, 2))
        self.assertTrue(self.projeto(900031, "pendente_avaliacao"))  # voltou para a fila
        self.conn.commit()
        self.assertErroDominio("desfazer_recusado", "gestao.desfazer_avaliacao", a["historico_id"], ATOR, "Ana")
        # avaliação seguida de outra mudança: desfazer é recusado
        a2 = self.chamar("gestao.avaliar", 900031, "NAO", 2, ATOR, "Ana")
        self.chamar("gestao.salvar_decisao", a2["uuid_projeto"], None, 3, {"posicao": "Contra"}, ATOR, "Ana")
        self.conn.commit()
        self.assertErroDominio("desfazer_recusado", "gestao.desfazer_avaliacao", a2["historico_id"], ATOR, "Ana")
        self.assertErroDominio("desfazer_recusado", "gestao.desfazer_avaliacao", a2["historico_id"] + 1, ATOR, "Ana")  # não é avaliação
        self.assertErroDominio("relevancia_invalida", "gestao.avaliar", 900031, "TALVEZ", 4, ATOR, "Ana")

    def test_inclusao_duplicada_falha_e_retomada(self):
        # CA08
        p = self.chamar("gestao.solicitar_inclusao", "PL 99/2026", "CD:PL 99/2026", ATOR, "Ana")
        self.assertEqual((p["estado"], p["existente"]), ("solicitada", False))
        dup = self.chamar("gestao.solicitar_inclusao", "https://www.camara.leg.br/...", "CD:PL 99/2026", ATOR, "Ana")
        self.assertEqual((dup["id"], dup["existente"], dup["retomado"]), (p["id"], True, False))
        self.assertTrue(self.chamar("gestao.reivindicar_inclusao", p["id"])["reivindicado"])
        f = self.chamar("gestao.falhar_inclusao", p["id"], "Não encontrada na Câmara", False)
        self.assertEqual(f["estado"], "falhou")
        self.assertFalse(self.chamar("gestao.reivindicar_inclusao", p["id"])["reivindicado"])  # 'falhou' só por "Tentar agora"
        ret = self.chamar("gestao.solicitar_inclusao", "PL 99/2026", "CD:PL 99/2026", ATOR, "Ana")
        self.assertEqual((ret["id"], ret["estado"], ret["retomado"]), (p["id"], "solicitada", True))
        self.assertEqual(self.contar("SELECT count(*) FROM gestao.inclusao_manual"), 1)
        # falha temporária: nova tentativa espaçada (não reivindicável antes da hora); "Tentar agora" antecipa
        self.chamar("gestao.reivindicar_inclusao", p["id"])
        t = self.chamar("gestao.falhar_inclusao", p["id"], "Timeout", True)
        self.assertEqual((t["estado"], t["tentativas"]), ("solicitada", 1))
        self.assertIsNotNone(t["proxima_tentativa_em"])
        self.assertFalse(self.chamar("gestao.reivindicar_inclusao", p["id"])["reivindicado"])
        self.conn.commit()
        self.assertErroDominio("ator_obrigatorio", "gestao.tentar_inclusao_agora", p["id"], None, "Ana")
        self.assertTrue(self.chamar("gestao.tentar_inclusao_agora", p["id"], ATOR, "Bia")["alterado"])
        self.cur.execute("SELECT tentativas, retomado_por_id::text, retomado_por_nome, retomado_em IS NOT NULL FROM gestao.inclusao_manual")
        self.assertEqual(self.cur.fetchone(), (0, ATOR, "Bia", True))
        # resolvido: vira acompanhada do sistema e só conclui quando aparece no cache
        self.assertTrue(self.chamar("gestao.reivindicar_inclusao", p["id"])["reivindicado"])
        r = self.chamar("gestao.registrar_inclusao_resolvida", p["id"], 900099)
        self.assertEqual((r["estado"], r["ja_acompanhada"]), ("carregando", False))
        self.assertEqual(self.chamar("gestao.registrar_inclusao_resolvida", p["id"], 900099)["estado"], "carregando")  # idempotente
        self.cur.execute("SELECT origem FROM silver.proposicao_acompanhada WHERE id_proposicao = 900099")
        self.assertEqual(self.cur.fetchone()[0], "sistema")
        self.assertEqual(self.chamar("gestao.concluir_inclusoes")["concluidas"], 0)
        outro = self.chamar("gestao.solicitar_inclusao", "PL 99/26", "CD:PL 99/26", ATOR, "Ana")
        self.conn.commit()
        self.assertErroDominio("inclusao_duplicada", "gestao.registrar_inclusao_resolvida", outro["id"], 900099)
        # um PL sem keyword incluído pelo sistema chega à gold pelo acompanhamento
        self.cur.execute("INSERT INTO silver.proposicao (id_proposicao, sigla_tipo, numero, ano, ementa) VALUES (900099, 'PL', 99, 2026, 'Tema sem palavra-chave')")
        self.atualizar_cache()
        c = self.chamar("gestao.concluir_inclusoes")
        self.assertEqual((c["concluidas"], c["marcadas_sim"]), (1, 1))
        self.assertEqual(self.projeto(900099, "relevancia", "acompanhada", "elegivel"), ("SIM", True, True))
        self.assertEqual(self.chamar("gestao.concluir_inclusoes")["concluidas"], 0)
        self.assertErroDominio("inclusao_ja_concluida", "gestao.falhar_inclusao", p["id"], "x", True)

    def test_inclusao_senado_ponta_a_ponta(self):
        p = self.chamar("gestao.solicitar_inclusao", "PL 2613/2026", "SF:PL 2613/2026", ATOR, "Ana")
        self.cur.execute("SELECT casa FROM gestao.inclusao_manual WHERE id = %s", (p["id"],))
        self.assertEqual(self.cur.fetchone()[0], "SF")
        # mesma identificação na Câmara é outro pedido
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
        # chega ao cache como versão do Senado -> conclui com SIM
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

    def test_migracao_da_constraint_de_casa_em_banco_existente(self):
        # simula a produção: tabela com o CHECK inline antigo e um pedido CD dentro; reaplica o schema
        self.cur.execute("ALTER TABLE gestao.inclusao_manual DROP CONSTRAINT IF EXISTS ck_inclusao_manual_casa")
        self.cur.execute("ALTER TABLE gestao.inclusao_manual ADD CONSTRAINT inclusao_manual_casa_check CHECK (casa = 'CD')")
        self.cur.execute("INSERT INTO gestao.inclusao_manual (entrada, chave_entrada, estado, erro) "
                         "VALUES ('PL 7/2026', 'CD:PL 7/2026', 'falhou', 'x') RETURNING id")
        pid = self.cur.fetchone()[0]
        # pedido SF gravado com o default 'CD' (app novo no ar antes do setup_db); sob o CHECK antigo
        self.cur.execute("INSERT INTO gestao.inclusao_manual (entrada, chave_entrada, estado, erro) "
                         "VALUES ('PL 3/2026', 'SF:PL 3/2026', 'falhou', 'x') RETURNING id, casa")
        pid_sf, casa_antes = self.cur.fetchone()
        self.assertEqual(casa_antes, "CD")
        from setup_db import aplicar_schemas
        aplicar_schemas(self.cur)
        self.cur.execute("SELECT casa FROM gestao.inclusao_manual WHERE id = %s", (pid_sf,))
        self.assertEqual(self.cur.fetchone()[0], "SF")
        self.cur.execute("SELECT conname FROM pg_constraint WHERE conrelid = 'gestao.inclusao_manual'::regclass "
                         "AND pg_get_constraintdef(oid) LIKE '%casa%'")
        self.assertEqual([r[0] for r in self.cur.fetchall()], ["ck_inclusao_manual_casa"])
        self.chamar("gestao.solicitar_inclusao", "PL 1/2026", "SF:PL 1/2026", ATOR, "Ana")       # aceito
        ret = self.chamar("gestao.solicitar_inclusao", "PL 7/2026", "CD:PL 7/2026", ATOR, "Ana")  # retomado, continua CD
        self.assertEqual((ret["id"], ret["retomado"]), (pid, True))
        self.cur.execute("SELECT casa FROM gestao.inclusao_manual WHERE id = %s", (pid,))
        self.assertEqual(self.cur.fetchone()[0], "CD")

    def test_inclusao_senado_ja_monitorada_conclui_na_hora(self):
        # 1990000005: versão SF da fixture sintética, já no cache
        p = self.chamar("gestao.solicitar_inclusao", "PL 5/2026", "SF:PL 5/2026", ATOR, "Ana")
        self.chamar("gestao.reivindicar_inclusao", p["id"])
        r = self.chamar("gestao.registrar_inclusao_resolvida", p["id"], 1990000005)
        self.assertEqual((r["estado"], r["ja_monitorada"]), ("concluida", True))
        self.assertEqual(self.contar("SELECT count(*) FROM silver.proposicao_acompanhada "
                                     "WHERE id_proposicao = 1990000005 AND origem = 'sistema'"), 0)

    def test_nova_tentativa_apos_expirar_nao_vira_ja_monitorada(self):
        # pedido resolvido (carregando, ja_monitorada=false) expira; a carga diária põe o id no cache;
        # a nova tentativa resolve o MESMO id e segue para carregando (não "já monitorada")
        p = self.chamar("gestao.solicitar_inclusao", "PL 99/2026", "CD:PL 99/2026", ATOR, "Ana")
        self.assertTrue(self.chamar("gestao.reivindicar_inclusao", p["id"])["reivindicado"])
        r = self.chamar("gestao.registrar_inclusao_resolvida", p["id"], 900099)
        self.assertEqual((r["estado"], r["ja_monitorada"]), ("carregando", False))
        self.cur.execute("UPDATE gestao.inclusao_manual SET atualizado_em = now() - interval '61 minutes' WHERE id = %s",
                         (p["id"],))
        c = self.chamar("gestao.concluir_inclusoes")
        self.assertEqual(c["expiradas"], 1)
        self.cur.execute("INSERT INTO silver.proposicao (id_proposicao, sigla_tipo, numero, ano, ementa) "
                         "VALUES (900099, 'PL', 99, 2026, 'Tema sem palavra-chave')")
        self.atualizar_cache()
        self.assertTrue(self.chamar("gestao.tentar_inclusao_agora", p["id"], ATOR, "Ana")["alterado"])
        self.assertTrue(self.chamar("gestao.reivindicar_inclusao", p["id"])["reivindicado"])
        r = self.chamar("gestao.registrar_inclusao_resolvida", p["id"], 900099)
        self.assertEqual((r["estado"], r["ja_monitorada"]), ("carregando", False))
        c = self.chamar("gestao.concluir_inclusoes")
        self.assertEqual((c["concluidas"], c["marcadas_sim"]), (1, 1))

    def test_inclusao_de_ja_monitorada_nao_reativa_nada(self):
        # RF08: marcada NÃO, na fila de avaliação, ou só associada em gestao (fora do cache)
        self.decidir(uuid_teste(33), [900033], "NAO")
        self.decidir(uuid_teste(97), [900097], "SIM")
        for numero, id_prop in ((33, 900033), (31, 900031), (97, 900097)):
            p = self.chamar("gestao.solicitar_inclusao", f"PL {numero}", f"CD:PL {numero}", ATOR, "Ana")
            r = self.chamar("gestao.registrar_inclusao_resolvida", p["id"], id_prop)
            self.assertEqual((r["estado"], r["ja_monitorada"], r["ja_acompanhada"]), ("concluida", True, False), id_prop)
            # idempotente
            self.assertEqual(self.chamar("gestao.registrar_inclusao_resolvida", p["id"], id_prop)["estado"], "concluida")
        self.assertEqual(self.chamar("gestao.concluir_inclusoes"),
                         {"concluidas": 0, "marcadas_sim": 0, "expiradas": 0, "devolvidas": 0})
        self.assertEqual(self.contar("SELECT count(*) FROM silver.proposicao_acompanhada WHERE id_proposicao IN (900033, 900031, 900097)"), 0)
        self.assertEqual(self.projeto(900033, "relevancia", "elegivel"), ("NAO", False))
        self.assertEqual(self.projeto(900031, "relevancia", "pendente_avaliacao"), (None, True))
        self.assertEqual(self.contar("SELECT count(*) FROM gestao.inclusao_manual WHERE ja_monitorada AND estado = 'concluida'"), 3)

    def test_inclusao_carregando_expira(self):
        q = self.chamar("gestao.solicitar_inclusao", "PL 1/1999", "CD:PL 1/1999", ATOR, "Ana")
        self.chamar("gestao.registrar_inclusao_resolvida", q["id"], 900098)
        self.cur.execute("UPDATE gestao.inclusao_manual SET atualizado_em = now() - interval '50 minutes' WHERE id = %s", (q["id"],))
        self.assertEqual(self.chamar("gestao.concluir_inclusoes")["expiradas"], 0)
        self.cur.execute("UPDATE gestao.inclusao_manual SET atualizado_em = now() - interval '61 minutes' WHERE id = %s", (q["id"],))
        self.assertEqual(self.chamar("gestao.concluir_inclusoes")["expiradas"], 1)
        self.cur.execute("SELECT estado, tentativas FROM gestao.inclusao_manual WHERE id = %s", (q["id"],))
        self.assertEqual(self.cur.fetchone(), ("solicitada", 1))

    def test_inclusao_reivindicada_uma_vez_e_devolvida_se_parar(self):
        p = self.chamar("gestao.solicitar_inclusao", "PL 2/1999", "CD:PL 2/1999", ATOR, "Ana")
        r = self.chamar("gestao.reivindicar_inclusao", p["id"])
        self.assertEqual((r["reivindicado"], r["estado"], r["chave_entrada"]), (True, "localizando", "CD:PL 2/1999"))
        # webhook e cron no mesmo pedido: só o primeiro leva
        self.assertEqual(self.chamar("gestao.reivindicar_inclusao", p["id"])["reivindicado"], False)
        self.conn.commit()
        self.assertErroDominio("inclusao_nao_encontrada", "gestao.reivindicar_inclusao", 999999)
        # n8n caiu no meio: 'localizando' parado volta como falha temporária (conta tentativa)
        self.cur.execute("UPDATE gestao.inclusao_manual SET atualizado_em = now() - interval '5 minutes' WHERE id = %s", (p["id"],))
        self.assertEqual(self.chamar("gestao.concluir_inclusoes")["devolvidas"], 0)
        self.cur.execute("UPDATE gestao.inclusao_manual SET atualizado_em = now() - interval '11 minutes' WHERE id = %s", (p["id"],))
        self.assertEqual(self.chamar("gestao.concluir_inclusoes")["devolvidas"], 1)
        self.cur.execute("SELECT estado, tentativas, proxima_tentativa_em IS NOT NULL FROM gestao.inclusao_manual WHERE id = %s", (p["id"],))
        self.assertEqual(self.cur.fetchone(), ("solicitada", 1, True))
        # processo atrasado não devolve à fila um pedido que outro já levou adiante
        self.cur.execute("UPDATE gestao.inclusao_manual SET proxima_tentativa_em = NULL WHERE id = %s", (p["id"],))
        self.chamar("gestao.reivindicar_inclusao", p["id"])
        self.chamar("gestao.registrar_inclusao_resolvida", p["id"], 900098)
        self.conn.commit()
        self.assertErroDominio("estado_invalido", "gestao.falhar_inclusao", p["id"], "Timeout", True)
        self.cur.execute("SELECT estado FROM gestao.inclusao_manual WHERE id = %s", (p["id"],))
        self.assertEqual(self.cur.fetchone()[0], "carregando")

    def test_localizacao_que_sempre_trava_esgota_em_falhou(self):
        # defeito determinístico no n8n: reivindica, trava, expira... não pode girar sem fim
        p = self.chamar("gestao.solicitar_inclusao", "PL 4/1999", "CD:PL 4/1999", ATOR, "Ana")
        for tentativa in range(1, 6):
            self.cur.execute("UPDATE gestao.inclusao_manual SET proxima_tentativa_em = NULL WHERE id = %s", (p["id"],))
            self.assertTrue(self.chamar("gestao.reivindicar_inclusao", p["id"])["reivindicado"], tentativa)
            self.cur.execute("UPDATE gestao.inclusao_manual SET atualizado_em = now() - interval '11 minutes' WHERE id = %s", (p["id"],))
            self.chamar("gestao.concluir_inclusoes")
        self.cur.execute("SELECT estado, tentativas FROM gestao.inclusao_manual WHERE id = %s", (p["id"],))
        self.assertEqual(self.cur.fetchone(), ("falhou", 5))
        self.assertFalse(self.chamar("gestao.reivindicar_inclusao", p["id"])["reivindicado"])

    def test_expiracao_nao_derruba_conclusao_nem_aplica_duas_vezes(self):
        import psycopg2

        q = self.chamar("gestao.solicitar_inclusao", "PL 5/1999", "CD:PL 5/1999", ATOR, "Ana")
        self.chamar("gestao.reivindicar_inclusao", q["id"])
        self.chamar("gestao.registrar_inclusao_resolvida", q["id"], 900098)
        self.cur.execute("UPDATE gestao.inclusao_manual SET atualizado_em = now() - interval '61 minutes' WHERE id = %s", (q["id"],))
        self.conn.commit()
        # outra conexão (o webhook de fim de carga) segura o pedido: o cron pula, sem erro
        outra = psycopg2.connect(TEST_DATABASE_URL)
        try:
            with outra.cursor() as c2:
                c2.execute("SELECT 1 FROM gestao.inclusao_manual WHERE id = %s FOR UPDATE", (q["id"],))
                self.assertEqual(self.chamar("gestao.concluir_inclusoes")["expiradas"], 0)
                self.conn.commit()
            outra.rollback()
        finally:
            outra.close()
        self.assertEqual(self.chamar("gestao.concluir_inclusoes")["expiradas"], 1)
        self.assertEqual(self.chamar("gestao.concluir_inclusoes")["expiradas"], 0)
        self.cur.execute("SELECT estado, tentativas FROM gestao.inclusao_manual WHERE id = %s", (q["id"],))
        self.assertEqual(self.cur.fetchone(), ("solicitada", 1))
        # falha só vale para pedido em andamento
        self.conn.commit()
        self.assertErroDominio("estado_invalido", "gestao.aplicar_falha_inclusao", q["id"], "x", True)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL não definida")
class PrivilegiosContratosTests(_ComDados):
    def test_setup_repetido_preserva_gestao_e_grants(self):
        # CA09/CA12
        from setup_db import aplicar_schemas

        r = self.chamar("gestao.salvar_decisao", None, 900021, 0, {"relevancia": "SIM", "parecer": "texto interno"}, ATOR, "Ana")
        self.conn.commit()
        aplicar_schemas(self.cur)
        self.atualizar_cache()
        self.conn.commit()
        self.assertEqual(self.projeto(900021, "uuid_projeto::text", "revisao", "parecer"), (r["uuid_projeto"], 1, "texto interno"))
        self.cur.execute("SELECT relevancia, em_carteira FROM api.vw_painel_decisoes WHERE id_proposicao = 1990000021")
        self.assertEqual(self.cur.fetchone(), ("SIM", True))
        for funcao in FUNCOES_APP:
            self.assertTrue(self.contar("SELECT has_function_privilege('legislativo_app', %s, 'EXECUTE')", funcao), funcao)
        # nenhuma função de gestao executável por PUBLIC (proacl NULL = padrão, que inclui PUBLIC)
        self.assertEqual(self.contar("""
            SELECT count(*) FROM pg_proc p
            WHERE p.pronamespace = 'gestao'::regnamespace AND p.prorettype <> 'trigger'::regtype
              AND (p.proacl IS NULL OR EXISTS (SELECT 1 FROM aclexplode(p.proacl) a WHERE a.grantee = 0))"""), 0)

    def test_funcoes_pertencem_ao_dono_restrito(self):
        import psycopg2

        self.cur.execute("""SELECT DISTINCT pg_get_userbyid(p.proowner) FROM pg_proc p
            WHERE p.pronamespace = 'gestao'::regnamespace AND p.prorettype <> 'trigger'::regtype""")
        self.assertEqual(self.cur.fetchall(), [("gestao_dono",)])
        self.assertFalse(self.contar("SELECT rolcanlogin OR rolsuper OR rolcreaterole FROM pg_roles WHERE rolname = 'gestao_dono'"))
        self.assertFalse(self.contar("SELECT has_schema_privilege('gestao_dono', 'gestao', 'CREATE')"))
        for relacao in ("bronze.controle_execucao", "silver.proposicao", "gold.vw_monitoramento", "api.vw_monitoramento"):
            self.assertFalse(self.contar("SELECT has_table_privilege('gestao_dono', %s, 'SELECT')", relacao), relacao)
        for relacao in ("gestao.decisao_projeto", "gestao.historico_alteracao"):
            self.assertFalse(self.contar("SELECT has_table_privilege('gestao_dono', %s, 'DELETE')", relacao), relacao)
        for comando in ("DROP TABLE gestao.projeto", "ALTER TABLE gestao.decisao_projeto ADD COLUMN x int",
                        "CREATE TABLE gestao.x (a int)", "TRUNCATE gestao.inclusao_manual",
                        "SELECT * FROM bronze.controle_execucao", "SELECT * FROM silver.proposicao"):
            self.cur.execute("SET ROLE gestao_dono")
            with self.assertRaises(psycopg2.errors.InsufficientPrivilege, msg=comando):
                self.cur.execute(comando)
            self.conn.rollback()
        # e as funções continuam funcionando com esses privilégios
        r = self.chamar("gestao.salvar_decisao", None, 900021, 0, {"relevancia": "SIM"}, ATOR, "Ana")
        self.assertEqual(r["revisao"], 1)

    def test_anon_e_authenticated_so_leem_a_projecao(self):
        import psycopg2

        for papel in ("anon", "authenticated"):
            for esquema in ("gestao", "contrato"):
                self.assertFalse(self.contar("SELECT has_schema_privilege(%s, %s, 'USAGE')", papel, esquema), (papel, esquema))
            for relacao in ("contrato.vw_projeto", "contrato.vw_versao", "gestao.decisao_projeto", "gestao.historico_alteracao"):
                self.assertFalse(self.contar("SELECT has_table_privilege(%s, %s, 'SELECT')", papel, relacao), (papel, relacao))
            for funcao in FUNCOES_APP + FUNCOES_INTERNAS:
                self.assertFalse(self.contar("SELECT has_function_privilege(%s, %s, 'EXECUTE')", papel, funcao), (papel, funcao))
        self.cur.execute("SET ROLE anon")
        self.cur.execute("SET statement_timeout = '3s'")
        self.cur.execute("SELECT * FROM api.vw_painel_decisoes")
        self.assertEqual([c.name for c in self.cur.description], COLUNAS_PAINEL)
        self.assertGreater(len(self.cur.fetchall()), 0)
        with self.assertRaises(psycopg2.errors.InsufficientPrivilege):
            self.cur.execute("SELECT * FROM contrato.vw_projeto")
        self.conn.rollback()

    def test_legislativo_app_le_contratos_e_executa_so_as_suas_funcoes(self):
        import psycopg2

        for relacao in ("gestao.projeto", "gestao.projeto_proposicao", "gestao.decisao_projeto",
                        "gestao.historico_alteracao", "gestao.inclusao_manual", "gestao.situacao_encerramento",
                        "silver.proposicao", "silver.proposicao_acompanhada", "api_cache.vw_monitoramento"):
            for privilegio in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                self.assertFalse(self.contar("SELECT has_table_privilege('legislativo_app', %s, %s)", relacao, privilegio), (relacao, privilegio))
        for funcao in FUNCOES_INTERNAS:
            self.assertFalse(self.contar("SELECT has_function_privilege('legislativo_app', %s, 'EXECUTE')", funcao), funcao)
        self.cur.execute("SET ROLE legislativo_app")
        for view in ("vw_versao", "vw_projeto", "vw_conferencia", "vw_tramitacao", "vw_pauta", "vw_frescor"):
            self.cur.execute(f"SELECT count(*) FROM contrato.{view}")
        r = self.chamar("gestao.salvar_decisao", None, 900021, 0, {"relevancia": "SIM"}, ATOR, "Ana")
        self.assertEqual(r["revisao"], 1)
        self.conn.commit()
        for comando in ("UPDATE gestao.decisao_projeto SET relevancia = 'NAO'",
                        "INSERT INTO gestao.projeto (uuid) VALUES (gen_random_uuid())",
                        "SELECT * FROM gestao.historico_alteracao",
                        "SELECT gestao.concluir_inclusoes()",
                        "SELECT * FROM silver.proposicao"):
            self.cur.execute("SET ROLE legislativo_app")
            with self.assertRaises(psycopg2.errors.InsufficientPrivilege, msg=comando):
                self.cur.execute(comando)
            self.conn.rollback()

    def test_legislativo_n8n_executa_so_o_fluxo_de_inclusao(self):
        import psycopg2

        for funcao in FUNCOES_N8N:
            self.assertTrue(self.contar("SELECT has_function_privilege('legislativo_n8n', %s, 'EXECUTE')", funcao), funcao)
        for funcao in FUNCOES_APP + ("gestao.gravar_decisao(uuid, bigint, int, jsonb, uuid, text, text)",
                                     "gestao.aplicar_falha_inclusao(bigint, text, boolean)"):
            self.assertFalse(self.contar("SELECT has_function_privilege('legislativo_n8n', %s, 'EXECUTE')", funcao), funcao)
        for relacao in ("contrato.vw_projeto", "contrato.vw_versao", "gestao.inclusao_manual", "gestao.decisao_projeto",
                        "silver.proposicao", "api_cache.vw_monitoramento"):
            self.assertFalse(self.contar("SELECT has_table_privilege('legislativo_n8n', %s, 'SELECT')", relacao), relacao)
        p = self.chamar("gestao.solicitar_inclusao", "PL 3/1999", "CD:PL 3/1999", ATOR, "Ana")
        self.conn.commit()
        self.cur.execute("SET ROLE legislativo_n8n")
        self.cur.execute("SELECT estado, solicitante_nome FROM contrato.vw_inclusao WHERE id = %s", (p["id"],))
        self.assertEqual(self.cur.fetchone(), ("solicitada", "Ana"))
        self.assertTrue(self.chamar("gestao.reivindicar_inclusao", p["id"])["reivindicado"])
        self.assertEqual(self.chamar("gestao.registrar_inclusao_resolvida", p["id"], 900098)["estado"], "carregando")
        self.chamar("gestao.concluir_inclusoes")
        self.conn.commit()
        for comando in ("SELECT gestao.aplicar_falha_inclusao(1, 'x', true)", "SELECT * FROM gestao.inclusao_manual",
                        "UPDATE gestao.inclusao_manual SET estado = 'concluida'"):
            self.cur.execute("SET ROLE legislativo_n8n")
            with self.assertRaises(psycopg2.errors.InsufficientPrivilege, msg=comando):
                self.cur.execute(comando)
            self.conn.rollback()

    def test_legislativo_n8n_leitura_roda_o_fluxo_principal_e_nada_alem(self):
        import psycopg2

        assinatura = "gestao.registrar_alerta_movimentacoes(text, int, timestamp)"
        self.assertTrue(self.contar("SELECT has_function_privilege('legislativo_n8n_leitura', %s, 'EXECUTE')", assinatura))
        for papel in ("anon", "authenticated", "legislativo_app", "legislativo_n8n"):
            self.assertFalse(self.contar("SELECT has_function_privilege(%s, %s, 'EXECUTE')", papel, assinatura), papel)
        for relacao in ("gestao.decisao_projeto", "contrato.vw_projeto", "gestao.inclusao_manual", "bronze.controle_execucao"):
            for privilegio in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                self.assertFalse(self.contar("SELECT has_table_privilege('legislativo_n8n_leitura', %s, %s)", relacao, privilegio), (relacao, privilegio))
        self.assertFalse(self.contar("SELECT has_table_privilege('legislativo_n8n_leitura', 'silver.proposicao_acompanhada', 'UPDATE')"))
        self.assertTrue(self.contar("SELECT has_column_privilege('legislativo_n8n_leitura', 'silver.proposicao_acompanhada', 'confirmada_em', 'UPDATE')"))

        # SQL de escrita do fluxo (nó "Registrar Envio" e consultas do e-mail), como o papel do n8n
        self.cur.execute("SET ROLE legislativo_n8n_leitura")
        self.cur.execute("SELECT count(*) FROM gold.vw_monitoramento")
        self.cur.execute("SELECT count(*) FROM gold.vw_movimentacoes")
        # relevância das decisões (Tarefa 5): só pela projeção pública do painel, nunca gestao/contrato
        self.cur.execute("SELECT id_proposicao, relevancia FROM api.vw_painel_decisoes LIMIT 1")
        self.cur.execute("SELECT localtimestamp::text")
        instante = self.cur.fetchone()[0]
        self.cur.execute("SELECT gestao.registrar_alerta_movimentacoes('pautas', 5, localtimestamp)")
        self.assertFalse(self.cur.fetchone()[0])
        self.cur.execute("SELECT gestao.registrar_alerta_movimentacoes('completo', 7, %s::timestamp)", (instante,))
        self.assertTrue(self.cur.fetchone()[0])
        self.cur.execute("INSERT INTO bronze.alerta_pauta (dia, id_evento, id_proposicao, data_hora_inicio) VALUES (current_date, 1, 2, now())")
        self.cur.execute("DELETE FROM bronze.alerta_pauta WHERE dia < current_date - 30")
        self.cur.execute("UPDATE silver.proposicao_acompanhada SET confirmada_em = now() WHERE id_proposicao = -1")
        self.conn.commit()

        # o checkpoint grava UTC: o instante enviado pelo n8n é o próprio executado_em
        self.cur.execute("RESET ROLE")
        self.cur.execute("""SELECT qtd_proposicoes, executado_em = %s::timestamp, executado_em <= now() AT TIME ZONE 'UTC'
            FROM bronze.controle_execucao WHERE tipo_carga = 'alerta_movimentacoes' ORDER BY id_execucao DESC LIMIT 1""", (instante,))
        self.assertEqual(self.cur.fetchone(), (7, True, True))

        for comando in ("SELECT * FROM gestao.decisao_projeto",
                        "INSERT INTO bronze.controle_execucao (tipo_carga, data_inicio_janela, data_fim_janela) VALUES ('incremental', current_date, current_date)",
                        "UPDATE silver.proposicao_acompanhada SET origem = 'x'",
                        "SELECT gestao.salvar_decisao(NULL, 1, 0, '{}'::jsonb, NULL, NULL)"):
            self.cur.execute("SET ROLE legislativo_n8n_leitura")
            with self.assertRaises(psycopg2.errors.InsufficientPrivilege, msg=comando):
                self.cur.execute(comando)
            self.conn.rollback()
        self.cur.execute("SET ROLE legislativo_n8n_leitura")
        with self.assertRaises(psycopg2.errors.RaiseException):
            self.cur.execute("SELECT gestao.registrar_alerta_movimentacoes('completo', 1, now() AT TIME ZONE 'UTC' + interval '1 hour')")
        self.conn.rollback()

    def test_checkpoint_rejeita_modo_e_instante_fora_da_janela(self):
        import psycopg2

        self.cur.execute("SET ROLE legislativo_n8n_leitura")
        for modo in ("Completo", "completa", None):
            with self.assertRaises(psycopg2.errors.RaiseException, msg=str(modo)):
                self.cur.execute("SELECT gestao.registrar_alerta_movimentacoes(%s, 1, now() AT TIME ZONE 'UTC')", (modo,))
            self.conn.rollback()
            self.cur.execute("SET ROLE legislativo_n8n_leitura")
        # limite da janela: 30 min atrás aceito, 61 min atrás rejeitado; 'inclusao' devolve false sem gravar
        self.cur.execute("SELECT gestao.registrar_alerta_movimentacoes('inclusao', 1, now() AT TIME ZONE 'UTC')")
        self.assertFalse(self.cur.fetchone()[0])
        self.conn.rollback()
        self.cur.execute("SET ROLE legislativo_n8n_leitura")
        self.cur.execute("SELECT gestao.registrar_alerta_movimentacoes('completo', 1, now() AT TIME ZONE 'UTC' - interval '30 minutes')")
        self.assertTrue(self.cur.fetchone()[0])
        self.conn.rollback()
        self.cur.execute("SET ROLE legislativo_n8n_leitura")
        with self.assertRaises(psycopg2.errors.RaiseException):
            self.cur.execute("SELECT gestao.registrar_alerta_movimentacoes('completo', 1, now() AT TIME ZONE 'UTC' - interval '61 minutes')")
        self.conn.rollback()
        self.cur.execute("SET ROLE legislativo_n8n_leitura")
        # instante com o atraso de uma sessão em Brasília (3 h) e instante no futuro: ambos rejeitados
        for instante in ("now() AT TIME ZONE 'UTC' - interval '3 hours'", "now() AT TIME ZONE 'UTC' + interval '1 hour'", "NULL::timestamp"):
            with self.assertRaises(psycopg2.errors.RaiseException, msg=instante):
                self.cur.execute(f"SELECT gestao.registrar_alerta_movimentacoes('completo', 1, {instante})")
            self.conn.rollback()
            self.cur.execute("SET ROLE legislativo_n8n_leitura")
        self.conn.rollback()

    def test_legislativo_n8n_leitura_tem_so_os_privilegios_do_fluxo(self):
        # M2 / achado 4: asserção geral, para uma concessão futura não passar despercebida
        self.cur.execute("""SELECT p.oid::regprocedure::text FROM pg_proc p
            WHERE p.pronamespace IN ('gestao'::regnamespace, 'bronze'::regnamespace, 'silver'::regnamespace, 'gold'::regnamespace)
              AND p.prorettype <> 'trigger'::regtype AND has_function_privilege('legislativo_n8n_leitura', p.oid, 'EXECUTE')""")
        self.assertEqual([r[0] for r in self.cur.fetchall()], ["gestao.registrar_alerta_movimentacoes(text,integer,timestamp without time zone)"])
        self.cur.execute("""SELECT table_schema || '.' || table_name || ':' || privilege_type
            FROM information_schema.role_table_grants WHERE grantee = 'legislativo_n8n_leitura'
            ORDER BY 1""")
        esperado = sorted(
            [f"gold.{v}:SELECT" for v in ("vw_grupo_projeto", "vw_monitoramento", "vw_pautas_monitoradas", "vw_movimentacoes", "vw_audiencias_de_interesse")]
            + ["api.vw_painel_decisoes:SELECT", "contrato.vw_encerramento_n8n:SELECT",
               "silver.evento:SELECT", "silver.proposicao_acompanhada:SELECT",
               "bronze.alerta_pauta:SELECT", "bronze.alerta_pauta:INSERT", "bronze.alerta_pauta:DELETE"])
        self.assertEqual([r[0] for r in self.cur.fetchall()], esperado)
        self.cur.execute("""SELECT table_schema || '.' || table_name || ':' || column_name
            FROM information_schema.column_privileges WHERE grantee = 'legislativo_n8n_leitura' AND privilege_type = 'UPDATE'""")
        self.assertEqual([r[0] for r in self.cur.fetchall()], ["silver.proposicao_acompanhada:confirmada_em"])
        self.conn.rollback()



@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL não definida")
class IndicadoresContratoTests(_ComDados):
    """Entrega 2: contrato.vw_audiencia (Agenda) e contrato.vw_avaliacao (Indicadores)."""

    def avaliacoes(self, uuid):
        self.cur.execute("""SELECT relevancia, dia, pre_lancamento FROM contrato.vw_avaliacao
            WHERE uuid_projeto = %s ORDER BY id""", (uuid,))
        return self.cur.fetchall()

    def hoje_brasilia(self):
        return self.contar("SELECT (now() AT TIME ZONE 'America/Sao_Paulo')::date")

    def test_audiencia_status_igual_ao_da_api(self):
        self.cur.execute("""
            INSERT INTO silver.evento (id_evento, data_hora_inicio, descricao_tipo, situacao, descricao, sigla_orgao, nome_orgao, url_registro)
            SELECT x.id, (now() AT TIME ZONE 'America/Sao_Paulo') + x.desloc, 'Audiência Pública', x.situacao,
                   'Debate sobre a produção de suínos', 'CAPADR', 'Comissão de Agricultura', 'https://exemplo.invalid/' || x.id
            FROM (VALUES (9200001, interval '2 days', 'Convocada'),
                         (9200002, interval '-2 days', 'Encerrada'),
                         (9200003, interval '1 day', 'Adiada'),
                         (9200004, interval '-1 day', 'Cancelada')) AS x(id, desloc, situacao)""")
        self.atualizar_cache()
        self.cur.execute("SELECT id_evento, status FROM contrato.vw_audiencia ORDER BY 1")
        contrato = self.cur.fetchall()
        self.cur.execute("SELECT id_evento, status_alerta FROM api.vw_audiencias_de_interesse ORDER BY 1")
        self.assertEqual(contrato, self.cur.fetchall())
        self.assertEqual({s for _, s in contrato}, {"Agendada", "Realizada", "Adiada", "Cancelada"})
        self.cur.execute("SELECT keywords_encontradas, casa FROM contrato.vw_audiencia WHERE id_evento = 9200001")
        self.assertEqual(self.cur.fetchone()[0], "suínos")

    def test_avaliacao_registra_sim_e_nao_com_dia_de_brasilia(self):
        a = self.chamar("gestao.avaliar", 900021, "SIM", 0, ATOR, "Ana")
        self.chamar("gestao.salvar_decisao", a["uuid_projeto"], None, 1, {"relevancia": "NAO"}, ATOR, "Ana")
        hoje = self.hoje_brasilia()
        esperado = [("SIM", hoje, False), ("NAO", hoje, False)]
        self.assertEqual(self.avaliacoes(a["uuid_projeto"]), esperado)
        self.cur.execute("SET LOCAL TIME ZONE 'UTC'")
        self.assertEqual(self.avaliacoes(a["uuid_projeto"]), esperado)

    def test_avaliacao_desfeita_nao_conta(self):
        a = self.chamar("gestao.avaliar", 900031, "SIM", 0, ATOR, "Ana")
        self.chamar("gestao.desfazer_avaliacao", a["historico_id"], ATOR, "Ana")
        self.assertEqual(self.avaliacoes(a["uuid_projeto"]), [])
        # nova avaliação depois do desfazer conta normalmente
        self.chamar("gestao.avaliar", 900031, "NAO", 2, ATOR, "Ana")
        self.assertEqual([r[0] for r in self.avaliacoes(a["uuid_projeto"])], ["NAO"])

    def test_relevancia_da_planilha_e_pre_lancamento_sem_dia(self):
        self.decidir(uuid_teste(21), [900021], "NAO")
        self.cur.execute("""INSERT INTO gestao.historico_alteracao (uuid_projeto, operacao, diferencas, origem, ator_nome, revisao)
            VALUES (%s, 'importacao_planilha', '{"relevancia": {"de": null, "para": "NAO"}}', 'migracao', 'Migração', 1)""",
                         (uuid_teste(21),))
        self.assertEqual(self.avaliacoes(uuid_teste(21)), [("NAO", None, True)])

    def test_mudanca_sem_relevancia_e_relevancia_para_nulo_nao_entram(self):
        r = self.chamar("gestao.salvar_decisao", None, 900021, 0, {"posicao": "A favor"}, ATOR, "Ana")
        self.cur.execute("""INSERT INTO gestao.historico_alteracao (uuid_projeto, operacao, diferencas, origem, ator_nome)
            VALUES (%s, 'salvar_decisao', '{"relevancia": {"de": "SIM", "para": null}}', 'aplicacao', 'Ana')""",
                         (r["uuid_projeto"],))
        self.assertEqual(self.avaliacoes(r["uuid_projeto"]), [])

    def test_projeto_substituido_aparece_pelo_novo_uuid(self):
        self.decidir(uuid_teste(11), [900011])
        self.decidir(uuid_teste(12), [900012])
        self.cur.execute("""INSERT INTO gestao.historico_alteracao (uuid_projeto, operacao, diferencas, origem, ator_nome)
            VALUES (%s, 'avaliar', '{"relevancia": {"de": null, "para": "SIM"}}', 'aplicacao', 'Ana')""",
                         (uuid_teste(11),))
        self.cur.execute("UPDATE gestao.projeto SET substituido_por = %s WHERE uuid = %s", (uuid_teste(12), uuid_teste(11)))
        self.assertEqual(self.avaliacoes(uuid_teste(11)), [])
        self.assertEqual([r[0] for r in self.avaliacoes(uuid_teste(12))], ["SIM"])

    def test_substituicao_encadeada_resolve_ate_o_uuid_final(self):
        for n, ident in ((11, 900011), (12, 900012), (13, 900013)):
            self.decidir(uuid_teste(n), [ident])
        for n, rel in ((11, "SIM"), (12, "NAO")):
            self.cur.execute("""INSERT INTO gestao.historico_alteracao (uuid_projeto, operacao, diferencas, origem, ator_nome)
                VALUES (%s, 'avaliar', %s, 'aplicacao', 'Ana')""",
                             (uuid_teste(n), '{"relevancia": {"de": null, "para": "%s"}}' % rel))
        self.cur.execute("UPDATE gestao.projeto SET substituido_por = %s WHERE uuid = %s", (uuid_teste(12), uuid_teste(11)))
        self.cur.execute("UPDATE gestao.projeto SET substituido_por = %s WHERE uuid = %s", (uuid_teste(13), uuid_teste(12)))
        self.assertEqual(self.avaliacoes(uuid_teste(12)), [])
        self.assertEqual(sorted(r[0] for r in self.avaliacoes(uuid_teste(13))), ["NAO", "SIM"])

    def test_app_le_e_anon_nao_le(self):
        for visao in ("contrato.vw_avaliacao", "contrato.vw_audiencia"):
            self.assertTrue(self.contar("SELECT has_table_privilege('legislativo_app', %s, 'SELECT')", visao), visao)
            for papel in ("anon", "authenticated"):
                self.assertFalse(self.contar("SELECT has_table_privilege(%s, %s, 'SELECT')", papel, visao), (papel, visao))


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL não definida")
class BaseAnalisadaTests(_ComDados):
    """Retrato da base: contrato.vw_base_analisada (proposições por casa e dia da primeira captura)."""

    LANCAMENTO = "2026-11-06"

    def capturar_camara(self, id_proposicao, *instantes):
        for instante in instantes:
            self.cur.execute("INSERT INTO bronze.proposicoes_json (id_proposicao, payload, data_extracao) "
                             "VALUES (%s, '{}', %s)", (id_proposicao, instante))

    def capturar_senado(self, id_processo, *instantes):
        for n, instante in enumerate(instantes):
            self.cur.execute("INSERT INTO bronze.sf_processo_json (id_processo, hash_payload, payload, data_extracao) "
                             "VALUES (%s, %s, '{}', %s)", (id_processo, f"h{n}", instante))

    def base(self):
        self.cur.execute("""SELECT casa, sum(qtd_proposicoes)::int,
                   coalesce(sum(qtd_proposicoes) FILTER (WHERE dia_primeira_captura >= %s), 0)::int
            FROM contrato.vw_base_analisada GROUP BY casa ORDER BY casa""", (self.LANCAMENTO,))
        return {casa: (total, novas) for casa, total, novas in self.cur.fetchall()}

    def test_total_por_casa_e_novas_pela_primeira_captura(self):
        # Capturada antes do lançamento e de novo depois: não é nova.
        self.capturar_camara(900001, "2026-10-01 08:00", "2026-11-20 08:00")
        # Primeira captura no dia do lançamento e depois: nova.
        self.capturar_camara(900002, "2026-11-06 07:30", "2026-11-07 07:30")
        self.capturar_camara(900003, "2026-11-05 23:59")
        # Senado: processo 990000021 é a proposição 1990000021 da silver.
        self.capturar_senado(990000021, "2026-11-10 08:00", "2026-11-12 08:00")
        self.capturar_senado(990000005, "2026-09-01 08:00", "2026-11-12 08:00")
        self.atualizar_cache()
        self.conn.commit()

        self.cur.execute("SELECT casa, count(*)::int FROM silver.proposicao GROUP BY casa")
        totais = dict(self.cur.fetchall())
        self.assertEqual(self.base(), {"CD": (totais["CD"], 1), "SF": (totais["SF"], 1)})

    def test_dia_da_primeira_captura_por_proposicao(self):
        self.capturar_camara(900002, "2026-11-07 07:30", "2026-11-06 07:30")
        self.atualizar_cache()
        self.cur.execute("SELECT qtd_proposicoes FROM contrato.vw_base_analisada "
                         "WHERE casa = 'CD' AND dia_primeira_captura = '2026-11-06'")
        self.assertEqual(self.cur.fetchall(), [(1,)])

    def test_dia_da_primeira_captura_e_o_de_brasilia(self):
        # data_extracao é UTC (DEFAULT now() em sessão UTC): 02:00 UTC de 06/11 ainda é 05/11 em
        # Brasília (não é nova); 03:00 UTC já é 06/11 (nova).
        self.cur.execute("SET TIME ZONE 'UTC'")
        self.capturar_camara(900001, "2026-11-06 02:00")
        self.capturar_camara(900002, "2026-11-06 03:00")
        self.atualizar_cache()
        self.cur.execute("SELECT dia_primeira_captura::text, qtd_proposicoes FROM contrato.vw_base_analisada "
                         "WHERE casa = 'CD' AND dia_primeira_captura IS NOT NULL ORDER BY 1")
        self.assertEqual(self.cur.fetchall(), [("2026-11-05", 1), ("2026-11-06", 1)])
        self.assertEqual(self.base()["CD"][1], 1)

    def test_atualizada_pelo_refresh_do_cache(self):
        import load_api

        self.assertIn("vw_base_analisada", load_api.MATERIALIZADAS)
        antes = self.base()["CD"]
        self.capturar_camara(900004, "2026-12-01 08:00")
        self.assertEqual(self.base()["CD"], antes)  # materializada: só muda no refresh
        self.atualizar_cache()
        self.assertEqual(self.base()["CD"], (antes[0], antes[1] + 1))

    def test_app_le_e_anon_nao_le(self):
        visao = "contrato.vw_base_analisada"
        self.assertTrue(self.contar("SELECT has_table_privilege('legislativo_app', %s, 'SELECT')", visao))
        for papel in ("anon", "authenticated"):
            self.assertFalse(self.contar("SELECT has_table_privilege(%s, %s, 'SELECT')", papel, visao), papel)


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL não definida")
class TemasVersaoTests(_ComDados):
    """Retrato da base: contrato.vw_tema_versao (tema oficial de cada versão monitorada, por casa)."""

    def setUp(self):
        super().setUp()
        self.cur.execute("""INSERT INTO silver.proposicao (id_proposicao, casa, sigla_tipo, numero, ano, ementa)
            VALUES (900099, 'CD', 'PL', 99, 2020, 'Dispõe sobre outro assunto')""")  # sem keyword: fora do cache
        self.cur.execute("""INSERT INTO silver.proposicao_tema (id_proposicao, cod_tema, tema) VALUES
            (900001, 64, 'Agricultura, Pecuária, Pesca e Extrativismo'),
            (900001, 48, 'Meio Ambiente e Desenvolvimento Sustentável'),
            (900021, 64, 'Agricultura, Pecuária, Pesca e Extrativismo'),
            (1990000021, 33805062, 'Economia e Desenvolvimento / Agropecuária e Abastecimento'),
            (900099, 64, 'Agricultura, Pecuária, Pesca e Extrativismo')""")
        self.atualizar_cache()

    def temas(self):
        self.cur.execute("SELECT id_proposicao, casa, cod_tema, tema FROM contrato.vw_tema_versao ORDER BY 1, 3")
        return self.cur.fetchall()

    def test_uma_linha_por_versao_e_tema_com_casa_e_nome_completo(self):
        self.assertEqual(self.temas(), [
            (900001, "CD", 48, "Meio Ambiente e Desenvolvimento Sustentável"),
            (900001, "CD", 64, "Agricultura, Pecuária, Pesca e Extrativismo"),
            (900021, "CD", 64, "Agricultura, Pecuária, Pesca e Extrativismo"),
            (1990000021, "SF", 33805062, "Economia e Desenvolvimento / Agropecuária e Abastecimento"),
        ])

    def test_versao_fora_do_monitoramento_nao_aparece(self):
        self.assertNotIn(900099, [linha[0] for linha in self.temas()])

    def test_traz_a_chave_do_projeto_para_juntar_as_versoes(self):
        self.cur.execute("""SELECT count(DISTINCT t.chave_agrupamento) FROM contrato.vw_tema_versao t
            WHERE t.id_proposicao IN (900021, 1990000021)""")
        self.assertEqual(self.cur.fetchone()[0], 1)  # CD e SF do PL 21 são o mesmo projeto

    def test_app_le_e_anon_nao_le(self):
        visao = "contrato.vw_tema_versao"
        self.assertTrue(self.contar("SELECT has_table_privilege('legislativo_app', %s, 'SELECT')", visao))
        for papel in ("anon", "authenticated"):
            self.assertFalse(self.contar("SELECT has_table_privilege(%s, %s, 'SELECT')", papel, visao), papel)


if __name__ == "__main__":
    unittest.main()
