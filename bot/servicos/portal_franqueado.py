"""Integração reutilizável com o Portal do Franqueado e seu formulário Zendesk.

Este módulo concentra abertura de sessões, navegação, leitura/seleção de campos,
verificação de bloqueios e detecção de solicitações existentes. As automações
mantêm aqui suas regras de negócio e montam seus próprios dados de solicitação.
"""

from __future__ import annotations

import asyncio
import re
import time
import unicodedata
from threading import Event
from typing import Callable

from playwright.async_api import TimeoutError as PlaywrightAsyncTimeoutError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from servicos.fraction import fechar_recurso_playwright_seguro
from utils.config import (
    PORTAL_DO_FRANQUEADO_PASSWORD,
    PORTAL_DO_FRANQUEADO_USER,
    SLOW_MO_MS,
    URL_PORTAL_DO_FRANQUEADO,
)


OPCOES_REGIAO_POR_UF = {
    "AC": "Acre - AC",
    "AL": "Alagoas - AL",
    "AP": "Amapá - AP",
    "AM": "Amazonas - AM",
    "BA": "Bahia - BA",
    "CE": "Ceará - CE",
    "DF": "Distrito Federal - DF",
    "ES": "Espírito Santo - ES",
    "GO": "Goiás - GO",
    "MA": "Maranhão - MA",
    "MT": "Mato Grosso - MT",
    "MS": "Mato Grosso do Sul - MS",
    "MG": "Minas Gerais - MG",
    "PA": "Pará - PA",
    "PB": "Paraíba - PB",
    "PR": "Paraná - PR",
    "PE": "Pernambuco - PE",
    "PI": "Piauí - PI",
    "RJ": "Rio de Janeiro - RJ",
    "RN": "Rio Grande do Norte - RN",
    "RS": "Rio Grande do Sul - RS",
    "RO": "Rondônia - RO",
    "RR": "Roraima - RR",
    "SC": "Santa Catarina - SC",
    "SP": "São Paulo - SP",
    "SE": "Sergipe - SE",
    "TO": "Tocantins - TO",
}

PRAZO_VERIFICACAO_TICKET_ABERTO_MS = 60_000

TEXTO_LIMITE_SOLICITACOES_ANONIMAS = (
    "O número de novas solicitações anônimas permitidas por hora foi excedido. "
    "Tente novamente mais tarde."
)

EVENTO_LIMITE_SOLICITACOES = Event()

class LimiteSolicitacoesAnonimasError(RuntimeError):
    """Interrompe todos os workers quando o Portal atinge a cota horária."""

def verificar_limite_solicitacoes(page) -> None:
    """Procura o aviso em todas as páginas abertas na sessão do navegador."""
    if EVENTO_LIMITE_SOLICITACOES.is_set():
        raise LimiteSolicitacoesAnonimasError(
            TEXTO_LIMITE_SOLICITACOES_ANONIMAS
        )

    try:
        paginas = page.context.pages
    except Exception:
        paginas = [page]

    for pagina in paginas:
        try:
            texto = pagina.locator("body").inner_text(timeout=750)
        except Exception:
            continue
        if normalizar_texto_portal(TEXTO_LIMITE_SOLICITACOES_ANONIMAS) in normalizar_texto_portal(texto):
            EVENTO_LIMITE_SOLICITACOES.set()
            raise LimiteSolicitacoesAnonimasError(
                TEXTO_LIMITE_SOLICITACOES_ANONIMAS
            )

def normalizar_texto_portal(valor: object) -> str:
    texto = unicodedata.normalize("NFKD", str(valor).strip())
    texto = "".join(
        caractere for caractere in texto if not unicodedata.combining(caractere)
    )
    return " ".join(texto.upper().split())

def normalizar_destino_para_pesquisa(destino: str) -> str:
    """Troca cada sigla LM por HB para consultar o catálogo do Portal."""
    destino = str(destino).strip()
    if destino.lower() in {"", "nan", "none", "<na>"}:
        return ""
    return re.sub(
        r"\bLM\b",
        "HB",
        destino,
        flags=re.IGNORECASE,
    )

def aguardar_elemento_unico(locator, descricao: str, timeout: int = 60_000):
    """Espera o elemento e falha claramente se o seletor for ambíguo."""
    locator.wait_for(state="visible", timeout=timeout)
    quantidade = locator.count()
    if quantidade != 1:
        raise RuntimeError(
            f"Esperava um único elemento para {descricao}, mas encontrei "
            f"{quantidade}."
        )
    return locator


def localizar_campo_pesquisa_solicitacoes(page):
    """Localiza o campo de busca na página Zendesk, mesmo com markup variante."""
    candidatos = (
        page.locator('[data-test-id="requests-search"] input[type="search"]'),
        page.locator('#2--input'),
        page.get_by_role("searchbox"),
        page.locator('input[type="search"]'),
    )
    for candidato in candidatos:
        try:
            for elemento in candidato.all():
                if elemento.is_visible():
                    return elemento
        except Exception:
            continue
    return None


