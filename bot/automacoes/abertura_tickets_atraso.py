"""Abre tickets independentes de atraso na entrega para a base Decathlon."""

from __future__ import annotations

import asyncio
import csv
import re
from datetime import date, datetime
from pathlib import Path
from threading import Lock
from typing import Callable

import pandas as pd
from playwright.async_api import TimeoutError as PlaywrightAsyncTimeoutError
from playwright.async_api import async_playwright

from automacoes.abertura_tickets_busca import (
    COLUNAS_TICKETS_ABERTOS,
    _login_fraction_async,
)
from servicos.portal_franqueado import (
    EVENTO_LIMITE_SOLICITACOES,
    LimiteSolicitacoesAnonimasError,
    OPCOES_REGIAO_POR_UF,
    abrir_proxima_solicitacao_async,
    abrir_sessao_portal_async,
    confirmar_campo_portal_async,
    normalizar_destino_para_pesquisa,
    normalizar_texto_portal as _normalizar,
    verificar_limite_solicitacoes_async,
    verificar_solicitacao_aberta_async,
)
from utils.config import (
    ABERTURA_TICKETS_BUSCA_SESSOES_SIMULTANEAS,
    ANEXO_CONTRATO_DECATHLON_ATRASO,
    ARQUIVO_REGISTRO_CRIACOES_SEM_ID_TICKETS_ATRASO,
    ARQUIVO_REGISTRO_CTES_SEM_UNIDADE_ATRASO,
    ARQUIVO_REGISTRO_OBSERVACOES_TICKETS_ATRASO,
    ARQUIVO_REGISTRO_PESQUISAS_TICKETS_ATRASO,
    ARQUIVO_REGISTRO_TICKETS_ATRASO,
    BASE_DECATHLON,
    FRACTION_PASSWORD,
    FRACTION_SESSOES_SIMULTANEAS,
    FRACTION_USER,
    HEADLESS,
    LOGS_TICKETS_ATRASO,
    PLANILHA_TICKETS_ABERTOS_DECATHLON,
    PLANILHA_TICKETS_ABERTOS_GERAL,
    PORTAL_DO_FRANQUEADO_PASSWORD,
    PORTAL_DO_FRANQUEADO_USER,
    RESULTADOS_TICKETS_ATRASO,
    SLOW_MO_MS,
    URL_FRACTION,
)
from utils.logs import criar_logger_execucao


TEXTO_SOLICITACAO_ATRASO = """Olá bom dia!!

Prezados,

Poderiam auxiliar remessa em atraso esta impactando muito no sla do cliente.

Solicitamos prioridade conforme contrato entre jadlog e decathlon

Atraso não excluirá a CONTRATADA DA RESPONSABILIDADE pelos danos ou prejuízos causados à CONTRATANTE e a terceiros, salvo se inequivocamente comprovada a ausência de responsabilidade da CONTRATADA.

Segue contrato em anexo


Att, Dalila Santos"""

COLUNAS_RESULTADO = (
    "Código CTE", "Nota Fiscal", "Pedido", "Previsão", "Status", "UF",
    "Cidade", "Destino", "Unidade Atual", "Volume", "Ticket ID",
)
COLUNAS_RELATORIO = (*COLUNAS_RESULTADO, "Resultado")
STATUS_ELEGIVEL_ATRASO = "ENTRADA"


class RegistroAtraso:
    """Registros TSV locais, com CTE e ticket, para evitar reabertura."""

    def __init__(self, caminho: Path, cabecalho: tuple[str, ...] = ("CTE", "Ticket")):
        self.caminho = Path(caminho)
        self.caminho.parent.mkdir(parents=True, exist_ok=True)
        self.cabecalho = cabecalho
        self.lock = Lock()
        self.dados: dict[str, set[str]] = {}
        self._ler()
        if not self.caminho.exists():
            self._gravar()

    def _ler(self) -> None:
        if not self.caminho.is_file():
            return
        with self.caminho.open(encoding="utf-8-sig", newline="") as arquivo:
            for linha in csv.DictReader(arquivo, delimiter="\t"):
                cte = str(linha.get("CTE") or "").strip()
                ticket = str(linha.get("Ticket") or linha.get("Ticket ID") or "").strip()
                if cte:
                    self.dados.setdefault(cte, set())
                    if ticket:
                        self.dados[cte].add(ticket)

    def _gravar(self) -> None:
        temporario = self.caminho.with_suffix(self.caminho.suffix + ".tmp")
        with temporario.open("w", encoding="utf-8", newline="") as arquivo:
            writer = csv.writer(arquivo, delimiter="\t", lineterminator="\n")
            writer.writerow(self.cabecalho)
            for cte, tickets in sorted(self.dados.items()):
                if len(self.cabecalho) == 1:
                    writer.writerow((cte,))
                elif tickets:
                    writer.writerows((cte, ticket) for ticket in sorted(tickets))
                else:
                    writer.writerow((cte, ""))
        temporario.replace(self.caminho)

    def registrar(self, cte: str, ticket: str = "") -> None:
        cte, ticket = str(cte).strip(), str(ticket).strip()
        if not cte:
            return
        with self.lock:
            self.dados.setdefault(cte, set())
            if ticket:
                self.dados[cte].add(ticket)
            self._gravar()

    def contem(self, cte: str) -> bool:
        return str(cte).strip() in self.dados

    def listar_registros(self) -> list[tuple[str, str]]:
        return [
            (cte, ticket)
            for cte, tickets in self.dados.items()
            for ticket in sorted(tickets)
            if ticket
        ]


