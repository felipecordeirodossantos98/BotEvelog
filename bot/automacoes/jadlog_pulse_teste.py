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

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        pass
    except PermissionError:
        raise RuntimeError(
            f"O perfil do Jadlog Pulse ainda está em uso pelo processo {pid}. "
            "Feche a janela Chromium correspondente antes de tentar novamente."
        ) from None
    else:
        raise RuntimeError(
            f"O perfil do Jadlog Pulse ainda está em uso pelo processo {pid}. "
            "Feche a janela Chromium correspondente antes de tentar novamente."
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
                    if botao_verificar.is_visible():
                        botao_verificar.click()
                    log("Token enviado; aguardando autenticação.")

                    try:
                        pagina.wait_for_function(
                            "!location.pathname.includes('verify-otp')",
                            timeout=60_000,
                        )
                    except PlaywrightTimeoutError as erro:
                        raise RuntimeError(
                            "O Jadlog Pulse não aceitou o token ou não concluiu a autenticação."
                        ) from erro

                try:
                    campo_usuario.wait_for(state="hidden", timeout=45_000)
                except PlaywrightTimeoutError as erro:
                    raise RuntimeError(
                        "O login não avançou após o envio das credenciais/token."
                    ) from erro

            log(f"Sessão autenticada. Página atual: {pagina.url}")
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
            with pagina.expect_download(timeout=120_000) as download_info:
                botoes_sem_texto.nth(5).click()
            download = download_info.value
            destino = RESULTADOS_JADLOG_PULSE / download.suggested_filename
            download.save_as(destino)
            log(f"Download salvo em: {destino}")
            log(f"Arquivo baixado: {download.suggested_filename}")

            aguardar_fechamento()
            return destino
        finally:
            contexto.close()
