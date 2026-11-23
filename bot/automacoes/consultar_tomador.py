from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from threading import Event, Lock
from typing import Callable, BinaryIO

from openpyxl import load_workbook
from playwright.sync_api import sync_playwright


from servicos.fraction import (
    CredenciaisFractionInvalidasError,
    _capturar_valor_rotulo_fraction,
    executar_com_retentativas_fraction,
    fechar_recurso_playwright_seguro,
    login_fraction,
    recuperar_sessao_fraction,
)
from utils.config import (
    FRACTION_PASSWORD,
    FRACTION_SESSOES_SIMULTANEAS,
    FRACTION_USER,
    HEADLESS,
    SLOW_MO_MS,
    variaveis_faltantes,
)

MAX_TENTATIVAS_ABRIR_SESSAO_TOMADOR = 3


def normalizar_cte(valor: object) -> str:
    if valor is None:
        return ""
    if isinstance(valor, float) and valor.is_integer():
        return str(int(valor))
    texto = str(valor).strip()
    if re.fullmatch(r"\d+\.0", texto):
        texto = texto[:-2]
    return texto


def _localizar_coluna(cabecalhos: list[object], nome: str) -> int:
    alvo = nome.strip().casefold()
    for indice, valor in enumerate(cabecalhos, start=1):
        if str(valor or "").strip().casefold() == alvo:
            return indice
    raise ValueError(
        f"Não encontrei a coluna '{nome}' na primeira linha da planilha. "
        "A planilha do relatório analítico precisa conter a coluna CTE."
    )


def _capturar_tomador(page) -> str:
    marcador = page.get_by_text("Tomador:", exact=False).first
    marcador.wait_for(state="visible", timeout=30_000)

    # O rótulo e o valor podem ser nós HTML separados na mesma linha.
    # Lê o texto renderizado e captura estritamente o conteúdo após o rótulo.
    texto = page.locator("body").inner_text()
    correspondencia = re.search(
        r"Tomador\s*:\s*([^\r\n]+)",
        texto,
        flags=re.IGNORECASE,
    )
    if correspondencia and correspondencia.group(1).strip():
        return " ".join(correspondencia.group(1).split())

    raise RuntimeError("O Fraction exibiu 'Tomador:', mas não retornou o valor.")


def _aguardar_resultado_cte(page, cte: str) -> None:
    """Espera o resultado desta consulta, incluindo o rótulo do Tomador."""
    page.wait_for_function(
        """cte => {
            const texto = (document.body?.innerText || "")
                .normalize("NFD")
                .replace(/[\\u0300-\\u036f]/g, "")
                .toUpperCase();
            const esperado = String(cte).replace(/\\D/g, "");
            const resultado = new RegExp(
                "CONHECIMENTO\\\\s*:\\\\s*" + esperado + "(?=\\\\D|$)"
            );
            const visivel = elemento => elemento.getClientRects().length > 0 &&
                getComputedStyle(elemento).visibility !== "hidden" &&
                getComputedStyle(elemento).display !== "none";
            const carregando = Array.from(document.querySelectorAll("body *"))
                .some(elemento => elemento.children.length === 0 &&
                    elemento.innerText?.trim().includes("Carregando") && visivel(elemento));
            const ajax = window.jQuery && window.jQuery.active > 0;
            const fila = window.PrimeFaces?.ajax?.Queue;
            const filaVazia = !fila || typeof fila.isEmpty !== "function" || fila.isEmpty();
            const ocupado = Array.from(
                document.querySelectorAll('[aria-busy="true"]')
            ).some(visivel);
            const tomadorVisivel = /TOMADOR\\s*:/i.test(texto);
            return !carregando && !ajax && filaVazia && !ocupado &&
                resultado.test(texto) && tomadorVisivel;
        }""",
        arg=cte,
        timeout=90_000,
        polling=300,
    )


def consultar_tomador_cte(page, cte: str, log: Callable[[str], None]) -> str:
    campo = page.locator('[id="frmPesquisa:cte"]')
    try:
        campo_visivel = campo.is_visible()
    except Exception:
        campo_visivel = False
    if not campo_visivel:
        page.get_by_role("link", name="Consultas").click()
        page.get_by_role("link", name="Pesquisar").click()
    campo.wait_for(state="visible", timeout=30_000)
    campo.fill(cte)
    page.get_by_role("button", name="Processar").click()
    log(f"CTE {cte}: pesquisa enviada.")
    _aguardar_resultado_cte(page, cte)
    log(f"CTE {cte}: resultado confirmado; conferindo o Tomador.")

    cte_retornado = normalizar_cte(
        _capturar_valor_rotulo_fraction(page, "Conhecimento:")
    )
    if cte_retornado != cte:
        raise RuntimeError(
            f"O Fraction exibiu o CTE {cte_retornado}, mas foi solicitado {cte}; "
            "Tomador não será associado ao pedido errado."
        )
    tomador = _capturar_tomador(page)
    if not tomador.strip():
        raise RuntimeError(
            f"O Fraction retornou o CTE {cte}, mas o Tomador veio vazio."
        )
    log(f"CTE {cte}: Tomador localizado: {tomador}")
    return tomador


