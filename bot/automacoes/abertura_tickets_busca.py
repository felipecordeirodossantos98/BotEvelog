"""Preenche solicitações do Portal do Franqueado a partir de uma planilha."""

import csv
import asyncio
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from datetime import date, datetime
from pathlib import Path
from threading import Event, Lock
from typing import Callable

import pandas as pd
from openpyxl import load_workbook
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright
from playwright.async_api import TimeoutError as PlaywrightAsyncTimeoutError
from playwright.async_api import async_playwright

from servicos.fraction import (
    executar_com_retentativas_fraction,
    fechar_recurso_playwright_seguro,
    login_fraction,
    preencher_observacao_fraction,
    recuperar_sessao_fraction,
    testar_conexao_fraction_isolada,
)
from utils.config import (
    PORTAL_DO_FRANQUEADO_PASSWORD,
    PORTAL_DO_FRANQUEADO_USER,
    FRACTION_PASSWORD,
    FRACTION_USER,
    HEADLESS,
    RESULTADOS_TICKETS_BUSCA,
    ARQUIVO_REGISTRO_TICKETS_BUSCA,
    ARQUIVO_REGISTRO_PESQUISAS_TICKETS_BUSCA,
    ARQUIVO_REGISTRO_CRIACOES_SEM_ID_TICKETS_BUSCA,
    ARQUIVO_REGISTRO_CTES_SEM_UNIDADE_BUSCA,
    ARQUIVO_REGISTRO_OBSERVACOES_TICKETS_BUSCA,
    BASE_DECATHLON,
    PLANILHA_TICKETS_ABERTOS_DECATHLON,
    PLANILHA_TICKETS_ABERTOS_GERAL,
    ABERTURA_TICKETS_BUSCA_SESSOES_SIMULTANEAS,
    SLOW_MO_MS,
    URL_FRACTION,
    URL_PORTAL_DO_FRANQUEADO,
)


COLUNAS_OBRIGATORIAS = (
    "Código CTE", "UF", "Destino", "Volume", "Status", "Dt Evento"
)
COLUNAS_TICKETS_ABERTOS = (
    "Código CTE",
    "Nota Fiscal",
    "Pedido",
    "Status da remessa",
    "UF",
    "Cidade",
    "Destino",
    "Unidade Atual",
    "Volume",
    "Dt Evento",
    "Dias sem movimentação",
    "Limite UF (dias)",
    "Ticket ID",
    "Status atual",
    "Dt Evento atual",
    "Dias sem movimentar atuais",
    "Data da criação",
    "Data da atualização",
    "Status",
    "Unidade Atual (base atual)",
    "Tipo do ticket",
)
LIMITES_DIAS_POR_UF = {
    **dict.fromkeys(("DF", "ES", "GO", "MG", "MS", "PR", "RJ", "RS", "SC", "SP"), 2),
    **dict.fromkeys(("MT", "PA"), 3),
    **dict.fromkeys(("BA", "CE", "PE", "SE", "TO"), 4),
    **dict.fromkeys(("AL", "MA", "PB", "RN"), 5),
    "RO": 6,
    **dict.fromkeys(("AC", "AM", "AP", "PI"), 9),
    "RR": 13,
}
# Use None quando o status não depender de substatus. Para exigir um ou mais
# valores da coluna Descrição, informe-os no conjunto desse status.
REGRAS_ELEGIBILIDADE_STATUS: dict[str, set[str] | None] = {
    "ENTRADA": None,
    "TRANSFERENCIA": None,
    "TRANSFERIDO PARA UNIDADE": None,
    "CUSTODIA": {"NAO ENTROU NA UNIDADE"},
}
OPCOES_REGIAO_POR_UF = {
    "AC": "Acre - AC",
    "AL": "Alagoas - AL",
    "AP": "Amapá - AP",
    "AM": "Amazonas - AM",
    "BA": "Bahia - BA",
    "CE": "Ceará - CE",
    "DF": "Distrito Federal - DF",
    "ES": "Espírito Santo - ES",
    "GO": "Goiás - GO",
    "MA": "Maranhão - MA",
    "MT": "Mato Grosso - MT",
    "MS": "Mato Grosso do Sul - MS",
    "MG": "Minas Gerais - MG",
    "PA": "Pará - PA",
    "PB": "Paraíba - PB",
    "PR": "Paraná - PR",
    "PE": "Pernambuco - PE",
    "PI": "Piauí - PI",
    "RJ": "Rio de Janeiro - RJ",
    "RN": "Rio Grande do Norte - RN",
    "RS": "Rio Grande do Sul - RS",
    "RO": "Rondônia - RO",
    "RR": "Roraima - RR",
    "SC": "Santa Catarina - SC",
    "SP": "São Paulo - SP",
    "SE": "Sergipe - SE",
    "TO": "Tocantins - TO",
}
TEXTOS_SOLICITACAO_POR_CLIENTE = {
    "Decathlon": """Boa tarde !

Por favor abrir busca do pedido,

Descrição embalagem FLYRES BRANCO COM NOME DECATHLON EM AZUL ESCURO
CLIENTE DECATHLON E-COMMERCE

Observação: Se não obtivermos retorno dentro do prazo informado de 5 dias, estaremos seguindo com extravio devido falta de cumprimento do prazo estabelecido .

Att, Dalila Santos""",
    "Tramontina": """Prezados, bom dia!

Por gentileza, solicitamos que deem continuidade ao processo de buscas, pois a remessa está sem atualização no sistema.

Agradeço pelo apoio e fico no aguardo de um retorno.

Atenciosamente,""",
}
PRAZO_VERIFICACAO_TICKET_ABERTO_MS = 60_000
PRAZO_VERIFICACAO_STATUS_REMESSA_MS = 2_000
PRAZO_CONSULTA_PAINEL_CHAMADOS_S = 30
PORTAL_ABAS_SIMULTANEAS = 5
TEXTO_LIMITE_SOLICITACOES_ANONIMAS = (
    "O número de novas solicitações anônimas permitidas por hora foi excedido. "
    "Tente novamente mais tarde."
)
EVENTO_LIMITE_SOLICITACOES = Event()


class LimiteSolicitacoesAnonimasError(RuntimeError):
    """Interrompe todos os workers quando o Portal atinge a cota horária."""


def _verificar_limite_solicitacoes(page) -> None:
    """Procura o aviso em todas as páginas abertas na sessão do navegador."""
    if EVENTO_LIMITE_SOLICITACOES.is_set():
        raise LimiteSolicitacoesAnonimasError(
            TEXTO_LIMITE_SOLICITACOES_ANONIMAS
        )

    try:
        paginas = page.context.pages
    except Exception:
        paginas = [page]

    for pagina in paginas:
        try:
            texto = pagina.locator("body").inner_text(timeout=750)
        except Exception:
            continue
        if _normalizar(TEXTO_LIMITE_SOLICITACOES_ANONIMAS) in _normalizar(texto):
            EVENTO_LIMITE_SOLICITACOES.set()
            raise LimiteSolicitacoesAnonimasError(
                TEXTO_LIMITE_SOLICITACOES_ANONIMAS
            )


class RegistroLocalTicketsBusca:
    """Registro local compacto: guarda apenas CTEs com ticket confirmado."""

    CABECALHO = ("CTE", "Ticket")

    def __init__(self, caminho: Path = ARQUIVO_REGISTRO_TICKETS_BUSCA) -> None:
        self.caminho = Path(caminho)
        self.caminho.parent.mkdir(parents=True, exist_ok=True)
        self._dados: dict[str, set[str]] = {}
        self._lock = Lock()
        self._carregar_txt()
        self._gravar_arquivo()

    def _carregar_txt(self) -> None:
        if not self.caminho.is_file() or self.caminho.stat().st_size == 0:
            return
        with self.caminho.open("r", encoding="utf-8-sig", newline="") as arquivo:
            leitor = csv.DictReader(arquivo, delimiter="\t")
            campos = leitor.fieldnames or []
            if "CTE" not in campos:
                return
            coluna_ticket = next(
                (nome for nome in ("Ticket", "Ticket ID") if nome in campos),
                None,
            )
            if coluna_ticket is None:
                return
            tem_status_legado = "Status do ticket" in campos
            for linha in leitor:
                cte = str(linha.get("CTE") or "").strip()
                ticket_id = str(linha.get(coluna_ticket) or "").strip()
                status = str(linha.get("Status do ticket") or "").strip()
                if (
                    not cte
                    or (
                        tem_status_legado
                        and status not in {"CRIADO", "EXISTENTE_NO_PORTAL"}
                    )
                ):
                    continue
                if not ticket_id:
                    continue
                self._dados.setdefault(cte, set()).add(ticket_id)

    def _gravar_arquivo(self) -> None:
        temporario = self.caminho.with_suffix(self.caminho.suffix + ".tmp")
        with temporario.open("w", encoding="utf-8", newline="") as arquivo:
            escritor = csv.writer(
                arquivo,
                delimiter="\t",
                lineterminator="\n",
                quoting=csv.QUOTE_MINIMAL,
            )
            escritor.writerow(self.CABECALHO)
            escritor.writerows(
                (cte, ticket_id)
                for cte, tickets in self._dados.items()
                for ticket_id in sorted(tickets)
            )
        temporario.replace(self.caminho)

    def obter(self, cte: str) -> dict[str, object] | None:
        with self._lock:
            ticket_ids = sorted(
                ticket
                for ticket in self._dados.get(str(cte).strip(), set())
                if ticket
            )
        return (
            {"ticket_id": ticket_ids[0], "ticket_ids": ticket_ids}
            if ticket_ids
            else None
        )

    def listar_ctes(self) -> set[str]:
        with self._lock:
            return set(self._dados)

    def listar_registros(self) -> list[tuple[str, str]]:
        with self._lock:
            return [
                (cte, ticket_id)
                for cte, ticket_ids in self._dados.items()
                for ticket_id in sorted(ticket_ids)
                if ticket_id
            ]

    def registrar(self, cte: str, ticket_id: str) -> None:
        cte = str(cte).strip()
        ticket_id = str(ticket_id).strip()
        if not cte or not ticket_id:
            return
        with self._lock:
            self._dados.setdefault(cte, set()).add(ticket_id)
            self._gravar_arquivo()


class RegistroPesquisasTickets:
    """Registra CTEs que já apareceram na pesquisa do Painel Chamados."""

    CABECALHO = ("CTE", "Ticket")

    def __init__(
        self,
        caminho: Path = ARQUIVO_REGISTRO_PESQUISAS_TICKETS_BUSCA,
    ) -> None:
        self.caminho = Path(caminho)
        self.caminho.parent.mkdir(parents=True, exist_ok=True)
        self._dados: dict[str, set[str]] = {}
        self._lock = Lock()
        self._carregar()
        if not self.caminho.exists():
            self._gravar()

    def _carregar(self) -> None:
        if not self.caminho.is_file() or self.caminho.stat().st_size == 0:
            return
        with self.caminho.open("r", encoding="utf-8-sig", newline="") as arquivo:
            leitor = csv.DictReader(arquivo, delimiter="\t")
            for linha in leitor:
                cte = str(linha.get("CTE") or "").strip()
                ticket = str(linha.get("Ticket") or "").strip()
                if cte:
                    self._dados.setdefault(cte, set())
                    if ticket:
                        self._dados[cte].add(ticket)

    def _gravar(self) -> None:
        temporario = self.caminho.with_suffix(self.caminho.suffix + ".tmp")
        with temporario.open("w", encoding="utf-8", newline="") as arquivo:
            escritor = csv.writer(
                arquivo,
                delimiter="\t",
                lineterminator="\n",
                quoting=csv.QUOTE_MINIMAL,
            )
            escritor.writerow(self.CABECALHO)
            for cte, tickets in sorted(self._dados.items()):
                if tickets:
                    escritor.writerows((cte, ticket) for ticket in sorted(tickets))
                else:
                    escritor.writerow((cte, ""))
        temporario.replace(self.caminho)

    def registrar_encontrado(self, cte: str, ticket_ids: list[str]) -> None:
        cte = str(cte).strip()
        if not cte:
            return
        tickets = {
            str(ticket).strip()
            for ticket in ticket_ids
            if str(ticket).strip()
        }
        with self._lock:
            existentes = self._dados.setdefault(cte, set())
            anteriores = len(existentes)
            existentes.update(tickets)
            if len(existentes) != anteriores or (not tickets and anteriores == 0):
                self._gravar()

    def obter(self, cte: str) -> list[str] | None:
        with self._lock:
            if cte not in self._dados:
                return None
            return sorted(self._dados[cte])


class RegistroCliquesSemTicketId:
    """Registra CTEs enviados pelo botão Enviar sem ID de ticket capturado."""

    CABECALHO = ("CTE",)

    def __init__(
        self,
        caminho: Path = ARQUIVO_REGISTRO_CRIACOES_SEM_ID_TICKETS_BUSCA,
    ) -> None:
        self.caminho = Path(caminho)
        self.caminho.parent.mkdir(parents=True, exist_ok=True)
        self._ctes: set[str] = set()
        self._ctes_normalizados: set[str] = set()
        self._lock = Lock()
        self._carregar()
        if not self.caminho.exists():
            self._gravar()

    def _carregar(self) -> None:
        if not self.caminho.is_file():
            return
        with self.caminho.open("r", encoding="utf-8-sig", newline="") as arquivo:
            leitor = csv.DictReader(arquivo, delimiter="\t")
            for linha in leitor:
                cte = str(linha.get("CTE") or "").strip()
                if cte:
                    self._ctes.add(cte)
                    chave = re.sub(r"\D", "", cte)
                    if chave:
                        self._ctes_normalizados.add(chave)

    def _gravar(self) -> None:
        temporario = self.caminho.with_suffix(self.caminho.suffix + ".tmp")
        with temporario.open("w", encoding="utf-8", newline="") as arquivo:
            escritor = csv.writer(
                arquivo,
                delimiter="\t",
                lineterminator="\n",
                quoting=csv.QUOTE_MINIMAL,
            )
            escritor.writerow(self.CABECALHO)
            escritor.writerows((cte,) for cte in sorted(self._ctes))
        temporario.replace(self.caminho)

    def registrar(self, cte: str) -> None:
        cte = str(cte).strip()
        if not cte:
            return
        with self._lock:
            if cte in self._ctes:
                return
            self._ctes.add(cte)
            chave = re.sub(r"\D", "", cte)
            if chave:
                self._ctes_normalizados.add(chave)
            self._gravar()

    def remover(self, cte: object) -> None:
        chave = re.sub(r"\D", "", str(cte or ""))
        if not chave:
            return
        with self._lock:
            removidos = {
                valor
                for valor in self._ctes
                if re.sub(r"\D", "", valor) == chave
            }
            if not removidos:
                return
            self._ctes.difference_update(removidos)
            self._ctes_normalizados.discard(chave)
            self._gravar()

    def contem(self, cte: object) -> bool:
        chave = re.sub(r"\D", "", str(cte or ""))
        with self._lock:
            return bool(chave) and chave in self._ctes_normalizados

    def listar_ctes(self) -> set[str]:
        with self._lock:
            return set(self._ctes_normalizados)


class RegistroCTEsSemUnidade:
    """Guarda CTEs cuja franquia não existe nas opções apresentadas pelo Portal."""

    def __init__(
        self,
        caminho: Path = ARQUIVO_REGISTRO_CTES_SEM_UNIDADE_BUSCA,
    ) -> None:
        self.caminho = Path(caminho)
        self.caminho.parent.mkdir(parents=True, exist_ok=True)
        self._ctes: set[str] = set()
        self._lock = Lock()
        self._carregar()
        if not self.caminho.exists():
            self._gravar()

    @staticmethod
    def _normalizar_cte(cte: object) -> str:
        return re.sub(r"\D", "", str(cte or ""))

    def _carregar(self) -> None:
        if not self.caminho.is_file():
            return
        with self.caminho.open("r", encoding="utf-8-sig") as arquivo:
            for linha in arquivo:
                valor = linha.strip()
                if not valor or valor.upper() in {"CTE", "CÓDIGO CTE"}:
                    continue
                cte = self._normalizar_cte(valor.split("\t", maxsplit=1)[0])
                if cte:
                    self._ctes.add(cte)

    def _gravar(self) -> None:
        temporario = self.caminho.with_suffix(self.caminho.suffix + ".tmp")
        with temporario.open("w", encoding="utf-8", newline="") as arquivo:
            arquivo.write("CTE\n")
            for cte in sorted(self._ctes):
                arquivo.write(f"{cte}\n")
        temporario.replace(self.caminho)

    def listar(self) -> set[str]:
        with self._lock:
            return set(self._ctes)

    def contem(self, cte: object) -> bool:
        chave = self._normalizar_cte(cte)
        with self._lock:
            return chave in self._ctes

    def registrar(self, cte: object) -> None:
        chave = self._normalizar_cte(cte)
        if not chave:
            return
        with self._lock:
            if chave in self._ctes:
                return
            self._ctes.add(chave)
            self._gravar()


class RegistroObservacoesFraction:
    """Guarda somente os pares CTE/ticket cuja observação foi confirmada."""

    CABECALHO = ("CTE", "Ticket")

    def __init__(
        self,
        caminho: Path = ARQUIVO_REGISTRO_OBSERVACOES_TICKETS_BUSCA,
    ) -> None:
        self.caminho = Path(caminho)
        self.caminho.parent.mkdir(parents=True, exist_ok=True)
        self._pares: set[tuple[str, str]] = set()
        self._lock = Lock()
        self._carregar()
        if not self.caminho.exists():
            self._gravar()

    def _carregar(self) -> None:
        if not self.caminho.is_file() or self.caminho.stat().st_size == 0:
            return
        with self.caminho.open("r", encoding="utf-8-sig", newline="") as arquivo:
            leitor = csv.DictReader(arquivo, delimiter="\t")
            for linha in leitor:
                cte = str(linha.get("CTE") or "").strip()
                ticket = str(linha.get("Ticket") or "").strip()
                if cte and ticket:
                    self._pares.add((cte, ticket))

    def _gravar(self) -> None:
        temporario = self.caminho.with_suffix(self.caminho.suffix + ".tmp")
        with temporario.open("w", encoding="utf-8", newline="") as arquivo:
            escritor = csv.writer(
                arquivo,
                delimiter="\t",
                lineterminator="\n",
                quoting=csv.QUOTE_MINIMAL,
            )
            escritor.writerow(self.CABECALHO)
            escritor.writerows(sorted(self._pares))
        temporario.replace(self.caminho)

    def contem(self, cte: str, ticket: str) -> bool:
        with self._lock:
            return (str(cte).strip(), str(ticket).strip()) in self._pares

    def registrar(self, cte: str, ticket: str) -> None:
        par = (str(cte).strip(), str(ticket).strip())
        if not all(par):
            return
        with self._lock:
            if par in self._pares:
                return
            self._pares.add(par)
            self._gravar()


def _normalizar(valor: object) -> str:
    texto = unicodedata.normalize("NFKD", str(valor).strip())
    texto = "".join(
        caractere for caractere in texto if not unicodedata.combining(caractere)
    )
    return " ".join(texto.upper().split())


def _normalizar_coluna_texto(valores: pd.Series) -> pd.Series:
    """Normaliza uma coluna em lote, sem chamar Python para cada célula."""
    return (
        valores.astype("string")
        .str.normalize("NFKD")
        .str.encode("ascii", errors="ignore")
        .str.decode("ascii")
        .str.upper()
        .str.split()
        .str.join(" ")
    )


def _destino_para_pesquisa_portal(destino: str) -> str:
    """Troca cada sigla LM por HB para consultar o catálogo do Portal."""
    destino = str(destino).strip()
    if destino.lower() in {"", "nan", "none", "<na>"}:
        return ""
    return re.sub(
        r"\bLM\b",
        "HB",
        destino,
        flags=re.IGNORECASE,
    )


