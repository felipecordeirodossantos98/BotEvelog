import queue
import threading
from datetime import date, timedelta
from pathlib import Path
from threading import Lock

import streamlit as st

from automacoes.baixar_relatorios_analitico import (
    executar_extracao_e_filtragem,
    listar_bases_diarias,
    unificar_bases,
)
from utils.interface import (
    LARGURA_BOTAO,
    LARGURA_COMPONENTE,
    avisar_variaveis_faltantes,
    criar_painel_execucao,
    error,
    info,
    success,
)
from utils.logs import criar_logger_execucao


CHAVE_ACAO = "visual_analitico_acao_em_execucao"
CHAVE_STATUS_EXTRACAO = "visual_analitico_status_extracao"
CHAVE_STATUS_UNIFICACAO = "visual_analitico_status_unificacao"
CHAVE_JOB_EXTRACAO = "visual_analitico_job_extracao"
CHAVE_TOKEN_INICIAL = "visual_analitico_token_inicial_pendente"
CHAVE_TOKEN_WIDGET = "baixar_relatorios_analitico_token_mfa"
CHAVE_TOKEN_WIDGET_EXECUCAO = "baixar_relatorios_analitico_token_mfa_execucao"

ACAO_EXTRACAO = "extracao"
ACAO_UNIFICACAO = "unificacao"


def _snapshot_job_extracao(job: dict) -> dict:
    with job["lock"]:
        return {
            chave: valor
            for chave, valor in job.items()
            if chave not in {"lock", "thread", "token_queue"}
        }


def _iniciar_job_extracao(data_inicial, data_final, token_inicial: str, log, caminho_log: Path) -> dict:
    token_queue = queue.Queue()
    job = {
        "lock": Lock(),
        "token_queue": token_queue,
        "thread": None,
        "status": "executando",
        "fase": "login",
        "motivo_token": "",
        "atual": 0,
        "total": (data_final - data_inicial).days + 1,
        "data": None,
        "caminho_log": str(caminho_log),
        "resultado": None,
        "erro": "",
    }

    def atualizar(**valores) -> None:
        with job["lock"]:
            job.update(valores)

    def solicitar_token(motivo: str) -> str:
        log(motivo)
        atualizar(fase="aguardando_token", motivo_token=motivo)
        token = token_queue.get()
        atualizar(fase="executando", motivo_token="")
        log("Token MFA recebido; retomando o processo.")
        return token

    def atualizar_extracao(atual, total, data) -> None:
        atualizar(fase="extracao", atual=atual, total=total, data=data)

    def atualizar_tratamento(atual, total, mensagem) -> None:
        atualizar(fase="tratamento", atual=atual, total=total, data=mensagem)

    def executar_job() -> None:
        try:
            resultado = executar_extracao_e_filtragem(
                data_inicial=data_inicial,
                data_final=data_final,
                token=token_inicial,
                atualizar_extracao=atualizar_extracao,
                atualizar_tratamento=atualizar_tratamento,
                solicitar_token=solicitar_token,
                log=log,
            )
            atualizar(status="concluido", fase="concluido", resultado=resultado)
        except Exception as erro_execucao:
            mensagem = f"{type(erro_execucao).__name__}: {erro_execucao}"
            log(f"Erro: {mensagem}")
            atualizar(status="erro", fase="erro", erro=mensagem)

    thread = threading.Thread(
        target=executar_job,
        name="extracao-relatorio-analitico",
        daemon=True,
    )
    job["thread"] = thread
    log("Iniciando extração do relatório analítico.")
    log(
        "Período: "
        f"{data_inicial.strftime('%d/%m/%Y')} a {data_final.strftime('%d/%m/%Y')}."
    )
    thread.start()
    return job


def _renderizar_log_arquivo(caminho: str, chave: str) -> None:
    with st.expander(
        "Log detalhado",
        expanded=False,
        key=chave,
        width="stretch",
    ):
        st.caption(f"Arquivo: {caminho}")
        try:
            linhas = Path(caminho).read_text(
                encoding="utf-8",
                errors="replace",
            ).splitlines()
            st.code("\n".join(linhas[-150:]), language=None, wrap_lines=True)
        except OSError as erro_log:
            st.caption(f"Não foi possível ler o log: {erro_log}")


