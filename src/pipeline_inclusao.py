"""Carga sob demanda das proposições incluídas manualmente pela planilha.

Disparado pelo n8n (modo=inclusao) depois que uma linha nova da aba "Proposições"
é resolvida e gravada em silver.proposicao_acompanhada. Carrega na bronze só as
acompanhadas ainda ausentes das duas casas (Câmara e Senado), atualiza a silver e
as dimensões. Não registra nada em controle_execucao: a janela incremental
continua sendo da carga diária.

Diferente da carga diária (onde a falha do Senado vira aviso), aqui uma falha do
Senado depois da bronze deixa o job vermelho, por decisão do desenho; ela só é
levantada no fim, depois de silver, dimensões e api. O mesmo vale para "nenhuma
ausente carregada": uma acompanhada que falha sempre não impede que a do pedido, já
na bronze, chegue ao cache. Prioridade ao levantar: nenhuma carregada, Senado, deputados. Partido/UF de senador novo só
chega na carga diária (carregar_dim_senador não roda aqui).
"""

from config import eh_camara
from db import get_connection
from extract_bronze import carregar_ids, carregar_ids_existentes
from extract_incremental import carregar_ids_acompanhadas
from extract_senado import carregar_acompanhadas_sf, transformar_com_unicidade
from load_api import atualizar_api
from load_dim_deputado import DimDeputadoIncompleta, carregar_dim_deputado
from load_dim_orgao import carregar_dim_orgao
from load_bronze_senado import carregar_processo
from load_silver import executar_transformacao_silver


def ids_existentes_sf(conn, ids):
    """Ids nativos do Senado (entre os informados) que já estão na bronze."""
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT id_processo FROM bronze.sf_processo_json WHERE id_processo = ANY(%s);", (list(ids),))
        return {linha[0] for linha in cur.fetchall()}


def executar_pipeline_inclusao():
    with get_connection() as conn:
        acompanhadas = carregar_ids_acompanhadas(conn)
        existentes = carregar_ids_existentes(conn)
        acompanhadas_sf = carregar_acompanhadas_sf(conn)  # ids nativos
        existentes_sf = ids_existentes_sf(conn, acompanhadas_sf)
    # Defesa extra: a carga da Câmara nunca recebe um id do Senado (>= SENADO_OFFSET).
    ausentes = [id_prop for id_prop in acompanhadas if eh_camara(id_prop) and id_prop not in existentes]
    print(f"{len(acompanhadas)} proposições acompanhadas; {len(ausentes)} ainda fora da bronze")
    ausentes_sf = [id_proc for id_proc in acompanhadas_sf if id_proc not in existentes_sf]
    print(f"{len(acompanhadas_sf)} acompanhadas do Senado; {len(ausentes_sf)} ainda fora da bronze")

    # Sem levantar erro por id: um id inválido (que continuaria ausente) não pode
    # bloquear as inclusões seguintes. Só falha se nenhuma das ausentes chegou à bronze
    # (conferido no banco, o que também cobre queda de conexão no meio da carga).
    carregados, erros = carregar_ids(ausentes, levantar_erro=False)
    erros_sf = 0
    if ausentes_sf:
        with get_connection() as conn:  # ConexaoPerdida sobe
            for id_processo in ausentes_sf:
                if carregar_processo(conn, id_processo).startswith("erro"):
                    erros_sf += 1
    erro_nenhuma = None
    if ausentes or ausentes_sf:
        with get_connection() as conn:
            existentes = carregar_ids_existentes(conn)
            existentes_sf = ids_existentes_sf(conn, ausentes_sf) if ausentes_sf else set()
        if not any(id_prop in existentes for id_prop in ausentes) and not existentes_sf:
            erro_nenhuma = RuntimeError("Nenhuma proposição incluída pôde ser carregada.")
    executar_transformacao_silver()
    erro_senado = None
    if any(id_proc in existentes_sf for id_proc in ausentes_sf):
        try:
            transformar_com_unicidade()
        except Exception as exc:
            erro_senado = exc  # a Câmara, as dimensões e a api seguem; o job falha no fim
    try:
        carregar_dim_deputado(seletivo=True, ids_proposicao=carregados)
        erro_deputados = None
    except DimDeputadoIncompleta as exc:
        erro_deputados = exc  # partido/UF de um autor não pode segurar a inclusão
    carregar_dim_orgao()
    # se atualizar_api() levantar, os erros guardados não podem sumir
    for erro in (erro_nenhuma, erro_senado, erro_deputados):
        if erro:
            print(f"Erro guardado: {erro!r}")
    atualizar_api()
    print(f"Inclusão concluída: {len(carregados)} proposições processadas, {erros} endpoints com erro; Senado: {erros_sf} processos com erro.")
    if erro_nenhuma:
        raise erro_nenhuma
    if erro_senado:
        raise erro_senado
    if erro_deputados:
        raise erro_deputados


if __name__ == "__main__":
    executar_pipeline_inclusao()
