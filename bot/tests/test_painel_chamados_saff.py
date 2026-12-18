"""Valida manualmente o caminho Atendimento > Saff > Painel Chamados."""

from __future__ import annotations

import sys
import time
from pathlib import Path

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from automacoes.abertura_tickets_busca import _consultar_cte_painel_chamados
from automacoes.termos_irregularidade import carregar_fila_termo_irregularidade
from servicos.portal_franqueado import (
    abrir_menu_atendimento_opcao,
    localizar_campo_pesquisa_solicitacoes,
)
from utils.config import (
    PORTAL_DO_FRANQUEADO_PASSWORD,
    PORTAL_DO_FRANQUEADO_USER,
    URL_PORTAL_DO_FRANQUEADO,
)


def _validar_configuracao() -> None:
    faltantes = [
        nome
        for nome, valor in (
            ("URL_PORTAL_DO_FRANQUEADO", URL_PORTAL_DO_FRANQUEADO),
            ("PORTAL_DO_FRANQUEADO_USER", PORTAL_DO_FRANQUEADO_USER),
            ("PORTAL_DO_FRANQUEADO_PASSWORD", PORTAL_DO_FRANQUEADO_PASSWORD),
        )
        if not valor
    ]
    if faltantes:
        raise RuntimeError(
            "Configure no arquivo bot/.env: " + ", ".join(faltantes) + "."
        )


def _tela_de_login_zendesk(page) -> bool:
    """Identifica o redirecionamento eventual do Painel para autenticação."""
    url = (page.url or "").lower()
    if "zendesk.com" in url and any(
        trecho in url for trecho in ("/login", "/access/", "/auth/")
    ):
        return True
    for nome in ("Sign in", "Entrar", "Fazer login"):
        try:
            titulo = page.get_by_role("heading", name=nome, exact=False)
            if titulo.count() and titulo.first.is_visible():
                return True
        except Exception:
            pass
    try:
        return bool(
            page.locator('input[type="password"]').count()
            and page.locator('input[type="password"]').first.is_visible()
        )
    except Exception:
        return False


def _formulario_solicitacoes_visivel(page) -> bool:
    """Confirma o título da página e o campo de busca do Zendesk."""
    try:
        titulo = page.get_by_role("heading", name="Solicitações", exact=True)
        campo = localizar_campo_pesquisa_solicitacoes(page)
        filtrar = page.get_by_role("button", name="Filtrar", exact=True)
        return bool(
            titulo.count()
            and titulo.is_visible()
            and campo is not None
            and filtrar.count()
            and filtrar.is_visible()
        )
    except Exception:
        return False


