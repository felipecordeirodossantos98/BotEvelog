from __future__ import annotations

from collections import defaultdict
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import tempfile

import pandas as pd
import streamlit as st

from automacoes.dar_entrada_pedidos import (
    AdicaoRecebimentoIndeterminadaError,
    adicionar_ctes_ao_recebimento_fraction,
    agrupar_etiquetas_importadas,
    baixar_bases_por_romaneios,
    coletar_ctes_liberados_para_entrada,
    gerar_ctes_para_entrada,
    gerar_etiquetas_faltantes,
    montar_base_pedidos,
    normalizar_numeros_romaneio,
    PADRAO_ETIQUETA,
    salvar_base_entrada_pedidos,
)
from automacoes.gerar_romaneios import (
    baixar_etiquetas_drive,
    consultar_dados_performance_ctes,
    preparar_tabela_entrada_para_fila,
    selecionar_txt_novos_do_zip,
)
from servicos.fraction import (
    CredenciaisFractionInvalidasError,
    consultar_ctes_por_etiquetas_fraction,
    consultar_ctes_unitarios_no_fraction,
    consultar_shipments_com_cte_no_fraction,
)
from servicos.fila_romaneios_emissao import FilaRomaneiosEmissao
from servicos.romaneios_finalizados import sincronizar_shipments_finalizados
from utils.interface import (
    LARGURA_BOTAO,
    LARGURA_COMPONENTE,
    avisar_variaveis_faltantes,
    criar_painel_execucao,
    error,
    success,
    warning,
)
from utils.config import (
    ARQUIVO_FILA_ROMANEIOS_EMISSAO,
    ARQUIVO_FILA_ROMANEIOS_ENTRADA,
    ARQUIVO_FILA_ROMANEIOS_DEVOLUCAO,
)
from utils.logs import criar_logger_execucao


CHAVE_RESULTADO = "visual_dar_entrada_pedidos_resultado"
CHAVE_CONFIRMACOES_DIVERGENCIAS = "visual_dar_entrada_pedidos_confirmacoes"
CHAVE_ADICAO_RECEBIMENTO = "visual_dar_entrada_pedidos_processados_v2"
CHAVE_ETIQUETAS_DRIVE = "visual_dar_entrada_pedidos_etiquetas_drive"


def _cte_base_por_volume_devolucao(cte: str, etiquetas: list[str]) -> str:
    """Remove o sufixo de volume quando a consulta já retornou CTE-volume."""
    cte = str(cte).strip()
    for etiqueta in etiquetas:
        encontrado = PADRAO_ETIQUETA.fullmatch(etiqueta.strip())
        if (
            encontrado
            and len(cte) > 14
            and cte.endswith(f"{int(encontrado.group(2)):03d}")
        ):
            return cte[:-3]
    return cte


