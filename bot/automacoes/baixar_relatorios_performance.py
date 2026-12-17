import asyncio
import re
from datetime import datetime
from pathlib import Path
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock

import pandas as pd
from playwright.sync_api import (
    Error as PlaywrightError,
    sync_playwright,
)
from playwright.async_api import (
    TimeoutError as AsyncPlaywrightTimeoutError,
    async_playwright,
)

from servicos.fraction import (
    executar_com_retentativas_fraction,
    login_fraction,
    recuperar_sessao_fraction,
)
from utils.arquivos import salvar_planilha_reimportacao

from utils.config import (
    FRACTION_SESSOES_SIMULTANEAS,
    FRACTION_PASSWORD,
    FRACTION_USER,
    HEADLESS,
    RESULTADOS_PERFORMANCE,
    URL_FRACTION,
    variaveis_faltantes,
)


RESULTADOS_DIR = RESULTADOS_PERFORMANCE
LIMITE_POR_CONSULTA = 1000
MAX_TENTATIVAS_ABRIR_SESSAO = 3
MAX_CICLOS_SESSAO_POR_LOTE = 3
MAX_TENTATIVAS_LOTE_POR_SESSAO = 3


def validar_env():
    faltantes = variaveis_faltantes(
        "baixar_relatorios_performance"
    )

    if faltantes:
        raise RuntimeError(
            "Variáveis não configuradas no .env: "
            + ", ".join(faltantes)
        )


def normalizar_codigo(valor):
    if pd.isna(valor):
        return ""

    if isinstance(valor, float) and valor.is_integer():
        return str(int(valor))

    texto = str(valor).strip()

    # Evita transformar códigos alfanuméricos.
    if re.fullmatch(r"\d+\.0", texto):
        return texto[:-2]

    return texto


def localizar_coluna(df, nome):
    for coluna in df.columns:
        if str(coluna).strip().upper() == nome.upper():
            return coluna
    return None


def preparar_base_performance(
    arquivo,
    *,
    excluir_pendente_coleta: bool = True,
):
    """
    Aplica exatamente os mesmos filtros do fluxo e também preserva as
    linhas originais para uma eventual planilha de reimportação.
    """
    arquivo.seek(0)
    df = pd.read_excel(
        arquivo,
        dtype=object,
    )
    arquivo.seek(0)

    if df.columns.empty:
        raise ValueError("A planilha não possui cabeçalho.")

    primeira_coluna = (
        str(df.columns[0])
        .strip()
        .upper()
    )

    coluna_status = localizar_coluna(
        df,
        "STATUS",
    )

    if primeira_coluna == "DATA":
        coluna_codigo = localizar_coluna(
            df,
            "CTE",
        )

        if coluna_codigo is None:
            raise ValueError(
                "A planilha com A1 = DATA precisa possuir a coluna CTE."
            )

        if coluna_status is not None:
            status = (
                df[coluna_status]
                .fillna("")
                .astype(str)
                .str.strip()
                .str.upper()
            )

            df = df[
                ~status.eq("ENTREGUE")
            ].copy()

        nome_coluna_codigo = "CTE"

    else:
        coluna_codigo = localizar_coluna(
            df,
            "REMESSA",
        )

        if coluna_codigo is None:
            raise ValueError(
                "A planilha precisa possuir a coluna REMESSA."
            )

        if coluna_status is not None and excluir_pendente_coleta:
            status = (
                df[coluna_status]
                .fillna("")
                .astype(str)
                .str.strip()
                .str.upper()
            )

            remover = {
                "PENDENTE_COLETA",
                "PENDENTE COLETA",
            }

            df = df[
                ~status.isin(remover)
            ].copy()

        nome_coluna_codigo = "REMESSA"

    df["__CODIGO_CONSULTA__"] = (
        df[coluna_codigo]
        .map(normalizar_codigo)
    )

    df = df[
        df["__CODIGO_CONSULTA__"] != ""
    ].copy()

    if df.empty:
        raise ValueError(
            f"Nenhum código válido foi encontrado na coluna {nome_coluna_codigo}."
        )

    return df, coluna_codigo