def carregar_planilha_abertura_busca(arquivo) -> pd.DataFrame:
    """Lê apenas as colunas usadas, detectando cabeçalho nas duas primeiras linhas."""
    if isinstance(arquivo, (str, Path)):
        caminho = Path(arquivo)
        if not caminho.is_file():
            raise FileNotFoundError(f"Planilha não encontrada: {caminho}")
        fonte = caminho
    else:
        fonte = arquivo

    if hasattr(fonte, "seek"):
        fonte.seek(0)
    workbook = load_workbook(fonte, read_only=True, data_only=True)
    try:
        planilha = workbook.active
        # Alguns relatórios do Fraction declaram no XML uma dimensão A1:A1,
        # apesar de conterem dezenas de colunas. Recalcula a leitura em modo
        # streaming sem confiar nessa dimensão do arquivo.
        planilha.reset_dimensions()
        linha_cabecalho = None
        colunas_normalizadas: dict[str, str] = {}
        for indice in (1, 2):
            valores = next(
                planilha.iter_rows(
                    min_row=indice,
                    max_row=indice,
                    values_only=True,
                ),
                (),
            )
            mapeadas = {
                _normalizar(valor): str(valor).strip()
                for valor in valores
                if valor is not None and str(valor).strip()
            }
            if any(alias in mapeadas for alias in ("CODIGO", "CODIGO CTE", "CTE")):
                linha_cabecalho = indice - 1
                colunas_normalizadas = mapeadas
                break
    finally:
        workbook.close()

    if linha_cabecalho is None:
        raise ValueError(
            "Não encontrei uma coluna Código/Codigo, Código CTE ou CTE "
            "nas duas primeiras linhas da planilha."
        )

    aliases = {
        "Código CTE": ("CODIGO CTE", "CODIGO", "CTE"),
        "UF": ("UF",),
        "Cidade": ("CIDADE",),
        "Destino": ("DESTINO",),
        "Volume": ("VOLUME", "VOLUMES", "VOLUMES RECEBIDOS"),
        "Status": ("STATUS",),
        "Dt Evento": ("DT EVENTO",),
        "ShipmentId": ("SHIPMENTID", "SHIPMENT ID"),
        "Descricao": ("DESCRICAO",),
        "Nota Fiscal": ("NOTA FISCAL", "NF"),
        "Pedido": ("PEDIDO",),
        "Unidade Atual": (
            "UNIDADE ATUAL",
            "HIST. ULTIMO PONTO",
            "HIST ULTIMO PONTO",
        ),
    }
    colunas_encontradas = {
        nome_padrao: next(
            (
                colunas_normalizadas[alias]
                for alias in nomes_alias
                if alias in colunas_normalizadas
            ),
            None,
        )
        for nome_padrao, nomes_alias in aliases.items()
    }
    faltantes = [
        nome_padrao
        for nome_padrao, coluna_real in colunas_encontradas.items()
        if coluna_real is None and nome_padrao in COLUNAS_OBRIGATORIAS
    ]
    if faltantes:
        raise ValueError(
            "A planilha precisa conter as colunas: "
            + ", ".join(COLUNAS_OBRIGATORIAS)
            + f". Colunas ausentes: {', '.join(faltantes)}."
        )
    colunas_lidas = {
        _normalizar(coluna_real)
        for coluna_real in colunas_encontradas.values()
        if coluna_real is not None
    }
    if hasattr(fonte, "seek"):
        fonte.seek(0)
    tabela = pd.read_excel(
        fonte,
        header=linha_cabecalho,
        usecols=lambda coluna: _normalizar(coluna) in colunas_lidas,
        dtype=str,
        keep_default_na=False,
        engine="openpyxl",
    )
    tabela = tabela.rename(
        columns={
            coluna_real: nome_padrao
            for nome_padrao, coluna_real in colunas_encontradas.items()
            if coluna_real is not None
        }
    )
    tabela = tabela.loc[
        tabela["Código CTE"].astype(str).str.strip().ne("")
    ].reset_index(drop=True)
    for coluna_opcional in (
        "Nota Fiscal",
        "Pedido",
        "Cidade",
        "Unidade Atual",
    ):
        if coluna_opcional not in tabela:
            tabela[coluna_opcional] = ""
    return tabela


_ler_planilha = carregar_planilha_abertura_busca


def _preparar_fila_elegivel(
    tabela: pd.DataFrame,
    *,
    hoje: date | datetime | None = None,
    ctes_forcados: set[str] | None = None,
) -> pd.DataFrame:
    agora = pd.Timestamp(hoje or datetime.now())
    fila = tabela.copy()
    fila["Código CTE"] = fila["Código CTE"].fillna("").astype(str).str.strip()
    fila["_chave_cte"] = fila["Código CTE"].str.replace(r"\D", "", regex=True)
    fila["Status normalizado"] = _normalizar_coluna_texto(fila["Status"])
    if "Descricao" in fila:
        descricao_normalizada = _normalizar_coluna_texto(fila["Descricao"])
    else:
        descricao_normalizada = pd.Series("", index=fila.index, dtype="string")
    uf_normalizada = _normalizar_coluna_texto(fila["UF"]).str.strip()
    fila["Limite UF (dias)"] = uf_normalizada.map(LIMITES_DIAS_POR_UF)
    fila["Dt Evento normalizada"] = pd.to_datetime(
        fila["Dt Evento"],
        dayfirst=True,
        errors="coerce",
    )
    # O dia do evento conta como dia zero. A contagem sobe na virada do dia;
    # o prazo só vence depois de terminar o último dia do limite.
    dias_desde_o_evento = (
        agora.normalize() - fila["Dt Evento normalizada"].dt.normalize()
    )
    fila["Dias sem movimentação"] = (
        dias_desde_o_evento.dt.days
        .where(fila["Dt Evento normalizada"].notna())
        .astype("Int64")
    )
    status_reconhecido = fila["Status normalizado"].isin(
        REGRAS_ELEGIBILIDADE_STATUS
    )
    substatus_ok = pd.Series(False, index=fila.index, dtype=bool)
    for status, substatus_permitidos in REGRAS_ELEGIBILIDADE_STATUS.items():
        linhas_status = fila["Status normalizado"].eq(status)
        if substatus_permitidos is None:
            substatus_ok.loc[linhas_status] = True
        else:
            valores_permitidos = {
                _normalizar(valor) for valor in substatus_permitidos
            }
            substatus_ok.loc[linhas_status] = descricao_normalizada.loc[
                linhas_status
            ].isin(valores_permitidos)
    status_ok = status_reconhecido & substatus_ok
    limite_ok = fila["Limite UF (dias)"].notna()
    data_ok = fila["Dias sem movimentação"].notna()
    prazo_ok = fila["Dias sem movimentação"].gt(
        fila["Limite UF (dias)"]
    ).fillna(False)
    chaves_forcadas = ctes_forcados or set()
    solicitada_forcada = fila["_chave_cte"].isin(chaves_forcadas)
    fila["Abertura forçada"] = (
        solicitada_forcada & status_ok & limite_ok & data_ok & ~prazo_ok
    )
    fila["Elegível"] = status_ok & limite_ok & data_ok & (
        prazo_ok | fila["Abertura forçada"]
    )

    motivos = pd.Series("Não elegível: dentro do prazo", index=fila.index)
    motivos.loc[~data_ok] = "Não elegível: Dt Evento inválida"
    motivos.loc[~limite_ok] = "Não elegível: UF sem limite cadastrado"
    motivos.loc[~status_reconhecido] = "Não elegível: status"
    motivos.loc[status_reconhecido & ~substatus_ok] = (
        "Não elegível: substatus"
    )
    motivos.loc[fila["Elegível"]] = "Elegível para solicitação"
    motivos.loc[fila["Abertura forçada"]] = "Elegível para solicitação (forçada)"
    fila["Resultado"] = motivos
    fila["Resultado do preenchimento"] = fila["Elegível"].map(
        {
            True: "Aguardando envio",
            False: "Não enviado: pedido inelegível",
        }
    )
    fila["Ticket ID"] = ""
    fila["Resultado do ticket"] = fila["Elegível"].map(
        {True: "Aguardando criação", False: "Não elegível"}
    )
    fila["Observação Fraction"] = fila["Elegível"].map(
        {True: "Aguardando ticket", False: "Não aplicável"}
    )
    # Prioriza a gravidade pelo número de dias além do limite definido para
    # a UF. Em caso de empate, vem primeiro o pedido sem movimentação há mais
    # tempo e, depois, o evento com horário mais antigo.
    fila["_dias_alem_limite"] = (
        fila["Dias sem movimentação"] - fila["Limite UF (dias)"]
    )
    fila = fila.sort_values(
        [
            "Elegível",
            "_dias_alem_limite",
            "Dias sem movimentação",
            "Dt Evento normalizada",
        ],
        ascending=[False, False, False, True],
        na_position="last",
        kind="stable",
    )
    # Uma remessa só pode gerar uma solicitação. A ordenação mantém primeiro
    # a linha elegível mais grave caso o arquivo repita o mesmo CTE.
    fila = fila.drop_duplicates(subset=["_chave_cte"], keep="first")
    return fila.drop(columns=["_dias_alem_limite", "_chave_cte"])


def _salvar_relatorio_resultados(
    tabela: pd.DataFrame,
    caminho: Path | None = None,
) -> Path:
    if caminho is None:
        pasta = RESULTADOS_TICKETS_BUSCA
        pasta.mkdir(parents=True, exist_ok=True)
        caminho = pasta / f"tickets_busca_{datetime.now():%Y%m%d_%H%M%S}.xlsx"
        base = caminho
        sequencia = 2
        while caminho.exists():
            caminho = base.with_name(
                f"{base.stem}_{sequencia}{base.suffix}"
            )
            sequencia += 1
    colunas = [
        coluna
        for coluna in (
            "Código CTE",
            "Nota Fiscal",
            "Pedido",
            "Status",
            "UF",
            "Cidade",
            "Destino",
            "Unidade Atual",
            "Volume",
            "Dt Evento",
            "Dias sem movimentação",
            "Limite UF (dias)",
            "Ticket ID",
        )
        if coluna in tabela
    ]
    # O arquivo de resultados deve listar somente tickets efetivamente
    # confirmados nesta execução. Elegibilidade ou clique enviado, sem ID,
    # não confirmam que o Portal criou a solicitação.
    status_ticket = (
        tabela["Resultado do ticket"].fillna("").astype(str).str.strip()
        if "Resultado do ticket" in tabela
        else pd.Series("", index=tabela.index)
    )
    ticket_id = (
        tabela["Ticket ID"].fillna("").astype(str).str.strip()
        if "Ticket ID" in tabela
        else pd.Series("", index=tabela.index)
    )
    tickets_abertos_na_execucao = status_ticket.eq("Criado") & ticket_id.ne("")
    if "Elegível" in tabela:
        elegibilidade = tabela["Elegível"].fillna(False)
        reprocessamento_sem_id = tabela.get(
            "_Reprocessar clique sem ID",
            pd.Series(False, index=tabela.index),
        ).fillna(False)
        tickets_abertos_na_execucao &= elegibilidade | reprocessamento_sem_id
    fila_elegivel = tabela.loc[tickets_abertos_na_execucao, colunas]
    temporario = caminho.with_name(f".{caminho.stem}.tmp.xlsx")
    with pd.ExcelWriter(temporario, engine="openpyxl") as escritor:
        fila_elegivel.to_excel(escritor, sheet_name="Fila de tickets", index=False)
    temporario.replace(caminho)
    return caminho


def _atualizar_planilha_tickets_abertos_decathlon(
    tabela: pd.DataFrame,
    registro: RegistroLocalTicketsBusca,
    log: Callable[[str], None],
) -> Path | None:
    """Atualiza o histórico Decathlon com a base principal e o painel de tickets."""
    caminho = PLANILHA_TICKETS_ABERTOS_DECATHLON
    caminho.parent.mkdir(parents=True, exist_ok=True)

    def chave_cte(valor: object) -> str:
        return re.sub(r"\D", "", str(valor or ""))

    def texto_presente(valor: object) -> bool:
        return str(valor or "").strip().lower() not in {"", "nan", "none", "<na>"}

    base_principal: dict[str, dict[str, object]] = {}
    caminho_base_principal = BASE_DECATHLON / "base_decathlon.xlsx"
    if caminho_base_principal.is_file():
        try:
            dados_base = pd.read_excel(
                caminho_base_principal,
                header=1,
                dtype=str,
                keep_default_na=False,
                engine="openpyxl",
            )
            colunas_base = {_normalizar(coluna): coluna for coluna in dados_base.columns}
            coluna_cte = next(
                (
                    colunas_base[nome]
                    for nome in ("CODIGO", "CODIGO CTE", "CTE")
                    if nome in colunas_base
                ),
                None,
            )
            coluna_nf = next(
                (
                    colunas_base[nome]
                    for nome in ("NOTA FISCAL", "NF")
                    if nome in colunas_base
                ),
                None,
            )
            coluna_pedido = colunas_base.get("PEDIDO")
            coluna_unidade_atual = colunas_base.get("UNIDADE ATUAL")
            if coluna_cte:
                for linha_base in dados_base.to_dict(orient="records"):
                    chave = chave_cte(linha_base.get(coluna_cte))
                    if chave:
                        base_principal.setdefault(
                            chave,
                            {
                                "Nota Fiscal": linha_base.get(coluna_nf, "")
                                if coluna_nf else "",
                                "Pedido": linha_base.get(coluna_pedido, "")
                                if coluna_pedido else "",
                                "Unidade Atual (base atual)": linha_base.get(
                                    coluna_unidade_atual, ""
                                ) if coluna_unidade_atual else "",
                            },
                        )
            else:
                log(
                    "A base principal Decathlon não tem uma coluna de CTE reconhecida; "
                    "não foi possível completar Nota Fiscal e Pedido."
                )
        except Exception as erro:
            log(
                "Não consegui consultar a base principal Decathlon para completar "
                f"Nota Fiscal e Pedido: {type(erro).__name__}: {erro}"
            )

    tickets_gerais: dict[tuple[str, str], dict[str, object]] = {}
    ticket_por_cte: dict[str, dict[str, object]] = {}
    if PLANILHA_TICKETS_ABERTOS_GERAL.is_file():
        try:
            tabela_geral = pd.read_excel(
                PLANILHA_TICKETS_ABERTOS_GERAL,
                sheet_name="Tickets abertos",
                dtype=object,
                keep_default_na=False,
                engine="openpyxl",
            )
            for linha_geral in tabela_geral.to_dict(orient="records"):
                chave = chave_cte(linha_geral.get("Número da Remessa"))
                if not chave:
                    continue
                id_ticket_geral = str(linha_geral.get("ID") or "").strip().lstrip("#")
                if id_ticket_geral:
                    tickets_gerais[(chave, id_ticket_geral)] = linha_geral
                ticket_por_cte.setdefault(chave, linha_geral)
            log(
                f"Consultados {len(tabela_geral)} ticket(s) em tickets_abertos_geral.xlsx "
                "para sincronizar data de criação, atualização e status."
            )
        except Exception as erro:
            log(
                "Não consegui consultar tickets_abertos_geral.xlsx: "
                f"{type(erro).__name__}: {erro}"
            )

    historico_existente: dict[tuple[str, str], dict[str, object]] = {}
    if caminho.is_file():
        try:
            planilha_existente = pd.read_excel(
                caminho,
                sheet_name="Tickets abertos",
                dtype=object,
                keep_default_na=False,
                engine="openpyxl",
            )
            for linha in planilha_existente.to_dict(orient="records"):
                chave = chave_cte(linha.get("Código CTE"))
                ticket_id = str(linha.get("Ticket ID") or "").strip()
                if chave and ticket_id:
                    historico_existente[(chave, ticket_id)] = linha
        except Exception as erro:
            log(
                "Não consegui ler a planilha consolidada de tickets; ela foi "
                f"mantida sem alteração: {type(erro).__name__}: {erro}"
            )
            return caminho

    dados_atuais: dict[str, dict[str, object]] = {}
    if "Código CTE" in tabela:
        for linha in tabela.to_dict(orient="records"):
            chave = chave_cte(linha.get("Código CTE"))
            if chave:
                dados_atuais.setdefault(chave, linha)

    hoje = pd.Timestamp(date.today())
    linhas_saida: list[dict[str, object]] = []
    for cte, ticket_id in sorted(registro.listar_registros()):
        chave = chave_cte(cte)
        ticket = str(ticket_id).strip()
        if not chave or not ticket:
            continue

        linha_atual = dados_atuais.get(chave)
        linha_anterior = historico_existente.get((chave, ticket), {})
        if linha_anterior:
            linha_saida = {
                coluna: (
                    linha_anterior.get("Status", "")
                    if coluna == "Status da remessa"
                    else (
                        ""
                        if coluna == "Status"
                        and "Status da remessa" not in linha_anterior
                        else linha_anterior.get(coluna, "")
                    )
                )
                for coluna in (*COLUNAS_TICKETS_ABERTOS[:13], *COLUNAS_TICKETS_ABERTOS[16:])
            }
        else:
            linha_saida = {
                coluna: (
                    (linha_atual or {}).get("Status", "")
                    if coluna == "Status da remessa"
                    else (linha_atual or {}).get(coluna, "")
                )
                for coluna in COLUNAS_TICKETS_ABERTOS[:12]
            }
            linha_saida["Ticket ID"] = ticket

        linha_saida["Código CTE"] = str(cte).strip()
        linha_saida["Ticket ID"] = ticket
        linha_saida["Tipo do ticket"] = "Busca"
        dados_principal = base_principal.get(chave, {})
        for coluna in ("Nota Fiscal", "Pedido"):
            if not texto_presente(linha_saida.get(coluna)) and texto_presente(
                dados_principal.get(coluna)
            ):
                linha_saida[coluna] = dados_principal[coluna]
        linha_saida["Unidade Atual (base atual)"] = dados_principal.get(
            "Unidade Atual (base atual)", ""
        )
        if linha_atual:
            linha_saida["Status da remessa"] = linha_atual.get("Status", "")
            linha_saida["Status atual"] = linha_atual.get("Status", "")
            evento_atual = linha_atual.get("Dt Evento", "")
            linha_saida["Dt Evento atual"] = evento_atual
            data_evento = pd.to_datetime(
                evento_atual,
                dayfirst=True,
                errors="coerce",
            )
            linha_saida["Dias sem movimentar atuais"] = (
                int((hoje - data_evento.normalize()).days)
                if not pd.isna(data_evento)
                else ""
            )
        else:
            linha_saida["Status atual"] = linha_anterior.get("Status atual", "")
            linha_saida["Dt Evento atual"] = linha_anterior.get(
                "Dt Evento atual", ""
            )
            linha_saida["Dias sem movimentar atuais"] = linha_anterior.get(
                "Dias sem movimentar atuais", ""
            )
        linha_ticket_geral = tickets_gerais.get((chave, ticket)) or ticket_por_cte.get(chave)
        if linha_ticket_geral:
            for coluna in ("Data da criação", "Data da atualização", "Status"):
                valor = linha_ticket_geral.get(coluna, "")
                if texto_presente(valor):
                    linha_saida[coluna] = valor
        linhas_saida.append(linha_saida)

    consolidado = pd.DataFrame(
        linhas_saida,
        columns=COLUNAS_TICKETS_ABERTOS,
    )
    # O arquivo é compartilhado com outros fluxos. Ao atualizar as buscas,
    # conserva tickets de tipos diferentes já registrados na mesma planilha.
    linhas_outros_tipos = [
        linha
        for linha in historico_existente.values()
        if str(linha.get("Tipo do ticket") or "Busca").strip() != "Busca"
    ]
    if linhas_outros_tipos:
        consolidado = pd.concat(
            [
                consolidado,
                pd.DataFrame(linhas_outros_tipos).reindex(
                    columns=COLUNAS_TICKETS_ABERTOS,
                    fill_value="",
                ),
            ],
            ignore_index=True,
        )
    temporario = caminho.with_name(f".{caminho.stem}.tmp.xlsx")
    try:
        with pd.ExcelWriter(temporario, engine="openpyxl") as escritor:
            consolidado.to_excel(
                escritor,
                sheet_name="Tickets abertos",
                index=False,
            )
        temporario.replace(caminho)
    except Exception as erro:
        temporario.unlink(missing_ok=True)
        log(
            "Não consegui atualizar a planilha consolidada de tickets: "
            f"{type(erro).__name__}: {erro}"
        )
        return caminho

    log(
        f"Planilha consolidada atualizada: {len(consolidado)} ticket(s), "
        f"em {caminho}. Nota Fiscal e Pedido foram completados pela base principal, "
        "e data de criação, atualização e status foram sincronizados com "
        "tickets_abertos_geral.xlsx."
    )
    return caminho


def _criar_caminho_relatorio_sem_unidade() -> Path:
    pasta = RESULTADOS_TICKETS_BUSCA
    pasta.mkdir(parents=True, exist_ok=True)
    base = pasta / f"pedidos_sem_unidade_{datetime.now():%Y%m%d_%H%M%S}.xlsx"
    caminho = base
    sequencia = 2
    while caminho.exists():
        caminho = base.with_name(f"{base.stem}_{sequencia}{base.suffix}")
        sequencia += 1
    return caminho


