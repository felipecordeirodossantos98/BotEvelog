from __future__ import annotations

from io import BytesIO
import pandas as pd
import streamlit as st

from automacoes.termos_irregularidade import (
    CAMINHO_BASE_DECATHLON,
    buscar_observacoes_termo_irregularidade,
    carregar_fila_termo_irregularidade,
    carregar_taxas_tickets_template,
    salvar_resultado_tickets_template,
    salvar_taxas_tickets_template,
)
from utils.config import FRACTION_PASSWORD, FRACTION_USER
from utils.interface import (
    LARGURA_BOTAO,
    avisar_variaveis_faltantes,
    criar_painel_execucao,
    error,
)
from utils.logs import criar_logger_execucao


_CHAVE_RESULTADO = "visual_termo_irregularidade_resultado"
_CHAVE_TAXAS = "visual_termo_irregularidade_taxas"
_CHAVE_ARQUIVO_RESULTADO = "visual_termo_irregularidade_arquivo_resultado"
_PREFIXO_WIDGET_TAXA = "visual_termo_irregularidade_taxa"


def _exportar_resultado(tabela: pd.DataFrame) -> bytes:
    arquivo = BytesIO()
    tabela.to_excel(arquivo, index=False, engine="openpyxl")
    return arquivo.getvalue()


