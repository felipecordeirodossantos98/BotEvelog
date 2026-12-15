"""Preenche solicitações do Portal do Franqueado a partir de uma planilha."""

import argparse
import re
import time
import unicodedata
from datetime import date, datetime
from pathlib import Path

import pandas as pd
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from servicos.fraction import (
    executar_com_retentativas_fraction,
    login_fraction,
    preencher_observacao_fraction,
    recuperar_sessao_fraction,
)
from utils.config import (
    PORTAL_DO_FRANQUEADO_PASSWORD,
    PORTAL_DO_FRANQUEADO_USER,
    FRACTION_PASSWORD,
    FRACTION_USER,
    PASTA_RESULTADOS,
    URL_FRACTION,
    URL_PORTAL_DO_FRANQUEADO,
)


COLUNAS_OBRIGATORIAS = (
    "Código CTE", "UF", "Destino", "Volume", "Status", "Dt Evento"
)
LIMITES_DIAS_POR_UF = {
    **dict.fromkeys(("DF", "ES", "GO", "MG", "MS", "PR", "RJ", "RS", "SC", "SP"), 2),
    **dict.fromkeys(("MT", "PA"), 3),
    **dict.fromkeys(("BA", "CE", "PE", "SE", "TO"), 4),
    **dict.fromkeys(("AL", "MA", "PB", "RN"), 5),
    "RO": 6,
    **dict.fromkeys(("AC", "AM", "AP", "PI"), 9),
    "RR": 13,
}
STATUS_ELEGIVEIS = {"TRANSFERENCIA", "TRANSFERIDO PARA UNIDADE"}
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
TEXTO_SOLICITACAO = """Boa tarde !

Por favor abrir busca do pedido,

Descrição embalagem FLYRES BRANCO COM NOME DECATHLON EM AZUL ESCURO
CLIENTE DECATHLON E-COMMERCE

Observação: Se não obtivermos retorno dentro do prazo informado de 5 dias, estaremos seguindo com extravio devido falta de cumprimento do prazo estabelecido .

Att, Dalila Santos"""
PRAZO_VERIFICACAO_TICKET_ABERTO_MS = 15_000


def _normalizar(valor: object) -> str:
    texto = unicodedata.normalize("NFKD", str(valor).strip())
    texto = "".join(
        caractere for caractere in texto if not unicodedata.combining(caractere)
    )
    return " ".join(texto.upper().split())


def _ler_planilha(caminho: Path) -> pd.DataFrame:
    if not caminho.is_file():
        raise FileNotFoundError(f"Planilha não encontrada: {caminho}")
    tabela = pd.read_excel(caminho, dtype=str, engine="openpyxl").fillna("")
    colunas_normalizadas = {_normalizar(coluna): coluna for coluna in tabela.columns}
    if "CODIGO" not in colunas_normalizadas:
        # Performance_Cliente.xlsx tem uma linha de título acima dos cabeçalhos.
        tabela = pd.read_excel(
            caminho,
            header=1,
            dtype=str,
            engine="openpyxl",
        ).fillna("")
        colunas_normalizadas = {
            _normalizar(coluna): coluna for coluna in tabela.columns
        }

    aliases = {
        "Código CTE": ("CODIGO CTE", "CODIGO", "CTE"),
        "UF": ("UF",),
        "Destino": ("DESTINO",),
        "Volume": ("VOLUME",),
        "Status": ("STATUS",),
        "Dt Evento": ("DT EVENTO",),
    }
    colunas_encontradas = {
        nome_padrao: next(
            (
                colunas_normalizadas[alias]
                for alias in nomes_alias
                if alias in colunas_normalizadas
            ),
            None,
        )
        for nome_padrao, nomes_alias in aliases.items()
    }
    faltantes = [
        nome_padrao
        for nome_padrao, coluna_real in colunas_encontradas.items()
        if coluna_real is None and nome_padrao in COLUNAS_OBRIGATORIAS
    ]
    if faltantes:
        raise ValueError(
            "A planilha precisa conter as colunas: "
            + ", ".join(COLUNAS_OBRIGATORIAS)
            + f". Colunas ausentes: {', '.join(faltantes)}."
        )
    return tabela.rename(
        columns={
            coluna_real: nome_padrao
            for nome_padrao, coluna_real in colunas_encontradas.items()
        }
    )