def _normalizar_unidade(valor: object) -> str:
    return " ".join(_normalizar(str(valor or "")).split())


async def _preencher_descricao_atraso_async(page, log: Callable[[str], None]) -> None:
    """Preenche a descrição usando o nome mapeado e recupera editores rich text."""
    descricao = TEXTO_SOLICITACAO_ATRASO
    editor = page.get_by_role(
        "textbox", name="Editor editing area: main.", exact=True
    )
    try:
        await editor.wait_for(state="visible", timeout=5_000)
        quantidade = await editor.count()
        if quantidade != 1:
            raise RuntimeError(
                f"Editor de descrição ambíguo pelo nome mapeado ({quantidade} encontrados)."
            )
        await editor.fill(descricao, timeout=30_000)
        log("Descrição de atraso preenchida pelo textbox mapeado do editor.")
        return
    except PlaywrightAsyncTimeoutError:
        log(
            "O textbox mapeado 'Editor editing area: main.' não ficou visível; "
            "procurando o editor rich text na página e nos iframes."
        )

    seletores_editor = ('[contenteditable="true"]', 'body[contenteditable="true"]')
    for seletor in seletores_editor:
        candidatos = page.locator(seletor)
        for indice in range(await candidatos.count()):
            candidato = candidatos.nth(indice)
            try:
                if await candidato.is_visible():
                    await candidato.fill(descricao, timeout=30_000)
                    log(
                        "Descrição de atraso preenchida pelo editor rich text "
                        f"mapeado na página ({seletor})."
                    )
                    return
            except Exception as erro:
                log(
                    "Editor rich text da página não aceitou o preenchimento; "
                    f"tentando o próximo candidato ({type(erro).__name__})."
                )

    for frame in page.frames:
        if frame == page.main_frame:
            continue
        for seletor in seletores_editor:
            candidatos = frame.locator(seletor)
            for indice in range(await candidatos.count()):
                candidato = candidatos.nth(indice)
                try:
                    if await candidato.is_visible():
                        await candidato.fill(descricao, timeout=30_000)
                        log(
                            "Descrição de atraso preenchida pelo editor rich text "
                            f"mapeado no iframe ({seletor})."
                        )
                        return
                except Exception as erro:
                    log(
                        "Editor rich text do iframe não aceitou o preenchimento; "
                        f"tentando o próximo candidato ({type(erro).__name__})."
                    )

    raise RuntimeError(
        "Não localizei um editor visível para preencher a descrição do ticket de atraso."
    )


async def _anexar_contrato_atraso_async(page, anexo: Path, log: Callable[[str], None]) -> None:
    """Anexa o contrato mantendo o botão mapeado como primeira opção."""
    if not anexo.is_file():
        raise FileNotFoundError(f"Anexo de contrato não encontrado: {anexo}")

    # O botão acessível contém texto adicional na interface Zendesk
    # ("e solte aqui"); usar exact=False preserva o nome mapeado pelo usuário.
    botao = page.get_by_role(
        "button", name="Escolha um arquivo ou arraste", exact=False
    )
    await botao.wait_for(state="visible", timeout=30_000)
    if await botao.count() != 1:
        raise RuntimeError(
            f"O botão mapeado de anexo não é único ({await botao.count()} encontrados)."
        )

    # O controle mapeado envolve o input oculto real. Anexar diretamente nesse
    # filho evita depender do seletor nativo de arquivos e não confunde outros
    # inputs que possam existir no Zendesk.
    campo_arquivo = botao.locator('input[type="file"]')
    await campo_arquivo.wait_for(state="attached", timeout=10_000)
    if await campo_arquivo.count() != 1:
        raise RuntimeError(
            "O botão mapeado de anexo não contém um único input de arquivo."
        )
    await campo_arquivo.set_input_files(str(anexo), timeout=30_000)
    nome_definido = (
        await campo_arquivo.input_value(timeout=5_000)
    ).replace("\\", "/").split("/")[-1]
    if nome_definido and nome_definido != anexo.name:
        raise RuntimeError(
            f"O Portal selecionou '{nome_definido}', esperado '{anexo.name}'."
        )
    log(f"Contrato anexado pelo botão mapeado '{anexo.name}'.")


async def _capturar_id_ticket_atraso_async(page) -> str:
    """Captura o ID com a mesma sequência usada na abertura de buscas."""
    rotulo_id = page.get_by_text("ID", exact=True)
    try:
        await rotulo_id.wait_for(state="visible", timeout=10_000)
        if await rotulo_id.count() == 1:
            for profundidade in range(1, 13):
                ancestral = rotulo_id.locator(
                    "xpath=" + "/".join([".."] * profundidade)
                )
                try:
                    texto = await ancestral.inner_text(timeout=3_000)
                except Exception:
                    continue
                correspondencia = re.search(r"#\s*(\d+)", texto)
                if correspondencia:
                    return correspondencia.group(1)
    except Exception:
        pass

    # Mesmo fallback da automação de buscas: procura o par ID #número no texto
    # da página, sem capturar outros números exibidos no formulário.
    try:
        texto_pagina = await page.locator("body").inner_text(timeout=5_000)
    except Exception:
        texto_pagina = ""
    correspondencia = re.search(
        r"\bID\s*#\s*(\d{4,})\b", texto_pagina, flags=re.IGNORECASE
    )
    if correspondencia:
        return correspondencia.group(1)

    marcadores = page.get_by_text("#")
    for indice in range(min(await marcadores.count(), 20)):
        try:
            texto = await marcadores.nth(indice).inner_text(timeout=2_000)
        except Exception:
            continue
        correspondencia = re.search(r"#\s*(\d+)", texto)
        if correspondencia:
            return correspondencia.group(1)

    raise RuntimeError("A solicitação foi enviada, mas não localizei o ID do ticket.")