def abrir_menu_atendimento_opcao(
    page,
    nome_opcao: str,
    log,
    contexto: str = "Portal",
):
    """Expande Atendimento e posiciona o mouse na opção indicada."""
    atendimento = page.get_by_role("link", name="Atendimento", exact=True).first
    opcao = page.get_by_role("link", name=nome_opcao, exact=True).first
    atendimento.wait_for(state="visible", timeout=15_000)

    ultimo_erro = None
    for tentativa in range(1, 4):
        try:
            atendimento.hover(timeout=10_000)
            opcao.wait_for(state="visible", timeout=5_000)
            opcao.hover(timeout=10_000)
            return opcao
        except PlaywrightTimeoutError as erro:
            ultimo_erro = erro
            if tentativa < 3:
                log(
                    f"[{contexto}] A opção {nome_opcao} não apareceu após "
                    "passar "
                    f"sobre Atendimento; tentando abrir o menu (tentativa "
                    f"{tentativa + 1}/3)."
                )
                try:
                    atendimento.click(timeout=5_000)
                except Exception:
                    pass

    raise RuntimeError(
        f"O menu Atendimento não exibiu a opção {nome_opcao} após três "
        "tentativas. O Portal pode ter carregado sem a navegação completa."
    ) from ultimo_erro


async def abrir_menu_atendimento_opcao_async(
    page,
    nome_opcao: str,
    log,
    contexto: str = "Portal",
):
    """Versão assíncrona de abrir_menu_atendimento_opcao."""
    atendimento = page.get_by_role("link", name="Atendimento", exact=True).first
    opcao = page.get_by_role("link", name=nome_opcao, exact=True).first
    await atendimento.wait_for(state="visible", timeout=15_000)

    ultimo_erro = None
    for tentativa in range(1, 4):
        try:
            await atendimento.hover(timeout=10_000)
            await opcao.wait_for(state="visible", timeout=5_000)
            await opcao.hover(timeout=10_000)
            return opcao
        except PlaywrightAsyncTimeoutError as erro:
            ultimo_erro = erro
            if tentativa < 3:
                log(
                    f"[{contexto}] A opção {nome_opcao} não apareceu após "
                    "passar "
                    f"sobre Atendimento; tentando abrir o menu (tentativa "
                    f"{tentativa + 1}/3)."
                )
                try:
                    await atendimento.click(timeout=5_000)
                except Exception:
                    pass

    raise RuntimeError(
        f"O menu Atendimento não exibiu a opção {nome_opcao} após três "
        "tentativas. O Portal pode ter carregado sem a navegação completa."
    ) from ultimo_erro


def abrir_menu_atendimento_matriz(page, log, contexto: str = "Portal"):
    """Compatibilidade para os fluxos que usam o submenu Matriz."""
    return abrir_menu_atendimento_opcao(
        page, "Matriz", log, contexto=contexto
    )


async def abrir_menu_atendimento_matriz_async(
    page, log, contexto: str = "Portal"
):
    """Compatibilidade assíncrona para os fluxos que usam Matriz."""
    return await abrir_menu_atendimento_opcao_async(
        page, "Matriz", log, contexto=contexto
    )

def confirmar_campo_portal(page, descricao: str, log: Callable[[str], None]) -> None:
    """Tira o foco do campo para o Portal processar o valor preenchido."""
    verificar_limite_solicitacoes(page)
    titulo_formulario = page.get_by_role(
        "heading",
        name="Enviar uma solicitação",
        exact=True,
    )
    aguardar_elemento_unico(
        titulo_formulario,
        "título do formulário para confirmar o preenchimento",
        timeout=15_000,
    )
    titulo_formulario.click(timeout=15_000)
    log(f"Clique fora do campo '{descricao}' para confirmar o valor.")

def preencher_editor_solicitacao(
    page,
    texto: str,
    log: Callable[[str], None],
) -> None:
    """Preenche o editor rico sem ficar preso a um único seletor acessível."""
    editor_acessivel = page.get_by_role(
        "textbox",
        name="Editor editing area: main.",
        exact=True,
    )
    try:
        editor_acessivel.wait_for(state="visible", timeout=2_500)
        aguardar_elemento_unico(
            editor_acessivel,
            "editor da solicitação",
            timeout=2_500,
        )
        editor_acessivel.fill(texto, timeout=15_000)
        return
    except PlaywrightTimeoutError:
        log("Editor não apareceu como textbox da página; procurando o iframe do editor.")

    # Algumas versões do Zendesk expõem o editor como contenteditable sem
    # atribuir o nome acessível esperado. Procura primeiro na página principal.
    seletores_editor = ('[contenteditable="true"]',)
    for seletor in seletores_editor:
        try:
            candidatos = page.locator(seletor)
            quantidade = candidatos.count()
            for indice in range(quantidade):
                candidato = candidatos.nth(indice)
                if candidato.is_visible(timeout=1_000):
                    candidato.fill(texto, timeout=5_000)
                    log(f"Editor da solicitação preenchido pelo seletor {seletor}.")
                    return
        except Exception:
            continue

    # O editor pode estar dentro de um iframe cujo title muda por idioma/versão.
    for frame in page.frames:
        if frame == page.main_frame:
            continue
        for seletor in ('body[contenteditable="true"]', '[contenteditable="true"]'):
            try:
                candidatos = frame.locator(seletor)
                quantidade = candidatos.count()
                for indice in range(quantidade):
                    candidato = candidatos.nth(indice)
                    if candidato.is_visible(timeout=1_000):
                        candidato.fill(texto, timeout=5_000)
                        log("Editor da solicitação preenchido dentro de um iframe.")
                        return
            except Exception:
                continue

    raise RuntimeError(
        "Não localizei um editor de descrição visível na página nem nos iframes."
    )

