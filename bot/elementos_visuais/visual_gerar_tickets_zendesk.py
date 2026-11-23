import queue
import threading
from pathlib import Path

import streamlit as st

from automacoes.gerar_tickets_zendesk import (
    carregar_planilha_zendesk,
    executar_automacao,
)
from servicos.fraction import CredenciaisFractionInvalidasError
from utils.interface import (
    LARGURA_BOTAO,
    avisar_variaveis_faltantes,
    error,
    success,
    warning,
)
from utils.logs import criar_logger_execucao


SESSION_KEYS = {
    "thread": "visual_zendesk_thread",
    "estado": "visual_zendesk_estado",
    "token_queue": "visual_zendesk_token_queue",
    "df": "visual_zendesk_df",
}


def inicializar_estado() -> None:
    valores_iniciais = {
        SESSION_KEYS["thread"]: None,
        SESSION_KEYS["estado"]: None,
        SESSION_KEYS["token_queue"]: None,
        SESSION_KEYS["df"]: None,
    }

    for chave, valor in valores_iniciais.items():
        if chave not in st.session_state:
            st.session_state[chave] = valor


def worker(
    df,
    estado,
    token_queue,
    log_execucao,
) -> None:
    def registrar_evento_log(mensagem: str) -> None:
        if "Login ou senha inválidos." in mensagem:
            estado["credenciais_recusadas"] = True

    def log(mensagem: str) -> None:
        registrar_evento_log(mensagem)
        log_execucao(mensagem)

    def token():
        estado["fase"] = "AGUARDANDO_MFA"
        return token_queue.get()

    def progresso(
        site,
        atual,
        total,
    ):
        estado["fase"] = site
        estado["atual"] = atual
        estado["total"] = total

    try:
        resultado, caminho = executar_automacao(
            df,
            token,
            log,
            progresso,
        )

        estado["resultado"] = resultado
        estado["caminho"] = str(caminho)

        tickets_criados = (
            resultado["Ticket_Criado"]
            .fillna("")
            .astype(str)
            == "SIM"
        )

        observacao_ok = (
            resultado["Observacao_Fraction"]
            .fillna("")
            .astype(str)
            == "SIM"
        )

        falhas_fraction = (
            tickets_criados & ~observacao_ok
        ).any()

        estado["fase"] = (
            "CONCLUIDO_COM_ALERTA"
            if falhas_fraction
            else "CONCLUIDO"
        )

    except CredenciaisFractionInvalidasError as erro_credenciais:
        estado["erro"] = str(erro_credenciais)
        estado["fase"] = "AVISO"
        estado["credenciais_recusadas"] = True
    except Exception as erro:
        mensagem = (
            f"{type(erro).__name__}: {erro}"
        )
        log(
            "Erro fatal da automação: "
            + mensagem
        )
        estado["erro"] = mensagem
        estado["fase"] = "ERRO"


@st.fragment(run_every=1)
def painel_gerar_tickets_zendesk() -> None:
    estado = st.session_state.get(
        SESSION_KEYS["estado"]
    )

    if not estado:
        return

    fase = estado["fase"]
    credenciais_recusadas = estado.get("credenciais_recusadas", False)

    if fase == "AGUARDANDO_MFA":
        with st.form(
            "visual_zendesk_mfa"
        ):
            token = st.text_input(
                "Token MFA",
                type="password",
                width="stretch",
            )

            enviar = st.form_submit_button(
                "Enviar token",
                width=LARGURA_BOTAO,
            )

        if enviar and token.strip():
            token_queue = st.session_state.get(
                SESSION_KEYS["token_queue"]
            )

            if token_queue is not None:
                token_queue.put(
                    token.strip()
                )
                success("Token enviado.")

    if fase == "AVISO":
        warning(estado["erro"])
    elif credenciais_recusadas:
        warning(
            "O Fraction recusou o login. Confira o usuário e a senha em bot/.env."
        )

    if fase == "ERRO":
        error(estado["erro"])

    if fase == "CONCLUIDO":
        success(
            "Automação concluída. "
            f"Resultado salvo em: {estado['caminho']}"
        )

    if fase == "CONCLUIDO_COM_ALERTA" and not credenciais_recusadas:
        warning(
            "Tickets processados e planilha gerada, "
            "mas a etapa do Fraction ficou pendente. "
            f"Resultado salvo em: {estado['caminho']}"
        )

    caminho_log = estado.get("caminho_log")
    if caminho_log:
        with st.expander(
            "Log detalhado",
            expanded=False,
            key="visual_zendesk_log_detalhado",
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

def renderizar_gerar_tickets_zendesk(
    arquivo,
) -> None:
    inicializar_estado()

    st.subheader("Gerar tickets Zendesk")

    faltantes = avisar_variaveis_faltantes(
        "gerar_tickets_zendesk"
    )

    erro_arquivo = None

    try:
        df = carregar_planilha_zendesk(
            arquivo
        )
        st.session_state[
            SESSION_KEYS["df"]
        ] = df

    except Exception as erro:
        erro_arquivo = str(erro)
        st.session_state[
            SESSION_KEYS["df"]
        ] = None
        error(erro_arquivo)

    thread = st.session_state.get(
        SESSION_KEYS["thread"]
    )

    rodando = (
        thread is not None
        and thread.is_alive()
    )

    if st.button(
        "Iniciar automação",
        type="primary",
        disabled=(
            bool(faltantes)
            or bool(erro_arquivo)
            or st.session_state.get(
                SESSION_KEYS["df"]
            ) is None
            or rodando
        ),
        width=LARGURA_BOTAO,
        key="visual_zendesk_iniciar",
    ):
        estado = {
            "fase": "INICIANDO",
            "atual": 0,
            "total": 0,
            "resultado": None,
            "caminho": None,
            "erro": None,
            "credenciais_recusadas": False,
        }

        token_queue = queue.Queue()
        log_execucao, caminho_log = criar_logger_execucao(
            "gerar_tickets_zendesk",
        )
        estado["caminho_log"] = str(caminho_log)
        log_execucao("Execução iniciada pela interface.")

        thread = threading.Thread(
            target=worker,
            args=(
                st.session_state[
                    SESSION_KEYS["df"]
                ].copy(),
                estado,
                token_queue,
                log_execucao,
            ),
            daemon=True,
        )

        st.session_state[
            SESSION_KEYS["estado"]
        ] = estado
        st.session_state[
            SESSION_KEYS["token_queue"]
        ] = token_queue
        st.session_state[
            SESSION_KEYS["thread"]
        ] = thread

        thread.start()
        st.rerun()

    painel_gerar_tickets_zendesk()
