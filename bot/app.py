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
    renderizar_execucao_automatica,
)
from elementos_visuais.visual_gerar_romaneios import (
    renderizar_gerar_romaneios,
)

from utils.arquivos import identificar_fluxo_automacao_sac, ler_cabecalho_excel
from utils.interface import (
    LARGURA_UPLOAD,
    error,
    warning,
)

import streamlit.components.v1 as components

components.html(
    """
    <script>
        window.parent.addEventListener("beforeunload", function (event) {
            event.preventDefault();
            event.returnValue = "";
        });
    </script>
    """,
    height=0,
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
    "abertura_tickets_busca": renderizar_abertura_tickets_busca,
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
    # - planilha XLSX/XLS -> fluxo SAC existente;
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
        colunas_linha_2 = ler_cabecalho_excel(
            arquivo,
            linha_cabecalho=1,
        )
    except Exception as erro_identificacao:
        error(
            "Não foi possível ler o cabeçalho da planilha: "
            f"{erro_identificacao}"
        )
        return

    if colunas_linha_2 and colunas_linha_2[0] == "CODIGO":
        fluxos_compativeis = {
            "Gerar tickets Zendesk": "gerar_tickets_zendesk",
            "Abertura de tickets de Busca": "abertura_tickets_busca",
        }
        colunas = set(colunas_linha_2)
        assinaturas_fluxo = {
            "gerar_tickets_zendesk": {"CODIGO", "PEDIDO", "STATUS", "DESCRICAO"},
            "abertura_tickets_busca": {
                "CODIGO", "UF", "DESTINO", "VOLUME", "STATUS", "DT EVENTO"
            },
        }
        fluxos_identificados = {
            fluxo
            for fluxo, obrigatorias in assinaturas_fluxo.items()
            if obrigatorias.issubset(colunas)
        }
        selecao = st.radio(
            "Selecione o fluxo desta planilha",
            options=list(fluxos_compativeis),
            horizontal=True,
            key="fluxo_sac_codigo_linha_2",
        )

        fluxo_selecionado = fluxos_compativeis[selecao]
        if fluxos_identificados and fluxo_selecionado not in fluxos_identificados:
            nomes_identificados = [
                nome
                for nome, fluxo in fluxos_compativeis.items()
                if fluxo in fluxos_identificados
            ]
            warning(
                "As colunas desta planilha correspondem a: "
                + " / ".join(nomes_identificados)
                + ". Altere o fluxo selecionado antes de continuar."
            )
            return

        if not fluxos_identificados:
            warning(
                "Não consegui confirmar o tipo da planilha pelas colunas. "
                "Confira se ela contém os campos obrigatórios do fluxo escolhido."
            )
            return

        st.info(f"Verificação da planilha: estrutura compatível com **{selecao}**.")
        identidade_arquivo = f"{arquivo.name}_{arquivo.size}_{fluxo_selecionado}"
        confirmado = st.checkbox(
            f"Confirmo que esta planilha deve seguir pelo fluxo **{selecao}**.",
            key=f"confirmar_fluxo_sac_{identidade_arquivo}",
        )
        if not confirmado:
            return

        RENDERIZADORES[fluxos_compativeis[selecao]](arquivo)
        return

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
    tab_importar, tab_mega_cartela, tab_execucao_automatica = st.tabs(
        [
            "Importar planilha",
            "Mega Cartela LSM",
            "Execução automática",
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

    with tab_execucao_automatica:
        renderizar_execucao_automatica()


def renderizar_menu_automacoes_operacao() -> None:
    tab_dar_entrada, tab_emissao = st.tabs(
        [
            "Dar entrada em pedidos",
            "Gerar romaneios",
        ]
    )

    with tab_dar_entrada:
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
