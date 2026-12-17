from pathlib import Path

import streamlit as st

from elementos_visuais.visual_baixar_danfes import (
    renderizar_baixar_danfes,
)
from elementos_visuais.visual_baixar_relatorios_performance import (
    renderizar_baixar_relatorios_performance,
)
from elementos_visuais.visual_baixar_relatorios_analitico import (
    renderizar_baixar_relatorios_analitico,
)
from elementos_visuais.visual_consultar_tomador import (
    renderizar_consultar_tomador,
)
from elementos_visuais.visual_buscar_tdes import (
    renderizar_buscar_tdes,
)
from elementos_visuais.visual_termo_irregularidade import (
    renderizar_termo_irregularidade,
)
from elementos_visuais.visual_dar_entrada_pedidos import (
    renderizar_dar_entrada_pedidos,
)
from elementos_visuais.visual_gerar_ordens_de_coleta_malotes import (
    renderizar_gerar_ordens_de_coleta,
)
from elementos_visuais.visual_gerar_ordens_de_coleta_equipamentos import (
    renderizar_gerar_ordens_de_coleta_equipamentos,
)
from elementos_visuais.visual_gerar_tickets_zendesk import (
    renderizar_gerar_tickets_zendesk,
)
from elementos_visuais.visual_abertura_tickets_busca import (
    renderizar_abertura_tickets_busca,
)
from elementos_visuais.visual_mega_cartela_lsm import (
    renderizar_mega_cartela_lsm,
)
from elementos_visuais.visual_execucao_automatica import (
    iniciar_agendador_decathlon,
    renderizar_inclusao_ctes_decathlon,
    renderizar_execucao_automatica,
)
from elementos_visuais.visual_gerar_romaneios import (
    renderizar_gerar_romaneios,
)

from utils.arquivos import identificar_fluxo_automacao_sac
from utils.interface import (
    LARGURA_UPLOAD,
    error,
    warning,
)

st.iframe(
    """
    <script>
        window.parent.addEventListener("beforeunload", function (event) {
            event.preventDefault();
            event.returnValue = "";
        });
    </script>
    """,
    width=1,
    height=1,
)


BASE_DIR = Path(__file__).resolve().parent
PAGE_ICON = BASE_DIR / "images" / "evelog-favicon.svg"


st.set_page_config(
    page_title="Bot Evelog",
    page_icon=str(PAGE_ICON),
    layout="wide",
)

# O agendador é independente da aba selecionada e fica ativo durante a vida do app.
iniciar_agendador_decathlon()


RENDERIZADORES = {
    "gerar_ordens_de_coleta": renderizar_gerar_ordens_de_coleta,
    "gerar_tickets_zendesk": renderizar_gerar_tickets_zendesk,
    "baixar_danfes": renderizar_baixar_danfes,
    "buscar_tdes": renderizar_buscar_tdes,
    "baixar_relatorios_performance": renderizar_baixar_relatorios_performance,
}

def renderizar_automacao_sac(arquivos) -> None:
    if not isinstance(arquivos, list):
        arquivos = [arquivos]

    if not arquivos:
        return

    # O mesmo import aceita:
    # - planilha XLSX/XLS -> automações gerais do SAC;
    # - um ou mais PDFs -> fluxo de Ordens de Coleta — Equipamentos.
    extensoes = {
        Path(getattr(arquivo, "name", "")).suffix.lower()
        for arquivo in arquivos
    }

    if extensoes <= {".pdf"}:
        renderizar_gerar_ordens_de_coleta_equipamentos(arquivos)
        return

    if ".pdf" in extensoes:
        warning(
            "No mesmo import, use apenas PDFs para Equipamentos "
            "ou uma planilha XLS/XLSX para as demais automações."
        )
        return

    if len(arquivos) != 1:
        warning(
            "Para as automações por planilha, importe apenas um arquivo "
            "XLS ou XLSX por vez."
        )
        return

    arquivo = arquivos[0]

    try:
        fluxo = identificar_fluxo_automacao_sac(arquivo)
    except Exception as erro_identificacao:
        error(
            "Não foi possível identificar o fluxo da planilha: "
            f"{erro_identificacao}"
        )
        return

    renderizador = RENDERIZADORES.get(fluxo)

    if renderizador is None:
        warning(
            "Não foi possível identificar uma automação "
            "compatível com o arquivo importado."
        )
        return

    renderizador(arquivo)


def renderizar_menu_automacoes_sac() -> None:
    tab_importar, tab_mega_cartela, tab_abertura_tickets = st.tabs(
        [
            "Importar planilha",
            "Mega Cartela LSM",
            "Abertura de tickets",
        ]
    )

    with tab_importar:
        arquivo_sac = st.file_uploader(
            "Importe o arquivo",
            type=["xlsx", "xls", "pdf"],
            accept_multiple_files=True,
            key="arquivo_automacoes_sac",
            width=LARGURA_UPLOAD,
        )
        if arquivo_sac:
            renderizar_automacao_sac(arquivo_sac)

    with tab_mega_cartela:
        renderizar_mega_cartela_lsm()

    with tab_abertura_tickets:
        st.subheader("Abertura de tickets")
        (
            tab_importar_tickets,
            tab_incluir_ctes,
            tab_termo_irregularidade,
            tab_execucao_automatica,
        ) = st.tabs(
            [
                "Importar planilha",
                "Abertura avulsa",
                "Templates de Termo de Irregularidade",
                "Execução automática",
            ]
        )
        with tab_importar_tickets:
            planilha_tickets = st.file_uploader(
                "Importe a planilha de tickets",
                type=["xlsx", "xls"],
                key="arquivo_importacao_tickets_sac",
                width=LARGURA_UPLOAD,
            )
            if planilha_tickets:
                renderizar_abertura_tickets_busca(planilha_tickets)

        with tab_incluir_ctes:
            renderizar_inclusao_ctes_decathlon()

        with tab_execucao_automatica:
            renderizar_execucao_automatica()

        with tab_termo_irregularidade:
            renderizar_termo_irregularidade()


def renderizar_menu_automacoes_operacao() -> None:
    tab_dar_entrada, tab_emissao = st.tabs(
        [
            "Dar entrada em pedidos",
            "Gerar romaneios",
        ]
    )

    with tab_dar_entrada:
        st.subheader("Dar entrada em pedidos")
        renderizar_dar_entrada_pedidos()

    with tab_emissao:
        renderizar_gerar_romaneios()


def renderizar_menu_automacoes_financeiro() -> None:
    tab_analitico, tab_tomador = st.tabs(
        ["Relatório Analítico", "Consultar Tomador"]
    )
    with tab_analitico:
        renderizar_baixar_relatorios_analitico()

    with tab_tomador:
        renderizar_consultar_tomador()


def main() -> None:
    st.title("Bot Evelog")

    tab_sac, tab_operacao, tab_financeiro = st.tabs(
        [
            "Automações SAC",
            "Automações Operação",
            "Automações Financeiro",
        ],
        width="stretch",
    )

    with tab_sac:
        st.subheader("Automações SAC")
        renderizar_menu_automacoes_sac()

    with tab_operacao:
        st.subheader("Automações Operação")
        renderizar_menu_automacoes_operacao()

    with tab_financeiro:
        st.subheader("Automações Financeiro")
        renderizar_menu_automacoes_financeiro()

if __name__ == "__main__":
    main()
