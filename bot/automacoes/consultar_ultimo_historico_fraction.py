"""Consulta o último evento do Histórico do Fraction para cada CTE da planilha."""

from __future__ import annotations

import asyncio
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
import re
import time
import unicodedata
from typing import Callable

import pandas as pd
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright
from playwright.async_api import async_playwright

from servicos.fraction import (
    CredenciaisFractionInvalidasError,
    executar_com_retentativas_fraction,
    fechar_recurso_playwright_seguro,
    login_fraction,
    pesquisar_cte_fraction,
    recuperar_sessao_fraction,
)
from utils.config import (
    FRACTION_PASSWORD,
    FRACTION_SESSOES_SIMULTANEAS,
    FRACTION_USER,
    HEADLESS,
    PASTA_RESULTADOS,
    SLOW_MO_MS,
    URL_FRACTION,
    variaveis_faltantes,
)
from utils.logs import criar_logger_execucao


NOME_AUTOMACAO = "consulta_ultimo_historico_fraction"
COLUNAS_CTE = (
    "CTE",
    "Código CTE",
    "Codigo CTE",
    "Código",
    "Codigo",
    "Remessa",
    "Número da Remessa",
    "Numero da Remessa",
)
COLUNAS_RESULTADO = ("Pedido", "Último histórico")
MAX_TENTATIVAS_SESSAO = 3
MAX_TENTATIVAS_CONSULTA = 5
MAX_CICLOS_CONSULTA = 3


def _normalizar_cabecalho(valor: object) -> str:
    texto = unicodedata.normalize("NFKD", str(valor or "").strip())
    texto = "".join(caractere for caractere in texto if not unicodedata.combining(caractere))
    return " ".join(texto.upper().split())


def _normalizar_cte(valor: object) -> str:
    if valor is None or pd.isna(valor):
        return ""
    if isinstance(valor, float) and valor.is_integer():
        valor = str(int(valor))
    texto = str(valor).strip()
    if re.fullmatch(r"\d+\.0", texto):
        texto = texto[:-2]
    return re.sub(r"\D", "", texto)


def _ler_ctes(caminho: Path, coluna_solicitada: str | None) -> list[str]:
    if not caminho.is_file():
        raise FileNotFoundError(f"Planilha não encontrada: {caminho}")
    if caminho.suffix.casefold() != ".xlsx":
        raise ValueError("A planilha de entrada precisa estar no formato .xlsx.")

    tabela = pd.read_excel(caminho, dtype=object)
    tabela = tabela.where(pd.notna(tabela), "")
    if tabela.empty and len(tabela.columns) == 0:
        raise ValueError("A planilha não tem cabeçalhos na primeira linha.")

    mapa_colunas = {_normalizar_cabecalho(coluna): coluna for coluna in tabela.columns}
    if coluna_solicitada:
        coluna_real = mapa_colunas.get(_normalizar_cabecalho(coluna_solicitada))
        if coluna_real is None:
            raise ValueError(
                f"Não encontrei a coluna '{coluna_solicitada}'. "
                f"Cabeçalhos disponíveis: {', '.join(map(str, tabela.columns))}"
            )
    else:
        coluna_real = next(
            (
                mapa_colunas[_normalizar_cabecalho(candidata)]
                for candidata in COLUNAS_CTE
                if _normalizar_cabecalho(candidata) in mapa_colunas
            ),
            None,
        )
        if coluna_real is None:
            raise ValueError(
                "Não encontrei a coluna do CTE. Use --coluna para indicar o cabeçalho. "
                f"Cabeçalhos disponíveis: {', '.join(map(str, tabela.columns))}"
            )

    ctes = list(dict.fromkeys(
        cte
        for valor in tabela[coluna_real]
        if (cte := _normalizar_cte(valor))
    ))
    if not ctes:
        raise ValueError(f"A coluna '{coluna_real}' não contém CTEs válidos.")
    return ctes


