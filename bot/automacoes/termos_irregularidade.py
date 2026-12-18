"""Consulta observações TDE para remessas com termo de irregularidade."""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Callable

import pandas as pd

from automacoes.buscar_tdes import executar_busca_tdes_por_ctes
from utils.config import (
    ARQUIVO_TAXAS_TICKETS_TEMPLATE,
    BASE_DECATHLON,
    ESTADO_TICKETS_TEMPLATE,
    LOGS_TICKETS_TEMPLATE,
    RESULTADOS_TICKETS_TEMPLATE,
)


CAMINHO_BASE_DECATHLON = BASE_DECATHLON / "base_decathlon.xlsx"


def preparar_pastas_tickets_template() -> None:
    """Garante as pastas próprias da automação de termos de irregularidade."""
    for pasta in (
        ESTADO_TICKETS_TEMPLATE,
        LOGS_TICKETS_TEMPLATE,
        RESULTADOS_TICKETS_TEMPLATE,
    ):
        pasta.mkdir(parents=True, exist_ok=True)


def carregar_taxas_tickets_template() -> dict[str, float]:
    preparar_pastas_tickets_template()
    if not ARQUIVO_TAXAS_TICKETS_TEMPLATE.is_file():
        return {}
    with ARQUIVO_TAXAS_TICKETS_TEMPLATE.open(encoding="utf-8") as arquivo:
        dados = json.load(arquivo)
    if not isinstance(dados, dict):
        raise ValueError("O estado salvo das taxas de template está inválido.")
    taxas: dict[str, float] = {}
    for cte, valor in dados.items():
        cte_normalizado = _normalizar_cte(cte)
        if not cte_normalizado:
            continue
        try:
            taxa = round(float(valor), 2)
        except (TypeError, ValueError):
            continue
        if taxa >= 0:
            taxas[cte_normalizado] = taxa
    return taxas