def main() -> None:
    _validar_configuracao()
    fila = carregar_fila_termo_irregularidade()
    if fila.empty:
        raise RuntimeError(
            "A base Decathlon não tem CTEs com Status CUSTODIA e "
            "Descrição TERMO DE IRREGULARIDADE."
        )
    ctes = fila["CTE"].astype(str).tolist()
    print(
        f"Carregados {len(ctes)} CTE(s) da base Decathlon "
        "(CUSTODIA + TERMO DE IRREGULARIDADE)."
    )

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=False,
            args=["--start-maximized"],
        )
        context = browser.new_context(no_viewport=True)
        page = context.new_page()
        page.set_default_timeout(60_000)
        page.set_default_navigation_timeout(180_000)

        try:
            print("Abrindo o Portal do Franqueado...")
            page.goto(
                URL_PORTAL_DO_FRANQUEADO,
                wait_until="domcontentloaded",
                timeout=180_000,
            )

            print("Preenchendo as credenciais...")
            page.get_by_role("textbox", name="E-mail", exact=True).fill(
                PORTAL_DO_FRANQUEADO_USER
            )
            page.get_by_role("textbox", name="Senha", exact=True).fill(
                PORTAL_DO_FRANQUEADO_PASSWORD
            )
            page.get_by_role("button", name="ENTRAR", exact=True).click()

            print("Aguardando o login ser confirmado...")
            try:
                page.locator("#img-alerta").wait_for(
                    state="visible",
                    timeout=60_000,
                )
            except PlaywrightTimeoutError as erro:
                detalhe = page.locator("body").inner_text(timeout=5_000)
                raise RuntimeError(
                    "O Portal não confirmou o login. Mensagem visível: "
                    f"{detalhe[:500]}"
                ) from erro

            print("Abrindo o menu do Portal...")
            page.locator("#img-alerta").click()
            page.get_by_role("img").nth(3).click()
            abrir_menu_atendimento_opcao(
                page,
                "Saff",
                print,
                contexto="Teste Painel Chamados Saff",
            )

            link_painel = page.get_by_role(
                "link",
                name="Painel Chamados",
                exact=True,
            ).first
            link_painel.wait_for(state="visible", timeout=20_000)
            print("Abrindo Painel Chamados pelo menu Saff...")
            link_painel.click(timeout=60_000)

            prazo = time.monotonic() + 60
            painel = None
            login_zendesk = None
            while time.monotonic() < prazo:
                for candidata in reversed(context.pages):
                    try:
                        if _tela_de_login_zendesk(candidata):
                            login_zendesk = candidata
                        cabecalho = candidata.get_by_role("heading", name="Solicitações", exact=False)
                        tem_cabecalho = cabecalho.count() and cabecalho.first.is_visible()
                        if tem_cabecalho or _formulario_solicitacoes_visivel(candidata):
                            painel = candidata
                            break
                    except Exception:
                        continue
                if painel is not None:
                    break
                page.wait_for_timeout(500)

            if painel is None:
                guias = "; ".join(
                    f"{guia.url} ({guia.title()})" for guia in context.pages
                )
                motivo = (
                    "O Zendesk redirecionou para autenticação. "
                    if login_zendesk is not None
                    else "A tela não apresentou o cabeçalho ‘Solicitações’ nem o formulário de busca. "
                )
                raise RuntimeError(
                    "O caminho Atendimento > Saff > Painel Chamados não confirmou "
                    f"a tela correta. {motivo}Guias: {guias}"
                )

            print(f"Painel carregado: {painel.url}")
            print(f"Título: {painel.title()}")
            busca = localizar_campo_pesquisa_solicitacoes(painel)
            if busca is None:
                campos = painel.locator("input").evaluate_all(
                    "elementos => elementos.map(e => ({type: e.type, id: e.id, "
                    "name: e.name, ariaLabel: e.getAttribute('aria-label'), "
                    "placeholder: e.placeholder, visivel: !!(e.offsetWidth || "
                    "e.offsetHeight || e.getClientRects().length)}))"
                )
                raise RuntimeError(
                    "A página abriu, mas não tem campo de pesquisa visível. "
                    f"Inputs encontrados: {campos}"
                )
            print("Campo de pesquisa localizado; consultando por Enter.")
            print(f"Seletor resolvido: {busca.evaluate('(el) => el.outerHTML')[:300]}")

            encontrados = []
            falhas = []
            for numero, cte in enumerate(ctes, start=1):
                print(f"Consultando CTE {numero}/{len(ctes)}: {cte}")
                try:
                    resultado = _consultar_cte_painel_chamados(painel, cte)
                except Exception as erro:
                    falhas.append((cte, f"{type(erro).__name__}: {erro}"))
                    print(f"  ERRO: {falhas[-1][1]}")
                    continue

                if resultado["encontrou"]:
                    ids = resultado.get("ticket_ids", [])
                    encontrados.append((cte, ids))
                    print(
                        "  TICKET ABERTO: "
                        + (", ".join(ids) if ids else "ID não capturado")
                    )
                else:
                    print("  Nenhum ticket com status Aberto.")

            print("\nResumo da consulta da base:")
            print(f"  Consultados: {len(ctes)}")
            print(f"  Com ticket aberto: {len(encontrados)}")
            print(f"  Sem ticket aberto: {len(ctes) - len(encontrados) - len(falhas)}")
            print(f"  Com falha de consulta: {len(falhas)}")
            if falhas:
                print("CTEs que precisam ser conferidos:")
                for cte, erro in falhas:
                    print(f"  {cte}: {erro}")
            input(
                "Teste concluído. Navegador mantido aberto para inspeção. "
                "Pressione ENTER neste terminal para fechar..."
            )
        finally:
            context.close()
            browser.close()


if __name__ == "__main__":
    main()