def enriquecer_planilha_tomador(
    arquivo_entrada: BinaryIO,
    arquivo_saida: Path,
    *,
    coluna_cte: str = "CTE",
    log: Callable[[str], None],
    progresso: Callable[[int, int], None] | None = None,
    mostrar_navegador: bool = False,
    sessoes: int | None = None,
) -> int:
    nome_arquivo = getattr(arquivo_entrada, "name", "")
    if Path(str(nome_arquivo)).suffix.casefold() != ".xlsx":
        raise ValueError("O arquivo de entrada precisa estar no formato .xlsx.")

    if hasattr(arquivo_entrada, "seek"):
        arquivo_entrada.seek(0)

    faltantes = variaveis_faltantes("gerar_romaneios")
    if faltantes:
        raise RuntimeError(
            "Configure no bot/.env as variáveis necessárias do Fraction: "
            + ", ".join(faltantes)
        )

    workbook = load_workbook(arquivo_entrada)
    worksheet = workbook.active
    cabecalhos = [
        worksheet.cell(row=1, column=coluna).value
        for coluna in range(1, worksheet.max_column + 1)
    ]
    indice_cte = _localizar_coluna(cabecalhos, coluna_cte)
    indice_tomador = _localizar_coluna(cabecalhos, "Tomador") if any(
        str(valor or "").strip().casefold() == "tomador"
        for valor in cabecalhos
    ) else worksheet.max_column + 1
    worksheet.cell(row=1, column=indice_tomador, value="Tomador")

    ctes = list(dict.fromkeys(
        cte
        for linha in range(2, worksheet.max_row + 1)
        if (cte := normalizar_cte(worksheet.cell(row=linha, column=indice_cte).value))
    ))
    if not ctes:
        raise ValueError(f"A coluna '{coluna_cte}' não contém CTEs para consultar.")
    if progresso is not None:
        progresso(0, len(ctes))
    if sessoes is None:
        sessoes = FRACTION_SESSOES_SIMULTANEAS
    if sessoes < 1:
        raise ValueError("O número de sessões simultâneas precisa ser maior que zero.")

    tomadores: dict[str, str] = {}
    lock_tomadores = Lock()
    lock_log = Lock()
    parar = Event()

    def log_seguro(mensagem: str) -> None:
        with lock_log:
            log(mensagem)

    def consultar_lote(numero_sessao: int, lote: list[tuple[int, str]]) -> None:
        prefixo = f"[Sessão {numero_sessao}]"

        def log_sessao(mensagem: str) -> None:
            log_seguro(f"{prefixo} {mensagem}")

        # Espaça os lançamentos para evitar um pico simultâneo de Chromium
        # quando a configuração usa muitas sessões.
        atraso_inicio = min((numero_sessao - 1) * 0.35, 7)
        if atraso_inicio:
            time.sleep(atraso_inicio)

        with sync_playwright() as playwright:
            browser = None
            context = None
            page = None

            def fechar_sessao() -> None:
                nonlocal browser, context, page
                fechar_recurso_playwright_seguro(context, log_sessao)
                fechar_recurso_playwright_seguro(browser, log_sessao)
                browser = context = page = None

            def abrir_sessao() -> None:
                nonlocal browser, context, page
                ultimo_erro: Exception | None = None
                for tentativa_abertura in range(
                    1,
                    MAX_TENTATIVAS_ABRIR_SESSAO_TOMADOR + 1,
                ):
                    fechar_sessao()
                    try:
                        log_sessao(
                            "Abrindo Fraction para consultar os Tomadores "
                            f"({tentativa_abertura}/"
                            f"{MAX_TENTATIVAS_ABRIR_SESSAO_TOMADOR})."
                        )
                        browser = playwright.chromium.launch(
                            headless=HEADLESS and not mostrar_navegador,
                            slow_mo=SLOW_MO_MS,
                        )
                        context = browser.new_context()
                        page = context.new_page()
                        page.on(
                            "pageerror",
                            lambda erro: log_sessao(
                                f"Erro JavaScript no Fraction: {erro}"
                            ),
                        )
                        login_fraction(
                            page,
                            FRACTION_USER,
                            FRACTION_PASSWORD,
                            log_sessao,
                        )
                        return
                    except CredenciaisFractionInvalidasError:
                        fechar_sessao()
                        raise
                    except Exception as erro:
                        ultimo_erro = erro
                        log_sessao(
                            "Falha ao iniciar a sessão Fraction: "
                            f"{type(erro).__name__}: {erro}"
                        )
                        fechar_sessao()
                        if tentativa_abertura < MAX_TENTATIVAS_ABRIR_SESSAO_TOMADOR:
                            time.sleep(min(2 * tentativa_abertura, 6))
                raise RuntimeError(
                    f"Não foi possível abrir a sessão {numero_sessao} do Fraction "
                    f"após {MAX_TENTATIVAS_ABRIR_SESSAO_TOMADOR} tentativas."
                ) from ultimo_erro

            def recuperar_sessao() -> None:
                if page is None or page.is_closed() or not browser.is_connected():
                    log_sessao(
                        "A sessão do navegador foi encerrada; abrindo outra sessão."
                    )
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
                for indice, cte in lote:
                    if parar.is_set():
                        return
                    log_sessao(f"Consultando CTE {indice}/{len(ctes)}: {cte}")
                    tentativa = 0
                    while not parar.is_set():
                        with lock_tomadores:
                            valor_confirmado = tomadores.get(cte, "")
                        if valor_confirmado.strip():
                            break
                        tentativa += 1

                        def consultar(cte_atual: str = cte) -> str:
                            return consultar_tomador_cte(page, cte_atual, log_sessao)

                        try:
                            valor = executar_com_retentativas_fraction(
                                consultar,
                                recuperar_sessao,
                                log_sessao,
                                descricao=f"Consulta do CTE {cte}",
                                tentativas=5,
                            )
                            if not valor or not valor.strip():
                                raise RuntimeError(
                                    f"Tomador vazio para o CTE {cte}; consulta será repetida."
                                )
                            with lock_tomadores:
                                tomadores[cte] = valor.strip()
                                concluidos = len(tomadores)
                            if progresso is not None:
                                progresso(concluidos, len(ctes))
                        except CredenciaisFractionInvalidasError:
                            raise
                        except Exception as erro:
                            log_sessao(
                                f"CTE {cte}: tentativa {tentativa} não confirmou o Tomador: "
                                f"{type(erro).__name__}: {erro}. Será tentado novamente."
                            )
                            if tentativa >= 3:
                                raise RuntimeError(
                                    f"A sessão {numero_sessao} não conseguiu confirmar "
                                    f"o Tomador do CTE {cte} após {tentativa} ciclos. "
                                    "A execução foi interrompida sem salvar uma planilha parcial."
                                ) from erro
                            try:
                                recuperar_sessao()
                            except CredenciaisFractionInvalidasError:
                                raise
                            except Exception as erro_recuperacao:
                                log_sessao(
                                    "Não foi possível recuperar a sessão atual; "
                                    "abrindo uma nova sessão: "
                                    f"{type(erro_recuperacao).__name__}: {erro_recuperacao}."
                                )
                                abrir_sessao()
                            time.sleep(min(2 * tentativa, 30))
            except Exception:
                parar.set()
                raise
            finally:
                fechar_sessao()

    quantidade_sessoes = min(sessoes, len(ctes))
    lotes: list[list[tuple[int, str]]] = [[] for _ in range(quantidade_sessoes)]
    for indice, cte in enumerate(ctes, start=1):
        lotes[(indice - 1) % quantidade_sessoes].append((indice, cte))
    log_seguro(
        f"Iniciando {len(ctes)} CTE(s) em {quantidade_sessoes} sessão(ões) independentes."
    )
    with ThreadPoolExecutor(max_workers=quantidade_sessoes) as executor:
        futuros = [
            executor.submit(consultar_lote, indice + 1, lote)
            for indice, lote in enumerate(lotes)
        ]
        for futuro in as_completed(futuros):
            futuro.result()

    ctes_sem_tomador = [cte for cte in ctes if not tomadores.get(cte, "").strip()]
    if ctes_sem_tomador:
        raise RuntimeError(
            f"A consulta foi interrompida: {len(ctes_sem_tomador)} CTE(s) ficaram "
            "sem Tomador confirmado. Nenhuma planilha final foi salva."
        )

    for linha in range(2, worksheet.max_row + 1):
        cte = normalizar_cte(worksheet.cell(row=linha, column=indice_cte).value)
        worksheet.cell(
            row=linha,
            column=indice_tomador,
            value=tomadores.get(cte, "") if cte else "",
        )

    arquivo_saida.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(arquivo_saida)
    log_seguro(
        f"Planilha salva: {arquivo_saida} ({len(ctes)} CTE(s) únicos consultados)."
    )
    return len(ctes)
