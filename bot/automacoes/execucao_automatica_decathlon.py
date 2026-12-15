"""Atualiza a base Decathlon com o relatório Pulse e os dados do Fraction."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
import shutil
from typing import Callable

import pandas as pd

from automacoes.abertura_tickets_busca import (
    carregar_planilha_abertura_busca,
    executar_automacao as executar_abertura_buscas,
)
from automacoes.abertura_tickets_atraso import (
    executar_automacao as executar_abertura_atrasos,
)
from automacoes.baixar_relatorios_performance import executar_extracao
from automacoes.jadlog_pulse_teste import executar_teste_jadlog_pulse
from utils.config import BASE_DECATHLON, RESULTADOS_JADLOG_PULSE


COLUNAS_PULSE = {
    "REMESSA",
    "VOLUME",
    "STATUS",
}
COLUNAS_BASE = {"Código", "Status", "Volume"}


def _normalizar_codigo(valor: object) -> str:
    texto = str(valor or "").strip()
    if texto.endswith(".0"):
        texto = texto[:-2]
    return "".join(caractere for caractere in texto if caractere.isdigit())


def _criar_planilha_temporaria(tabela: pd.DataFrame) -> BytesIO:
    arquivo = BytesIO()
    tabela.to_excel(arquivo, index=False, engine="openpyxl")
    arquivo.seek(0)
    return arquivo


def _validar_extracao(caminho: Path | None, total_erros: int, etapa: str) -> pd.DataFrame:
    if total_erros:
        raise RuntimeError(
            f"A extração Fraction da etapa '{etapa}' deixou {total_erros} "
            "código(s) pendente(s). A base principal não será substituída."
        )
    if caminho is None or not caminho.is_file():
        raise RuntimeError(
            f"A etapa '{etapa}' não gerou uma base unificada do Fraction."
        )
    tabela = pd.read_excel(caminho, header=1, dtype=str).fillna("")
    if not COLUNAS_BASE.issubset(tabela.columns):
        faltantes = sorted(COLUNAS_BASE - set(tabela.columns))
        raise ValueError(
            f"A saída da etapa '{etapa}' não tem as colunas esperadas: "
            + ", ".join(faltantes)
        )
    return tabela


def executar_ciclo_decathlon(
    log: Callable[[str], None] = print,
    solicitar_token: Callable[[], str] = lambda: input("Token Jadlog Pulse: ").strip(),
    atualizar_progresso: Callable[[str, int, int], None] | None = None,
    ctes_forcados: list[str] | set[str] | None = None,
) -> tuple[pd.DataFrame, Path]:
    """Baixa o Pulse, reconcilia a janela de sete dias, atualiza a base toda e abre buscas."""
    caminho_base = BASE_DECATHLON / "base_decathlon.xlsx"
    if not caminho_base.is_file():
        raise FileNotFoundError(
            f"Coloque a base principal da Decathlon em {caminho_base}."
        )

    def progresso(fase: str, atual: int = 0, total: int = 0) -> None:
        if atualizar_progresso:
            atualizar_progresso(fase, atual, total)

    progresso("PULSE", 0, 1)
    log("Etapa 1/5: baixando o relatório do Jadlog Pulse.")
    caminho_pulse = executar_teste_jadlog_pulse(
        log=log,
        solicitar_token=solicitar_token,
        aguardar_fechamento=lambda: None,
    )

    log("Etapa 2/5: lendo todos os pedidos do relatório de sete dias do Pulse.")
    pulse = pd.read_excel(caminho_pulse, dtype=str).fillna("")
    colunas_normalizadas = {str(coluna).strip().upper(): coluna for coluna in pulse.columns}
    faltantes = COLUNAS_PULSE - set(colunas_normalizadas)
    if faltantes:
        raise ValueError(
            "O relatório do Pulse não contém as colunas necessárias: "
            + ", ".join(sorted(faltantes))
        )

    base_principal = pd.read_excel(caminho_base, header=1, dtype=str).fillna("")
    if not COLUNAS_BASE.issubset(base_principal.columns):
        faltantes_base = sorted(COLUNAS_BASE - set(base_principal.columns))
        raise ValueError(
            "A base principal está fora do formato esperado. Colunas ausentes: "
            + ", ".join(faltantes_base)
        )
    base_principal["__CTE__"] = base_principal["Código"].map(_normalizar_codigo)
    codigos_existentes = set(base_principal["__CTE__"].loc[lambda s: s.ne("")])

    # Envia a planilha Pulse inteira (com suas colunas originais) à automação
    # de performance. Nesta conversão entram também os CTEs ENTREGUE para que
    # a base local permaneça completa; a empresa já foi selecionada no Pulse.
    entrada_pulse = pulse.copy()
    coluna_remessa = colunas_normalizadas["REMESSA"]
    entrada_pulse["__CTE_AUTOMACAO__"] = entrada_pulse[coluna_remessa].map(
        _normalizar_codigo
    )
    entrada_pulse = entrada_pulse.loc[
        entrada_pulse["__CTE_AUTOMACAO__"].ne("")
    ].drop_duplicates("__CTE_AUTOMACAO__", keep="last")
    entrada_pulse = entrada_pulse.drop(columns="__CTE_AUTOMACAO__")
    log(
        f"Pulse: {len(pulse)} linha(s) no relatório; "
        f"{len(entrada_pulse)} CTE(s) válido(s), incluindo ENTREGUE, serão "
        "convertidos pela automação de performance."
    )

    novos = pd.DataFrame(columns=base_principal.columns.drop("__CTE__"))
    if len(entrada_pulse):
        progresso("CONVERSAO_JANELA", 0, len(entrada_pulse))
        resultado_janela = executar_extracao(
            _criar_planilha_temporaria(entrada_pulse),
            log=log,
            pasta_destino=RESULTADOS_JADLOG_PULSE / "conversao_janela_7_dias",
            excluir_pendente_coleta=False,
        )
        dados_janela = _validar_extracao(
            resultado_janela.get("arquivo"),
            int(resultado_janela.get("total_erros", 0)),
            "conversão da janela Pulse",
        )
        dados_janela["__CTE__"] = dados_janela["Código"].map(_normalizar_codigo)
        novos = dados_janela.loc[
            dados_janela["__CTE__"].ne("")
            & ~dados_janela["__CTE__"].isin(codigos_existentes)
        ].copy()
        log(
            f"Comparação da conversão Pulse: {len(codigos_existentes)} CTE(s) "
            f"já na base; {len(novos)} CTE(s) novo(s) serão incorporados "
            "antes da atualização completa."
        )
    else:
        log(
            "O relatório Pulse não tem CTEs válidos para "
            "converter; a base atual seguirá para atualização completa."
        )

    novas_base = novos.reindex(
        columns=base_principal.columns.drop("__CTE__"), fill_value=""
    )
    combinada = pd.concat(
        [base_principal.drop(columns="__CTE__"), novas_base],
        ignore_index=True,
    )

    combinada["__CTE__"] = combinada["Código"].map(_normalizar_codigo)
    combinada = combinada.loc[combinada["__CTE__"].ne("")]
    combinada = combinada.drop_duplicates("__CTE__", keep="last")
    status_base = combinada["Status"].astype(str).str.strip().str.upper()
    ctes_entregues = combinada.loc[status_base.eq("ENTREGUE")].copy()
    base_para_consulta = combinada.loc[~status_base.eq("ENTREGUE")].copy()
    entrada_completa = pd.DataFrame(
        {
            "REMESSA": base_para_consulta["Código"].map(_normalizar_codigo),
            "VOLUME": base_para_consulta["Volume"],
            # O status é omitido de propósito: a extração compartilhada
            # descarta PENDENTE_COLETA, mas este ciclo deve consultar todos
            # os CTEs exceto os que já estão ENTREGUE.
            "STATUS": "",
        }
    )
    log(
        f"Base consolidada: {len(entrada_completa)} CTE(s) para atualizar; "
        f"{len(ctes_entregues)} ENTREGUE(s) preservado(s) sem nova consulta."
    )

    progresso("ATUALIZACAO_COMPLETA", 0, len(entrada_completa))
    log(
        "Etapa 3/5: atualizando todos os CTEs da base que não estão ENTREGUE."
    )
    if len(entrada_completa):
        resultado_completo = executar_extracao(
            _criar_planilha_temporaria(entrada_completa),
            log=log,
            pasta_destino=RESULTADOS_JADLOG_PULSE / "atualizacao_completa_base",
        )
        base_atualizada = _validar_extracao(
            resultado_completo.get("arquivo"),
            int(resultado_completo.get("total_erros", 0)),
            "atualização completa da base",
        )
        base_atualizada["__CTE__"] = base_atualizada["Código"].map(
            _normalizar_codigo
        )
        base_atualizada = base_atualizada.loc[
            base_atualizada["__CTE__"].ne("")
        ].drop_duplicates("__CTE__", keep="last")
    else:
        log("Todos os CTEs existentes estão ENTREGUE; nenhuma consulta Fraction necessária.")
        base_atualizada = ctes_entregues.copy()
        base_atualizada["__CTE__"] = base_atualizada["Código"].map(
            _normalizar_codigo
        )

    codigos_esperados = set(entrada_completa["REMESSA"].map(_normalizar_codigo))
    codigos_retornados = set(base_atualizada["__CTE__"])
    ausentes = codigos_esperados - codigos_retornados
    if ausentes:
        raise RuntimeError(
            f"A atualização do Fraction não retornou {len(ausentes)} CTE(s). "
            "A base principal não será substituída."
        )

    # Mantém na base os ENTREGUE já conhecidos sem consultá-los novamente.
    entregues_saida = ctes_entregues.reindex(
        columns=base_atualizada.columns, fill_value=""
    )
    base_atualizada = pd.concat(
        [base_atualizada, entregues_saida], ignore_index=True
    ).drop_duplicates("__CTE__", keep="last")

    # Preserva valores locais da base que a exportação do Fraction não
    # contenha, associando-os novamente pelo CTE (inclui os CTEs recém-inseridos).
    colunas_base = list(base_principal.drop(columns="__CTE__").columns)
    dados_locais = combinada.drop_duplicates("__CTE__", keep="last").set_index(
        "__CTE__"
    )
    for coluna in colunas_base:
        if coluna not in base_atualizada.columns:
            base_atualizada[coluna] = base_atualizada["__CTE__"].map(
                dados_locais[coluna]
            ).fillna("")
    base_atualizada = base_atualizada.reindex(
        columns=[*colunas_base, "__CTE__"], fill_value=""
    )

    progresso("SALVAR_BASE", 0, 1)
    log("Etapa 4/5: salvando a base reconciliada após validar os CTEs retornados.")
    backup = caminho_base.with_suffix(".xlsx.bak")
    temporario = caminho_base.with_suffix(".xlsx.tmp")
    shutil.copy2(caminho_base, backup)
    try:
        base_atualizada.drop(columns="__CTE__").to_excel(
            temporario,
            index=False,
            startrow=1,
            engine="openpyxl",
        )
        temporario.replace(caminho_base)
    except Exception:
        temporario.unlink(missing_ok=True)
        raise
    log(
        f"Base principal atualizada com {len(base_atualizada)} CTE(s). "
        f"Cópia de segurança: {backup}"
    )

    progresso("ABERTURA_BUSCAS", 0, 1)
    log("Etapa 5/5: iniciando a abertura de buscas sobre a base atualizada.")
    tabela_buscas = carregar_planilha_abertura_busca(caminho_base)

    def progresso_buscas(fase: str, atual: int, total: int) -> None:
        progresso(f"BUSCAS_{fase}", atual, total)

    def executar_atrasos_antes_atualizacao_geral() -> None:
        progresso("ABERTURA_ATRASOS", 0, 1)
        log("Executando abertura de tickets de atraso antes da atualização geral de tickets.")

        def progresso_atrasos(fase: str, atual: int, total: int) -> None:
            progresso(f"ATRASOS_{fase}", atual, total)

        try:
            _resultado_atrasos, caminho_atrasos = executar_abertura_atrasos(
                log=log,
                atualizar_progresso=progresso_atrasos,
                caminho_base=caminho_base,
            )
            log(f"Relatório da abertura de tickets de atraso: {caminho_atrasos}")
        except Exception as erro:
            log(
                "Não foi possível concluir a abertura de tickets de atraso; "
                "o ciclo continuará para atualizar os tickets gerais: "
                f"{type(erro).__name__}: {erro}"
            )

    resultado_buscas, caminho_resultado = executar_abertura_buscas(
        tabela_buscas,
        log,
        atualizar_progresso=progresso_buscas,
        cliente="Decathlon",
        ctes_forcados=ctes_forcados,
        antes_atualizacao_geral=executar_atrasos_antes_atualizacao_geral,
    )
    log(f"Relatório da abertura de buscas: {caminho_resultado}")
    progresso("CONCLUIDO", 1, 1)
    return resultado_buscas, caminho_resultado