def preparar_codigos(arquivo):
    df, _ = preparar_base_performance(arquivo)
    return df["__CODIGO_CONSULTA__"].tolist()

def criar_pasta_execucao(pasta_destino: str | Path | None = None):
    agora = datetime.now()
    nome = agora.strftime("extracao_%Y-%m-%d_%H-%M-%S")
    raiz = Path(pasta_destino) if pasta_destino is not None else RESULTADOS_DIR
    pasta = raiz / nome
    bases = pasta / "bases"
    bases.mkdir(parents=True, exist_ok=True)
    return pasta, bases


def fazer_login(page):
    login_fraction(page, FRACTION_USER, FRACTION_PASSWORD, lambda _: None)


def navegar_para_consulta(page):
    """
    O caminho é feito novamente a cada consulta:
    Consultas -> Consulta Geral.
    """
    page.get_by_role("link", name="Consultas").click()
    page.get_by_role("link", name="Consulta Geral").click()

    page.locator('[id="frmConsulta:cte"]').wait_for(
        state="visible",
        timeout=120000,
    )


def processar_lote(page, codigos, numero_lote, pasta_bases):
    navegar_para_consulta(page)

    campo = page.locator('[id="frmConsulta:cte"]')

    # Um código por linha, permitindo até 1000 por consulta.
    campo.fill("\n".join(codigos))

    page.get_by_role("button", name="Processar").click()

    exportador = page.locator('[id="formConsultaData:id_exportar_excel"]')
    exportador.wait_for(state="visible", timeout=240000)

    inicio_linha = 2 + (numero_lote - 1) * LIMITE_POR_CONSULTA
    fim_linha = inicio_linha + len(codigos) - 1

    # O primeiro arquivo usa "02" para manter a ordenação correta na pasta.
    inicio_nome = f"{inicio_linha:02d}" if numero_lote == 1 else str(inicio_linha)
    nome = f"{inicio_nome}_a_{fim_linha}.xlsx"
    caminho = pasta_bases / nome

    with page.expect_download(timeout=240000) as download_info:
        exportador.click()

    download = download_info.value
    download.save_as(caminho)

    return caminho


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
            raise RuntimeError(
                "O Fraction recusou o login. Confira FRACTION_USER e "
                "FRACTION_PASSWORD no arquivo bot/.env."
            )
        try:
            await page.get_by_role("link", name="Consultas", exact=True).wait_for(
                state="visible", timeout=15_000
            )
        except AsyncPlaywrightTimeoutError as erro:
            raise RuntimeError(
                "A guia do Fraction não exibiu o formulário de login nem o menu "
                f"Consultas. URL atual: {page.url}."
            ) from erro
        log("Sessão compartilhada do Fraction já autenticada.")
        return
    await campo_usuario.fill(FRACTION_USER)
    await page.get_by_role("textbox", name="Senha", exact=True).fill(FRACTION_PASSWORD)
    await page.get_by_role("button", name="Login", exact=True).click()
    try:
        await page.wait_for_function(
            """() => {
                const texto = document.body?.innerText || '';
                if (texto.includes('Login ou senha inválidos.')) return true;
                const visivel = (e) => e.getClientRects().length > 0 &&
                    getComputedStyle(e).visibility !== 'hidden' &&
                    getComputedStyle(e).display !== 'none';
                return Array.from(document.querySelectorAll('a, [role="link"]'))
                    .some((e) => e.innerText.replace(/\\s+/g, ' ').trim() === 'Consultas'
                        && visivel(e));
            }""",
            timeout=120_000,
        )
    except AsyncPlaywrightTimeoutError as erro:
        raise RuntimeError(
            "O Fraction não concluiu o login nem exibiu o menu Consultas. "
            f"URL atual: {page.url}."
        ) from erro

    erro_login = page.get_by_text("Login ou senha inválidos.", exact=True).first
    if await erro_login.is_visible():
        raise RuntimeError(
            "O Fraction recusou o login. Confira FRACTION_USER e "
            "FRACTION_PASSWORD no arquivo bot/.env."
        )
    log("Login no Fraction concluído.")