def _salvar_relatorio_sem_unidade(
    tabela: pd.DataFrame,
    caminho: Path,
) -> Path | None:
    status = (
        tabela["Resultado do ticket"].fillna("").astype(str).str.strip()
        if "Resultado do ticket" in tabela
        else pd.Series("", index=tabela.index)
    )
    sem_unidade = status.isin(
        {
            "Sem unidade encontrada",
            "Ignorado: sem unidade encontrada em execução anterior",
        }
    )
    if not sem_unidade.any():
        return None

    colunas = [
        coluna
        for coluna in (
            "Código CTE",
            "Nota Fiscal",
            "Pedido",
            "Status",
            "UF",
            "Cidade",
            "Destino",
            "Unidade Atual",
            "Volume",
            "Dt Evento",
            "Dias sem movimentação",
            "Limite UF (dias)",
            "Resultado do preenchimento",
        )
        if coluna in tabela
    ]
    relatorio = tabela.loc[sem_unidade, colunas].rename(
        columns={"Resultado do preenchimento": "Motivo"}
    )
    temporario = caminho.with_name(f".{caminho.stem}.tmp.xlsx")
    with pd.ExcelWriter(temporario, engine="openpyxl") as escritor:
        relatorio.to_excel(
            escritor,
            sheet_name="Sem unidade",
            index=False,
        )
    temporario.replace(caminho)
    return caminho


def _aguardar_elemento_unico(locator, descricao: str, timeout: int = 60_000):
    """Espera o elemento e falha claramente se o seletor for ambíguo."""
    locator.wait_for(state="visible", timeout=timeout)
    quantidade = locator.count()
    if quantidade != 1:
        raise RuntimeError(
            f"Esperava um único elemento para {descricao}, mas encontrei "
            f"{quantidade}."
        )
    return locator


def _clicar_fora_do_campo(page, descricao: str, log: Callable[[str], None]) -> None:
    """Tira o foco do campo para o Portal processar o valor preenchido."""
    _verificar_limite_solicitacoes(page)
    titulo_formulario = page.get_by_role(
        "heading",
        name="Enviar uma solicitação",
        exact=True,
    )
    _aguardar_elemento_unico(
        titulo_formulario,
        "título do formulário para confirmar o preenchimento",
        timeout=15_000,
    )
    titulo_formulario.click(timeout=15_000)
    log(f"Clique fora do campo '{descricao}' para confirmar o valor.")


def _preencher_editor_solicitacao(
    page,
    texto: str,
    log: Callable[[str], None],
) -> None:
    """Preenche o editor rico sem ficar preso a um único seletor acessível."""
    editor_acessivel = page.get_by_role(
        "textbox",
        name="Editor editing area: main.",
        exact=True,
    )
    try:
        editor_acessivel.wait_for(state="visible", timeout=2_500)
        _aguardar_elemento_unico(
            editor_acessivel,
            "editor da solicitação",
            timeout=2_500,
        )
        editor_acessivel.fill(texto, timeout=15_000)
        return
    except PlaywrightTimeoutError:
        log("Editor não apareceu como textbox da página; procurando o iframe do editor.")

    # Algumas versões do Zendesk expõem o editor como contenteditable sem
    # atribuir o nome acessível esperado. Procura primeiro na página principal.
    seletores_editor = ('[contenteditable="true"]',)
    for seletor in seletores_editor:
        try:
            candidatos = page.locator(seletor)
            quantidade = candidatos.count()
            for indice in range(quantidade):
                candidato = candidatos.nth(indice)
                if candidato.is_visible(timeout=1_000):
                    candidato.fill(texto, timeout=5_000)
                    log(f"Editor da solicitação preenchido pelo seletor {seletor}.")
                    return
        except Exception:
            continue

    # O editor pode estar dentro de um iframe cujo title muda por idioma/versão.
    for frame in page.frames:
        if frame == page.main_frame:
            continue
        for seletor in ('body[contenteditable="true"]', '[contenteditable="true"]'):
            try:
                candidatos = frame.locator(seletor)
                quantidade = candidatos.count()
                for indice in range(quantidade):
                    candidato = candidatos.nth(indice)
                    if candidato.is_visible(timeout=1_000):
                        candidato.fill(texto, timeout=5_000)
                        log("Editor da solicitação preenchido dentro de um iframe.")
                        return
            except Exception:
                continue

    raise RuntimeError(
        "Não localizei um editor de descrição visível na página nem nos iframes."
    )


def _selecionar_opcao_unica(page, nome: str, valor: str) -> str:
    if nome == "Região":
        uf_normalizada = _normalizar(valor)
        opcao_regiao = OPCOES_REGIAO_POR_UF.get(uf_normalizada)
        if not opcao_regiao:
            opcao_regiao = next(
                (
                    rotulo
                    for rotulo in OPCOES_REGIAO_POR_UF.values()
                    if _normalizar(rotulo) == uf_normalizada
                    or _normalizar(rotulo.rsplit(" - ", 1)[0]) == uf_normalizada
                ),
                None,
            )
        if not opcao_regiao:
            raise ValueError(
                f"UF '{valor}' não tem opção de Região mapeada no portal."
            )
        # O campo acessível é um input oculto; clique no texto visível do
        # gatilho correspondente, como no fluxo mapeado manualmente.
        gatilho_regiao = page.locator('[id="id:3--trigger"]')
        placeholder_regiao = gatilho_regiao.get_by_text(
            "-Selecionar uma opção",
            exact=True,
        )
        if placeholder_regiao.count() == 1:
            try:
                placeholder_regiao.click(timeout=5_000)
            except PlaywrightTimeoutError:
                gatilho_regiao.click(timeout=30_000)
        else:
            gatilho_regiao.click(timeout=30_000)
        opcao = page.get_by_text(opcao_regiao, exact=True)
        try:
            _aguardar_elemento_unico(
                opcao,
                f"Região '{opcao_regiao}'",
                timeout=30_000,
            )
        except PlaywrightTimeoutError as erro:
            raise RuntimeError(
                f"A opção de Região '{opcao_regiao}' não apareceu no menu."
            ) from erro
        opcao.click(timeout=30_000)
        return opcao_regiao
    else:
        campo = page.get_by_role("combobox", name=nome, exact=True)
        _aguardar_elemento_unico(campo, f"campo '{nome}'")
        campo_id = campo.get_attribute("id")
        if campo_id and campo_id.endswith("--input"):
            id_gatilho = campo_id.removesuffix("--input") + "--trigger"
            page.locator(f'[id="{id_gatilho}"]').click(timeout=30_000)
        campo = page.get_by_role("combobox", name=nome, exact=True)
        campo.fill(valor)

    opcoes = page.get_by_role("option")
    try:
        opcoes.first.wait_for(state="visible", timeout=30_000)
    except Exception as erro:
        raise RuntimeError(
            f"Nenhuma opção apareceu para {nome}='{valor}'."
        ) from erro

    valor_busca = _normalizar(valor)
    # Lê as opções em uma única chamada: iterar por índices enquanto o portal
    # atualiza o menu pode deixar referências antigas e travar o preenchimento.
    textos_opcoes = [
        texto.strip()
        for texto in opcoes.all_text_contents()
        if texto.strip()
    ]
    # No catálogo, destinos como "CO PATOS 01" podem aparecer como "CO PATOS".
    valor_sem_numero_final = re.sub(r"\s+\d+$", "", valor_busca)
    encontradas = [
        texto
        for texto in textos_opcoes
        if _normalizar(texto) in {valor_busca, valor_sem_numero_final}
    ]

    if len(encontradas) != 1:
        raise RuntimeError(
            f"Esperava uma única opção para {nome}='{valor}', "
            f"mas encontrei {len(encontradas)}. Opções visíveis: "
            + "; ".join(textos_opcoes)
        )

    texto_selecionado = encontradas[0]
    opcao_final = page.get_by_role(
        "option",
        name=texto_selecionado,
        exact=True,
    )
    _aguardar_elemento_unico(
        opcao_final,
        f"opção de {nome} '{texto_selecionado}'",
    )
    opcao_final.click(timeout=30_000)
    return texto_selecionado


def _verificar_solicitacao_aberta(
    page,
    cte: str,
    timeout_ms: int = PRAZO_VERIFICACAO_TICKET_ABERTO_MS,
) -> dict[str, str] | None:
    mensagem = page.locator("#assuntoMessage")
    mensagem_remessa = page.locator("#numeroDaRemessaMessage")
    prazo_final = time.monotonic() + timeout_ms / 1000

    while True:
        _verificar_limite_solicitacoes(page)
        try:
            if mensagem_remessa.count() == 1 and mensagem_remessa.is_visible():
                texto_remessa = mensagem_remessa.inner_text(timeout=1_000).strip()
                texto_remessa_normalizado = _normalizar(texto_remessa)
                if (
                    "REMESSA" in texto_remessa_normalizado
                    and "EM ROTA" in texto_remessa_normalizado
                ):
                    return {
                        "Ticket ID": "",
                        "Resultado do ticket": "Não criado: remessa em rota",
                        "Resultado do preenchimento": (
                            "Remessa em rota; solicitação ignorada"
                        ),
                        "Observação Fraction": "Não executada: remessa em rota",
                    }
                if "REMESSA ENTREGUE EM" in texto_remessa_normalizado:
                    return {
                        "Ticket ID": "",
                        "Resultado do ticket": "Não criado: remessa entregue",
                        "Resultado do preenchimento": (
                            "Remessa entregue; solicitação ignorada"
                        ),
                        "Observação Fraction": "Não executada: remessa entregue",
                    }

            if mensagem.count() == 1 and mensagem.is_visible():
                texto = mensagem.inner_text(timeout=1_000).strip()
                texto_normalizado = _normalizar(texto)
                if (
                    "JA EXISTE UMA SOLICITACAO EM ABERTO" in texto_normalizado
                    and _normalizar(cte) in texto_normalizado
                ):
                    correspondencia = re.search(r"\(#\s*(\d+)\)", texto)
                    ticket_id = correspondencia.group(1) if correspondencia else ""
                    return {
                        "Ticket ID": ticket_id,
                        "Resultado do ticket": "Já existe solicitação aberta; não criada",
                        "Resultado do preenchimento": (
                            "Solicitação existente identificada; envio ignorado"
                        ),
                        "Observação Fraction": (
                            "Não executada: solicitação já existente"
                        ),
                    }
        except PlaywrightTimeoutError:
            pass

        if time.monotonic() >= prazo_final:
            return None
        page.wait_for_timeout(250)


def _registrar_solicitacao_existente(
    page,
    cte: str,
    destino_portal: str,
    log: Callable[[str], None],
    timeout_ms: int,
) -> dict[str, object] | None:
    existente = _verificar_solicitacao_aberta(
        page,
        cte,
        timeout_ms=timeout_ms,
    )
    if not existente:
        return None

    existente["Destino usado no Portal"] = destino_portal
    if str(existente.get("Resultado do ticket", "")).startswith(
        "Não criado: remessa"
    ):
        log(
            f"CTE {cte}: {existente['Resultado do ticket']}; "
            "seguindo para o próximo sem criar ticket."
        )
        return existente
    existente["Observação Fraction"] = "Não executada: solicitação preexistente"
    log(
        f"CTE {cte}: já existe solicitação aberta "
        f"{existente.get('Ticket ID') or '(ID não capturado)'}; envio ignorado."
    )
    return existente


def _capturar_id_ticket(page) -> str:
    rotulo_id = page.get_by_text("ID", exact=True)
    try:
        rotulo_id.wait_for(state="visible", timeout=10_000)
        if rotulo_id.count() == 1:
            for profundidade in range(1, 13):
                ancestral = rotulo_id.locator(
                    "xpath=" + "/".join([".."] * profundidade)
                )
                try:
                    texto = ancestral.inner_text(timeout=3_000)
                except PlaywrightTimeoutError:
                    continue
                correspondencia = re.search(r"#\s*(\d+)", texto)
                if correspondencia:
                    return correspondencia.group(1)
    except Exception:
        pass

    # Em algumas respostas do Zendesk o rótulo e o número ficam em ramos
    # diferentes do DOM. Nesse caso, procura o par ID #número no texto visível
    # inteiro, sem aceitar outros números da página como Ticket ID.
    try:
        texto_pagina = page.locator("body").inner_text(timeout=5_000)
    except Exception:
        texto_pagina = ""
    correspondencia = re.search(
        r"\bID\s*#\s*(\d{4,})\b",
        texto_pagina,
        flags=re.IGNORECASE,
    )
    if correspondencia:
        return correspondencia.group(1)

    # Fallback alinhado ao elemento mapeado na interface: o número pode
    # aparecer junto do caractere #, mesmo sem o rótulo ID no mesmo bloco.
    marcadores = page.get_by_text("#")
    for indice in range(min(marcadores.count(), 20)):
        try:
            texto = marcadores.nth(indice).inner_text(timeout=2_000)
        except PlaywrightTimeoutError:
            continue
        correspondencia = re.search(r"#\s*(\d+)", texto)
        if correspondencia:
            return correspondencia.group(1)

    raise RuntimeError("A solicitação foi enviada, mas não localizei o ID do ticket.")


def _preencher_solicitacao(
    page,
    linha: pd.Series,
    numero: int,
    log: Callable[[str], None],
    registro: RegistroLocalTicketsBusca,
    registro_cliques_sem_id: RegistroCliquesSemTicketId,
    cliente: str = "Decathlon",
) -> dict[str, object]:
    _verificar_limite_solicitacoes(page)
    cte = str(linha["Código CTE"]).strip()
    uf = str(linha["UF"]).strip()
    destino = str(linha["Destino"]).strip()
    volume = str(linha["Volume"]).strip()
    if not all((cte, uf, destino, volume)):
        raise ValueError(
            f"Linha {numero}: Código CTE, UF, Destino e Volume precisam estar preenchidos."
        )
    destino_portal = str(
        linha.get("Destino usado no Portal")
        or _destino_para_pesquisa_portal(destino)
    ).strip()
    if destino_portal != destino:
        log(
            f"Destino '{destino}' convertido para '{destino_portal}' "
            "na busca de Franquia do Portal."
        )
    else:
        log(f"Buscando Franquia no Portal pelo destino '{destino_portal}'.")

    log(f"Preenchendo solicitação {numero}: CTE {cte}...")
    campo_remessa = page.get_by_role(
        "textbox",
        name="Número da Remessa",
        exact=True,
    )
    _aguardar_elemento_unico(campo_remessa, "Número da Remessa")
    campo_remessa.fill(cte, timeout=60_000)
    _clicar_fora_do_campo(page, "Número da Remessa", log)

    status_remessa = _registrar_solicitacao_existente(
        page,
        cte,
        destino_portal,
        log,
        timeout_ms=PRAZO_VERIFICACAO_STATUS_REMESSA_MS,
    )
    if status_remessa:
        return status_remessa

    seletor_busca = page.locator('[id="id:1--trigger"]')
    if "BUSCA" not in _normalizar(seletor_busca.inner_text()):
        placeholder_busca = seletor_busca.get_by_text(
            "-Selecionar uma opção",
            exact=True,
        )
        if placeholder_busca.count() == 1:
            try:
                placeholder_busca.click(timeout=5_000)
            except PlaywrightTimeoutError:
                log(
                    "O placeholder mapeado do campo Assunto não recebeu o clique; "
                    "acionando diretamente o gatilho mapeado id:1--trigger."
                )
                seletor_busca.click(timeout=5_000, force=True)
        else:
            seletor_busca.click(timeout=5_000, force=True)
        opcao_busca = page.get_by_role("option", name="Busca", exact=True)
        _aguardar_elemento_unico(opcao_busca, "opção 'Busca'")
        opcao_busca.click(timeout=60_000)
    _clicar_fora_do_campo(page, "Assunto", log)

    opcao_uf = _selecionar_opcao_unica(page, "Região", uf)
    _clicar_fora_do_campo(page, "Região", log)
    opcao_franquia = _selecionar_opcao_unica(
        page,
        "Franquia",
        destino_portal,
    )
    _clicar_fora_do_campo(page, "Franquia", log)

    campo_descricao = page.get_by_role(
        "textbox", name="Insira a descrição do produto", exact=True
    )
    _aguardar_elemento_unico(campo_descricao, "descrição do produto")
    campo_descricao.fill(
        "Diversos" if cliente == "Tramontina" else "ITENS ESPORTIVOS",
        timeout=60_000,
    )
    _clicar_fora_do_campo(page, "descrição do produto", log)
    campo_medidas = page.get_by_role(
        "textbox", name="Insira as medidas do produto", exact=True
    )
    _aguardar_elemento_unico(campo_medidas, "medidas do produto")
    campo_medidas.fill(
        "Diversos" if cliente == "Tramontina" else "Diversos tamanhos",
        timeout=60_000,
    )
    _clicar_fora_do_campo(page, "medidas do produto", log)
    campo_volume = page.get_by_role(
        "textbox", name="Insira quantidade de volumes", exact=False
    )
    log(f"Aguardando o campo de volumes do CTE {cte}.")
    _aguardar_elemento_unico(
        campo_volume,
        "quantidade de volumes",
        timeout=20_000,
    )
    log(f"Preenchendo volume {volume} para o CTE {cte}.")
    campo_volume.fill(volume, timeout=60_000)
    _clicar_fora_do_campo(page, "quantidade de volumes", log)

    # A duplicidade costuma aparecer logo após o Portal consultar o CTE. Se
    # já apareceu, não espera nem tenta preencher o editor: registra e avança.
    existente = _registrar_solicitacao_existente(
        page,
        cte,
        destino_portal,
        log,
        timeout_ms=1_500,
    )
    if existente:
        return existente

    _verificar_limite_solicitacoes(page)

    _preencher_editor_solicitacao(
        page,
        TEXTOS_SOLICITACAO_POR_CLIENTE[cliente],
        log,
    )
    _clicar_fora_do_campo(page, "descrição da solicitação", log)

    # Aguarda a resposta assíncrona do Portal somente depois de preencher o
    # formulário inteiro, monitorando a duplicidade até o momento do envio.
    log(
        f"Formulário do CTE {cte} preenchido; monitorando aviso de solicitação "
        f"existente por até {PRAZO_VERIFICACAO_TICKET_ABERTO_MS // 1000}s."
    )
    existente = _registrar_solicitacao_existente(
        page,
        cte,
        destino_portal,
        log,
        timeout_ms=PRAZO_VERIFICACAO_TICKET_ABERTO_MS,
    )
    if existente:
        return existente

    uf_confere = _normalizar(opcao_uf).endswith(f" - {_normalizar(uf)}")
    destino_normalizado = _normalizar(destino_portal)
    destino_portal_normalizado = _normalizar(opcao_franquia)
    destino_confere = destino_portal_normalizado in {
        destino_normalizado,
        re.sub(r"\s+\d+$", "", destino_normalizado),
    }
    resultado = {
        "Destino usado no Portal": destino_portal,
        "UF selecionada no portal": opcao_uf,
        "Destino selecionado no portal": opcao_franquia,
        "UF conferida": uf_confere,
        "Destino conferido": destino_confere,
    }
    if not uf_confere or not destino_confere:
        resultado["Resultado do ticket"] = "Não enviado: dados selecionados divergentes"
        resultado["Resultado do preenchimento"] = (
            "Preenchido com divergência; envio bloqueado por segurança"
        )
        return resultado

    botao_enviar = page.get_by_role("button", name="Enviar", exact=True)
    _aguardar_elemento_unico(botao_enviar, "botão Enviar")
    _verificar_limite_solicitacoes(page)
    if not botao_enviar.is_enabled():
        resultado = {
            "Destino usado no Portal": destino_portal,
            "UF selecionada no portal": opcao_uf,
            "Destino selecionado no portal": opcao_franquia,
            "UF conferida": uf_confere,
            "Destino conferido": destino_confere,
            "Resultado do ticket": "Envio bloqueado: botão desabilitado pelo Portal",
            "Resultado do preenchimento": (
                "Formulário preenchido; Portal desabilitou o envio antes da confirmação"
            ),
            "Observação Fraction": "Não executada: envio bloqueado pelo Portal",
        }
        log(
            f"CTE {cte}: botão Enviar desabilitado pelo Portal; "
            "não enviei a solicitação."
        )
        return resultado
    try:
        botao_enviar.click(timeout=60_000)
    except Exception:
        # O próximo processamento consulta o Portal e reconhece o aviso de
        # duplicidade caso o clique tenha criado o ticket.
        raise
    log(f"Solicitação {numero} enviada para o CTE {cte}.")

    try:
        ticket_id = _capturar_id_ticket(page)
    except Exception as erro:
        registro_cliques_sem_id.registrar(cte)
        log(
            f"CTE {cte}: o envio foi clicado, mas não consegui confirmar o ID "
            f"do ticket: {type(erro).__name__}: {erro}"
        )
        resultado["Ticket ID"] = ""
        resultado["Resultado do ticket"] = "Enviado; ID não capturado"
        resultado["Resultado do preenchimento"] = (
            f"Ticket enviado, mas não foi possível capturar o ID: {erro}"
        )
        resultado["Observação Fraction"] = "Não executada: ID indisponível"
        return resultado

    registro.registrar(cte, ticket_id)
    resultado["Ticket ID"] = ticket_id
    resultado["Resultado do ticket"] = "Criado"
    resultado["Resultado do preenchimento"] = "Ticket criado e ID capturado"
    resultado["Observação Fraction"] = "Pendente"
    return resultado


