"""Regressões de falhas e reexecução, sem acessar a API ou o banco real."""

from contextlib import ExitStack, contextmanager
from datetime import date, timedelta
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import ANY, MagicMock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import check_environment
import comparar_acompanhamento
import config
import extract_bronze
import extract_incremental
import load_api
import load_bronze
import load_dim_deputado
import load_eventos
import load_silver
import load_snapshot
import pipeline_inclusao
import pipeline_pautas
import setup_db


class FakeConnection:
    """Simula transação abortada após erro SQL, até ocorrer rollback."""

    def __init__(self, fail_table):
        self.fail_table = fail_table
        self.aborted = False
        self.pending = []
        self.persisted = []
        self.rollbacks = 0
        self.closed = 0

    @contextmanager
    def cursor(self):
        yield self

    def execute(self, sql, params):
        if self.aborted:
            raise RuntimeError("transaction is aborted")
        if self.fail_table in sql:
            self.aborted = True
            raise RuntimeError("simulated SQL failure")
        self.pending.append(params)

    def commit(self):
        if self.aborted:
            self.pending.clear()
        else:
            self.persisted.extend(self.pending)
            self.pending.clear()
        self.aborted = False

    def rollback(self):
        self.pending.clear()
        self.aborted = False
        self.rollbacks += 1