@st.fragment(run_every=1)
def _monitorar_job_extracao(job: dict) -> None:
    estado = _snapshot_job_extracao(job)
    if estado["status"] != "executando":
        st.session_state[CHAVE_ACAO] = None
        if estado["status"] == "concluido":
            resultado = estado["resultado"] or {}
            st.session_state[CHAVE_STATUS_EXTRACAO] = {
                "tipo": "success",
                "mensagem": (
                    "Extração e filtragem concluídas. "
                    f"{len(resultado.get('arquivos_filtrados', []))} "
                    "base(s) diária(s) preparada(s)."
                ),
            }
        else:
            st.session_state[CHAVE_STATUS_EXTRACAO] = {
                "tipo": "error",
                "mensagem": f"A extração do relatório analítico foi interrompida: {estado['erro']}",
            }
        st.rerun(scope="app")

    if estado["fase"] == "aguardando_token":
        st.warning(estado["motivo_token"] or "O token MFA é necessário para continuar.")
        with st.form("baixar_relatorios_analitico_form_token_mfa"):
            token = st.text_input(
                "Token MFA",
                type="password",
                max_chars=6,
                placeholder="Digite o código MFA",
                key=CHAVE_TOKEN_WIDGET_EXECUCAO,
                width=LARGURA_COMPONENTE,
            )
            enviar_token = st.form_submit_button("Enviar token", width=LARGURA_BOTAO)
        if enviar_token:
            if token.strip():
                job["token_queue"].put(token.strip())
            else:
                st.warning("Informe o token MFA para retomar a execução.")
    elif CHAVE_TOKEN_WIDGET_EXECUCAO in st.session_state:
        st.session_state.pop(CHAVE_TOKEN_WIDGET_EXECUCAO, None)

    if estado["fase"] in {"extracao", "tratamento"} and estado["total"]:
        atual = min(estado["atual"], estado["total"])
        descricao = estado["data"]
        st.progress(
            atual / estado["total"],
            text=f"{descricao or 'Processando'} ({atual}/{estado['total']})",
        )
    _renderizar_log_arquivo(
        estado["caminho_log"],
        "baixar_relatorios_analitico_log_execucao",
    )


def _normalizar_periodo(
    valor,
):
    if isinstance(valor, tuple):
        if not valor:
            return None, None

        if len(valor) == 1:
            return valor[0], valor[0]

        return valor[0], valor[1]

    return valor, valor


def _inicializar_estado() -> None:
    if CHAVE_ACAO not in st.session_state:
        st.session_state[
            CHAVE_ACAO
        ] = None

    if CHAVE_STATUS_EXTRACAO not in st.session_state:
        st.session_state[
            CHAVE_STATUS_EXTRACAO
        ] = None

    if CHAVE_STATUS_UNIFICACAO not in st.session_state:
        st.session_state[
            CHAVE_STATUS_UNIFICACAO
        ] = None


def _renderizar_status(
    chave: str,
) -> None:
    status = st.session_state.get(
        chave
    )

    if not status:
        return

    tipo = status.get(
        "tipo"
    )
    mensagem = status.get(
        "mensagem",
        "",
    )

    if tipo == "success":
        success(
            mensagem
        )

    elif tipo == "error":
        error(
            mensagem
        )


def _agendar_acao(
    acao: str,
    chave_status: str,
) -> None:
    if acao == ACAO_EXTRACAO:
        st.session_state.pop(CHAVE_JOB_EXTRACAO, None)
    st.session_state[
        chave_status
    ] = None

    st.session_state[
        CHAVE_ACAO
    ] = acao

    st.rerun()