def _abrir_proxima_solicitacao(
    page,
    *,
    formulario_atual_reutilizavel: bool = False,
    log: Callable[[str], None] | None = None,
) -> None:
    campo_remessa = page.get_by_role(
        "textbox",
        name="Número da Remessa",
        exact=True,
    )

    # Quando o Portal informa que o CTE já tem uma solicitação aberta, ele
    # mantém o formulário atual. Basta limpar o CTE e preencher o próximo.
    if formulario_atual_reutilizavel:
        try:
            campo_remessa.wait_for(state="visible", timeout=5_000)
            campo_remessa.fill("", timeout=10_000)
            aviso_duplicidade = page.locator("#assuntoMessage")
            try:
                aviso_duplicidade.wait_for(state="hidden", timeout=3_000)
            except PlaywrightTimeoutError:
                if log:
                    log(
                        "O aviso anterior continuou visível após limpar o CTE; "
                        "vou abrir um formulário novo."
                    )
                raise RuntimeError("O aviso de duplicidade não foi limpo.")
            if log:
                log(
                    "O Portal manteve o formulário aberto após detectar "
                    "uma solicitação existente; vou reutilizá-lo para o próximo CTE."
                )
            return
        except (PlaywrightTimeoutError, RuntimeError):
            if log:
                log(
                    "O formulário atual não permaneceu visível após a "
                    "detecção de solicitação existente; tentando abrir um novo."
                )

    # O Zendesk repete o link no cabeçalho e no breadcrumb. Os dois levam ao
    # formulário novo; usar o primeiro evita falhar por locator ambíguo.
    links_nova_solicitacao = page.get_by_role(
        "link",
        name="Enviar uma solicitação",
        exact=True,
    )
    links_nova_solicitacao.first.wait_for(state="visible", timeout=15_000)
    links_nova_solicitacao.first.click(timeout=15_000)
    _aguardar_elemento_unico(
        campo_remessa,
        "Número da Remessa no próximo formulário",
        timeout=20_000,
    )
    if campo_remessa.input_value().strip():
        campo_remessa.fill("", timeout=60_000)


def _abrir_sessao_portal(
    playwright,
    numero_sessao: int,
    log,
    *,
    browser=None,
    context=None,
    page=None,
):
    possui_browser = browser is None
    possui_contexto = context is None
    if possui_browser:
        browser = playwright.chromium.launch(
            headless=False,
            slow_mo=SLOW_MO_MS,
            args=["--start-maximized"],
        )
    try:
        if possui_contexto:
            context = browser.new_context(no_viewport=True)
        if page is None:
            page = context.new_page()
        page.set_default_timeout(60_000)
        page.set_default_navigation_timeout(180_000)
        log(f"[Portal sessão {numero_sessao}] Abrindo o Portal do Franqueado...")
        page.goto(
            URL_PORTAL_DO_FRANQUEADO,
            wait_until="domcontentloaded",
            timeout=180_000,
        )
        campo_email = page.get_by_role("textbox", name="E-mail", exact=True)
        try:
            campo_email.wait_for(state="visible", timeout=8_000)
        except PlaywrightTimeoutError:
            log(
                f"[Portal sessão {numero_sessao}] A sessão compartilhada "
                "já está autenticada."
            )
        else:
            _aguardar_elemento_unico(campo_email, "campo E-mail")
            campo_email.fill(PORTAL_DO_FRANQUEADO_USER, timeout=60_000)
            campo_senha = page.get_by_role("textbox", name="Senha", exact=True)
            _aguardar_elemento_unico(campo_senha, "campo Senha")
            campo_senha.fill(PORTAL_DO_FRANQUEADO_PASSWORD, timeout=60_000)
            page.get_by_role("button", name="ENTRAR", exact=True).click(timeout=60_000)
            log(f"[Portal sessão {numero_sessao}] Login concluído.")

        page.locator("#img-alerta").click(timeout=60_000)
        page.get_by_role("img").nth(3).click(timeout=60_000)
        page.get_by_role("link", name="Atendimento", exact=True).hover(
            timeout=60_000
        )
        page.get_by_role("link", name="Matriz", exact=True).hover(
            timeout=60_000
        )
        log(f"[Portal sessão {numero_sessao}] Abrindo a tela Solicitação.")
        with page.expect_popup(timeout=60_000) as popup_info:
            link_solicitacao = page.get_by_role(
                "link", name="Solicitação", exact=True
            )
            _aguardar_elemento_unico(link_solicitacao, "link Solicitação")
            link_solicitacao.click(timeout=60_000)
        formulario = popup_info.value
        page.close()
        formulario.set_default_timeout(60_000)
        formulario.set_default_navigation_timeout(180_000)
        formulario.wait_for_load_state("domcontentloaded", timeout=180_000)
        campo_remessa = formulario.get_by_role(
            "textbox",
            name="Número da Remessa",
            exact=True,
        )
        _aguardar_elemento_unico(
            campo_remessa,
            "Número da Remessa",
        )
        log(f"[Portal sessão {numero_sessao}] Formulário pronto.")
        return browser, context, formulario
    except Exception:
        if possui_contexto:
            fechar_recurso_playwright_seguro(context, log)
        if possui_browser:
            fechar_recurso_playwright_seguro(browser, log)
        raise


def _verificar_disponibilidade_criacao_ticket(log: Callable[[str], None]) -> None:
    """Faz um único login inicial e confirma que o formulário pode ser usado."""
    browser = context = page = None
    log("Checando disponibilidade de criação de tickets em uma sessão única.")
    try:
        with sync_playwright() as playwright:
            try:
                browser, context, page = _abrir_sessao_portal(
                    playwright,
                    0,
                    log,
                )
                _verificar_limite_solicitacoes(page)
                titulo = page.get_by_role(
                    "heading",
                    name="Enviar uma solicitação",
                    exact=True,
                )
                campo_remessa = page.get_by_role(
                    "textbox",
                    name="Número da Remessa",
                    exact=True,
                )
                botao_enviar = page.get_by_role(
                    "button",
                    name="Enviar",
                    exact=True,
                )
                _aguardar_elemento_unico(
                    titulo,
                    "título do formulário de solicitação",
                    timeout=20_000,
                )
                _aguardar_elemento_unico(
                    campo_remessa,
                    "campo Número da Remessa no preflight",
                    timeout=20_000,
                )
                _aguardar_elemento_unico(
                    botao_enviar,
                    "botão Enviar no preflight",
                    timeout=20_000,
                )
                _verificar_limite_solicitacoes(page)
                log(
                    "Criação de tickets disponível: formulário carregado e "
                    "sem bloqueio do Portal. Iniciando o fluxo normal."
                )
            finally:
                fechar_recurso_playwright_seguro(context, log)
                fechar_recurso_playwright_seguro(browser, log)
    except Exception as erro:
        mensagem = (
            "Criação de tickets indisponível no preflight; a execução foi "
            f"encerrada antes das consultas e aberturas: "
            f"{type(erro).__name__}: {erro}"
        )
        log(mensagem)
        raise RuntimeError(mensagem) from erro


def _abrir_sessao_painel_chamados(playwright, numero_sessao: int, log):
    """Abre o Painel Chamados no Portal, repetindo se o Zendesk pedir login."""
    url_painel_portal = (
        "https://www.jadlog.com.br/portal/zenDesk/index/chamadosMatriz"
    )
    url_painel_zendesk = (
        "https://jadloglogsticahelp.zendesk.com/hc/pt-br/requests"
    )
    browser = playwright.chromium.launch(
        headless=False,
        slow_mo=SLOW_MO_MS,
        args=["--start-maximized"],
    )
    context = None
    try:
        context = browser.new_context(no_viewport=True)
        for tentativa in range(1, 4):
            portal = context.new_page()
            portal.set_default_timeout(60_000)
            portal.set_default_navigation_timeout(180_000)
            log(
                f"[Painel sessão {numero_sessao}] Abrindo o portal "
                f"(tentativa {tentativa}/3)."
            )
            portal.goto(
                URL_PORTAL_DO_FRANQUEADO,
                wait_until="domcontentloaded",
                timeout=180_000,
            )

            campo_email = portal.get_by_role("textbox", name="E-mail", exact=True)
            try:
                campo_email.wait_for(state="visible", timeout=8_000)
            except PlaywrightTimeoutError:
                log(
                    f"[Painel sessão {numero_sessao}] Sessão do Portal "
                    "já autenticada ou carregando."
                )
            else:
                _aguardar_elemento_unico(campo_email, "campo E-mail")
                campo_email.fill(PORTAL_DO_FRANQUEADO_USER, timeout=60_000)
                campo_senha = portal.get_by_role(
                    "textbox", name="Senha", exact=True
                )
                _aguardar_elemento_unico(campo_senha, "campo Senha")
                campo_senha.fill(PORTAL_DO_FRANQUEADO_PASSWORD, timeout=60_000)
                portal.get_by_role(
                    "button", name="ENTRAR", exact=True
                ).click(timeout=60_000)
                log(f"[Painel sessão {numero_sessao}] Login no portal concluído.")

            portal.locator("#img-alerta").click(timeout=60_000)
            portal.get_by_role("img").nth(3).click(timeout=60_000)
            portal.get_by_role("link", name="Atendimento", exact=True).hover(
                timeout=60_000
            )
            portal.get_by_role("link", name="Matriz", exact=True).hover(
                timeout=60_000
            )
            link_painel = portal.get_by_role(
                "link", name="Painel Chamados", exact=True
            )
            try:
                link_painel.wait_for(state="visible", timeout=20_000)
                link_painel.click(timeout=60_000)
            except PlaywrightTimeoutError:
                log(
                    f"[Painel sessão {numero_sessao}] Link Painel Chamados "
                    "não apareceu; abrindo a rota direta do Portal."
                )
                portal.goto(
                    url_painel_portal,
                    wait_until="domcontentloaded",
                    timeout=180_000,
                )
            prazo_painel = time.monotonic() + 45
            painel = None
            while time.monotonic() < prazo_painel:
                # O link pode abrir outra guia, redirecionar a atual ou cair
                # temporariamente na autenticação do Zendesk. Procura a página
                # pelo conteúdo real em todas as guias, sem presumir qual abriu.
                for candidata in reversed(context.pages):
                    try:
                        cabecalho = candidata.get_by_role(
                            "heading",
                            name="Minhas solicitações",
                            exact=True,
                        )
                        if cabecalho.count() and cabecalho.is_visible():
                            painel = candidata
                            break
                    except Exception:
                        continue
                if painel is not None:
                    break
                portal.wait_for_timeout(500)

            if painel is None:
                log(
                    f"[Painel sessão {numero_sessao}] Rota do Portal não abriu "
                    "Minhas solicitações; tentando a página direta do Zendesk."
                )
                zendesk = context.new_page()
                zendesk.set_default_timeout(60_000)
                zendesk.set_default_navigation_timeout(180_000)
                zendesk.goto(
                    url_painel_zendesk,
                    wait_until="domcontentloaded",
                    timeout=180_000,
                )
                prazo_zendesk = time.monotonic() + 45
                while time.monotonic() < prazo_zendesk:
                    try:
                        cabecalho = zendesk.get_by_role(
                            "heading",
                            name="Minhas solicitações",
                            exact=True,
                        )
                        if cabecalho.count() and cabecalho.is_visible():
                            painel = zendesk
                            break
                    except Exception:
                        pass
                    zendesk.wait_for_timeout(500)

            if painel is None:
                log(
                    f"[Painel sessão {numero_sessao}] A tela Minhas solicitações "
                    "não apareceu em nenhuma guia (possível redirecionamento para "
                    "login do Zendesk); tentando novamente."
                )
                for pagina_aberta in list(context.pages):
                    fechar_recurso_playwright_seguro(pagina_aberta, log)
                continue

            painel.set_default_timeout(60_000)
            painel.set_default_navigation_timeout(180_000)
            log(f"[Painel sessão {numero_sessao}] Minhas solicitações carregada.")
            return browser, context, painel

        raise RuntimeError(
            "Não consegui abrir Minhas solicitações após 3 tentativas; "
            "o Zendesk pode ter solicitado autenticação."
        )
    except Exception:
        fechar_recurso_playwright_seguro(context, log)
        fechar_recurso_playwright_seguro(browser, log)
        raise


def _extrair_ids_ticket_linha(linha) -> list[str]:
    """Tenta capturar IDs completos da linha sem depender do texto truncado."""
    candidatos: set[str] = set()
    celulas = linha.get_by_role("cell")
    textos = celulas.all_text_contents()
    for texto in textos:
        candidatos.update(re.findall(r"#\s*(\d{4,})", texto))
    if celulas.count() > 1:
        celula_id = celulas.nth(1)
        for atributo in ("title", "aria-label", "data-sort"):
            valor = celula_id.get_attribute(atributo) or ""
            candidatos.update(re.findall(r"#?\s*(\d{4,})", valor))
    links = linha.get_by_role("link")
    for indice in range(links.count()):
        href = links.nth(indice).get_attribute("href") or ""
        try:
            texto = links.nth(indice).inner_text(timeout=2_000)
        except Exception:
            texto = ""
        candidatos.update(re.findall(r"#\s*(\d{4,})", texto))
        candidatos.update(
            re.findall(r"/(?:requests|tickets)/(\d+)(?:$|[/?#])", href)
        )
    return sorted(candidatos)


def _consultar_cte_painel_chamados(page, cte: str) -> dict[str, object]:
    """Busca o CTE em Minhas solicitações, independente do assunto do ticket."""
    _fechar_dialogo_filtros_painel(page, cte)
    busca = page.get_by_role(
        "searchbox", name="Buscar solicitações", exact=True
    )
    _aguardar_elemento_unico(busca, "campo Buscar solicitações")
    busca.fill(cte, timeout=60_000)
    page.get_by_role("button", name="Filtrar", exact=True).click(timeout=60_000)

    cte_normalizado = re.sub(r"\D", "", cte)
    prazo_final = time.monotonic() + PRAZO_CONSULTA_PAINEL_CHAMADOS_S
    while time.monotonic() < prazo_final:
        texto_pagina = _normalizar(page.locator("body").inner_text(timeout=5_000))
        marcador = texto_pagina.rfind("ENCONTRADOS PARA")
        if marcador >= 0 and cte_normalizado in re.sub(
            r"\D", "", texto_pagina[marcador:]
        ):
            break
        page.wait_for_timeout(250)
    else:
        raise RuntimeError(
            f"A busca do Painel Chamados não concluiu em "
            f"{PRAZO_CONSULTA_PAINEL_CHAMADOS_S}s para o CTE {cte}."
        )

    ticket_ids: set[str] = set()
    encontrou = False
    linhas = page.get_by_role("row")
    for indice in range(linhas.count()):
        linha = linhas.nth(indice)
        textos_linha = linha.get_by_role("cell").all_text_contents()
        ctes_linha = {
            re.sub(r"\D", "", texto)
            for texto in textos_linha
            if re.sub(r"\D", "", texto)
        }
        if cte_normalizado not in ctes_linha:
            continue
        encontrou = True
        ticket_ids.update(_extrair_ids_ticket_linha(linha))

    return {
        "encontrou": encontrou,
        "ticket_ids": sorted(ticket_ids),
    }


def _linhas_tabela_tickets_abertos(page) -> list[dict[str, str]]:
    """Lê as seis colunas da tabela atual do Zendesk em uma única avaliação."""
    return page.locator("#zr-results-body").evaluate(
        """tbody => Array.from(tbody.querySelectorAll('tr')).map(tr => {
          const texto = seletor => (tr.querySelector(seletor)?.innerText || '').trim();
          const idLink = tr.querySelector('a[href*="/requests/"]');
          const idHref = idLink?.getAttribute('href')?.match(/\\/requests\\/(\\d+)/)?.[1] || '';
          return {
            'Assunto do ticket': texto('.zr-col-subject'),
            'ID': (texto('.zr-col-id').replace(/^#/, '').trim() || idHref),
            'Número da Remessa': texto('.zr-col-remessa'),
            'Data da criação': texto('.zr-col-created-at'),
            'Data da atualização': texto('.zr-col-updated-at'),
            'Status': texto('.zr-col-status')
          };
        }).filter(linha => Object.values(linha).some(valor => valor))"""
    )


def _aguardar_loading_tickets_sumir(page, log: Callable[[str], None]) -> None:
    """Aguarda o loading da página finalizar antes de ler a tabela."""
    loading = page.locator("#zr-loading-state")
    log("Aguardando #zr-loading-state desaparecer antes de coletar a tabela.")
    loading.wait_for(state="hidden", timeout=180_000)


MESES_PORTUGUES = {
    "jan": 1, "janeiro": 1,
    "fev": 2, "fevereiro": 2,
    "mar": 3, "marco": 3,
    "abr": 4, "abril": 4,
    "mai": 5, "maio": 5,
    "jun": 6, "junho": 6,
    "jul": 7, "julho": 7,
    "ago": 8, "agosto": 8,
    "set": 9, "setembro": 9,
    "out": 10, "outubro": 10,
    "nov": 11, "novembro": 11,
    "dez": 12, "dezembro": 12,
}


def _converter_data_ticket(valor: object) -> datetime | None:
    """Converte datas exibidas em português para valores de data do Excel."""
    texto = str(valor or "").strip()
    if not texto:
        return None
    texto_normalizado = unicodedata.normalize("NFKD", texto)
    texto_normalizado = "".join(
        caractere
        for caractere in texto_normalizado
        if not unicodedata.combining(caractere)
    ).lower()
    correspondencia = re.search(
        r"(\d{1,2})\s+de\s+([a-z.]+)\s+de\s+(\d{4})",
        texto_normalizado,
    )
    if correspondencia:
        dia = int(correspondencia.group(1))
        mes_texto = correspondencia.group(2).rstrip(".")
        mes = MESES_PORTUGUES.get(mes_texto)
        if mes:
            return datetime(int(correspondencia.group(3)), mes, dia)
    data = pd.to_datetime(texto, dayfirst=True, errors="coerce")
    if pd.isna(data):
        return None
    return data.to_pydatetime()


def _salvar_planilha_tickets(
    tabela: pd.DataFrame,
    destino: Path,
    nome_aba: str,
    log: Callable[[str], None],
) -> None:
    """Substitui o retrato anterior e grava datas como valores Excel formatados."""
    destino.parent.mkdir(parents=True, exist_ok=True)
    tabela = tabela.copy()
    colunas_data = ["Data da criação", "Data da atualização"]
    for coluna in colunas_data:
        if coluna in tabela:
            tabela[coluna] = tabela[coluna].map(_converter_data_ticket)
    temporario = destino.with_name(f".{destino.stem}.tmp.xlsx")
    try:
        with pd.ExcelWriter(temporario, engine="openpyxl") as escritor:
            tabela.to_excel(escritor, sheet_name=nome_aba, index=False)
        planilha = load_workbook(temporario)
        aba = planilha[nome_aba]
        cabecalhos = {
            str(celula.value): celula.column
            for celula in aba[1]
            if celula.value is not None
        }
        for coluna in colunas_data:
            indice = cabecalhos.get(coluna)
            if indice:
                for linha in range(2, aba.max_row + 1):
                    aba.cell(linha, indice).number_format = "dd/mm/yyyy"
        planilha.save(temporario)
        temporario.replace(destino)
        log(f"Planilha atualizada e substituída: {destino}")
    finally:
        temporario.unlink(missing_ok=True)


