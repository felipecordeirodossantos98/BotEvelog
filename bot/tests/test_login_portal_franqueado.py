"""Abre o Portal do Franqueado, faz login e mantém a sessão para inspeção manual."""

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

        print("Abrindo Portal do Franqueado...")
        page.goto(
            URL_PORTAL_DO_FRANQUEADO,
            wait_until="domcontentloaded",
            timeout=120_000,
        )

        print("Preenchendo credenciais e enviando login...")
        page.get_by_role("textbox", name="E-mail").fill(
            PORTAL_DO_FRANQUEADO_USER
        )
        page.get_by_role("textbox", name="Senha").fill(
            PORTAL_DO_FRANQUEADO_PASSWORD
        )
        page.get_by_role("button", name="ENTRAR").click()

        try:
            input(
                "Navegador mantido aberto para mapeamento manual. "
                "Pressione ENTER neste terminal para fechar..."
            )
        finally:
            browser.close()


if __name__ == "__main__":
    main()