def renderizar_baixar_relatorios_analitico() -> None:
    _inicializar_estado()
    token_inicial_pendente = st.session_state.pop(CHAVE_TOKEN_INICIAL, None)
    if token_inicial_pendente is not None:
        st.session_state.pop(CHAVE_TOKEN_WIDGET, None)

    job_existente = st.session_state.get(CHAVE_JOB_EXTRACAO)
    if (
        st.session_state.get(CHAVE_ACAO) == ACAO_EXTRACAO
        and job_existente
        and job_existente.get("status") != "executando"
    ):
        st.session_state[CHAVE_ACAO] = None
        if job_existente["status"] == "concluido":
            resultado = job_existente.get("resultado") or {}
            st.session_state[CHAVE_STATUS_EXTRACAO] = {
                "tipo": "success",
                "mensagem": (
                    "Extração e filtragem concluídas. "
                    f"{len(resultado.get('arquivos_filtrados', []))} "
                    "base(s) diária(s) preparada(s)."
                ),
            }
        else:
            st.session_state[CHAVE_STATUS_EXTRACAO] = {
                "tipo": "error",
                "mensagem": (
                    "A extração do relatório analítico foi interrompida: "
                    f"{job_existente.get('erro', 'erro não informado')}"
                ),
            }

    acao_em_execucao = (
        st.session_state[
            CHAVE_ACAO
        ]
    )

    executando = (
        acao_em_execucao
        is not None
    )

    st.subheader(
        "Baixar relatório analítico"
    )

    faltantes = avisar_variaveis_faltantes(
        "baixar_relatorios_analitico"
    )

    hoje = date.today()
    max_data_extracao = (
        hoje - timedelta(days=1)
    )

    data_extracao = st.date_input(
        "Período de extração",
        value=(
            max_data_extracao,
            max_data_extracao,
        ),
        min_value=date(2000, 1, 1),
        max_value=max_data_extracao,
        key=(
            "baixar_relatorios_analitico_"
            "periodo_extracao"
        ),
        format="DD/MM/YYYY",
        width=LARGURA_COMPONENTE,
    )

    (
        data_extracao_inicial,
        data_extracao_final,
    ) = _normalizar_periodo(
        data_extracao
    )

    quantidade_dias = (
        data_extracao_final
        - data_extracao_inicial
    ).days + 1

    st.caption(
        "Período selecionado: "
        f"{quantidade_dias} dia(s). "
        "A data máxima permitida é "
        f"{max_data_extracao.strftime('%d/%m/%Y')}."
    )

    token = st.text_input(
        "Token MFA",
        type="password",
        max_chars=6,
        placeholder="Digite o código MFA",
        key=CHAVE_TOKEN_WIDGET,
        width=LARGURA_COMPONENTE,
    )

    iniciar_extracao = st.button(
        "Extrair e filtrar bases",
        type="primary",
        key=(
            "baixar_relatorios_analitico_"
            "extrair"
        ),
        width=LARGURA_BOTAO,
        disabled=(
            bool(faltantes)
            or executando
        ),
    )

    if iniciar_extracao:
        st.session_state[CHAVE_TOKEN_INICIAL] = token.strip()
        _agendar_acao(
            ACAO_EXTRACAO,
            CHAVE_STATUS_EXTRACAO,
        )

    area_extracao = st.container()

    if acao_em_execucao != ACAO_EXTRACAO:
        with area_extracao:
            _renderizar_status(
                CHAVE_STATUS_EXTRACAO
            )
            job_extracao = st.session_state.get(CHAVE_JOB_EXTRACAO)
            if job_extracao and job_extracao.get("status") != "executando":
                _renderizar_log_arquivo(
                    job_extracao["caminho_log"],
                    "baixar_relatorios_analitico_log_final",
                )


    st.divider(
        width="stretch"
    )

    bases_disponiveis = (
        listar_bases_diarias()
    )

    data_unificacao_inicial = None
    data_unificacao_final = None
    bases_selecionadas = []

    area_unificacao = st.container()

    if not bases_disponiveis:
        info(
            "Ainda não existem bases diárias para unificação."
        )

    else:
        min_emissao = (
            bases_disponiveis[0][0]
        )
        max_emissao = (
            bases_disponiveis[-1][0]
        )

        hash_base = (
            len(bases_disponiveis),
            min_emissao,
            max_emissao,
        )

        chave_hash = (
            "baixar_relatorios_analitico_"
            "hash_base_unificacao"
        )

        chave_filtro = (
            "baixar_relatorios_analitico_"
            "filtro_global_unificacao"
        )

        if chave_hash not in st.session_state:
            st.session_state[
                chave_hash
            ] = None

        if (
            st.session_state[chave_hash]
            != hash_base
        ):
            st.session_state[
                chave_filtro
            ] = (
                min_emissao,
                max_emissao,
            )

            st.session_state[
                chave_hash
            ] = hash_base

        data_unificacao = st.date_input(
            "Período das bases para unificar",
            min_value=min_emissao,
            max_value=max_emissao,
            key=chave_filtro,
            format="DD/MM/YYYY",
            width=LARGURA_COMPONENTE,
        )

        (
            data_unificacao_inicial,
            data_unificacao_final,
        ) = _normalizar_periodo(
            data_unificacao
        )

        bases_selecionadas = [
            (
                data_base,
                arquivo,
            )
            for data_base, arquivo
            in bases_disponiveis
            if (
                data_unificacao_inicial
                <= data_base
                <= data_unificacao_final
            )
        ]

        st.caption(
            "Bases disponíveis: "
            f"{min_emissao.strftime('%d/%m/%Y')} "
            "a "
            f"{max_emissao.strftime('%d/%m/%Y')}."
        )

        with st.expander(
            (
                "Bases encontradas no período: "
                f"{len(bases_selecionadas)}"
            ),
            expanded=False,
            width="stretch",
        ):
            if not bases_selecionadas:
                st.caption(
                    "Nenhuma base encontrada no período selecionado."
                )
            else:
                for data_base, arquivo in bases_selecionadas:
                    st.markdown(
                        f"**{data_base.strftime('%d/%m/%Y')}** "
                        f"— `{arquivo.name}`"
                    )

        iniciar_unificacao = st.button(
            "Unificar bases diárias",
            type="primary",
            key=(
                "baixar_relatorios_analitico_"
                "unificar"
            ),
            width=LARGURA_BOTAO,
            disabled=executando,
        )

        if iniciar_unificacao:
            arquivos = [
                arquivo
                for _, arquivo
                in bases_selecionadas
            ]

            if not arquivos:
                error(
                    "Nenhuma base diária encontrada "
                    "dentro do período selecionado."
                )
            else:
                _agendar_acao(
                    ACAO_UNIFICACAO,
                    CHAVE_STATUS_UNIFICACAO,
                )

    if acao_em_execucao != ACAO_UNIFICACAO:
        with area_unificacao:
            _renderizar_status(
                CHAVE_STATUS_UNIFICACAO
            )


    # Os dois botões já foram desenhados desabilitados
    # antes de iniciar qualquer operação pesada.

    if acao_em_execucao == ACAO_EXTRACAO:
        job_extracao = st.session_state.get(CHAVE_JOB_EXTRACAO)
        if not job_extracao:
            log, caminho_log = criar_logger_execucao(
                "baixar_relatorios_analitico",
                rotulo="extracao",
            )
            job_extracao = _iniciar_job_extracao(
                data_extracao_inicial,
                data_extracao_final,
                token_inicial_pendente or "",
                log,
                caminho_log,
            )
            st.session_state[CHAVE_JOB_EXTRACAO] = job_extracao
        with area_extracao:
            _monitorar_job_extracao(job_extracao)

    if acao_em_execucao == ACAO_UNIFICACAO:
        arquivos = [
            arquivo
            for _, arquivo
            in bases_selecionadas
        ]

        with area_unificacao:
            _, log_visual = criar_painel_execucao(
                "logs_baixar_relatorios_analitico"
            )
            log, _ = criar_logger_execucao(
                "baixar_relatorios_analitico",
                log_visual,
                rotulo="unificacao",
            )

            try:
                log(
                    f"{len(arquivos)} base(s) selecionada(s) "
                    "para unificação."
                )

                with st.spinner(
                    "Unificando bases diárias..."
                ):
                    resultado = unificar_bases(
                        arquivos=arquivos,
                        data_inicial=(
                            data_unificacao_inicial
                        ),
                        data_final=(
                            data_unificacao_final
                        ),
                        log=log,
                    )

                log(
                    "Arquivo final salvo em: "
                    f"{resultado['arquivo_final']}"
                )

                st.session_state[
                    CHAVE_STATUS_UNIFICACAO
                ] = {
                    "tipo": "success",
                    "mensagem": (
                        "Unificação concluída com sucesso. "
                        "Arquivo salvo em: "
                        f"{resultado['arquivo_final']}"
                    ),
                }

            except Exception as erro_execucao:
                log(
                    "Erro: "
                    f"{type(erro_execucao).__name__}: "
                    f"{erro_execucao}"
                )

                st.session_state[
                    CHAVE_STATUS_UNIFICACAO
                ] = {
                    "tipo": "error",
                    "mensagem": (
                        "A unificação foi interrompida: "
                        f"{erro_execucao}"
                    ),
                }

            finally:
                st.session_state[
                    CHAVE_ACAO
                ] = None

                st.rerun()