def _montar_tabela_pedidos_drive_entrada(
    conteudo: bytes,
    nome_arquivo: str,
    *,
    arquivo_fila: Path,
    log,
) -> tuple[pd.DataFrame, int, int]:
    """Confere TXT Entrada sem romaneios, usando status e consultas do Fraction."""
    pedidos = agrupar_etiquetas_importadas(conteudo, nome_arquivo, log=log)
    total_etiquetas = sum(len(pedido["ETIQUETAS"]) for pedido in pedidos)
    fila_entrada = FilaRomaneiosEmissao(arquivo_fila)
    pedidos = _filtrar_etiquetas_ja_na_fila(
        pedidos,
        fila_entrada.etiquetas_conhecidas(),
        log=log,
    )
    etiquetas = list(dict.fromkeys(
        etiqueta
        for pedido in pedidos
        for etiqueta in pedido.get("ETIQUETAS", [])
    ))
    colunas = [
        "CTE",
        "ShipmentId",
        "Tomador",
        "Unidade Emissão",
        "Etiquetas do pedido",
        "Status atual",
        "Volumes Sistema",
        "Volumes Etiquetas",
        "Etiquetas faltantes",
        "CTEs para dar entrada",
    ]
    if not etiquetas:
        return pd.DataFrame(columns=colunas), total_etiquetas, 0

    with tempfile.TemporaryDirectory(
        prefix="botevelog_conferencia_drive_entrada_"
    ) as pasta:
        cte_por_etiqueta = consultar_ctes_por_etiquetas_fraction(
            etiquetas,
            log=log,
        )
        ctes = list(dict.fromkeys(
            cte for cte in cte_por_etiqueta.values() if str(cte).strip()
        ))
        performance = consultar_dados_performance_ctes(
            ctes,
            log=log,
            pasta_temporaria=Path(pasta),
            incluir_unidade_emissao=True,
        )

    etiquetas_por_pedido: dict[str, list[tuple[str, str]]] = defaultdict(list)
    dados_performance_por_pedido: dict[str, list[dict[str, str]]] = defaultdict(list)
    for pedido in pedidos:
        shipment_id = str(pedido["ShipmentId"])
        for etiqueta in pedido.get("ETIQUETAS", []):
            cte_etiqueta = cte_por_etiqueta.get(etiqueta, "")
            dados_cte = performance.get(cte_etiqueta, {})
            etiquetas_por_pedido[shipment_id].append(
                (etiqueta, cte_etiqueta)
            )
            dados_performance_por_pedido[shipment_id].append(dados_cte)

    shipments_com_cte_faltante = [
        shipment_id
        for shipment_id, pares in etiquetas_por_pedido.items()
        if any(not cte.strip() for _, cte in pares)
    ]
    dados_resgate_por_shipment = consultar_shipments_com_cte_no_fraction(
        shipments_com_cte_faltante,
        log=log,
    )
    ctes_resgatados = list(dict.fromkeys(
        str(dados.get("CTE", "")).strip()
        for dados in dados_resgate_por_shipment.values()
        if str(dados.get("CTE", "")).strip()
    ))
    performance_resgate: dict[str, dict[str, str]] = {}
    if ctes_resgatados:
        with tempfile.TemporaryDirectory(
            prefix="botevelog_performance_cte_resgate_"
        ) as pasta:
            performance_resgate = consultar_dados_performance_ctes(
                ctes_resgatados,
                log=log,
                pasta_temporaria=Path(pasta),
                incluir_unidade_emissao=True,
            )

    ctes_consulta = list(dict.fromkeys([
        cte
        for pares in etiquetas_por_pedido.values()
        for _, cte in pares
        if cte.strip()
    ] + ctes_resgatados))
    dados_fraction = consultar_ctes_unitarios_no_fraction(
        ctes_consulta,
        log=log,
    )

    linhas: list[dict[str, object]] = []
    etiquetas_com_cte = 0
    for shipment_id, pares in etiquetas_por_pedido.items():
        etiquetas = list(dict.fromkeys(etiqueta for etiqueta, _ in pares))
        dados_resgate = dados_resgate_por_shipment.get(shipment_id, {})
        cte_resgatado = str(dados_resgate.get("CTE", "")).strip()
        tinha_cte_faltante = any(not cte_etiqueta for _, cte_etiqueta in pares)
        ctes_por_etiqueta = [cte_etiqueta for _, cte_etiqueta in pares]
        ctes_mapeados = list(dict.fromkeys(
            [cte_etiqueta for cte_etiqueta in ctes_por_etiqueta if cte_etiqueta]
            + ([cte_resgatado] if cte_resgatado else [])
        ))
        consultas_cte = [
            dados_fraction.get(cte_consulta, {})
            for cte_consulta in ctes_mapeados
        ]
        dados = dados_resgate if dados_resgate.get("Volumes Sistema") is not None else (
            consultas_cte[0] if consultas_cte else {}
        )
        cte = cte_resgatado or str(dados.get("CTE", "")).strip() or (
            ctes_mapeados[0] if ctes_mapeados else ""
        )
        volumes_consultados = {
            int(item["Volumes Sistema"])
            for item in consultas_cte
            if item.get("Volumes Sistema") is not None
        }
        unidades_emissao = {
            str(item.get("Unidade Emissão", "")).strip()
            for item in (
                dados_performance_por_pedido[shipment_id]
                + [performance_resgate.get(cte, {}) for cte in ctes_mapeados]
            )
            if str(item.get("Unidade Emissão", "")).strip()
        }
        unidade_emissao = (
            next(iter(unidades_emissao)) if len(unidades_emissao) == 1 else ""
        )
        todas_consultas_com_volume = (
            len(consultas_cte) == len(ctes_mapeados)
            and all(item.get("Volumes Sistema") is not None for item in consultas_cte)
        )
        volumes_sistema = dados_resgate.get("Volumes Sistema")
        if volumes_sistema is None:
            volumes_sistema = (
                next(iter(volumes_consultados))
                if todas_consultas_com_volume and len(volumes_consultados) == 1
                else None
            )
        if len(ctes_mapeados) > 1 and len(volumes_consultados) > 1:
            log(
                f"ShipmentId {shipment_id}: os CTEs associados às etiquetas "
                "retornaram totais de volumes diferentes; o volume ficará "
                "pendente para conferência."
            )
        if volumes_sistema is not None:
            volumes_sistema = int(volumes_sistema)
        gerar_por_volume = tinha_cte_faltante
        if (
            not gerar_por_volume
            and volumes_sistema is not None
            and int(volumes_sistema) > 1
            and len(ctes_por_etiqueta) == len(etiquetas)
        ):
            bases_cte = {
                (
                    valor[:-3]
                    if len(valor) > 14
                    and (encontrado := PADRAO_ETIQUETA.fullmatch(etiqueta.strip()))
                    and valor.endswith(f"{int(encontrado.group(2)):03d}")
                    else valor
                )
                for etiqueta, valor in zip(etiquetas, ctes_por_etiqueta)
                if valor
            }
            gerar_por_volume = len(bases_cte) == 1
            if gerar_por_volume:
                cte = next(iter(bases_cte))
        if gerar_por_volume:
            ctes_gerados = gerar_ctes_para_entrada(
                _cte_base_por_volume_devolucao(cte, etiquetas),
                etiquetas,
                volumes_sistema,
            ).splitlines()
            if len(ctes_gerados) == len(etiquetas):
                ctes_por_etiqueta = ctes_gerados
        etiquetas_com_cte += sum(bool(valor.strip()) for valor in ctes_por_etiqueta)
        status_por_cte: dict[str, str] = {}
        for indice, ((_, cte_etiqueta), dados_cte) in enumerate(
            zip(pares, dados_performance_por_pedido[shipment_id])
        ):
            cte_status = (
                ctes_por_etiqueta[indice]
                if indice < len(ctes_por_etiqueta)
                else ""
            )
            status = (
                str(dados_cte.get("Status", "")).strip()
                or str(performance_resgate.get(cte, {}).get("Status", "")).strip()
                or "SEM STATUS"
            )
            chave_status = cte_status or cte_etiqueta or "CTE NÃO LOCALIZADO"
            status_por_cte.setdefault(chave_status, status)
        status_atual = "\n".join(
            (
                status
                if cte != "CTE NÃO LOCALIZADO" and len(status_por_cte) == 1
                else f"{cte}: {status}"
            )
            for cte, status in status_por_cte.items()
        )
        linhas.append({
            "CTE": cte,
            "ShipmentId": shipment_id,
            "Tomador": str(dados.get("Tomador", "")).strip(),
            "Unidade Emissão": unidade_emissao,
            "Etiquetas do pedido": "\n".join(etiquetas),
            "Status atual": status_atual,
            "Volumes Sistema": volumes_sistema,
            "Volumes Etiquetas": len(etiquetas),
            "Etiquetas faltantes": gerar_etiquetas_faltantes(
                shipment_id, etiquetas, volumes_sistema
            ),
            "CTEs para dar entrada": "\n".join(ctes_por_etiqueta),
        })

    log(
        f"TXT Entrada: {total_etiquetas} etiqueta(s) carregada(s); "
        f"{etiquetas_com_cte} com CTE localizado; status atual consultado na Performance."
    )
    return (
        pd.DataFrame(linhas, columns=colunas),
        total_etiquetas,
        etiquetas_com_cte,
    )