async def _processar_lote_async(page, codigos, numero_lote, pasta_bases):
    await page.get_by_role("link", name="Consultas", exact=True).click()
    await page.get_by_role("link", name="Consulta Geral", exact=True).click()
    campo = page.locator('[id="frmConsulta:cte"]')
    await campo.wait_for(state="visible", timeout=120_000)
    await campo.fill("\n".join(codigos))
    await page.get_by_role("button", name="Processar", exact=True).click()
    exportador = page.locator('[id="formConsultaData:id_exportar_excel"]')
    await exportador.wait_for(state="visible", timeout=240_000)

    inicio_linha = 2 + (numero_lote - 1) * LIMITE_POR_CONSULTA
    fim_linha = inicio_linha + len(codigos) - 1
    inicio_nome = f"{inicio_linha:02d}" if numero_lote == 1 else str(inicio_linha)
    caminho = pasta_bases / f"{inicio_nome}_a_{fim_linha}.xlsx"
    async with page.expect_download(timeout=240_000) as download_info:
        await exportador.click()
    download = await download_info.value
    await download.save_as(caminho)
    return caminho


async def _processar_lotes_em_uma_janela(
    lotes, numeros_lotes, pasta_bases, quantidade_sessoes, log
):
    """Roda lotes em guias concorrentes dentro de um único Chromium."""
    resultados: dict[int, Path] = {}
    falhas: dict[int, Exception] = {}
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=HEADLESS)
        context = await browser.new_context(accept_downloads=True)
        try:
            paginas = [await context.new_page() for _ in range(quantidade_sessoes)]
            log(
                f"Uma janela Fraction aberta com {len(paginas)} guias de consulta."
            )
            # As guias reutilizam o mesmo contexto Chromium; verificamos a
            # autenticação em cada uma para não aguardar Consultas numa tela
            # de login que não recebeu sessão válida.
            await _login_fraction_async(paginas[0], log)
            for pagina in paginas[1:]:
                await _login_fraction_async(pagina, log)

            async def worker(indice_pagina):
                pagina = paginas[indice_pagina]
                # Cada guia processa seus lotes em sequência. O número de
                # lotes pode ser maior que o de guias, então não use o índice
                # global do lote como índice direto de `paginas`.
                for indice_lote in range(
                    indice_pagina, len(lotes), len(paginas)
                ):
                    codigos = lotes[indice_lote]
                    numero_lote = numeros_lotes[indice_lote]
                    ultimo_erro = None
                    for ciclo in range(1, MAX_CICLOS_SESSAO_POR_LOTE + 1):
                        try:
                            caminho = await _processar_lote_async(
                                pagina, codigos, numero_lote, pasta_bases
                            )
                            resultados[numero_lote] = caminho
                            log(f"Lote {numero_lote} salvo em: {caminho}")
                            break
                        except Exception as erro:
                            ultimo_erro = erro
                            log(
                                f"Lote {numero_lote}: ciclo {ciclo}/"
                                f"{MAX_CICLOS_SESSAO_POR_LOTE} falhou: "
                                f"{type(erro).__name__}: {erro}"
                            )
                            if ciclo < MAX_CICLOS_SESSAO_POR_LOTE:
                                try:
                                    if pagina.is_closed():
                                        pagina = await context.new_page()
                                        paginas[indice_pagina] = pagina
                                    await pagina.goto(
                                        URL_FRACTION,
                                        wait_until="domcontentloaded",
                                        timeout=120_000,
                                    )
                                    try:
                                        await pagina.get_by_role(
                                            "link", name="Consultas"
                                        ).wait_for(
                                            state="visible", timeout=5_000
                                        )
                                    except Exception:
                                        await _login_fraction_async(pagina, log)
                                except Exception as erro_recuperacao:
                                    ultimo_erro = erro_recuperacao
                                    log(
                                        f"Lote {numero_lote}: falha ao recuperar "
                                        f"a guia: {type(erro_recuperacao).__name__}: "
                                        f"{erro_recuperacao}"
                                    )
                    else:
                        falhas[numero_lote] = RuntimeError(
                            f"Lote {numero_lote}: falha após as tentativas de "
                            f"recuperação. Último erro: {ultimo_erro}"
                        )

            await asyncio.gather(
                *(worker(indice) for indice in range(len(paginas)))
            )
        finally:
            for nome, recurso in (("contexto", context), ("Chromium", browser)):
                try:
                    await recurso.close()
                except Exception as erro:
                    log(
                        f"Aviso ao fechar {nome} da extração concorrente: "
                        f"{type(erro).__name__}: {erro}"
                    )
    return resultados, falhas


