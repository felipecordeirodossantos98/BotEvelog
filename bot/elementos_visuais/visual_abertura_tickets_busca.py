from __future__ import annotations

import threading
from pathlib import Path

import streamlit as st

from automacoes.abertura_tickets_busca import (
    carregar_planilha_abertura_busca,
    executar_automacao,
)
from utils.interface import (
    LARGURA_BOTAO,
    avisar_variaveis_faltantes,
    error,
    success,
)
from utils.logs import criar_logger_execucao


SESSION_KEYS = {
    "thread": "visual_busca_thread",
    "estado": "visual_busca_estado",
    "df": "visual_busca_df",
}


def _inicializar_estado() -> None:
    for chave, valor in (
        (SESSION_KEYS["thread"], None),
        (SESSION_KEYS["estado"], None),
        (SESSION_KEYS["df"], None),
    ):
        if chave not in st.session_state:
            st.session_state[chave] = valor


def _worker(df, estado: dict, log_execucao, cliente: str) -> None:
    def log(mensagem: str) -> None:
        log_execucao(mensagem)

    def progresso(fase: str, atual: int, total: int) -> None:
        estado["fase_progresso"] = fase
        estado["atual"] = atual
        estado["total"] = total

    try:
        resultado, caminho = executar_automacao(
            df,
            log,
            atualizar_progresso=progresso,
            cliente=cliente,
        )
        estado["resultado"] = resultado
        estado["caminho"] = str(caminho)
        estado["fase"] = "CONCLUIDO"
    except Exception as erro:
        mensagem = f"{type(erro).__name__}: {erro}"
        log(f"Erro fatal da automação: {mensagem}")
        estado["erro"] = mensagem
        estado["fase"] = "ERRO"


@st.fragment(run_every=1)
def _mostrar_painel_execucao() -> None:
    estado = st.session_state.get(SESSION_KEYS["estado"])
    if not estado:
        return

    fase = estado.get("fase", "INICIANDO")

    if fase not in {"CONCLUIDO", "ERRO"}:
        fase_progresso = estado.get("fase_progresso", "Preparando")
        atual = int(estado.get("atual", 0))
        total = int(estado.get("total", 0))
        rotulo = {
            "PRECHECK": "Verificando disponibilidade de criação no Portal",
            "CONSULTA": "Consultando tickets no Painel Chamados",
            "PORTAL": "Preenchendo solicitações no Portal do Franqueado",
            "FRACTION": "Registrando os tickets no Fraction",
            "TICKETS_ABERTOS": "Atualizando tickets abertos no Painel Chamados",
            "Preparando": "Preparando automação",
        }.get(fase_progresso, fase_progresso)
        if total:
            st.progress(
                min(atual / total, 1.0),
                text=f"{rotulo}: {atual}/{total}",
            )
        else:
            st.info(rotulo)

    caminho_log = estado.get("caminho_log")
    if caminho_log:
        with st.expander(
            "Log detalhado",
            expanded=False,
            key="visual_abertura_tickets_busca_log",
            width="stretch",
        ):
            st.caption(f"Arquivo: {caminho_log}")
            try:
                linhas = Path(caminho_log).read_text(
                    encoding="utf-8",
                    errors="replace",
                ).splitlines()
                st.code("\n".join(linhas[-150:]), language=None, wrap_lines=True)
            except OSError as erro_log:
                st.caption(f"Não foi possível ler o log: {erro_log}")

    if fase == "ERRO":
        error(estado.get("erro", "A automação falhou."))
    elif fase == "CONCLUIDO":
        success(f"Automação concluída. Resultado salvo em: {estado['caminho']}")
        resultado = estado.get("resultado")
        if resultado is not None:
            st.dataframe(resultado, hide_index=True, width="stretch")
        caminho = Path(estado["caminho"])
        if caminho.is_file():
            st.download_button(
                "Baixar relatório de resultados",
                data=caminho.read_bytes(),
                file_name=caminho.name,
                mime=(
                    "application/vnd.openxmlformats-officedocument."
                    "spreadsheetml.sheet"
                ),
                width=LARGURA_BOTAO,
                key="visual_abertura_tickets_busca_download",
            )


def renderizar_abertura_tickets_busca(arquivo) -> None:
    _inicializar_estado()
    st.subheader("Abertura de tickets de Busca")
    faltantes = avisar_variaveis_faltantes("abertura_tickets_busca")

    erro_arquivo = None
    try:
        if hasattr(arquivo, "seek"):
            arquivo.seek(0)
        df = carregar_planilha_abertura_busca(arquivo)
        st.session_state[SESSION_KEYS["df"]] = df
    except Exception as erro:
        erro_arquivo = str(erro)
        st.session_state[SESSION_KEYS["df"]] = None
        error(erro_arquivo)

    df = st.session_state.get(SESSION_KEYS["df"])
    cliente = st.selectbox(
        "Cliente",
        options=["Decathlon", "Tramontina"],
        key="visual_abertura_tickets_busca_cliente",
    )

    thread = st.session_state.get(SESSION_KEYS["thread"])
    rodando = thread is not None and thread.is_alive()

    def iniciar(df_execucao) -> None:
        estado = {
            "fase": "INICIANDO",
            "fase_progresso": "Preparando",
            "atual": 0,
            "total": 0,
            "resultado": None,
            "caminho": None,
            "erro": None,
        }
        log_execucao, caminho_log = criar_logger_execucao(
            "abertura_tickets_busca",
            rotulo="abertura_tickets_busca",
        )
        estado["caminho_log"] = str(caminho_log)
        log_execucao("Execução iniciada pela interface.")
        thread = threading.Thread(
            target=_worker,
            args=(df_execucao.copy(), estado, log_execucao, cliente),
            daemon=True,
        )
        st.session_state[SESSION_KEYS["estado"]] = estado
        st.session_state[SESSION_KEYS["thread"]] = thread
        thread.start()
        st.rerun()

    if st.button(
        "Iniciar abertura de tickets",
        type="secondary",
        width=LARGURA_BOTAO,
        disabled=bool(faltantes) or bool(erro_arquivo) or df is None or rodando,
        key="visual_abertura_tickets_busca_iniciar",
    ):
        iniciar(df)

    _mostrar_painel_execucao()
