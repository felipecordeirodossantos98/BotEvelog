from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv


PASTA_BOT = Path(__file__).resolve().parents[1]
PASTA_RAIZ = PASTA_BOT.parent
ARQUIVO_ENV = PASTA_BOT / ".env"

load_dotenv(
    ARQUIVO_ENV,
    override=False,
)


def _env(nome: str, padrao: str = "") -> str:
    return os.getenv(nome, padrao).strip()


def _env_bool(nome: str, padrao: bool = True) -> bool:
    valor = os.getenv(nome)

    if valor is None:
        return padrao

    return valor.strip().lower() in {
        "1",
        "true",
        "t",
        "yes",
        "y",
        "sim",
        "s",
        "on",
    }


def _env_int(nome: str, padrao: int) -> int:
    try:
        return int(_env(nome, str(padrao)))
    except ValueError:
        return padrao


def _caminho_configuravel(
    nome_variavel: str,
    padrao: Path,
) -> Path:
    valor = _env(nome_variavel)

    if not valor:
        return padrao

    caminho = Path(valor).expanduser()

    if caminho.is_absolute():
        return caminho

    return PASTA_RAIZ / caminho


# -----------------------------------------------------------------------------
# Variáveis de ambiente
# -----------------------------------------------------------------------------

URL_FRACTION = _env("URL_FRACTION")
URL_PORTAL_DO_FRANQUEADO = _env("URL_PORTAL_DO_FRANQUEADO")
URL_JADLOG_PULSE = _env(
    "URL_JADLOG_PULSE",
    "https://jadlogpulse.com.br/dashboard",
)
JADLOG_PULSE_USER = _env("JADLOG_PULSE_USER")
JADLOG_PULSE_PASSWORD = _env("JADLOG_PULSE_PASSWORD")
PORTAL_DO_FRANQUEADO_USER = _env("PORTAL_DO_FRANQUEADO_USER")
PORTAL_DO_FRANQUEADO_PASSWORD = _env("PORTAL_DO_FRANQUEADO_PASSWORD")
URL_DRIVE = _env("URL_DRIVE")
FRACTION_USER = _env("FRACTION_USER")
FRACTION_PASSWORD = _env("FRACTION_PASSWORD")

FRACTION_USER_ANALYTIC = _env("FRACTION_USER_ANALYTIC")
FRACTION_PASSWORD_ANALYTIC = _env("FRACTION_PASSWORD_ANALYTIC")
FRACTION_USER_PERFORMANCE = _env("FRACTION_USER_PERFORMANCE")
FRACTION_PASSWORD_PERFORMANCE = _env("FRACTION_PASSWORD_PERFORMANCE")

URL_ZENDESK = _env("URL_ZENDESK")
ZENDESK_USER = _env("ZENDESK_USER")
ZENDESK_PASSWORD = _env("ZENDESK_PASSWORD")

URL_MEUDANFE = (
    _env("URL_MEDANFE")
    or _env("URL_MEUDANFE")
    or "https://api.meudanfe.com.br/v2"
).rstrip("/")
API_KEY_MEUDANFE = _env("API_KEY_MEUDANFE")

HEADLESS = _env_bool("HEADLESS", padrao=True)
SLOW_MO_MS = _env_int("SLOW_MO_MS", 300)
FRACTION_SESSOES_SIMULTANEAS = max(
    1,
    _env_int("FRACTION_SESSOES_SIMULTANEAS", 10),
)
ABERTURA_TICKETS_BUSCA_SESSOES_SIMULTANEAS = max(
    1,
    _env_int("ABERTURA_TICKETS_BUSCA_SESSOES_SIMULTANEAS", 5),
)


# -----------------------------------------------------------------------------
# Pastas compartilhadas
# -----------------------------------------------------------------------------