def _processar_lote_com_sessao(codigos, numero_lote, pasta_bases, log):
    """Executa um lote independente em uma sessão própria do Fraction."""
    with sync_playwright() as playwright:
        browser = None
        context = None
        page = None

        def fechar_sessao():
            nonlocal browser, context, page
            if context is not None:
                try:
                    context.close()
                except Exception as erro:
                    log(f"Lote {numero_lote}: erro ao fechar contexto: {erro}")
            if browser is not None:
                try:
                    browser.close()
                except Exception as erro:
                    log(f"Lote {numero_lote}: erro ao fechar Chromium: {erro}")
            browser = context = page = None

        def abrir_sessao():
            nonlocal browser, context, page
            fechar_sessao()
            ultimo_erro = None
            for tentativa in range(1, MAX_TENTATIVAS_ABRIR_SESSAO + 1):
                try:
                    log(
                        f"Lote {numero_lote}: abrindo sessão "
                        f"({tentativa}/{MAX_TENTATIVAS_ABRIR_SESSAO})."
                    )
                    browser = playwright.chromium.launch(headless=HEADLESS)
                    context = browser.new_context(accept_downloads=True)
                    page = context.new_page()
                    page.on(
                        "pageerror",
                        lambda erro: log(
                            f"Lote {numero_lote}: erro JavaScript no Fraction: {erro}"
                        ),
                    )
                    fazer_login(page)
                    return
                except Exception as erro:
                    ultimo_erro = erro
                    log(
                        f"Lote {numero_lote}: falha ao abrir/autenticar: "
                        f"{type(erro).__name__}: {erro}"
                    )
                    fechar_sessao()
                    if tentativa < MAX_TENTATIVAS_ABRIR_SESSAO:
                        time.sleep(2)
            raise RuntimeError(
                f"Lote {numero_lote}: não foi possível abrir uma sessão."
            ) from ultimo_erro

        def recuperar_sessao():
            if page is None or browser is None:
                abrir_sessao()
                return
            try:
                if not browser.is_connected():
                    abrir_sessao()
                    return
            except PlaywrightError:
                abrir_sessao()
                return
            recuperar_sessao_fraction(
                page,
                log,
                login_callback=lambda: fazer_login(page),
            )

        try:
            ultimo_erro = None
            for ciclo in range(1, MAX_CICLOS_SESSAO_POR_LOTE + 1):
                if page is None or browser is None:
                    try:
                        abrir_sessao()
                    except Exception as erro:
                        ultimo_erro = erro
                        continue
                try:
                    caminho = executar_com_retentativas_fraction(
                        lambda: processar_lote(
                            page, codigos, numero_lote, pasta_bases
                        ),
                        recuperar_sessao,
                        log,
                        descricao=f"Lote {numero_lote}",
                        tentativas=MAX_TENTATIVAS_LOTE_POR_SESSAO,
                    )
                    log(f"Lote {numero_lote} salvo em: {caminho}")
                    return caminho
                except Exception as erro:
                    ultimo_erro = erro
                    log(
                        f"Lote {numero_lote}: erro no ciclo "
                        f"{ciclo}/{MAX_CICLOS_SESSAO_POR_LOTE}: "
                        f"{type(erro).__name__}: {erro}"
                    )
                    if ciclo < MAX_CICLOS_SESSAO_POR_LOTE:
                        abrir_sessao()
            raise RuntimeError(
                f"Lote {numero_lote}: falha após as tentativas de recuperação."
            ) from ultimo_erro
        finally:
            fechar_sessao()