def _aguardar_resultado_consulta(page) -> None:
    page.wait_for_function(
        """() => {
            const texto = document.body?.innerText || "";
            const normalizado = texto.normalize("NFD")
                .replace(/[\\u0300-\\u036f]/g, "").toUpperCase();
            const conhecimento = /CONHECIMENTO\\s*:\\s*\\d+/.test(normalizado);
            const historico = document.querySelector('[id$="trackHistorico"]');
            return conhecimento || Boolean(historico);
        }""",
        timeout=120_000,
        polling=300,
    )


def _capturar_ultima_atualizacao(
    page,
    pedido: str,
    log: Callable[[str], None],
) -> dict[str, str]:
    container = page.locator('[id$="trackHistorico"]').first
    tabela = container.get_by_role("grid").first
    try:
        tabela_visivel = tabela.is_visible()
    except Exception:
        tabela_visivel = False
    if not tabela_visivel:
        # A seção é um expander do próprio Fraction. Algumas páginas deixam
        # o cabeçalho visível e mantêm a tabela recolhida até este clique.
        log(f"Pedido {pedido}: seção Histórico recolhida; expandindo.")
        page.get_by_text("Histórico", exact=True).first.click(timeout=30_000)
    tabela.wait_for(state="visible", timeout=30_000)
    # Leia todas as linhas do DOM numa única chamada. A quantidade de eventos
    # muda por pedido e não deve ser codificada no seletor nem em índices.
    eventos_dom = tabela.evaluate(
        """el => {
            const headers = Array.from(el.querySelectorAll("thead th"), th =>
                (th.getAttribute("aria-label") || th.innerText || "").trim()
            );
            const rows = Array.from(el.querySelectorAll("tbody tr"), tr =>
                Array.from(tr.querySelectorAll("td"), td =>
                    (td.innerText || "").replace(/\\s+/g, " ").trim()
                )
            );
            return {headers, rows};
        }"""
    )
    nomes_colunas = [" ".join(nome.split()) for nome in eventos_dom["headers"]]
    # Linhas e contagem são registradas como sinais visíveis de que a consulta
    # realmente chegou à tabela (a quantidade de registros varia por pedido).
    eventos: list[tuple[datetime | None, int, dict[str, str]]] = []
    for indice, valores in enumerate(eventos_dom["rows"]):
        if len(valores) < len(nomes_colunas):
            continue
        evento = dict(zip(nomes_colunas, valores))
        if not any(valor.strip() for valor in evento.values()):
            continue
        data_hora = None
        try:
            data_hora = datetime.strptime(
                f"{evento.get('Data', '')} {evento.get('Hora', '')}",
                "%d/%m/%Y %H:%M",
            )
        except ValueError:
            pass
        eventos.append((data_hora, indice, evento))

    log(f"Pedido {pedido}: tabela lida com {len(eventos)} registro(s) de histórico.")

    resultado = {coluna: "" for coluna in COLUNAS_RESULTADO}
    resultado["Pedido"] = pedido
    if not eventos:
        resultado["Último histórico"] = "Sem histórico"
        return resultado

    # Ordena pela data/hora; se o portal trouxer uma data inesperada, usa a
    # última linha apresentada na tabela como alternativa.
    evento = max(
        eventos,
        key=lambda item: (
            item[0] is not None,
            item[0] or datetime.min,
            item[1],
        ),
    )[2]
    partes = (
        evento.get("Data", ""),
        evento.get("Hora", ""),
        evento.get("Unidade", ""),
        evento.get("Operação", ""),
        evento.get("Ponto Destino", ""),
    )
    resultado["Último histórico"] = " | ".join(parte for parte in partes if parte)
    return resultado


