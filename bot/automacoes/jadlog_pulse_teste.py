"""Fluxo exploratório do Jadlog Pulse, com perfil persistente e OTP externo."""

import re
import os
import socket
from pathlib import Path
from typing import Callable

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from utils.config import (
    HEADLESS,
    JADLOG_PULSE_PASSWORD,
    JADLOG_PULSE_USER,
    PERFIL_JADLOG_PULSE,
    RESULTADOS_JADLOG_PULSE,
    URL_JADLOG_PULSE,
)

TIMEOUT_DOWNLOAD_PULSE_MS = 300_000
TIMEOUT_CLIQUE_DOWNLOAD_PULSE_MS = 60_000


def _preparar_perfil_pulse(log: Callable[[str], None]) -> None:
    """Recusa perfil em uso e remove somente links de lock comprovadamente órfãos."""
    caminho_lock = PERFIL_JADLOG_PULSE / "SingletonLock"
    if not caminho_lock.is_symlink():
        return

    try:
        dono = os.readlink(caminho_lock)
        host, pid_texto = dono.rsplit("-", 1)
        pid = int(pid_texto)
    except (OSError, ValueError):
        raise RuntimeError(
            "O perfil do Jadlog Pulse contém um SingletonLock que não pode ser "
            "validado. Feche todas as janelas Chromium do Pulse e tente novamente."
        ) from None

    if host != socket.gethostname():
        raise RuntimeError(
            "O perfil do Jadlog Pulse parece estar aberto em outra sessão "
            f"({dono}). Feche essa sessão antes de iniciar outra."
        )

    caminho_processo = Path("/proc") / str(pid)
    try:
        argumentos = (caminho_processo / "cmdline").read_bytes()
    except FileNotFoundError:
        # O PID gravado no link já não existe; é seguro remover o lock órfão.
        argumentos = b""
    except PermissionError:
        raise RuntimeError(
            f"Não consegui verificar o processo {pid} que consta no lock do "
            "perfil do Jadlog Pulse. Feche a janela Chromium correspondente "
            "ou tente novamente com as mesmas permissões do processo."
        ) from None

    argumentos_processo = [
        argumento.decode(errors="replace")
        for argumento in argumentos.split(b"\0")
        if argumento
    ]
    perfil_esperado = str(PERFIL_JADLOG_PULSE.resolve())
    perfil_informado = None
    for indice, argumento in enumerate(argumentos_processo):
        if argumento.startswith("--user-data-dir="):
            perfil_informado = argumento.split("=", 1)[1]
            break
        if argumento == "--user-data-dir" and indice + 1 < len(argumentos_processo):
            perfil_informado = argumentos_processo[indice + 1]
            break

    if perfil_informado:
        try:
            processo_usa_perfil = (
                str(Path(perfil_informado).resolve()) == perfil_esperado
            )
        except OSError:
            processo_usa_perfil = False
        if processo_usa_perfil:
            raise RuntimeError(
                f"O perfil do Jadlog Pulse ainda está em uso pelo processo {pid}. "
                "Feche a janela Chromium correspondente antes de tentar novamente."
            )
        log(
            f"O PID {pid} do lock foi reutilizado por outro processo; "
            "ele não está usando o perfil do Pulse."
        )
    elif argumentos_processo:
        log(
            f"O processo {pid} não está usando o perfil do Pulse; "
            "removendo o lock órfão."
        )
    elif argumentos:
        raise RuntimeError(
            f"Não consegui confirmar se o processo {pid} está usando o perfil "
            "do Jadlog Pulse. Feche a janela Chromium correspondente e tente novamente."
        )

    for nome in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        link = PERFIL_JADLOG_PULSE / nome
        if link.is_symlink():
            link.unlink()
    log(f"Lock órfão do perfil Pulse (PID {pid}) removido com segurança.")