def _finalizar_extracao(
    *, base_preparada, coluna_codigo, modo_data, arquivos_bases,
    codigos_falhos, pasta_execucao, log,
):
    caminho_unificado = None
    if arquivos_bases:
        nome_unificado = (
            f"extracao_unificada_"
            f"{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.xlsx"
        )
        caminho_unificado = pasta_execucao / nome_unificado
        log(f"Unificando {len(arquivos_bases)} base(s) exportada(s).")
        unificar_bases(
            arquivos_bases,
            caminho_unificado,
            modo_data=modo_data,
            base_preparada=base_preparada,
            log=log,
        )
        log(f"Arquivo unificado salvo em: {caminho_unificado}")

    arquivo_erros = None
    if codigos_falhos:
        reimportar = base_preparada[
            base_preparada["__CODIGO_CONSULTA__"].isin(codigos_falhos)
        ].copy()
        reimportar.drop(columns=["__CODIGO_CONSULTA__"], inplace=True)
        arquivo_erros = salvar_planilha_reimportacao(
            reimportar,
            pasta_execucao,
            "erros_reimportar",
            colunas_texto=(str(coluna_codigo),),
        )
        log(
            f"{len(reimportar)} linha(s) ficaram pendentes. "
            f"Planilha pronta para reimportação: {arquivo_erros}"
        )

    return {
        "arquivo": caminho_unificado,
        "arquivo_erros": arquivo_erros,
        "total_erros": len(codigos_falhos),
        "pasta": pasta_execucao,
    }


