"""Abre o Portal do Franqueado, faz login e mantém a sessão para inspeção manual."""

import sys
from pathlib import Path

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from utils.config import (
    PORTAL_DO_FRANQUEADO_PASSWORD,
    PORTAL_DO_FRANQUEADO_USER,
    URL_PORTAL_DO_FRANQUEADO,
)


def main() -> None:
    configuracao_faltante = [
        nome
        for nome, valor in (
            ("URL_PORTAL_DO_FRANQUEADO", URL_PORTAL_DO_FRANQUEADO),
            ("PORTAL_DO_FRANQUEADO_USER", PORTAL_DO_FRANQUEADO_USER),
            ("PORTAL_DO_FRANQUEADO_PASSWORD", PORTAL_DO_FRANQUEADO_PASSWORD),
        )
        if not valor
    ]
    if configuracao_faltante:
        raise RuntimeError(
            "Configure no arquivo bot/.env: "
            + ", ".join(configuracao_faltante)
            + "."
        )

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=False)
        page = browser.new_page()
        page.set_default_timeout(60_000)
        page.set_default_navigation_timeout(180_000)

        print("Abrindo Portal do Franqueado...")
        page.goto(
            URL_PORTAL_DO_FRANQUEADO,
            wait_until="domcontentloaded",
            timeout=120_000,
        )

        print("Preenchendo credenciais e enviando login...")
        page.get_by_role("textbox", name="E-mail", exact=True).fill(
            PORTAL_DO_FRANQUEADO_USER
        )
        page.get_by_role("textbox", name="Senha", exact=True).fill(
            PORTAL_DO_FRANQUEADO_PASSWORD
        )
        page.get_by_role("button", name="ENTRAR", exact=True).click()

        print("Aguardando confirmação do login...")
        try:
            page.locator("#img-alerta").wait_for(
                state="visible",
                timeout=60_000,
            )
        except PlaywrightTimeoutError as erro:
            detalhe = page.locator("body").inner_text(timeout=5_000)
            raise RuntimeError(
                "O Portal não confirmou o login. Verifique as credenciais ou "
                f"a mensagem exibida na página: {detalhe[:500]}"
            ) from erro
        print("Login confirmado; mantendo o navegador aberto.")

        try:
            input(
                "Navegador mantido aberto para mapeamento manual. "
                "Pressione ENTER neste terminal para fechar..."
            )
        finally:
            browser.close()


if __name__ == "__main__":
    main()