class LoaderTests(unittest.TestCase):
    def setUp(self):
        sleep = patch.object(load_bronze.time, "sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def test_foto_confirma_em_transacao_propria_e_nao_confirma_apos_falha(self):
        conn = MagicMock()
        db = conn.__enter__.return_value
        cur = db.cursor.return_value.__enter__.return_value
        with patch.object(load_snapshot, "get_connection", return_value=conn):
            load_snapshot.gravar_snapshot_carteira()
        cur.execute.assert_called_once_with("SELECT gestao.gravar_snapshot_carteira();")
        db.commit.assert_called_once()
        db.commit.reset_mock()
        cur.execute.side_effect = RuntimeError("foto indisponível")
        with patch.object(load_snapshot, "get_connection", return_value=conn):
            with self.assertRaisesRegex(RuntimeError, "foto indisponível"):
                load_snapshot.gravar_snapshot_carteira()
        db.commit.assert_not_called()

    def test_bronze_recovers_after_sql_failure_and_preserves_other_endpoints(self):
        conn = FakeConnection("bronze.autores_json")
        with ExitStack() as stack:
            stack.enter_context(patch.object(load_bronze.time, "sleep"))
            for method in ["buscar_detalhes", "buscar_autores", "buscar_temas", "buscar_tramitacoes"]:
                stack.enter_context(patch.object(load_bronze.api, method, return_value=[]))
            result = load_bronze.carregar_proposicao_bronze(conn, 123)
        self.assertEqual(conn.rollbacks, 1)
        self.assertEqual(len(conn.persisted), 3)
        self.assertEqual(result["proposicoes_json"], "ok")
        self.assertTrue(result["autores_json"].startswith("erro:"))
        self.assertEqual(result["temas_json"], "ok")
        self.assertEqual(result["tramitacoes_json"], "ok")

    def test_bronze_conexao_fechada_levanta_sem_rollback(self):
        conn = FakeConnection("bronze.proposicoes_json")
        conn.closed = 1
        with ExitStack() as stack:
            stack.enter_context(patch.object(load_bronze.time, "sleep"))
            for method in ["buscar_detalhes", "buscar_autores", "buscar_temas", "buscar_tramitacoes"]:
                stack.enter_context(patch.object(load_bronze.api, method, return_value=[]))
            with self.assertRaises(load_bronze.ConexaoPerdida):
                load_bronze.carregar_proposicao_bronze(conn, 123)
        self.assertEqual(conn.rollbacks, 0)

    def test_events_recovers_transaction_after_pauta_failure(self):
        conn = FakeConnection("bronze.eventos_pauta_json")
        with patch.object(load_eventos.time, "sleep"), patch.object(
            load_eventos.api, "buscar_pauta_evento", return_value=[]
        ):
            result = load_eventos.carregar_evento_bronze(conn, {"id": 123})
        self.assertEqual(conn.rollbacks, 1)
        self.assertEqual(len(conn.persisted), 1)
        self.assertEqual(result["evento"], "ok")
        self.assertTrue(result["pauta"].startswith("erro:"))

    def test_event_batch_raises_on_partial_failure(self):
        conn = MagicMock()
        with patch.object(load_eventos, "get_connection", return_value=conn), patch.object(
            load_eventos.api, "listar_eventos", return_value=[{"id": 123}]
        ), patch.object(load_eventos, "carregar_evento_bronze", return_value={
            "evento": "ok", "pauta": "erro: timeout"
        }):
            with self.assertRaisesRegex(RuntimeError, "incompleta"):
                load_eventos.executar_carga_eventos(date(2026, 10, 1), date(2026, 10, 6))

    def test_pauta_recuperada_repete_so_evento_falho_e_preserva_retorno(self):
        eventos = [{"id": 123}, {"id": 456}]
        with patch.object(load_eventos, "get_connection"), patch.object(
            load_eventos.api, "listar_eventos", return_value=eventos
        ), patch.object(load_eventos, "carregar_evento_bronze", side_effect=[
            {"evento": "ok", "pauta": "erro: timeout"},
            {"evento": "ok", "pauta": "ok"},
            {"evento": "ok", "pauta": "ok"},
        ]) as carregar:
            self.assertEqual(load_eventos.executar_carga_eventos(date(2026, 10, 1), date(2026, 10, 6)), 2)
        self.assertEqual([c.args[1] for c in carregar.call_args_list], [eventos[0], eventos[1], eventos[0]])
        self.sleep.assert_called_once_with(config.PAUSA_SEGUNDA_PASSAGEM_SEG)

    def test_pauta_persistente_conta_so_erros_finais(self):
        with patch.object(load_eventos, "get_connection"), patch.object(
            load_eventos.api, "listar_eventos", return_value=[{"id": 123}]
        ), patch.object(load_eventos, "carregar_evento_bronze", side_effect=[
            {"evento": "erro: SQL", "pauta": "erro: timeout"},
            {"evento": "ok", "pauta": "erro: timeout"},
        ]) as carregar:
            with self.assertRaisesRegex(RuntimeError, "incompleta: 1 endpoints com erro"):
                load_eventos.executar_carga_eventos(date(2026, 10, 1), date(2026, 10, 6))
        self.assertEqual(carregar.call_count, 2)
        self.sleep.assert_called_once_with(60)

    def test_segunda_passagem_de_eventos_preserva_rollback_por_endpoint(self):
        conn = FakeConnection("tabela-inexistente")
        with patch.object(load_eventos, "get_connection") as conectar, patch.object(
            load_eventos.api, "listar_eventos", return_value=[{"id": 123}]
        ), patch.object(load_eventos.api, "buscar_pauta_evento", side_effect=[RuntimeError("timeout"), []]):
            conectar.return_value.__enter__.return_value = conn
            self.assertEqual(load_eventos.executar_carga_eventos(date(2026, 10, 1), date(2026, 10, 6)), 1)
        self.assertEqual(conn.rollbacks, 1)
        self.assertEqual(len(conn.persisted), 3)

    def test_eventos_sem_falha_nao_fazem_pausa_de_segunda_passagem(self):
        with patch.object(load_eventos, "get_connection"), patch.object(
            load_eventos.api, "listar_eventos", return_value=[{"id": 123}, {"id": 456}]
        ), patch.object(load_eventos, "carregar_evento_bronze", return_value={"evento": "ok", "pauta": "ok"}) as carregar:
            self.assertEqual(load_eventos.executar_carga_eventos(date(2026, 10, 1), date(2026, 10, 6), limit=1), 1)
        carregar.assert_called_once()
        self.sleep.assert_not_called()

    def test_deputado_batch_rolls_back_and_signals_failure(self):
        conn = MagicMock()
        db = conn.__enter__.return_value
        cur = db.cursor.return_value.__enter__.return_value
        cur.fetchall.return_value = [(1,), (2,)]
        # SELECT dos ids; id 1 falha, id 2 ok; id 1 falha de novo na 2ª passagem
        cur.execute.side_effect = [None, RuntimeError("SQL failure"), None, RuntimeError("SQL failure")]
        with patch.object(load_dim_deputado, "get_connection", return_value=conn), patch.object(
            load_dim_deputado.api, "buscar_deputado", return_value={"ultimoStatus": {}}
        ), patch.object(load_dim_deputado.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "incompleta"):
                load_dim_deputado.carregar_dim_deputado()
        self.assertEqual(db.rollback.call_count, 2)  # 1ª e 2ª passagem do id 1
        db.commit.assert_called_once()

    def rodar_dim_deputado(self, buscar_side_effect, ids=(1, 2)):
        conn = MagicMock()
        db = conn.__enter__.return_value
        db.cursor.return_value.__enter__.return_value.fetchall.return_value = [(i,) for i in ids]
        with patch.object(load_dim_deputado, "get_connection", return_value=conn), patch.object(
            load_dim_deputado.api, "buscar_deputado", side_effect=buscar_side_effect
        ) as buscar, patch.object(load_dim_deputado.time, "sleep") as sleep:
            try:
                load_dim_deputado.carregar_dim_deputado(seletivo=True)
                erro = None
            except load_dim_deputado.DimDeputadoIncompleta as exc:
                erro = exc
        return buscar, sleep, db, erro

    def test_deputado_recuperado_na_segunda_passagem_nao_levanta(self):
        buscar, sleep, db, erro = self.rodar_dim_deputado(
            [{"ultimoStatus": {}}, TimeoutError("read timeout"), {"ultimoStatus": {}}]
        )
        self.assertIsNone(erro)
        self.assertEqual([c.args[0] for c in buscar.call_args_list], [1, 2, 2])
        sleep.assert_any_call(load_dim_deputado.PAUSA_SEGUNDA_PASSAGEM_SEG)
        self.assertEqual(db.commit.call_count, 2)

    def test_deputado_persistente_levanta_dim_incompleta(self):
        buscar, sleep, db, erro = self.rodar_dim_deputado(
            [{"ultimoStatus": {}}, TimeoutError("t1"), TimeoutError("t2")]
        )
        self.assertIsInstance(erro, RuntimeError)
        self.assertIn("1 deputados com erro", str(erro))
        self.assertEqual(buscar.call_count, 3)

    def test_dim_deputado_sem_falha_nao_pausa(self):
        _, sleep, _, erro = self.rodar_dim_deputado([{"ultimoStatus": {}}, {"ultimoStatus": {}}])
        self.assertIsNone(erro)
        self.assertNotIn(call(load_dim_deputado.PAUSA_SEGUNDA_PASSAGEM_SEG), sleep.call_args_list)

    def test_conexao_perdida_no_dim_deputado_levanta_na_hora(self):
        conn = MagicMock()
        db = conn.__enter__.return_value
        db.cursor.return_value.__enter__.return_value.fetchall.return_value = [(1,), (2,)]
        db.rollback.side_effect = ConnectionError("conexão perdida")
        with patch.object(load_dim_deputado, "get_connection", return_value=conn), patch.object(
            load_dim_deputado.api, "buscar_deputado", side_effect=TimeoutError("t")
        ) as buscar, patch.object(load_dim_deputado.time, "sleep"):
            with self.assertRaises(ConnectionError):
                load_dim_deputado.carregar_dim_deputado()
        buscar.assert_called_once()


class BronzeSeletivoTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.sleep = self.stack.enter_context(patch.object(load_bronze.time, "sleep"))
        self.conn = MagicMock(closed=0)
        self.cur = self.conn.cursor.return_value.__enter__.return_value
        self.detalhes = {"id": 123, "ementa": "Teste"}
        self.endpoints = {}
        for nome, payload in (
            ("buscar_detalhes", self.detalhes), ("buscar_autores", [{"nome": "Autora"}]),
            ("buscar_temas", [{"codTema": 64}]), ("buscar_tramitacoes", [{"sequencia": 1}]),
        ):
            self.endpoints[nome] = self.stack.enter_context(patch.object(load_bronze.api, nome, return_value=payload))

    def verificar_carga_completa(self, estado):
        resultado = load_bronze.carregar_proposicao_bronze(self.conn, 123, estado=estado)
        self.assertEqual(list(resultado), list(load_bronze._INSERT_SQL))
        self.assertFalse(load_bronze.houve_erro(resultado))
        self.assertEqual(list(resultado.values()), ["ok"] * 4)
        self.assertEqual(self.cur.execute.call_count, 4)
        self.assertEqual(self.conn.commit.call_count, 4)
        for endpoint in self.endpoints.values():
            endpoint.assert_called_once_with(123)

    def test_estado_igual_pula_autores_e_temas_sem_api_insert_ou_pausa(self):
        resultado = load_bronze.carregar_proposicao_bronze(
            self.conn, 123, estado={123: ({"ementa": "Teste", "id": 123}, False)}
        )
        self.assertEqual(resultado, {
            "proposicoes_json": "ok", "autores_json": "pulado",
            "temas_json": "pulado", "tramitacoes_json": "ok",
        })
        self.assertEqual(list(resultado), list(load_bronze._INSERT_SQL))
        self.endpoints["buscar_autores"].assert_not_called()
        self.endpoints["buscar_temas"].assert_not_called()
        self.endpoints["buscar_detalhes"].assert_called_once_with(123)
        self.endpoints["buscar_tramitacoes"].assert_called_once_with(123)
        self.assertEqual([c.args[0] for c in self.cur.execute.call_args_list], [
            load_bronze._INSERT_SQL["proposicoes_json"], load_bronze._INSERT_SQL["tramitacoes_json"],
        ])
        self.assertEqual(self.conn.commit.call_count, 2)
        self.assertEqual(self.sleep.call_count, 2)
        self.conn.rollback.assert_not_called()

    def test_sem_estado_preserva_quatro_endpoints(self):
        self.verificar_carga_completa(None)

    def test_id_ausente_do_estado_recarrega_autores_e_temas(self):
        self.verificar_carga_completa({456: ({"id": 456}, False)})

    def test_detalhes_mudados_recarregam_autores_e_temas(self):
        self.verificar_carga_completa({123: ({"id": 123, "ementa": "Anterior"}, False)})

    def test_estado_pendente_recarrega_autores_e_temas_mesmo_com_detalhes_iguais(self):
        self.verificar_carga_completa({123: (self.detalhes, True)})

    def test_falha_dos_detalhes_forca_autores_e_temas_e_preserva_tramitacoes(self):
        self.endpoints["buscar_detalhes"].side_effect = RuntimeError("timeout")
        resultado = load_bronze.carregar_proposicao_bronze(self.conn, 123, estado={123: (self.detalhes, False)})
        self.assertEqual(resultado["proposicoes_json"], "erro: timeout")
        self.assertEqual(list(resultado.values())[1:], ["ok"] * 3)
        self.assertTrue(load_bronze.houve_erro(resultado))
        self.conn.rollback.assert_called_once()
        self.assertEqual(self.conn.commit.call_count, 3)
        for endpoint in self.endpoints.values():
            endpoint.assert_called_once_with(123)

    def test_erro_ao_gravar_detalhes_tambem_forca_autores_e_temas(self):
        self.cur.execute.side_effect = [RuntimeError("SQL"), None, None, None]
        resultado = load_bronze.carregar_proposicao_bronze(self.conn, 123, estado={123: (self.detalhes, False)})
        self.assertEqual(list(resultado.values()), ["erro: SQL", "ok", "ok", "ok"])
        self.conn.rollback.assert_called_once()
        self.assertEqual(self.conn.commit.call_count, 3)

    def test_estado_bronze_consulta_ids_uma_vez_e_converte_retorno(self):
        self.cur.fetchall.return_value = [(123, self.detalhes, False), (456, {"id": 456}, True)]
        self.assertEqual(load_bronze.carregar_estado_bronze(self.conn, [123, 456, 789]), {
            123: (self.detalhes, False), 456: ({"id": 456}, True),
        })
        self.cur.execute.assert_called_once()
        self.assertEqual(self.cur.execute.call_args.args[1], ([123, 456, 789],))
        self.assertIn("unnest(%s::int[])", self.cur.execute.call_args.args[0])
        self.conn.commit.assert_not_called()

    def test_estado_bronze_sem_ids_devolve_vazio(self):
        self.cur.fetchall.return_value = []
        self.assertEqual(load_bronze.carregar_estado_bronze(self.conn, []), {})
        self.assertEqual(self.cur.execute.call_args.args[1], ([],))

    def test_status_pulado_e_ok_sao_sucesso_outros_status_sao_erro(self):
        self.assertEqual(load_bronze.STATUS_SUCESSO, ("ok", "pulado"))
        self.assertFalse(load_bronze.houve_erro({"autores_json": "pulado", "proposicoes_json": "ok"}))
        for status in ("erro: timeout", "desconhecido", None):
            with self.subTest(status=status):
                self.assertTrue(load_bronze.houve_erro({"autores_json": "pulado", "temas_json": status}))


class IncrementalTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.sleep = self.stack.enter_context(patch.object(extract_bronze.time, "sleep"))
        self.stack.enter_context(patch.object(extract_incremental, "get_connection", return_value=MagicMock()))
        self.stack.enter_context(patch.object(extract_bronze, "get_connection", return_value=MagicMock()))
        self.estado = self.stack.enter_context(patch.object(extract_bronze, "carregar_estado_bronze", return_value={}))
        self.stack.enter_context(patch.object(extract_incremental, "calcular_janela", return_value=(
            date(2026, 10, 3), date(2026, 10, 6)
        )))
        self.acompanhadas = self.stack.enter_context(patch.object(
            extract_incremental, "carregar_ids_acompanhadas", return_value=[]
        ))
        def carregar_extras(ids, levantar_erro, *, seletivo, ids_autores_gravados):
            ids_autores_gravados.extend(ids)
            return list(ids), 0
        self.carregar_extras = MagicMock(side_effect=carregar_extras)

        def carregar(ids, *, levantar_erro, **kwargs):
            if levantar_erro:
                return extract_bronze.carregar_ids(ids, levantar_erro=True, **kwargs)
            return self.carregar_extras(ids, levantar_erro=False, **kwargs)
        self.stack.enter_context(patch.object(extract_incremental, "carregar_ids", side_effect=carregar))
        self.stack.enter_context(patch.object(extract_incremental, "coletar_ids_unicos", return_value=[123]))
        self.reconciliacao = self.stack.enter_context(patch.object(
            extract_incremental, "executar_reconciliacao",
            return_value=(date(2026, 7, 8), date(2026, 10, 6), [456], 0),
        ))
        def reconciliar(*args, ids_autores_gravados, **kwargs):
            resultado = self.reconciliacao.return_value
            ids_autores_gravados.extend(resultado[2])
            return resultado
        self.reconciliacao.side_effect = reconciliar
        self.bronze = self.stack.enter_context(patch.object(
            extract_bronze, "carregar_proposicao_bronze", return_value={"proposicoes_json": "ok", "autores_json": "ok"}
        ))
        self.events = []
        self.stages = {}
        for name in ["executar_carga_eventos", "executar_transformacao_silver", "carregar_dim_deputado", "carregar_dim_orgao"]:
            def execute(*args, stage=name, **kwargs):
                self.events.append(stage)
                return 1
            self.stages[name] = self.stack.enter_context(patch.object(
                extract_incremental, name, side_effect=execute
            ))
        self.register = self.stack.enter_context(patch.object(
            extract_incremental, "registrar_execucao", side_effect=lambda *args: self.events.append("checkpoint")
        ))
        self.api = self.stack.enter_context(patch.object(
            extract_incremental, "atualizar_api", side_effect=lambda: self.events.append("api")
        ))
        self.snapshot = self.stack.enter_context(patch.object(
            extract_incremental, "gravar_snapshot_carteira", side_effect=lambda: self.events.append("snapshot")
        ))
        self.senado = self.stack.enter_context(patch.object(
            extract_incremental, "executar_carga_senado", side_effect=lambda: self.events.append("senado")
        ))
        self.aviso = self.stack.enter_context(patch.object(extract_incremental, "gravar_aviso_senado"))
        self.stack.enter_context(patch.object(extract_incremental, "limpar_aviso_senado"))

    def tipos_registrados(self):
        return [call.args[1] for call in self.register.call_args_list]

    def test_partial_bronze_failure_does_not_advance_window(self):
        self.bronze.return_value = {"proposicoes_json": "erro: timeout"}
        with self.assertRaisesRegex(RuntimeError, "incompleta"):
            extract_incremental.executar_carga_incremental()
        self.register.assert_not_called()
        self.reconciliacao.assert_not_called()
        self.stages["executar_carga_eventos"].assert_not_called()
        self.assertEqual(self.bronze.call_count, 2)
        self.assertIsNone(self.bronze.call_args.kwargs["estado"])
        self.sleep.assert_called_once_with(60)

    def test_pulado_na_janela_nao_falha_nem_recarrega_autores_para_dim(self):
        self.bronze.return_value = {
            "proposicoes_json": "ok", "autores_json": "pulado",
            "temas_json": "pulado", "tramitacoes_json": "ok",
        }
        extract_incremental.executar_carga_incremental()
        self.assertEqual(self.tipos_registrados(), ["incremental", "eventos", "reconciliacao"])
        self.bronze.assert_called_once()
        self.assertIs(self.bronze.call_args.kwargs["estado"], self.estado.return_value)
        self.estado.assert_called_once()
        self.stages["carregar_dim_deputado"].assert_called_once_with(seletivo=True, ids_proposicao=[456])
        self.sleep.assert_not_called()

    def test_janela_recuperada_forca_carga_completa_e_registra_depois(self):
        self.bronze.side_effect = [
            {"proposicoes_json": "ok", "autores_json": "erro: timeout"},
            {"proposicoes_json": "ok", "autores_json": "ok", "temas_json": "ok", "tramitacoes_json": "ok"},
        ]
        extract_incremental.executar_carga_incremental()
        self.assertEqual([c.args[1] for c in self.bronze.call_args_list], [123, 123])
        self.assertIs(self.bronze.call_args_list[0].kwargs["estado"], self.estado.return_value)
        self.assertIsNone(self.bronze.call_args_list[1].kwargs["estado"])
        self.sleep.assert_called_once_with(60)
        self.assertEqual(self.tipos_registrados(), ["incremental", "eventos", "reconciliacao"])
        self.stages["carregar_dim_deputado"].assert_called_once_with(seletivo=True, ids_proposicao=[123, 456])

    def test_log_da_janela_conta_endpoints_ok_pulados_e_erros_finais(self):
        self.bronze.return_value = {
            "proposicoes_json": "ok", "autores_json": "pulado",
            "temas_json": "pulado", "tramitacoes_json": "ok",
        }
        with patch("builtins.print") as imprimir:
            extract_incremental.executar_carga_incremental()
        log = "\n".join(str(c.args[0]) for c in imprimir.call_args_list if c.args)
        self.assertIn("Carga incremental (bronze)", log)
        self.assertIn("Endpoints ok: 2 | pulado: 2 | Endpoints com erro: 0", log)

    def test_dim_recebe_so_uniao_dos_autores_gravados_das_tres_cargas(self):
        with patch.object(extract_incremental, "coletar_ids_unicos", return_value=[123, 124, 125]):
            self.acompanhadas.return_value = [123, 789, 790]
            self.carregar_extras.side_effect = extract_bronze.carregar_ids

            def carregar(conn, id_prop, *, estado):
                if id_prop == 789:
                    return {"autores_json": "erro: timeout"}
                return {
                    "proposicoes_json": "ok", "tramitacoes_json": "ok",
                    "autores_json": "ok" if id_prop in (124, 790) else "pulado",
                    "temas_json": "pulado",
                }

            def reconciliar(*args, ids_autores_gravados, **kwargs):
                ids_autores_gravados.append(456)
                return date(2026, 7, 8), date(2026, 10, 6), [456, 457], 1

            self.bronze.side_effect = carregar
            self.reconciliacao.side_effect = reconciliar
            with self.assertRaisesRegex(RuntimeError, "acompanhadas.*reconciliação"):
                extract_incremental.executar_carga_incremental()
        self.stages["carregar_dim_deputado"].assert_called_once_with(
            seletivo=True, ids_proposicao=[124, 790, 456]
        )
        self.assertEqual(self.tipos_registrados(), ["incremental", "eventos"])
        self.assertEqual([c.args[1] for c in self.bronze.call_args_list], [123, 124, 125, 789, 790, 789])

    def test_pauta_persistente_nao_registra_janela_incremental_nem_eventos(self):
        self.stages["executar_carga_eventos"].side_effect = load_eventos.executar_carga_eventos
        with patch.object(load_eventos, "get_connection"), patch.object(
            load_eventos.api, "listar_eventos", return_value=[{"id": 123}]
        ), patch.object(load_eventos, "carregar_evento_bronze", return_value={
            "evento": "ok", "pauta": "erro: timeout"
        }) as carregar:
            with self.assertRaisesRegex(RuntimeError, "Carga de eventos incompleta"):
                extract_incremental.executar_carga_incremental()
        self.assertEqual(carregar.call_count, 2)
        self.register.assert_not_called()
        self.stages["executar_transformacao_silver"].assert_not_called()
        self.senado.assert_not_called()

    def test_failure_in_any_downstream_stage_does_not_advance_window(self):
        for name, mock in self.stages.items():
            with self.subTest(stage=name):
                previous_effect = mock.side_effect
                mock.side_effect = RuntimeError("stage failed")
                with self.assertRaisesRegex(RuntimeError, "stage failed"):
                    extract_incremental.executar_carga_incremental()
                self.register.assert_not_called()
                mock.side_effect = previous_effect

    def test_success_registers_windows_only_after_all_stages(self):
        extract_incremental.executar_carga_incremental()
        self.assertEqual(self.events, [
            "executar_carga_eventos", "executar_transformacao_silver", "carregar_dim_deputado",
            "carregar_dim_orgao", "checkpoint", "checkpoint", "checkpoint", "senado", "api", "snapshot"
        ])
        self.aviso.assert_not_called()
        self.assertEqual(self.tipos_registrados(), ["incremental", "eventos", "reconciliacao"])
        self.assertEqual(self.register.call_args_list[2].args[2:], (date(2026, 7, 8), date(2026, 10, 6), 1))

    def test_dim_deputado_incompleta_registra_janelas_e_falha_no_fim(self):
        self.stages["carregar_dim_deputado"].side_effect = load_dim_deputado.DimDeputadoIncompleta(
            "Carga de deputados incompleta: 6 deputados com erro."
        )
        with self.assertRaisesRegex(RuntimeError, "6 deputados com erro"):
            extract_incremental.executar_carga_incremental()
        self.assertEqual(self.tipos_registrados(), ["incremental", "eventos", "reconciliacao"])
        self.stages["carregar_dim_orgao"].assert_called_once()
        self.senado.assert_called_once()
        self.api.assert_called_once()
        self.snapshot.assert_called_once()

    def test_falha_do_senado_vira_aviso_sem_falhar_nem_travar_a_camara(self):
        self.senado.side_effect = RuntimeError("HTTP 503")
        extract_incremental.executar_carga_incremental()           # não levanta
        self.assertEqual(self.tipos_registrados(), ["incremental", "eventos", "reconciliacao"])
        self.assertEqual(self.events[-1], "snapshot")
        self.api.assert_called_once()
        self.assertIn("HTTP 503", self.aviso.call_args.args[0])

    def test_falha_da_camara_nao_roda_senado_e_derruba(self):
        self.bronze.return_value = {"proposicoes_json": "erro: timeout"}
        with self.assertRaisesRegex(RuntimeError, "incompleta"):
            extract_incremental.executar_carga_incremental()
        self.senado.assert_not_called()

    def test_erro_nao_bloqueante_da_camara_ainda_roda_o_senado(self):
        self.reconciliacao.side_effect = RuntimeError("API fora do ar")
        with self.assertRaisesRegex(RuntimeError, "conciliação"):
            extract_incremental.executar_carga_incremental()
        self.senado.assert_called_once()
        self.api.assert_called_once()

    def test_falha_no_schema_api_nao_trava_janela_e_falha_no_fim(self):
        self.api.side_effect = RuntimeError("lock timeout")
        with self.assertRaisesRegex(RuntimeError, "schema api falhou: lock timeout"):
            extract_incremental.executar_carga_incremental()
        self.assertEqual(self.tipos_registrados(), ["incremental", "eventos", "reconciliacao"])
        self.snapshot.assert_not_called()

    def test_foto_falha_no_fim_sem_desfazer_janelas(self):
        self.snapshot.side_effect = RuntimeError("foto indisponível")
        with self.assertRaisesRegex(RuntimeError, "foto diária da carteira falhou: foto indisponível"):
            extract_incremental.executar_carga_incremental()
        self.api.assert_called_once()
        self.snapshot.assert_called_once()
        self.assertEqual(self.tipos_registrados(), ["incremental", "eventos", "reconciliacao"])

    def test_foto_roda_apos_cache_mesmo_com_reconciliacao_incompleta(self):
        self.reconciliacao.side_effect = RuntimeError("reconciliação incompleta")
        with self.assertRaisesRegex(RuntimeError, "conciliação"):
            extract_incremental.executar_carga_incremental()
        self.assertEqual(self.events[-2:], ["api", "snapshot"])

    def test_foto_nao_roda_quando_carga_bloqueia_janela(self):
        self.bronze.return_value = {"proposicoes_json": "erro: timeout"}
        with self.assertRaises(RuntimeError):
            extract_incremental.executar_carga_incremental()
        self.snapshot.assert_not_called()

    def test_schema_api_atualiza_mesmo_com_reconciliacao_falhando(self):
        self.reconciliacao.side_effect = RuntimeError("API fora do ar")
        self.api.side_effect = RuntimeError("lock timeout")
        with self.assertRaisesRegex(RuntimeError, "conciliação.*schema api falhou"):
            extract_incremental.executar_carga_incremental()
        self.api.assert_called_once()

    def test_reconciliacao_roda_apos_d14_sem_repetir_seus_ids(self):
        extract_incremental.executar_carga_incremental()
        self.reconciliacao.assert_called_once_with(
            90, levantar_erro=False, ignorar=[123], ids_autores_gravados=ANY
        )

    def test_dim_deputado_recebe_ids_da_janela_e_da_reconciliacao(self):
        extract_incremental.executar_carga_incremental()
        self.stages["carregar_dim_deputado"].assert_called_once_with(seletivo=True, ids_proposicao=[123, 456])

    def test_acompanhadas_entram_na_carga_diaria_sem_repetir(self):
        self.acompanhadas.return_value = [123, 789]
        extract_incremental.executar_carga_incremental()
        self.assertEqual([c.args[1] for c in self.bronze.call_args_list], [123])
        self.carregar_extras.assert_called_once_with(
            [789], levantar_erro=False, seletivo=True, ids_autores_gravados=ANY
        )
        self.reconciliacao.assert_called_once_with(
            90, levantar_erro=False, ignorar=[123, 789], ids_autores_gravados=ANY
        )
        self.stages["carregar_dim_deputado"].assert_called_once_with(seletivo=True, ids_proposicao=[123, 789, 456])
        # qtd do incremental conta só a janela D-14
        self.assertEqual(self.register.call_args_list[0].args[1:], ("incremental", date(2026, 10, 3), date(2026, 10, 6), 1))

    def test_acompanhada_com_erro_nao_trava_a_janela(self):
        self.acompanhadas.return_value = [789]
        for efeito in [{"side_effect": lambda ids, levantar_erro, **kwargs: (list(ids), 1)},
                       {"side_effect": RuntimeError("Conexão com o banco perdida")}]:
            with self.subTest(efeito=efeito):
                self.register.reset_mock()
                self.carregar_extras.configure_mock(**efeito)
                with self.assertRaisesRegex(RuntimeError, "acompanhadas"):
                    extract_incremental.executar_carga_incremental()
                self.assertEqual(self.tipos_registrados(), ["incremental", "eventos", "reconciliacao"])

    def test_erro_na_reconciliacao_registra_incremental_e_falha_no_fim(self):
        for efeito in [
            {"return_value": (date(2026, 7, 8), date(2026, 10, 6), [456], 2)},
            {"side_effect": RuntimeError("API fora do ar")},
        ]:
            with self.subTest(efeito=efeito):
                self.register.reset_mock()
                self.reconciliacao.side_effect = None
                self.reconciliacao.configure_mock(**efeito)
                with self.assertRaisesRegex(RuntimeError, "conciliação"):
                    extract_incremental.executar_carga_incremental()
                self.assertEqual(self.tipos_registrados(), ["incremental", "eventos"])
                self.stages["carregar_dim_orgao"].assert_called()

class WindowTests(unittest.TestCase):
    def test_windows_cover_initial_recent_and_missed_runs(self):
        for last, expected in [
            (None, date(2026, 9, 22)),
            (date(2026, 10, 5), date(2026, 9, 21)),
            (date(2026, 9, 20), date(2026, 9, 6)),
        ]:
            with self.subTest(last=last):
                conn = MagicMock()
                conn.cursor.return_value.__enter__.return_value.fetchone.return_value = (last,)
                with patch.object(extract_incremental, "date") as mock_date:
                    mock_date.today.return_value = date(2026, 10, 6)
                    self.assertEqual(extract_incremental.calcular_janela(conn), (expected, date(2026, 10, 6)))

class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.conn = MagicMock()
        self.cur = self.conn.__enter__.return_value.cursor.return_value.__enter__.return_value

    def test_missing_schema_blocks_execution(self):
        self.cur.fetchone.return_value = (None,)
        with patch.object(check_environment, "get_connection", return_value=self.conn):
            with self.assertRaisesRegex(RuntimeError, "Banco não inicializado"):
                check_environment.check_environment()

    def test_empty_keywords_blocks_execution(self):
        self.cur.fetchone.side_effect = [(name,) for name in check_environment.REQUIRED_RELATIONS] + [(0,)]
        with patch.object(check_environment, "get_connection", return_value=self.conn):
            with self.assertRaisesRegex(RuntimeError, "Nenhuma keyword ativa"):
                check_environment.check_environment()

    def test_initialized_database_passes(self):
        self.cur.fetchone.side_effect = [(name,) for name in check_environment.REQUIRED_RELATIONS] + [(10,), ("extensions.unaccent(text)",)]
        self.cur.fetchall.return_value = []          # sem ids duplicados na gold
        with patch.object(check_environment, "get_connection", return_value=self.conn):
            check_environment.check_environment()
        self.conn.__enter__.return_value.commit.assert_not_called()

    def test_sem_unaccent_bloqueia(self):
        self.cur.fetchone.side_effect = [(name,) for name in check_environment.REQUIRED_RELATIONS] + [(10,), (None,)]
        with patch.object(check_environment, "get_connection", return_value=self.conn):
            with self.assertRaisesRegex(RuntimeError, "unaccent"):
                check_environment.check_environment()

    def test_id_duplicado_da_camara_bloqueia(self):
        self.cur.fetchone.side_effect = [(name,) for name in check_environment.REQUIRED_RELATIONS] + [(10,), ("extensions.unaccent(text)",)]
        self.cur.fetchall.return_value = [(123,)]
        with patch.object(check_environment, "get_connection", return_value=self.conn):
            with self.assertRaisesRegex(RuntimeError, "ids duplicados em gold.vw_monitoramento: 123"):
                check_environment.check_environment()
        self.assertIn(check_environment.SQL_DUPLICADAS, [c.args[0] for c in self.cur.execute.call_args_list])
        # ids da Câmara (menores) vêm primeiro: muitas duplicatas do Senado não escondem uma da Câmara
        self.assertIn("ORDER BY 1 LIMIT", check_environment.SQL_DUPLICADAS)

    def test_duplicata_so_do_senado_avisa_sem_bloquear(self):
        self.cur.fetchone.side_effect = [(name,) for name in check_environment.REQUIRED_RELATIONS] + [(10,), ("extensions.unaccent(text)",)]
        self.cur.fetchall.return_value = [(1008152618,)]
        with patch.object(check_environment, "get_connection", return_value=self.conn), patch(
            "builtins.print"
        ) as saida:
            check_environment.check_environment()
        self.assertTrue(any("::warning::" in str(c.args[0]) and "1008152618" in str(c.args[0])
                            for c in saida.call_args_list))


class BackfillTests(unittest.TestCase):
    def setUp(self):
        sleep = patch.object(extract_bronze.time, "sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def test_janelas_sao_contiguas_limitadas_e_ate_hoje(self):
        janelas = extract_bronze.gerar_janelas(date(2023, 2, 1), date(2026, 10, 13))
        self.assertEqual(janelas[0][0], date(2023, 2, 1))
        self.assertEqual(janelas[-1][1], date(2026, 10, 13))
        for (ini, fim), (prox_ini, _) in zip(janelas, janelas[1:]):
            self.assertLessEqual((fim - ini).days, 89)
            self.assertEqual(prox_ini, fim + timedelta(days=1))
        self.assertLessEqual((janelas[-1][1] - janelas[-1][0]).days, 89)

    def test_janela_unica_quando_periodo_cabe_no_limite(self):
        self.assertEqual(
            extract_bronze.gerar_janelas(date(2026, 10, 1), date(2026, 10, 13)),
            [(date(2026, 10, 1), date(2026, 10, 13))],
        )
        self.assertEqual(extract_bronze.gerar_janelas(date(2026, 10, 2), date(2026, 10, 1)), [])

    def test_ids_deduplicados_entre_janelas_e_temas(self):
        def listar(cod_tema, data_inicio, data_fim):
            return [{"id": 1}, {"id": 2}] if data_inicio.month == 1 else [{"id": 2}, {"id": 3}]

        janelas = [(date(2026, 1, 1), date(2026, 1, 31)), (date(2026, 2, 1), date(2026, 2, 28))]
        with patch.object(extract_bronze.api, "listar_proposicoes_por_tema", side_effect=listar):
            ids = extract_bronze.coletar_ids_janelas(janelas)
        self.assertEqual(ids, [1, 2, 3])

    def test_pular_existentes_nao_recarrega_ids_completos(self):
        conn = MagicMock()
        cur = conn.__enter__.return_value.cursor.return_value.__enter__.return_value
        cur.fetchall.return_value = [(1,)]
        with patch.object(extract_bronze, "get_connection", return_value=conn), patch.object(
            extract_bronze, "carregar_proposicao_bronze", return_value={"proposicoes_json": "ok"}
        ) as carregar:
            extract_bronze.carregar_ids([1, 2], pular_existentes=True)
        carregar.assert_called_once()
        self.assertEqual(carregar.call_args.args[1], 2)

    def test_falha_parcial_levanta_erro_sem_registrar_janela(self):
        conn = MagicMock()
        with patch.object(extract_bronze, "get_connection", return_value=conn), patch.object(
            extract_bronze, "carregar_proposicao_bronze", return_value={"autores_json": "erro: timeout"}
        ):
            with self.assertRaisesRegex(RuntimeError, "incompleta"):
                extract_bronze.carregar_ids([123])
        executed = [c.args[0] for c in conn.__enter__.return_value.cursor.return_value.__enter__.return_value.execute.call_args_list]
        self.assertFalse(any("controle_execucao" in sql for sql in executed))

    def test_reconecta_apos_queda_e_tenta_de_novo_a_mesma_proposicao(self):
        conn1, conn2 = MagicMock(), MagicMock()
        chamadas = []

        def carregar(conn, id_prop, *, estado=None):
            chamadas.append((conn, id_prop))
            if id_prop == 2 and len(chamadas) == 2:
                raise extract_bronze.ConexaoPerdida("server closed the connection unexpectedly")
            return {"proposicoes_json": "ok"}

        with patch.object(extract_bronze, "get_connection", side_effect=[conn1, conn2]) as get_conn, patch.object(
            extract_bronze, "carregar_proposicao_bronze", side_effect=carregar
        ), patch.object(extract_bronze.time, "sleep"):
            extract_bronze.carregar_ids([1, 2, 3])
        self.assertEqual(get_conn.call_count, 2)
        self.assertEqual([id_prop for _, id_prop in chamadas], [1, 2, 2, 3])
        self.assertIs(chamadas[2][0], conn2.__enter__.return_value)
        conn1.__exit__.assert_called_once()

    def test_reconexao_esgotada_levanta_erro_para_retomar(self):
        conn = MagicMock()
        falha = extract_bronze.psycopg2.OperationalError("connection refused")
        with patch.object(
            extract_bronze, "get_connection", side_effect=[conn] + [falha] * len(extract_bronze.RECONEXAO_ESPERAS)
        ) as conectar, patch.object(
            extract_bronze, "carregar_proposicao_bronze", side_effect=extract_bronze.ConexaoPerdida("caiu")
        ) as carregar, patch.object(extract_bronze.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "não recuperada"):
                extract_bronze.carregar_ids([1, 2, 3])
        # Banco fora do ar: um único ciclo de backoff e erro na hora, sem repetir por id
        # nem ir para a 2ª passagem.
        self.assertEqual(conectar.call_count, 1 + len(extract_bronze.RECONEXAO_ESPERAS))
        self.assertEqual(carregar.call_count, 1)
        executed = [c.args[0] for c in conn.__enter__.return_value.cursor.return_value.__enter__.return_value.execute.call_args_list]
        self.assertFalse(any("controle_execucao" in sql for sql in executed))

    def test_reconciliacao_carrega_so_ausentes(self):
        # 1 e 2: já na bronze; 3: ausente; 4: ausente, mas já carregado neste run
        with patch.object(extract_bronze, "date") as mock_date, patch.object(
            extract_bronze, "coletar_ids_janelas", return_value=[1, 2, 3, 4]
        ) as coletar, patch.object(extract_bronze, "get_connection"), patch.object(
            extract_bronze, "carregar_ids_existentes", return_value={1, 2}
        ), patch.object(extract_bronze, "carregar_ids", return_value=([3], 0)) as carregar:
            mock_date.today.return_value = date(2026, 10, 13)
            resultado = extract_bronze.executar_reconciliacao(60, levantar_erro=False, ignorar=[4])
        janelas = coletar.call_args.args[0]
        self.assertEqual(janelas[0][0], date(2026, 10, 13) - timedelta(days=60))
        self.assertEqual(janelas[-1][1], date(2026, 10, 13))
        carregar.assert_called_once_with([3], levantar_erro=False, ids_autores_gravados=None)
        self.assertEqual(resultado, (date(2026, 10, 13) - timedelta(days=60), date(2026, 10, 13), [3], 0))

    def test_carregar_ids_sem_levantar_devolve_erros(self):
        with patch.object(extract_bronze, "get_connection"), patch.object(
            extract_bronze, "carregar_proposicao_bronze", return_value={"autores_json": "erro: 500"}
        ):
            self.assertEqual(extract_bronze.carregar_ids([5], levantar_erro=False), ([5], 1))

    def test_seletivo_carrega_estado_uma_vez_e_pulado_nao_conta_como_erro(self):
        conn = MagicMock()
        estado = {1: ({"id": 1}, False)}
        autores_gravados = []
        with patch.object(extract_bronze, "get_connection", return_value=conn), patch.object(
            extract_bronze, "carregar_estado_bronze", return_value=estado
        ) as carregar_estado, patch.object(extract_bronze, "carregar_proposicao_bronze", side_effect=[
            {"proposicoes_json": "ok", "autores_json": "pulado", "temas_json": "pulado", "tramitacoes_json": "ok"},
            {"proposicoes_json": "ok", "autores_json": "ok", "temas_json": "ok", "tramitacoes_json": "ok"},
        ]) as carregar:
            self.assertEqual(extract_bronze.carregar_ids(
                [1, 2], seletivo=True, ids_autores_gravados=autores_gravados
            ), ([1, 2], 0))
        carregar_estado.assert_called_once_with(conn.__enter__.return_value, [1, 2])
        self.assertEqual(carregar.call_args_list, [
            call(conn.__enter__.return_value, 1, estado=estado),
            call(conn.__enter__.return_value, 2, estado=estado),
        ])
        self.assertEqual(autores_gravados, [2])
        self.sleep.assert_not_called()

    def test_segunda_passagem_so_falhos_com_estado_none_e_erros_finais(self):
        estado = {1: ({"id": 1}, False)}
        autores_gravados = []
        with patch.object(extract_bronze, "get_connection"), patch.object(
            extract_bronze, "carregar_estado_bronze", return_value=estado
        ), patch.object(extract_bronze, "carregar_proposicao_bronze", side_effect=[
            {"autores_json": "erro: timeout", "temas_json": "erro: timeout"},
            {"autores_json": "pulado", "temas_json": "pulado"},
            {"autores_json": "ok", "temas_json": "ok"},
        ]) as carregar:
            self.assertEqual(extract_bronze.carregar_ids(
                [1, 2], seletivo=True, ids_autores_gravados=autores_gravados
            ), ([1, 2], 0))
        self.assertEqual([c.args[1] for c in carregar.call_args_list], [1, 2, 1])
        self.assertEqual([c.kwargs["estado"] for c in carregar.call_args_list], [estado, estado, None])
        self.assertEqual(autores_gravados, [1])
        self.sleep.assert_called_once_with(60)

    def test_autores_gravados_valem_em_qualquer_passagem(self):
        autores_gravados = []
        with patch.object(extract_bronze, "get_connection"), patch.object(
            extract_bronze, "carregar_proposicao_bronze", side_effect=[
                {"autores_json": "ok", "temas_json": "erro: timeout"},
                {"autores_json": "erro: timeout", "temas_json": "erro: timeout"},
                {"autores_json": "erro: timeout", "temas_json": "ok"},
                {"autores_json": "ok", "temas_json": "erro: timeout"},
            ]
        ):
            self.assertEqual(extract_bronze.carregar_ids(
                [1, 2], levantar_erro=False, ids_autores_gravados=autores_gravados
            ), ([1, 2], 2))
        # 1 gravou autores na 1ª passagem (a 2ª falhou): continua valendo para o dim_deputado.
        self.assertEqual(autores_gravados, [1, 2])
        self.sleep.assert_called_once_with(60)

    def test_reconexao_repassa_estado_e_segunda_passagem_forca_carga_completa(self):
        conexoes = [MagicMock(), MagicMock(), MagicMock()]
        estado = {1: ({"id": 1}, False)}
        with patch.object(extract_bronze, "get_connection", side_effect=conexoes), patch.object(
            extract_bronze, "carregar_estado_bronze", return_value=estado
        ) as carregar_estado, patch.object(extract_bronze, "carregar_proposicao_bronze", side_effect=[
            extract_bronze.ConexaoPerdida("caiu"), extract_bronze.psycopg2.InterfaceError("fechada"),
            {"autores_json": "ok"},
        ]) as carregar:
            self.assertEqual(extract_bronze.carregar_ids([1], seletivo=True), ([1], 0))
        carregar_estado.assert_called_once_with(conexoes[0].__enter__.return_value, [1])
        self.assertEqual(carregar.call_args_list, [
            call(conexoes[0].__enter__.return_value, 1, estado=estado),
            call(conexoes[1].__enter__.return_value, 1, estado=estado),
            call(conexoes[2].__enter__.return_value, 1, estado=None),
        ])
        self.assertEqual(self.sleep.call_args_list, [call(5), call(60), call(5)])

    def test_reconciliacao_continua_completa_e_repassa_coletor_de_autores(self):
        autores_gravados = []

        def carregar(conn, id_prop, *, estado):
            self.assertIsNone(estado)
            return {"autores_json": "ok"}

        with patch.object(extract_bronze, "coletar_ids_janelas", return_value=[1, 2]), patch.object(
            extract_bronze, "get_connection"
        ), patch.object(extract_bronze, "carregar_ids_existentes", return_value={1}), patch.object(
            extract_bronze, "carregar_estado_bronze"
        ) as carregar_estado, patch.object(extract_bronze, "carregar_proposicao_bronze", side_effect=carregar) as carga:
            resultado = extract_bronze.executar_reconciliacao(90, ids_autores_gravados=autores_gravados)
        self.assertEqual(resultado[2:], ([2], 0))
        self.assertEqual(autores_gravados, [2])
        carregar_estado.assert_not_called()
        carga.assert_called_once()


class CliBackfillTests(unittest.TestCase):
    def executar_cli(self, *argv):
        with patch.object(extract_bronze, "executar_carga_bronze") as carga, patch.object(
            extract_bronze, "carregar_ids"
        ) as carregar, patch.object(extract_bronze, "listar_ids_novos") as listar, patch.object(
            extract_bronze, "executar_reconciliacao"
        ):
            extract_bronze.main(list(argv))
        return carga, carregar, listar

    def test_ate_e_so_listar_vao_para_a_carga_por_janelas(self):
        carga, carregar, _ = self.executar_cli("--desde", "2023-02-01", "--ate", "2025-10-12", "--so-listar")
        carga.assert_called_once_with(
            desde=date(2023, 2, 1), ate=date(2025, 10, 12), pular_existentes=False, limit=None, so_listar=True
        )
        carregar.assert_not_called()

    def test_ids_carrega_so_os_ids_dados(self):
        carga, carregar, listar = self.executar_cli("--ids", "10,20, 30", "--pular-existentes")
        carregar.assert_called_once_with([10, 20, 30], pular_existentes=True, limit=None)
        carga.assert_not_called()
        listar.assert_not_called()

    def test_ids_com_so_listar_nao_carrega(self):
        _, carregar, listar = self.executar_cli("--ids", "10", "--so-listar")
        listar.assert_called_once_with([10])
        carregar.assert_not_called()

    def test_so_listar_nao_carrega_nada(self):
        with patch.object(extract_bronze, "coletar_ids_janelas", return_value=[1, 2]), patch.object(
            extract_bronze, "listar_ids_novos"
        ) as listar, patch.object(extract_bronze, "carregar_ids") as carregar:
            extract_bronze.executar_carga_bronze(date(2026, 1, 1), date(2026, 2, 1), so_listar=True)
        listar.assert_called_once_with([1, 2])
        carregar.assert_not_called()


class TemasTests(unittest.TestCase):
    def test_temas_definidos_so_em_config(self):
        self.assertEqual(config.TEMAS, [64, 48, 66])
        for modulo in (extract_bronze, extract_incremental, comparar_acompanhamento):
            self.assertIs(modulo.TEMAS, config.TEMAS, modulo.__name__)
        src = Path(__file__).resolve().parents[1] / "src"
        definicoes = [f.name for f in src.glob("*.py") if re.search(r"^TEMAS\s*=", f.read_text(encoding="utf-8"), re.M)]
        self.assertEqual(definicoes, ["config.py"])


class DimDeputadoSelecaoTests(unittest.TestCase):
    def consulta(self, **kwargs):
        conn = MagicMock()
        cur = conn.__enter__.return_value.cursor.return_value.__enter__.return_value
        cur.fetchall.return_value = []
        with patch.object(load_dim_deputado, "get_connection", return_value=conn):
            load_dim_deputado.carregar_dim_deputado(**kwargs)
        return cur.execute.call_args.args

    def test_sem_argumentos_carrega_todos(self):
        sql, params = self.consulta()
        self.assertIn("proposicoes_proponentes", sql)
        self.assertNotIn("dim_deputado", sql)
        self.assertIsNone(params)

    def test_seletivo_ausentes_autores_do_run_e_defasados(self):
        sql, params = self.consulta(seletivo=True, ids_proposicao=[1, 2])
        self.assertIn("NOT EXISTS (SELECT 1 FROM silver.dim_deputado", sql)
        self.assertIn("id_proposicao = ANY(%(ids)s)", sql)
        self.assertIn("d.data_extracao < now() - make_interval(days => %(refresh_dias)s)", sql)
        self.assertIn("LIMIT", sql)
        self.assertEqual(params, {"refresh_dias": 7, "ids": [1, 2]})

    def test_seletivo_relatores_nao_consulta_autores(self):
        sql, params = self.consulta(seletivo=True, somente_relatores=True)
        self.assertIn("silver.evento_pauta", sql)
        self.assertIn("NOT EXISTS (SELECT 1 FROM silver.dim_deputado", sql)
        self.assertIn("make_interval", sql)
        self.assertNotIn("proposicoes_proponentes", sql)
        self.assertEqual(params["ids"], [])


class PautaTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(pipeline_pautas, "get_connection", return_value=MagicMock()))
        mock_date = self.stack.enter_context(patch.object(pipeline_pautas, "date"))
        mock_date.today.return_value = date(2026, 10, 6)
        self.calls = MagicMock()
        self.stages = {}
        for name in ["executar_carga_eventos", "executar_transformacao_eventos", "carregar_dim_deputado",
                     "carregar_dim_orgao", "registrar_execucao", "executar_pautas_senado", "atualizar_api"]:
            mock = self.stack.enter_context(patch.object(pipeline_pautas, name))
            self.calls.attach_mock(mock, name)
            self.stages[name] = mock
        self.stages["executar_carga_eventos"].return_value = 12
        self.aviso = self.stack.enter_context(patch.object(pipeline_pautas, "gravar_aviso_senado"))
        self.stack.enter_context(patch.object(pipeline_pautas, "limpar_aviso_senado"))

    def test_refreshes_events_and_relatores_without_advancing_propositions(self):
        with patch.object(load_snapshot, "get_connection") as conexao_foto:
            pipeline_pautas.executar_pipeline_pautas()
        conexao_foto.assert_not_called()
        self.stages["executar_carga_eventos"].assert_called_once_with(date(2026, 9, 29), date(2026, 10, 20))
        self.stages["carregar_dim_deputado"].assert_called_once_with(somente_relatores=True, seletivo=True)
        register = self.stages["registrar_execucao"]
        register.assert_called_once()
        self.assertEqual(register.call_args.args[1:], ("eventos", date(2026, 9, 29), date(2026, 10, 20), 12))
        self.assertEqual([c[0] for c in self.calls.mock_calls], [
            "executar_carga_eventos", "executar_transformacao_eventos", "carregar_dim_deputado",
            "carregar_dim_orgao", "registrar_execucao", "executar_pautas_senado", "atualizar_api"
        ])

    def test_falha_do_senado_nas_pautas_vira_aviso(self):
        self.stages["executar_pautas_senado"].side_effect = RuntimeError("HTTP 503")
        pipeline_pautas.executar_pipeline_pautas()                  # não levanta
        self.assertEqual([c.args[1] for c in self.stages["registrar_execucao"].call_args_list], ["eventos"])
        self.stages["atualizar_api"].assert_called_once()
        self.assertIn("HTTP 503", self.aviso.call_args.args[0])

    def test_relator_incompleto_registra_eventos_atualiza_api_e_falha_no_fim(self):
        self.stages["carregar_dim_deputado"].side_effect = load_dim_deputado.DimDeputadoIncompleta(
            "Carga de deputados incompleta: 1 deputados com erro."
        )
        with self.assertRaisesRegex(RuntimeError, "1 deputados com erro"):
            pipeline_pautas.executar_pipeline_pautas()
        self.assertEqual([c.args[1] for c in self.stages["registrar_execucao"].call_args_list], ["eventos"])
        self.stages["carregar_dim_orgao"].assert_called_once()
        self.stages["atualizar_api"].assert_called_once()

    def test_falha_no_schema_api_nao_registra_incremental(self):
        self.stages["atualizar_api"].side_effect = RuntimeError("lock timeout")
        with self.assertRaisesRegex(RuntimeError, "lock timeout"):
            pipeline_pautas.executar_pipeline_pautas()
        self.assertEqual([c.args[1] for c in self.stages["registrar_execucao"].call_args_list], ["eventos"])

    def test_failed_stage_does_not_register_success(self):
        for name in ["executar_carga_eventos", "executar_transformacao_eventos", "carregar_dim_deputado", "carregar_dim_orgao"]:
            with self.subTest(stage=name):
                self.stages[name].side_effect = RuntimeError("refresh failed")
                with self.assertRaisesRegex(RuntimeError, "refresh failed"):
                    pipeline_pautas.executar_pipeline_pautas()
                self.stages["registrar_execucao"].assert_not_called()
                self.stages["atualizar_api"].assert_not_called()
                self.stages[name].side_effect = None

    def test_pauta_persistente_apos_segunda_passagem_nao_registra_eventos(self):
        self.stages["executar_carga_eventos"].side_effect = load_eventos.executar_carga_eventos
        with patch.object(load_eventos.time, "sleep") as sleep, patch.object(
            load_eventos, "get_connection"
        ), patch.object(load_eventos.api, "listar_eventos", return_value=[{"id": 123}]), patch.object(
            load_eventos, "carregar_evento_bronze", return_value={"evento": "ok", "pauta": "erro: timeout"}
        ) as carregar:
            with self.assertRaisesRegex(RuntimeError, "Carga de eventos incompleta"):
                pipeline_pautas.executar_pipeline_pautas()
        self.assertEqual(carregar.call_count, 2)
        sleep.assert_called_once_with(60)
        self.stages["registrar_execucao"].assert_not_called()
        self.stages["atualizar_api"].assert_not_called()

    def test_pauta_recuperada_na_segunda_passagem_registra_so_eventos(self):
        self.stages["executar_carga_eventos"].side_effect = load_eventos.executar_carga_eventos
        with patch.object(load_eventos.time, "sleep") as sleep, patch.object(
            load_eventos, "get_connection"
        ), patch.object(load_eventos.api, "listar_eventos", return_value=[{"id": 123}]), patch.object(
            load_eventos, "carregar_evento_bronze", side_effect=[
                {"evento": "ok", "pauta": "erro: timeout"}, {"evento": "ok", "pauta": "ok"},
            ]
        ) as carregar:
            pipeline_pautas.executar_pipeline_pautas()
        self.assertEqual(carregar.call_count, 2)
        sleep.assert_called_once_with(60)
        self.assertEqual([c.args[1] for c in self.stages["registrar_execucao"].call_args_list], ["eventos"])
        self.stages["atualizar_api"].assert_called_once()

    def test_event_transformation_does_not_write_propositions(self):
        conn = MagicMock()
        with patch.object(load_silver, "get_connection", return_value=conn):
            load_silver.executar_transformacao_eventos()
        sql = conn.__enter__.return_value.cursor.return_value.__enter__.return_value.execute.call_args.args[0]
        self.assertIn("INSERT INTO silver.evento", sql)
        self.assertIn("INSERT INTO silver.evento_pauta", sql)
        self.assertNotIn("INSERT INTO silver.proposicao", sql)
        conn.__enter__.return_value.commit.assert_called_once()

    def test_relatores_mode_does_not_query_authors(self):
        conn = MagicMock()
        cur = conn.__enter__.return_value.cursor.return_value.__enter__.return_value
        cur.fetchall.return_value = []
        with patch.object(load_dim_deputado, "get_connection", return_value=conn):
            load_dim_deputado.carregar_dim_deputado(somente_relatores=True)
        sql = cur.execute.call_args.args[0]
        self.assertIn("silver.evento_pauta", sql)
        self.assertNotIn("proposicoes_proponentes", sql)


class InclusaoTests(unittest.TestCase):
    def test_carrega_so_acompanhadas_ausentes_sem_registrar_janela(self):
        conn = MagicMock()
        with patch.object(pipeline_inclusao, "get_connection", return_value=conn), patch.object(
            pipeline_inclusao, "carregar_ids_acompanhadas", return_value=[1, 2, 3]
        ), patch.object(
            pipeline_inclusao, "carregar_ids_existentes", side_effect=[{1, 3}, {1, 2, 3}]
        ), patch.object(
            pipeline_inclusao, "carregar_ids", return_value=([2], 0)
        ) as carregar, patch.object(pipeline_inclusao, "executar_transformacao_silver") as silver, patch.object(
            pipeline_inclusao, "carregar_dim_deputado"
        ) as dep, patch.object(pipeline_inclusao, "carregar_dim_orgao") as orgao, patch.object(
            pipeline_inclusao, "atualizar_api"
        ) as api, patch.object(load_snapshot, "get_connection") as conexao_foto:
            pipeline_inclusao.executar_pipeline_inclusao()
        conexao_foto.assert_not_called()
        api.assert_called_once()
        carregar.assert_called_once_with([2], levantar_erro=False)
        silver.assert_called_once()
        dep.assert_called_once_with(seletivo=True, ids_proposicao=[2])
        orgao.assert_called_once()
        self.assertFalse(hasattr(pipeline_inclusao, "registrar_execucao"))

    def rodar(self, ausentes, erros, existentes_depois=()):
        with patch.object(pipeline_inclusao, "get_connection"), patch.object(
            pipeline_inclusao, "carregar_ids_acompanhadas", return_value=ausentes
        ), patch.object(
            pipeline_inclusao, "carregar_ids_existentes", side_effect=[set(), set(existentes_depois)]
        ), patch.object(
            pipeline_inclusao, "carregar_ids", return_value=(ausentes, erros)
        ), patch.object(pipeline_inclusao, "executar_transformacao_silver") as silver, patch.object(
            pipeline_inclusao, "carregar_dim_deputado"
        ), patch.object(pipeline_inclusao, "carregar_dim_orgao"), patch.object(pipeline_inclusao, "atualizar_api"):
            pipeline_inclusao.executar_pipeline_inclusao()
        return silver

    def test_id_invalido_nao_bloqueia_as_demais(self):
        # 2 proposições, 4 endpoints com erro (uma inteira falhou): segue para a silver
        self.rodar([2, 3], 4, existentes_depois={3}).assert_called_once()

    def test_deputado_incompleto_nao_segura_a_inclusao(self):
        with patch.object(pipeline_inclusao, "get_connection"), patch.object(
            pipeline_inclusao, "carregar_ids_acompanhadas", return_value=[2]
        ), patch.object(
            pipeline_inclusao, "carregar_ids_existentes", side_effect=[set(), {2}]
        ), patch.object(pipeline_inclusao, "carregar_ids", return_value=([2], 0)), patch.object(
            pipeline_inclusao, "executar_transformacao_silver"
        ), patch.object(
            pipeline_inclusao, "carregar_dim_deputado",
            side_effect=load_dim_deputado.DimDeputadoIncompleta("Carga de deputados incompleta: 1 deputados com erro."),
        ), patch.object(pipeline_inclusao, "carregar_dim_orgao") as orgao, patch.object(
            pipeline_inclusao, "atualizar_api"
        ) as api:
            with self.assertRaisesRegex(RuntimeError, "1 deputados com erro"):
                pipeline_inclusao.executar_pipeline_inclusao()
        orgao.assert_called_once()
        api.assert_called_once()

    def test_falha_total_interrompe_antes_da_silver(self):
        with self.assertRaisesRegex(RuntimeError, "Nenhuma proposição"):
            self.rodar([2], 4)


class GoldSqlTests(unittest.TestCase):
    SQL_DIR = Path(__file__).resolve().parents[1] / "sql"
    # Cópias materializadas lidas só pelos contratos, sem view fina em api.
    CACHE_PRIVADO = ("vw_ultima_tramitacao", "vw_base_analisada")

    def view(self, nome):
        sql = re.sub(r"--[^\n]*", "", (self.SQL_DIR / "schema_gold.sql").read_text(encoding="utf-8"))
        return re.search(rf"CREATE OR REPLACE VIEW gold\.{nome} AS(.*?);", sql, re.S).group(1)

    def test_monitoramento_inclui_acompanhadas_e_radar_com_corte(self):
        v = self.view("vw_monitoramento")
        self.assertIn("LEFT JOIN gold.vw_proposicao_keywords kw", v)
        # acompanhada pelo grupo do projeto (as duas casas), calculada em vw_grupo_projeto
        self.assertIn("WHERE kw.id_proposicao IS NOT NULL OR g.grupo_acompanhado", v)
        self.assertIn("coalesce(g.data_origem_grupo, p.data_apresentacao) >= DATE '2026-09-01'", v)
        self.assertNotIn("UNION", v)
        # colunas novas só no fim (CREATE OR REPLACE VIEW não aceita reordenar)
        select = v.split("FROM silver.proposicao p")[0]
        self.assertLess(select.index("nome_orgao_atual"), select.index("AS acompanhada"))
        self.assertLess(select.index("AS acompanhada"), select.index("AS em_radar"))
        # depois de em_radar, só colunas acrescentadas no fim (tipo e apresentação, para o BI;
        # casa e grupo do projeto, para o Senado)
        self.assertTrue(select.rstrip().endswith("ids_vinculados"))

    def test_pautas_expoem_filtros_no_fim(self):
        select = self.view("vw_pautas_monitoradas").split("FROM silver.evento_pauta")[0]
        self.assertTrue(select.rstrip().endswith("chave_projeto"))
        self.assertLess(select.index("m.em_radar"), select.index("casa"))
        self.assertLess(select.index("e.nome_orgao"), select.index("m.id_proposicao"))

    def test_movimentacoes_usa_marca_do_alerta_e_limite_de_30_dias(self):
        v = self.view("vw_movimentacoes")
        self.assertIn("tipo_carga = 'alerta_movimentacoes'", v)
        self.assertIn("t.data_extracao >", v)
        self.assertIn("t.data_hora >= current_date - 30", v)
        self.assertIn("eh_relator", v)

    def test_seed_idempotente_aplicada_antes_da_gold(self):
        seed = (self.SQL_DIR / "seed_acompanhadas.sql").read_text(encoding="utf-8")
        self.assertIn("ON CONFLICT (id_proposicao) DO NOTHING", seed)
        self.assertGreaterEqual(len(re.findall(r"\(\d+, 'planilha_antiga'", seed)), 50)
        fonte = Path(setup_db.__file__).read_text(encoding="utf-8")
        self.assertLess(fonte.index("schema_silver.sql"), fonte.index("seed_acompanhadas.sql"))
        self.assertLess(fonte.index("seed_acompanhadas.sql"), fonte.index("schema_gestao.sql"))
        self.assertLess(fonte.index("schema_gestao.sql"), fonte.index("drop_api.sql"))
        self.assertLess(fonte.index("drop_api.sql"), fonte.index("schema_gold.sql"))

    def test_schema_gestao_sem_drop_e_idempotente(self):
        sql = re.sub(r"--[^\n]*", "", (self.SQL_DIR / "schema_gestao.sql").read_text(encoding="utf-8"))
        # DROP só de trigger (recriado em seguida); nunca de tabela/schema
        self.assertNotRegex(sql, r"DROP\s+(TABLE|SCHEMA|VIEW|COLUMN)")
        self.assertNotIn("TRUNCATE TABLE", sql.upper())
        for criacao in re.findall(r"CREATE TABLE (?:IF NOT EXISTS )?([\w.]+)", sql):
            self.assertIn(f"CREATE TABLE IF NOT EXISTS {criacao}", sql)
        self.assertNotRegex(sql, r"CREATE (UNIQUE )?INDEX (?!IF NOT EXISTS)")
        self.assertIn("REVOKE ALL ON ALL TABLES IN SCHEMA gestao FROM PUBLIC, anon, authenticated", sql)
        self.assertIn("ALTER DEFAULT PRIVILEGES IN SCHEMA gestao REVOKE ALL ON TABLES", sql)

    def test_api_derrubado_antes_da_gold_e_recriado_depois(self):
        fonte = Path(setup_db.__file__).read_text(encoding="utf-8")
        ordem = [fonte.index(f'apply_sql_file(cur, "{nome}")') for nome in (
            "schema_gestao.sql", "drop_api.sql", "schema_gold.sql", "schema_api.sql",
            "papel_legislativo_app.sql", "schema_contratos.sql")]
        self.assertEqual(ordem, sorted(ordem))

    def test_api_expoe_so_views_finas_com_relogio_na_leitura(self):
        sql = re.sub(r"--[^\n]*", "", (self.SQL_DIR / "schema_api.sql").read_text(encoding="utf-8"))
        cache = re.findall(r"CREATE MATERIALIZED VIEW api_cache\.(\w+)", sql)
        self.assertEqual(sorted(cache), sorted(load_api.MATERIALIZADAS))
        # vw_ultima_carga é a única sem cache: lê bronze.controle_execucao direto
        publicas = [v for v in cache if v not in self.CACHE_PRIVADO]
        self.assertEqual(sorted(re.findall(r"CREATE VIEW api\.(\w+)", sql)), sorted(publicas + ["vw_ultima_carga"]))
        # índice único em todas: exigido pelo REFRESH ... CONCURRENTLY
        self.assertEqual(sorted(re.findall(r"CREATE UNIQUE INDEX ON api_cache\.(\w+)", sql)), sorted(cache))
        # nada que dependa do relógio congelado no cache
        for bloco in re.findall(r"CREATE MATERIALIZED VIEW.*?;", sql, re.S):
            self.assertNotRegex(bloco, r"now\(\)|CURRENT_DATE|dias_sem_movimentacao|status_alerta")
        self.assertIn("GRANT SELECT ON ALL TABLES IN SCHEMA api TO anon", sql)
        self.assertNotRegex(sql, r"GRANT[^;]*api_cache[^;]*anon")
        # chave anon é pública (modelo do Power BI no repositório): gold só para leitura
        self.assertRegex(sql, r"REVOKE INSERT, UPDATE, DELETE, TRUNCATE[^;]*ON ALL TABLES IN SCHEMA gold FROM anon")
        self.assertRegex(sql, r"ALTER DEFAULT PRIVILEGES[^;]*IN SCHEMA gold\s+REVOKE INSERT[^;]*FROM anon")
        # tramitações filtradas pelo cache, atualizado antes na mesma transação
        self.assertLess(load_api.MATERIALIZADAS.index("vw_monitoramento"), load_api.MATERIALIZADAS.index("vw_tramitacoes"))
        self.assertLess(load_api.MATERIALIZADAS.index("vw_tramitacoes"), load_api.MATERIALIZADAS.index("vw_ultima_tramitacao"))

    def test_relogio_em_horario_de_brasilia(self):
        # sessão UTC × horários da Câmara sem fuso: now()/CURRENT_DATE puros erram 3 h
        for arquivo in ("schema_gold.sql", "schema_api.sql"):
            sql = re.sub(r"--[^\n]*", "", (self.SQL_DIR / arquivo).read_text(encoding="utf-8"))
            self.assertNotRegex(sql, r"data_hora_inicio > now\(\)|CURRENT_DATE - (p\.)?data_ultima")
            self.assertIn("data_hora_inicio > (now() AT TIME ZONE 'America/Sao_Paulo')", sql)

    def test_status_cancelada_primeiro_e_igual_na_gold_e_no_api(self):
        def casos(arquivo):
            sql = re.sub(r"--[^\n]*", "", (self.SQL_DIR / arquivo).read_text(encoding="utf-8"))
            # o CASE mais próximo do alias (há outros CASE antes no arquivo)
            blocos = re.findall(r"CASE((?:(?!CASE).)*?)END AS status_alerta", sql, re.S)
            # sem alias de tabela e sem espaços, para comparar a regra e não a formatação
            return [re.sub(r"\s+", " ", re.sub(r"\b(e|ep|m)\.", "", b)).replace("situacao_evento", "situacao").strip()
                    for b in blocos]
        gold, api = casos("schema_gold.sql"), casos("schema_api.sql")
        self.assertEqual(len(gold), 2)
        self.assertEqual(gold, api)
        for bloco in gold:
            self.assertTrue(bloco.startswith(
                "WHEN situacao = 'Cancelada' THEN 'Cancelada' WHEN situacao = 'Adiada' THEN 'Adiada'"), bloco)

    def test_refresh_concorrente_numa_transacao(self):
        conn = MagicMock()
        with patch.object(load_api, "get_connection", return_value=conn):
            load_api.atualizar_api()
        cur = conn.__enter__.return_value.cursor.return_value.__enter__.return_value
        sqls = [c.args[0] for c in cur.execute.call_args_list]
        self.assertEqual(len(sqls), len(load_api.MATERIALIZADAS) + 1)
        self.assertTrue(all(s.startswith("REFRESH MATERIALIZED VIEW CONCURRENTLY api_cache.") for s in sqls[:-1]))
        # frescor do cache (RF10) na mesma transação, depois de todos os REFRESH
        self.assertIn("'atualizacao_api'", sqls[-1])
        self.assertIn("now() AT TIME ZONE 'America/Sao_Paulo'", sqls[-1])
        conn.__enter__.return_value.commit.assert_called_once()

    def test_destaque_so_para_designacao_de_relator(self):
        # calculado na silver (cada casa escreve a designação de um jeito)
        self.assertIn("t.eh_relator", self.view("vw_movimentacoes"))

    def test_ambiente_exige_tabela_e_view_novas(self):
        self.assertIn("silver.proposicao_acompanhada", check_environment.REQUIRED_RELATIONS)
        self.assertIn("gold.vw_movimentacoes", check_environment.REQUIRED_RELATIONS)
        self.assertIn("api.vw_tramitacoes", check_environment.REQUIRED_RELATIONS)
        self.assertIn("silver.proposicao_vinculo", check_environment.REQUIRED_RELATIONS)
        self.assertIn("gold.vw_grupo_projeto", check_environment.REQUIRED_RELATIONS)
        for relacao in ("bronze.sf_processo_json", "bronze.sf_mapa_revisora", "silver.dim_senador"):
            self.assertIn(relacao, check_environment.REQUIRED_RELATIONS)
        for relacao in ("gestao.decisao_projeto", "contrato.vw_projeto", "api.vw_painel_decisoes"):
            self.assertIn(relacao, check_environment.REQUIRED_RELATIONS)

    def sql_sem_comentarios(self, arquivo):
        return re.sub(r"--[^\n]*", "", (self.SQL_DIR / arquivo).read_text(encoding="utf-8"))

    def test_painel_publico_tem_colunas_fixas(self):
        # PRD seção 5 / CA12: a única exposição deliberada de gestao à anon
        sql = self.sql_sem_comentarios("schema_contratos.sql")
        select = re.search(r"CREATE VIEW api\.vw_painel_decisoes AS\s+SELECT(.*?)\bFROM\b", sql, re.S).group(1)
        colunas = [re.split(r"[.\s]", item.strip())[-1] for item in select.split(",")]
        self.assertEqual(colunas, ["id_proposicao", "casa", "uuid_projeto", "relevancia", "posicao", "prioridade", "em_carteira"])
        self.assertIn("GRANT SELECT ON api.vw_painel_decisoes TO anon", sql)
        # api = views finas do cache + vw_ultima_carga + a projeção, e nada mais
        api = re.findall(r"CREATE VIEW api\.(\w+)", self.sql_sem_comentarios("schema_api.sql") + sql)
        publicas = [v for v in load_api.MATERIALIZADAS if v not in self.CACHE_PRIVADO]
        self.assertEqual(sorted(api), sorted(publicas + ["vw_ultima_carga", "vw_painel_decisoes"]))

    def test_so_a_projecao_le_gestao(self):
        # nada em api/api_cache/gold lê gestao, exceto a projeção do painel
        for arquivo in sorted(p.name for p in self.SQL_DIR.glob("*.sql")):
            # sondagem: diagnóstico do admin que lista os objetos de gestao; o setup_db não a aplica
            if arquivo in ("schema_gestao.sql", "schema_contratos.sql", "sondagem_privilegios.sql"):
                continue
            self.assertNotRegex(self.sql_sem_comentarios(arquivo), r"\b(gestao|contrato)\.", arquivo)
        criados = re.findall(r"CREATE (?:MATERIALIZED )?VIEW ((?:api|api_cache|gold)\.\w+)", self.sql_sem_comentarios("schema_contratos.sql"))
        self.assertEqual(criados, ["api.vw_painel_decisoes"])

    def test_dependencias_do_cache_so_em_arquivos_recriados(self):
        # gestao nunca é derrubado: não pode depender de nada que o DROP ... CASCADE recria
        recriados = {"drop_api.sql", "schema_gold.sql", "schema_api.sql", "schema_contratos.sql"}
        # sondagem: leitura feita pelo admin depois do setup; o setup_db não a aplica
        nao_aplicados = {"sondagem_privilegios.sql"}
        for arquivo in sorted(p.name for p in self.SQL_DIR.glob("*.sql")):
            if arquivo in recriados or arquivo in nao_aplicados:
                continue
            self.assertNotRegex(self.sql_sem_comentarios(arquivo), r"\b(api_cache|gold|contrato|api)\.\w", arquivo)
        # schema contrato e suas views só existem em schema_contratos.sql, recriado do zero
        sql = self.sql_sem_comentarios("schema_contratos.sql")
        self.assertTrue(sql.lstrip().startswith("DROP SCHEMA IF EXISTS contrato CASCADE;"))
        self.assertIn("CREATE SCHEMA contrato;", sql)

    def test_funcoes_de_gestao_seguras_e_grants_minimos(self):
        sql = self.sql_sem_comentarios("schema_contratos.sql")
        funcoes = re.findall(r"CREATE FUNCTION (gestao\.\w+)\((.*?)\$\$", sql, re.S)
        self.assertGreaterEqual(len(funcoes), 9)
        for nome, corpo in funcoes:
            self.assertIn("SECURITY DEFINER", corpo, nome)
            self.assertIn("SET search_path = pg_catalog, pg_temp", corpo, nome)
        # nenhuma função retorna tipo de linha de contrato.* (o DROP SCHEMA as levaria junto)
        self.assertNotRegex(sql, r"RETURNS (SETOF )?contrato\.")
        # assinaturas velhas: todas as funções de gestao (menos gatilho) são derrubadas antes
        self.assertRegex(sql, r"nspname = 'gestao' AND p\.prorettype <> 'trigger'::regtype")
        grant = re.search(r"GRANT EXECUTE ON FUNCTION(.*?)TO legislativo_app;", sql, re.S).group(1)
        concedidas = sorted(re.findall(r"gestao\.(\w+)\(", grant))
        self.assertEqual(concedidas, ["avaliar", "confirmar_movimentacoes", "desfazer_avaliacao", "salvar_decisao", "solicitar_inclusao", "tentar_inclusao_agora"])
        # dono restrito (PRD §5): toda função de gestao passa a gestao_dono, sem CREATE no schema depois
        self.assertIn("EXECUTE format('ALTER FUNCTION %s OWNER TO gestao_dono', f)", sql)
        self.assertGreater(sql.index("REVOKE CREATE ON SCHEMA gestao FROM gestao_dono"), sql.index("OWNER TO gestao_dono"))
        papeis = self.sql_sem_comentarios("papel_legislativo_app.sql")
        self.assertIn("CREATE ROLE gestao_dono NOLOGIN", papeis)
        ultima_funcao = max(m.start() for m in re.finditer(r"CREATE FUNCTION", sql))
        self.assertGreater(sql.index("REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA gestao FROM PUBLIC"), ultima_funcao)
        self.assertEqual(re.findall(r"GRANT[^;]*\b(?:anon|authenticated)\b[^;]*;", sql),
                         ["GRANT SELECT ON api.vw_painel_decisoes TO anon;"])

    def test_contratos_usam_relogio_de_brasilia(self):
        sql = self.sql_sem_comentarios("schema_contratos.sql")
        self.assertNotRegex(sql, r"(?i)current_date|current_timestamp|localtimestamp")
        for bloco in re.findall(r"CREATE VIEW .*?;", sql, re.S):
            for ocorrencia in re.finditer(r"now\(\)", bloco):
                self.assertTrue(bloco[ocorrencia.end():].startswith(" AT TIME ZONE 'America/Sao_Paulo'"), bloco[:60])


class WorkflowYamlTests(unittest.TestCase):
    def test_aviso_de_falha_so_quando_a_carga_falha_e_timeout_vira_falha(self):
        yml = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "pipeline.yml").read_text(encoding="utf-8")
        self.assertIn("id: carga", yml)
        self.assertIn("if: ${{ failure() && steps.carga.outcome == 'failure' }}", yml)
        passo = int(re.search(r"id: carga[\s\S]*?timeout-minutes: (\d+)", yml).group(1))
        job = int(re.search(r"^    timeout-minutes: (\d+)", yml, re.M).group(1))
        self.assertLess(passo, job)
        self.assertIn("inclusao) python src/pipeline_inclusao.py", yml)


