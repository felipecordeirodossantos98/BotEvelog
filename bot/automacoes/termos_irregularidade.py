"""Consulta observações TDE para remessas com termo de irregularidade."""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from typing import Callable

import pandas as pd

from automacoes.buscar_tdes import executar_busca_tdes_por_ctes
from utils.config import BASE_DECATHLON


CAMINHO_BASE_DECATHLON = BASE_DECATHLON / "base_decathlon.xlsx"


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