def executar_teste_jadlog_pulse(
    log: Callable[[str], None] = print,
    solicitar_token: Callable[[], str] = lambda: input("Token Jadlog Pulse: ").strip(),
    aguardar_fechamento: Callable[[], None] = lambda: input(
        "Sessão aberta para inspeção. Pressione ENTER para fechar..."
    ),
) -> Path:
    """Abre o dashboard, autentica se necessário e baixa o arquivo da Iguá Sport."""
    faltantes = [
        nome
        for nome, valor in (
            ("JADLOG_PULSE_USER", JADLOG_PULSE_USER),
            ("JADLOG_PULSE_PASSWORD", JADLOG_PULSE_PASSWORD),
        )
        if not valor
    ]
    if faltantes:
        raise RuntimeError(
            "Configure no bot/.env: " + ", ".join(faltantes) + "."
        )

    PERFIL_JADLOG_PULSE.mkdir(parents=True, exist_ok=True)
    RESULTADOS_JADLOG_PULSE.mkdir(parents=True, exist_ok=True)
    _preparar_perfil_pulse(log)

    with sync_playwright() as playwright:
        contexto = playwright.chromium.launch_persistent_context(
            user_data_dir=str(PERFIL_JADLOG_PULSE),
            headless=HEADLESS,
            no_viewport=True,
        )
        try:
            pagina = contexto.pages[0] if contexto.pages else contexto.new_page()
            pagina.set_default_timeout(30_000)
            pagina.set_default_navigation_timeout(120_000)
            log(f"Abrindo Jadlog Pulse: {URL_JADLOG_PULSE}")
            pagina.goto(
                URL_JADLOG_PULSE,
                wait_until="domcontentloaded",
                timeout=120_000,
            )

            campo_usuario = pagina.get_by_role(
                "textbox", name="Usuário", exact=True
            )
            try:
                campo_usuario.wait_for(state="visible", timeout=8_000)
            except PlaywrightTimeoutError:
                campo_usuario = None

            if campo_usuario is not None:
                log("Login solicitado; preenchendo usuário e senha.")
                campo_usuario.fill(JADLOG_PULSE_USER)
                pagina.locator('input[type="password"]').fill(
                    JADLOG_PULSE_PASSWORD
                )
                pagina.get_by_role("button", name="Entrar", exact=True).click()

                token_solicitado = False
                try:
                    pagina.wait_for_function(
                        """() => {
                            const texto = document.body?.innerText || "";
                            return location.pathname.includes("verify-otp")
                                || texto.includes("Verificação de Segurança")
                                || texto.includes("Digite o código de 6 dígitos");
                        }""",
                        timeout=30_000,
                    )
                    token_solicitado = True
                    log("O Jadlog Pulse solicitou token de autenticação.")
                    token = solicitar_token().strip()
                except PlaywrightTimeoutError:
                    log("Não apareceu solicitação de token após o login.")

                if token_solicitado:
                    if not token:
                        raise RuntimeError(
                            "A autenticação do Jadlog Pulse precisa do token de 6 dígitos."
                        )

                    entradas = pagina.locator('input[maxlength="1"]:visible')
                    if entradas.count() != len(token):
                        entradas = pagina.locator("input:visible")
                    if entradas.count() == len(token):
                        for indice, digito in enumerate(token):
                            entradas.nth(indice).fill(digito)
                    else:
                        primeira_entrada = entradas.first
                        primeira_entrada.click()
                        pagina.keyboard.insert_text(token)

                    botao_verificar = pagina.get_by_role(
                        "button", name="Verificar", exact=True
                    )
                    try:
                        pagina.wait_for_function(
                            """() => {
                                if (!location.pathname.includes('verify-otp')) {
                                    return true;
                                }
                                const botao = Array.from(
                                    document.querySelectorAll('button')
                                ).find((item) =>
                                    item.getAttribute('aria-label') === 'Verificar'
                                );
                                return Boolean(botao && !botao.disabled);
                            }""",
                            timeout=60_000,
                        )
                    except PlaywrightTimeoutError as erro:
                        raise RuntimeError(
                            "O Jadlog Pulse não habilitou a verificação do token nem "
                            "concluiu a autenticação."
                        ) from erro

                    # Algumas versões do Pulse enviam o código assim que o
                    # último dígito é preenchido. Nesse caso, a tela OTP pode
                    # navegar para o dashboard enquanto o botão fica disabled;
                    # só clicamos quando ainda estamos na tela e ele está ativo.
                    if "verify-otp" in pagina.url:
                        botao_verificar = pagina.get_by_role(
                            "button", name="Verificar", exact=True
                        )
                        if botao_verificar.is_enabled():
                            try:
                                botao_verificar.click(timeout=10_000)
                                log("Token enviado pelo botão Verificar.")
                            except PlaywrightTimeoutError:
                                # O preenchimento pode disparar o envio entre
                                # is_enabled() e click(), removendo o botão.
                                if "verify-otp" in pagina.url:
                                    raise
                                log(
                                    "O Pulse enviou o token automaticamente "
                                    "durante a tentativa de clique."
                                )
                        else:
                            log(
                                "O Pulse já está processando o token; "
                                "aguardando a navegação automática."
                            )

                        try:
                            pagina.wait_for_function(
                                "!location.pathname.includes('verify-otp')",
                                timeout=60_000,
                            )
                        except PlaywrightTimeoutError as erro:
                            raise RuntimeError(
                                "O Jadlog Pulse não aceitou o token ou não concluiu "
                                "a autenticação."
                            ) from erro
                    log("Token aceito; autenticação concluída.")

                try:
                    campo_usuario.wait_for(state="hidden", timeout=45_000)
                except PlaywrightTimeoutError as erro:
                    raise RuntimeError(
                        "O login não avançou após o envio das credenciais/token."
                    ) from erro

            log(f"Sessão autenticada. Página atual: {pagina.url}")
            botao_fechar_chat = pagina.locator(
                ".woot-elements--right.woot-widget-bubble.woot--close"
            )
            try:
                botao_fechar_chat.wait_for(state="visible", timeout=2_000)
            except PlaywrightTimeoutError:
                pass
            else:
                botao_fechar_chat.click(timeout=5_000)
                log("Widget de atendimento do Pulse fechado antes do aviso.")

            botao_entendi = pagina.get_by_role(
                "button", name="Entendi", exact=True
            )
            try:
                botao_entendi.wait_for(state="visible", timeout=5_000)
            except PlaywrightTimeoutError:
                pass
            else:
                botao_entendi.click()
                log("Aviso de boas-vindas fechado.")

            try:
                botao_fechar_chat.wait_for(state="visible", timeout=2_000)
            except PlaywrightTimeoutError:
                pass
            else:
                botao_fechar_chat.click(timeout=5_000)
                log("Widget de atendimento do Pulse fechado após o aviso.")

            seletor_empresa = pagina.get_by_role(
                "combobox", name="Buscar empresa ou grupo...", exact=True
            )
            seletor_empresa.click()
            seletor_empresa.fill("IGUASPORT LTDA")
            pagina.locator("#pv_id_5_0").click()
            log("Empresa selecionada: IGUASPORT LTDA.")

            botoes_sem_texto = pagina.get_by_role("button").filter(
                has_text=re.compile(r"^$")
            )
            total_botoes_sem_texto = botoes_sem_texto.count()
            log(
                f"Botões sem texto encontrados no Pulse: {total_botoes_sem_texto}."
            )

            tentativas_download = [
                (
                    "seletor .absolute.top-2 > .p-button",
                    pagina.locator(".absolute.top-2 > .p-button").first,
                )
            ]
            if total_botoes_sem_texto > 5:
                botao_indice = botoes_sem_texto.nth(5)
                resumo_botao = botao_indice.evaluate(
                    "elemento => ({ariaLabel: elemento.getAttribute('aria-label'), "
                    "title: elemento.getAttribute('title'), "
                    "classe: elemento.className})"
                )
                eh_widget_chat = (
                    "woot" in str(resumo_botao.get("classe", "")).lower()
                    or str(resumo_botao.get("title", "")).lower()
                    == "open chat window"
                )
                if eh_widget_chat:
                    log(
                        "O botão sem texto de índice 5 é o chat do Pulse; "
                        "não será clicado como botão de download."
                    )
                else:
                    log(
                        "Alvo alternativo de download (índice 5): "
                        f"{resumo_botao}."
                    )
                    tentativas_download.append(
                        (
                            "botão sem texto, índice 5",
                            botao_indice,
                        )
                    )
            else:
                log(
                    "O botão sem texto de índice 5 não está disponível; "
                    "o seletor .absolute.top-2 > .p-button será usado."
                )

            download = None
            erros_download = []
            for descricao, botao in tentativas_download:
                log(
                    f"Tentando baixar pelo {descricao}; aguardarei até 5 minutos."
                )
                try:
                    with pagina.expect_download(
                        timeout=TIMEOUT_DOWNLOAD_PULSE_MS
                    ) as download_info:
                        botao.click(timeout=TIMEOUT_CLIQUE_DOWNLOAD_PULSE_MS)
                    download = download_info.value
                    log(f"Download iniciado pelo {descricao}.")
                    break
                except PlaywrightTimeoutError as erro:
                    erros_download.append(f"{descricao}: {erro}")
                    log(
                        f"O {descricao} não iniciou o download; "
                        "tentando a próxima forma."
                    )

            if download is None:
                detalhes = " | ".join(erros_download)
                raise RuntimeError(
                    "Nenhum dos dois botões do Jadlog Pulse iniciou o download "
                    f"após as tentativas. URL atual: {pagina.url}. Detalhes: {detalhes}"
                )

            destino = RESULTADOS_JADLOG_PULSE / download.suggested_filename
            download.save_as(destino)
            log(f"Download salvo em: {destino}")
            log(f"Arquivo baixado: {download.suggested_filename}")

            aguardar_fechamento()
            return destino
        finally:
            contexto.close()