async def _abrir_sessao_atraso_com_retentativas(
    playwright, browser, context, numero_sessao: int, log, max_tentativas: int = 3
):
    """Reabre o fluxo Portal→Zendesk e limpa popups incompletos em caso de falha."""
    for tentativa in range(1, max_tentativas + 1):
        paginas_antes = set(context.pages)
        try:
            return await abrir_sessao_portal_async(
                playwright,
                browser,
                context,
                numero_sessao,
                log,
                timeout_formulario_ms=25_000,
            )
        except Exception as erro:
            paginas_novas = [pagina for pagina in context.pages if pagina not in paginas_antes]
            urls = []
            for pagina in paginas_novas:
                try:
                    urls.append(pagina.url)
                except Exception:
                    pass
            if any("/auth/" in url or "/access/unauthenticated" in url for url in urls):
                log(
                    f"[Portal guia {numero_sessao}] Zendesk redirecionou para autenticação "
                    "em vez do formulário."
                )
            for pagina in paginas_novas:
                try:
                    if not pagina.is_closed():
                        await pagina.close()
                except Exception:
                    pass
            log(
                f"[Portal guia {numero_sessao}] Não abriu o formulário "
                f"(tentativa {tentativa}/{max_tentativas}): "
                f"{type(erro).__name__}: {erro}"
            )
            if tentativa < max_tentativas:
                await asyncio.sleep(min(2 * tentativa, 5))
    return None


def carregar_fila_atraso(caminho: Path | str | None = None, hoje: date | None = None) -> pd.DataFrame:
    """Seleciona previsão vencida e mesma unidade de destino/unidade atual."""
    origem = Path(caminho) if caminho else BASE_DECATHLON / "base_decathlon.xlsx"
    if not origem.is_file():
        raise FileNotFoundError(f"Base Decathlon não encontrada: {origem}")
    tabela = pd.read_excel(origem, header=1, dtype=object).fillna("")
    aliases = {
        "Código": ("CODIGO", "CÓDIGO", "CODIGO CTE", "CÓDIGO CTE"),
        "Previsão": ("PREVISAO", "PREVISÃO", "DATA PREVISTA"),
        "Destino": ("DESTINO",),
        "Unidade Atual": ("UNIDADE ATUAL", "UNIDADE ATUALIZADA"),
        "UF": ("UF",),
        "Volume": ("VOLUME", "VOLUMES"),
        "Status": ("STATUS",),
        "Cidade": ("CIDADE",),
        "Nota Fiscal": ("NOTA FISCAL", "NF"),
        "Pedido": ("PEDIDO",),
    }
    normalizadas = {_normalizar(coluna): coluna for coluna in tabela.columns}
    renomear = {}
    for destino, opcoes in aliases.items():
        encontrada = next((normalizadas.get(_normalizar(opcao)) for opcao in opcoes
                           if normalizadas.get(_normalizar(opcao))), None)
        if encontrada:
            renomear[encontrada] = destino
    tabela = tabela.rename(columns=renomear)
    obrigatorias = {"Código", "Previsão", "Destino", "Unidade Atual", "UF"}
    faltantes = obrigatorias - set(tabela.columns)
    if faltantes:
        raise ValueError("Base Decathlon sem colunas: " + ", ".join(sorted(faltantes)))

    fila = tabela.copy()
    fila["Código CTE"] = fila["Código"].map(lambda valor: re.sub(r"\D", "", str(valor)))
    fila["Previsão normalizada"] = pd.to_datetime(
        fila["Previsão"], dayfirst=True, errors="coerce"
    )
    data_atual = pd.Timestamp(hoje or date.today()).normalize()
    fila["Destino normalizado"] = fila["Destino"].map(_normalizar_unidade)
    fila["Unidade normalizada"] = fila["Unidade Atual"].map(_normalizar_unidade)
    elegivel = (
        fila["Código CTE"].ne("")
        & fila["Previsão normalizada"].notna()
        & fila["Previsão normalizada"].dt.normalize().lt(data_atual)
        & fila["Destino normalizado"].ne("")
        & fila["Destino normalizado"].eq(fila["Unidade normalizada"])
    )
    if "Status" in fila:
        status_normalizado = fila["Status"].map(_normalizar)
        elegivel &= status_normalizado.eq(STATUS_ELEGIVEL_ATRASO)
    else:
        raise ValueError("Base Decathlon sem a coluna obrigatória: Status")
    fila = fila.loc[elegivel].copy()
    fila = fila.sort_values("Previsão normalizada", kind="stable")
    fila = fila.drop_duplicates("Código CTE", keep="first")
    return fila.reset_index(drop=True)


def _criar_caminho_resultado() -> Path:
    RESULTADOS_TICKETS_ATRASO.mkdir(parents=True, exist_ok=True)
    base = RESULTADOS_TICKETS_ATRASO / f"tickets_atraso_{datetime.now():%Y%m%d_%H%M%S}.xlsx"
    caminho, sequencia = base, 2
    while caminho.exists():
        caminho = base.with_name(f"{base.stem}_{sequencia}{base.suffix}")
        sequencia += 1
    return caminho


def _salvar_resultado(tabela: pd.DataFrame) -> Path:
    caminho = _criar_caminho_resultado()
    colunas = [*COLUNAS_RELATORIO]
    tabela.reindex(columns=colunas).to_excel(caminho, index=False, engine="openpyxl")
    return caminho


