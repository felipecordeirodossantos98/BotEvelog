from __future__ import annotations

import csv
from html import escape
import json
import re
import threading
import time
from datetime import datetime, timedelta
from io import BytesIO
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

from automacoes.execucao_automatica_decathlon import executar_ciclo_decathlon
from utils.config import (
    ARQUIVO_REGISTRO_CRIACOES_SEM_ID_TICKETS_BUSCA,
    ARQUIVO_REGISTRO_CTES_SEM_UNIDADE_BUSCA,
    ARQUIVO_REGISTRO_OBSERVACOES_TICKETS_BUSCA,
    ARQUIVO_REGISTRO_PESQUISAS_TICKETS_BUSCA,
    ARQUIVO_REGISTRO_TICKETS_BUSCA,
    ARQUIVO_REGISTRO_CRIACOES_SEM_ID_TICKETS_ATRASO,
    ARQUIVO_REGISTRO_CTES_SEM_UNIDADE_ATRASO,
    ARQUIVO_REGISTRO_OBSERVACOES_TICKETS_ATRASO,
    ARQUIVO_REGISTRO_PESQUISAS_TICKETS_ATRASO,
    ARQUIVO_REGISTRO_TICKETS_ATRASO,
    ARQUIVO_AGENDAMENTO_DECATHLON,
    BASE_DECATHLON,
    PLANILHA_TICKETS_ABERTOS_DECATHLON,
    PLANILHA_TICKETS_ABERTOS_GERAL,
    JADLOG_PULSE_PASSWORD,
    JADLOG_PULSE_USER,
)
from utils.interface import LARGURA_BOTAO
from utils.logs import criar_logger_execucao


_FUSO_HORARIO = ZoneInfo("America/Sao_Paulo")
_INTERVALO_CICLO = timedelta(hours=1)
_RESPEITAR_JANELA_PROGRAMADA = True
_LOCK_AGENDADOR = threading.RLock()
_AGENDADOR: dict = {
    "ativo": False,
    "ultimo_inicio": None,
    "estado_ciclo": None,
    "thread_ciclo": None,
    "thread_agendador": None,
}


def _ler_estado_agendador() -> None:
    try:
        dados = json.loads(ARQUIVO_AGENDAMENTO_DECATHLON.read_text(encoding="utf-8"))
        _AGENDADOR["ativo"] = bool(dados.get("ativo", False))
        _AGENDADOR["ultimo_inicio"] = dados.get("ultimo_inicio")
    except (OSError, ValueError, TypeError):
        pass