def selecionar_opcao_portal(page, nome: str, valor: str) -> str:
    if nome == "Região":
        uf_normalizada = normalizar_texto_portal(valor)
        opcao_regiao = OPCOES_REGIAO_POR_UF.get(uf_normalizada)
        if not opcao_regiao:
            opcao_regiao = next(
                (
                    rotulo
                    for rotulo in OPCOES_REGIAO_POR_UF.values()
                    if normalizar_texto_portal(rotulo) == uf_normalizada
                    or normalizar_texto_portal(rotulo.rsplit(" - ", 1)[0]) == uf_normalizada
                ),
                None,
            )
        if not opcao_regiao:
            raise ValueError(
                f"UF '{valor}' não tem opção de Região mapeada no portal."
            )
        # O campo acessível é um input oculto; clique no texto visível do
        # gatilho correspondente, como no fluxo mapeado manualmente.
        gatilho_regiao = page.locator('[id="id:3--trigger"]')
        placeholder_regiao = gatilho_regiao.get_by_text(
            "-Selecionar uma opção",
            exact=True,
        )
        if placeholder_regiao.count() == 1:
            try:
                placeholder_regiao.click(timeout=5_000)
            except PlaywrightTimeoutError:
                gatilho_regiao.click(timeout=30_000)
        else:
            gatilho_regiao.click(timeout=30_000)
        opcao = page.get_by_text(opcao_regiao, exact=True)
        try:
            aguardar_elemento_unico(
                opcao,
                f"Região '{opcao_regiao}'",
                timeout=30_000,
            )
        except PlaywrightTimeoutError as erro:
            raise RuntimeError(
                f"A opção de Região '{opcao_regiao}' não apareceu no menu."
            ) from erro
        opcao.click(timeout=30_000)
        return opcao_regiao
    else:
        campo = page.get_by_role("combobox", name=nome, exact=True)
        aguardar_elemento_unico(campo, f"campo '{nome}'")
        campo_id = campo.get_attribute("id")
        if campo_id and campo_id.endswith("--input"):
            id_gatilho = campo_id.removesuffix("--input") + "--trigger"
            page.locator(f'[id="{id_gatilho}"]').click(timeout=30_000)
        campo = page.get_by_role("combobox", name=nome, exact=True)
        campo.fill(valor)

    opcoes = page.get_by_role("option")
    try:
        opcoes.first.wait_for(state="visible", timeout=30_000)
    except Exception as erro:
        raise RuntimeError(
            f"Nenhuma opção apareceu para {nome}='{valor}'."
        ) from erro

    valor_busca = normalizar_texto_portal(valor)
    # Lê as opções em uma única chamada: iterar por índices enquanto o portal
    # atualiza o menu pode deixar referências antigas e travar o preenchimento.
    textos_opcoes = [
        texto.strip()
        for texto in opcoes.all_text_contents()
        if texto.strip()
    ]
    # No catálogo, destinos como "CO PATOS 01" podem aparecer como "CO PATOS".
    valor_sem_numero_final = re.sub(r"\s+\d+$", "", valor_busca)
    encontradas = [
        texto
        for texto in textos_opcoes
        if normalizar_texto_portal(texto) in {valor_busca, valor_sem_numero_final}
    ]

    if len(encontradas) != 1:
        raise RuntimeError(
            f"Esperava uma única opção para {nome}='{valor}', "
            f"mas encontrei {len(encontradas)}. Opções visíveis: "
            + "; ".join(textos_opcoes)
        )

    texto_selecionado = encontradas[0]
    opcao_final = page.get_by_role(
        "option",
        name=texto_selecionado,
        exact=True,
    )
    aguardar_elemento_unico(
        opcao_final,
        f"opção de {nome} '{texto_selecionado}'",
    )
    opcao_final.click(timeout=30_000)
    return texto_selecionado

def verificar_solicitacao_aberta(
    page,
    cte: str,
    timeout_ms: int = PRAZO_VERIFICACAO_TICKET_ABERTO_MS,
) -> dict[str, str] | None:
    mensagem = page.locator("#assuntoMessage")
    mensagem_remessa = page.locator("#numeroDaRemessaMessage")
    prazo_final = time.monotonic() + timeout_ms / 1000

    while True:
        verificar_limite_solicitacoes(page)
        try:
            if mensagem_remessa.count() == 1 and mensagem_remessa.is_visible():
                texto_remessa = mensagem_remessa.inner_text(timeout=1_000).strip()
                texto_remessa_normalizado = normalizar_texto_portal(texto_remessa)
                if (
                    "REMESSA" in texto_remessa_normalizado
                    and "EM ROTA" in texto_remessa_normalizado
                ):
                    return {
                        "Ticket ID": "",
                        "Resultado do ticket": "Não criado: remessa em rota",
                        "Resultado do preenchimento": (
                            "Remessa em rota; solicitação ignorada"
                        ),
                        "Observação Fraction": "Não executada: remessa em rota",
                    }
                if "REMESSA ENTREGUE EM" in texto_remessa_normalizado:
                    return {
                        "Ticket ID": "",
                        "Resultado do ticket": "Não criado: remessa entregue",
                        "Resultado do preenchimento": (
                            "Remessa entregue; solicitação ignorada"
                        ),
                        "Observação Fraction": "Não executada: remessa entregue",
                    }

            if mensagem.count() == 1 and mensagem.is_visible():
                texto = mensagem.inner_text(timeout=1_000).strip()
                texto_normalizado = normalizar_texto_portal(texto)
                if (
                    "JA EXISTE UMA SOLICITACAO EM ABERTO" in texto_normalizado
                    and normalizar_texto_portal(cte) in texto_normalizado
                ):
                    correspondencia = re.search(r"\(#\s*(\d+)\)", texto)
                    ticket_id = correspondencia.group(1) if correspondencia else ""
                    return {
                        "Ticket ID": ticket_id,
                        "Resultado do ticket": "Já existe solicitação aberta; não criada",
                        "Resultado do preenchimento": (
                            "Solicitação existente identificada; envio ignorado"
                        ),
                        "Observação Fraction": (
                            "Não executada: solicitação já existente"
                        ),
                    }
        except PlaywrightTimeoutError:
            pass

        if time.monotonic() >= prazo_final:
            return None
        page.wait_for_timeout(250)