def _atualizar_base_tickets_decathlon(registro: RegistroAtraso, log) -> None:
    """Upsert dos tickets de atraso na base consolidada compartilhada."""
    caminho = PLANILHA_TICKETS_ABERTOS_DECATHLON
    caminho.parent.mkdir(parents=True, exist_ok=True)
    historico: dict[tuple[str, str], dict[str, object]] = {}
    if caminho.is_file():
        try:
            existentes = pd.read_excel(
                caminho,
                sheet_name="Tickets abertos",
                dtype=object,
                keep_default_na=False,
                engine="openpyxl",
            )
            if "Tipo do ticket" not in existentes:
                existentes["Tipo do ticket"] = "Busca"
            for linha in existentes.to_dict(orient="records"):
                chave = re.sub(r"\D", "", str(linha.get("Código CTE") or ""))
                ticket = str(linha.get("Ticket ID") or "").strip()
                if chave and ticket:
                    historico[(chave, ticket)] = linha
        except Exception as erro:
            log(f"Não consegui ler a base consolidada Decathlon; não será sobrescrita: {type(erro).__name__}: {erro}")
            return

    dados_base: dict[str, dict[str, object]] = {}
    caminho_base = BASE_DECATHLON / "base_decathlon.xlsx"
    if caminho_base.is_file():
        base = pd.read_excel(caminho_base, header=1, dtype=object).fillna("")
        colunas = {_normalizar(nome): nome for nome in base.columns}
        nome_cte = next((colunas.get(_normalizar(nome)) for nome in ("Código", "Código CTE", "CTE") if colunas.get(_normalizar(nome))), None)
        if nome_cte:
            for linha in base.to_dict(orient="records"):
                cte = re.sub(r"\D", "", str(linha.get(nome_cte) or ""))
                if cte:
                    dados_base.setdefault(cte, linha)

    dados_gerais: dict[tuple[str, str], dict[str, object]] = {}
    por_cte: dict[str, dict[str, object]] = {}
    if PLANILHA_TICKETS_ABERTOS_GERAL.is_file():
        try:
            geral = pd.read_excel(
                PLANILHA_TICKETS_ABERTOS_GERAL,
                sheet_name="Tickets abertos",
                dtype=object,
                keep_default_na=False,
                engine="openpyxl",
            )
            for linha in geral.to_dict(orient="records"):
                cte = re.sub(r"\D", "", str(linha.get("Número da Remessa") or ""))
                ticket = str(linha.get("ID") or "").strip().lstrip("#")
                if cte:
                    por_cte.setdefault(cte, linha)
                    if ticket:
                        dados_gerais[(cte, ticket)] = linha
        except Exception as erro:
            log(f"Não consegui sincronizar status/data da base geral de tickets: {type(erro).__name__}: {erro}")

    hoje = pd.Timestamp(date.today())
    for cte, ticket in registro.listar_registros():
        chave = re.sub(r"\D", "", cte)
        if not chave or not ticket:
            continue
        atual = dados_base.get(chave, {})
        anterior = historico.get((chave, ticket), {})
        linha = dict(anterior)
        linha.update({
            "Código CTE": cte,
            "Ticket ID": ticket,
            "Tipo do ticket": "Atraso na entrega",
            "Nota Fiscal": atual.get("Nota Fiscal", anterior.get("Nota Fiscal", "")),
            "Pedido": atual.get("Pedido", anterior.get("Pedido", "")),
            "Status da remessa": atual.get("Status", anterior.get("Status da remessa", "")),
            "UF": atual.get("UF", anterior.get("UF", "")),
            "Cidade": atual.get("Cidade", anterior.get("Cidade", "")),
            "Destino": atual.get("Destino", anterior.get("Destino", "")),
            "Unidade Atual": atual.get("Unidade Atual", anterior.get("Unidade Atual", "")),
            "Volume": atual.get("Volume", anterior.get("Volume", "")),
            "Dt Evento": atual.get("Dt Evento", anterior.get("Dt Evento", "")),
            "Status atual": atual.get("Status", anterior.get("Status atual", "")),
            "Dt Evento atual": atual.get("Dt Evento", anterior.get("Dt Evento atual", "")),
            "Unidade Atual (base atual)": atual.get("Unidade Atual", anterior.get("Unidade Atual (base atual)", "")),
        })
        evento = pd.to_datetime(linha.get("Dt Evento atual", ""), dayfirst=True, errors="coerce")
        linha["Dias sem movimentar atuais"] = int((hoje - evento.normalize()).days) if not pd.isna(evento) else anterior.get("Dias sem movimentar atuais", "")
        geral = dados_gerais.get((chave, ticket)) or por_cte.get(chave, {})
        for campo in ("Data da criação", "Data da atualização", "Status"):
            if geral.get(campo) not in (None, ""):
                linha[campo] = geral[campo]
        historico[(chave, ticket)] = linha

    consolidado = pd.DataFrame(
        list(historico.values()),
        columns=COLUNAS_TICKETS_ABERTOS,
    )
    temporario = caminho.with_name(f".{caminho.stem}.tmp.xlsx")
    try:
        with pd.ExcelWriter(temporario, engine="openpyxl") as escritor:
            consolidado.to_excel(escritor, sheet_name="Tickets abertos", index=False)
        temporario.replace(caminho)
    except Exception as erro:
        temporario.unlink(missing_ok=True)
        log(f"Não consegui atualizar {caminho}: {type(erro).__name__}: {erro}")
        return
    log(f"Base consolidada de tickets Decathlon atualizada: {len(consolidado)} linha(s), com tipo de ticket.")


