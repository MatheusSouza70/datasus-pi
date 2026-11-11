#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Coletor Automatizado TabNet DATASUS - Imunizações (SI-PNI)
Projeto Integrador: Sazonalidade Vacinal e Auditoria de Atraso/Retificação

Arquitetura de Coleta Ano a Ano (Anti-Timeout):
1. Foca no cruzamento:
   - Linha: Imunobiológicos
   - Coluna: Ano/mês
   - Conteúdo (Medidas): Doses_aplicadas
2. Consulta UM ANO POR VEZ em ordem cronológica (1994, 1995, ..., 2022),
   evitando que o GROUP BY CUBE do banco do DATASUS ultrapasse 60 segundos.
3. Salva diretamente em G:\\Meu Drive\\Projeto_Integrador_DATASUS\\<ANO>\\
   (ex: G:\\Meu Drive\\Projeto_Integrador_DATASUS\\1994\\imunizacoes_1994_2026-11-11.csv).
"""

import os
import re
import sys
import time
import sqlite3
import hashlib
import logging
import argparse
import unicodedata
from collections import Counter
from io import StringIO
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlencode

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import pandas as pd
from bs4 import BeautifulSoup

# ==============================================================================
# 1. CONFIGURAÇÕES DO PROJETO (CAMINHO DO GOOGLE DRIVE CONFIGURADO PARA G:\)
# ==============================================================================

# Caminho padrão apontando direto para o seu G:\Meu Drive\Projeto_Integrador_DATASUS
CAMINHO_PADRAO_DRIVE = r"G:\Meu Drive\Projeto_Integrador_DATASUS"

PASTA_GOOGLE_DRIVE = os.environ.get("PASTA_GOOGLE_DRIVE", CAMINHO_PADRAO_DRIVE)

PASTA_SAIDA = Path(PASTA_GOOGLE_DRIVE)
try:
    PASTA_SAIDA.mkdir(parents=True, exist_ok=True)
except Exception:
    # Fallback local apenas se a unidade G:\ não existir no ambiente atual
    PASTA_SAIDA = Path("./dados_coletados").resolve()
    PASTA_SAIDA.mkdir(parents=True, exist_ok=True)

CAMINHO_BANCO_SQLITE = PASTA_SAIDA / "historico_datasus.db"
CAMINHO_LOG_AUDITORIA_CSV = PASTA_SAIDA / "auditoria_latencia_e_retificacoes.csv"

URLS_TABNET_CANDIDATAS = [
    "https://tabnet.datasus.gov.br/cgi/dhdat.exe?bd_pni/dpnibr.def",
    "http://tabnet.datasus.gov.br/cgi/dhdat.exe?bd_pni/dpnibr.def",
]

HORARIO_COLETA_DIARIA = "09:00"
PAUSA_ENTRE_ANOS_SEGUNDOS = 2.0

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(PASTA_SAIDA / "robo_datasus.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)


# ==============================================================================
# 2. FUNÇÕES AUXILIARES DE SESSÃO E INSPEÇÃO DO FORMULÁRIO TABNET BD
# ==============================================================================

def criar_soup(html_texto: str) -> BeautifulSoup:
    """Usa o parser 'lxml' (com fallback para 'html.parser')."""
    try:
        return BeautifulSoup(html_texto, "lxml")
    except Exception:
        return BeautifulSoup(html_texto, "html.parser")


def criar_sessao_http() -> requests.Session:
    """Cria sessão HTTP com retentativas automáticas para oscilações de rede."""
    sessao = requests.Session()
    retry = Retry(
        total=3,
        connect=3,
        read=2,
        backoff_factor=1.5,
        status_forcelist=[500, 502, 503, 504],
        allowed_methods=["GET", "POST"],
    )
    adapter = HTTPAdapter(max_retries=retry)
    sessao.mount("http://", adapter)
    sessao.mount("https://", adapter)
    return sessao


def obter_headers_navegador(referer_url: str, is_post: bool = False) -> dict:
    """Retorna cabeçalhos HTTP idênticos aos de um navegador."""
    parsed = urlparse(referer_url)
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme else "https://tabnet.datasus.gov.br"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/128.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": referer_url,
        "Origin": origin,
    }
    if is_post:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    return headers


def sem_acentos(texto: str) -> str:
    """Remove acentos e converte para minúsculas."""
    if not texto:
        return ""
    nfkd = unicodedata.normalize("NFKD", str(texto))
    return nfkd.encode("ascii", "ignore").decode("ascii").lower().strip()


def texto_proprio_option(opt_tag) -> str:
    """Retorna apenas o texto direto da tag <option> (sem concatenar opções filhas)."""
    textos_diretos = [
        str(s).strip()
        for s in opt_tag.find_all(string=True, recursive=False)
        if str(s).strip()
    ]
    if textos_diretos:
        return textos_diretos[0]

    if opt_tag.has_attr("value") and "|" in str(opt_tag["value"]):
        return str(opt_tag["value"]).split("|")[0].replace("_", " ").strip()

    return next(opt_tag.stripped_strings, "")


def valor_real_option(opt_tag) -> str:
    """Retorna o atributo 'value' da <option> ou seu texto próprio."""
    if opt_tag.has_attr("value"):
        return opt_tag["value"]
    return texto_proprio_option(opt_tag)


def escolher_opcao_select(
    select_tag,
    termos_preferidos: list,
    excluir_valor: str = None,
    ignorar_nao_ativa: bool = True,
) -> tuple:
    """Escolhe a opção de um <select> que corresponde aos termos preferidos."""
    if not select_tag:
        return "", ""

    opcoes_validas = []
    for opt in select_tag.find_all("option"):
        val = valor_real_option(opt)
        texto = texto_proprio_option(opt)
        texto_norm = sem_acentos(texto)
        val_prefix_norm = sem_acentos(val.split("|")[0]) if "|" in val else sem_acentos(val)

        if ignorar_nao_ativa and (
            "nao-ativa" in val_prefix_norm
            or "nao ativa" in val_prefix_norm
            or "nao-ativa" in texto_norm
            or "nao ativa" in texto_norm
            or texto_norm.startswith("--")
        ):
            continue

        if excluir_valor is not None and val == excluir_valor:
            continue

        if val != "":
            opcoes_validas.append((val, texto, texto_norm, val_prefix_norm))

    if not opcoes_validas:
        return "", ""

    for termo in termos_preferidos:
        t_norm = sem_acentos(termo)
        for val, texto, texto_norm, val_prefix_norm in opcoes_validas:
            if t_norm == texto_norm or t_norm == val_prefix_norm:
                return val, texto

    for termo in termos_preferidos:
        t_norm = sem_acentos(termo)
        for val, texto, texto_norm, val_prefix_norm in opcoes_validas:
            if t_norm in texto_norm or t_norm in val_prefix_norm:
                return val, texto

    return opcoes_validas[0][0], opcoes_validas[0][1]


def descobrir_action_url_real(soup: BeautifulSoup, form_tag, url_final_get: str) -> str:
    """Extrai o destino 'webtabx.exe?bd_pni/dpnibr.def' definido em OnButton1()."""
    scripts_texto = "\n".join(s.get_text() for s in soup.find_all("script") if s.get_text())
    padrao_js_action = re.search(
        r'document\.\w+\.action\s*=\s*["\']([^"\']*(?:webtabx|deftohtm|tabcgi|dhdat)[^"\']*)["\']',
        scripts_texto,
        re.IGNORECASE,
    )
    if padrao_js_action:
        return urljoin(url_final_get, padrao_js_action.group(1).strip())

    raw_action = (form_tag.get("action") or "").strip() if form_tag else ""
    if raw_action:
        return urljoin(url_final_get, raw_action)

    if "dhdat.exe" in url_final_get:
        return url_final_get.replace("dhdat.exe", "webtabx.exe")

    return url_final_get


def carregar_configuracao_formulario(sessao: requests.Session) -> dict:
    """
    Faz o GET inicial no TabNet e retorna a configuração completa do formulário
    com a lista de anos ordenada cronologicamente (1994 até 2022).
    """
    html_form = None
    url_final_get = URLS_TABNET_CANDIDATAS[0]

    for url_tentativa in URLS_TABNET_CANDIDATAS:
        try:
            logging.info(f"Conectando ao formulário do TabNet: {url_tentativa}")
            resp = sessao.get(
                url_tentativa,
                headers=obter_headers_navegador(url_tentativa),
                timeout=30,
            )
            if resp.status_code == 200 and len(resp.content) > 500:
                html_form = resp.content.decode("iso-8859-1", errors="replace")
                url_final_get = resp.url
                break
        except Exception as e:
            logging.warning(f"Tentativa via {url_tentativa} falhou ({e}). Tentando próxima URL...")

    if not html_form:
        raise RuntimeError("Não foi possível carregar o formulário inicial do TabNet DATASUS.")

    soup = criar_soup(html_form)
    form = soup.find("form")
    if not form:
        raise RuntimeError("Tag <form> não encontrada na página do TabNet.")

    action_url = descobrir_action_url_real(soup, form, url_final_get)

    sel_linha = soup.find("select", {"name": re.compile(r"^Linha$", re.I)})
    sel_coluna = soup.find("select", {"name": re.compile(r"^Coluna$", re.I)})

    val_linha, txt_linha = escolher_opcao_select(
        sel_linha,
        ["imunobiologicos", "imunobiologico"],
    )
    val_coluna, txt_coluna = escolher_opcao_select(
        sel_coluna,
        ["ano/mes", "ano"],
        excluir_valor=val_linha,
    )

    anos_disponiveis = []
    nome_campo_periodo = "PAno"
    for elem in soup.find_all("select"):
        nome = elem.get("name", "")
        if not nome or nome.lower() in ("linha", "coluna", "incremento"):
            continue
        if any(k in sem_acentos(nome) for k in ("pano", "arquiv", "period", "ano")) and not nome.startswith("S"):
            nome_campo_periodo = nome
            for opt in elem.find_all("option"):
                val_opt = valor_real_option(opt)
                rotulo_opt = texto_proprio_option(opt)
                if val_opt:
                    anos_disponiveis.append((rotulo_opt, val_opt))
            break

    anos_ordenados = sorted(anos_disponiveis, key=lambda x: x[0])

    logging.info(
        f"Formulário mapeado -> Destino: {action_url} | "
        f"Linha: '{txt_linha}' | Coluna: '{txt_coluna}' | "
        f"Total de anos disponíveis ({len(anos_ordenados)}): "
        f"{[a[0] for a in anos_ordenados]}"
    )

    return {
        "soup": soup,
        "action_url": action_url,
        "referer_url": url_final_get,
        "val_linha": val_linha,
        "txt_linha": txt_linha,
        "val_coluna": val_coluna,
        "txt_coluna": txt_coluna,
        "nome_campo_periodo": nome_campo_periodo,
        "anos_ordenados": anos_ordenados,
    }


def montar_payload_para_um_ano(config_form: dict, valor_ano: str) -> list:
    """Monta a lista de tuplas do POST selecionando APENAS UM ANO por vez."""
    soup = config_form["soup"]
    val_linha = config_form["val_linha"]
    val_coluna = config_form["val_coluna"]
    nome_campo_periodo = config_form["nome_campo_periodo"]

    payload = []
    for elem in soup.find_all(["input", "select"]):
        tag_name = elem.name.lower()
        nome = elem.get("name")
        if not nome:
            continue

        nome_lower = nome.lower()

        if tag_name == "input":
            tipo = (elem.get("type") or "text").lower()
            valor = elem["value"] if elem.has_attr("value") else ""

            if tipo in ("hidden", "text", "search", "number"):
                payload.append((nome, valor))
            elif tipo in ("radio", "checkbox"):
                if elem.has_attr("checked"):
                    payload.append((nome, valor if elem.has_attr("value") else "on"))
            elif tipo == "submit" and ("mostr" in nome_lower or "mostr" in sem_acentos(valor)):
                payload.append((nome, valor))

        elif tag_name == "select":
            if nome_lower == "linha":
                payload.append((nome, val_linha))
            elif nome_lower == "coluna":
                payload.append((nome, val_coluna))
            elif nome_lower == "incremento":
                val_inc, _ = escolher_opcao_select(
                    elem,
                    ["doses aplicadas", "doses_aplicadas", "doses", "qt_dose"],
                    ignorar_nao_ativa=False,
                )
                payload.append((nome, val_inc))
            elif nome == nome_campo_periodo:
                payload.append((nome, valor_ano))
            else:
                for opt in elem.find_all("option"):
                    if opt.has_attr("selected") and opt.has_attr("value") and opt["value"] != "":
                        payload.append((nome, opt["value"]))

    return payload


# ==============================================================================
# 3. EXTRAÇÃO DE DADOS DO WEBTABX.EXE (GOOGLE VISUALIZATION DATATABLE / CSV / HTML)
# ==============================================================================

def extrair_tempo_sql_datasus(html_texto: str) -> float:
    """
    Extrai do comentário HTML do webtabx.exe o tempo exato que o banco de dados
    do DATASUS levou para rodar a query:
    <!-- Tempo SQL execute() + fetchall() =  20.486000061  segundos -->
    """
    m = re.search(
        r"Tempo\s+SQL\s+execute\(\)\s*\+\s*fetchall\(\)\s*=\s*([\d\.]+)\s*segundos",
        html_texto,
        re.IGNORECASE,
    )
    if m:
        try:
            return round(float(m.group(1)), 4)
        except ValueError:
            pass
    return 0.0


def parsear_google_visualization_datatable(html_texto: str) -> pd.DataFrame:
    """
    No TabNetBD 1.0 (webtabx.exe), a tabela é construída via JavaScript usando
    'google.visualization.DataTable()'. Esta função extrai diretamente as colunas
    (data.addColumn) e as linhas (data.addRows) do código-fonte HTML.
    """
    colunas = re.findall(
        r"data\.addColumn\(\s*['\"][^'\"]+['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)",
        html_texto,
    )
    if not colunas:
        return pd.DataFrame()

    colunas = [c.strip() for c in colunas]

    m_rows = re.search(r"data\.addRows\(\s*\[(.*?)\]\s*\)\s*;", html_texto, re.DOTALL)
    if not m_rows:
        return pd.DataFrame()

    bloco_linhas = m_rows.group(1)
    linhas_extraidas = []

    for m_linha in re.finditer(r"\[\s*\"([^\"]*)\"(.*?)\]", bloco_linhas, re.DOTALL):
        rotulo_imuno = m_linha.group(1).strip()
        resto_celulas = m_linha.group(2)
        valores_numericos = [
            int(round(float(v)))
            for v in re.findall(r"\{\s*v:\s*([-\d\.]+)", resto_celulas)
        ]
        linha_completa = [rotulo_imuno] + valores_numericos
        if len(linha_completa) == len(colunas):
            linhas_extraidas.append(linha_completa)

    if not linhas_extraidas:
        return pd.DataFrame()

    return pd.DataFrame(linhas_extraidas, columns=colunas)


def parsear_tabela_html_com_bs4(soup: BeautifulSoup) -> pd.DataFrame:
    """Fallback que extrai <table> HTML caso já esteja renderizada no DOM."""
    candidatas = soup.find_all("table")
    melhor_tabela = None
    maior_qtd_tr = 0

    for tabela in candidatas:
        if tabela.find("select") or "escondido" in (tabela.get("class") or []):
            continue
        trs = tabela.find_all("tr")
        if len(trs) > maior_qtd_tr:
            maior_qtd_tr = len(trs)
            melhor_tabela = tabela

    if not melhor_tabela or maior_qtd_tr < 2:
        return pd.DataFrame()

    linhas_th = []
    linhas_td = []

    for tr in melhor_tabela.find_all("tr"):
        ths = [c.get_text(" ", strip=True) for c in tr.find_all("th")]
        tds = [c.get_text(" ", strip=True) for c in tr.find_all("td")]

        if tds and ths and len(tds) >= 1:
            linhas_td.append(ths + tds)
        elif tds and len(tds) >= 2:
            linhas_td.append(tds)
        elif ths and len(ths) >= 1:
            linhas_th.append(ths)

    if not linhas_td:
        return pd.DataFrame()

    contagem_cols = Counter(len(r) for r in linhas_td)
    num_colunas = contagem_cols.most_common(1)[0][0]
    dados_filtrados = [r[:num_colunas] for r in linhas_td if len(r) >= num_colunas]

    cabecalho = None
    for h in reversed(linhas_th):
        if len(h) == num_colunas:
            cabecalho = h
            break
        elif len(h) == num_colunas - 1 and linhas_th and len(linhas_th[0]) >= 1:
            cabecalho = [linhas_th[0][0]] + h
            break

    if not cabecalho:
        cabecalho = [f"Coluna_{i+1}" for i in range(num_colunas)]

    return limpar_dataframe_tabnet(pd.DataFrame(dados_filtrados, columns=cabecalho))


def extrair_dataframe_da_resposta(html_texto: str, url_base: str, sessao: requests.Session = None) -> pd.DataFrame:
    """
    Extrai o DataFrame da resposta do webtabx.exe:
    1. Extrai diretamente do 'google.visualization.DataTable' no <script> da página.
    2. Fallback: Baixa o arquivo do link 'Salva como CSV' se disponível.
    3. Fallback: Extrai da tag <table> via BeautifulSoup.
    """
    df_js = parsear_google_visualization_datatable(html_texto)
    if not df_js.empty:
        return df_js

    soup = criar_soup(html_texto)

    if sessao is not None:
        link_csv = None
        for a_tag in soup.find_all("a", href=True):
            href = a_tag["href"]
            if ".csv" in href.lower():
                link_csv = urljoin(url_base, href)
                break

        if link_csv:
            try:
                resp_csv = sessao.get(link_csv, headers=obter_headers_navegador(url_base), timeout=30)
                if resp_csv.status_code == 200 and len(resp_csv.content) > 50:
                    texto_csv = resp_csv.content.decode("iso-8859-1", errors="replace")
                    linhas_brutas = texto_csv.splitlines()
                    indice_inicio = 0
                    indice_fim = len(linhas_brutas)
                    for i, linha in enumerate(linhas_brutas):
                        if ";" in linha and any(
                            t in sem_acentos(linha) for t in ("imuno", "total", "jan", "199", "200", "201", "202")
                        ):
                            indice_inicio = i
                            break
                    for i in range(indice_inicio + 1, len(linhas_brutas)):
                        l_norm = sem_acentos(linhas_brutas[i])
                        if not l_norm or ";" not in l_norm or l_norm.startswith(("fonte:", "nota:")):
                            indice_fim = i
                            break
                    bloco_csv = "\n".join(linhas_brutas[indice_inicio:indice_fim])
                    df_csv = pd.read_csv(StringIO(bloco_csv), sep=";", dtype=str, on_bad_lines="skip")
                    if not df_csv.empty:
                        return limpar_dataframe_tabnet(df_csv)
            except Exception as e:
                logging.warning(f"Fallback CSV falhou ({e}).")

    df_html = parsear_tabela_html_com_bs4(soup)
    if not df_html.empty:
        return df_html

    caminho_debug = PASTA_SAIDA / "debug_resposta_tabnet.html"
    caminho_debug.write_text(html_texto, encoding="utf-8", errors="ignore")
    raise ValueError(f"Não foi possível extrair a tabela de dados. HTML salvo em {caminho_debug}")


def limpar_dataframe_tabnet(df: pd.DataFrame) -> pd.DataFrame:
    """Padroniza nomes de colunas e converte valores numéricos do padrão brasileiro."""
    df = df.copy()
    df = df.dropna(how="all", axis=1)
    df.columns = [str(c).strip().replace('"', "") for c in df.columns]
    df = df.loc[:, [c for c in df.columns if c and not c.startswith("Unnamed")]]

    primeira_col = df.columns[0]
    df[primeira_col] = df[primeira_col].astype(str).str.strip().str.replace('"', "")

    for col in df.columns[1:]:
        serie_limpa = (
            df[col]
            .astype(str)
            .str.strip()
            .str.replace(".", "", regex=False)
            .str.replace("-", "0", regex=False)
            .str.replace("...", "0", regex=False)
            .str.replace(",", ".", regex=False)
        )
        df[col] = pd.to_numeric(serie_limpa, errors="coerce").fillna(0).astype(int)

    return df


# ==============================================================================
# 4. SALVAMENTO POR PASTA DE ANO NO GOOGLE DRIVE + BANCO SQLITE PADRONIZADO
# ==============================================================================

def calcular_hash_dataframe(df: pd.DataFrame) -> str:
    """Gera um hash SHA-256 dos dados do ano para detectar retificações retroativas."""
    conteudo_csv = df.to_csv(index=False).encode("utf-8")
    return hashlib.sha256(conteudo_csv).hexdigest()


def obter_total_doses(df: pd.DataFrame) -> int:
    """Calcula a soma de doses do ano (excluindo a linha 'Total' para não duplicar)."""
    primeira_col = df.columns[0]
    df_sem_total = df[~df[primeira_col].str.strip().str.upper().str.startswith("TOTAL")]
    if "Total" in df_sem_total.columns:
        return int(pd.to_numeric(df_sem_total["Total"], errors="coerce").fillna(0).sum())
    colunas_numericas = df_sem_total.select_dtypes(include=["number"]).columns
    return int(df_sem_total[colunas_numericas].sum().sum())


def salvar_ano_no_drive_e_sqlite(
    df: pd.DataFrame,
    ano_str: str,
    latencia_http_ms: float,
    tempo_sql_datasus_s: float,
    status_http: int,
) -> Path:
    """
    1. Cria a pasta do ano (ex: G:\\Meu Drive\\Projeto_Integrador_DATASUS\\1994\\).
    2. Salva o CSV daquele ano com a data da raspagem no nome:
       ex: G:\\Meu Drive\\Projeto_Integrador_DATASUS\\1994\\imunizacoes_1994_2026-11-11.csv
    3. Registra no SQLite tanto os dados em formato longo padronizado quanto a auditoria.
    """
    agora = datetime.now()
    data_str = agora.strftime("%Y-%m-%d")
    timestamp_str = agora.strftime("%Y-%m-%d %H:%M:%S")

    colunas_periodo = [c for c in df.columns[1:] if c.strip().upper() != "TOTAL"]
    possui_meses = any("/" in c for c in colunas_periodo)

    pasta_do_ano = PASTA_SAIDA / str(ano_str)
    pasta_do_ano.mkdir(parents=True, exist_ok=True)

    df_export_csv = df.copy()
    df_export_csv["ano_consulta"] = str(ano_str)
    df_export_csv["possui_detalhe_mensal"] = "SIM" if possui_meses else "NAO"
    df_export_csv["data_raspagem"] = data_str
    df_export_csv["timestamp_raspagem"] = timestamp_str
    df_export_csv["latencia_http_ms"] = round(latencia_http_ms, 2)
    df_export_csv["tempo_sql_datasus_s"] = round(tempo_sql_datasus_s, 4)

    nome_arquivo_csv = f"imunizacoes_{ano_str}_{data_str}.csv"
    caminho_csv_ano = pasta_do_ano / nome_arquivo_csv
    df_export_csv.to_csv(caminho_csv_ano, index=False, sep=";", encoding="utf-8-sig")

    hash_atual = calcular_hash_dataframe(df)
    total_doses_atual = obter_total_doses(df)
    primeira_col = df.columns[0]
    qtd_imunos = int((~df[primeira_col].str.strip().str.upper().str.startswith("TOTAL")).sum())

    conn = sqlite3.connect(CAMINHO_BANCO_SQLITE)
    cursor = conn.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS log_auditoria_coletas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            data_raspagem TEXT,
            timestamp_raspagem TEXT,
            ano_consulta TEXT,
            possui_detalhe_mensal INTEGER,
            status_http INTEGER,
            latencia_http_ms REAL,
            tempo_sql_datasus_s REAL,
            qtd_imunobiologicos INTEGER,
            total_doses_ano INTEGER,
            diferenca_doses_vs_anterior INTEGER,
            houve_retificacao_retroativa INTEGER,
            hash_tabela TEXT,
            arquivo_csv TEXT
        )
    """)

    cursor.execute("""
        SELECT total_doses_ano, hash_tabela
        FROM log_auditoria_coletas
        WHERE ano_consulta = ?
        ORDER BY id DESC LIMIT 1
    """, (str(ano_str),))
    ultima_coleta_ano = cursor.fetchone()

    if ultima_coleta_ano is None:
        diferenca_doses = 0
        houve_retificacao = 0
    else:
        total_anterior, hash_anterior = ultima_coleta_ano
        diferenca_doses = total_doses_atual - (total_anterior or 0)
        houve_retificacao = 1 if hash_atual != hash_anterior else 0

    caminho_relativo_csv = f"{ano_str}/{nome_arquivo_csv}"
    cursor.execute("""
        INSERT INTO log_auditoria_coletas (
            data_raspagem, timestamp_raspagem, ano_consulta, possui_detalhe_mensal,
            status_http, latencia_http_ms, tempo_sql_datasus_s, qtd_imunobiologicos,
            total_doses_ano, diferenca_doses_vs_anterior, houve_retificacao_retroativa,
            hash_tabela, arquivo_csv
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        data_str,
        timestamp_str,
        str(ano_str),
        1 if possui_meses else 0,
        status_http,
        round(latencia_http_ms, 2),
        round(tempo_sql_datasus_s, 4),
        qtd_imunos,
        total_doses_atual,
        diferenca_doses,
        houve_retificacao,
        hash_atual,
        caminho_relativo_csv,
    ))

    df_sem_total = df[~df[primeira_col].str.strip().str.upper().str.startswith("TOTAL")].copy()
    if colunas_periodo:
        df_longo = df_sem_total.melt(
            id_vars=[primeira_col],
            value_vars=colunas_periodo,
            var_name="periodo_competencia",
            value_name="doses_aplicadas",
        )
        df_longo = df_longo.rename(columns={primeira_col: "imunobiologico"})
        df_longo["ano_consulta"] = str(ano_str)
        df_longo["possui_detalhe_mensal"] = 1 if possui_meses else 0
        df_longo["data_raspagem"] = data_str
        df_longo["timestamp_raspagem"] = timestamp_str
        df_longo.to_sql("historico_imunizacoes", conn, if_exists="append", index=False)

    df_auditoria = pd.read_sql_query("SELECT * FROM log_auditoria_coletas", conn)
    df_auditoria.to_csv(CAMINHO_LOG_AUDITORIA_CSV, index=False, sep=";", encoding="utf-8-sig")

    conn.commit()
    conn.close()

    logging.info(
        f"[Ano {ano_str}] Salvo em '{caminho_csv_ano}' | "
        f"Meses: {'SIM' if possui_meses else 'NÃO (Anual)'} | "
        f"Imunos: {qtd_imunos} | Total Doses: {total_doses_atual:,} | "
        f"SQL DATASUS: {tempo_sql_datasus_s:.2f}s | HTTP: {latencia_http_ms:.0f}ms | "
        f"Diff: {diferenca_doses:+,}"
    )
    return caminho_csv_ano


# ==============================================================================
# 5. ROTINA PRINCIPAL (COLETA ANO A ANO) E AGENDAMENTO DIÁRIO
# ==============================================================================

def executar_coleta_diaria(ano_especifico: str = None, limite_anos: int = None) -> None:
    """
    Executa a coleta ano a ano (ex: 1994, depois 1995, ..., até 2022),
    criando a pasta de cada ano e salvando o CSV datado antes de passar ao próximo.
    """
    logging.info(f"Pasta de destino configurada: {PASTA_SAIDA}")
    logging.info("Iniciando rotina de coleta no TabNet DATASUS (Imunobiológicos x Ano/mês)...")
    sessao = criar_sessao_http()

    try:
        config_form = carregar_configuracao_formulario(sessao)
        anos_para_coletar = config_form["anos_ordenados"]

        if ano_especifico:
            anos_para_coletar = [a for a in anos_para_coletar if a[0] == str(ano_especifico)]
            if not anos_para_coletar:
                logging.error(f"Ano '{ano_especifico}' não encontrado na lista do TabNet.")
                return

        if limite_anos is not None and limite_anos > 0:
            anos_para_coletar = anos_para_coletar[:limite_anos]

        total_anos = len(anos_para_coletar)
        logging.info(f"Iniciando extração sequencial de {total_anos} ano(s) (1 ano por requisição)...")

        for idx, (rotulo_ano, valor_ano) in enumerate(anos_para_coletar, start=1):
            logging.info(f"---> [{idx}/{total_anos}] Consultando ano {rotulo_ano} no TabNet...")
            payload = montar_payload_para_um_ano(config_form, valor_ano)
            corpo_post_bytes = urlencode(
                payload, doseq=True, encoding="iso-8859-1", errors="replace"
            ).encode("ascii")

            try:
                inicio = time.perf_counter()
                resposta = sessao.post(
                    config_form["action_url"],
                    data=corpo_post_bytes,
                    headers=obter_headers_navegador(config_form["referer_url"], is_post=True),
                    timeout=120,
                )
                latencia_http_ms = (time.perf_counter() - inicio) * 1000.0
                html_resposta = resposta.content.decode("iso-8859-1", errors="replace")

                if resposta.status_code != 200:
                    logging.error(f"[Ano {rotulo_ano}] Erro HTTP {resposta.status_code}.")
                    continue

                tempo_sql_s = extrair_tempo_sql_datasus(html_resposta)
                df_ano = extrair_dataframe_da_resposta(html_resposta, resposta.url, sessao)

                salvar_ano_no_drive_e_sqlite(
                    df=df_ano,
                    ano_str=rotulo_ano,
                    latencia_http_ms=latencia_http_ms,
                    tempo_sql_datasus_s=tempo_sql_s,
                    status_http=resposta.status_code,
                )

            except Exception as e_ano:
                logging.error(f"[Ano {rotulo_ano}] Falha ao coletar este ano ({e_ano}). Prosseguindo para o próximo...")

            if idx < total_anos:
                time.sleep(PAUSA_ENTRE_ANOS_SEGUNDOS)

        logging.info(f"Varredura completa finalizada! Arquivos salvos em: {PASTA_SAIDA}")

    except Exception as erro:
        logging.exception(f"Falha geral durante a coleta diária: {erro}")


def iniciar_modo_continuo(horario: str, ano_especifico: str = None, limite_anos: int = None) -> None:
    """Mantém o script rodando localmente e executa a coleta todo dia no horário definido."""
    try:
        import schedule
    except ImportError:
        logging.error("Biblioteca 'schedule' não encontrada. Instale com: pip install schedule")
        sys.exit(1)

    logging.info(f"Modo contínuo ativado. Executando coleta inicial agora e agendando para {horario} diariamente.")
    executar_coleta_diaria(ano_especifico=ano_especifico, limite_anos=limite_anos)

    schedule.every().day.at(horario).do(
        executar_coleta_diaria,
        ano_especifico=ano_especifico,
        limite_anos=limite_anos,
    )

    while True:
        schedule.run_pending()
        time.sleep(30)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Coletor Diário TabNet DATASUS - Projeto Integrador")
    parser.add_argument(
        "--agendar",
        action="store_true",
        help="Mantém o script rodando continuamente e coleta todos os dias no horário configurado.",
    )
    parser.add_argument(
        "--horario",
        type=str,
        default=HORARIO_COLETA_DIARIA,
        help="Horário diário no formato HH:MM (padrão: 09:00).",
    )
    parser.add_argument(
        "--ano",
        type=str,
        default=None,
        help="Filtra apenas um ano específico para teste rápido (ex: --ano 1994 ou --ano 2019).",
    )
    parser.add_argument(
        "--limite-anos",
        type=int,
        default=None,
        help="Limita a quantidade de anos coletados no teste (ex: --limite-anos 3).",
    )
    args = parser.parse_args()

    if args.agendar:
        iniciar_modo_continuo(args.horario, ano_especifico=args.ano, limite_anos=args.limite_anos)
    else:
        executar_coleta_diaria(ano_especifico=args.ano, limite_anos=args.limite_anos)