def registrar_solicitacao_existente(
    page,
    cte: str,
    destino_portal: str,
    log: Callable[[str], None],
    timeout_ms: int,
) -> dict[str, object] | None:
    existente = verificar_solicitacao_aberta(
        page,
        cte,
        timeout_ms=timeout_ms,
    )
    if not existente:
        return None

    existente["Destino usado no Portal"] = destino_portal
    if str(existente.get("Resultado do ticket", "")).startswith(
        "Não criado: remessa"
    ):
        log(
            f"CTE {cte}: {existente['Resultado do ticket']}; "
            "seguindo para o próximo sem criar ticket."
        )
        return existente
    existente["Observação Fraction"] = "Não executada: solicitação preexistente"
    log(
        f"CTE {cte}: já existe solicitação aberta "
        f"{existente.get('Ticket ID') or '(ID não capturado)'}; envio ignorado."
    )
    return existente

def capturar_id_ticket(page) -> str:
    rotulo_id = page.get_by_text("ID", exact=True)
    try:
        rotulo_id.wait_for(state="visible", timeout=10_000)
        if rotulo_id.count() == 1:
            for profundidade in range(1, 13):
                ancestral = rotulo_id.locator(
                    "xpath=" + "/".join([".."] * profundidade)
                )
                try:
                    texto = ancestral.inner_text(timeout=3_000)
                except PlaywrightTimeoutError:
                    continue
                correspondencia = re.search(r"#\s*(\d+)", texto)
                if correspondencia:
                    return correspondencia.group(1)
    except Exception:
        pass

    # Em algumas respostas do Zendesk o rótulo e o número ficam em ramos
    # diferentes do DOM. Nesse caso, procura o par ID #número no texto visível
    # inteiro, sem aceitar outros números da página como Ticket ID.
    try:
        texto_pagina = page.locator("body").inner_text(timeout=5_000)
    except Exception:
        texto_pagina = ""
    correspondencia = re.search(
        r"\bID\s*#\s*(\d{4,})\b",
        texto_pagina,
        flags=re.IGNORECASE,
    )
    if correspondencia:
        return correspondencia.group(1)

    # Fallback alinhado ao elemento mapeado na interface: o número pode
    # aparecer junto do caractere #, mesmo sem o rótulo ID no mesmo bloco.
    marcadores = page.get_by_text("#")
    for indice in range(min(marcadores.count(), 20)):
        try:
            texto = marcadores.nth(indice).inner_text(timeout=2_000)
        except PlaywrightTimeoutError:
            continue
        correspondencia = re.search(r"#\s*(\d+)", texto)
        if correspondencia:
            return correspondencia.group(1)

    raise RuntimeError("A solicitação foi enviada, mas não localizei o ID do ticket.")

def abrir_proxima_solicitacao(
    page,
    *,
    formulario_atual_reutilizavel: bool = False,
    log: Callable[[str], None] | None = None,
) -> None:
    campo_remessa = page.get_by_role(
        "textbox",
        name="Número da Remessa",
        exact=True,
    )

    # Quando o Portal informa que o CTE já tem uma solicitação aberta, ele
    # mantém o formulário atual. Basta limpar o CTE e preencher o próximo.
    if formulario_atual_reutilizavel:
        try:
            campo_remessa.wait_for(state="visible", timeout=5_000)
            campo_remessa.fill("", timeout=10_000)
            aviso_duplicidade = page.locator("#assuntoMessage")
            try:
                aviso_duplicidade.wait_for(state="hidden", timeout=3_000)
            except PlaywrightTimeoutError:
                if log:
                    log(
                        "O aviso anterior continuou visível após limpar o CTE; "
                        "vou abrir um formulário novo."
                    )
                raise RuntimeError("O aviso de duplicidade não foi limpo.")
            if log:
                log(
                    "O Portal manteve o formulário aberto após detectar "
                    "uma solicitação existente; vou reutilizá-lo para o próximo CTE."
                )
            return
        except (PlaywrightTimeoutError, RuntimeError):
            if log:
                log(
                    "O formulário atual não permaneceu visível após a "
                    "detecção de solicitação existente; tentando abrir um novo."
                )

    # O Zendesk repete o link no cabeçalho e no breadcrumb. Os dois levam ao
    # formulário novo; usar o primeiro evita falhar por locator ambíguo.
    links_nova_solicitacao = page.get_by_role(
        "link",
        name="Enviar uma solicitação",
        exact=True,
    )
    links_nova_solicitacao.first.wait_for(state="visible", timeout=15_000)
    links_nova_solicitacao.first.click(timeout=15_000)
    aguardar_elemento_unico(
        campo_remessa,
        "Número da Remessa no próximo formulário",
        timeout=20_000,
    )
    if campo_remessa.input_value().strip():
        campo_remessa.fill("", timeout=60_000)