async def _preencher_atraso(page, linha: pd.Series, numero: int, log: Callable[[str], None], registro: RegistroAtraso, cliques_sem_id: RegistroAtraso) -> dict[str, str]:
    cte = str(linha["Código CTE"])
    uf = str(linha["UF"]).strip()
    destino = normalizar_destino_para_pesquisa(str(linha["Destino"]).strip())
    await verificar_limite_solicitacoes_async(page)
    campo_cte = page.get_by_role("textbox", name="Número da Remessa", exact=True)
    await campo_cte.wait_for(state="visible", timeout=60_000)
    await campo_cte.fill(cte, timeout=60_000)
    await confirmar_campo_portal_async(page, "Número da Remessa", log)
    existente = await verificar_solicitacao_aberta_async(page, cte, 60_000)
    if existente:
        ticket_id = str(existente.get("Ticket ID") or "")
        if ticket_id:
            registro.registrar(cte, ticket_id)
        return {"Ticket ID": ticket_id, "Resultado": str(existente.get("Resultado do ticket") or "Solicitação existente")}

    # Segue os gatilhos mapeados no formulário de atraso. O placeholder nth(3)
    # corresponde ao campo Assunto nessa tela; após escolhê-lo, o mesmo
    # placeholder passa a ser o campo Região.
    placeholders = page.locator("div").filter(has_text=re.compile(r"^-Selecionar uma opção$"))
    assunto_gatilho = placeholders.nth(3)
    await assunto_gatilho.wait_for(state="visible", timeout=30_000)
    await assunto_gatilho.click(timeout=30_000)
    assunto = page.get_by_text("Atraso na entrega", exact=True)
    await assunto.wait_for(state="visible", timeout=30_000)
    if await assunto.count() != 1:
        raise RuntimeError("A opção 'Atraso na entrega' está ambígua no formulário.")
    await assunto.click(timeout=30_000)
    await confirmar_campo_portal_async(page, "Assunto", log)

    uf_normalizada = _normalizar(uf).upper()
    rotulo_uf = OPCOES_REGIAO_POR_UF.get(uf_normalizada)
    if not rotulo_uf:
        raise ValueError(f"UF '{uf}' não tem opção de Região mapeada no portal.")
    placeholders = page.locator("div").filter(has_text=re.compile(r"^-Selecionar uma opção$"))
    regiao_gatilho = placeholders.nth(3)
    await regiao_gatilho.wait_for(state="visible", timeout=30_000)
    await regiao_gatilho.click(timeout=30_000)
    opcao_uf = page.get_by_text(rotulo_uf, exact=True)
    await opcao_uf.wait_for(state="visible", timeout=30_000)
    if await opcao_uf.count() != 1:
        raise RuntimeError(f"A opção de Região '{rotulo_uf}' está ambígua.")
    await opcao_uf.click(timeout=30_000)
    uf_selecionada = rotulo_uf
    await confirmar_campo_portal_async(page, "Região", log)

    placeholder_franquia = page.get_by_text("-Selecionar uma opção", exact=True)
    await placeholder_franquia.wait_for(state="visible", timeout=30_000)
    if await placeholder_franquia.count() != 1:
        raise RuntimeError("O placeholder do campo Franquia não é único.")
    await placeholder_franquia.click(timeout=30_000)
    campo_franquia = page.get_by_role("combobox", name="Franquia", exact=True)
    await campo_franquia.wait_for(state="visible", timeout=60_000)
    await campo_franquia.fill(destino, timeout=60_000)
    opcoes_franquia = page.get_by_role("option")
    await opcoes_franquia.first.wait_for(state="visible", timeout=30_000)
    textos_franquia = [
        texto.strip() for texto in await opcoes_franquia.all_text_contents() if texto.strip()
    ]
    destino_normalizado = _normalizar(destino)
    destino_sem_numero = re.sub(r"\s+\d+$", "", destino_normalizado)

    def corresponde_destino(texto: str) -> bool:
        opcao_normalizada = _normalizar(texto)
        return (
            opcao_normalizada in {destino_normalizado, destino_sem_numero}
            or opcao_normalizada.startswith(f"{destino_normalizado} (")
            or opcao_normalizada.startswith(f"{destino_sem_numero} (")
        )

    correspondencias = [
        texto for texto in textos_franquia
        if corresponde_destino(texto)
    ]
    if len(correspondencias) != 1:
        raise RuntimeError(
            f"Esperava uma opção de Franquia para '{destino}', encontrei "
            f"{len(correspondencias)}: {'; '.join(textos_franquia)}"
        )
    franquia_selecionada = correspondencias[0]
    await page.get_by_role("option", name=franquia_selecionada, exact=True).click(timeout=30_000)
    await confirmar_campo_portal_async(page, "Franquia", log)

    principal = page.get_by_role("main")
    await principal.wait_for(state="visible", timeout=30_000)
    await principal.click(timeout=30_000)
    texto_cabecalho = page.get_by_text(
        "Jadlog Logística Enviar uma solicitação Enviar uma solicitação Os campos",
        exact=False,
    )
    try:
        await texto_cabecalho.wait_for(state="visible", timeout=5_000)
        await texto_cabecalho.click(timeout=15_000)
    except PlaywrightAsyncTimeoutError:
        # O texto agregado pode variar com o conteúdo do cabeçalho; o clique
        # no main acima já tira o foco do combobox sem trocar o campo mapeado.
        log("Texto agregado do cabeçalho não encontrado; foco retirado pelo clique em main.")

    editor = page.get_by_role("textbox", name="Editor editing area: main.", exact=True)
    try:
        await editor.wait_for(state="visible", timeout=2_500)
        if await editor.count() != 1:
            raise RuntimeError("Editor de descrição ambíguo pelo nome mapeado.")
        await editor.click(timeout=10_000)
    except PlaywrightAsyncTimeoutError:
        log(
            "O textbox 'Editor editing area: main.' não apareceu nesta página; "
            "vou localizar o editor rich text da solicitação."
        )
    await _preencher_descricao_atraso_async(page, log)
    await confirmar_campo_portal_async(page, "descrição da solicitação", log)

    anexo = ANEXO_CONTRATO_DECATHLON_ATRASO
    await _anexar_contrato_atraso_async(page, anexo, log)
    existente = await verificar_solicitacao_aberta_async(page, cte, 1_500)
    if existente:
        ticket_id = str(existente.get("Ticket ID") or "")
        if ticket_id:
            registro.registrar(cte, ticket_id)
        return {"Ticket ID": ticket_id, "Resultado": str(existente.get("Resultado do ticket") or "Solicitação existente")}

    if not _normalizar(uf_selecionada).endswith(f" - {_normalizar(uf)}"):
        raise RuntimeError(f"Região selecionada diverge da UF {uf}: {uf_selecionada}")
    franquia_normalizada = _normalizar(franquia_selecionada)
    if not (
        franquia_normalizada in {destino_normalizado, destino_sem_numero}
        or franquia_normalizada.startswith(f"{destino_normalizado} (")
        or franquia_normalizada.startswith(f"{destino_sem_numero} (")
    ):
        raise RuntimeError(f"Franquia selecionada diverge do destino {destino}: {franquia_selecionada}")

    botao_enviar = page.get_by_role("button", name="Enviar", exact=True)
    await botao_enviar.wait_for(state="visible", timeout=60_000)
    if await botao_enviar.count() != 1:
        raise RuntimeError("O botão mapeado 'Enviar' não é único no formulário.")
    if not await botao_enviar.is_enabled():
        return {"Ticket ID": "", "Resultado": "Não enviado: botão desabilitado pelo Portal"}
    try:
        await botao_enviar.click(timeout=60_000)
    except Exception as erro:
        # Um timeout durante o clique pode ocorrer depois de o Zendesk receber
        # o envio. Marcar como incerto evita reenviar e criar duplicata na hora.
        cliques_sem_id.registrar(cte)
        log(f"CTE {cte}: resultado do clique em Enviar incerto; marcado para conferência: {erro}")
        return {"Ticket ID": "", "Resultado": "Envio incerto; CTE protegido contra reenvio"}
    log(f"CTE {cte}: formulário de atraso enviado.")
    ticket_id = ""
    try:
        ticket_id = await _capturar_id_ticket_atraso_async(page)
    except Exception:
        ticket_id = ""
    if not ticket_id:
        cliques_sem_id.registrar(cte)
        return {"Ticket ID": "", "Resultado": "Enviado; ID não capturado"}
    registro.registrar(cte, ticket_id)
    log(f"CTE {cte}: ticket de atraso {ticket_id} criado.")
    return {"Ticket ID": ticket_id, "Resultado": "Criado"}