def _filtrar_etiquetas_ja_na_fila(
    pedidos: list[dict[str, object]],
    etiquetas_conhecidas: set[str],
    *,
    log,
) -> list[dict[str, object]]:
    conhecidas = {str(etiqueta).strip() for etiqueta in etiquetas_conhecidas}
    filtrados: list[dict[str, object]] = []
    removidas = 0

    for pedido in pedidos:
        por_palete = pedido.get("ETIQUETAS_POR_PALETE")
        if not isinstance(por_palete, dict):
            por_palete = {"Sem palete": pedido.get("ETIQUETAS", [])}

        novas_por_palete = {
            str(palete): [
                str(etiqueta).strip()
                for etiqueta in etiquetas
                if str(etiqueta).strip()
                and str(etiqueta).strip() not in conhecidas
            ]
            for palete, etiquetas in por_palete.items()
        }
        novas_por_palete = {
            palete: etiquetas
            for palete, etiquetas in novas_por_palete.items()
            if etiquetas
        }
        etiquetas_novas = [
            etiqueta
            for etiquetas in novas_por_palete.values()
            for etiqueta in etiquetas
        ]
        etiquetas_anteriores = len(pedido.get("ETIQUETAS", []))
        removidas += max(etiquetas_anteriores - len(etiquetas_novas), 0)
        if not etiquetas_novas:
            continue

        pedido_atualizado = dict(pedido)
        pedido_atualizado["ETIQUETAS"] = etiquetas_novas
        pedido_atualizado["VOLUMES_ETIQUETAS"] = len(etiquetas_novas)
        pedido_atualizado["ETIQUETAS_POR_PALETE"] = novas_por_palete
        ruas = pedido.get("RUA_POR_PALETE", {})
        pedido_atualizado["RUA_POR_PALETE"] = {
            palete: ruas.get(palete, "")
            for palete in novas_por_palete
        }
        filtrados.append(pedido_atualizado)

    if removidas:
        log(
            f"Ignoradas {removidas} etiqueta(s) já presentes na fila Entrada; "
            f"restaram {sum(len(pedido['ETIQUETAS']) for pedido in filtrados)} "
            "etiqueta(s) nova(s) para conferência."
        )
    return filtrados


def renderizar_dar_entrada_pedidos() -> None:
    shipments_finalizados = sincronizar_shipments_finalizados(
        [
            ARQUIVO_FILA_ROMANEIOS_EMISSAO,
            ARQUIVO_FILA_ROMANEIOS_ENTRADA,
            ARQUIVO_FILA_ROMANEIOS_DEVOLUCAO,
        ]
    )
    tab_entrada, tab_devolucoes = st.tabs(
        ["Dar entrada", "Dar entrada devoluções"]
    )
    with tab_entrada:
        _renderizar_fluxo_entrada_pedidos(
            usar_base_drive_entrada=False,
            shipments_finalizados=shipments_finalizados,
        )
    with tab_devolucoes:
        _renderizar_fluxo_entrada_pedidos(
            usar_base_drive_entrada=True,
            shipments_finalizados=shipments_finalizados,
        )