def _coletar_tickets_painel(
    page,
    estado: str,
    log: Callable[[str], None],
    atualizar_progresso: Callable[[int, int], None] | None = None,
) -> pd.DataFrame:
    """Espera a tabela estabilizar e percorre as páginas até Próxima acabar."""

    def aguardar_tabela_estavel(
        timeout_s: int = 90,
        assinatura_pagina_anterior: tuple[str, ...] | None = None,
    ) -> tuple[tuple[str, ...], list[dict[str, str]]]:
        _aguardar_loading_tickets_sumir(page, log)
        prazo = time.monotonic() + timeout_s
        assinatura_estavel: tuple[str, ...] | None = None
        estavel_desde: float | None = None
        while time.monotonic() < prazo:
            pagina_atual = _linhas_tabela_tickets_abertos(page)
            assinatura_atual = tuple(
                "|".join(str(linha.get(coluna, "")) for coluna in (
                    "ID", "Número da Remessa", "Status"
                ))
                for linha in pagina_atual
            )
            vazio = page.locator("#zr-empty-state").count() > 0 and page.locator(
                "#zr-empty-state"
            ).is_visible()
            tabela_pronta = bool(assinatura_atual) or vazio
            mudou = (
                assinatura_pagina_anterior is None
                or assinatura_atual != assinatura_pagina_anterior
            )
            if tabela_pronta and mudou and assinatura_atual == assinatura_estavel:
                if estavel_desde is None:
                    estavel_desde = time.monotonic()
                elif time.monotonic() - estavel_desde >= 2:
                    return assinatura_atual, pagina_atual
            else:
                assinatura_estavel = assinatura_atual
                estavel_desde = time.monotonic() if tabela_pronta else None
            page.wait_for_timeout(300)
        raise RuntimeError(
            f"A tabela de solicitações {estado} não apareceu ou não estabilizou."
        )

    log(f"Aguardando a tabela de solicitações {estado} carregar e estabilizar.")
    aguardar_tabela_estavel()
    linhas: list[dict[str, str]] = []
    assinaturas_vistas: set[tuple[str, ...]] = set()
    numero_pagina = 0
    while True:
        numero_pagina += 1
        pagina = _linhas_tabela_tickets_abertos(page)
        assinatura = tuple(
            "|".join(str(linha.get(coluna, "")) for coluna in (
                "ID", "Número da Remessa", "Status"
            ))
            for linha in pagina
        )
        if assinatura and assinatura in assinaturas_vistas:
            raise RuntimeError(
                f"A paginação retornou conteúdo repetido na página {numero_pagina}; "
                "a coleta foi interrompida sem gravar uma planilha parcial."
            )
        if assinatura:
            assinaturas_vistas.add(assinatura)
        linhas.extend(pagina)
        log(f"Página {numero_pagina} coletada: {len(pagina)} ticket(s).")

        proxima = page.get_by_role("button", name="Próxima", exact=True)
        if not proxima.count():
            break
        try:
            if not proxima.is_visible(timeout=1_000):
                break
            if proxima.is_disabled():
                break
            if (proxima.get_attribute("aria-disabled") or "").lower() == "true":
                break
        except PlaywrightTimeoutError:
            break

        assinatura_anterior = assinatura
        proxima.click(timeout=60_000)
        assinatura_seguinte, _ = aguardar_tabela_estavel(
            assinatura_pagina_anterior=assinatura_anterior
        )
        if assinatura_seguinte == assinatura_anterior:
            raise RuntimeError(
                f"A tabela não avançou após clicar em Próxima (página {numero_pagina})."
            )

    ids = [linha["ID"] for linha in linhas if linha.get("ID")]
    if len(ids) != len(linhas):
        raise RuntimeError(
            f"A coleta encontrou {len(linhas) - len(ids)} linha(s) sem ID de ticket; "
            "nenhuma planilha nova será gravada."
        )
    if len(set(ids)) != len(ids):
        raise RuntimeError(
            "A paginação trouxe IDs de ticket repetidos; nenhuma planilha nova será gravada."
        )
    log(f"Captura de {estado} concluída: {len(linhas)} ticket(s) em {numero_pagina} página(s).")
    return pd.DataFrame(
        linhas,
        columns=[
            "Assunto do ticket",
            "ID",
            "Número da Remessa",
            "Data da criação",
            "Data da atualização",
            "Status",
        ],
    )


def atualizar_planilha_tickets_abertos_geral(
    log: Callable[[str], None],
    atualizar_progresso: Callable[[int, int], None] | None = None,
) -> Path:
    """Atualiza a planilha geral de tickets abertos."""
    destino = PLANILHA_TICKETS_ABERTOS_GERAL
    destino.parent.mkdir(parents=True, exist_ok=True)
    browser = context = page = None
    with sync_playwright() as playwright:
        try:
            browser, context, page = _abrir_sessao_painel_chamados(
                playwright, 1, log
            )
            tabela_abertas = _coletar_tickets_painel(
                page,
                "abertas",
                log,
                atualizar_progresso=atualizar_progresso,
            )
            _salvar_planilha_tickets(
                tabela_abertas,
                destino,
                "Tickets abertos",
                log,
            )
        finally:
            fechar_recurso_playwright_seguro(context, log)
            fechar_recurso_playwright_seguro(browser, log)
    return destino


def _fechar_dialogo_filtros_painel(page, cte: str) -> None:
    """Fecha o diálogo Filtros se estiver aberto no Painel Chamados."""
    cancelar = page.get_by_role("button", name="Cancelar", exact=True)
    try:
        if cancelar.count() and cancelar.is_visible(timeout=1_000):
            cancelar.click(timeout=10_000)
            cancelar.wait_for(state="hidden", timeout=10_000)
    except PlaywrightTimeoutError as erro:
        raise RuntimeError(
            f"Não consegui fechar o diálogo de filtros após consultar o CTE {cte}."
        ) from erro


def _processar_lote_consulta_painel(
    numero_sessao: int,
    lote: list[tuple[object, pd.Series]],
    registro_pesquisas: RegistroPesquisasTickets,
    log: Callable[[str], None],
    progresso: Callable[[], None],
) -> list[tuple[object, dict[str, object]]]:
    """Consulta uma fatia de CTEs em uma sessão independente do Zendesk."""
    resultados: list[tuple[object, dict[str, object]]] = []
    browser = context = page = None
    with sync_playwright() as playwright:
        for tentativa in range(1, 4):
            try:
                browser, context, page = _abrir_sessao_painel_chamados(
                    playwright, numero_sessao, log
                )
                break
            except Exception as erro:
                log(
                    f"[Painel sessão {numero_sessao}] Falha ao abrir "
                    f"(tentativa {tentativa}/3): {type(erro).__name__}: {erro}"
                )
                fechar_recurso_playwright_seguro(context, log)
                fechar_recurso_playwright_seguro(browser, log)
                browser = context = page = None
                if tentativa < 3:
                    time.sleep(2)

        if page is None:
            mensagem = "Falha ao abrir Painel Chamados após 3 tentativas"
            for indice, _linha in lote:
                resultados.append((indice, {"erro_consulta": mensagem}))
                progresso()
            return resultados

        try:
            for posicao, (indice, linha) in enumerate(lote, start=1):
                cte = str(linha["Código CTE"]).strip()
                log(
                    f"[Painel sessão {numero_sessao} {posicao}/{len(lote)}] "
                    f"Consultando CTE {cte}."
                )
                try:
                    resultado = _consultar_cte_painel_chamados(page, cte)
                    if resultado.get("encontrou"):
                        registro_pesquisas.registrar_encontrado(
                            cte,
                            [
                                str(ticket_id)
                                for ticket_id in resultado.get("ticket_ids", [])
                            ],
                        )
                except Exception as erro:
                    resultado = {
                        "erro_consulta": (
                            f"Falha na consulta do Painel Chamados: "
                            f"{type(erro).__name__}: {erro}"
                        )
                    }
                    log(f"CTE {cte}: {resultado['erro_consulta']}")
                finally:
                    try:
                        _fechar_dialogo_filtros_painel(page, cte)
                    except Exception as erro_fechamento:
                        resultado = {
                            "erro_consulta": (
                                f"Falha ao fechar Filtros após a consulta: "
                                f"{type(erro_fechamento).__name__}: {erro_fechamento}"
                            )
                        }
                        log(f"CTE {cte}: {resultado['erro_consulta']}")
                resultados.append((indice, resultado))
                progresso()
        finally:
            fechar_recurso_playwright_seguro(context, log)
            fechar_recurso_playwright_seguro(browser, log)
    return resultados


def _registrar_ticket_existente_na_tabela(
    tabela: pd.DataFrame,
    indice: object,
    cte: str,
    ticket_ids: list[str],
    registro_observacoes: RegistroObservacoesFraction,
    origem: str,
) -> None:
    ticket_ids = sorted(
        {
            str(ticket).strip()
            for ticket in ticket_ids
            if str(ticket).strip()
        }
    )
    tabela.loc[indice, "Ticket ID"] = ", ".join(ticket_ids)
    tabela.loc[indice, "Resultado do ticket"] = origem
    tabela.loc[indice, "Resultado do preenchimento"] = (
        "Solicitação existente; abertura ignorada"
    )
    if not ticket_ids:
        tabela.loc[indice, "Observação Fraction"] = "Pendente: ID não capturado"
    else:
        tabela.loc[indice, "Observação Fraction"] = (
            "Registrada anteriormente"
            if all(
                registro_observacoes.contem(cte, ticket_id)
                for ticket_id in ticket_ids
            )
            else "Pendente"
        )


def _erro_indica_unidade_nao_encontrada(erro: Exception) -> bool:
    mensagem = _normalizar(str(erro))
    if "FRANQUIA=" not in mensagem:
        return False
    return (
        "NENHUMA OPCAO APARECEU" in mensagem
        or re.search(r"ENCONTREI\s+0\b", mensagem) is not None
    )


def _processar_lote_portal(
    numero_sessao: int,
    lote: list[tuple[object, pd.Series]],
    registro: RegistroLocalTicketsBusca,
    registro_cliques_sem_id: RegistroCliquesSemTicketId,
    registro_sem_unidade: RegistroCTEsSemUnidade,
    log: Callable[[str], None],
    progresso: Callable[[], None],
    cliente: str = "Decathlon",
    sessao_compartilhada: tuple[object, object, object, object] | None = None,
) -> list[tuple[object, dict[str, object]]]:
    """Processa um lote no navegador próprio ou numa guia compartilhada."""
    resultados: list[tuple[object, dict[str, object]]] = []
    browser = context = page = None
    possui_recursos = sessao_compartilhada is None
    gerenciador_playwright = (
        sync_playwright()
        if possui_recursos
        else nullcontext(sessao_compartilhada[0])
    )
    with gerenciador_playwright as playwright:
        if sessao_compartilhada is not None:
            _playwright, browser, context, page = sessao_compartilhada
        else:
            for tentativa in range(1, 4):
                try:
                    browser, context, page = _abrir_sessao_portal(
                        playwright,
                        numero_sessao,
                        log,
                    )
                    break
                except Exception as erro:
                    log(
                        f"[Portal sessão {numero_sessao}] Falha ao iniciar "
                        f"(tentativa {tentativa}/3): {type(erro).__name__}: {erro}"
                    )
                    fechar_recurso_playwright_seguro(context, log)
                    fechar_recurso_playwright_seguro(browser, log)
                    browser = context = page = None
                    if tentativa < 3:
                        time.sleep(2)

        if page is None:
            mensagem = "Não processado: não foi possível abrir sessão do Portal após 3 tentativas"
            for indice, _linha in lote:
                resultados.append(
                    (
                        indice,
                        {
                            "Resultado do ticket": mensagem,
                            "Resultado do preenchimento": mensagem,
                        },
                    )
                )
                progresso()
            return resultados

        try:
            for posicao, (indice, linha) in enumerate(lote, start=1):
                if EVENTO_LIMITE_SOLICITACOES.is_set():
                    mensagem = (
                        "Interrompido: limite de novas solicitações anônimas excedido"
                    )
                    for indice_pendente, _linha_pendente in lote[posicao - 1 :]:
                        resultados.append(
                            (
                                indice_pendente,
                                {
                                    "Resultado do ticket": mensagem,
                                    "Resultado do preenchimento": mensagem,
                                    "Observação Fraction": "Não executada: limite do Portal",
                                },
                            )
                        )
                        progresso()
                    break
                cte = str(linha["Código CTE"]).strip()
                log(
                    f"[Portal sessão {numero_sessao} {posicao}/{len(lote)}] "
                    f"CTE {cte}."
                )
                resultado: dict[str, object]
                try:
                    resultado = _preencher_solicitacao(
                        page,
                        linha,
                        indice + 2,
                        log,
                        registro,
                        registro_cliques_sem_id,
                        cliente,
                    )
                except LimiteSolicitacoesAnonimasError as erro:
                    EVENTO_LIMITE_SOLICITACOES.set()
                    mensagem = f"Interrompido: {erro}"
                    resultados.append(
                        (
                            indice,
                            {
                                "Resultado do ticket": mensagem,
                                "Resultado do preenchimento": mensagem,
                                "Observação Fraction": "Não executada: limite do Portal",
                            },
                        )
                    )
                    progresso()
                    for indice_pendente, _linha_pendente in lote[posicao:]:
                        resultados.append(
                            (
                                indice_pendente,
                                {
                                    "Resultado do ticket": mensagem,
                                    "Resultado do preenchimento": mensagem,
                                    "Observação Fraction": "Não executada: limite do Portal",
                                },
                            )
                        )
                        progresso()
                    log(
                        f"[Portal sessão {numero_sessao}] {mensagem}; "
                        "interrompendo esta sessão."
                    )
                    break
                except Exception as erro:
                    destino_portal = str(
                        linha.get("Destino usado no Portal")
                        or _destino_para_pesquisa_portal(
                            str(linha.get("Destino") or "")
                        )
                    )
                    try:
                        resultado_existente = _registrar_solicitacao_existente(
                            page,
                            cte,
                            destino_portal,
                            log,
                            timeout_ms=1_000,
                        )
                    except LimiteSolicitacoesAnonimasError:
                        raise
                    except Exception:
                        resultado_existente = None

                    if resultado_existente:
                        resultado = resultado_existente
                    elif _erro_indica_unidade_nao_encontrada(erro):
                        registro_sem_unidade.registrar(cte)
                        resultado = {
                            "Resultado do ticket": "Sem unidade encontrada",
                            "Resultado do preenchimento": str(erro),
                            "Observação Fraction": (
                                "Não executada: unidade do Portal não encontrada"
                            ),
                        }
                        log(
                            f"CTE {cte}: nenhuma unidade/franquia correspondente "
                            "foi encontrada; salvo no estado para não repetir "
                            "a consulta nas próximas execuções."
                        )
                    else:
                        resultado = {
                            "Resultado do preenchimento": (
                                f"Falha no preenchimento: {type(erro).__name__}: {erro}"
                            ),
                            "Resultado do ticket": (
                                "Falha ou envio com resultado incerto; revisar registro local"
                            ),
                        }
                        registro_atual = registro.obter(cte)
                        if registro_atual:
                            resultado["Ticket ID"] = registro_atual["ticket_id"]
                            resultado["Resultado do ticket"] = (
                                "Não reenviado: ticket já registrado localmente"
                            )
                        log(
                            f"[Portal sessão {numero_sessao}] CTE {cte}: erro: "
                            f"{type(erro).__name__}: {erro}"
                        )

                resultados.append((indice, resultado))
                progresso()

                if posicao < len(lote) and not EVENTO_LIMITE_SOLICITACOES.is_set():
                    try:
                        _verificar_limite_solicitacoes(page)
                        _abrir_proxima_solicitacao(
                            page,
                            formulario_atual_reutilizavel=(
                                resultado.get("Resultado do ticket")
                                == "Já existe solicitação aberta; não criada"
                            ),
                            log=log,
                        )
                    except Exception as erro:
                        if EVENTO_LIMITE_SOLICITACOES.is_set() or isinstance(
                            erro, LimiteSolicitacoesAnonimasError
                        ):
                            EVENTO_LIMITE_SOLICITACOES.set()
                            mensagem = (
                                "Interrompido: limite de novas solicitações "
                                "anônimas excedido"
                            )
                        else:
                            log(
                                f"[Portal sessão {numero_sessao}] O link para o "
                                f"próximo formulário não apareceu ({erro}); vou "
                                "refazer a abertura completa da sessão."
                            )
                            if possui_recursos:
                                fechar_recurso_playwright_seguro(context, log)
                                fechar_recurso_playwright_seguro(browser, log)
                                browser = context = page = None
                            else:
                                fechar_recurso_playwright_seguro(page, log)
                                page = None
                            erro_reabertura = None
                            for tentativa_reabertura in range(1, 4):
                                try:
                                    log(
                                        f"[Portal sessão {numero_sessao}] "
                                        "Reabrindo o Portal pelo fluxo completo "
                                        f"(tentativa {tentativa_reabertura}/3)."
                                    )
                                    browser, context, page = _abrir_sessao_portal(
                                        playwright,
                                        numero_sessao,
                                        log,
                                        **(
                                            {}
                                            if possui_recursos
                                            else {
                                                "browser": browser,
                                                "context": context,
                                            }
                                        ),
                                    )
                                    erro_reabertura = None
                                    break
                                except Exception as erro_nova_sessao:
                                    erro_reabertura = erro_nova_sessao
                                    log(
                                        f"[Portal sessão {numero_sessao}] Falha "
                                        "ao reabrir o formulário "
                                        f"({tentativa_reabertura}/3): "
                                        f"{type(erro_nova_sessao).__name__}: "
                                        f"{erro_nova_sessao}"
                                    )
                                    if possui_recursos:
                                        fechar_recurso_playwright_seguro(context, log)
                                        fechar_recurso_playwright_seguro(browser, log)
                                        browser = context = page = None
                                    else:
                                        fechar_recurso_playwright_seguro(page, log)
                                        page = None
                                    if tentativa_reabertura < 3:
                                        time.sleep(2)

                            if erro_reabertura is None and page is not None:
                                log(
                                    f"[Portal sessão {numero_sessao}] Formulário "
                                    "reaberto; continuando a fila no próximo CTE."
                                )
                                continue

                            mensagem = (
                                "Interrompido: limite de novas solicitações anônimas excedido"
                                if EVENTO_LIMITE_SOLICITACOES.is_set()
                                else "Não processado: falha ao reabrir formulário após 3 tentativas"
                            )
                            log(
                                f"[Portal sessão {numero_sessao}] {mensagem}: "
                                f"{erro_reabertura or erro}"
                            )
                        for indice_pendente, _linha_pendente in lote[posicao:]:
                            resultados.append(
                                (
                                    indice_pendente,
                                    {
                                        "Resultado do ticket": mensagem,
                                        "Resultado do preenchimento": mensagem,
                                        "Observação Fraction": (
                                            "Não executada: limite do Portal"
                                            if EVENTO_LIMITE_SOLICITACOES.is_set()
                                            else "Pendente"
                                        ),
                                    },
                                )
                            )
                            progresso()
                        break
        finally:
            if possui_recursos:
                fechar_recurso_playwright_seguro(context, log)
                fechar_recurso_playwright_seguro(browser, log)
    return resultados


async def _abrir_sessao_portal_async(
    playwright,
    browser,
    context,
    numero_sessao,
    log,
    pagina_login=None,
    timeout_formulario_ms: int = 60_000,
):
    """Abre e autentica uma guia do Portal no navegador compartilhado."""
    pagina_login = pagina_login or await context.new_page()
    pagina_login.set_default_timeout(60_000)
    pagina_login.set_default_navigation_timeout(180_000)
    log(f"[Portal guia {numero_sessao}] Abrindo o Portal do Franqueado...")
    await pagina_login.goto(
        URL_PORTAL_DO_FRANQUEADO,
        wait_until="domcontentloaded",
        timeout=180_000,
    )
    campo_email = pagina_login.get_by_role("textbox", name="E-mail", exact=True)
    try:
        await campo_email.wait_for(state="visible", timeout=8_000)
    except PlaywrightAsyncTimeoutError:
        log(f"[Portal guia {numero_sessao}] A sessão já está autenticada.")
    else:
        await campo_email.fill(PORTAL_DO_FRANQUEADO_USER, timeout=60_000)
        await pagina_login.get_by_role(
            "textbox", name="Senha", exact=True
        ).fill(PORTAL_DO_FRANQUEADO_PASSWORD, timeout=60_000)
        await pagina_login.get_by_role(
            "button", name="ENTRAR", exact=True
        ).click(timeout=60_000)
        log(f"[Portal guia {numero_sessao}] Login concluído.")

    await pagina_login.locator("#img-alerta").click(timeout=60_000)
    await pagina_login.get_by_role("img").nth(3).click(timeout=60_000)
    await pagina_login.get_by_role(
        "link", name="Atendimento", exact=True
    ).hover(timeout=60_000)
    await pagina_login.get_by_role(
        "link", name="Matriz", exact=True
    ).hover(timeout=60_000)
    log(f"[Portal guia {numero_sessao}] Abrindo Solicitação.")
    async with pagina_login.expect_popup(timeout=60_000) as popup_info:
        await pagina_login.get_by_role(
            "link", name="Solicitação", exact=True
        ).click(timeout=60_000)
    formulario = await popup_info.value
    await pagina_login.close()
    formulario.set_default_timeout(60_000)
    formulario.set_default_navigation_timeout(180_000)
    await formulario.wait_for_load_state("domcontentloaded", timeout=180_000)
    if "/auth/" in formulario.url or "/access/unauthenticated" in formulario.url:
        raise RuntimeError(
            "O Zendesk redirecionou para autenticação em vez de abrir o formulário."
        )
    await formulario.get_by_role(
        "textbox", name="Número da Remessa", exact=True
    ).wait_for(state="visible", timeout=timeout_formulario_ms)
    log(f"[Portal guia {numero_sessao}] Formulário pronto.")
    return formulario


