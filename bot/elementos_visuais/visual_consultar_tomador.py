from datetime import datetime
from io import BytesIO
from pathlib import Path
from threading import Lock, Thread
from typing import Any

import streamlit as st

from automacoes.consultar_tomador import enriquecer_planilha_tomador
from utils.config import RESULTADOS_CONSULTA_TOMADOR
from utils.interface import (
    LARGURA_BOTAO,
    LARGURA_UPLOAD,
    avisar_variaveis_faltantes,
    error,
    success,
)
from utils.logs import criar_logger_execucao


CHAVE_JOB = "visual_consultar_tomador_job"
MAX_LINHAS_LOG_VIVO = 150


def _snapshot_job(job: dict[str, Any]) -> dict[str, Any]:
    with job["lock"]:
        return {
            chave: valor
            for chave, valor in job.items()
            if chave not in {"lock", "thread"}
        }


def _ler_log_recente(caminho: Path) -> tuple[list[str], int]:
    try:
        linhas = caminho.read_text(
            encoding="utf-8",
            errors="replace",
        ).splitlines()
    except OSError:
        return [], 0
    return linhas[-MAX_LINHAS_LOG_VIVO:], len(linhas)


def _renderizar_painel_job(job: dict[str, Any]) -> None:
    estado = _snapshot_job(job)
    total = estado.get("total", 0)
    concluidos = estado.get("concluidos", 0)
    if total:
        st.progress(
            min(concluidos / total, 1.0),
            text=f"Tomadores confirmados: {concluidos:,} de {total:,}".replace(",", "."),
        )

    caminho_log = Path(estado["caminho_log"])
    linhas, total_linhas = _ler_log_recente(caminho_log)
    with st.expander(
        "Log detalhado",
        expanded=False,
        key="log_detalhado_consulta_tomador",
        width="stretch",
    ):
        st.caption(f"Arquivo: {caminho_log}")
        if total_linhas > len(linhas):
            st.caption(
                f"Exibindo as últimas {len(linhas)} linhas de {total_linhas}; "
                "o arquivo completo continua salvo no disco."
            )
        st.code("\n".join(linhas), language=None, wrap_lines=True)


@st.fragment(run_every=1)
def _monitorar_job(job: dict[str, Any]) -> None:
    estado = _snapshot_job(job)
    if estado["status"] != "executando":
        # Para de atualizar o fragmento e deixa a tela final renderizar uma vez.
        st.rerun(scope="app")
    _renderizar_painel_job(job)
    st.caption("Consulta em andamento. O progresso e o log são atualizados automaticamente.")


def _iniciar_job(
    arquivo_bytes: bytes,
    nome_arquivo: str,
    chave_arquivo: str,
) -> dict[str, Any]:
    agora = datetime.now().strftime("%Y%m%d_%H%M%S")
    caminho_saida = RESULTADOS_CONSULTA_TOMADOR / (
        f"{Path(nome_arquivo).stem}_com_tomador_{agora}.xlsx"
    )
    log, caminho_log = criar_logger_execucao(
        "consulta_tomador",
        rotulo="consulta_tomador",
    )
    log(f"Planilha importada: {nome_arquivo}")

    job: dict[str, Any] = {
        "lock": Lock(),
        "status": "executando",
        "origem": chave_arquivo,
        "nome_arquivo": nome_arquivo,
        "caminho_saida": str(caminho_saida),
        "caminho_log": str(caminho_log),
        "concluidos": 0,
        "total": 0,
        "erro": "",
        "total_ctes": 0,
    }

    def atualizar_progresso(concluidos: int, total: int) -> None:
        with job["lock"]:
            job["concluidos"] = concluidos
            job["total"] = total

    def executar() -> None:
        try:
            entrada = BytesIO(arquivo_bytes)
            entrada.name = nome_arquivo
            total_ctes = enriquecer_planilha_tomador(
                entrada,
                caminho_saida,
                log=log,
                progresso=atualizar_progresso,
            )
            with job["lock"]:
                job["status"] = "concluido"
                job["total_ctes"] = total_ctes
                job["concluidos"] = total_ctes
        except Exception as erro_execucao:
            mensagem = f"{type(erro_execucao).__name__}: {erro_execucao}"
            log(f"Erro: {mensagem}")
            with job["lock"]:
                job["status"] = "erro"
                job["erro"] = mensagem

    thread = Thread(
        target=executar,
        name="consulta-tomador",
        daemon=True,
    )
    job["thread"] = thread
    thread.start()
    return job