def _consultar_pedido(page, pedido: str, log: Callable[[str], None]) -> dict[str, str]:
    # Usa a pesquisa unitária já existente do Fraction; o cabeçalho da coluna
    # de origem pode dizer CTE, mas os valores desta base identificam pedidos.
    log(f"Pedido {pedido}: enviando pesquisa unitária no Fraction.")
    pesquisar_cte_fraction(page, pedido, log)
    log(f"Pedido {pedido}: aguardando o resultado da pesquisa.")
    _aguardar_resultado_consulta(page)
    log(f"Pedido {pedido}: resultado carregado; abrindo a tabela Histórico.")
    resultado = _capturar_ultima_atualizacao(page, pedido, log)
    log(f"Pedido {pedido}: histórico capturado.")
    return resultado


async def _consultar_historicos_em_uma_janela(pedidos, quantidade_sessoes, log):
    resultados: dict[str, dict[str, str]] = {}
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            headless=HEADLESS,
            slow_mo=SLOW_MO_MS,
        )
        context = await browser.new_context()
        try:
            paginas = [await context.new_page() for _ in range(quantidade_sessoes)]
            log(f"Fraction aberto em uma janela com {len(paginas)} guias de consulta.")
            pagina_login = paginas[0]
            await pagina_login.goto(URL_FRACTION, wait_until="domcontentloaded", timeout=120_000)
            campo_usuario = pagina_login.get_by_role("textbox", name="Usuário")
            try:
                await campo_usuario.wait_for(state="visible", timeout=5_000)
            except PlaywrightAsyncTimeoutError:
                await pagina_login.get_by_role("link", name="Consultas").wait_for(state="visible", timeout=120_000)
            else:
                await campo_usuario.fill(FRACTION_USER)
                await pagina_login.get_by_role("textbox", name="Senha").fill(FRACTION_PASSWORD)
                await pagina_login.get_by_role("button", name="Login").click()
                await pagina_login.get_by_role("link", name="Consultas").wait_for(state="visible", timeout=120_000)
                log("Login no Fraction concluído.")
            for page in paginas[1:]:
                await page.goto(URL_FRACTION, wait_until="domcontentloaded", timeout=120_000)
                await page.get_by_role("link", name="Consultas").wait_for(state="visible", timeout=120_000)

            lotes = [pedidos[indice::quantidade_sessoes] for indice in range(quantidade_sessoes)]
            concluidos = 0
            lock_progresso = asyncio.Lock()

            async def worker(indice_guia, lote):
                nonlocal concluidos
                page = paginas[indice_guia]
                for posicao, pedido in enumerate(lote, start=1):
                    log(f"[Guia {indice_guia + 1} {posicao}/{len(lote)}] Consultando pedido {pedido}.")
                    ultimo_erro = None
                    for tentativa in range(1, MAX_CICLOS_CONSULTA + 1):
                        try:
                            await page.get_by_role("link", name="Consultas").click()
                            await page.get_by_role("link", name="Pesquisar").click()
                            campo = page.locator('[id="frmPesquisa:cte"]')
                            await campo.wait_for(state="visible", timeout=30_000)
                            await campo.fill(pedido)
                            await page.get_by_role("button", name="Processar").click()
                            await page.wait_for_function(
                                """() => {
                                    const texto = document.body?.innerText || "";
                                    const normalizado = texto.normalize("NFD").replace(/[\\u0300-\\u036f]/g, "").toUpperCase();
                                    return /CONHECIMENTO\\s*:\\s*\\d+/.test(normalizado) || Boolean(document.querySelector('[id$="trackHistorico"]'));
                                }""",
                                timeout=120_000,
                                polling=300,
                            )
                            container = page.locator('[id$="trackHistorico"]').first
                            tabela = container.get_by_role("grid").first
                            if not await tabela.is_visible():
                                await page.get_by_text("Histórico", exact=True).first.click(timeout=30_000)
                            await tabela.wait_for(state="visible", timeout=30_000)
                            eventos_dom = await tabela.evaluate(
                                """el => ({
                                    headers: Array.from(el.querySelectorAll("thead th"), th => (th.getAttribute("aria-label") || th.innerText || "").trim()),
                                    rows: Array.from(el.querySelectorAll("tbody tr"), tr => Array.from(tr.querySelectorAll("td"), td => (td.innerText || "").replace(/\\s+/g, " ").trim()))
                                })"""
                            )
                            nomes = [" ".join(nome.split()) for nome in eventos_dom["headers"]]
                            eventos = []
                            for row_index, valores in enumerate(eventos_dom["rows"]):
                                if len(valores) < len(nomes):
                                    continue
                                evento = dict(zip(nomes, valores))
                                if not any(valor.strip() for valor in evento.values()):
                                    continue
                                data_hora = None
                                try:
                                    data_hora = datetime.strptime(f"{evento.get('Data', '')} {evento.get('Hora', '')}", "%d/%m/%Y %H:%M")
                                except ValueError:
                                    pass
                                eventos.append((data_hora, row_index, evento))
                            resultado = {coluna: "" for coluna in COLUNAS_RESULTADO}
                            resultado["Pedido"] = pedido
                            if not eventos:
                                resultado["Último histórico"] = "Sem histórico"
                            else:
                                evento = max(eventos, key=lambda item: (item[0] is not None, item[0] or datetime.min, item[1]))[2]
                                partes = (evento.get("Data", ""), evento.get("Hora", ""), evento.get("Unidade", ""), evento.get("Operação", ""), evento.get("Ponto Destino", ""))
                                resultado["Último histórico"] = " | ".join(parte for parte in partes if parte)
                            resultados[pedido] = resultado
                            ultimo_erro = None
                            break
                        except Exception as erro:
                            ultimo_erro = erro
                            log(f"[Guia {indice_guia + 1}] Pedido {pedido}, tentativa {tentativa}/{MAX_CICLOS_CONSULTA}: {type(erro).__name__}: {erro}")
                            if tentativa < MAX_CICLOS_CONSULTA:
                                await page.goto(URL_FRACTION, wait_until="domcontentloaded", timeout=120_000)
                                await page.get_by_role("link", name="Consultas").wait_for(state="visible", timeout=120_000)
                    if ultimo_erro:
                        resultados[pedido] = {"Pedido": pedido, "Último histórico": f"Erro: {type(ultimo_erro).__name__}: {ultimo_erro}"}
                    async with lock_progresso:
                        concluidos += 1
                        log(f"Progresso: {concluidos}/{len(pedidos)} pedido(s) concluídos.")

            await asyncio.gather(*(worker(indice, lote) for indice, lote in enumerate(lotes)))
        finally:
            await context.close()
            await browser.close()
    return resultados


