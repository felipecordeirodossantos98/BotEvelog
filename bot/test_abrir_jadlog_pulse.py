"""Abre o Jadlog Pulse numa sessão isolada para inspeção visual."""

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from utils.config import PERFIL_JADLOG_PULSE_INSPECAO, URL_JADLOG_PULSE


def main() -> None:
    PERFIL_JADLOG_PULSE_INSPECAO.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as playwright:
        contexto = playwright.chromium.launch_persistent_context(
            user_data_dir=str(PERFIL_JADLOG_PULSE_INSPECAO),
            headless=False,
            no_viewport=True,
        )
        try:
            pagina = contexto.pages[0] if contexto.pages else contexto.new_page()
            pagina.set_default_navigation_timeout(120_000)
            print(f"Abrindo Jadlog Pulse em sessão isolada: {URL_JADLOG_PULSE}")
            pagina.goto(
                URL_JADLOG_PULSE,
                wait_until="domcontentloaded",
                timeout=120_000,
            )
            botao_entendi = pagina.get_by_role(
                "button", name="Entendi", exact=True
            )
            try:
                botao_entendi.click(timeout=5_000)
                print("Aviso inicial fechado pelo botão Entendi.")
            except PlaywrightTimeoutError:
                print("O aviso inicial Entendi não apareceu.")
            print(f"Página aberta: {pagina.url}")
            print(f"Título: {pagina.title()}")
            input(
                "Sessão isolada mantida aberta para inspeção. "
                "Pressione ENTER neste terminal para fechar..."
            )
        finally:
            contexto.close()


if __name__ == "__main__":
    main()