async def _verificar_limite_solicitacoes_async(page) -> None:
    if EVENTO_LIMITE_SOLICITACOES.is_set():
        raise LimiteSolicitacoesAnonimasError(TEXTO_LIMITE_SOLICITACOES_ANONIMAS)
    try:
        # Cada guia verifica a própria página. Percorrer todas as guias aqui
        # fazia cada worker disputar o DOM das outras sessões a cada campo e
        # durante a espera do aviso, atrasando ou congelando o preenchimento.
        texto = await page.locator("body").inner_text(timeout=1_000)
    except Exception:
        return
    if _normalizar(TEXTO_LIMITE_SOLICITACOES_ANONIMAS) in _normalizar(texto):
        EVENTO_LIMITE_SOLICITACOES.set()
        raise LimiteSolicitacoesAnonimasError(TEXTO_LIMITE_SOLICITACOES_ANONIMAS)


async def _clicar_fora_do_campo_async(page, descricao: str, log) -> None:
    await _verificar_limite_solicitacoes_async(page)
    titulo = page.get_by_role("heading", name="Enviar uma solicitação", exact=True)
    await titulo.wait_for(state="visible", timeout=15_000)
    if await titulo.count() != 1:
        raise RuntimeError("O título do formulário não é único nesta guia.")
    # O título é o ponto de clique mapeado no formulário. Como não é um botão,
    # o Playwright pode ficar esperando estabilidade/interatividade mesmo ele
    # estando visível. O clique forçado preserva esse alvo específico e tira o
    # foco do campo sem trocar por um seletor genérico.
    await titulo.click(timeout=15_000, force=True)
    log(f"Clique fora do campo '{descricao}' para confirmar o valor.")


async def _selecionar_opcao_unica_async(page, nome: str, valor: str) -> str:
    if nome == "Região":
        uf_normalizada = _normalizar(valor)
        rotulo = OPCOES_REGIAO_POR_UF.get(uf_normalizada)
        if not rotulo:
            rotulo = next(
                (item for item in OPCOES_REGIAO_POR_UF.values()
                 if _normalizar(item) == uf_normalizada
                 or _normalizar(item.rsplit(" - ", 1)[0]) == uf_normalizada),
                None,
            )
        if not rotulo:
            raise ValueError(f"UF '{valor}' não tem opção de Região mapeada no portal.")
        gatilho = page.locator('[id="id:3--trigger"]')
        placeholder = gatilho.get_by_text("-Selecionar uma opção", exact=True)
        if await placeholder.count() == 1:
            try:
                await placeholder.click(timeout=5_000)
            except PlaywrightAsyncTimeoutError:
                await gatilho.click(timeout=30_000)
        else:
            await gatilho.click(timeout=30_000)
        opcao = page.get_by_text(rotulo, exact=True)
        await opcao.wait_for(state="visible", timeout=30_000)
        if await opcao.count() != 1:
            raise RuntimeError(f"Opção de Região ambígua: {rotulo}.")
        await opcao.click(timeout=30_000)
        return rotulo

    campo = page.get_by_role("combobox", name=nome, exact=True)
    await campo.wait_for(state="visible", timeout=60_000)
    campo_id = await campo.get_attribute("id")
    if campo_id and campo_id.endswith("--input"):
        await page.locator(f'[id="{campo_id.removesuffix("--input")}--trigger"]').click(
            timeout=30_000
        )
    campo = page.get_by_role("combobox", name=nome, exact=True)
    await campo.fill(valor, timeout=30_000)
    opcoes = page.get_by_role("option")
    await opcoes.first.wait_for(state="visible", timeout=30_000)
    textos = [texto.strip() for texto in await opcoes.all_text_contents() if texto.strip()]
    valor_normalizado = _normalizar(valor)
    sem_numero = re.sub(r"\s+\d+$", "", valor_normalizado)
    encontradas = [texto for texto in textos
                   if _normalizar(texto) in {valor_normalizado, sem_numero}]
    if len(encontradas) != 1:
        raise RuntimeError(
            f"Esperava uma única opção para {nome}='{valor}', encontrei "
            f"{len(encontradas)}: {'; '.join(textos)}"
        )
    escolhida = page.get_by_role("option", name=encontradas[0], exact=True)
    await escolhida.click(timeout=30_000)
    return encontradas[0]


async def _verificar_solicitacao_aberta_async(page, cte: str, timeout_ms: int) -> dict | None:
    mensagem = page.locator("#assuntoMessage")
    mensagem_remessa = page.locator("#numeroDaRemessaMessage")
    fim = time.monotonic() + timeout_ms / 1000
    while True:
        await _verificar_limite_solicitacoes_async(page)
        try:
            if await mensagem_remessa.count() == 1 and await mensagem_remessa.is_visible():
                texto = (await mensagem_remessa.inner_text(timeout=1_000)).strip()
                normalizado = _normalizar(texto)
                if "REMESSA" in normalizado and "EM ROTA" in normalizado:
                    return {"Ticket ID": "", "Resultado do ticket": "Não criado: remessa em rota",
                            "Resultado do preenchimento": "Remessa em rota; solicitação ignorada",
                            "Observação Fraction": "Não executada: remessa em rota"}
                if "REMESSA ENTREGUE EM" in normalizado:
                    return {"Ticket ID": "", "Resultado do ticket": "Não criado: remessa entregue",
                            "Resultado do preenchimento": "Remessa entregue; solicitação ignorada",
                            "Observação Fraction": "Não executada: remessa entregue"}
            if await mensagem.count() == 1 and await mensagem.is_visible():
                texto = (await mensagem.inner_text(timeout=1_000)).strip()
                normalizado = _normalizar(texto)
                if "JA EXISTE UMA SOLICITACAO EM ABERTO" in normalizado and _normalizar(cte) in normalizado:
                    match = re.search(r"\(#\s*(\d+)\)", texto)
                    return {"Ticket ID": match.group(1) if match else "",
                            "Resultado do ticket": "Já existe solicitação aberta; não criada",
                            "Resultado do preenchimento": "Solicitação existente identificada; envio ignorado",
                            "Observação Fraction": "Não executada: solicitação já existente"}
        except PlaywrightAsyncTimeoutError:
            pass
        if time.monotonic() >= fim:
            return None
        await asyncio.sleep(0.25)


async def _preencher_solicitacao_async(
    page, linha, numero, log, registro, registro_cliques_sem_id, cliente,
    registro_lock: asyncio.Lock,
) -> dict[str, object]:
    await _verificar_limite_solicitacoes_async(page)
    cte, uf = str(linha["Código CTE"]).strip(), str(linha["UF"]).strip()
    destino, volume = str(linha["Destino"]).strip(), str(linha["Volume"]).strip()
    if not all((cte, uf, destino, volume)):
        raise ValueError(
            f"Linha {numero}: faltam dados obrigatórios (Código CTE, UF, Destino e Volume)."
        )
    destino_portal = str(linha.get("Destino usado no Portal") or _destino_para_pesquisa_portal(destino)).strip()
    log(f"Preenchendo solicitação {numero}: CTE {cte}; destino '{destino_portal}'.")
    campo = page.get_by_role("textbox", name="Número da Remessa", exact=True)
    await campo.wait_for(state="visible", timeout=60_000)
    if await campo.count() != 1:
        raise RuntimeError("Campo Número da Remessa não é único.")
    await campo.fill(cte, timeout=60_000)
    await _clicar_fora_do_campo_async(page, "Número da Remessa", log)
    existente = await _verificar_solicitacao_aberta_async(page, cte, PRAZO_VERIFICACAO_STATUS_REMESSA_MS)
    if existente:
        existente["Destino usado no Portal"] = destino_portal
        return existente

    gatilho_busca = page.locator('[id="id:1--trigger"]')
    placeholder_busca = gatilho_busca.get_by_text(
        "-Selecionar uma opção", exact=True
    )
    if placeholder_busca.count() == 1:
        try:
            await placeholder_busca.click(timeout=5_000)
        except PlaywrightAsyncTimeoutError:
            log(
                "O placeholder mapeado do campo Assunto não recebeu o clique; "
                "acionando diretamente o gatilho mapeado id:1--trigger."
            )
            await gatilho_busca.click(timeout=5_000, force=True)
    else:
        await gatilho_busca.click(timeout=5_000, force=True)
    await page.get_by_role("option", name="Busca", exact=True).click(timeout=60_000)
    await _clicar_fora_do_campo_async(page, "Assunto", log)
    opcao_uf = await _selecionar_opcao_unica_async(page, "Região", uf)
    await _clicar_fora_do_campo_async(page, "Região", log)
    opcao_destino = await _selecionar_opcao_unica_async(page, "Franquia", destino_portal)
    await _clicar_fora_do_campo_async(page, "Franquia", log)
    for nome, rotulo, valor in (
            ("Insira a descrição do produto", "descrição do produto", "Diversos" if cliente == "Tramontina" else "ITENS ESPORTIVOS"),
            ("Insira as medidas do produto", "medidas do produto", "Diversos" if cliente == "Tramontina" else "Diversos tamanhos"),
            ("Insira quantidade de volumes", "quantidade de volumes", volume),
    ):
        campo = page.get_by_role("textbox", name=nome, exact=False)
        await campo.wait_for(state="visible", timeout=20_000)
        await campo.fill(valor, timeout=60_000)
        await _clicar_fora_do_campo_async(page, rotulo, log)
    existente = await _verificar_solicitacao_aberta_async(page, cte, 1_500)
    if existente:
        existente["Destino usado no Portal"] = destino_portal
        return existente

    editor = page.get_by_role("textbox", name="Editor editing area: main.", exact=True)
    try:
        await editor.wait_for(state="visible", timeout=2_500)
        if await editor.count() != 1:
            raise RuntimeError("Editor de solicitação ambíguo.")
        await editor.fill(TEXTOS_SOLICITACAO_POR_CLIENTE[cliente], timeout=15_000)
    except PlaywrightAsyncTimeoutError:
        candidatos = page.locator('[contenteditable="true"]')
        preenchido = False
        for indice in range(await candidatos.count()):
            candidato = candidatos.nth(indice)
            if await candidato.is_visible():
                await candidato.fill(TEXTOS_SOLICITACAO_POR_CLIENTE[cliente], timeout=15_000)
                preenchido = True
                break
        if not preenchido:
            for frame in page.frames:
                if frame == page.main_frame:
                    continue
                candidatos = frame.locator('[contenteditable="true"]')
                if await candidatos.count() and await candidatos.first.is_visible():
                    await candidatos.first.fill(TEXTOS_SOLICITACAO_POR_CLIENTE[cliente], timeout=15_000)
                    preenchido = True
                    break
        if not preenchido:
            raise RuntimeError("Não localizei editor visível da solicitação.")
    await _clicar_fora_do_campo_async(page, "descrição da solicitação", log)
    log(f"CTE {cte}: formulário preenchido; aguardando aviso de duplicidade até 60s.")
    existente = await _verificar_solicitacao_aberta_async(page, cte, PRAZO_VERIFICACAO_TICKET_ABERTO_MS)
    if existente:
        existente["Destino usado no Portal"] = destino_portal
        return existente

    uf_confere = _normalizar(opcao_uf).endswith(f" - {_normalizar(uf)}")
    destino_normalizado = _normalizar(destino_portal)
    destino_confere = _normalizar(opcao_destino) in {destino_normalizado, re.sub(r"\s+\d+$", "", destino_normalizado)}
    resultado: dict[str, object] = {
        "Destino usado no Portal": destino_portal,
        "UF selecionada no portal": opcao_uf,
        "Destino selecionado no portal": opcao_destino,
        "UF conferida": uf_confere,
        "Destino conferido": destino_confere,
    }
    if not uf_confere or not destino_confere:
        resultado.update({"Resultado do ticket": "Não enviado: dados selecionados divergentes",
                          "Resultado do preenchimento": "Preenchido com divergência; envio bloqueado por segurança"})
        return resultado
    await _verificar_limite_solicitacoes_async(page)
    botao = page.get_by_role("button", name="Enviar", exact=True)
    await botao.wait_for(state="visible", timeout=60_000)
    if not await botao.is_enabled():
        resultado.update({"Resultado do ticket": "Envio bloqueado: botão desabilitado pelo Portal",
                          "Resultado do preenchimento": "Formulário preenchido; Portal desabilitou o envio antes da confirmação",
                          "Observação Fraction": "Não executada: envio bloqueado pelo Portal"})
        return resultado
    await botao.click(timeout=60_000)
    log(f"Solicitação {numero} enviada para o CTE {cte}.")
    try:
        rotulo_id = page.get_by_text("ID", exact=True)
        await rotulo_id.wait_for(state="visible", timeout=10_000)
        ticket_id = ""
        if await rotulo_id.count() == 1:
            for profundidade in range(1, 13):
                ancestral = rotulo_id.locator("xpath=" + "/".join([".."] * profundidade))
                try:
                    texto = await ancestral.inner_text(timeout=3_000)
                except Exception:
                    continue
                match = re.search(r"#\s*(\d+)", texto)
                if match:
                    ticket_id = match.group(1)
                    break
        if not ticket_id:
            texto = await page.locator("body").inner_text(timeout=5_000)
            match = re.search(r"\bID\s*#\s*(\d{4,})\b", texto, flags=re.IGNORECASE)
            if match:
                ticket_id = match.group(1)
        if not ticket_id:
            marcadores = page.get_by_text("#")
            for indice_marcador in range(min(await marcadores.count(), 20)):
                try:
                    texto = await marcadores.nth(indice_marcador).inner_text(timeout=2_000)
                except Exception:
                    continue
                match = re.search(r"#\s*(\d+)", texto)
                if match:
                    ticket_id = match.group(1)
                    break
        if not ticket_id:
            raise RuntimeError("ID do ticket não apareceu após o envio.")
    except Exception as erro:
        async with registro_lock:
            registro_cliques_sem_id.registrar(cte)
        log(f"CTE {cte}: clicou Enviar, mas não capturou o ID: {erro}")
        resultado.update({"Ticket ID": "", "Resultado do ticket": "Enviado; ID não capturado",
                          "Resultado do preenchimento": f"Ticket enviado, mas não foi possível capturar o ID: {erro}",
                          "Observação Fraction": "Não executada: ID indisponível"})
        return resultado
    async with registro_lock:
        registro.registrar(cte, ticket_id)
    log(f"CTE {cte}: ticket {ticket_id} criado e registrado.")
    resultado.update({"Ticket ID": ticket_id, "Resultado do ticket": "Criado",
                      "Resultado do preenchimento": "Ticket criado e ID capturado",
                      "Observação Fraction": "Pendente"})
    return resultado


async def _abrir_proxima_solicitacao_async(page, formulario_reutilizavel: bool, log) -> None:
    campo = page.get_by_role("textbox", name="Número da Remessa", exact=True)
    if formulario_reutilizavel:
        try:
            await campo.wait_for(state="visible", timeout=5_000)
            await campo.fill("", timeout=10_000)
            await page.locator("#assuntoMessage").wait_for(state="hidden", timeout=3_000)
            return
        except Exception:
            pass
    links = page.get_by_role("link", name="Enviar uma solicitação", exact=True)
    prazo = time.monotonic() + 60
    while True:
        quantidade_links = await links.count()
        visivel = False
        for indice in range(quantidade_links):
            if await links.nth(indice).is_visible():
                visivel = True
                break
        if visivel:
            break
        if time.monotonic() >= prazo:
            raise RuntimeError(
                "O link mapeado 'Enviar uma solicitação' não ficou visível."
            )
        await asyncio.sleep(0.25)
    erro_clique = None
    for indice in range(quantidade_links):
        link = links.nth(indice)
        if not await link.is_visible():
            continue
        try:
            await link.click(timeout=30_000)
            await campo.wait_for(state="visible", timeout=60_000)
            erro_clique = None
            break
        except Exception as erro:
            erro_clique = erro
            # O link do cabeçalho pode iniciar a navegação antes do Playwright
            # confirmar o clique. Se o formulário já abriu, não repita a ação.
            try:
                await campo.wait_for(state="visible", timeout=3_000)
                erro_clique = None
                break
            except Exception:
                log(
                    "Falha ao abrir o próximo formulário pelo link mapeado "
                    f"(ocorrência {indice + 1}/{quantidade_links}): {erro}"
                )
    if erro_clique is not None:
        raise RuntimeError(
            "O link mapeado 'Enviar uma solicitação' não abriu o próximo formulário."
        ) from erro_clique
    if (await campo.input_value()).strip():
        await campo.fill("", timeout=60_000)


async def _processar_lotes_portal_concorrentes(
    lotes, browser, context, sessoes, registro, registro_cliques_sem_id,
    registro_sem_unidade, log, avancar_progresso, cliente,
    ao_concluir_lote=None,
):
    """Executa os lotes em guias distintas usando Playwright assíncrono."""
    registro_lock = asyncio.Lock()
    resultados_por_lote: list[list[tuple[object, dict[str, object]]]] = [
        [] for _ in lotes
    ]

    async def worker(indice_lote, lote):
        resultados = resultados_por_lote[indice_lote]
        page = sessoes[indice_lote]
        if page is None:
            mensagem = "Não processado: não foi possível abrir a guia do Portal após 3 tentativas"
            for indice, _ in lote:
                resultados.append((indice, {"Resultado do ticket": mensagem, "Resultado do preenchimento": mensagem}))
                avancar_progresso()
            if ao_concluir_lote:
                ao_concluir_lote(resultados)
            return
        for posicao, (indice, linha) in enumerate(lote, start=1):
            if EVENTO_LIMITE_SOLICITACOES.is_set():
                mensagem = "Interrompido: limite de novas solicitações anônimas excedido"
                for indice_pendente, _ in lote[posicao - 1:]:
                    resultados.append((indice_pendente, {"Resultado do ticket": mensagem,
                                      "Resultado do preenchimento": mensagem,
                                      "Observação Fraction": "Não executada: limite do Portal"}))
                    avancar_progresso()
                break
            cte = str(linha["Código CTE"]).strip()
            log(f"[Portal guia {indice_lote + 1} {posicao}/{len(lote)}] CTE {cte}.")
            try:
                resultado = await _preencher_solicitacao_async(
                    page, linha, indice + 2, log, registro,
                    registro_cliques_sem_id, cliente, registro_lock,
                )
            except LimiteSolicitacoesAnonimasError as erro:
                EVENTO_LIMITE_SOLICITACOES.set()
                mensagem = f"Interrompido: {erro}"
                resultado = {"Resultado do ticket": mensagem,
                             "Resultado do preenchimento": mensagem,
                             "Observação Fraction": "Não executada: limite do Portal"}
                resultados.append((indice, resultado))
                avancar_progresso()
                for pendente, _ in lote[posicao:]:
                    resultados.append((pendente, {"Resultado do ticket": mensagem,
                                      "Resultado do preenchimento": mensagem,
                                      "Observação Fraction": "Não executada: limite do Portal"}))
                    avancar_progresso()
                break
            except Exception as erro:
                try:
                    resultado_existente = await _verificar_solicitacao_aberta_async(
                        page, cte, 1_000
                    )
                except LimiteSolicitacoesAnonimasError:
                    EVENTO_LIMITE_SOLICITACOES.set()
                    resultado_existente = None
                if resultado_existente:
                    resultado = resultado_existente
                    resultado["Destino usado no Portal"] = str(
                        linha.get("Destino usado no Portal")
                        or _destino_para_pesquisa_portal(str(linha.get("Destino") or ""))
                    )
                elif _erro_indica_unidade_nao_encontrada(erro):
                    async with registro_lock:
                        registro_sem_unidade.registrar(cte)
                    resultado = {"Resultado do ticket": "Sem unidade encontrada",
                                 "Resultado do preenchimento": str(erro),
                                 "Observação Fraction": "Não executada: unidade do Portal não encontrada"}
                    log(f"CTE {cte}: sem unidade encontrada; registrado no estado local.")
                else:
                    resultado = {"Resultado do ticket": "Falha ou envio com resultado incerto; revisar registro local",
                                 "Resultado do preenchimento": f"Falha no preenchimento: {type(erro).__name__}: {erro}"}
                    existente = registro.obter(cte)
                    if existente:
                        resultado["Ticket ID"] = existente["ticket_id"]
                        resultado["Resultado do ticket"] = "Não reenviado: ticket já registrado localmente"
                    log(f"[Portal guia {indice_lote + 1}] CTE {cte}: {type(erro).__name__}: {erro}")
            resultados.append((indice, resultado))
            avancar_progresso()
            if posicao < len(lote) and not EVENTO_LIMITE_SOLICITACOES.is_set():
                try:
                    await _verificar_limite_solicitacoes_async(page)
                    await _abrir_proxima_solicitacao_async(
                        page,
                        resultado.get("Resultado do ticket") == "Já existe solicitação aberta; não criada",
                        log,
                    )
                except LimiteSolicitacoesAnonimasError:
                    EVENTO_LIMITE_SOLICITACOES.set()
                except Exception as erro:
                    log(f"[Portal guia {indice_lote + 1}] Não abriu o próximo formulário: {erro}; encerrando este lote para evitar reenvios incertos.")
                    mensagem = f"Não processado: não foi possível abrir o próximo formulário ({erro})"
                    for pendente, _ in lote[posicao:]:
                        resultados.append((pendente, {"Resultado do ticket": mensagem,
                                          "Resultado do preenchimento": mensagem,
                                          "Observação Fraction": "Pendente"}))
                        avancar_progresso()
                    break
        if ao_concluir_lote:
            ao_concluir_lote(resultados)

    await asyncio.gather(*(worker(i, lote) for i, lote in enumerate(lotes)))
    return [resultado for lote in resultados_por_lote for resultado in lote]