def consultar_ultimos_historicos(
    caminho_entrada: Path,
    *,
    coluna: str | None = None,
    caminho_saida: Path | None = None,
    log: Callable[[str], None] | None = None,
) -> Path:
    faltantes = variaveis_faltantes("baixar_relatorios_performance")
    if faltantes:
        raise RuntimeError(
            "Configure no arquivo bot/.env: " + ", ".join(faltantes) + "."
        )

    pedidos = _ler_ctes(caminho_entrada, coluna)
    sessoes = min(FRACTION_SESSOES_SIMULTANEAS, len(pedidos))
    pasta_resultados = PASTA_RESULTADOS / NOME_AUTOMACAO
    pasta_resultados.mkdir(parents=True, exist_ok=True)
    if caminho_saida is None:
        caminho_saida = pasta_resultados / (
            f"ultimo_historico_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        )
    else:
        caminho_saida = caminho_saida.expanduser().resolve()

    if log is None:
        log, _caminho_log = criar_logger_execucao(
            NOME_AUTOMACAO,
            rotulo=NOME_AUTOMACAO,
        )

    log(f"Planilha: {caminho_entrada}")
    log(
        f"{len(pedidos)} pedido(s) para consulta individual; "
        f"usando {sessoes} sessão(ões) Fraction."
    )

    lotes: list[list[tuple[int, str]]] = [[] for _ in range(sessoes)]
    for indice, pedido in enumerate(pedidos, start=1):
        lotes[(indice - 1) % sessoes].append((indice, pedido))

    resultados: dict[str, dict[str, str]] = {}

    def processar_lote(numero_sessao: int, lote: list[tuple[int, str]]) -> dict[str, dict[str, str]]:
        resultados_sessao: dict[str, dict[str, str]] = {}
        prefixo = f"[Sessão {numero_sessao}]"

        def log_sessao(mensagem: str) -> None:
            log(f"{prefixo} {mensagem}")

        atraso_inicio = min((numero_sessao - 1) * 0.35, 7)
        if atraso_inicio:
            time.sleep(atraso_inicio)

        with sync_playwright() as playwright:
            browser = context = page = None

            def fechar_sessao() -> None:
                nonlocal browser, context, page
                fechar_recurso_playwright_seguro(context, log_sessao)
                fechar_recurso_playwright_seguro(browser, log_sessao)
                browser = context = page = None

            def abrir_sessao() -> None:
                nonlocal browser, context, page
                ultimo_erro: Exception | None = None
                for tentativa in range(1, MAX_TENTATIVAS_SESSAO + 1):
                    fechar_sessao()
                    try:
                        log_sessao(
                            f"Abrindo Fraction ({tentativa}/{MAX_TENTATIVAS_SESSAO})."
                        )
                        browser = playwright.chromium.launch(
                            headless=HEADLESS,
                            slow_mo=SLOW_MO_MS,
                        )
                        context = browser.new_context()
                        page = context.new_page()
                        page.set_default_timeout(60_000)
                        page.set_default_navigation_timeout(120_000)
                        page.on(
                            "pageerror",
                            lambda erro: log_sessao(f"Erro JavaScript: {erro}"),
                        )
                        login_fraction(page, FRACTION_USER, FRACTION_PASSWORD, log_sessao)
                        return
                    except CredenciaisFractionInvalidasError:
                        fechar_sessao()
                        raise
                    except Exception as erro:
                        ultimo_erro = erro
                        log_sessao(
                            f"Falha ao iniciar sessão: {type(erro).__name__}: {erro}"
                        )
                        fechar_sessao()
                        if tentativa < MAX_TENTATIVAS_SESSAO:
                            time.sleep(2 * tentativa)
                raise RuntimeError(
                    f"Não foi possível abrir a sessão Fraction {numero_sessao} "
                    f"após {MAX_TENTATIVAS_SESSAO} tentativas."
                ) from ultimo_erro

            def recuperar_sessao() -> None:
                if page is None or page.is_closed() or browser is None or not browser.is_connected():
                    log_sessao("Sessão encerrada; abrindo uma sessão nova.")
                    abrir_sessao()
                    return
                recuperar_sessao_fraction(
                    page,
                    log_sessao,
                    login_callback=lambda: login_fraction(
                        page,
                        FRACTION_USER,
                        FRACTION_PASSWORD,
                        log_sessao,
                    ),
                )

            try:
                abrir_sessao()
                for posicao, (indice, pedido) in enumerate(lote, start=1):
                    log_sessao(
                        f"Consultando pedido {indice}/{len(pedidos)}: {pedido}."
                    )
                    erro_final: Exception | None = None
                    for ciclo in range(1, MAX_CICLOS_CONSULTA + 1):
                        try:
                            resultado = executar_com_retentativas_fraction(
                                lambda pedido_atual=pedido: _consultar_pedido(
                                    page, pedido_atual, log_sessao
                                ),
                                recuperar_sessao,
                                log_sessao,
                                descricao=f"Histórico do pedido {pedido}",
                                tentativas=MAX_TENTATIVAS_CONSULTA,
                            )
                            resultados_sessao[pedido] = resultado
                            erro_final = None
                            break
                        except CredenciaisFractionInvalidasError:
                            raise
                        except Exception as erro:
                            erro_final = erro
                            log_sessao(
                                f"Pedido {pedido}: ciclo {ciclo}/"
                                f"{MAX_CICLOS_CONSULTA} falhou: "
                                f"{type(erro).__name__}: {erro}"
                            )
                            if ciclo < MAX_CICLOS_CONSULTA:
                                try:
                                    recuperar_sessao()
                                except Exception as erro_recuperacao:
                                    log_sessao(
                                        "Falha ao recuperar a sessão: "
                                        f"{type(erro_recuperacao).__name__}: "
                                        f"{erro_recuperacao}"
                                    )
                                    abrir_sessao()
                    if erro_final is not None:
                        resultados_sessao[pedido] = {
                            "Pedido": pedido,
                            "Último histórico": (
                                f"Erro: {type(erro_final).__name__}: {erro_final}"
                            ),
                        }
                    log_sessao(f"Concluído {posicao}/{len(lote)}: {pedido}.")
            except CredenciaisFractionInvalidasError as erro:
                for _indice, pedido in lote:
                    if pedido not in resultados_sessao:
                        resultados_sessao[pedido] = {
                            "Pedido": pedido,
                            "Último histórico": f"Erro de login: {erro}",
                        }
            except Exception as erro:
                log_sessao(f"Sessão interrompida: {type(erro).__name__}: {erro}")
                for _indice, pedido in lote:
                    if pedido not in resultados_sessao:
                        resultados_sessao[pedido] = {
                            "Pedido": pedido,
                            "Último histórico": f"Erro de sessão: {erro}",
                        }
            finally:
                fechar_sessao()
        return resultados_sessao

    if sessoes > 1:
        resultados.update(
            asyncio.run(
                _consultar_historicos_em_uma_janela(pedidos, sessoes, log)
            )
        )
    else:
        with ThreadPoolExecutor(max_workers=1) as executor:
            futuro = executor.submit(processar_lote, 1, lotes[0])
            resultados.update(futuro.result())

    tabela_saida = pd.DataFrame(
        [resultados.get(pedido, {"Pedido": pedido}) for pedido in pedidos],
        columns=COLUNAS_RESULTADO,
    )
    caminho_saida.parent.mkdir(parents=True, exist_ok=True)
    temporario = caminho_saida.with_name(caminho_saida.stem + ".tmp.xlsx")
    tabela_saida.to_excel(temporario, index=False, engine="openpyxl")
    temporario.replace(caminho_saida)
    erros = int(
        tabela_saida["Último histórico"]
        .astype(str)
        .str.startswith("Erro")
        .sum()
    )
    log(f"Resultado salvo: {caminho_saida}")
    log(
        f"Consulta finalizada: {len(pedidos) - erros}/{len(pedidos)} "
        "pedido(s) sem erro."
    )
    return caminho_saida


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Consulta individualmente o histórico mais recente de cada pedido "
            "listado em uma planilha XLSX."
        )
    )
    parser.add_argument("planilha", type=Path, help="Caminho da planilha XLSX de entrada.")
    parser.add_argument(
        "--coluna",
        help="Cabeçalho dos números de pedido; se omitido, tenta detectar automaticamente.",
    )
    parser.add_argument(
        "--saida",
        type=Path,
        help="Caminho opcional do XLSX de resultado.",
    )
    argumentos = parser.parse_args()

    log_arquivo, caminho_log = criar_logger_execucao(
        NOME_AUTOMACAO,
        rotulo=NOME_AUTOMACAO,
    )

    def log(mensagem: str) -> None:
        log_arquivo(mensagem)
        horario = datetime.now().strftime("%H:%M:%S")
        print(f"[{horario}] {mensagem}", flush=True)

    try:
        log(f"Arquivo de log: {caminho_log}")
        caminho_saida = consultar_ultimos_historicos(
            argumentos.planilha.expanduser().resolve(),
            coluna=argumentos.coluna,
            caminho_saida=argumentos.saida,
            log=log,
        )
        print(f"Planilha gerada: {caminho_saida}")
        return 0
    except Exception as erro:
        log(f"Falha: {type(erro).__name__}: {erro}")
        print(f"Falha: {type(erro).__name__}: {erro}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