def abrir_sessao_portal(
    playwright,
    numero_sessao: int,
    log,
    *,
    browser=None,
    context=None,
    page=None,
):
    possui_browser = browser is None
    possui_contexto = context is None
    if possui_browser:
        browser = playwright.chromium.launch(
            headless=False,
            slow_mo=SLOW_MO_MS,
            args=["--start-maximized"],
        )
    try:
        if possui_contexto:
            context = browser.new_context(no_viewport=True)
        if page is None:
            page = context.new_page()
        page.set_default_timeout(60_000)
        page.set_default_navigation_timeout(180_000)
        log(f"[Portal sessão {numero_sessao}] Abrindo o Portal do Franqueado...")
        page.goto(
            URL_PORTAL_DO_FRANQUEADO,
            wait_until="domcontentloaded",
            timeout=180_000,
        )
        campo_email = page.get_by_role("textbox", name="E-mail", exact=True)
        try:
            campo_email.wait_for(state="visible", timeout=8_000)
        except PlaywrightTimeoutError:
            log(
                f"[Portal sessão {numero_sessao}] A sessão compartilhada "
                "já está autenticada."
            )
        else:
            aguardar_elemento_unico(campo_email, "campo E-mail")
            campo_email.fill(PORTAL_DO_FRANQUEADO_USER, timeout=60_000)
            campo_senha = page.get_by_role("textbox", name="Senha", exact=True)
            aguardar_elemento_unico(campo_senha, "campo Senha")
            campo_senha.fill(PORTAL_DO_FRANQUEADO_PASSWORD, timeout=60_000)
            page.get_by_role("button", name="ENTRAR", exact=True).click(timeout=60_000)
            log(f"[Portal sessão {numero_sessao}] Login concluído.")

        page.locator("#img-alerta").wait_for(state="visible", timeout=60_000)
        page.locator("#img-alerta").click(timeout=60_000)
        page.get_by_role("img").nth(3).click(timeout=60_000)
        abrir_menu_atendimento_matriz(
            page, log, f"Portal sessão {numero_sessao}"
        )
        log(f"[Portal sessão {numero_sessao}] Abrindo a tela Solicitação.")
        with page.expect_popup(timeout=60_000) as popup_info:
            link_solicitacao = page.get_by_role(
                "link", name="Solicitação", exact=True
            )
            aguardar_elemento_unico(link_solicitacao, "link Solicitação")
            link_solicitacao.click(timeout=60_000)
        formulario = popup_info.value
        page.close()
        formulario.set_default_timeout(60_000)
        formulario.set_default_navigation_timeout(180_000)
        formulario.wait_for_load_state("domcontentloaded", timeout=180_000)
        campo_remessa = formulario.get_by_role(
            "textbox",
            name="Número da Remessa",
            exact=True,
        )
        aguardar_elemento_unico(
            campo_remessa,
            "Número da Remessa",
        )
        log(f"[Portal sessão {numero_sessao}] Formulário pronto.")
        return browser, context, formulario
    except Exception:
        if possui_contexto:
            fechar_recurso_playwright_seguro(context, log)
        if possui_browser:
            fechar_recurso_playwright_seguro(browser, log)
        raise

def verificar_disponibilidade_criacao_ticket(log: Callable[[str], None]) -> None:
    """Faz um único login inicial e confirma que o formulário pode ser usado."""
    browser = context = page = None
    log("Checando disponibilidade de criação de tickets em uma sessão única.")
    try:
        with sync_playwright() as playwright:
            try:
                browser, context, page = abrir_sessao_portal(
                    playwright,
                    0,
                    log,
                )
                verificar_limite_solicitacoes(page)
                titulo = page.get_by_role(
                    "heading",
                    name="Enviar uma solicitação",
                    exact=True,
                )
                campo_remessa = page.get_by_role(
                    "textbox",
                    name="Número da Remessa",
                    exact=True,
                )
                botao_enviar = page.get_by_role(
                    "button",
                    name="Enviar",
                    exact=True,
                )
                aguardar_elemento_unico(
                    titulo,
                    "título do formulário de solicitação",
                    timeout=20_000,
                )
                aguardar_elemento_unico(
                    campo_remessa,
                    "campo Número da Remessa no preflight",
                    timeout=20_000,
                )
                aguardar_elemento_unico(
                    botao_enviar,
                    "botão Enviar no preflight",
                    timeout=20_000,
                )
                verificar_limite_solicitacoes(page)
                log(
                    "Criação de tickets disponível: formulário carregado e "
                    "sem bloqueio do Portal. Iniciando o fluxo normal."
                )
            finally:
                fechar_recurso_playwright_seguro(context, log)
                fechar_recurso_playwright_seguro(browser, log)
    except Exception as erro:
        mensagem = (
            "Criação de tickets indisponível no preflight; a execução foi "
            f"encerrada antes das consultas e aberturas: "
            f"{type(erro).__name__}: {erro}"
        )
        log(mensagem)
        raise RuntimeError(mensagem) from erro