def salvar_taxas_tickets_template(taxas: dict[str, float]) -> None:
    preparar_pastas_tickets_template()
    dados: dict[str, float] = {}
    for cte, valor in taxas.items():
        chave = _normalizar_cte(cte)
        try:
            taxa = round(float(valor), 2)
        except (TypeError, ValueError):
            continue
        if chave and taxa >= 0:
            dados[chave] = taxa
    temporario = ARQUIVO_TAXAS_TICKETS_TEMPLATE.with_suffix(".tmp")
    temporario.write_text(
        json.dumps(dados, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporario.replace(ARQUIVO_TAXAS_TICKETS_TEMPLATE)


def salvar_resultado_tickets_template(
    tabela: pd.DataFrame,
    taxas: dict[str, float],
) -> Path:
    preparar_pastas_tickets_template()
    resultado = tabela.copy()
    resultado["Valor da taxa (R$)"] = resultado["CTE"].map(taxas)
    base_nome = f"termo_irregularidade_{datetime.now():%Y-%m-%d_%H-%M-%S}"
    caminho = RESULTADOS_TICKETS_TEMPLATE / f"{base_nome}.xlsx"
    sequencia = 2
    while caminho.exists():
        caminho = RESULTADOS_TICKETS_TEMPLATE / f"{base_nome}_{sequencia}.xlsx"
        sequencia += 1
    resultado.to_excel(caminho, index=False, engine="openpyxl")
    return caminho


def _normalizar_texto(valor: object) -> str:
    texto = unicodedata.normalize("NFKD", str(valor or ""))
    texto = texto.encode("ascii", errors="ignore").decode("ascii")
    return " ".join(texto.upper().split())


def _normalizar_cte(valor: object) -> str:
    texto = str(valor or "").strip()
    if re.fullmatch(r"\d+\.0", texto):
        texto = texto[:-2]
    return re.sub(r"\D", "", texto)


def carregar_fila_termo_irregularidade(
    caminho: Path | str | None = None,
) -> pd.DataFrame:
    """Carrega a fila Decathlon com CUSTODIA e TERMO DE IRREGULARIDADE."""
    preparar_pastas_tickets_template()
    origem = Path(caminho) if caminho else CAMINHO_BASE_DECATHLON
    if not origem.is_file():
        raise FileNotFoundError(f"Base Decathlon não encontrada: {origem}")

    base = pd.read_excel(origem, header=1, dtype=str).fillna("")
    colunas = {_normalizar_texto(coluna): coluna for coluna in base.columns}

    def localizar(*nomes: str) -> str | None:
        return next(
            (colunas.get(_normalizar_texto(nome)) for nome in nomes
             if colunas.get(_normalizar_texto(nome))),
            None,
        )

    coluna_cte = localizar("Código", "Código CTE", "CTE")
    coluna_status = localizar("Status")
    coluna_descricao = localizar("Descrição")
    faltantes = [
        nome
        for nome, coluna in (
            ("Código/CTE", coluna_cte),
            ("Status", coluna_status),
            ("Descrição", coluna_descricao),
        )
        if coluna is None
    ]
    if faltantes:
        raise ValueError(
            "A base Decathlon não contém as colunas obrigatórias: "
            + ", ".join(faltantes)
        )

    fila = base.rename(columns={coluna_cte: "CTE"}).copy()
    fila["CTE"] = fila["CTE"].map(_normalizar_cte)
    status = fila[coluna_status].map(_normalizar_texto)
    descricao = fila[coluna_descricao].map(_normalizar_texto)
    fila = fila.loc[
        status.eq("CUSTODIA")
        & descricao.eq("TERMO DE IRREGULARIDADE")
        & fila["CTE"].ne("")
    ].copy()

    # Uma consulta por CTE é suficiente; mantém a primeira linha da base para
    # não duplicar a coleta se o relatório repetir uma mesma remessa.
    fila = fila.drop_duplicates(subset="CTE", keep="first").reset_index(drop=True)
    colunas_exibicao = [
        "CTE",
        "Pedido",
        "Nota Fiscal",
        "Destino",
        "Cidade",
        "UF",
        "Dt Evento",
        "Status",
        "Descrição",
        "Unidade Atual",
        "Volume",
    ]
    return fila.reindex(columns=colunas_exibicao, fill_value="")


def buscar_observacoes_termo_irregularidade(
    fila: pd.DataFrame,
    log: Callable[[str], None] = print,
) -> dict:
    """Consulta todos os CTEs da fila e devolve as observações do Fraction."""
    if fila.empty:
        raise ValueError("Não há pedidos na fila de termo de irregularidade.")

    ctes = fila["CTE"].astype(str).tolist()
    resultado = executar_busca_tdes_por_ctes(
        ctes,
        log=log,
        nome_arquivo="termo_irregularidade",
        pasta_resultados=RESULTADOS_TICKETS_TEMPLATE,
    )
    dados_coleta = resultado["resultado"][[
        "CTE",
        "Descrição TDE",
        "Taxa Extraori (R$)",
    ]]
    exibicao = fila.merge(dados_coleta, on="CTE", how="left").fillna("")

    ctes_com_erro: set[str] = set()
    arquivo_erros = resultado.get("arquivo_erros")
    if arquivo_erros and Path(arquivo_erros).is_file():
        erros = pd.read_excel(arquivo_erros, dtype=str).fillna("")
        if "CTE" in erros:
            ctes_com_erro = set(erros["CTE"].map(_normalizar_cte))

    exibicao["Resultado da coleta"] = exibicao.apply(
        lambda linha: (
            "Falha na consulta"
            if linha["CTE"] in ctes_com_erro
            else "Observações encontradas"
            if str(linha["Descrição TDE"]).strip()
            else "Nenhuma observação encontrada"
        ),
        axis=1,
    )
    resultado["resultado"] = exibicao
    return resultado