async def _executar_portal(fila: pd.DataFrame, log: Callable[[str], None], progresso) -> pd.DataFrame:
    registro = RegistroAtraso(ARQUIVO_REGISTRO_TICKETS_ATRASO)
    pesquisas = RegistroAtraso(ARQUIVO_REGISTRO_PESQUISAS_TICKETS_ATRASO)
    sem_id = RegistroAtraso(
        ARQUIVO_REGISTRO_CRIACOES_SEM_ID_TICKETS_ATRASO,
        cabecalho=("CTE",),
    )
    RegistroAtraso(
        ARQUIVO_REGISTRO_CTES_SEM_UNIDADE_ATRASO,
        cabecalho=("CTE",),
    )
    RegistroAtraso(ARQUIVO_REGISTRO_OBSERVACOES_TICKETS_ATRASO)
    fila_nova = fila.loc[
        ~fila["Código CTE"].map(registro.contem)
        & ~fila["Código CTE"].map(sem_id.contem)
    ].copy()
    if len(fila_nova) != len(fila):
        log(
            f"{len(fila) - len(fila_nova)} CTE(s) já registrados como ticket criado "
            "ou envio sem ID no estado local; removidos da fila para evitar duplicidade."
        )
    if fila_nova.empty:
        return pd.DataFrame(columns=[*fila.columns, "Ticket ID", "Resultado"])

    limite_guias = min(ABERTURA_TICKETS_BUSCA_SESSOES_SIMULTANEAS, len(fila_nova))
    resultados: list[dict[str, str] | None] = [None] * len(fila_nova)
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=False, slow_mo=SLOW_MO_MS, args=["--start-minimized"])
        context = await browser.new_context(no_viewport=True)
        try:
            paginas = []
            for numero in range(1, limite_guias + 1):
                pagina = await _abrir_sessao_atraso_com_retentativas(
                    playwright, browser, context, numero, log
                )
                if pagina is not None:
                    paginas.append(pagina)
                else:
                    log(
                        f"[Portal guia {numero}] Indisponível após as tentativas; "
                        "o lote será processado pelas guias prontas."
                    )
            total_guias = len(paginas)
            if not total_guias:
                raise RuntimeError(
                    "Nenhuma guia do Portal conseguiu abrir o formulário após 3 tentativas; "
                    "nenhum ticket de atraso foi enviado."
                )
            log(f"Portal do Franqueado aberto em uma janela com {len(paginas)} guia(s) para tickets de atraso.")

            async def worker(indice_guia: int) -> None:
                page = paginas[indice_guia]
                for indice in range(indice_guia, len(fila_nova), total_guias):
                    linha = fila_nova.iloc[indice]
                    cte = str(linha["Código CTE"])
                    progresso("PORTAL_ATRASO", indice + 1, len(fila_nova))
                    log(f"[Atraso guia {indice_guia + 1}] Pedido {indice + 1}/{len(fila_nova)}: CTE {cte}.")
                    try:
                        resultado = await _preencher_atraso(page, linha, indice + 1, log, registro, sem_id)
                        resultados[indice] = resultado
                        if resultado.get("Ticket ID") and resultado.get("Resultado") != "Criado":
                            pesquisas.registrar(cte, resultado["Ticket ID"])
                    except LimiteSolicitacoesAnonimasError:
                        raise
                    except Exception as erro:
                        resultados[indice] = {"Ticket ID": "", "Resultado": f"Falha: {type(erro).__name__}: {erro}"}
                        log(f"CTE {cte}: falha no formulário de atraso: {type(erro).__name__}: {erro}")
                    if indice + total_guias < len(fila_nova):
                        try:
                            # Sempre abra um formulário limpo: depois de uma
                            # falha antes do envio, o assunto/região/franquia
                            # continuam selecionados e não há mais placeholder
                            # para o próximo CTE.
                            await abrir_proxima_solicitacao_async(page, False, log)
                        except Exception as erro:
                            log(
                                f"Guia {indice_guia + 1}: não abriu formulário seguinte: "
                                f"{type(erro).__name__}: {erro}; tentando recuperar a guia."
                            )
                            try:
                                if not page.is_closed():
                                    await page.close()
                            except Exception:
                                pass
                            pagina_recuperada = await _abrir_sessao_atraso_com_retentativas(
                                playwright, browser, context, indice_guia + 1, log
                            )
                            if pagina_recuperada is None:
                                for indice_pendente in range(
                                    indice + total_guias, len(fila_nova), total_guias
                                ):
                                    linha_pendente = fila_nova.iloc[indice_pendente]
                                    resultados[indice_pendente] = {
                                        "Ticket ID": "",
                                        "Resultado": "Não processado: guia do Portal indisponível após tentativas",
                                    }
                                    log(
                                        f"CTE {linha_pendente['Código CTE']}: não processado; "
                                        "a guia do Portal não foi recuperada."
                                    )
                                break
                            page = pagina_recuperada

            falhas = await asyncio.gather(
                *(worker(indice) for indice in range(total_guias)),
                return_exceptions=True,
            )
            for falha in falhas:
                if isinstance(falha, LimiteSolicitacoesAnonimasError):
                    log(f"Limite de novas solicitações atingido; fila de atraso interrompida: {falha}")
                elif isinstance(falha, BaseException):
                    log(f"Falha na guia de atraso: {type(falha).__name__}: {falha}")
        finally:
            await context.close()
            await browser.close()

    final = fila_nova.copy()
    final["Ticket ID"] = [item.get("Ticket ID", "") if item else "" for item in resultados]
    final["Resultado"] = [item.get("Resultado", "Não processado") if item else "Não processado" for item in resultados]
    return final