def renderizar_termo_irregularidade() -> None:
    st.subheader("Templates de Termo de Irregularidade")
    faltantes = avisar_variaveis_faltantes("buscar_tdes")

    if _CHAVE_TAXAS not in st.session_state:
        try:
            st.session_state[_CHAVE_TAXAS] = carregar_taxas_tickets_template()
        except Exception as erro:
            error(f"Não foi possível carregar o estado das taxas: {erro}")
            return

    try:
        fila = carregar_fila_termo_irregularidade()
    except Exception as erro:
        error(f"Não foi possível carregar a fila Decathlon: {erro}")
        return

    if fila.empty:
        st.info(
            "Não há pedidos na base Decathlon com Status = CUSTODIA e "
            "Descrição = TERMO DE IRREGULARIDADE."
        )
        st.caption(f"Base consultada: {CAMINHO_BASE_DECATHLON}")
        return

    st.caption(
        f"{len(fila):,} pedido(s) na fila. Fonte: base Decathlon, "
        "filtrada por Status = CUSTODIA e Descrição = TERMO DE IRREGULARIDADE."
    )

    if st.button(
        "Buscar observações no Fraction",
        type="primary",
        width=LARGURA_BOTAO,
        disabled=bool(faltantes) or not FRACTION_USER or not FRACTION_PASSWORD,
        key="visual_termo_irregularidade_buscar",
    ):
        feedback, log_visual = criar_painel_execucao(
            "logs_tickets_de_template"
        )
        log, _ = criar_logger_execucao(
            "tickets_de_template",
            log_visual,
        )
        log("Consulta de observações de termo de irregularidade iniciada.")
        try:
            with st.spinner(
                f"Consultando {len(fila):,} pedido(s) no Fraction..."
            ):
                resultado = buscar_observacoes_termo_irregularidade(
                    fila,
                    log=log,
                )
            st.session_state[_CHAVE_RESULTADO] = resultado["resultado"]
            if resultado.get("total_erros"):
                feedback.warning(
                    f"Consulta concluída com {resultado['total_erros']} pedido(s) "
                    "pendente(s). Confira a planilha de reimportação nos logs.",
                    width="stretch",
                )
            elif resultado.get("fraction_disponivel", True):
                feedback.success(
                    f"Consulta concluída para {resultado['total']:,} pedido(s).",
                    width="stretch",
                )
            else:
                feedback.warning(
                    "O Fraction ficou indisponível. Os pedidos sem consulta "
                    "estão identificados nos cartões dos pedidos.",
                    width="stretch",
                )
        except Exception as erro:
            log(f"Erro: {type(erro).__name__}: {erro}")
            feedback.error(
                f"Erro durante a consulta: {erro}",
                width="stretch",
            )

    tabela_resultado = st.session_state.get(_CHAVE_RESULTADO)
    if tabela_resultado is None:
        return
    arquivo_salvo = st.session_state.get(_CHAVE_ARQUIVO_RESULTADO)
    if arquivo_salvo:
        st.caption(f"Último resultado salvo: {arquivo_salvo}")

    tabela = tabela_resultado.copy()
    taxas = dict(st.session_state.get(_CHAVE_TAXAS, {}))
    tabela["Descrição TDE"] = tabela["Descrição TDE"].fillna("")

    registros = tabela.to_dict(orient="records")
    total_com_taxa = sum(str(pedido["CTE"]) in taxas for pedido in registros)
    st.progress(
        total_com_taxa / max(1, len(registros)),
        text=f"Taxas preenchidas: {total_com_taxa} de {len(registros)} pedidos",
    )

    # Um único formulário evita o rerun do app a cada campo alterado. A pessoa
    # preenche vários valores e salva tudo de uma vez no fim da lista.
    with st.form("visual_termo_irregularidade_form_taxas", border=False):
        for pedido in registros:
            cte = str(pedido["CTE"])
            chave_taxa = f"{_PREFIXO_WIDGET_TAXA}_{cte}"
            observacoes = str(pedido.get("Descrição TDE", "") or "").strip()
            if chave_taxa not in st.session_state:
                st.session_state[chave_taxa] = taxas.get(cte)

            with st.container(border=True):
                st.markdown(f"#### CTE {cte}")
                detalhes = st.columns(5)
                for coluna, rotulo, nome_coluna in zip(
                    detalhes,
                    ("Nota fiscal", "Pedido", "Destino", "UF", "Data do evento"),
                    ("Nota Fiscal", "Pedido", "Destino", "UF", "Dt Evento"),
                ):
                    with coluna:
                        st.caption(rotulo)
                        st.write(str(pedido.get(nome_coluna, "")).strip() or "—")

                taxa_extraori = str(
                    pedido.get("Taxa Extraori (R$)", "") or ""
                ).strip()
                st.caption("Taxa Extraori")
                st.write(f"R$ {taxa_extraori}" if taxa_extraori else "—")

                st.caption("Observações da coleta no Fraction")
                if observacoes:
                    st.text_area(
                        "Observações",
                        value=observacoes,
                        height=130,
                        disabled=True,
                        label_visibility="collapsed",
                        key=f"visual_termo_irregularidade_obs_{cte}",
                    )
                elif pedido.get("Resultado da coleta") == "Falha na consulta":
                    st.warning("A consulta falhou. Reexecute a coleta para este pedido.")
                else:
                    if chave_taxa in st.session_state:
                        st.session_state[chave_taxa] = None
                    st.info("Nenhuma observação foi encontrada para este pedido.")

                st.number_input(
                    "Valor da taxa (R$)",
                    key=chave_taxa,
                    min_value=0.0,
                    step=0.01,
                    format="%.2f",
                    width=220,
                    disabled=not bool(observacoes),
                    help="Informe o valor da taxa em reais.",
                )

        salvar_taxas = st.form_submit_button("Salvar taxas informadas")

    if salvar_taxas:
        taxas = {}
        for pedido in registros:
            if not str(pedido.get("Descrição TDE", "") or "").strip():
                continue
            chave = f"{_PREFIXO_WIDGET_TAXA}_{pedido['CTE']}"
            valor = st.session_state.get(chave)
            if valor is not None:
                taxas[str(pedido["CTE"])] = round(float(valor), 2)
        st.session_state[_CHAVE_TAXAS] = taxas
        salvar_taxas_tickets_template(taxas)
        arquivo_resultado = salvar_resultado_tickets_template(tabela, taxas)
        st.session_state[_CHAVE_ARQUIVO_RESULTADO] = str(arquivo_resultado)
        st.rerun()

    exportar = tabela.copy()
    exportar["Valor da taxa (R$)"] = exportar["CTE"].map(taxas)
    st.download_button(
        "Baixar resultados e taxas",
        data=_exportar_resultado(exportar),
        file_name="termo_irregularidade_resultados.xlsx",
        mime=(
            "application/vnd.openxmlformats-officedocument."
            "spreadsheetml.sheet"
        ),
        type="secondary",
        width=LARGURA_BOTAO,
        key="visual_termo_irregularidade_download",
    )