async def abrir_sessao_portal_async(
    playwright,
    browser,
    context,
    numero_sessao,
    log,
    pagina_login=None,
    timeout_formulario_ms: int = 60_000,
):
    """Abre e autentica uma guia do Portal no navegador compartilhado."""
    pagina_login = pagina_login or await context.new_page()
    pagina_login.set_default_timeout(60_000)
    pagina_login.set_default_navigation_timeout(180_000)
    log(f"[Portal guia {numero_sessao}] Abrindo o Portal do Franqueado...")
    await pagina_login.goto(
        URL_PORTAL_DO_FRANQUEADO,
        wait_until="domcontentloaded",
        timeout=180_000,
    )
    campo_email = pagina_login.get_by_role("textbox", name="E-mail", exact=True)
    try:
        await campo_email.wait_for(state="visible", timeout=8_000)
    except PlaywrightAsyncTimeoutError:
        log(f"[Portal guia {numero_sessao}] A sessão já está autenticada.")
    else:
        await campo_email.fill(PORTAL_DO_FRANQUEADO_USER, timeout=60_000)
        await pagina_login.get_by_role(
            "textbox", name="Senha", exact=True
        ).fill(PORTAL_DO_FRANQUEADO_PASSWORD, timeout=60_000)
        await pagina_login.get_by_role(
            "button", name="ENTRAR", exact=True
        ).click(timeout=60_000)
        log(f"[Portal guia {numero_sessao}] Login concluído.")

    await pagina_login.locator("#img-alerta").wait_for(
        state="visible", timeout=60_000
    )
    await pagina_login.locator("#img-alerta").click(timeout=60_000)
    await pagina_login.get_by_role("img").nth(3).click(timeout=60_000)
    await abrir_menu_atendimento_matriz_async(
        pagina_login, log, f"Portal guia {numero_sessao}"
    )
    log(f"[Portal guia {numero_sessao}] Abrindo Solicitação.")
    async with pagina_login.expect_popup(timeout=60_000) as popup_info:
        await pagina_login.get_by_role(
            "link", name="Solicitação", exact=True
        ).click(timeout=60_000)
    formulario = await popup_info.value
    await pagina_login.close()
    formulario.set_default_timeout(60_000)
    formulario.set_default_navigation_timeout(180_000)
    await formulario.wait_for_load_state("domcontentloaded", timeout=180_000)
    if "/auth/" in formulario.url or "/access/unauthenticated" in formulario.url:
        raise RuntimeError(
            "O Zendesk redirecionou para autenticação em vez de abrir o formulário."
        )
    await formulario.get_by_role(
        "textbox", name="Número da Remessa", exact=True
    ).wait_for(state="visible", timeout=timeout_formulario_ms)
    log(f"[Portal guia {numero_sessao}] Formulário pronto.")
    return formulario

async def verificar_limite_solicitacoes_async(page) -> None:
    if EVENTO_LIMITE_SOLICITACOES.is_set():
        raise LimiteSolicitacoesAnonimasError(TEXTO_LIMITE_SOLICITACOES_ANONIMAS)
    try:
        # Cada guia verifica a própria página. Percorrer todas as guias aqui
        # fazia cada worker disputar o DOM das outras sessões a cada campo e
        # durante a espera do aviso, atrasando ou congelando o preenchimento.
        texto = await page.locator("body").inner_text(timeout=1_000)
    except Exception:
        return
    if normalizar_texto_portal(TEXTO_LIMITE_SOLICITACOES_ANONIMAS) in normalizar_texto_portal(texto):
        EVENTO_LIMITE_SOLICITACOES.set()
        raise LimiteSolicitacoesAnonimasError(TEXTO_LIMITE_SOLICITACOES_ANONIMAS)

async def confirmar_campo_portal_async(page, descricao: str, log) -> None:
    await verificar_limite_solicitacoes_async(page)
    titulo = page.get_by_role("heading", name="Enviar uma solicitação", exact=True)
    await titulo.wait_for(state="visible", timeout=15_000)
    if await titulo.count() != 1:
        raise RuntimeError("O título do formulário não é único nesta guia.")
    # O título é o ponto de clique mapeado no formulário. Como não é um botão,
    # o Playwright pode ficar esperando estabilidade/interatividade mesmo ele
    # estando visível. O clique forçado preserva esse alvo específico e tira o
    # foco do campo sem trocar por um seletor genérico.
    await titulo.click(timeout=15_000, force=True)
    log(f"Clique fora do campo '{descricao}' para confirmar o valor.")

async def selecionar_opcao_portal_async(page, nome: str, valor: str) -> str:
    if nome == "Região":
        uf_normalizada = normalizar_texto_portal(valor)
        rotulo = OPCOES_REGIAO_POR_UF.get(uf_normalizada)
        if not rotulo:
            rotulo = next(
                (item for item in OPCOES_REGIAO_POR_UF.values()
                 if normalizar_texto_portal(item) == uf_normalizada
                 or normalizar_texto_portal(item.rsplit(" - ", 1)[0]) == uf_normalizada),
                None,
            )
        if not rotulo:
            raise ValueError(f"UF '{valor}' não tem opção de Região mapeada no portal.")
        gatilho = page.locator('[id="id:3--trigger"]')
        placeholder = gatilho.get_by_text("-Selecionar uma opção", exact=True)
        if await placeholder.count() == 1:
            try:
                await placeholder.click(timeout=5_000)
            except PlaywrightAsyncTimeoutError:
                await gatilho.click(timeout=30_000)
        else:
            await gatilho.click(timeout=30_000)
        opcao = page.get_by_text(rotulo, exact=True)
        await opcao.wait_for(state="visible", timeout=30_000)
        if await opcao.count() != 1:
            raise RuntimeError(f"Opção de Região ambígua: {rotulo}.")
        await opcao.click(timeout=30_000)
        return rotulo

    campo = page.get_by_role("combobox", name=nome, exact=True)
    await campo.wait_for(state="visible", timeout=60_000)
    campo_id = await campo.get_attribute("id")
    if campo_id and campo_id.endswith("--input"):
        await page.locator(f'[id="{campo_id.removesuffix("--input")}--trigger"]').click(
            timeout=30_000
        )
    campo = page.get_by_role("combobox", name=nome, exact=True)
    await campo.fill(valor, timeout=30_000)
    opcoes = page.get_by_role("option")
    await opcoes.first.wait_for(state="visible", timeout=30_000)
    textos = [texto.strip() for texto in await opcoes.all_text_contents() if texto.strip()]
    valor_normalizado = normalizar_texto_portal(valor)
    sem_numero = re.sub(r"\s+\d+$", "", valor_normalizado)
    encontradas = [texto for texto in textos
                   if normalizar_texto_portal(texto) in {valor_normalizado, sem_numero}]
    if len(encontradas) != 1:
        raise RuntimeError(
            f"Esperava uma única opção para {nome}='{valor}', encontrei "
            f"{len(encontradas)}: {'; '.join(textos)}"
        )
    escolhida = page.get_by_role("option", name=encontradas[0], exact=True)
    await escolhida.click(timeout=30_000)
    return encontradas[0]