PASTA_RESULTADOS = PASTA_RAIZ / "resultados"
PASTA_LOGS = PASTA_RAIZ / "logs"
PASTA_ESTADO = PASTA_RAIZ / "estado"
PASTA_PERFIS = PASTA_RAIZ / "perfis"
PASTA_DADOS = PASTA_BOT / "dados"
PASTA_BASES_CLIENTES = PASTA_RAIZ / "bases"
BASE_DECATHLON = PASTA_BASES_CLIENTES / "decathlon"
ESTADO_EXECUCAO_AUTOMATICA = PASTA_ESTADO / "execucao_automatica"
ARQUIVO_AGENDAMENTO_DECATHLON = (
    ESTADO_EXECUCAO_AUTOMATICA / "agendamento_decathlon.json"
)

RESULTADOS_DANFES = PASTA_RESULTADOS / "danfes"
RESULTADOS_ORDENS_MALOTES = PASTA_RESULTADOS / "ordens_de_coleta_malotes"
RESULTADOS_ORDENS_EQUIPAMENTOS = PASTA_RESULTADOS / "ordens_de_coleta_equipamentos"
# Alias legado: a automação de ordens existente usa RESULTADOS_ORDENS.
RESULTADOS_ORDENS = RESULTADOS_ORDENS_MALOTES
RESULTADOS_TICKETS_ZENDESK = PASTA_RESULTADOS / "tickets_zendesk"
RESULTADOS_TICKETS_BUSCA = PASTA_RESULTADOS / "abertura_tickets_busca"
RESULTADOS_TICKETS_ATRASO = PASTA_RESULTADOS / "abertura_tickets_atraso"
RESULTADOS_TICKETS_TEMPLATE = PASTA_RESULTADOS / "tickets_de_template"
RESULTADOS_JADLOG_PULSE = PASTA_RESULTADOS / "jadlog_pulse"
LOGS_TICKETS_BUSCA = PASTA_LOGS / "abertura_tickets_busca"
ESTADO_TICKETS_BUSCA = PASTA_ESTADO / "abertura_tickets_busca"
LOGS_TICKETS_ATRASO = PASTA_LOGS / "abertura_tickets_atraso"
ESTADO_TICKETS_ATRASO = PASTA_ESTADO / "abertura_tickets_atraso"
LOGS_TICKETS_TEMPLATE = PASTA_LOGS / "tickets_de_template"
ESTADO_TICKETS_TEMPLATE = PASTA_ESTADO / "tickets_de_template"
ARQUIVO_TAXAS_TICKETS_TEMPLATE = (
    ESTADO_TICKETS_TEMPLATE / "taxas_informadas.json"
)
ANEXO_CONTRATO_DECATHLON_ATRASO = (
    PASTA_BOT / "dados" / "abertura_tickets_atraso" / "contrato_decathlon_atraso.jpg.jpeg"
)
ARQUIVO_REGISTRO_TICKETS_BUSCA = (
    ESTADO_TICKETS_BUSCA / "tickets_busca.txt"
)
ARQUIVO_REGISTRO_PESQUISAS_TICKETS_BUSCA = (
    ESTADO_TICKETS_BUSCA / "pesquisas_tickets.txt"
)
ARQUIVO_REGISTRO_CRIACOES_SEM_ID_TICKETS_BUSCA = (
    ESTADO_TICKETS_BUSCA / "cliques_sem_ticket_id.txt"
)
ARQUIVO_REGISTRO_CTES_SEM_UNIDADE_BUSCA = (
    ESTADO_TICKETS_BUSCA / "ctes_sem_unidade.txt"
)
ARQUIVO_REGISTRO_OBSERVACOES_TICKETS_BUSCA = (
    ESTADO_TICKETS_BUSCA / "observacoes_fraction.txt"
)
ARQUIVO_REGISTRO_TICKETS_ATRASO = ESTADO_TICKETS_ATRASO / "tickets_atraso.txt"
ARQUIVO_REGISTRO_PESQUISAS_TICKETS_ATRASO = (
    ESTADO_TICKETS_ATRASO / "pesquisas_tickets.txt"
)
ARQUIVO_REGISTRO_CRIACOES_SEM_ID_TICKETS_ATRASO = (
    ESTADO_TICKETS_ATRASO / "cliques_sem_ticket_id.txt"
)
ARQUIVO_REGISTRO_CTES_SEM_UNIDADE_ATRASO = (
    ESTADO_TICKETS_ATRASO / "ctes_sem_unidade.txt"
)
ARQUIVO_REGISTRO_OBSERVACOES_TICKETS_ATRASO = (
    ESTADO_TICKETS_ATRASO / "observacoes_fraction.txt"
)
RESULTADOS_PERFORMANCE = PASTA_RESULTADOS / "relatorios_performance"
RESULTADOS_TDES = PASTA_RESULTADOS / "tdes"
RESULTADOS_ENTRADA_PEDIDOS = PASTA_RESULTADOS / "entrada_pedidos"
RESULTADOS_ROMANEIOS = PASTA_RESULTADOS / "romaneios"
RESULTADOS_ROMANEIOS_DEVOLUCAO = PASTA_RESULTADOS / "romaneios_devolucao"
RESULTADOS_CONSULTA_TOMADOR = PASTA_RESULTADOS / "consulta_tomador"
LOGS_CONSULTA_TOMADOR = PASTA_LOGS / "consulta_tomador"
BASES_ROMANEIOS = RESULTADOS_ROMANEIOS / "bases"
TEMPORARIOS_ROMANEIOS = RESULTADOS_ROMANEIOS / ".temporarios"
PLANILHA_TICKETS_ABERTOS_DECATHLON = (
    BASE_DECATHLON / "tickets_abertos_decathlon.xlsx"
)
PLANILHA_TICKETS_ABERTOS_GERAL = (
    PASTA_BASES_CLIENTES / "tickets_abertos_geral.xlsx"
)