def _preparar_fila_elegivel(
    tabela: pd.DataFrame,
    *,
    hoje: date | None = None,
) -> pd.DataFrame:
    hoje = hoje or date.today()
    fila = tabela.copy()
    fila["Status normalizado"] = fila["Status"].map(_normalizar)
    fila["Limite UF (dias)"] = fila["UF"].map(
        lambda uf: LIMITES_DIAS_POR_UF.get(_normalizar(uf), pd.NA)
    )

    def analisar_data(valor: object):
        if pd.isna(valor) or not str(valor).strip():
            return pd.NaT
        try:
            return pd.to_datetime(valor, dayfirst=True, errors="coerce")
        except (TypeError, ValueError):
            return pd.NaT

    fila["Dt Evento normalizada"] = fila["Dt Evento"].map(analisar_data)
    # O dia do evento conta como dia zero; o limite vence após terminar
    # o último dia completo do prazo.
    fila["Dias sem movimentação"] = fila["Dt Evento normalizada"].map(
        lambda evento: (hoje - evento.date()).days if pd.notna(evento) else pd.NA
    )
    fila["Elegível"] = fila.apply(
        lambda linha: (
            linha["Status normalizado"] in STATUS_ELEGIVEIS
            and pd.notna(linha["Limite UF (dias)"])
            and pd.notna(linha["Dias sem movimentação"])
            and linha["Dias sem movimentação"] > linha["Limite UF (dias)"]
        ),
        axis=1,
    )
    fila["Resultado"] = fila.apply(
        lambda linha: (
            "Elegível para solicitação"
            if linha["Elegível"]
            else "Não elegível: status"
            if linha["Status normalizado"] not in STATUS_ELEGIVEIS
            else "Não elegível: UF sem limite cadastrado"
            if pd.isna(linha["Limite UF (dias)"])
            else "Não elegível: Dt Evento inválida"
            if pd.isna(linha["Dias sem movimentação"])
            else "Não elegível: dentro do prazo"
        ),
        axis=1,
    )
    fila["Resultado do preenchimento"] = fila["Elegível"].map(
        {
            True: "Aguardando envio",
            False: "Não enviado: pedido inelegível",
        }
    )
    fila["Ticket ID"] = ""
    fila["Resultado do ticket"] = fila["Elegível"].map(
        {True: "Aguardando criação", False: "Não elegível"}
    )
    fila["Observação Fraction"] = fila["Elegível"].map(
        {True: "Aguardando ticket", False: "Não aplicável"}
    )
    ordem_status = {"TRANSFERENCIA": 0, "TRANSFERIDO PARA UNIDADE": 1}
    fila["_ordem_status"] = fila["Status normalizado"].map(ordem_status).fillna(9)
    fila = fila.sort_values(
        ["Elegível", "_ordem_status", "Dias sem movimentação"],
        ascending=[False, True, False],
        na_position="last",
        kind="stable",
    )
    return fila.drop(columns="_ordem_status")


def _salvar_relatorio_resultados(
    tabela: pd.DataFrame,
    caminho: Path | None = None,
) -> Path:
    if caminho is None:
        pasta = PASTA_RESULTADOS / "portal_franqueado"
        pasta.mkdir(parents=True, exist_ok=True)
        caminho = pasta / f"fila_solicitacoes_{datetime.now():%Y%m%d_%H%M%S}.xlsx"
    colunas = [
        coluna
        for coluna in (
            "Código CTE",
            "ShipmentId",
            "Status",
            "UF",
            "Cidade",
            "Destino",
            "Volume",
            "Dt Evento",
            "Dias sem movimentação",
            "Limite UF (dias)",
            "Elegível",
            "Resultado",
            "Resultado do preenchimento",
            "Resultado do ticket",
            "Ticket ID",
            "Observação Fraction",
            "UF selecionada no portal",
            "Destino selecionado no portal",
            "UF conferida",
            "Destino conferido",
        )
        if coluna in tabela
    ]
    resultado = tabela[colunas]
    with pd.ExcelWriter(caminho, engine="openpyxl") as escritor:
        resultado.to_excel(escritor, sheet_name="Fila analisada", index=False)
        resultado.loc[tabela["Elegível"]].to_excel(
            escritor,
            sheet_name="Fila elegível",
            index=False,
        )
    return caminho