def _renderizar_fluxo_entrada_pedidos(
    *,
    usar_base_drive_entrada: bool,
    shipments_finalizados: set[str],
) -> None:
    modo_entrada = "devolucoes" if usar_base_drive_entrada else "padrao"
    arquivo_fila_entrada = (
        ARQUIVO_FILA_ROMANEIOS_DEVOLUCAO
        if usar_base_drive_entrada
        else ARQUIVO_FILA_ROMANEIOS_ENTRADA
    )
    chave_resultado = f"{CHAVE_RESULTADO}_{modo_entrada}"
    chave_confirmacoes = f"{CHAVE_CONFIRMACOES_DIVERGENCIAS}_{modo_entrada}"
    chave_adicao = f"{CHAVE_ADICAO_RECEBIMENTO}_{modo_entrada}"
    chave_etiquetas_drive = f"{CHAVE_ETIQUETAS_DRIVE}_{modo_entrada}"

    faltantes = avisar_variaveis_faltantes("dar_entrada_pedidos")
    if usar_base_drive_entrada:
        faltantes += avisar_variaveis_faltantes("extrair_performance_emissao")
    numeros_romaneio_texto = ""
    if not usar_base_drive_entrada:
        numeros_romaneio_texto = st.text_area(
            "Números dos romaneios",
            placeholder="Informe um ou mais números, um por linha ou separados por vírgula",
            height=110,
            width=LARGURA_COMPONENTE,
            key="dar_entrada_pedidos_numeros_romaneio",
        )
    numeros_romaneio: list[str] = []
    erro_romaneios = None
    if numeros_romaneio_texto.strip():
        try:
            numeros_romaneio = normalizar_numeros_romaneio(numeros_romaneio_texto)
            st.caption(f"{len(numeros_romaneio)} romaneio(s) válido(s).")
        except ValueError as erro:
            erro_romaneios = str(erro)
            warning(erro_romaneios)

    buscar_drive = st.button(
        "Sincronizar etiquetas do Drive",
        key=f"dar_entrada_pedidos_buscar_etiquetas_drive_{modo_entrada}",
        width=LARGURA_BOTAO,
    )
    if buscar_drive:
        faltantes_drive = avisar_variaveis_faltantes("importar_etiquetas_drive")
        if not faltantes_drive:
            st.session_state.pop(chave_etiquetas_drive, None)
            st.session_state.pop(chave_resultado, None)
            st.session_state.pop(chave_confirmacoes, None)
            _, log_visual = criar_painel_execucao(
                "logs_dar_entrada_pedidos"
            )
            log, _ = criar_logger_execucao(
                "dar_entrada_pedidos",
                log_visual,
                rotulo="buscar_etiquetas_drive_entrada",
            )
            try:
                with tempfile.TemporaryDirectory(
                    prefix="botevelog_entrada_drive_"
                ) as diretorio_temporario:
                    with st.spinner("Buscando arquivos de Entrada no Drive..."):
                        caminho_zip = baixar_etiquetas_drive(
                            pasta_destino=Path(diretorio_temporario),
                            termo_nome="Entrada",
                            log=log,
                        )
                    if caminho_zip is None:
                        warning(
                            "Não encontrei TXT com 'Entrada' no nome dos arquivos do Drive."
                        )
                    else:
                        fila_entrada = FilaRomaneiosEmissao(
                            arquivo_fila_entrada
                        )
                        conteudo_novo, arquivos_novos = selecionar_txt_novos_do_zip(
                            caminho_zip.read_bytes(),
                            fila_entrada.arquivos_dar_entrada_importados(),
                            etiquetas_ja_conhecidas=(
                                fila_entrada.etiquetas_conhecidas()
                            ),
                            termo_nome="Entrada",
                            log=log,
                        )
                        if not arquivos_novos:
                            warning("Não há bases novas para sincronizar.")
                        else:
                            st.session_state[chave_etiquetas_drive] = {
                                "nome": caminho_zip.name,
                                "conteudo": conteudo_novo,
                                "arquivos": arquivos_novos,
                            }
                            st.session_state.pop(chave_resultado, None)
                            st.session_state.pop(
                                chave_confirmacoes,
                                None,
                            )
                            log(
                                f"Selecionados localmente {len(arquivos_novos)} "
                                "TXT(s) novo(s) com 'Entrada' no nome."
                            )
                            success(
                                f"{len(arquivos_novos)} TXT(s) novo(s) carregado(s). "
                                + (
                                    "Confira as etiquetas e monte a base para dar entrada."
                                    if usar_base_drive_entrada
                                    else "Confira os romaneios e monte a base para dar entrada."
                                )
                            )
            except Exception as erro_drive:
                log(
                    f"Falha ao buscar etiquetas no Drive: "
                    f"{type(erro_drive).__name__}: {erro_drive}"
                )
                error(f"Não foi possível buscar etiquetas no Drive: {erro_drive}")

    arquivo_etiquetas_drive = st.session_state.get(chave_etiquetas_drive)
    if arquivo_etiquetas_drive:
        nome_arquivo_etiquetas = str(arquivo_etiquetas_drive["nome"])
        conteudo_etiquetas = bytes(arquivo_etiquetas_drive["conteudo"])
        st.caption(f"Etiquetas carregadas do Drive: {nome_arquivo_etiquetas}")
    else:
        nome_arquivo_etiquetas = ""
        conteudo_etiquetas = b""

    arquivo_pronto = bool(conteudo_etiquetas)
    if not arquivo_pronto:
        st.info("Busque as etiquetas no Drive para continuar.")
    identificador_arquivos = None
    if arquivo_pronto and (usar_base_drive_entrada or numeros_romaneio) and not erro_romaneios:
        identificador_arquivos = sha256(
            modo_entrada.encode("utf-8")
            + b"\0"
            + "\n".join(numeros_romaneio).encode("utf-8")
            + b"\0"
            + nome_arquivo_etiquetas.encode("utf-8")
            + b"\0"
            + conteudo_etiquetas
        ).hexdigest()

    iniciar = st.button(
        (
            "Conferir etiquetas para dar entrada"
            if usar_base_drive_entrada
            else "Montar base para dar entrada"
        ),
        type="primary",
        key=f"dar_entrada_pedidos_montar_{modo_entrada}",
        width=LARGURA_BOTAO,
        disabled=(
            bool(faltantes)
            or (not usar_base_drive_entrada and not numeros_romaneio)
            or bool(erro_romaneios)
            or not arquivo_pronto
        ),
    )
    if iniciar:
        st.session_state.pop(chave_resultado, None)
        st.session_state.pop(chave_confirmacoes, None)
        _, log_visual = criar_painel_execucao(
            "logs_dar_entrada_pedidos"
        )
        log, _ = criar_logger_execucao(
            "dar_entrada_pedidos",
            log_visual,
            rotulo="dar_entrada_pedidos",
        )
        try:
            if usar_base_drive_entrada:
                log("Iniciando conferência pelas etiquetas da base Entrada do Drive.")
                log(
                    f"Registro compartilhado: {len(shipments_finalizados)} "
                    "ShipmentId(s) já finalizados serão mantidos fora da fila."
                )
                with st.spinner(
                    "Consultando status na Performance e volumes no Fraction..."
                ):
                    (
                        tabela_drive,
                        etiquetas_drive_total,
                        etiquetas_drive_mapeadas,
                    ) = _montar_tabela_pedidos_drive_entrada(
                        conteudo_etiquetas,
                        nome_arquivo_etiquetas,
                        arquivo_fila=arquivo_fila_entrada,
                        log=log,
                    )
                if tabela_drive.empty:
                    warning(
                        "Não há etiquetas novas para conferir; elas já foram "
                        "processadas ou já estão na fila Entrada."
                    )
                    return
                if etiquetas_drive_mapeadas < etiquetas_drive_total:
                    warning(
                        f"{etiquetas_drive_total - etiquetas_drive_mapeadas} "
                        "etiqueta(s) não tiveram CTE localizado. Elas aparecem "
                        "na conferência, mas o pedido ficará bloqueado para entrada."
                    )
                resultado = {
                    "tabela": tabela_drive,
                    "pedidos_fora_romaneios": pd.DataFrame(
                        columns=[
                            "CTE", "ShipmentId", "Etiquetas do pedido",
                            "Volumes Fraction", "Volumes Etiquetas",
                            "Etiquetas faltantes", "CTEs para dar entrada", "Situação",
                        ]
                    ),
                    "divergencias": int(
                        (
                            tabela_drive["Volumes Sistema"]
                            != tabela_drive["Volumes Etiquetas"]
                        ).sum()
                    ),
                    "etiquetas_drive_total": etiquetas_drive_total,
                    "etiquetas_drive_mapeadas": etiquetas_drive_mapeadas,
                }
            else:
                log(
                    f"Iniciando consulta para {len(numeros_romaneio)} romaneio(s): "
                    + ", ".join(numeros_romaneio)
                )
                log(
                    f"Registro compartilhado: {len(shipments_finalizados)} "
                    "ShipmentId(s) já finalizados serão mantidos fora da fila de romaneios."
                )
                pedidos = agrupar_etiquetas_importadas(
                    conteudo_etiquetas,
                    nome_arquivo_etiquetas,
                    log=log,
                )
                fila_entrada = FilaRomaneiosEmissao(
                    arquivo_fila_entrada
                )
                pedidos = _filtrar_etiquetas_ja_na_fila(
                    pedidos,
                    fila_entrada.etiquetas_conhecidas(),
                    log=log,
                )
                if not pedidos:
                    warning(
                        "Todas as etiquetas deste arquivo já constam na fila de Entrada."
                    )
                    return
                total_etiquetas = sum(
                    int(pedido["VOLUMES_ETIQUETAS"]) for pedido in pedidos
                )
                log(
                    f"Etiquetas reunidas: {total_etiquetas} etiqueta(s) em "
                    f"{len(pedidos)} ShipmentId(s)."
                )
                with st.spinner(
                    "Consultando o Fraction e montando a conferência..."
                ):
                    bases = baixar_bases_por_romaneios(
                        numeros_romaneio,
                        log=log,
                    )
                    resultado = montar_base_pedidos(
                        bases["unitizado"],
                        bases["inconsistencia"],
                        pedidos,
                        log=log,
                    )
                    resultado["tabela"]["Tomador"] = ""
                    resultado["tabela"]["Status atual"] = ""
                pedidos_fora_romaneios = resultado["pedidos_fora_romaneios"]
                if not pedidos_fora_romaneios.empty:
                    log(
                        f"{len(pedidos_fora_romaneios)} ShipmentId(s) do TXT não "
                        "constam nos Unitizados consultados; permanecerão fora da entrada."
                    )
            st.session_state[chave_resultado] = {
                "arquivos": identificador_arquivos,
                "romaneios": numeros_romaneio if not usar_base_drive_entrada else [],
                "modo": modo_entrada,
                **resultado,
            }
            success(
                f"Consulta montada: {len(resultado['tabela'])} CTE(s) "
                f"e {resultado['divergencias']} divergência(s) de volume."
            )
        except CredenciaisFractionInvalidasError as erro_credenciais:
            warning(str(erro_credenciais))
            return
        except (UnicodeDecodeError, ValueError) as erro_dados:
            log(f"Erro nos arquivos: {type(erro_dados).__name__}: {erro_dados}")
            error(f"Não foi possível montar a consulta: {erro_dados}")
            return
        except Exception as erro_execucao:
            log(f"Erro: {type(erro_execucao).__name__}: {erro_execucao}")
            error(f"A consulta por etiqueta foi interrompida: {erro_execucao}")
            return

    resultado_atual = st.session_state.get(chave_resultado)
    if (
        not resultado_atual
        or not identificador_arquivos
        or resultado_atual.get("arquivos") != identificador_arquivos
    ):
        return

    tabela: pd.DataFrame = resultado_atual["tabela"]
    st.markdown("#### Conferência dos pedidos e volumes")
    st.dataframe(
        tabela,
        hide_index=True,
        width="stretch",
        column_config={
            "CTE": st.column_config.TextColumn("CTE"),
            "ShipmentId": st.column_config.TextColumn("ShipmentId"),
            "Tomador": st.column_config.TextColumn("Tomador", width="medium"),
            "Status atual": st.column_config.TextColumn(
                "Status atual", width="medium"
            ),
            "Etiquetas do pedido": st.column_config.TextColumn(
                "Etiquetas do pedido", width="large"
            ),
            "Volumes Sistema": st.column_config.NumberColumn("Volumes Sistema"),
            "Volumes Etiquetas": st.column_config.NumberColumn("Volumes Etiquetas"),
            "Etiquetas faltantes": st.column_config.TextColumn(
                "Etiquetas faltantes", width="large"
            ),
            "CTEs para dar entrada": st.column_config.TextColumn(
                "CTEs para dar entrada", width="large"
            ),
        },
    )

    pedidos_fora_romaneios: pd.DataFrame = resultado_atual.get(
        "pedidos_fora_romaneios",
        pd.DataFrame(
            columns=[
                "CTE",
                "ShipmentId",
                "Etiquetas do pedido",
                "Volumes Fraction",
                "Volumes Etiquetas",
                "Etiquetas faltantes",
                "CTEs para dar entrada",
                "Situação",
            ]
        ),
    )
    divergencias_df = tabela[
        tabela["Volumes Sistema"].notna()
        & (
            (tabela["Volumes Sistema"] != tabela["Volumes Etiquetas"])
            | tabela["Etiquetas faltantes"].fillna("").astype(str).str.strip().ne("")
        )
    ]
    sem_volume = tabela[tabela["Volumes Sistema"].isna()]
    total_divergencias = len(divergencias_df)
    if total_divergencias:
        warning("Inconsistência de volumes.")
        st.caption(
            "A conferência considera somente as etiquetas bipadas para formar os CTEs. "
            "Etiquetas faltantes ficam fora desta entrada."
        )
    total_sem_volume = len(sem_volume)
    if total_sem_volume:
        warning(
            f"{total_sem_volume} CTE(s) sem volume confirmado no Fraction; "
            "eles não serão liberados para entrada."
        )

    confirmacao_atual = st.session_state.get(
        chave_confirmacoes, {}
    )
    confirmacao_registrada = confirmacao_atual.get("arquivos") == identificador_arquivos
    ctes_confirmados = (
        set(confirmacao_atual.get("ctes", [])) if confirmacao_registrada else set()
    )

    if total_divergencias:
        with st.form(
            key=f"dar_entrada_pedidos_confirmar_{modo_entrada}_{identificador_arquivos[:16]}"
        ):
            selecionados_no_formulario: list[str] = []
            for _, linha in divergencias_df.iterrows():
                cte = str(linha["CTE"])
                etiquetas_faltantes = str(linha["Etiquetas faltantes"]).strip()
                quantidade_faltantes = (
                    len(etiquetas_faltantes.splitlines()) if etiquetas_faltantes else 0
                )
                autorizar = st.checkbox(
                    f"Autorizar CTE {cte}: total de volumes: "
                    f"{int(linha['Volumes Sistema'])}; bipados: "
                    f"{int(linha['Volumes Etiquetas'])}; "
                    f"{quantidade_faltantes} etiqueta(s) faltante(s).",
                    key=f"dar_entrada_pedidos_autorizar_{modo_entrada}_{identificador_arquivos[:16]}_{cte}",
                )
                if autorizar:
                    selecionados_no_formulario.append(cte)

            confirmar_selecao = st.form_submit_button(
                "Confirmar seleção para entrada",
                type="primary",
                width=LARGURA_BOTAO,
            )

        if confirmar_selecao:
            ctes_confirmados = set(selecionados_no_formulario)
            confirmacao_registrada = True
            st.session_state[chave_confirmacoes] = {
                "arquivos": identificador_arquivos,
                "ctes": sorted(ctes_confirmados),
            }
            success(
                f"Confirmação registrada: {len(ctes_confirmados)} de "
                f"{total_divergencias} CTE(s) divergente(s) liberado(s)."
            )

    tabela_para_entrada = tabela.copy()
    situacoes: list[str] = []
    for indice, linha in tabela_para_entrada.iterrows():
        cte = str(linha["CTE"]).strip()
        volumes_sistema = linha["Volumes Sistema"]
        if pd.isna(volumes_sistema):
            tabela_para_entrada.at[indice, "CTEs para dar entrada"] = ""
            situacoes.append("VOLUME DO SISTEMA NÃO LOCALIZADO")
            continue

        if resultado_atual.get("modo") == "devolucoes":
            quantidade_etiquetas = len(
                [
                    etiqueta
                    for etiqueta in str(linha["Etiquetas do pedido"]).splitlines()
                    if etiqueta.strip()
                ]
            )
            ctes_por_etiqueta = [
                valor.strip()
                for valor in str(linha["CTEs para dar entrada"]).splitlines()
                if valor.strip()
            ]
            if len(ctes_por_etiqueta) != quantidade_etiquetas:
                tabela_para_entrada.at[indice, "CTEs para dar entrada"] = ""
                situacoes.append("CTE NÃO LOCALIZADO")
                continue
            sequencias = [
                int(encontrado.group(2))
                for etiqueta in str(linha["Etiquetas do pedido"]).splitlines()
                if (encontrado := PADRAO_ETIQUETA.fullmatch(etiqueta.strip()))
            ]
            ctes_ja_complementados = (
                len(sequencias) == len(ctes_por_etiqueta)
                and all(
                    len(cte) > 14 and cte.endswith(f"{sequencia:03d}")
                    for cte, sequencia in zip(ctes_por_etiqueta, sequencias)
                )
            )
            if (
                int(volumes_sistema) > 1
                and len(set(ctes_por_etiqueta)) == 1
                and not ctes_ja_complementados
            ):
                ctes_por_volume = gerar_ctes_para_entrada(
                    _cte_base_por_volume_devolucao(
                        ctes_por_etiqueta[0],
                        [
                            etiqueta.strip()
                            for etiqueta in str(
                                linha["Etiquetas do pedido"]
                            ).splitlines()
                            if etiqueta.strip()
                        ],
                    ),
                    [
                        etiqueta.strip()
                        for etiqueta in str(linha["Etiquetas do pedido"]).splitlines()
                        if etiqueta.strip()
                    ],
                    int(volumes_sistema),
                ).splitlines()
                if len(ctes_por_volume) == quantidade_etiquetas:
                    tabela_para_entrada.at[indice, "CTEs para dar entrada"] = (
                        "\n".join(ctes_por_volume)
                    )

        divergente = (
            int(volumes_sistema) != int(linha["Volumes Etiquetas"])
            or bool(str(linha["Etiquetas faltantes"]).strip())
        )
        if not divergente:
            situacoes.append("LIBERADO - SEM DIVERGÊNCIA")
        elif not confirmacao_registrada:
            tabela_para_entrada.at[indice, "CTEs para dar entrada"] = ""
            situacoes.append("AGUARDANDO CONFIRMAÇÃO")
        elif cte in ctes_confirmados:
            situacoes.append("CONFIRMADO")
        else:
            tabela_para_entrada.at[indice, "CTEs para dar entrada"] = ""
            situacoes.append("NÃO AUTORIZADO")

    tabela_para_entrada["Situação da entrada"] = situacoes
    resultado_atual["tabela_para_entrada"] = tabela_para_entrada
    pedidos_fora_para_entrada = pedidos_fora_romaneios.copy()
    pedidos_fora_para_entrada["CTEs para dar entrada"] = ""
    pedidos_fora_para_entrada["Situação da entrada"] = (
        "FORA DOS ROMANEIOS CONSULTADOS — NÃO SERÁ INCLUÍDO"
    )
    resultado_atual["pedidos_fora_romaneios_para_entrada"] = pedidos_fora_para_entrada

    situacoes_liberadas = ["LIBERADO - SEM DIVERGÊNCIA", "CONFIRMADO"]
    liberados = tabela_para_entrada["Situação da entrada"].isin(
        situacoes_liberadas
    ).sum()
    pendentes = tabela_para_entrada["Situação da entrada"].isin(
        [
            "AGUARDANDO CONFIRMAÇÃO",
            "NÃO AUTORIZADO",
            "VOLUME DO SISTEMA NÃO LOCALIZADO",
            "CTE NÃO LOCALIZADO",
        ]
    ).sum()
    st.caption(
        f"Próxima etapa: {liberados} CTE(s) liberado(s); "
        f"{pendentes} CTE(s) fora da entrada por confirmação ou volume pendente."
    )

    if not pedidos_fora_para_entrada.empty:
        st.markdown("#### Pedidos fora dos romaneios consultados")
        tabela_fora_romaneios_exibicao = pedidos_fora_para_entrada[
            ["ShipmentId", "Etiquetas do pedido"]
        ]
        st.dataframe(
            tabela_fora_romaneios_exibicao,
            hide_index=True,
            width="stretch",
            column_config={
                "ShipmentId": st.column_config.TextColumn("ShipmentId"),
                "Etiquetas do pedido": st.column_config.TextColumn(
                    "Etiquetas do pedido", width="large"
                ),
            },
        )

    ctes_liberados = coletar_ctes_liberados_para_entrada(tabela_para_entrada)
    registro_adicoes = st.session_state.get(chave_adicao, {})
    if registro_adicoes.get("arquivos") == identificador_arquivos:
        ctes_adicionados = set(registro_adicoes.get("adicionados", []))
        ctes_incerto = set(registro_adicoes.get("incertos", []))
    else:
        ctes_adicionados = set()
        ctes_incerto = set()
    ctes_ja_tentados = ctes_adicionados | ctes_incerto
    ctes_para_adicionar = [
        cte for cte in ctes_liberados if cte not in ctes_ja_tentados
    ]

    if ctes_incerto:
        warning(
            f"A entrada de {len(ctes_incerto)} CTE(s) pode ter sido recebida pelo Fraction. "
            "Confira o resultado no sistema antes de tentar novamente."
        )
    elif ctes_liberados and not ctes_para_adicionar:
        st.info("Todos os CTEs liberados desta base já foram processados no recebimento.")
    elif not ctes_liberados:
        st.info("Não há CTEs liberados para adicionar. Confira as divergências e volumes pendentes.")

    adicionar = st.button(
        "Dar entrada nos pedidos",
        type="primary",
        key=f"dar_entrada_adicionar_{modo_entrada}_{identificador_arquivos[:16]}",
        width=LARGURA_BOTAO,
        disabled=not ctes_para_adicionar,
    )
    if adicionar:
        _, log_visual = criar_painel_execucao(
            "logs_dar_entrada_pedidos"
        )
        log, _ = criar_logger_execucao(
            "dar_entrada_pedidos",
            log_visual,
            rotulo="recebimento_remessa",
        )
        log(
            f"Iniciando entrada de {len(ctes_para_adicionar)} CTE(s) no "
            "Recebimento Remessa."
        )
        try:
            with st.spinner("Dando entrada nos pedidos no Fraction..."):
                resultado_adicao = adicionar_ctes_ao_recebimento_fraction(
                    ctes_para_adicionar,
                    log=log,
                )
            st.session_state[chave_adicao] = {
                "arquivos": identificador_arquivos,
                "adicionados": sorted(
                    ctes_adicionados | set(resultado_adicao["ctes"])
                ),
                "incertos": sorted(ctes_incerto),
            }
            ctes_confirmados = ctes_adicionados | set(resultado_adicao["ctes"])

            try:
                tabela_fila_entrada = preparar_tabela_entrada_para_fila(
                    tabela_para_entrada,
                    ctes_confirmados,
                    devolucao=usar_base_drive_entrada,
                    log=log,
                )
                if tabela_fila_entrada.empty:
                    log(
                        "Nenhum pedido recebido foi incluído na fila de romaneios "
                        "Entrada."
                    )
                else:
                    fila_entrada = FilaRomaneiosEmissao(
                        arquivo_fila_entrada
                    )
                    resultado_fila = fila_entrada.importar_fila(
                        tabela_fila_entrada,
                        [],
                        shipments_finalizados=shipments_finalizados,
                        log=log,
                    )
                    ctes_romaneio = {
                        cte.strip()
                        for valor in tabela_fila_entrada[
                            "CTEs para romaneio"
                        ].fillna("").astype(str)
                        for cte in valor.splitlines()
                        if cte.strip()
                    }
                    log(
                        f"Fila Entrada atualizada: {resultado_fila['novas']} "
                        f"etiqueta(s) adicionada(s), {len(ctes_romaneio)} "
                        "CTE(s) para romaneio, "
                        f"{resultado_fila['repetidas']} já existente(s)."
                    )
            except Exception as erro_fila:
                log(
                    "A entrada foi concluída no Fraction, mas não foi possível "
                    "atualizar a fila de romaneios Entrada: "
                    f"{type(erro_fila).__name__}: {erro_fila}"
                )
                warning(
                    "A entrada foi concluída, mas não foi possível atualizar a "
                    f"fila de romaneios Entrada: {erro_fila}"
                )

            arquivos_drive_entrada = list(
                (arquivo_etiquetas_drive or {}).get("arquivos", [])
            )
            entrada_drive_completa = (
                resultado_atual.get("modo")
                != "devolucoes"
                or resultado_atual.get("etiquetas_drive_total")
                == resultado_atual.get("etiquetas_drive_mapeadas")
            )
            if (
                arquivos_drive_entrada
                and ctes_liberados
                and pendentes == 0
                and set(ctes_liberados).issubset(ctes_confirmados)
                and entrada_drive_completa
            ):
                fila_entrada = FilaRomaneiosEmissao(
                    arquivo_fila_entrada
                )
                registrados = fila_entrada.registrar_arquivos_dar_entrada(
                    arquivos_drive_entrada
                )
                log(
                    f"{registrados} TXT(s) de Entrada registrados como processados "
                    "após confirmação de todos os CTEs no Fraction."
                )
            elif arquivos_drive_entrada:
                log(
                    "TXT de Entrada mantidos como pendentes de sincronização: "
                    "há etiqueta(s) fora do status ENTRADA ou CTE(s) "
                    "aguardando confirmação, volume ou processamento."
                )
            try:
                caminho_base = salvar_base_entrada_pedidos(
                    tabela_para_entrada,
                    pedidos_fora_para_entrada,
                    sorted(ctes_adicionados | set(resultado_adicao["ctes"])),
                    log=log,
                )
                success(
                    f"Entrada concluída: {resultado_adicao['quantidade']} CTE(s) "
                    f"em {resultado_adicao['lotes']} lote(s). Base completa salva em "
                    f"{caminho_base}."
                )
            except Exception as erro_salvamento:
                log(
                    "A entrada foi concluída no Fraction, mas não foi possível "
                    f"salvar a planilha: {type(erro_salvamento).__name__}: "
                    f"{erro_salvamento}"
                )
                warning(
                    "A entrada foi concluída no Fraction, mas a planilha não foi "
                    f"salva: {erro_salvamento}"
                )
        except AdicaoRecebimentoIndeterminadaError as erro_indeterminado:
            st.session_state[chave_adicao] = {
                "arquivos": identificador_arquivos,
                "adicionados": sorted(ctes_adicionados),
                "incertos": sorted(ctes_incerto | set(ctes_para_adicionar)),
            }
            warning(str(erro_indeterminado))
        except CredenciaisFractionInvalidasError as erro_credenciais:
            warning(str(erro_credenciais))
        except Exception as erro_execucao:
            log(f"Erro: {type(erro_execucao).__name__}: {erro_execucao}")
            error(f"A entrada dos CTEs foi interrompida: {erro_execucao}")

    if modo_entrada != "devolucoes":
        arquivo_excel = BytesIO()
        with pd.ExcelWriter(arquivo_excel, engine="openpyxl") as escritor:
            tabela_para_entrada.to_excel(
                escritor,
                index=False,
                sheet_name="Conferencia",
            )
            pedidos_fora_para_entrada.to_excel(
                escritor,
                index=False,
                sheet_name="Fora dos romaneios",
            )
        st.download_button(
            "Baixar conferência em Excel",
            data=arquivo_excel.getvalue(),
            file_name="dar_entrada_em_pedidos.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key=f"dar_entrada_pedidos_baixar_conferencia_{modo_entrada}",
        )