def unificar_bases(
    arquivos,
    caminho_saida,
    modo_data=False,
    *,
    base_preparada=None,
    log=lambda mensagem: None,
):
    """
    Os arquivos do Fraction possuem cabeçalho na linha 2.

    Primeiro arquivo:
      - lê cabeçalho na linha 2;
      - mantém o cabeçalho.

    Arquivos seguintes:
      - lê a mesma estrutura;
      - descarta a linha de cabeçalho;
      - acrescenta somente os dados.
    """
    if not arquivos:
        raise ValueError("Nenhuma base foi exportada.")

    partes = []

    for indice, arquivo in enumerate(arquivos):
        if indice == 0:
            df = pd.read_excel(arquivo, header=1)
        else:
            df = pd.read_excel(arquivo, header=1)

        partes.append(df)

    final = pd.concat(partes, ignore_index=True)

    if modo_data:
        coluna_status = localizar_coluna(
            final,
            "Status",
        )

        if coluna_status is not None:
            status = (
                final[coluna_status]
                .astype(str)
                .str.strip()
                .str.upper()
            )

            final = final[
                ~status.eq("ENTREGUE")
            ].copy()

        colunas_remover = []

        for nome_coluna in (
            "Nota Fiscal",
            "Pedido",
        ):
            coluna = localizar_coluna(
                final,
                nome_coluna,
            )

            if coluna is not None:
                colunas_remover.append(
                    coluna
                )

        if colunas_remover:
            final.drop(
                columns=colunas_remover,
                inplace=True,
            )

        final.drop_duplicates(
            inplace=True,
            ignore_index=True,
        )

    # A abertura de tickets precisa do volume informado na planilha usada
    # para iniciar a extração. Cruza pelo mesmo código consultado no Fraction.
    coluna_codigo_resultado = next(
        (
            coluna
            for nome in ("Código", "Código CTE", "CTE", "Remessa")
            if (coluna := localizar_coluna(final, nome)) is not None
        ),
        None,
    )
    coluna_volume_entrada = (
        localizar_coluna(base_preparada, "VOLUME")
        if base_preparada is not None
        else None
    )

    if coluna_codigo_resultado is None:
        raise ValueError(
            "Não encontrei a coluna de código na base unificada para associar os volumes."
        )

    if coluna_volume_entrada is None:
        if localizar_coluna(final, "Volume") is None:
            final["Volume"] = ""
        log(
            "A planilha de entrada não tem coluna VOLUME; não foi possível "
            "associar o volume de origem à base unificada."
        )
    else:
        coluna_codigo_entrada = localizar_coluna(
            base_preparada,
            "__CODIGO_CONSULTA__",
        )
        if coluna_codigo_entrada is None:
            raise ValueError(
                "Não encontrei o código consultado na base de entrada para associar os volumes."
            )

        mapa_volumes: dict[str, object] = {}
        codigos_ambiguos: set[str] = set()
        base_volumes = base_preparada[
            [coluna_codigo_entrada, coluna_volume_entrada]
        ].copy()
        base_volumes["__CHAVE__"] = base_volumes[coluna_codigo_entrada].map(
            normalizar_codigo
        )
        for chave, grupo in base_volumes.loc[
            base_volumes["__CHAVE__"].ne("")
        ].groupby("__CHAVE__", sort=False):
            valores = {
                normalizar_codigo(valor)
                for valor in grupo[coluna_volume_entrada]
                if not pd.isna(valor) and str(valor).strip()
            }
            if len(valores) > 1:
                codigos_ambiguos.add(chave)
                continue
            if valores:
                mapa_volumes[chave] = next(iter(valores))

        chaves_saida = final[coluna_codigo_resultado].map(normalizar_codigo)
        final["Volume"] = chaves_saida.map(mapa_volumes).fillna("")
        final.loc[chaves_saida.isin(codigos_ambiguos), "Volume"] = ""
        volumes_preenchidos = int(final["Volume"].astype(str).str.strip().ne("").sum())
        volumes_sem_correspondencia = len(final) - volumes_preenchidos
        log(
            f"Volume associado à base unificada: {volumes_preenchidos}/"
            f"{len(final)} código(s)."
        )
        if volumes_sem_correspondencia:
            log(
                f"Aviso: {volumes_sem_correspondencia} código(s) ficaram sem volume "
                "correspondente na planilha de entrada."
            )
        if codigos_ambiguos:
            log(
                f"Aviso: {len(codigos_ambiguos)} código(s) têm volumes diferentes "
                "na entrada; o volume foi deixado vazio nesses casos."
            )

    # Mantém a primeira linha em branco.
    # Cabeçalho na linha 2 e dados a partir da linha 3.
    final.to_excel(
        caminho_saida,
        index=False,
        startrow=1,
    )