def _aguardar_elemento_unico(locator, descricao: str, timeout: int = 60_000):
    """Espera o elemento e falha claramente se o seletor for ambíguo."""
    locator.wait_for(state="visible", timeout=timeout)
    quantidade = locator.count()
    if quantidade != 1:
        raise RuntimeError(
            f"Esperava um único elemento para {descricao}, mas encontrei "
            f"{quantidade}."
        )
    return locator


def _selecionar_opcao_unica(page, nome: str, valor: str) -> str:
    if nome == "Região":
        uf_normalizada = _normalizar(valor)
        opcao_regiao = OPCOES_REGIAO_POR_UF.get(uf_normalizada)
        if not opcao_regiao:
            opcao_regiao = next(
                (
                    rotulo
                    for rotulo in OPCOES_REGIAO_POR_UF.values()
                    if _normalizar(rotulo) == uf_normalizada
                    or _normalizar(rotulo.rsplit(" - ", 1)[0]) == uf_normalizada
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
            placeholder_regiao.click(timeout=30_000)
        else:
            gatilho_regiao.click(timeout=30_000)
        opcao = page.get_by_text(opcao_regiao, exact=True)
        try:
            _aguardar_elemento_unico(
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
        _aguardar_elemento_unico(campo, f"campo '{nome}'")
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

    valor_busca = _normalizar(valor)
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
        if _normalizar(texto) in {valor_busca, valor_sem_numero_final}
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
    _aguardar_elemento_unico(
        opcao_final,
        f"opção de {nome} '{texto_selecionado}'",
    )
    opcao_final.click(timeout=30_000)
    return texto_selecionado


def _verificar_solicitacao_aberta(
    page,
    cte: str,
    timeout_ms: int = PRAZO_VERIFICACAO_TICKET_ABERTO_MS,
) -> dict[str, str] | None:
    mensagem = page.locator("#assuntoMessage")
    prazo_final = time.monotonic() + timeout_ms / 1000

    while True:
        try:
            if mensagem.count() == 1 and mensagem.is_visible():
                texto = mensagem.inner_text(timeout=1_000).strip()
                texto_normalizado = _normalizar(texto)
                if (
                    "JA EXISTE UMA SOLICITACAO EM ABERTO" in texto_normalizado
                    and _normalizar(cte) in texto_normalizado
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


def _capturar_id_ticket(page) -> str:
    rotulo_id = page.get_by_text("ID", exact=True)
    _aguardar_elemento_unico(rotulo_id, "identificador ID após o envio")

    for profundidade in range(1, 7):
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

    # Fallback alinhado ao elemento mapeado na interface: o número fica
    # apresentado junto do caractere # após a criação.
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


def _preencher_solicitacao(
    page,
    linha: pd.Series,
    numero: int,
) -> dict[str, object]:
    cte = str(linha["Código CTE"]).strip()
    uf = str(linha["UF"]).strip()
    destino = str(linha["Destino"]).strip()
    volume = str(linha["Volume"]).strip()
    if not all((cte, uf, destino, volume)):
        raise ValueError(
            f"Linha {numero}: Código CTE, UF, Destino e Volume precisam estar preenchidos."
        )

    print(f"Preenchendo solicitação {numero}: CTE {cte}...")
    campo_remessa = page.get_by_role(
        "textbox",
        name="Número da Remessa",
        exact=True,
    )
    _aguardar_elemento_unico(campo_remessa, "Número da Remessa")
    campo_remessa.fill(cte, timeout=60_000)

    seletor_busca = page.locator('[id="id:1--trigger"]')
    if "BUSCA" not in _normalizar(seletor_busca.inner_text()):
        placeholder_busca = seletor_busca.get_by_text(
            "-Selecionar uma opção",
            exact=True,
        )
        if placeholder_busca.count() == 1:
            placeholder_busca.click(timeout=30_000)
        else:
            seletor_busca.click(timeout=30_000)
        opcao_busca = page.get_by_role("option", name="Busca", exact=True)
        _aguardar_elemento_unico(opcao_busca, "opção 'Busca'")
        opcao_busca.click(timeout=60_000)

    existente = _verificar_solicitacao_aberta(page, cte)
    if existente:
        print(
            f"CTE {cte}: já existe solicitação aberta "
            f"{existente['Ticket ID'] or '(ID não capturado)'}; seguindo para o próximo."
        )
        return existente

    opcao_uf = _selecionar_opcao_unica(page, "Região", uf)
    opcao_franquia = _selecionar_opcao_unica(page, "Franquia", destino)

    campo_descricao = page.get_by_role(
        "textbox", name="Insira a descrição do produto", exact=True
    )
    _aguardar_elemento_unico(campo_descricao, "descrição do produto")
    campo_descricao.fill("ITENS ESPORTIVOS", timeout=60_000)
    campo_medidas = page.get_by_role(
        "textbox", name="Insira as medidas do produto", exact=True
    )
    _aguardar_elemento_unico(campo_medidas, "medidas do produto")
    campo_medidas.fill("Diversos tamanhos", timeout=60_000)
    campo_volume = page.get_by_role(
        "textbox", name="Insira quantidade de volumes", exact=False
    )
    print(f"Aguardando o campo de volumes do CTE {cte}.")
    _aguardar_elemento_unico(
        campo_volume,
        "quantidade de volumes",
        timeout=20_000,
    )
    print(f"Preenchendo volume {volume} para o CTE {cte}.")
    campo_volume.fill(volume, timeout=60_000)
    campo_observacao = page.get_by_role(
        "textbox",
        name="Editor editing area: main.",
        exact=True,
    )
    _aguardar_elemento_unico(campo_observacao, "editor da solicitação")
    campo_observacao.fill(TEXTO_SOLICITACAO, timeout=60_000)

    # A resposta de duplicidade pode chegar enquanto os demais campos são
    # preenchidos; confere novamente imediatamente antes do envio.
    existente = _verificar_solicitacao_aberta(page, cte, timeout_ms=3_000)
    if existente:
        print(
            f"CTE {cte}: já existe solicitação aberta; envio ignorado."
        )
        return existente

    uf_confere = _normalizar(opcao_uf).endswith(f" - {_normalizar(uf)}")
    destino_normalizado = _normalizar(destino)
    destino_portal_normalizado = _normalizar(opcao_franquia)
    destino_confere = destino_portal_normalizado in {
        destino_normalizado,
        re.sub(r"\s+\d+$", "", destino_normalizado),
    }
    resultado = {
        "UF selecionada no portal": opcao_uf,
        "Destino selecionado no portal": opcao_franquia,
        "UF conferida": uf_confere,
        "Destino conferido": destino_confere,
    }
    if not uf_confere or not destino_confere:
        resultado["Resultado do ticket"] = "Não enviado: dados selecionados divergentes"
        resultado["Resultado do preenchimento"] = (
            "Preenchido com divergência; envio bloqueado por segurança"
        )
        return resultado

    botao_enviar = page.get_by_role("button", name="Enviar", exact=True)
    _aguardar_elemento_unico(botao_enviar, "botão Enviar")
    botao_enviar.click(timeout=60_000)
    print(f"Solicitação {numero} enviada para o CTE {cte}.")

    try:
        ticket_id = _capturar_id_ticket(page)
    except Exception as erro:
        resultado["Ticket ID"] = ""
        resultado["Resultado do ticket"] = "Enviado; ID não capturado"
        resultado["Resultado do preenchimento"] = (
            f"Ticket enviado, mas não foi possível capturar o ID: {erro}"
        )
        resultado["Observação Fraction"] = "Não executada: ID indisponível"
        return resultado

    resultado["Ticket ID"] = ticket_id
    resultado["Resultado do ticket"] = "Criado"
    resultado["Resultado do preenchimento"] = "Ticket criado e ID capturado"
    resultado["Observação Fraction"] = "Pendente"
    return resultado


def _abrir_proxima_solicitacao(page) -> None:
    link_nova_solicitacao = page.get_by_role(
        "link",
        name="Enviar uma solicitação",
        exact=True,
    )
    _aguardar_elemento_unico(
        link_nova_solicitacao,
        "link Enviar uma solicitação",
        timeout=60_000,
    )
    link_nova_solicitacao.click(timeout=60_000)
    campo_remessa = page.get_by_role(
        "textbox",
        name="Número da Remessa",
        exact=True,
    )
    _aguardar_elemento_unico(
        campo_remessa,
        "Número da Remessa no próximo formulário",
        timeout=60_000,
    )
    if campo_remessa.input_value().strip():
        campo_remessa.fill("", timeout=60_000)


def _registrar_observacoes_fraction(
    playwright,
    tabela: pd.DataFrame,
    fila_tickets: list[tuple[object, str, str]],
    caminho_relatorio: Path,
) -> None:
    if not fila_tickets:
        print("Nenhum ticket novo com ID capturado precisa de observação no Fraction.")
        return

    browser = None
    try:
        browser = playwright.chromium.launch(headless=False)
        page = browser.new_page()
        page.set_default_timeout(60_000)
        page.set_default_navigation_timeout(180_000)
        log = print

        print("Abrindo o Fraction para registrar as observações dos tickets...")
        login_fraction(page, FRACTION_USER, FRACTION_PASSWORD, log)

        def recuperar_fraction() -> None:
            recuperar_sessao_fraction(
                page,
                log,
                login_callback=lambda: login_fraction(
                    page,
                    FRACTION_USER,
                    FRACTION_PASSWORD,
                    log,
                ),
            )

        total = len(fila_tickets)
        for posicao, (indice, cte, ticket_id) in enumerate(fila_tickets, start=1):
            texto_observacao = f"Busca #{ticket_id}"
            print(
                f"[Fraction {posicao}/{total}] CTE {cte}: "
                f"registrando '{texto_observacao}'."
            )
            try:
                executar_com_retentativas_fraction(
                    lambda: preencher_observacao_fraction(
                        page,
                        cte,
                        log,
                        texto_observacao=texto_observacao,
                    ),
                    recuperar_fraction,
                    log,
                    descricao=f"CTE {cte} / ticket #{ticket_id}",
                    tentativas=5,
                )
                tabela.loc[indice, "Observação Fraction"] = "Registrada"
            except Exception as erro:
                tabela.loc[indice, "Observação Fraction"] = (
                    f"Falha: {type(erro).__name__}: {erro}"
                )
                print(
                    f"Falha ao registrar observação para CTE {cte}, "
                    f"ticket #{ticket_id}: {erro}"
                )
            _salvar_relatorio_resultados(tabela, caminho_relatorio)
    except Exception as erro:
        mensagem = f"Fraction indisponível: {type(erro).__name__}: {erro}"
        print(mensagem)
        for indice, _cte, _ticket_id in fila_tickets:
            if tabela.loc[indice, "Observação Fraction"] == "Pendente":
                tabela.loc[indice, "Observação Fraction"] = mensagem
        _salvar_relatorio_resultados(tabela, caminho_relatorio)
    finally:
        if browser is not None:
            browser.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Preenche o Portal do Franqueado com dados de uma planilha XLSX."
    )
    parser.add_argument(
        "planilha",
        type=Path,
        help="XLSX com as colunas Código CTE, UF, Destino e Volume.",
    )
    argumentos = parser.parse_args()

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
    tabela = _ler_planilha(argumentos.planilha)
    if tabela.empty:
        raise ValueError("A planilha não contém linhas para preencher.")
    fila_analisada = _preparar_fila_elegivel(tabela)
    fila_elegivel = fila_analisada.loc[fila_analisada["Elegível"]].copy()
    if fila_elegivel.empty:
        caminho_relatorio = _salvar_relatorio_resultados(fila_analisada)
        print("A base não contém pedidos elegíveis para solicitação.")
        print(f"Relatório salvo em: {caminho_relatorio}")
        return
    configuracao_fraction_faltante = [
        nome
        for nome, valor in (
            ("URL_FRACTION", URL_FRACTION),
            ("FRACTION_USER", FRACTION_USER),
            ("FRACTION_PASSWORD", FRACTION_PASSWORD),
        )
        if not valor
    ]
    if configuracao_fraction_faltante:
        raise RuntimeError(
            "Configure no arquivo bot/.env antes de criar os tickets: "
            + ", ".join(configuracao_fraction_faltante)
            + "."
        )
    caminho_relatorio = _salvar_relatorio_resultados(fila_analisada)

    print(
        f"{len(fila_elegivel)} pedido(s) elegível(is) de "
        f"{len(fila_analisada)} registro(s) analisado(s)."
    )

    fila_fraction: list[tuple[object, str, str]] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=False)
        page = browser.new_page()
        page.set_default_timeout(60_000)
        page.set_default_navigation_timeout(180_000)

        print("Abrindo Portal do Franqueado...")
        page.goto(
            URL_PORTAL_DO_FRANQUEADO,
            wait_until="domcontentloaded",
            timeout=180_000,
        )

        print("Preenchendo usuário...")
        campo_email = page.get_by_role("textbox", name="E-mail", exact=True)
        _aguardar_elemento_unico(campo_email, "campo E-mail")
        campo_email.fill(PORTAL_DO_FRANQUEADO_USER, timeout=60_000)

        print("Preenchendo senha...")
        campo_senha = page.get_by_role("textbox", name="Senha", exact=True)
        _aguardar_elemento_unico(campo_senha, "campo Senha")
        campo_senha.fill(PORTAL_DO_FRANQUEADO_PASSWORD, timeout=60_000)

        print("Enviando login...")
        botao_entrar = page.get_by_role("button", name="ENTRAR", exact=True)
        _aguardar_elemento_unico(botao_entrar, "botão ENTRAR")
        botao_entrar.click(timeout=60_000)
        print("Fechando o alerta...")
        page.locator("#img-alerta").click(timeout=60_000)
        print("Abrindo o menu...")
        page.get_by_role("img").nth(3).click(timeout=60_000)
        print("Passando o mouse sobre Atendimento...")
        page.get_by_role("link", name="Atendimento", exact=True).hover(
            timeout=60_000
        )
        print("Passando o mouse sobre Matriz...")
        page.get_by_role("link", name="Matriz", exact=True).hover(
            timeout=60_000
        )
        print("Clicando em Solicitação...")
        with page.expect_popup(timeout=60_000) as popup_info:
            botao_solicitacao = page.get_by_role(
                "link", name="Solicitação", exact=True
            )
            _aguardar_elemento_unico(botao_solicitacao, "link Solicitação")
            botao_solicitacao.click(timeout=60_000)
        page = popup_info.value
        page.set_default_timeout(60_000)
        page.set_default_navigation_timeout(180_000)
        page.wait_for_load_state("domcontentloaded", timeout=180_000)
        _aguardar_elemento_unico(
            page.get_by_role("textbox", name="Número da Remessa", exact=True),
            "Número da Remessa",
        )
        print("Solicitação aberta. Iniciando preenchimento da planilha.")

        linhas_elegiveis = list(fila_elegivel.iterrows())
        for posicao, (indice, linha) in enumerate(linhas_elegiveis, start=1):
            try:
                resultado_preenchimento = _preencher_solicitacao(
                    page,
                    linha,
                    indice + 2,
                )
                for coluna, valor in resultado_preenchimento.items():
                    fila_analisada.loc[indice, coluna] = valor
                if (
                    resultado_preenchimento.get("Resultado do ticket") == "Criado"
                    and resultado_preenchimento.get("Ticket ID")
                ):
                    fila_fraction.append(
                        (
                            indice,
                            str(linha["Código CTE"]).strip(),
                            str(resultado_preenchimento["Ticket ID"]),
                        )
                    )
            except Exception as erro:
                fila_analisada.loc[indice, "Resultado do preenchimento"] = (
                    f"Falha no preenchimento: {type(erro).__name__}: {erro}"
                )
                fila_analisada.loc[indice, "Resultado do ticket"] = (
                    "Falha antes da confirmação do envio"
                )
                print(f"Falha no pedido {linha['Código CTE']}: {erro}")
            _salvar_relatorio_resultados(fila_analisada, caminho_relatorio)
            if posicao < len(linhas_elegiveis):
                try:
                    _abrir_proxima_solicitacao(page)
                except Exception as erro:
                    print(
                        "Não consegui abrir o próximo formulário; "
                        f"interrompendo a fila: {erro}"
                    )
                    for indice_pendente, _linha_pendente in linhas_elegiveis[posicao:]:
                        fila_analisada.loc[
                            indice_pendente, "Resultado do ticket"
                        ] = "Não processado: formulário seguinte indisponível"
                        fila_analisada.loc[
                            indice_pendente, "Resultado do preenchimento"
                        ] = "Não processado"
                    _salvar_relatorio_resultados(fila_analisada, caminho_relatorio)
                    break

        browser.close()
        _registrar_observacoes_fraction(
            playwright,
            fila_analisada,
            fila_fraction,
            caminho_relatorio,
        )

    _salvar_relatorio_resultados(fila_analisada, caminho_relatorio)
    print(f"Relatório dos pedidos analisados salvo em: {caminho_relatorio}")


if __name__ == "__main__":
    main()
