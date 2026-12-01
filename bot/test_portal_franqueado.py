"""Abre o Portal do Franqueado e testa somente o login."""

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

        print("Preenchendo usuário...")
        page.get_by_role("textbox", name="E-mail").fill(
            PORTAL_DO_FRANQUEADO_USER
        )

        print("Preenchendo senha...")
        page.get_by_role("textbox", name="Senha").fill(
            PORTAL_DO_FRANQUEADO_PASSWORD
        )

        print("Enviando login...")
        page.get_by_role("button", name="ENTRAR").click()
        print("Fechando o alerta...")
        page.locator("#img-alerta").click()
        print("Abrindo o menu...")
        page.get_by_role("img").nth(3).click()
        print("Passando o mouse sobre Atendimento...")
        page.get_by_role("link", name="Atendimento").hover()
        print("Passando o mouse sobre Matriz...")
        page.get_by_role("link", name="Matriz").hover()
        print("Clicando em Solicitação...")
        page.get_by_role("link", name="Solicitação").click()
        print("Solicitação selecionada. O teste para aqui.")

        try:
            input("Confira o resultado no navegador e pressione ENTER para fechar...")
        finally:
            browser.close()


if __name__ == "__main__":
    main()