async def verificar_solicitacao_aberta_async(page, cte: str, timeout_ms: int) -> dict | None:
    mensagem = page.locator("#assuntoMessage")
    mensagem_remessa = page.locator("#numeroDaRemessaMessage")
    fim = time.monotonic() + timeout_ms / 1000
    while True:
        await verificar_limite_solicitacoes_async(page)
        try:
            if await mensagem_remessa.count() == 1 and await mensagem_remessa.is_visible():
                texto = (await mensagem_remessa.inner_text(timeout=1_000)).strip()
                normalizado = normalizar_texto_portal(texto)
                if "REMESSA" in normalizado and "EM ROTA" in normalizado:
                    return {"Ticket ID": "", "Resultado do ticket": "Não criado: remessa em rota",
                            "Resultado do preenchimento": "Remessa em rota; solicitação ignorada",
                            "Observação Fraction": "Não executada: remessa em rota"}
                if "REMESSA ENTREGUE EM" in normalizado:
                    return {"Ticket ID": "", "Resultado do ticket": "Não criado: remessa entregue",
                            "Resultado do preenchimento": "Remessa entregue; solicitação ignorada",
                            "Observação Fraction": "Não executada: remessa entregue"}
            if await mensagem.count() == 1 and await mensagem.is_visible():
                texto = (await mensagem.inner_text(timeout=1_000)).strip()
                normalizado = normalizar_texto_portal(texto)
                if "JA EXISTE UMA SOLICITACAO EM ABERTO" in normalizado and normalizar_texto_portal(cte) in normalizado:
                    match = re.search(r"\(#\s*(\d+)\)", texto)
                    return {"Ticket ID": match.group(1) if match else "",
                            "Resultado do ticket": "Já existe solicitação aberta; não criada",
                            "Resultado do preenchimento": "Solicitação existente identificada; envio ignorado",
                            "Observação Fraction": "Não executada: solicitação já existente"}
        except PlaywrightAsyncTimeoutError:
            pass
        if time.monotonic() >= fim:
            return None
        await asyncio.sleep(0.25)

async def abrir_proxima_solicitacao_async(page, formulario_reutilizavel: bool, log) -> None:
    campo = page.get_by_role("textbox", name="Número da Remessa", exact=True)
    if formulario_reutilizavel:
        try:
            await campo.wait_for(state="visible", timeout=5_000)
            await campo.fill("", timeout=10_000)
            await page.locator("#assuntoMessage").wait_for(state="hidden", timeout=3_000)
            return
        except Exception:
            pass
    links = page.get_by_role("link", name="Enviar uma solicitação", exact=True)
    prazo = time.monotonic() + 60
    while True:
        quantidade_links = await links.count()
        visivel = False
        for indice in range(quantidade_links):
            if await links.nth(indice).is_visible():
                visivel = True
                break
        if visivel:
            break
        if time.monotonic() >= prazo:
            raise RuntimeError(
                "O link mapeado 'Enviar uma solicitação' não ficou visível."
            )
        await asyncio.sleep(0.25)
    erro_clique = None
    for indice in range(quantidade_links):
        link = links.nth(indice)
        if not await link.is_visible():
            continue
        try:
            await link.click(timeout=30_000)
            await campo.wait_for(state="visible", timeout=60_000)
            erro_clique = None
            break
        except Exception as erro:
            erro_clique = erro
            # O link do cabeçalho pode iniciar a navegação antes do Playwright
            # confirmar o clique. Se o formulário já abriu, não repita a ação.
            try:
                await campo.wait_for(state="visible", timeout=3_000)
                erro_clique = None
                break
            except Exception:
                log(
                    "Falha ao abrir o próximo formulário pelo link mapeado "
                    f"(ocorrência {indice + 1}/{quantidade_links}): {erro}"
                )
    if erro_clique is not None:
        raise RuntimeError(
            "O link mapeado 'Enviar uma solicitação' não abriu o próximo formulário."
        ) from erro_clique
    if (await campo.input_value()).strip():
        await campo.fill("", timeout=60_000)