def renderizar_consultar_tomador() -> None:
    st.subheader("Consultar Tomador")
    st.caption(
        "Importe uma planilha XLSX do Relatório Analítico. "
        "A automação consulta cada CTE no Fraction e acrescenta a coluna Tomador."
    )

    job_atual = st.session_state.get(CHAVE_JOB)
    job_executando = bool(
        job_atual and _snapshot_job(job_atual)["status"] == "executando"
    )
    arquivo = st.file_uploader(
        "Planilha do Relatório Analítico (.xlsx)",
        type=["xlsx"],
        accept_multiple_files=False,
        key="arquivo_consulta_tomador_analitico",
        width=LARGURA_UPLOAD,
        disabled=job_executando,
    )

    if not arquivo:
        if job_executando:
            _monitorar_job(job_atual)
        elif job_atual:
            estado = _snapshot_job(job_atual)
            if estado["status"] == "concluido":
                success(
                    f"Consulta concluída. "
                    f"{estado['total_ctes']:,} CTE(s) consultados. "
                    f"Arquivo salvo em {estado['caminho_saida']}.".replace(
                        ",", "."
                    )
                )
                st.download_button(
                    "Baixar planilha com Tomador",
                    data=Path(estado["caminho_saida"]).read_bytes(),
                    file_name=Path(estado["caminho_saida"]).name,
                    mime=(
                        "application/vnd.openxmlformats-officedocument."
                        "spreadsheetml.sheet"
                    ),
                    width=LARGURA_BOTAO,
                    key="baixar_planilha_consulta_tomador_sem_upload",
                )
            elif estado["status"] == "erro":
                error(f"Não foi possível concluir a consulta: {estado['erro']}")
            _renderizar_painel_job(job_atual)
        return

    faltantes = avisar_variaveis_faltantes("gerar_romaneios")
    chave_arquivo = f"{arquivo.name}:{arquivo.size}"
    job_atual = st.session_state.get(CHAVE_JOB)
    if job_atual and _snapshot_job(job_atual)["origem"] != chave_arquivo:
        st.session_state.pop(CHAVE_JOB, None)
        job_atual = None
    job_executando = bool(
        job_atual and _snapshot_job(job_atual)["status"] == "executando"
    )

    iniciar = st.button(
        "Consultar Tomadores",
        type="primary",
        width=LARGURA_BOTAO,
        disabled=bool(faltantes) or job_executando,
        key="iniciar_consulta_tomador",
    )

    if iniciar:
        arquivo.seek(0)
        st.session_state[CHAVE_JOB] = _iniciar_job(
            arquivo.read(),
            arquivo.name,
            chave_arquivo,
        )
        job_atual = st.session_state[CHAVE_JOB]
        job_executando = True

    if not job_atual:
        return

    estado = _snapshot_job(job_atual)
    if estado["status"] == "executando":
        _monitorar_job(job_atual)
        return

    if estado["status"] == "erro":
        error(f"Não foi possível concluir a consulta: {estado['erro']}")
        _renderizar_painel_job(job_atual)
        return

    success(
        f"Consulta concluída. {estado['total_ctes']:,} CTE(s) consultados. "
        f"Arquivo salvo em {estado['caminho_saida']}.".replace(",", ".")
    )
    st.download_button(
        "Baixar planilha com Tomador",
        data=Path(estado["caminho_saida"]).read_bytes(),
        file_name=Path(estado["caminho_saida"]).name,
        mime=(
            "application/vnd.openxmlformats-officedocument."
            "spreadsheetml.sheet"
        ),
        width=LARGURA_BOTAO,
        key=f"baixar_planilha_consulta_tomador_{chave_arquivo}",
    )
    _renderizar_painel_job(job_atual)