RESULTADOS_ANALITICO = _caminho_configuravel(
    "RESULTADOS_PATH",
    PASTA_RESULTADOS / "relatorios_analitico",
)
ORIGINAIS_ANALITICO = _caminho_configuravel(
    "ORIGINAIS_PATH",
    RESULTADOS_ANALITICO / ".originais",
)
BASES_DIARIAS_ANALITICO = _caminho_configuravel(
    "BASES_DIARIAS_PATH",
    RESULTADOS_ANALITICO / "bases_diarias",
)

PERFIL_ZENDESK = PASTA_PERFIS / "gerar_tickets_zendesk" / "chromium"
PERFIL_JADLOG_PULSE = PASTA_PERFIS / "jadlog_pulse" / "chromium"
PERFIL_JADLOG_PULSE_INSPECAO = (
    PASTA_PERFIS / "jadlog_pulse_inspecao" / "chromium"
)

ESTADO_ZENDESK = PASTA_ESTADO / "gerar_tickets_zendesk"
ESTADO_GERAR_ROMANEIOS_EMISSAO = PASTA_ESTADO / "gerar_romaneios_emissao"
ESTADO_GERAR_ROMANEIOS_ENTRADA = PASTA_ESTADO / "gerar_romaneios_entrada"
ESTADO_GERAR_ROMANEIOS_DEVOLUCAO = PASTA_ESTADO / "gerar_romaneios_devolucao"
ESTADO_GERAR_ROMANEIOS_FINALIZADOS = PASTA_ESTADO / "gerar_romaneios_finalizados"
ARQUIVO_SHIPMENTS_ROMANEIOS_FINALIZADOS = (
    ESTADO_GERAR_ROMANEIOS_FINALIZADOS / "shipments_finalizados.txt"
)
ARQUIVO_ETIQUETAS_ROMANEIOS_EMISSAO = (
    ESTADO_GERAR_ROMANEIOS_EMISSAO / "etiquetas_processadas.txt"
)
ARQUIVO_ETIQUETAS_ROMANEIOS_ENTRADA = (
    ESTADO_GERAR_ROMANEIOS_ENTRADA / "etiquetas_processadas.txt"
)
ARQUIVO_FILA_ROMANEIOS_EMISSAO = (
    ESTADO_GERAR_ROMANEIOS_EMISSAO / "fila_romaneios.sqlite3"
)
ARQUIVO_FILA_ROMANEIOS_ENTRADA = (
    ESTADO_GERAR_ROMANEIOS_ENTRADA / "fila_romaneios.sqlite3"
)
ARQUIVO_FILA_ROMANEIOS_DEVOLUCAO = (
    ESTADO_GERAR_ROMANEIOS_DEVOLUCAO / "fila_romaneios.sqlite3"
)
ARQUIVO_PEDIDOS_COM_TICKET = (
    ESTADO_ZENDESK
    / "pedidos_com_ticket.txt"
)