async def _preencher_observacao_fraction(page, cte: str, ticket_id: str) -> None:
    await page.get_by_role("link", name="Consultas", exact=True).click(timeout=60_000)
    await page.get_by_role("link", name="Pesquisar", exact=True).click(timeout=60_000)
    campo_cte = page.locator('[id="frmPesquisa:cte"]')
    await campo_cte.wait_for(state="visible", timeout=30_000)
    await campo_cte.fill(cte, timeout=30_000)
    await page.get_by_role("button", name="Processar", exact=True).click(timeout=60_000)
    botao_observacao = page.get_by_role("button", name="Incluir Observação", exact=True)
    await botao_observacao.wait_for(state="visible", timeout=120_000)
    await botao_observacao.click(timeout=30_000)
    campo_observacao = page.locator('[id="form_add_obs:descObsv"]')
    await campo_observacao.wait_for(state="visible", timeout=30_000)
    await campo_observacao.fill(f"Atraso na entrega #{ticket_id}", timeout=30_000)
    await page.get_by_role("button", name="Salvar", exact=True).click(timeout=30_000)
    await page.wait_for_timeout(1_000)


async def _registrar_observacoes_fraction(tickets: list[tuple[str, str]], log, progresso) -> None:
    registro = RegistroAtraso(ARQUIVO_REGISTRO_OBSERVACOES_TICKETS_ATRASO)
    pendentes = [(cte, ticket) for cte, ticket in tickets if ticket and not registro.contem(cte)]
    if not pendentes:
        log("Fraction: não há observações de atraso pendentes.")
        return
    quantidade_guias = min(FRACTION_SESSOES_SIMULTANEAS, len(pendentes))
    resultados: dict[str, str] = {}
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            headless=HEADLESS,
            slow_mo=SLOW_MO_MS,
            args=[] if HEADLESS else ["--start-minimized"],
        )
        context = await browser.new_context(no_viewport=True)
        try:
            paginas = [await context.new_page() for _ in range(quantidade_guias)]
            log(f"Fraction aberto em uma janela com {len(paginas)} guia(s) para observações de atraso.")
            for page in paginas:
                await _login_fraction_async(page, log)

            async def worker(indice_guia: int) -> None:
                page = paginas[indice_guia]
                for indice in range(indice_guia, len(pendentes), quantidade_guias):
                    cte, ticket_id = pendentes[indice]
                    progresso("FRACTION_ATRASO", indice + 1, len(pendentes))
                    erro_final = None
                    for tentativa in range(1, 6):
                        try:
                            await _preencher_observacao_fraction(page, cte, ticket_id)
                            registro.registrar(cte, ticket_id)
                            resultados[cte] = "Registrada"
                            erro_final = None
                            log(f"CTE {cte}: observação Atraso na entrega #{ticket_id} registrada no Fraction.")
                            break
                        except Exception as erro:
                            erro_final = erro
                            log(f"Fraction CTE {cte}, tentativa {tentativa}/5 falhou: {type(erro).__name__}: {erro}")
                            if tentativa < 5:
                                await page.goto(URL_FRACTION, wait_until="domcontentloaded", timeout=120_000)
                                await _login_fraction_async(page, log)
                    if erro_final:
                        resultados[cte] = f"Falha: {type(erro_final).__name__}: {erro_final}"

            falhas = await asyncio.gather(
                *(worker(indice) for indice in range(quantidade_guias)),
                return_exceptions=True,
            )
            for falha in falhas:
                if isinstance(falha, BaseException):
                    log(f"Falha na guia Fraction de atraso: {type(falha).__name__}: {falha}")
        finally:
            await context.close()
            await browser.close()