def abrir_sessao_painel_chamados(playwright, numero_sessao: int, log):
    """Abre o Painel Chamados no Portal, repetindo se o Zendesk pedir login."""
    url_painel_portal = (
        "https://www.jadlog.com.br/portal/zenDesk/index/chamadosMatriz"
    )
    url_painel_zendesk = (
        "https://jadloglogsticahelp.zendesk.com/hc/pt-br/requests"
    )
    browser = playwright.chromium.launch(
        headless=False,
        slow_mo=SLOW_MO_MS,
        args=["--start-maximized"],
    )
    context = None
    try:
        context = browser.new_context(no_viewport=True)
        for tentativa in range(1, 4):
            portal = context.new_page()
            portal.set_default_timeout(60_000)
            portal.set_default_navigation_timeout(180_000)
            log(
                f"[Painel sessão {numero_sessao}] Abrindo o portal "
                f"(tentativa {tentativa}/3)."
            )
            portal.goto(
                URL_PORTAL_DO_FRANQUEADO,
                wait_until="domcontentloaded",
                timeout=180_000,
            )

            campo_email = portal.get_by_role("textbox", name="E-mail", exact=True)
            try:
                campo_email.wait_for(state="visible", timeout=8_000)
            except PlaywrightTimeoutError:
                log(
                    f"[Painel sessão {numero_sessao}] Sessão do Portal "
                    "já autenticada ou carregando."
                )
            else:
                aguardar_elemento_unico(campo_email, "campo E-mail")
                campo_email.fill(PORTAL_DO_FRANQUEADO_USER, timeout=60_000)
                campo_senha = portal.get_by_role(
                    "textbox", name="Senha", exact=True
                )
                aguardar_elemento_unico(campo_senha, "campo Senha")
                campo_senha.fill(PORTAL_DO_FRANQUEADO_PASSWORD, timeout=60_000)
                portal.get_by_role(
                    "button", name="ENTRAR", exact=True
                ).click(timeout=60_000)
                log(f"[Painel sessão {numero_sessao}] Login no portal concluído.")

            portal.locator("#img-alerta").wait_for(
                state="visible", timeout=60_000
            )
            portal.locator("#img-alerta").click(timeout=60_000)
            portal.get_by_role("img").nth(3).click(timeout=60_000)
            abrir_menu_atendimento_opcao(
                portal,
                "Saff",
                log,
                f"Painel sessão {numero_sessao}",
            )
            link_painel = portal.get_by_role(
                "link", name="Painel Chamados", exact=True
            )
            try:
                link_painel.wait_for(state="visible", timeout=20_000)
                link_painel.click(timeout=60_000)
            except PlaywrightTimeoutError:
                log(
                    f"[Painel sessão {numero_sessao}] Link Painel Chamados "
                    "não apareceu; abrindo a rota direta do Portal."
                )
                portal.goto(
                    url_painel_portal,
                    wait_until="domcontentloaded",
                    timeout=180_000,
                )
            prazo_painel = time.monotonic() + 45
            painel = None
            while time.monotonic() < prazo_painel:
                # O link pode abrir outra guia, redirecionar a atual ou cair
                # temporariamente na autenticação do Zendesk. Procura a página
                # pelo conteúdo real em todas as guias, sem presumir qual abriu.
                for candidata in reversed(context.pages):
                    try:
                        campo_busca = localizar_campo_pesquisa_solicitacoes(candidata)
                        titulo_solicitacoes = candidata.get_by_role(
                            "heading", name="Solicitações", exact=True
                        )
                        if (
                            campo_busca is not None
                            and titulo_solicitacoes.count()
                            and titulo_solicitacoes.is_visible()
                        ):
                            painel = candidata
                            break
                    except Exception:
                        continue
                if painel is not None:
                    break
                portal.wait_for_timeout(500)

            if painel is None:
                log(
                    f"[Painel sessão {numero_sessao}] Rota do Portal não abriu "
                    "Minhas solicitações; tentando a página direta do Zendesk."
                )
                zendesk = context.new_page()
                zendesk.set_default_timeout(60_000)
                zendesk.set_default_navigation_timeout(180_000)
                zendesk.goto(
                    url_painel_zendesk,
                    wait_until="domcontentloaded",
                    timeout=180_000,
                )
                prazo_zendesk = time.monotonic() + 45
                while time.monotonic() < prazo_zendesk:
                    try:
                        campo_busca = localizar_campo_pesquisa_solicitacoes(zendesk)
                        titulo_solicitacoes = zendesk.get_by_role(
                            "heading", name="Solicitações", exact=True
                        )
                        if (
                            campo_busca is not None
                            and titulo_solicitacoes.count()
                            and titulo_solicitacoes.is_visible()
                        ):
                            painel = zendesk
                            break
                    except Exception:
                        pass
                    zendesk.wait_for_timeout(500)

            if painel is None:
                log(
                    f"[Painel sessão {numero_sessao}] O formulário Solicitações "
                    "não apareceu em nenhuma guia (possível redirecionamento para "
                    "login do Zendesk); tentando novamente."
                )
                for pagina_aberta in list(context.pages):
                    fechar_recurso_playwright_seguro(pagina_aberta, log)
                continue

            painel.set_default_timeout(60_000)
            painel.set_default_navigation_timeout(180_000)
            log(f"[Painel sessão {numero_sessao}] Formulário Solicitações carregado.")
            return browser, context, painel

        raise RuntimeError(
            "Não consegui abrir o formulário Solicitações após 3 tentativas; "
            "o Zendesk pode ter solicitado autenticação."
        )
    except Exception:
        fechar_recurso_playwright_seguro(context, log)
        fechar_recurso_playwright_seguro(browser, log)
        raise