DADOS_ORDENS = PASTA_DADOS / "gerar_ordens_de_coleta"
ARQUIVO_BASE_CNPJS = DADOS_ORDENS / "base_cnpjs.json"
ARQUIVO_EMAILS_UNIDADES = DADOS_ORDENS / "emails_unidades.json"
ARQUIVO_UNIDADES_FRACTION = (
    PASTA_DADOS / "gerar_romaneios" / "unidades.json"
)


# -----------------------------------------------------------------------------
# Configuração obrigatória por fluxo
# -----------------------------------------------------------------------------

VARIAVEIS_POR_FLUXO: dict[str, tuple[str, ...]] = {
    "gerar_ordens_de_coleta": (
        "URL_FRACTION",
        "FRACTION_USER",
        "FRACTION_PASSWORD",
    ),
    "gerar_ordens_de_coleta_malotes": (
        "URL_FRACTION",
        "FRACTION_USER",
        "FRACTION_PASSWORD",
    ),
    "gerar_ordens_de_coleta_equipamentos": (
        "URL_FRACTION",
        "FRACTION_USER",
        "FRACTION_PASSWORD",
    ),
    "gerar_tickets_zendesk": (
        "URL_ZENDESK",
        "ZENDESK_USER",
        "ZENDESK_PASSWORD",
    ),
    "abertura_tickets_busca": (
        "URL_PORTAL_DO_FRANQUEADO",
        "PORTAL_DO_FRANQUEADO_USER",
        "PORTAL_DO_FRANQUEADO_PASSWORD",
        "URL_FRACTION",
        "FRACTION_USER",
        "FRACTION_PASSWORD",
    ),
    "baixar_danfes": (
        "URL_FRACTION",
        "FRACTION_USER",
        "FRACTION_PASSWORD",
        "API_KEY_MEUDANFE",
    ),
    "baixar_relatorios_performance": (
        "URL_FRACTION",
        "FRACTION_USER",
        "FRACTION_PASSWORD",
    ),
    "buscar_tdes": (
        "URL_FRACTION",
        "FRACTION_USER",
        "FRACTION_PASSWORD",
    ),
    "baixar_relatorios_analitico": (
        "URL_FRACTION",
        "FRACTION_USER_ANALYTIC",
        "FRACTION_PASSWORD_ANALYTIC",
    ),
    "extrair_performance_emissao": (
        "URL_FRACTION",
        "FRACTION_USER_PERFORMANCE",
        "FRACTION_PASSWORD_PERFORMANCE",
    ),
    "importar_etiquetas_drive": (
        "URL_DRIVE",
    ),
    "gerar_romaneios": (
        "URL_FRACTION",
        "FRACTION_USER",
        "FRACTION_PASSWORD",
    ),
    "dar_entrada_pedidos": (
        "URL_FRACTION",
        "FRACTION_USER",
        "FRACTION_PASSWORD",
    ),
}


# Variáveis opcionais: geram aviso, mas não bloqueiam a execução.
# O Zendesk consegue concluir os tickets e gerar a planilha mesmo
# quando a etapa posterior do Fraction não estiver configurada.
VARIAVEIS_OPCIONAIS_POR_FLUXO: dict[str, tuple[str, ...]] = {
    "gerar_tickets_zendesk": (
        "URL_FRACTION",
        "FRACTION_USER",
        "FRACTION_PASSWORD",
    ),
}


def variaveis_faltantes(fluxo: str) -> list[str]:
    return [
        nome
        for nome in VARIAVEIS_POR_FLUXO.get(fluxo, ())
        if not _env(nome)
    ]


def variaveis_opcionais_faltantes(fluxo: str) -> list[str]:
    return [
        nome
        for nome in VARIAVEIS_OPCIONAIS_POR_FLUXO.get(fluxo, ())
        if not _env(nome)
    ]


def configuracao_pronta(fluxo: str) -> bool:
    return not variaveis_faltantes(fluxo)