def _salvar_estado_agendador() -> None:
    ARQUIVO_AGENDAMENTO_DECATHLON.parent.mkdir(parents=True, exist_ok=True)
    temporario = ARQUIVO_AGENDAMENTO_DECATHLON.with_suffix(".tmp")
    temporario.write_text(
        json.dumps(
            {
                "ativo": _AGENDADOR["ativo"],
                "ultimo_inicio": _AGENDADOR["ultimo_inicio"],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    temporario.replace(ARQUIVO_AGENDAMENTO_DECATHLON)


def _dentro_do_horario_agendado(agora: datetime) -> bool:
    # Sábado e domingo: 24 horas. Dias úteis: 18:00 até antes de 07:00.
    return agora.weekday() >= 5 or agora.hour >= 18 or agora.hour < 7


def _novo_estado_ciclo() -> dict:
    return {
        "fase": "Aguardando início",
        "aguardando_token": False,
        "token_evento": threading.Event(),
        "cancelar_evento": threading.Event(),
        "logs": [],
        "erro": None,
        "caminho_resultado": None,
        "total_resultados": 0,
        "atual": 0,
        "total": 0,
        "inicio": None,
        "origem": None,
        "caminho_log": None,
    }


def _iniciar_execucao_ciclo_decathlon(
    origem: str,
    ctes_forcados: list[str] | None = None,
) -> bool:
    with _LOCK_AGENDADOR:
        thread_atual = _AGENDADOR.get("thread_ciclo")
        if thread_atual is not None and thread_atual.is_alive():
            return False

        estado = _novo_estado_ciclo()
        estado["fase"] = "Iniciando"
        estado["inicio"] = datetime.now(_FUSO_HORARIO).isoformat(timespec="seconds")
        estado["origem"] = origem
        estado["ctes_forcados"] = list(ctes_forcados or [])
        _AGENDADOR["estado_ciclo"] = estado
        _AGENDADOR["ultimo_inicio"] = estado["inicio"]
        _salvar_estado_agendador()

        thread = threading.Thread(
            target=_executar_ciclo_com_log,
            args=(estado,),
            daemon=True,
            name="ciclo-automatico-decathlon",
        )
        estado["thread"] = thread
        _AGENDADOR["thread_ciclo"] = thread
        thread.start()
        return True


def _executar_ciclo_com_log(estado: dict) -> None:
    def log_visual(mensagem: str) -> None:
        estado["logs"].append(str(mensagem))

    log, caminho = criar_logger_execucao(
        "execucao_automatica",
        log_visual,
        rotulo="decathlon",
    )
    estado["caminho_log"] = str(caminho)
    log(f"Ciclo iniciado: {estado['origem']}.")
    _iniciar_ciclo_decathlon(estado, log_externo=log)


def _contar_registros(caminho) -> int:
    """Conta linhas de dados em um arquivo TSV, ignorando cabeçalho e vazios."""
    try:
        with caminho.open("r", encoding="utf-8-sig", newline="") as arquivo:
            linhas = sum(
                1
                for linha in csv.reader(arquivo, delimiter="\t")
                if linha and any(campo.strip() for campo in linha)
            )
            return max(0, linhas - 1)
    except OSError:
        return 0


@st.cache_data(show_spinner=False)
def _ler_tickets_abertos(caminho: str, mtime_ns: int) -> pd.DataFrame:
    del mtime_ns  # Invalida o cache sempre que a planilha for atualizada.
    return pd.read_excel(caminho, sheet_name="Tickets abertos", dtype=str).fillna("")


@st.cache_data(show_spinner=False)
def _exportar_tickets_abertos(
    caminho: str,
    mtime_ns: int,
    status_filtro: str | None,
) -> bytes:
    tabela = _ler_tickets_abertos(caminho, mtime_ns)
    if status_filtro is not None:
        status_tabela = tabela["Status"].astype(str).str.strip()
        mascara = (
            status_tabela.eq("")
            if status_filtro == "Sem status"
            else status_tabela.eq(status_filtro)
        )
        tabela = tabela.loc[mascara]
    arquivo = BytesIO()
    tabela.to_excel(arquivo, index=False, engine="openpyxl")
    return arquivo.getvalue()


def _normalizar_cte(valor: object) -> str:
    texto = str(valor or "").strip()
    if texto.endswith(".0"):
        texto = texto[:-2]
    return "".join(caractere for caractere in texto if caractere.isdigit())


@st.cache_data(show_spinner=False)
def _exportar_registro_tickets(
    caminho_base: str,
    mtime_base_ns: int,
    caminho_estado: str,
    mtime_estado_ns: int,
    base_geral: bool,
) -> bytes:
    del mtime_base_ns, mtime_estado_ns  # invalidam o cache após atualizações.
    try:
        estado = pd.read_csv(caminho_estado, sep="\t", dtype=str).fillna("")
    except (OSError, pd.errors.EmptyDataError):
        estado = pd.DataFrame(columns=["CTE"])

    if "CTE" not in estado.columns:
        cte_estado = pd.Series(dtype=str)
    else:
        cte_estado = estado["CTE"].map(_normalizar_cte)
    ctes = list(dict.fromkeys(cte for cte in cte_estado if cte))

    if caminho_base:
        base = pd.read_excel(
            caminho_base,
            sheet_name="Tickets abertos" if base_geral else 0,
            dtype=str,
        ).fillna("")
    else:
        base = pd.DataFrame()

    coluna_cte = "Número da Remessa" if base_geral else "Código CTE"
    if coluna_cte not in base.columns:
        base[coluna_cte] = ""

    # Series vazias podem manter dtype float64 após map(); normalize os dois
    # lados explicitamente para que o merge também funcione sem CTEs registrados.
    base["__cte_normalizado__"] = (
        base[coluna_cte].map(_normalizar_cte).astype("string")
    )
    chaves = pd.DataFrame(
        {"__cte_normalizado__": pd.Series(ctes, dtype="string")}
    )
    resultado = chaves.merge(base, on="__cte_normalizado__", how="left")
    if coluna_cte in resultado:
        resultado[coluna_cte] = resultado[coluna_cte].where(
            resultado[coluna_cte].astype(str).str.strip().ne(""),
            resultado["__cte_normalizado__"],
        )
    resultado = resultado.reindex(columns=base.columns.drop("__cte_normalizado__"))

    arquivo = BytesIO()
    resultado.to_excel(arquivo, index=False, engine="openpyxl")
    return arquivo.getvalue()


@st.fragment(run_every=5)
def _mostrar_card_tickets_abertos() -> None:
    caminho = PLANILHA_TICKETS_ABERTOS_GERAL
    with st.container(border=True, key="tickets_abertos_geral_card"):
        st.markdown(
            """
            <style>
            .st-key-tickets_abertos_geral_card .ticket-metric-label,
            .st-key-tickets_estado_card .ticket-metric-label {
                margin: 0 0 0.25rem 0;
                color: rgba(250, 250, 250, 0.6);
                font-size: 0.875rem;
                font-weight: 400;
                line-height: 1.25rem;
            }
            .st-key-tickets_abertos_geral_card [data-testid="stDownloadButton"] button {
                background: transparent;
                border: 0;
                padding: 0;
                min-height: 0;
                justify-content: flex-start;
                color: var(--text-color);
                font-family: inherit;
                font-size: 2.5rem;
                font-weight: 400;
                line-height: 1.25;
            }
            .st-key-tickets_abertos_geral_card [data-testid="stDownloadButton"] button p {
                margin: 0;
                color: inherit;
                font-size: 2.5rem !important;
                font-weight: 400;
                line-height: 1.25;
            }
            .st-key-tickets_abertos_geral_card [data-testid="stDownloadButton"] button:hover {
                background: transparent;
                text-decoration: underline;
            }
            </style>
            """,
            unsafe_allow_html=True,
        )
        st.markdown("### Tickets abertos — visão geral")
        if not caminho.is_file():
            st.caption(
                "A planilha geral de tickets não está disponível. "
                "Os indicadores voltarão após uma coleta completa bem-sucedida."
            )
            return

        try:
            tabela = _ler_tickets_abertos(str(caminho), caminho.stat().st_mtime_ns)
        except Exception as erro:
            st.warning(f"Não foi possível carregar a planilha geral de tickets: {erro}")
            return

        status = (
            tabela["Status"].astype(str).str.strip().replace("", "Sem status")
            .value_counts()
            .sort_index()
        ) if "Status" in tabela else pd.Series(dtype="int64")
        mtime_ns = caminho.stat().st_mtime_ns
        metricas = [("Total aberto", len(tabela), None)] + [
            (str(nome), int(quantidade), str(nome))
            for nome, quantidade in status.items()
        ]
        colunas = st.columns(len(metricas))
        for indice, (rotulo, quantidade, filtro_status) in enumerate(metricas):
            with colunas[indice]:
                st.markdown(
                    f'<div class="ticket-metric-label">{escape(rotulo)}</div>',
                    unsafe_allow_html=True,
                )
                nome_arquivo = (
                    "tickets_abertos_geral.xlsx"
                    if filtro_status is None
                    else f"tickets_abertos_{filtro_status.casefold().replace(' ', '_')}.xlsx"
                )
                st.download_button(
                    label=f"{quantidade:,}",
                    data=_exportar_tickets_abertos(
                        str(caminho), mtime_ns, filtro_status
                    ),
                    file_name=nome_arquivo,
                    mime=(
                        "application/vnd.openxmlformats-officedocument."
                        "spreadsheetml.sheet"
                    ),
                    key=f"baixar_tickets_geral_{indice}",
                    type="tertiary",
                    width="content",
                    help=f"Baixar planilha: {rotulo}",
                )
        atualizado = datetime.fromtimestamp(caminho.stat().st_mtime).strftime(
            "%d/%m/%Y %H:%M:%S"
        )
        st.caption(f"Última coleta concluída: {atualizado} · {caminho}")


def _iniciar_ciclo_decathlon(estado: dict, log_externo=None) -> None:
    def log(mensagem: str) -> None:
        if log_externo:
            log_externo(str(mensagem))
        else:
            estado["logs"].append(str(mensagem))

    def solicitar_token() -> str:
        estado["aguardando_token"] = True
        estado["fase"] = "Aguardando token do Jadlog Pulse"
        while not estado["token_evento"].wait(0.5):
            if estado["cancelar_evento"].is_set():
                raise RuntimeError("Execução encerrada antes do envio do token.")
        token = estado.pop("token", "")
        estado["token_evento"].clear()
        estado["aguardando_token"] = False
        return token

    def atualizar_progresso(fase: str, atual: int, total: int) -> None:
        estado["fase"] = fase.replace("_", " ").title()
        estado["atual"] = atual
        estado["total"] = total

    try:
        resultado, caminho = executar_ciclo_decathlon(
            log=log,
            solicitar_token=solicitar_token,
            atualizar_progresso=atualizar_progresso,
            ctes_forcados=estado.get("ctes_forcados") or None,
        )
        estado["caminho_resultado"] = str(caminho)
        estado["total_resultados"] = len(resultado)
        estado["fase"] = "Concluído"
    except Exception as erro:
        estado["fase_erro"] = estado.get("fase")
        estado["erro"] = f"{type(erro).__name__}: {erro}"
        estado["fase"] = "Erro"
        log(f"Falha no ciclo Decathlon: {estado['erro']}")


def _loop_agendador_decathlon() -> None:
    while True:
        time.sleep(5)
        agora = datetime.now(_FUSO_HORARIO)
        with _LOCK_AGENDADOR:
            if not _AGENDADOR["ativo"] or (
                _RESPEITAR_JANELA_PROGRAMADA
                and not _dentro_do_horario_agendado(agora)
            ):
                continue
            inicio_anterior = _AGENDADOR.get("ultimo_inicio")
            if inicio_anterior:
                try:
                    decorrido = agora - datetime.fromisoformat(inicio_anterior)
                except ValueError:
                    decorrido = _INTERVALO_CICLO
                if decorrido < _INTERVALO_CICLO:
                    continue
            if not JADLOG_PULSE_USER or not JADLOG_PULSE_PASSWORD:
                continue
        _iniciar_execucao_ciclo_decathlon("agendamento automático")


def iniciar_agendador_decathlon() -> dict:
    """Inicia o agendador uma vez por processo e devolve seu estado compartilhado."""
    with _LOCK_AGENDADOR:
        if _AGENDADOR.get("thread_agendador") is None:
            _ler_estado_agendador()
            thread = threading.Thread(
                target=_loop_agendador_decathlon,
                daemon=True,
                name="agendador-decathlon",
            )
            _AGENDADOR["thread_agendador"] = thread
            thread.start()
        return _AGENDADOR


def _definir_agendamento_ativo(ativo: bool) -> None:
    with _LOCK_AGENDADOR:
        _AGENDADOR["ativo"] = ativo
        _salvar_estado_agendador()


@st.fragment(run_every=1)
def _renderizar_ciclo_decathlon() -> None:
    # Leia o estado compartilhado diretamente: o agendador substitui o objeto
    # em uma thread de fundo e não causa um rerun completo da sessão Streamlit.
    with _LOCK_AGENDADOR:
        estado = _AGENDADOR.get("estado_ciclo")
    if not estado:
        return

    thread_ciclo = estado.get("thread")
    ciclo_rodando = thread_ciclo is not None and thread_ciclo.is_alive()
    if ciclo_rodando:
        st.status(
            f"Atualizando: {estado['fase']}…",
            state="running",
            expanded=True,
        )
    st.caption(f"Etapa atual: {estado['fase']}")
    if estado.get("total"):
        st.progress(
            min(estado.get("atual", 0) / estado["total"], 1.0),
            text=f"{estado.get('atual', 0):,} de {estado['total']:,}",
        )
    if estado.get("aguardando_token"):
        with st.form("decathlon_pulse_token_form", clear_on_submit=True):
            token = st.text_input(
                "Token de autenticação do Jadlog Pulse",
                type="password",
                autocomplete="one-time-code",
            )
            enviar = st.form_submit_button("Enviar token")
        if enviar and token.strip():
            estado["token"] = token.strip()
            estado["token_evento"].set()
            st.rerun()

    if estado.get("erro"):
        if estado.get("fase_erro") == "Pulse":
            st.error(
                "Não foi possível acessar ou baixar o relatório do Jadlog Pulse. "
                f"O ciclo foi interrompido: {estado['erro']}"
            )
        else:
            st.error(estado["erro"])
    if estado.get("caminho_resultado"):
        st.success(
            f"Ciclo concluído. {estado['total_resultados']} linha(s) no relatório: "
            f"{estado['caminho_resultado']}"
        )

    with st.expander(
        "Log detalhado da execução automática",
        expanded=ciclo_rodando,
    ):
        st.code("\n".join(estado["logs"][-150:]), language=None, wrap_lines=True)


def renderizar_execucao_automatica() -> None:
    st.subheader("Execução automática")
    estado_agendador = iniciar_agendador_decathlon()

    with _LOCK_AGENDADOR:
        estado_ciclo = estado_agendador.get("estado_ciclo")
    thread_ciclo = estado_ciclo.get("thread") if estado_ciclo else None
    ciclo_rodando = thread_ciclo is not None and thread_ciclo.is_alive()
    agendamento_ativo = bool(estado_agendador["ativo"])
    if not agendamento_ativo and (not JADLOG_PULSE_USER or not JADLOG_PULSE_PASSWORD):
        st.warning(
            "O ciclo não pode iniciar sem JADLOG_PULSE_USER e "
            "JADLOG_PULSE_PASSWORD configurados."
        )
    col_ciclo, col_agendamento, _ = st.columns([1, 1, 4])
    with col_ciclo:
        if st.button(
            "Iniciar ciclo",
            type="primary",
            width="stretch",
            disabled=(
                ciclo_rodando
                or not JADLOG_PULSE_USER
                or not JADLOG_PULSE_PASSWORD
            ),
            key="iniciar_ciclo_decathlon",
            help="Executa uma única vez todas as etapas do ciclo da Decathlon.",
        ):
            _iniciar_execucao_ciclo_decathlon("iniciado manualmente")
            st.rerun()
    with col_agendamento:
        if agendamento_ativo:
            if st.button(
                "Desligar execução contínua",
                type="secondary",
                width="stretch",
                key="desligar_execucao_automatica_decathlon",
                help="Impede o início de novos ciclos automáticos.",
            ):
                _definir_agendamento_ativo(False)
                st.rerun()
        elif st.button(
            "Iniciar execução contínua",
            type="secondary",
            width="stretch",
            disabled=(
                ciclo_rodando
                or not JADLOG_PULSE_USER
                or not JADLOG_PULSE_PASSWORD
            ),
            key="iniciar_execucao_automatica_decathlon",
        ):
            _definir_agendamento_ativo(True)
            st.rerun()

    _renderizar_ciclo_decathlon()

    _mostrar_card_tickets_abertos()

    with st.container(border=True):
        st.markdown("### Decathlon")
        st.caption(f"Pasta da base: `{BASE_DECATHLON}`")

        planilhas = sorted(
            arquivo.name
            for arquivo in BASE_DECATHLON.glob("*")
            if arquivo.is_file() and arquivo.suffix.lower() in {".xlsx", ".xls"}
        )
        if planilhas:
            st.write("Planilhas disponíveis:")
            for nome in planilhas:
                st.write(f"- {nome}")
        else:
            st.info("Nenhuma planilha da base foi colocada nesta pasta ainda.")

        with st.container(key="tickets_estado_card"):
            st.markdown(
                """
                <style>
                .st-key-tickets_estado_card .ticket-metric-label {
                    margin: 0 0 0.25rem 0;
                    color: rgba(250, 250, 250, 0.6);
                    font-size: 0.875rem;
                    font-weight: 400;
                    line-height: 1.25rem;
                }
                .st-key-tickets_estado_card [data-testid="stDownloadButton"] button {
                    background: transparent;
                    border: 0;
                    padding: 0;
                    min-height: 0;
                    justify-content: flex-start;
                    color: var(--text-color);
                    font-family: inherit;
                    font-size: 2.5rem;
                    font-weight: 400;
                    line-height: 1.25;
                }
                .st-key-tickets_estado_card [data-testid="stDownloadButton"] button p {
                    margin: 0;
                    color: inherit;
                    font-size: 2.5rem !important;
                    font-weight: 400;
                    line-height: 1.25;
                }
                .st-key-tickets_estado_card [data-testid="stDownloadButton"] button:hover {
                    background: transparent;
                    text-decoration: underline;
                }
                </style>
                """,
                unsafe_allow_html=True,
            )
            st.markdown("#### Tickets de Busca")
            contagens = (
                (
                    "Tickets registrados",
                    ARQUIVO_REGISTRO_TICKETS_BUSCA,
                    PLANILHA_TICKETS_ABERTOS_DECATHLON,
                    False,
                ),
                (
                    "Observações no Fraction",
                    ARQUIVO_REGISTRO_OBSERVACOES_TICKETS_BUSCA,
                    PLANILHA_TICKETS_ABERTOS_DECATHLON,
                    False,
                ),
                (
                    "Tickets encontrados na pesquisa",
                    ARQUIVO_REGISTRO_PESQUISAS_TICKETS_BUSCA,
                    PLANILHA_TICKETS_ABERTOS_DECATHLON,
                    False,
                ),
                (
                    "CTEs sem unidade",
                    ARQUIVO_REGISTRO_CTES_SEM_UNIDADE_BUSCA,
                    PLANILHA_TICKETS_ABERTOS_GERAL,
                    True,
                ),
                (
                    "Criações sem ID capturado",
                    ARQUIVO_REGISTRO_CRIACOES_SEM_ID_TICKETS_BUSCA,
                    PLANILHA_TICKETS_ABERTOS_DECATHLON,
                    False,
                ),
            )
            colunas = st.columns(len(contagens))
            for indice, (rotulo, caminho_estado, caminho_base, base_geral) in enumerate(contagens):
                with colunas[indice]:
                    quantidade = _contar_registros(caminho_estado)
                    st.markdown(
                        f'<div class="ticket-metric-label">{escape(rotulo)}</div>',
                        unsafe_allow_html=True,
                    )
                    nome = (
                        rotulo.casefold()
                        .replace(" ", "_")
                        .replace("ã", "a")
                        .replace("ç", "c")
                    )
                    mtime_estado = (
                        caminho_estado.stat().st_mtime_ns
                        if caminho_estado.is_file()
                        else 0
                    )
                    mtime_base = (
                        caminho_base.stat().st_mtime_ns
                        if caminho_base.is_file()
                        else 0
                    )
                    caminho_download = (
                        str(caminho_base) if caminho_base.is_file() else ""
                    )
                    st.download_button(
                        label=f"{quantidade:,}",
                        data=_exportar_registro_tickets(
                            caminho_download,
                            mtime_base,
                            str(caminho_estado),
                            mtime_estado,
                            base_geral,
                        ),
                        file_name=f"{nome}.xlsx",
                        mime=(
                            "application/vnd.openxmlformats-officedocument."
                            "spreadsheetml.sheet"
                        ),
                        key=f"baixar_estado_tickets_{indice}",
                        type="tertiary",
                        width="content",
                        help=f"Baixar registros: {rotulo}",
                    )

        with st.container(key="tickets_atraso_card"):
            st.markdown(
                """
                <style>
                .st-key-tickets_atraso_card .ticket-metric-label {
                    margin: 0 0 0.25rem 0;
                    color: rgba(250, 250, 250, 0.6);
                    font-size: 0.875rem;
                    font-weight: 400;
                    line-height: 1.25rem;
                }
                .st-key-tickets_atraso_card [data-testid="stDownloadButton"] button {
                    background: transparent;
                    border: 0;
                    padding: 0;
                    min-height: 0;
                    justify-content: flex-start;
                    color: var(--text-color);
                    font-family: inherit;
                    font-size: 2.5rem;
                    font-weight: 400;
                    line-height: 1.25;
                }
                .st-key-tickets_atraso_card [data-testid="stDownloadButton"] button p {
                    margin: 0;
                    color: inherit;
                    font-size: 2.5rem !important;
                    font-weight: 400;
                    line-height: 1.25;
                }
                .st-key-tickets_atraso_card [data-testid="stDownloadButton"] button:hover {
                    background: transparent;
                    text-decoration: underline;
                }
                </style>
                """,
                unsafe_allow_html=True,
            )
            st.markdown("#### Tickets de atraso")
            contagens_atraso = (
                (
                    "Tickets registrados",
                    ARQUIVO_REGISTRO_TICKETS_ATRASO,
                    PLANILHA_TICKETS_ABERTOS_DECATHLON,
                    False,
                ),
                (
                    "Observações no Fraction",
                    ARQUIVO_REGISTRO_OBSERVACOES_TICKETS_ATRASO,
                    PLANILHA_TICKETS_ABERTOS_DECATHLON,
                    False,
                ),
                (
                    "Tickets encontrados na pesquisa",
                    ARQUIVO_REGISTRO_PESQUISAS_TICKETS_ATRASO,
                    PLANILHA_TICKETS_ABERTOS_DECATHLON,
                    False,
                ),
                (
                    "CTEs sem unidade",
                    ARQUIVO_REGISTRO_CTES_SEM_UNIDADE_ATRASO,
                    PLANILHA_TICKETS_ABERTOS_GERAL,
                    True,
                ),
                (
                    "Criações sem ID capturado",
                    ARQUIVO_REGISTRO_CRIACOES_SEM_ID_TICKETS_ATRASO,
                    PLANILHA_TICKETS_ABERTOS_DECATHLON,
                    False,
                ),
            )
            colunas_atraso = st.columns(len(contagens_atraso))
            for indice, (rotulo, caminho_estado, caminho_base, base_geral) in enumerate(contagens_atraso):
                with colunas_atraso[indice]:
                    st.markdown(
                        f'<div class="ticket-metric-label">{escape(rotulo)}</div>',
                        unsafe_allow_html=True,
                    )
                    nome = (
                        rotulo.casefold()
                        .replace(" ", "_")
                        .replace("ã", "a")
                        .replace("ç", "c")
                    )
                    mtime_estado = (
                        caminho_estado.stat().st_mtime_ns
                        if caminho_estado.is_file()
                        else 0
                    )
                    mtime_base = (
                        caminho_base.stat().st_mtime_ns
                        if caminho_base.is_file()
                        else 0
                    )
                    caminho_download = str(caminho_base) if caminho_base.is_file() else ""
                    st.download_button(
                        label=f"{_contar_registros(caminho_estado):,}",
                        data=_exportar_registro_tickets(
                            caminho_download,
                            mtime_base,
                            str(caminho_estado),
                            mtime_estado,
                            base_geral,
                        ),
                        file_name=f"{nome}_atraso.xlsx",
                        mime=(
                            "application/vnd.openxmlformats-officedocument."
                            "spreadsheetml.sheet"
                        ),
                        key=f"baixar_estado_tickets_atraso_{indice}",
                        type="tertiary",
                        width="content",
                        help=f"Baixar registros: {rotulo} (atraso)",
                    )

    estado_agendamento = "ativo" if estado_agendador["ativo"] else "parado"
    agora = datetime.now(_FUSO_HORARIO)
    horario = (
        "24 horas (fim de semana)"
        if agora.weekday() >= 5
        else "18:00–07:00 (dia útil)"
    )
    st.info(
        f"Execução contínua {estado_agendamento}: ciclos de hora em hora. "
        "Dias úteis das 18h às 7h; sábados e domingos o dia inteiro. "
        f"Janela de hoje: {horario}."
    )
    inicio_agendado = estado_agendador.get("ultimo_inicio")
    if inicio_agendado:
        try:
            inicio_formatado = datetime.fromisoformat(inicio_agendado).strftime(
                "%d/%m/%Y %H:%M"
            )
            st.caption(f"Último início de ciclo: {inicio_formatado}")
        except ValueError:
            pass
    if not JADLOG_PULSE_USER or not JADLOG_PULSE_PASSWORD:
        st.warning(
            "O agendamento está configurado, mas só iniciará quando "
            "JADLOG_PULSE_USER e JADLOG_PULSE_PASSWORD estiverem preenchidos."
        )


def renderizar_inclusao_ctes_decathlon() -> None:
    st.subheader("Abertura avulsa de tickets")
    estado_agendador = iniciar_agendador_decathlon()

    with _LOCK_AGENDADOR:
        estado_ciclo = estado_agendador.get("estado_ciclo")
    thread_ciclo = estado_ciclo.get("thread") if estado_ciclo else None
    ciclo_rodando = thread_ciclo is not None and thread_ciclo.is_alive()

    if not JADLOG_PULSE_USER or not JADLOG_PULSE_PASSWORD:
        st.warning(
            "O ciclo não pode iniciar sem JADLOG_PULSE_USER e "
            "JADLOG_PULSE_PASSWORD configurados."
        )

    texto_ctes_forcados = st.text_area(
        "CTEs para incluir na próxima abertura",
        height=100,
        placeholder="18143103000000\n18143103000001",
        key="execucao_automatica_ctes_forcados",
    )
    ctes_forcados = list(dict.fromkeys(re.findall(r"\d+", texto_ctes_forcados)))

    if st.button(
        "Enviar CTEs e iniciar ciclo",
        type="secondary",
        disabled=(
            ciclo_rodando
            or not ctes_forcados
            or not JADLOG_PULSE_USER
            or not JADLOG_PULSE_PASSWORD
        ),
        key="enviar_ctes_forcados_ciclo_decathlon",
        help="Executa o ciclo completo e inclui esses CTEs na fila de abertura.",
    ):
        _iniciar_execucao_ciclo_decathlon(
            "iniciado manualmente com abertura forçada",
            ctes_forcados=ctes_forcados,
        )
        st.rerun()