def executar_extracao(
    arquivo,
    log=lambda msg: None,
    *,
    pasta_destino: str | Path | None = None,
    excluir_pendente_coleta: bool = True,
):
    validar_env()

    base_preparada, coluna_codigo = preparar_base_performance(
        arquivo,
        excluir_pendente_coleta=excluir_pendente_coleta,
    )

    modo_data = (
        str(base_preparada.columns[0])
        .strip()
        .upper()
        == "DATA"
    )

    codigos = base_preparada[
        "__CODIGO_CONSULTA__"
    ].tolist()

    pasta_execucao, pasta_bases = criar_pasta_execucao(pasta_destino)

    log(
        f"{len(codigos)} código(s) preparado(s) para consulta."
    )
    log(
        f"Pasta da execução: {pasta_execucao}"
    )

    arquivos_bases = []
    codigos_falhos: set[str] = set()

    if FRACTION_SESSOES_SIMULTANEAS > 1:
        lotes = [
            codigos[inicio:inicio + LIMITE_POR_CONSULTA]
            for inicio in range(0, len(codigos), LIMITE_POR_CONSULTA)
        ]
        quantidade_sessoes = min(FRACTION_SESSOES_SIMULTANEAS, len(lotes))
        log(
            f"Consultando {len(lotes)} lote(s) de performance em "
            f"{quantidade_sessoes} sessão(ões) Fraction simultânea(s)."
        )
        lock_log = Lock()

        def log_concorrente(mensagem):
            with lock_log:
                log(mensagem)

        numeros_lotes = list(range(1, len(lotes) + 1))
        resultados_por_lote, falhas_por_lote = asyncio.run(
            _processar_lotes_em_uma_janela(
                lotes,
                numeros_lotes,
                pasta_bases,
                quantidade_sessoes,
                log_concorrente,
            )
        )
        for numero_lote, erro in falhas_por_lote.items():
            codigos_falhos.update(lotes[numero_lote - 1])
            log_concorrente(
                f"Lote {numero_lote}: falha definitiva após as recuperações: "
                f"{type(erro).__name__}: {erro}"
            )

        arquivos_bases = [
            resultados_por_lote[numero]
            for numero in sorted(resultados_por_lote)
        ]
        return _finalizar_extracao(
            base_preparada=base_preparada,
            coluna_codigo=coluna_codigo,
            modo_data=modo_data,
            arquivos_bases=arquivos_bases,
            codigos_falhos=codigos_falhos,
            pasta_execucao=pasta_execucao,
            log=log,
        )

    with sync_playwright() as playwright:
        browser = None
        context = None
        page = None

        def fechar_sessao():
            nonlocal browser, context, page

            if context is not None:
                try:
                    context.close()
                except Exception as erro:
                    log(
                        "Aviso ao fechar contexto do Fraction: "
                        f"{type(erro).__name__}: {erro}"
                    )

            if browser is not None:
                try:
                    browser.close()
                except Exception as erro:
                    log(
                        "Aviso ao fechar Chromium do Fraction: "
                        f"{type(erro).__name__}: {erro}"
                    )

            browser = None
            context = None
            page = None

        def abrir_sessao():
            nonlocal browser, context, page

            ultimo_erro = None
            for tentativa in range(1, MAX_TENTATIVAS_ABRIR_SESSAO + 1):
                fechar_sessao()
                try:
                    log(
                        "Abrindo Chromium para o Fraction "
                        f"({tentativa}/{MAX_TENTATIVAS_ABRIR_SESSAO})..."
                    )
                    browser = playwright.chromium.launch(headless=HEADLESS)
                    context = browser.new_context(accept_downloads=True)
                    page = context.new_page()
                    log("Autenticando no Fraction...")
                    fazer_login(page)
                    log("Login no Fraction concluído.")
                    return
                except Exception as erro:
                    ultimo_erro = erro
                    log(
                        "Falha ao abrir/autenticar no Fraction: "
                        f"{type(erro).__name__}: {erro}"
                    )
                    fechar_sessao()
                    if tentativa < MAX_TENTATIVAS_ABRIR_SESSAO:
                        time.sleep(2)

            raise RuntimeError(
                "Não foi possível abrir uma sessão do Fraction após "
                f"{MAX_TENTATIVAS_ABRIR_SESSAO} tentativas."
            ) from ultimo_erro

        def recuperar_sessao():
            if page is None or browser is None:
                abrir_sessao()
                return
            try:
                if not browser.is_connected():
                    log(
                        "O Chromium do Fraction foi encerrado; abrindo uma "
                        "sessão nova para recuperar a consulta."
                    )
                    abrir_sessao()
                    return
            except PlaywrightError:
                abrir_sessao()
                return
            recuperar_sessao_fraction(
                page,
                log,
                login_callback=lambda: fazer_login(page),
            )

        try:
            try:
                abrir_sessao()
            except Exception as erro_login:
                log(
                    "Fraction indisponível no início da extração. "
                    "Todos os códigos preparados irão para a planilha "
                    "de reimportação. "
                    f"Detalhe: {type(erro_login).__name__}: {erro_login}"
                )
                codigos_falhos.update(codigos)

            total = len(codigos)

            for inicio in range(0, total, LIMITE_POR_CONSULTA):
                lote = codigos[
                    inicio:inicio + LIMITE_POR_CONSULTA
                ]
                numero_lote = (
                    inicio // LIMITE_POR_CONSULTA
                ) + 1

                if all(
                    codigo in codigos_falhos
                    for codigo in lote
                ):
                    continue

                log(
                    f"Processando lote {numero_lote} "
                    f"com {len(lote)} código(s)."
                )

                def consultar_lote():
                    return processar_lote(
                        page,
                        lote,
                        numero_lote,
                        pasta_bases,
                    )

                def consultar_lote_resiliente():
                    ultimo_erro = None
                    for ciclo in range(1, MAX_CICLOS_SESSAO_POR_LOTE + 1):
                        if page is None or browser is None:
                            try:
                                abrir_sessao()
                            except Exception as erro_abertura:
                                ultimo_erro = erro_abertura
                                log(
                                    f"Lote {numero_lote}: não foi possível abrir "
                                    f"o Chromium no ciclo {ciclo}/"
                                    f"{MAX_CICLOS_SESSAO_POR_LOTE}: "
                                    f"{type(erro_abertura).__name__}: "
                                    f"{erro_abertura}"
                                )
                                continue
                        try:
                            return executar_com_retentativas_fraction(
                                consultar_lote,
                                recuperar_sessao,
                                log,
                                descricao=f"Lote {numero_lote}",
                                tentativas=MAX_TENTATIVAS_LOTE_POR_SESSAO,
                            )
                        except Exception as erro:
                            ultimo_erro = erro
                            log(
                                f"Lote {numero_lote}: falha na consulta no "
                                f"ciclo {ciclo}/{MAX_CICLOS_SESSAO_POR_LOTE}: "
                                f"{type(erro).__name__}: {erro}"
                            )
                            if ciclo >= MAX_CICLOS_SESSAO_POR_LOTE:
                                break
                            log(
                                f"Lote {numero_lote}: descartando a sessão atual "
                                "e abrindo um Chromium novo antes de tentar de novo."
                            )
                            try:
                                abrir_sessao()
                            except Exception as erro_abertura:
                                ultimo_erro = erro_abertura
                                log(
                                    f"Lote {numero_lote}: a sessão nova também "
                                    "falhou ao abrir: "
                                    f"{type(erro_abertura).__name__}: "
                                    f"{erro_abertura}"
                                )

                    if ultimo_erro is not None:
                        raise ultimo_erro
                    raise RuntimeError(
                        f"Lote {numero_lote}: consulta não concluída."
                    )

                try:
                    arquivo_base = consultar_lote_resiliente()

                    arquivos_bases.append(
                        arquivo_base
                    )
                    log(
                        f"Lote {numero_lote} salvo em: {arquivo_base}"
                    )

                except Exception as erro_lote:
                    codigos_falhos.update(lote)
                    log(
                        f"Lote {numero_lote}: falha definitiva após as "
                        "recuperações de sessão. "
                        f"{type(erro_lote).__name__}: {erro_lote}"
                    )
                    try:
                        abrir_sessao()
                    except Exception as erro_reabertura:
                        restantes = codigos[inicio + LIMITE_POR_CONSULTA:]
                        codigos_falhos.update(restantes)
                        log(
                            "Não foi possível restabelecer o Fraction. Os lotes "
                            "restantes irão para a planilha de reimportação. "
                            f"Detalhe: {type(erro_reabertura).__name__}: "
                            f"{erro_reabertura}"
                        )
                        break

        finally:
            fechar_sessao()

    return _finalizar_extracao(
        base_preparada=base_preparada,
        coluna_codigo=coluna_codigo,
        modo_data=modo_data,
        arquivos_bases=arquivos_bases,
        codigos_falhos=codigos_falhos,
        pasta_execucao=pasta_execucao,
        log=log,
    )