async def _login_fraction_async(page, log):
    await page.goto(URL_FRACTION, wait_until="domcontentloaded", timeout=120_000)
    campo_usuario = page.get_by_role("textbox", name="Usuário", exact=True)
    await page.wait_for_function(
        """() => {
            const visivel = (e) => e.getClientRects().length > 0 &&
                getComputedStyle(e).visibility !== 'hidden' &&
                getComputedStyle(e).display !== 'none';
            const texto = document.body?.innerText || '';
            const consultas = Array.from(
                document.querySelectorAll('a, [role="link"]')
            ).some((e) => e.innerText.replace(/\\s+/g, ' ').trim() === 'Consultas'
                && visivel(e));
            const login = Array.from(document.querySelectorAll('input'))
                .some((e) => visivel(e) && (
                    e.getAttribute('aria-label') === 'Usuário' ||
                    e.getAttribute('placeholder') === 'Usuário' ||
                    Array.from(e.labels || []).some(
                        (label) => label.innerText.trim() === 'Usuário'
                    )
                ));
            return consultas || login || texto.includes('Login ou senha inválidos.');
        }""",
        timeout=60_000,
    )

    if not await campo_usuario.is_visible():
        erro_login = page.get_by_text("Login ou senha inválidos.", exact=True).first
        if await erro_login.is_visible():
            raise RuntimeError("O Fraction recusou o usuário ou a senha configurados.")
        try:
            await page.get_by_role("link", name="Consultas", exact=True).wait_for(
                state="visible", timeout=15_000
            )
        except PlaywrightAsyncTimeoutError as erro:
            raise RuntimeError(
                "A guia do Fraction não exibiu o formulário de login nem o menu "
                f"Consultas. URL atual: {page.url}."
            ) from erro
        log("Guia Fraction autenticada pela sessão compartilhada.")
        return
    await campo_usuario.fill(FRACTION_USER)
    await page.get_by_role("textbox", name="Senha", exact=True).fill(FRACTION_PASSWORD)
    await page.get_by_role("button", name="Login", exact=True).click()
    await page.wait_for_function(
        """() => document.body?.innerText.includes("Login ou senha inválidos.") ||
          Array.from(document.querySelectorAll("a,[role=link]"))
            .some(a => a.innerText.trim() === "Consultas" && a.getClientRects().length > 0)""",
        timeout=120_000,
    )
    if await page.get_by_text("Login ou senha inválidos.", exact=True).count():
        raise RuntimeError("O Fraction recusou o usuário ou a senha configurados.")
    log("Login no Fraction concluído.")


async def _preencher_observacao_fraction_async(page, cte, ticket_id, log):
    await page.get_by_role("link", name="Consultas", exact=True).click()
    await page.wait_for_timeout(400)
    await page.get_by_role("link", name="Pesquisar", exact=True).click()
    await page.wait_for_timeout(500)
    campo_cte = page.locator('[id="frmPesquisa:cte"]')
    await campo_cte.wait_for(state="visible", timeout=30_000)
    await campo_cte.fill(cte)
    await page.get_by_role("button", name="Processar", exact=True).click()
    log(f"CTE {cte}: pesquisa enviada para registrar Busca #{ticket_id}.")
    botao_obs = page.get_by_role("button", name="Incluir Observação", exact=True)
    await botao_obs.wait_for(state="visible", timeout=120_000)
    await botao_obs.click()
    campo_obs = page.locator('[id="form_add_obs:descObsv"]')
    await campo_obs.wait_for(state="visible", timeout=30_000)
    await campo_obs.fill(f"Busca #{ticket_id}")
    botao_salvar = page.get_by_role("button", name="Salvar", exact=True)
    await botao_salvar.wait_for(state="visible", timeout=30_000)
    await botao_salvar.click()
    await page.wait_for_timeout(1_000)
    log(f"CTE {cte}: observação Busca #{ticket_id} salva no Fraction.")


async def _registrar_observacoes_fraction_em_uma_janela(
    lotes, quantidade_sessoes, registro_observacoes, log, avancar_progresso
) -> dict[str, str]:
    resultados: dict[str, str] = {}
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            headless=HEADLESS,
            slow_mo=500,
            args=[] if HEADLESS else ["--start-minimized"],
        )
        context = await browser.new_context(no_viewport=True)
        try:
            paginas = [await context.new_page() for _ in range(quantidade_sessoes)]
            log(f"Fraction aberto em uma janela com {len(paginas)} guias para as observações.")
            await _login_fraction_async(paginas[0], log)
            for page in paginas[1:]:
                await _login_fraction_async(page, log)

            async def worker(indice_guia, lote):
                page = paginas[indice_guia]
                for posicao, (cte, ticket_id) in enumerate(lote, start=1):
                    log(f"[Fraction guia {indice_guia + 1} {posicao}/{len(lote)}] CTE {cte}: registrando Busca #{ticket_id}.")
                    ultimo_erro = None
                    for tentativa in range(1, 6):
                        try:
                            await _preencher_observacao_fraction_async(page, cte, ticket_id, log)
                            registro_observacoes.registrar(cte, ticket_id)
                            resultados[cte] = "Registrada"
                            ultimo_erro = None
                            break
                        except Exception as erro:
                            ultimo_erro = erro
                            log(f"[Fraction guia {indice_guia + 1}] CTE {cte}, tentativa {tentativa}/5 falhou: {type(erro).__name__}: {erro}")
                            if tentativa < 5:
                                await page.goto(URL_FRACTION, wait_until="domcontentloaded", timeout=120_000)
                                try:
                                    await page.get_by_role("link", name="Consultas", exact=True).wait_for(state="visible", timeout=5_000)
                                except PlaywrightAsyncTimeoutError:
                                    await _login_fraction_async(page, log)
                    if ultimo_erro:
                        resultados[cte] = f"Falha: {type(ultimo_erro).__name__}: {ultimo_erro}"
                    avancar_progresso()

            await asyncio.gather(*(worker(indice, lote) for indice, lote in enumerate(lotes)))
        finally:
            await context.close()
            await browser.close()
    return resultados


def _registrar_observacoes_fraction(
    fila_tickets: list[tuple[str, str]],
    registro_observacoes: RegistroObservacoesFraction,
    log: Callable[[str], None],
    atualizar_progresso: Callable[[str, int, int], None] | None = None,
) -> dict[str, str]:
    """Registra observações com sessões Fraction isoladas e concorrentes."""
    if not fila_tickets:
        log("Nenhum ticket com ID pendente precisa de observação no Fraction.")
        return {}

    quantidade_sessoes = min(
        ABERTURA_TICKETS_BUSCA_SESSOES_SIMULTANEAS,
        len(fila_tickets),
    )
    lotes = [fila_tickets[indice::quantidade_sessoes] for indice in range(quantidade_sessoes)]
    log(
        f"Registrando observações no Fraction com {quantidade_sessoes} "
        f"sessões simultâneas."
    )
    progresso_lock = Lock()
    progresso_atual = 0

    def avancar_progresso() -> None:
        nonlocal progresso_atual
        with progresso_lock:
            progresso_atual += 1
            if atualizar_progresso:
                atualizar_progresso(
                    "FRACTION",
                    progresso_atual,
                    len(fila_tickets),
                )

    if quantidade_sessoes > 1:
        log(
            f"Registrando observações em {quantidade_sessoes} guias concorrentes "
            "dentro de uma única janela do Fraction."
        )
        return asyncio.run(
            _registrar_observacoes_fraction_em_uma_janela(
                lotes,
                quantidade_sessoes,
                registro_observacoes,
                log,
                avancar_progresso,
            )
        )

    def processar_lote(numero_sessao: int, lote: list[tuple[str, str]]):
        resultados: dict[str, str] = {}
        browser = context = page = None
        atraso_inicio = min((numero_sessao - 1) * 0.35, 7)
        if atraso_inicio:
            log(
                f"[Fraction sessão {numero_sessao}] Início escalonado em "
                f"{atraso_inicio:.2f}s para evitar pico de logins."
            )
            time.sleep(atraso_inicio)
        with sync_playwright() as playwright:
            for tentativa in range(1, 4):
                try:
                    browser = playwright.chromium.launch(
                        headless=HEADLESS,
                        slow_mo=500,
                        args=[] if HEADLESS else ["--start-minimized"],
                    )
                    context = browser.new_context(no_viewport=True)
                    page = context.new_page()
                    page.set_default_timeout(60_000)
                    page.set_default_navigation_timeout(180_000)
                    log(
                        f"[Fraction sessão {numero_sessao}] Login "
                        f"(tentativa {tentativa}/3)."
                    )
                    login_fraction(
                        page,
                        FRACTION_USER,
                        FRACTION_PASSWORD,
                        log,
                    )
                    break
                except Exception as erro:
                    log(
                        f"[Fraction sessão {numero_sessao}] Falha no login "
                        f"(tentativa {tentativa}/3): {type(erro).__name__}: {erro}"
                    )
                    fechar_recurso_playwright_seguro(context, log)
                    fechar_recurso_playwright_seguro(browser, log)
                    browser = context = page = None
                    if tentativa < 3:
                        time.sleep(2)

            if page is None:
                mensagem = "Falha no login do Fraction após 3 tentativas"
                for cte, _ticket_id in lote:
                    resultados[cte] = mensagem
                    avancar_progresso()
                return resultados

            try:
                def recuperar_fraction() -> None:
                    recuperar_sessao_fraction(
                        page,
                        log,
                        login_callback=lambda: login_fraction(
                            page,
                            FRACTION_USER,
                            FRACTION_PASSWORD,
                            log,
                        ),
                    )

                for posicao, (cte, ticket_id) in enumerate(lote, start=1):
                    texto_observacao = f"Busca #{ticket_id}"
                    log(
                        f"[Fraction sessão {numero_sessao} {posicao}/{len(lote)}] "
                        f"CTE {cte}: registrando '{texto_observacao}'."
                    )
                    try:
                        executar_com_retentativas_fraction(
                            lambda: preencher_observacao_fraction(
                                page,
                                cte,
                                log,
                                texto_observacao=texto_observacao,
                            ),
                            recuperar_fraction,
                            log,
                            descricao=f"CTE {cte} / ticket #{ticket_id}",
                            tentativas=5,
                        )
                        registro_observacoes.registrar(cte, ticket_id)
                        resultados[cte] = "Registrada"
                    except Exception as erro:
                        resultados[cte] = (
                            f"Falha: {type(erro).__name__}: {erro}"
                        )
                        log(
                            f"[Fraction sessão {numero_sessao}] Falha ao registrar "
                            f"CTE {cte}, ticket #{ticket_id}: {erro}"
                        )
                    avancar_progresso()
            finally:
                fechar_recurso_playwright_seguro(context, log)
                fechar_recurso_playwright_seguro(browser, log)
        return resultados

    # Repete o preflight já usado no fluxo de Zendesk: testa o login com as
    # credenciais do .env em um Chromium descartável antes das sessões reais.
    with sync_playwright() as playwright:
        disponivel, erro_teste = testar_conexao_fraction_isolada(
            playwright,
            FRACTION_USER,
            FRACTION_PASSWORD,
            log,
            headless=HEADLESS,
            slow_mo=500,
            tentativas=3,
        )
    if not disponivel:
        mensagem = f"Fraction indisponível no teste de login: {erro_teste}"
        log(mensagem)
        resultados_falha = {cte: mensagem for cte, _ticket in fila_tickets}
        for _ in fila_tickets:
            avancar_progresso()
        return resultados_falha

    resultados: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=quantidade_sessoes) as executor:
        futuros = {
            executor.submit(processar_lote, indice + 1, lote): lote
            for indice, lote in enumerate(lotes)
        }
        for futuro in as_completed(futuros):
            lote = futuros[futuro]
            try:
                resultados.update(futuro.result())
            except Exception as erro:
                mensagem = f"Falha na sessão Fraction: {type(erro).__name__}: {erro}"
                log(mensagem)
                for cte, _ticket_id in lote:
                    resultados[cte] = mensagem
    return resultados