def executar_automacao(
    log: Callable[[str], None] = print,
    atualizar_progresso: Callable[[str, int, int], None] | None = None,
    caminho_base: Path | str | None = None,
) -> tuple[pd.DataFrame, Path]:
    """Abre tickets de atraso elegíveis usando uma janela do Portal com várias guias."""
    log, caminho_log = criar_logger_execucao(
        "abertura_tickets_atraso",
        log_visual=log,
    )
    EVENTO_LIMITE_SOLICITACOES.clear()
    RESULTADOS_TICKETS_ATRASO.mkdir(parents=True, exist_ok=True)
    LOGS_TICKETS_ATRASO.mkdir(parents=True, exist_ok=True)
    log(f"Execução da automação de atraso iniciada. Log: {caminho_log}")
    RegistroAtraso(ARQUIVO_REGISTRO_TICKETS_ATRASO)
    RegistroAtraso(ARQUIVO_REGISTRO_PESQUISAS_TICKETS_ATRASO)
    RegistroAtraso(
        ARQUIVO_REGISTRO_CRIACOES_SEM_ID_TICKETS_ATRASO,
        cabecalho=("CTE",),
    )
    RegistroAtraso(
        ARQUIVO_REGISTRO_CTES_SEM_UNIDADE_ATRASO,
        cabecalho=("CTE",),
    )
    RegistroAtraso(ARQUIVO_REGISTRO_OBSERVACOES_TICKETS_ATRASO)
    fila = carregar_fila_atraso(caminho_base)
    log(f"{len(fila)} CTE(s) atendem aos critérios de atraso (previsão vencida e destino igual à unidade atual).")
    if atualizar_progresso:
        progresso = atualizar_progresso
    else:
        progresso = lambda _fase, _atual, _total: None
    if fila.empty:
        final = pd.DataFrame(columns=COLUNAS_RELATORIO)
    elif not PORTAL_DO_FRANQUEADO_USER or not PORTAL_DO_FRANQUEADO_PASSWORD:
        log(
            "Abertura de atraso não iniciada: configure "
            "PORTAL_DO_FRANQUEADO_USER e PORTAL_DO_FRANQUEADO_PASSWORD."
        )
        final = fila.copy()
        final["Ticket ID"] = ""
        final["Resultado"] = "Não processado: credenciais do Portal não configuradas"
    else:
        try:
            final = asyncio.run(_executar_portal(fila, log, progresso))
        except Exception as erro:
            log(
                "A etapa do Portal falhou antes de concluir a fila de atraso; "
                "os CTEs não confirmados serão mantidos sem ticket no relatório: "
                f"{type(erro).__name__}: {erro}"
            )
            final = fila.copy()
            final["Ticket ID"] = ""
            final["Resultado"] = (
                f"Não processado: falha ao abrir o Portal ({type(erro).__name__})"
            )
    tickets = RegistroAtraso(ARQUIVO_REGISTRO_TICKETS_ATRASO).listar_registros()
    if tickets and FRACTION_USER and FRACTION_PASSWORD:
        log("Iniciando o registro no Fraction dos tickets de atraso com ID confirmado.")
        try:
            asyncio.run(_registrar_observacoes_fraction(tickets, log, progresso))
        except Exception as erro:
            log(f"Falha no registro de observações de atraso no Fraction: {type(erro).__name__}: {erro}")
    elif tickets:
        log("Fraction ignorado: FRACTION_USER ou FRACTION_PASSWORD não configurados.")
    _atualizar_base_tickets_decathlon(
        RegistroAtraso(ARQUIVO_REGISTRO_TICKETS_ATRASO),
        log,
    )
    criados = int(final.get("Resultado", pd.Series(dtype=str)).eq("Criado").sum())
    caminho = _salvar_resultado(final)
    log(
        f"Resultado de tickets de atraso: {criados} ticket(s) criados nesta execução, "
        f"{len(final) - criados} outro(s) resultado(s) registrado(s). Planilha: {caminho}"
    )
    return final, caminho


if __name__ == "__main__":
    executar_automacao()