class SilverSqlTests(unittest.TestCase):
    def test_filhos_ignoram_proposicao_ausente_na_silver(self):
        sql_path = Path(__file__).resolve().parents[1] / "sql" / "transform_bronze_to_silver.sql"
        sql = re.sub(r"--[^\n]*", "", sql_path.read_text(encoding="utf-8"))
        comandos = {re.search(r"INSERT INTO (\S+)", c).group(1): c for c in sql.split(";") if "INSERT INTO" in c}
        guarda = "WHERE EXISTS (SELECT 1 FROM silver.proposicao p WHERE p.id_proposicao = b.id_proposicao)"
        for tabela in ("silver.proposicoes_proponentes", "silver.proposicao_tema", "silver.tramitacao"):
            self.assertIn(guarda, comandos[tabela], tabela)


class WorkflowAmbienteTests(unittest.TestCase):
    def test_producao_por_padrao_e_fila_separada_por_ambiente(self):
        yml = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "pipeline.yml").read_text(encoding="utf-8")
        entrada = re.search(r"\n      ambiente:\n(.*?)\n      somente_notificar_n8n:", yml, re.S).group(1)
        self.assertIn("default: producao", entrada)
        # sem o input (Agendador e fluxo da planilha), o job continua no environment da produção
        self.assertIn("environment: ${{ inputs.ambiente == 'homologacao' && 'homologacao' || 'DATABASE_URL' }}", yml)
        self.assertIn("group: monitoramento-proposicoes-pipeline-${{ inputs.ambiente || 'producao' }}", yml)
        self.assertNotRegex(yml, r"cancel-in-progress: true")


if __name__ == "__main__":
    unittest.main()