def executar_automacao(
    df_entrada: pd.DataFrame,
    log: Callable[[str], None],
    atualizar_progresso: Callable[[str, int, int], None] | None = None,
    cliente: str = "Decathlon",
    ctes_forcados: list[str] | set[str] | None = None,
    antes_atualizacao_geral: Callable[[], None] | None = None,
) -> tuple[pd.DataFrame, Path]:
    """Consulta tickets existentes, abre os ausentes e registra Busca no Fraction."""
    EVENTO_LIMITE_SOLICITACOES.clear()
    if cliente not in TEXTOS_SOLICITACAO_POR_CLIENTE:
        raise ValueError(f"Cliente não suportado: {cliente}")
    if df_entrada.empty:
        raise ValueError("A planilha não contém linhas para processar.")

    obrigatorias = set(COLUNAS_OBRIGATORIAS)
    faltantes = obrigatorias - set(df_entrada.columns)
    if faltantes:
        raise ValueError(
            "A planilha não contém as colunas obrigatórias: "
            + ", ".join(sorted(faltantes))
        )

    ctes_planilha = df_entrada["Código CTE"].fillna("").astype(str).str.replace(
        r"\D", "", regex=True
    )
    chaves_forcadas = {
        re.sub(r"\D", "", str(cte))
        for cte in (ctes_forcados or [])
        if re.sub(r"\D", "", str(cte))
    }
    chaves_base = set(ctes_planilha.loc[ctes_planilha.ne("")])
    ctes_forcados_ausentes = chaves_forcadas - chaves_base
    if ctes_forcados_ausentes:
        raise ValueError(
            "CTE(s) não encontrado(s) na planilha carregada: "
            + ", ".join(sorted(ctes_forcados_ausentes))
        )
    duplicados_planilha = int(
        ctes_planilha.loc[ctes_planilha.ne("")].duplicated().sum()
    )
    tabela = _preparar_fila_elegivel(
        df_entrada,
        ctes_forcados=chaves_forcadas,
    )
    forcar_sem_elegibilidade = tabela.loc[
        tabela["Código CTE"].astype(str).str.replace(r"\D", "", regex=True).isin(chaves_forcadas)
        & ~tabela["Elegível"]
    ]
    if not forcar_sem_elegibilidade.empty:
        detalhes = "; ".join(
            f"{linha['Código CTE']}: {linha['Resultado']}"
            for _, linha in forcar_sem_elegibilidade.iterrows()
        )
        log(
            "CTE(s) forçado(s) mantido(s) fora da fila porque não atendem "
            f"aos requisitos de status, substatus, UF ou data: {detalhes}"
        )
    quantidade_forcados = int(tabela["Abertura forçada"].sum())
    if chaves_forcadas:
        log(
            f"Abertura forçada solicitada para {len(chaves_forcadas)} CTE(s); "
            f"{quantidade_forcados} entrou(aram) na fila antes do prazo normal."
        )
    if duplicados_planilha:
        log(
            f"{duplicados_planilha} linha(s) repetida(s) de CTE removida(s); "
            "cada CTE seguirá uma única vez para consulta e abertura."
        )
    tabela["Destino usado no Portal"] = tabela["Destino"].map(
        _destino_para_pesquisa_portal
    )
    if chaves_forcadas:
        chaves_tabela = tabela["Código CTE"].astype(str).str.replace(
            r"\D", "", regex=True
        )
        unidades_atuais = _normalizar_coluna_texto(
            tabela.get(
                "Unidade Atual",
                pd.Series("", index=tabela.index, dtype="string"),
            )
        )
        forcar_base_sao_paulo = (
            chaves_tabela.isin(chaves_forcadas)
            & unidades_atuais.eq("MT NEXUS 87 PERUS")
        )
        tabela.loc[forcar_base_sao_paulo, "Destino usado no Portal"] = (
            "BASE SAO PAULO"
        )
        if forcar_base_sao_paulo.any():
            ctes_base_sao_paulo = tabela.loc[
                forcar_base_sao_paulo, "Código CTE"
            ].astype(str).tolist()
            log(
                "Abertura forçada: Unidade Atual 'MT NEXUS 87 PERUS' será "
                "pesquisada como Franquia 'BASE SAO PAULO' no Portal para: "
                + ", ".join(ctes_base_sao_paulo)
            )
    registro = RegistroLocalTicketsBusca()
    registro_pesquisas = RegistroPesquisasTickets()
    registro_cliques_sem_id = RegistroCliquesSemTicketId()
    registro_sem_unidade = RegistroCTEsSemUnidade()
    registro_observacoes = RegistroObservacoesFraction()
    caminho_relatorio = _salvar_relatorio_resultados(tabela)
    caminho_relatorio_sem_unidade = _criar_caminho_relatorio_sem_unidade()
    fila_portal: list[tuple[object, pd.Series]] = []
    ctes_enfileirados: set[str] = set()

    total_elegiveis = int(tabela["Elegível"].sum())
    ctes_com_clique_sem_id = registro_cliques_sem_id.listar_ctes()
    chaves_base = tabela["Código CTE"].astype(str).str.replace(
        r"\D", "", regex=True
    )
    # O arquivo de cliques sem ID é uma fila de recuperação temporária.
    # Se a base atual mostra que o pedido já não atende aos critérios de
    # abertura (por exemplo, recebeu movimentação), não deve continuar sendo
    # pesquisado nem reaparecer como pendência nas próximas execuções.
    mascara_recuperacao_inelegivel = (
        chaves_base.isin(ctes_com_clique_sem_id) & ~tabela["Elegível"]
    )
    recuperacoes_inelegiveis = tabela.loc[mascara_recuperacao_inelegivel]
    chaves_recuperacao_inelegivel = set(
        chaves_base.loc[mascara_recuperacao_inelegivel]
    )
    for _, linha in recuperacoes_inelegiveis.iterrows():
        cte = str(linha["Código CTE"]).strip()
        registro_cliques_sem_id.remover(cte)
    ctes_com_clique_sem_id.difference_update(chaves_recuperacao_inelegivel)
    if not recuperacoes_inelegiveis.empty:
        motivos = recuperacoes_inelegiveis["Resultado"].value_counts().to_dict()
        resumo_motivos = "; ".join(
            f"{motivo}: {quantidade}"
            for motivo, quantidade in motivos.items()
        )
        log(
            f"{len(recuperacoes_inelegiveis)} CTE(s) removido(s) de "
            "cliques_sem_ticket_id.txt por não atenderem mais aos critérios "
            f"atuais de abertura ({resumo_motivos})."
        )
    tabela["_Reprocessar clique sem ID"] = chaves_base.isin(
        ctes_com_clique_sem_id
    )
    mascara_fila = tabela["Elegível"] | tabela["_Reprocessar clique sem ID"]
    total_fila = int(mascara_fila.sum())
    recuperacoes_fora_elegibilidade = int(
        (tabela["_Reprocessar clique sem ID"] & ~tabela["Elegível"]).sum()
    )
    ctes_com_clique_na_base = set(chaves_base.loc[tabela["_Reprocessar clique sem ID"]])
    ctes_clique_fora_base = ctes_com_clique_sem_id - ctes_com_clique_na_base
    ctes_bloqueados_sem_unidade = registro_sem_unidade.listar()
    quantidade_bloqueados = 0
    for indice, linha in tabela.loc[mascara_fila].iterrows():
        cte = str(linha["Código CTE"]).strip()
        if RegistroCTEsSemUnidade._normalizar_cte(cte) not in ctes_bloqueados_sem_unidade:
            continue
        quantidade_bloqueados += 1
        tabela.loc[indice, "Resultado do ticket"] = (
            "Ignorado: sem unidade encontrada em execução anterior"
        )
        tabela.loc[indice, "Resultado do preenchimento"] = (
            "Este CTE está no arquivo de estado de unidades não encontradas; "
            "remova-o do arquivo para tentar novamente."
        )
        tabela.loc[indice, "Observação Fraction"] = "Não executada"

    log(f"Planilha lida: {len(tabela)} pedido(s), usando somente colunas necessárias.")
    log(f"Relatório de acompanhamento: {caminho_relatorio}")
    log(f"Registro local CTE-ticket: {ARQUIVO_REGISTRO_TICKETS_BUSCA}")
    log(
        "Registro local de CTEs encontrados na pesquisa: "
        f"{ARQUIVO_REGISTRO_PESQUISAS_TICKETS_BUSCA}"
    )
    log(
        "Registro local de envios sem ID capturado: "
        f"{ARQUIVO_REGISTRO_CRIACOES_SEM_ID_TICKETS_BUSCA}"
    )
    log(
        "Registro local de CTEs sem unidade: "
        f"{ARQUIVO_REGISTRO_CTES_SEM_UNIDADE_BUSCA}"
    )
    log(
        f"{total_elegiveis} pedido(s) elegível(is) para verificação de ticket."
    )
    if recuperacoes_fora_elegibilidade:
        log(
            f"{recuperacoes_fora_elegibilidade} CTE(s) do arquivo "
            "cliques_sem_ticket_id.txt serão revisados mesmo fora da "
            "elegibilidade atual, pois o envio anterior pode ter criado ticket."
        )
    if ctes_clique_fora_base:
        log(
            f"{len(ctes_clique_fora_base)} CTE(s) do arquivo "
            "cliques_sem_ticket_id.txt não estão na base importada e não "
            "podem ser consultados nem enviados nesta execução."
        )

    fila_consulta: list[tuple[object, pd.Series]] = []
    quantidade_encontrados_localmente = 0
    quantidade_cliques_sem_id = 0
    quantidade_recuperados_clique_local = 0
    for indice, linha in tabela.loc[mascara_fila].iterrows():
        cte = str(linha["Código CTE"]).strip()
        clique_sem_id = registro_cliques_sem_id.contem(cte)
        if registro_sem_unidade.contem(cte) and not clique_sem_id:
            continue

        # Primeiro reaproveita os resultados persistidos. Só consulta o
        # Painel Chamados quando nenhum dos estados locais conhece o CTE.
        pesquisa_local = registro_pesquisas.obter(cte)
        ticket_local = registro.obter(cte)
        ticket_ids = set(pesquisa_local or [])
        if ticket_local:
            ticket_ids.update(ticket_local.get("ticket_ids", []))

        # O clique sem ID é uma criação potencial. Se uma busca anterior já
        # recuperou os IDs, promove-os ao registro de tickets criados e deixa
        # a fila do Fraction tratar as observações pendentes.
        if clique_sem_id and ticket_ids and not ticket_local:
            for ticket_id in sorted(ticket_ids):
                registro.registrar(cte, ticket_id)
            ticket_local = registro.obter(cte)
            quantidade_recuperados_clique_local += 1
            log(
                f"CTE {cte}: ticket(s) recuperado(s) do estado de pesquisa "
                "após envio sem ID; promovido(s) para tickets_busca.txt."
            )

        if clique_sem_id and ticket_ids:
            registro_cliques_sem_id.remover(cte)
            log(
                f"CTE {cte}: ticket confirmado nos arquivos locais; "
                "removido de cliques_sem_ticket_id.txt."
            )

        if ticket_local or (pesquisa_local is not None and not clique_sem_id):
            if ticket_local:
                ticket_ids.update(ticket_local.get("ticket_ids", []))
            origem = (
                (
                    "Ticket recuperado após envio anterior sem ID"
                    if clique_sem_id
                    else "Ticket recuperado dos arquivos locais"
                )
                if ticket_ids
                else "CTE já encontrado na pesquisa local"
            )
            _registrar_ticket_existente_na_tabela(
                tabela,
                indice,
                cte,
                sorted(ticket_ids),
                registro_observacoes,
                origem,
            )
            quantidade_encontrados_localmente += 1
            continue

        if clique_sem_id:
            quantidade_cliques_sem_id += 1
        fila_consulta.append((indice, linha))

    if quantidade_bloqueados:
        log(
            f"{quantidade_bloqueados} CTE(s) com unidade não encontrada em "
            "execuções anteriores foram retirados da fila de consulta."
        )
    if quantidade_encontrados_localmente:
        log(
            f"{quantidade_encontrados_localmente} CTE(s) com ticket já registrado "
            "em tickets_busca.txt ou pesquisas_tickets.txt foram resolvidos "
            "localmente e retirados da consulta ao Painel Chamados."
        )
    if quantidade_recuperados_clique_local:
        log(
            f"{quantidade_recuperados_clique_local} CTE(s) enviados sem ID "
            "foram promovidos do estado de pesquisa para tickets_busca.txt; "
            "as observações pendentes serão processadas no Fraction."
        )
    if quantidade_cliques_sem_id:
        log(
            f"{quantidade_cliques_sem_id} CTE(s) com envio anterior sem ID "
            "capturado continuam na consulta ao Painel para confirmar o ticket."
        )
    log(
        f"Fila do Painel Chamados reduzida para {len(fila_consulta)} CTE(s) "
        f"de {total_fila} pedido(s) elegível(is) ou em recuperação de envio sem ID."
    )

    if fila_consulta:
        if atualizar_progresso:
            atualizar_progresso("PRECHECK", 0, 1)
        _verificar_disponibilidade_criacao_ticket(log)
        if atualizar_progresso:
            atualizar_progresso("PRECHECK", 1, 1)

    if fila_consulta:
        quantidade_sessoes_consulta = min(
            ABERTURA_TICKETS_BUSCA_SESSOES_SIMULTANEAS,
            len(fila_consulta),
        )
        lotes_consulta = [
            fila_consulta[indice::quantidade_sessoes_consulta]
            for indice in range(quantidade_sessoes_consulta)
        ]
        log(
            f"Consultando o Painel Chamados em {quantidade_sessoes_consulta} "
            "sessão(ões) simultânea(s) antes de montar a fila de abertura."
        )
        progresso_lock = Lock()
        progresso_atual = 0

        def avancar_progresso_consulta() -> None:
            nonlocal progresso_atual
            with progresso_lock:
                progresso_atual += 1
                if atualizar_progresso:
                    atualizar_progresso(
                        "CONSULTA",
                        progresso_atual,
                        len(fila_consulta),
                    )

        resultados_consulta: dict[object, dict[str, object]] = {}
        with ThreadPoolExecutor(max_workers=quantidade_sessoes_consulta) as executor:
            futuros = {
                executor.submit(
                    _processar_lote_consulta_painel,
                    indice + 1,
                    lote,
                    registro_pesquisas,
                    log,
                    avancar_progresso_consulta,
                ): lote
                for indice, lote in enumerate(lotes_consulta)
            }
            for futuro in as_completed(futuros):
                lote = futuros[futuro]
                try:
                    resultados_lote = futuro.result()
                except Exception as erro:
                    mensagem = (
                        f"Falha na sessão Painel Chamados: "
                        f"{type(erro).__name__}: {erro}"
                    )
                    log(mensagem)
                    resultados_lote = [
                        (indice, {"erro_consulta": mensagem})
                        for indice, _linha in lote
                    ]
                resultados_consulta.update(resultados_lote)

        for indice, linha in fila_consulta:
            cte = str(linha["Código CTE"]).strip()
            resultado_consulta = resultados_consulta.get(indice, {})
            encontrado = bool(resultado_consulta.get("encontrou"))
            erro_consulta = str(resultado_consulta.get("erro_consulta") or "")
            ticket_ids = [
                str(ticket_id).strip()
                for ticket_id in resultado_consulta.get("ticket_ids", [])
                if str(ticket_id).strip()
            ]

            if encontrado:
                envio_anterior_sem_id = registro_cliques_sem_id.contem(cte)
                if envio_anterior_sem_id and ticket_ids:
                    for ticket_id in ticket_ids:
                        registro.registrar(cte, ticket_id)
                    registro_cliques_sem_id.remover(cte)
                    log(
                        f"CTE {cte}: ticket(s) {', '.join(ticket_ids)} "
                        "recuperado(s) no Painel após envio anterior sem ID; "
                        "adicionado(s) a tickets_busca.txt para observação no Fraction "
                        "e removido(s) de cliques_sem_ticket_id.txt."
                    )
                _registrar_ticket_existente_na_tabela(
                    tabela,
                    indice,
                    cte,
                    ticket_ids,
                    registro_observacoes,
                    (
                        "Ticket recuperado após envio anterior sem ID"
                        if envio_anterior_sem_id and ticket_ids
                        else "Já existe solicitação Busca no Painel Chamados"
                    ),
                )
                tabela.loc[indice, "Observação Fraction"] = (
                    "Não executada: ticket preexistente"
                )
                log(
                    f"CTE {cte}: localizado no Painel Chamados; "
                    f"ticket(s) {', '.join(ticket_ids) if ticket_ids else '(ID não capturado)'}."
                )
                continue

            registro_pesquisado = registro_pesquisas.obter(cte)
            if registro_pesquisado is not None:
                ticket_ids_conhecidos = [
                    ticket for ticket in registro_pesquisado if ticket
                ]
                _registrar_ticket_existente_na_tabela(
                    tabela,
                    indice,
                    cte,
                    ticket_ids_conhecidos,
                    registro_observacoes,
                    "Ticket já encontrado em pesquisa anterior",
                )
                tabela.loc[indice, "Observação Fraction"] = (
                    "Não executada: ticket preexistente"
                )
                log(
                    f"CTE {cte}: resultado positivo da pesquisa anterior; "
                    "não será enviado para criação."
                )
                continue

            anterior = registro.obter(cte)
            if anterior:
                ticket_ids_locais = [
                    str(ticket_id).strip()
                    for ticket_id in anterior.get("ticket_ids", [])
                    if str(ticket_id).strip()
                ]
                _registrar_ticket_existente_na_tabela(
                    tabela,
                    indice,
                    cte,
                    ticket_ids_locais,
                    registro_observacoes,
                    "Ticket já consta no registro local",
                )
                log(
                    f"CTE {cte}: consulta sem resultado utilizável; mantendo "
                    "o ticket já registrado localmente e evitando duplicidade."
                )
                continue

            if erro_consulta:
                tabela.loc[indice, "Resultado do ticket"] = (
                    "Não enviado: não foi possível verificar ticket existente"
                )
                tabela.loc[indice, "Resultado do preenchimento"] = erro_consulta
                tabela.loc[indice, "Observação Fraction"] = "Não executada"
                log(f"CTE {cte}: removido da fila de abertura por falha na consulta.")
                continue

            chave_cte = re.sub(r"\D", "", cte)
            if chave_cte in ctes_enfileirados:
                log(
                    f"CTE {cte}: já está na fila de abertura; a repetição foi "
                    "ignorada para evitar solicitação duplicada."
                )
                continue
            ctes_enfileirados.add(chave_cte)
            fila_portal.append((indice, linha))
            tabela.loc[indice, "Resultado do ticket"] = (
                "Não encontrado no Painel Chamados; aguardando abertura"
            )

        _salvar_relatorio_resultados(tabela, caminho_relatorio)
        log(
            f"Consulta concluída: {len(fila_portal)} CTE(s) sem ticket existente "
            "formam a fila para abertura."
        )

    if fila_portal:
        log("===== PORTAL DO FRANQUEADO: ABERTURA DE TICKETS =====")
        quantidade_sessoes = min(PORTAL_ABAS_SIMULTANEAS, len(fila_portal))
        lotes_portal = [
            fila_portal[indice::quantidade_sessoes]
            for indice in range(quantidade_sessoes)
        ]
        log(
            f"Abrindo {quantidade_sessoes} guias do Portal do Franqueado "
            "em uma única janela."
        )
        progresso_lock = Lock()
        progresso_atual = 0

        def avancar_progresso_portal() -> None:
            nonlocal progresso_atual
            with progresso_lock:
                progresso_atual += 1
                if atualizar_progresso:
                    atualizar_progresso(
                        "PORTAL",
                        progresso_atual,
                        len(fila_portal),
                    )

        sessoes_portal = []
        try:
            async def executar_portal_concorrente():
                async with async_playwright() as playwright:
                    browser = await playwright.chromium.launch(
                        headless=False,
                        slow_mo=SLOW_MO_MS,
                        args=["--start-maximized"],
                    )
                    context = await browser.new_context(no_viewport=True)
                    # Cria todas as guias no mesmo contexto/janela antes de
                    # navegar. A preparação/login é serial para evitar corrida
                    # de autenticação; os lotes de preenchimento rodam juntos.
                    abas_login = [
                        await context.new_page()
                        for _ in range(quantidade_sessoes)
                    ]
                    log(
                        f"As {len(abas_login)} guias foram abertas na janela; "
                        "preparando os formulários e depois processando-os em paralelo."
                    )
                    for indice, pagina_login in enumerate(abas_login):
                        try:
                            sessao = None
                            for tentativa in range(1, 4):
                                try:
                                    # Reutiliza a guia já criada para o login e
                                    # deixa o popup como guia de trabalho.
                                    sessao = await _abrir_sessao_portal_async(
                                        playwright,
                                        browser,
                                        context,
                                        indice + 1,
                                        log,
                                        pagina_login=(
                                            pagina_login
                                            if tentativa == 1
                                            else await context.new_page()
                                        ),
                                    )
                                    break
                                except Exception as erro_tentativa:
                                    log(
                                        f"[Portal guia {indice + 1}] Falha ao preparar "
                                        f"(tentativa {tentativa}/3): "
                                        f"{type(erro_tentativa).__name__}: {erro_tentativa}"
                                    )
                                    if tentativa < 3:
                                        await asyncio.sleep(2)
                            if sessao is None:
                                log(
                                    f"[Portal guia {indice + 1}] Não abriu após 3 tentativas."
                                )
                            sessoes_portal.append(sessao)
                        except Exception as erro:
                            log(
                                f"[Portal guia {indice + 1}] Falha na preparação: "
                                f"{type(erro).__name__}: {erro}"
                            )
                            sessoes_portal.append(None)

                    log(
                        f"Formulários preparados em {sum(p is not None for p in sessoes_portal)} "
                        "guias; iniciando preenchimento concorrente."
                    )

                    def salvar_lote_portal(resultados_lote):
                        try:
                            for indice_linha, resultado in resultados_lote:
                                for coluna, valor in resultado.items():
                                    tabela.loc[indice_linha, coluna] = valor
                            _salvar_relatorio_resultados(tabela, caminho_relatorio)
                            caminho_sem_unidade = _salvar_relatorio_sem_unidade(
                                tabela,
                                caminho_relatorio_sem_unidade,
                            )
                            if caminho_sem_unidade:
                                log(
                                    "Planilha de pedidos sem unidade encontrada atualizada: "
                                    f"{caminho_sem_unidade}"
                                )
                        except Exception as erro:
                            log(
                                "Falha ao salvar o lote atual do Portal; os registros locais "
                                f"permanecem preservados: {type(erro).__name__}: {erro}"
                            )

                    try:
                        resultados = await _processar_lotes_portal_concorrentes(
                            lotes_portal,
                            browser,
                            context,
                            sessoes_portal,
                            registro,
                            registro_cliques_sem_id,
                            registro_sem_unidade,
                            log,
                            avancar_progresso_portal,
                            cliente,
                            ao_concluir_lote=salvar_lote_portal,
                        )
                    finally:
                        await context.close()
                        await browser.close()
                    return resultados

            resultados_portal = asyncio.run(executar_portal_concorrente())
            try:
                for indice_linha, resultado in resultados_portal:
                    for coluna, valor in resultado.items():
                        tabela.loc[indice_linha, coluna] = valor
                _salvar_relatorio_resultados(tabela, caminho_relatorio)
                caminho_sem_unidade = _salvar_relatorio_sem_unidade(
                    tabela,
                    caminho_relatorio_sem_unidade,
                )
                if caminho_sem_unidade:
                    log(
                        "Planilha de pedidos sem unidade encontrada atualizada: "
                        f"{caminho_sem_unidade}"
                    )
            except Exception as erro:
                log(
                    "Falha ao salvar os resultados concorrentes do Portal: "
                    f"{type(erro).__name__}: {erro}"
                )
        finally:
            pass

    if EVENTO_LIMITE_SOLICITACOES.is_set():
        log(
            "Limite horário de novas solicitações anônimas atingido no Portal. "
            "Nenhum novo ticket será aberto; vou registrar no Fraction os tickets "
            "confirmados antes da interrupção."
        )

    fila_fraction = [
        (cte, ticket_id)
        for cte, ticket_id in registro.listar_registros()
        if not registro_observacoes.contem(cte, ticket_id)
    ]
    log(
        f"{len(fila_fraction)} ticket(s) do registro local ainda precisam "
        "de observação no Fraction."
    )

    resultados_fraction = _registrar_observacoes_fraction(
        fila_fraction,
        registro_observacoes,
        log,
        atualizar_progresso,
    )
    if resultados_fraction:
        ctes_atualizados = tabela["Código CTE"].astype(str).str.strip()
        for cte, status in resultados_fraction.items():
            tabela.loc[ctes_atualizados.eq(cte), "Observação Fraction"] = status

    _salvar_relatorio_resultados(tabela, caminho_relatorio)
    caminho_sem_unidade = _salvar_relatorio_sem_unidade(
        tabela,
        caminho_relatorio_sem_unidade,
    )
    if caminho_sem_unidade:
        log(
            "Planilha de pedidos sem unidade encontrada salva em: "
            f"{caminho_sem_unidade}"
        )
    log(f"Relatório final salvo em: {caminho_relatorio}")
    if antes_atualizacao_geral:
        antes_atualizacao_geral()
    log("===== ATUALIZAÇÃO GERAL DE TICKETS ABERTOS =====")
    if atualizar_progresso:
        atualizar_progresso("TICKETS_ABERTOS", 0, 0)
    try:
        def progresso_tickets_abertos(atual: int, total: int) -> None:
            if atualizar_progresso:
                atualizar_progresso("TICKETS_ABERTOS", atual, total)

        atualizar_planilha_tickets_abertos_geral(
            log,
            atualizar_progresso=progresso_tickets_abertos,
        )
    except Exception as erro:
        log(
            "Não foi possível atualizar as planilhas gerais de tickets; "
            "a coleta foi interrompida: "
            f"{type(erro).__name__}: {erro}"
        )
    if cliente == "Decathlon":
        log("Atualizando a base consolidada Decathlon como última etapa.")
        _atualizar_planilha_tickets_abertos_decathlon(
            tabela,
            registro,
            log,
        )
    if atualizar_progresso:
        atualizar_progresso("CONCLUIDO", total_fila, total_fila)
    return tabela.loc[mascara_fila].drop(
        columns=["_Reprocessar clique sem ID"],
        errors="ignore",
    ).copy(), caminho_relatorio
