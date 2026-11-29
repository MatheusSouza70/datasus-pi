"""
Scraper de dados do TabNet/DATASUS (PNI - Doses Aplicadas - Brasil).

Replica o botao "Mostra" da pagina principal:
    POST  webtabx.exe?bd_pni/dpnibr.def   (action lida do JS OnButton1 do HTML)

Entradas (interativas ou via CLI):
    1. Linha     -> opcoes de DEPARA_*_LINHA.csv
    2. Coluna    -> opcoes de DEPARA_*_COLUNA.csv
    3. Periodo   -> opcoes de DEPARA_*_PERIODOS_DISPONIVEIS.csv (ponto de partida)
    4. Filtros especificos (loop enquanto a resposta for SIM)

Execucao:
    for periodo in periodos (crescente, a partir do selecionado):
        for item_1 in filtro_1:            # em cascata (produto cartesiano)
            for item_2 in filtro_2: ...
                POST "Mostra"  -> salva html + csv
    O periodo so muda quando a lista das selecoes acaba.

Saida:
    <out>/csv/LINHA-<x>/COLUNA-<y>/PERIODO-<z>/<AAAAMMDD_HHMMSS>__<FILTRO>-<ITEM>.csv
    <out>/html/... (mesma estrutura)

Exemplos:
    python scraper_data_sus.py
    python scraper_data_sus.py --linha "Imunobiológicos" --coluna "Ano/mês" --periodo 2022
    python scraper_data_sus.py --linha "Imunobiológicos" --coluna "Ano/mês" --periodo 2019 \
        --filtro "Unidade da Federação=Acre,São Paulo" --filtro "Dose" --yes
    python scraper_data_sus.py ... --filtro "Unidade da Federação=cod:35"   # por codigo
    python scraper_data_sus.py ... --dry-run          # nao faz requisicoes

Pre-requisitos: scraper_pg_inicial.py e create_table_selecao.py ja executados
(gera data/pg_inicial/html/pagina_principal.html e data/pg_inicial/csv/depara/).
Dependencias: requests, beautifulsoup4
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import itertools
import re
import sys
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode, urljoin

import requests
from bs4 import BeautifulSoup

try:                                    # aceita o nome com ou sem o 's' (create_table_selecao.py)
    from create_table_selecao import FileNamer
except ModuleNotFoundError:
    from create_table_selecao import FileNamer
from scraper_pg_inicial import ALL_CATEGORIES, DEFAULT_URL, TabnetFetcher

DEFAULT_HTML = "data/pg_inicial/html/pagina_principal.html"
DEFAULT_DEPARA_DIR = "data/pg_inicial/csv/depara"
DEFAULT_OUT = "data/dados"
FALLBACK_ACTION = "webtabx.exe?bd_pni/dpnibr.def"

SLUG_LINHA = "LINHA"
SLUG_COLUNA = "COLUNA"
SLUG_PERIODO = "PERIODOS_DISPONIVEIS"


# --------------------------------------------------------------------------- #
# Utilitarios
# --------------------------------------------------------------------------- #
def normalize(text: str) -> str:
    """minusculas, sem acento, '_' e espacos multiplos viram um espaco."""
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[\s_]+", " ", ascii_text.lower()).strip()


def safe_token(text: str, max_len: int = 40) -> str:
    token = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")
    if len(token) > max_len:
        token = token[: max_len - 7] + "-" + hashlib.md5(text.encode()).hexdigest()[:6]
    return token or "x"


def read_saved_html(path: Path) -> str:
    """HTML local: UTF-8 salvo pelo projeto, original iso-8859-1 ou ja corrompido (reparado)."""
    return TabnetFetcher.decode_saved(Path(path).read_bytes())


# --------------------------------------------------------------------------- #
# Catalogo (arquivos DEPARA_<KIND>_<FILTER_LABEL>.csv)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Option:
    filter_id: str
    label: str
    param_name: str
    text: str
    value_raw: str
    code: str

    @property
    def is_all(self) -> bool:
        return self.value_raw == ALL_CATEGORIES


@dataclass(frozen=True)
class FilterInfo:
    slug: str
    label: str
    filter_id: str


class DeParaCatalog:
    FILE_RE = re.compile(r"^DEPARA_([^_]+)_(.+)\.csv$", re.I)
    SELECTION_ID = re.compile(r"^S\d+$")

    def __init__(self, directory: str | Path):
        self.directory = Path(directory)
        if not self.directory.is_dir():
            raise SystemExit(f"Pasta de DEPARA não encontrada: {self.directory}\n"
                             "Rode antes scraper_pg_inicial.py e create_table_selecao.py.")
        self._files: dict[str, Path] = {}
        for path in sorted(self.directory.iterdir()):
            m = self.FILE_RE.match(path.name)
            if m and path.suffix.lower() == ".csv":
                self._files[m.group(2).upper()] = path
        self._cache: dict[str, list[Option]] = {}

    @staticmethod
    def _load(path: Path) -> list[Option]:
        """Le um DEPARA tolerando linhas incompletas (campos finais ausentes):
        recupera o 'code' a partir do value_raw ('texto|codigo|ref') e ignora, com
        aviso, as linhas que nao tem nem value_raw."""
        options: list[Option] = []
        problems: list[int] = []
        recovered: list[int] = []
        with open(path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for r in reader:
                value_raw = r.get("value_raw")
                text = r.get("text")
                if value_raw is None or text is None:
                    problems.append(reader.line_num)
                    continue
                code = r.get("code")
                if code is None:                       # linha cortada: deriva do value_raw
                    parts = value_raw.split("|")
                    code = parts[1] if len(parts) > 1 else ""
                    recovered.append(reader.line_num)
                options.append(Option(r.get("filter_id") or "", r.get("filter_label") or "",
                                      r.get("param_name") or "", text, value_raw, code))
        for lines, what in ((recovered, "recuperada(s) pelo value_raw"), (problems, "ignorada(s)")):
            if lines:
                shown = ", ".join(map(str, lines[:10])) + ("..." if len(lines) > 10 else "")
                print(f"AVISO: {path.name}: {len(lines)} linha(s) incompleta(s) {what} "
                      f"(linhas {shown}). Regere o arquivo com create_table_selecao.py.")
        return options

    def options(self, slug: str, include_all: bool = True) -> list[Option]:
        slug = slug.upper()
        if slug not in self._files:
            raise SystemExit(f"Arquivo DEPARA_*_{slug}.csv não encontrado em {self.directory}")
        if slug not in self._cache:
            self._cache[slug] = self._load(self._files[slug])
        opts = self._cache[slug]
        return opts if include_all else [o for o in opts if not o.is_all]

    def selection_filters(self) -> list[FilterInfo]:
        """Filtros de selecao (filter_id = S1, S2, ...) em ordem do formulario."""
        found = []
        for slug, path in self._files.items():
            with open(path, newline="", encoding="utf-8-sig") as f:
                first = next(csv.DictReader(f), None)
            if first and self.SELECTION_ID.match(first["filter_id"]):
                found.append(FilterInfo(slug, first["filter_label"], first["filter_id"]))
        return sorted(found, key=lambda i: int(i.filter_id[1:]))


# --------------------------------------------------------------------------- #
# Resolucao de textos digitados -> opcoes
# --------------------------------------------------------------------------- #
class OptionResolver:
    @staticmethod
    def one(options: list[Option], query: str) -> Option:
        q = normalize(query)
        exact = [o for o in options if normalize(o.text) == q]
        if exact:
            return exact[0]
        if query.strip().isdigit() and 1 <= int(query) <= len(options):
            return options[int(query) - 1]
        partial = [o for o in options if q and q in normalize(o.text)]
        if len(partial) == 1:
            return partial[0]
        hint = f" ({len(partial)} opções contêm esse texto)" if partial else ""
        raise ValueError(f"Opção inválida: '{query}'{hint}")

    @staticmethod
    def many(options: list[Option], spec: str) -> list[Option]:
        """Vazio = todas. Aceita:
            cod:35        -> pelo CODIGO do item (ex.: UF 35 = São Paulo)
            3 | 2-5       -> posicao / faixa de posicoes na lista exibida
            Acre | acr    -> texto exato ou parte do texto
        """
        if not spec.strip():
            return list(options)
        picked: list[Option] = []
        for token in (t.strip() for t in spec.split(",") if t.strip()):
            if token.lower().startswith("cod:"):
                code = token[4:].strip()
                found = [o for o in options
                         if code and code in (c.strip() for c in o.code.split(","))]
                if not found:
                    raise ValueError(f"Nenhum item com código '{code}'")
                picked.extend(found)
                continue
            q = normalize(token)
            exact = [o for o in options if normalize(o.text) == q]
            rng = re.fullmatch(r"(\d+)\s*-\s*(\d+)", token)
            if exact:
                found = exact[:1]
            elif rng:
                a, b = int(rng.group(1)), int(rng.group(2))
                found = options[max(a, 1) - 1:b]
            elif token.isdigit() and 1 <= int(token) <= len(options):
                found = [options[int(token) - 1]]
            else:
                found = [o for o in options if q in normalize(o.text)]
            if not found:
                raise ValueError(f"Nenhum item corresponde a '{token}'")
            picked.extend(found)
        return list(dict.fromkeys(picked))


def period_key(option: Option) -> tuple[int, str]:
    digits = re.sub(r"\D", "", option.text)
    return (int(digits) if digits else 0, option.text)


# --------------------------------------------------------------------------- #
# Formulario (HTML) -> payload do "Mostra"
# --------------------------------------------------------------------------- #
class TabnetForm:
    """Le o HTML da pagina principal: action do botao Mostra e valores padrao."""

    def __init__(self, html: str, page_url: str = DEFAULT_URL):
        self.soup = BeautifulSoup(html, "html.parser")
        self.action_url = self._find_action(html, page_url)
        self.defaults = self._collect_defaults()

    @staticmethod
    def _find_action(html: str, page_url: str) -> str:
        m = re.search(r"function\s+OnButton1\s*\(.*?action\s*=\s*\"([^\"]+)\"", html, re.S)
        return urljoin(page_url, m.group(1) if m else FALLBACK_ACTION)

    def _collect_defaults(self) -> list[tuple[str, str]]:
        pairs: list[tuple[str, str]] = []
        for el in self.soup.find_all(["input", "select"]):
            name = el.get("name")
            if not name or name.startswith("listahidden"):
                continue
            if el.name == "select":
                for opt in el.find_all("option"):
                    if opt.has_attr("selected"):
                        pairs.append((name, opt.get("value", "")))
                continue
            kind = (el.get("type") or "text").lower()
            if kind in ("button", "reset", "submit", "image", "file"):
                continue
            if kind in ("radio", "checkbox") and not el.has_attr("checked"):
                continue
            pairs.append((name, el.get("value", "")))
        return pairs

    def build_payload(self, overrides: dict[str, list[str]]) -> list[tuple[str, str]]:
        """Defaults do formulario, substituindo os campos em overrides (na mesma posicao)."""
        out: list[tuple[str, str]] = []
        done: set[str] = set()
        for name, value in self.defaults:
            if name in overrides:
                if name not in done:
                    out.extend((name, v) for v in overrides[name])
                    done.add(name)
            else:
                out.append((name, value))
        out.extend((n, v) for n, vals in overrides.items() if n not in done for v in vals)
        return out


# --------------------------------------------------------------------------- #
# Cliente HTTP
# --------------------------------------------------------------------------- #
class TabnetClient:
    """POST no 'Mostra' com timeouts separados, backoff exponencial e sessao nova a cada falha."""

    def __init__(self, action_url: str, referer: str = DEFAULT_URL,
                 connect_timeout: float = 20, read_timeout: float = 300,
                 retries: int = 4, backoff: float = 5, verify_ssl: bool = True):
        self.action_url = action_url
        self.referer = referer
        self.timeout = (connect_timeout, read_timeout)   # (conexao, leitura)
        self.retries = retries
        self.backoff = backoff
        self.verify_ssl = verify_ssl
        self.session = self._new_session()

    @staticmethod
    def _new_session() -> requests.Session:
        session = requests.Session()
        session.headers.update({"User-Agent": "Mozilla/5.0 (compatible; tabnet-scraper/1.0)"})
        return session

    @staticmethod
    def encode(pairs: list[tuple[str, str]]) -> str:
        # o TabNet espera application/x-www-form-urlencoded em iso-8859-1
        return urlencode(pairs, encoding="iso-8859-1", errors="replace")

    def post(self, pairs: list[tuple[str, str]]) -> str:
        body = self.encode(pairs).encode("ascii")
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Referer": self.referer}
        last_error: Exception | None = None
        for attempt in range(1, self.retries + 1):
            try:
                resp = self.session.post(self.action_url, data=body, headers=headers,
                                         timeout=self.timeout, verify=self.verify_ssl)
                resp.raise_for_status()
                return TabnetFetcher._decode(resp.content)
            except requests.RequestException as exc:
                last_error = exc
                self.session.close()
                self.session = self._new_session()          # descarta conexao possivelmente quebrada
                if attempt < self.retries:
                    wait = self.backoff * 2 ** (attempt - 1)  # 5s, 10s, 20s...
                    print(f"    tentativa {attempt}/{self.retries} falhou "
                          f"({type(exc).__name__}); nova tentativa em {wait:.0f}s")
                    time.sleep(wait)
        raise RuntimeError(f"Falha após {self.retries} tentativas: {last_error}")


# --------------------------------------------------------------------------- #
# Parser da tabela de resultado
# --------------------------------------------------------------------------- #
@dataclass
class ResultTable:
    header: list[str]
    rows: list[list[str]]


class _TableExtractor(HTMLParser):
    """Extrai tabelas tolerando <td>/<th>/<tr> sem fechamento (comum no TabNet)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables: list[dict] = []
        self._stack: list[dict] = []
        self._row: list[dict] | None = None
        self._cell: dict | None = None
        self._in_thead = False

    def _close_cell(self):
        if self._cell is not None and self._row is not None:
            self._cell["text"] = re.sub(r"\s+", " ", self._cell["text"].replace("\xa0", " ")).strip()
            self._row.append(self._cell)
        self._cell = None

    def _close_row(self):
        self._close_cell()
        if self._row is not None and self._stack:
            self._stack[-1]["rows"].append({"cells": self._row, "thead": self._in_thead})
        self._row = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "table":
            self._close_row()
            self._stack.append({"class": (a.get("class") or "").lower(), "rows": []})
        elif not self._stack:
            return
        elif tag == "thead":
            self._in_thead = True
        elif tag in ("tbody", "tfoot"):
            self._close_row()
            self._in_thead = False
        elif tag == "tr":
            self._close_row()
            self._row = []
        elif tag in ("td", "th"):
            self._close_cell()
            if self._row is None:
                self._row = []
            span = re.sub(r"\D", "", a.get("colspan") or "") or "1"
            self._cell = {"text": "", "span": int(span), "th": tag == "th"}
        elif tag == "br" and self._cell is not None:
            self._cell["text"] += " "

    def handle_endtag(self, tag):
        if not self._stack:
            return
        if tag == "tr":
            self._close_row()
        elif tag in ("td", "th"):
            self._close_cell()
        elif tag == "thead":
            self._close_row()
            self._in_thead = False
        elif tag == "table":
            self._close_row()
            self.tables.append(self._stack.pop())
            self._in_thead = False

    def handle_data(self, data):
        if self._cell is not None:
            self._cell["text"] += data


class GoogleChartParser:
    """Le os dados do bloco Google Charts da pagina de resultado do TabNet:

        data.addColumn('string','Imunobiológicos');  data.addColumn('number','2010/Jan'); ...
        data.addRows([ [" Total" ,{v: 35054.0 ,f: '35.054'} , ...] , [...] ]);

    Usa o valor numerico 'v' (sem separador de milhar), nao o texto formatado 'f'.
    """

    COLUMN_RE = re.compile(r"addColumn\(\s*(['\"])(.*?)\1\s*,\s*(['\"])(.*?)\3\s*\)", re.S)

    @classmethod
    def parse(cls, html: str) -> "ResultTable | None":
        columns = [m.group(4).strip() for m in cls.COLUMN_RE.finditer(html)]
        start = html.find("addRows(")
        if not columns or start < 0:
            return None
        rows = cls._rows(html, start + len("addRows("))
        width = len(columns)
        return ResultTable(columns, [(r + [""] * width)[:max(width, len(r))] for r in rows])

    @staticmethod
    def _number(text: str) -> str:
        try:
            value = float(text)
        except ValueError:
            return text.strip()
        return str(int(value)) if value.is_integer() else str(value)

    @classmethod
    def _cell(cls, raw: str) -> str:
        raw = raw.strip()
        if not raw or raw == "null":
            return ""
        if raw[0] in "\"'":
            inner = raw[1:-1] if len(raw) >= 2 else raw
            return inner.replace("\\'", "'").replace('\\"', '"').replace("\\\\", "\\").strip()
        if raw[0] == "{":
            v = re.search(r"\bv:\s*(-?[0-9.eE+]+|null)", raw)
            if v and v.group(1) != "null":
                return cls._number(v.group(1))
            f = re.search(r"\bf:\s*(['\"])(.*?)\1", raw, re.S)
            return f.group(2).strip() if f else ""
        return cls._number(raw)

    @classmethod
    def _rows(cls, text: str, pos: int) -> list[list[str]]:
        """Percorre o literal JS [[...],[...]] respeitando strings, chaves e colchetes."""
        rows: list[list[str]] = []
        cells: list[str] | None = None
        cell: list[str] = []
        depth = brace = 0
        quote = None
        escaped = False
        for ch in text[pos:]:
            if quote:
                cell.append(ch)
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == quote:
                    quote = None
                continue
            if ch in "\"'":
                quote = ch
                cell.append(ch)
            elif ch == "{":
                brace += 1
                cell.append(ch)
            elif ch == "}":
                brace -= 1
                cell.append(ch)
            elif ch == "[":
                depth += 1
                if depth == 2:
                    cells, cell = [], []
                elif depth > 2:
                    cell.append(ch)
            elif ch == "]":
                if depth == 2 and cells is not None:
                    if "".join(cell).strip() or cells:
                        cells.append(cls._cell("".join(cell)))
                    rows.append(cells)
                    cells, cell = None, []
                elif depth > 2:
                    cell.append(ch)
                depth -= 1
                if depth <= 0:
                    break
            elif ch == "," and depth == 2 and brace == 0 and cells is not None:
                cells.append(cls._cell("".join(cell)))
                cell = []
            elif depth >= 2:
                cell.append(ch)
        return rows


class ResultTableParser:
    """1o tenta o bloco Google Charts (formato real do TabNet BD); depois <table class=tabdados>."""

    @staticmethod
    def parse(html: str) -> ResultTable | None:
        chart_table = GoogleChartParser.parse(html)
        if chart_table is not None:
            return chart_table
        extractor = _TableExtractor()
        extractor.feed(html)
        extractor.close()
        # so a tabela de dados; a <table> de links "Copia para Excel/CSV" nao conta
        chosen = next((t for t in extractor.tables if t["rows"] and "tabdados" in t["class"]), None)
        if chosen is None:
            return None

        header_rows, data_rows = [], []
        for row in chosen["rows"]:
            cells = row["cells"]
            is_header = row["thead"] or (cells and all(c["th"] for c in cells) and not data_rows)
            expanded: list[str] = []
            for c in cells:
                expanded.extend([c["text"]] * c["span"] if is_header
                                else [c["text"]] + [""] * (c["span"] - 1))
            (header_rows if is_header else data_rows).append(expanded)

        if not header_rows and data_rows:
            header_rows = [data_rows.pop(0)]
        width = max((len(r) for r in header_rows + data_rows), default=0)
        pad = lambda r: r + [""] * (width - len(r))  # noqa: E731
        header = []
        for col in range(width):
            parts = []
            for r in map(pad, header_rows):
                if r[col] and r[col] not in parts:
                    parts.append(r[col])
            header.append(" | ".join(parts) or f"col_{col + 1}")
        return ResultTable(header, [pad(r) for r in data_rows])


class ResponseDiagnostics:
    """Resume uma resposta sem tabela, para entender o que o servidor devolveu."""

    @staticmethod
    def summary(html: str, snippet_len: int = 300) -> str:
        title = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
        title_text = re.sub(r"\s+", " ", title.group(1)).strip() if title else "(sem <title>)"
        no_scripts = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
        text = re.sub(r"\s+", " ", re.sub(r"(?s)<[^>]+>", " ", no_scripts)).strip()
        counts = {tag: len(re.findall(rf"<{tag}\b", html, re.I))
                  for tag in ("table", "tr", "td", "pre", "form", "a")}
        lines = [
            f"tamanho: {len(html)} caracteres",
            f"título: {title_text}",
            "tags: " + ", ".join(f"{k}={v}" for k, v in counts.items()),
            f"contém 'tabdados': {'tabdados' in html.lower()}",
            f"texto visível: {text[:snippet_len] or '(vazio)'}",
        ]
        return "\n".join("      " + line for line in lines)


# --------------------------------------------------------------------------- #
# Planejamento e persistencia
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class FilterSelection:
    label: str
    items: tuple[Option, ...]


@dataclass(frozen=True)
class Job:
    periodo: Option
    filtros: tuple[Option, ...]   # um item por FilterSelection, na mesma ordem


class JobPlanner:
    @staticmethod
    def plan(periods: list[Option], selections: list[FilterSelection]) -> list[Job]:
        """Periodo (crescente) e o laco externo; as selecoes rodam em cascata dentro dele."""
        jobs = []
        for periodo in periods:
            for combo in itertools.product(*(s.items for s in selections)):
                jobs.append(Job(periodo, tuple(combo)))
        return jobs


class ResultStore:
    """Organiza a saida em pastas:

        <out>/csv/LINHA-<x>/COLUNA-<y>/PERIODO-<z>/<AAAAMMDD_HHMMSS>__<FILTRO>-<ITEM>.csv
        <out>/html/...  (mesma estrutura, .html)

    O nome do arquivo leva a data/hora da busca e o NOME do item de cada filtro
    (ex.: UNIDADE_DA_FEDERACAO-ACRE), nao o codigo.
    """

    TS_FORMAT = "%Y%m%d_%H%M%S"

    def __init__(self, out_dir: str | Path):
        self.csv_root = Path(out_dir) / "csv"
        self.html_root = Path(out_dir) / "html"

    # -- nomes ---------------------------------------------------------------
    @staticmethod
    def _name_token(text: str, max_len: int = 40) -> str:
        token = FileNamer.slug(text)
        if len(token) > max_len:
            token = token[: max_len - 7] + "_" + hashlib.md5(text.encode()).hexdigest()[:6].upper()
        return token or "X"

    @classmethod
    def _filters_part(cls, job: Job) -> str:
        return "__".join(f"{FileNamer.slug(f.label)}-{cls._name_token(f.text)}" for f in job.filtros)

    @staticmethod
    def _subpath(linha: Option, coluna: Option, job: Job) -> Path:
        return (Path(f"LINHA-{FileNamer.slug(linha.text)}")
                / f"COLUNA-{FileNamer.slug(coluna.text)}"
                / f"PERIODO-{safe_token(job.periodo.text)}")

    def stem(self, job: Job, moment: datetime) -> str:
        part = self._filters_part(job)
        stamp = moment.strftime(self.TS_FORMAT)
        return f"{stamp}__{part}" if part else stamp

    # -- consulta ------------------------------------------------------------
    def find(self, root: Path, linha: Option, coluna: Option, job: Job, ext: str) -> list[Path]:
        """Arquivos desta combinacao em root (qualquer data/hora), do mais novo ao mais antigo."""
        folder = root / self._subpath(linha, coluna, job)
        if not folder.is_dir():
            return []
        part = self._filters_part(job)
        suffix = re.escape(f"__{part}") if part else ""
        pattern = re.compile(rf"^\d{{8}}_\d{{6}}{suffix}\.{ext}$")
        return sorted((f for f in folder.iterdir() if pattern.match(f.name)), reverse=True)

    def already_done(self, linha: Option, coluna: Option, job: Job) -> bool:
        """Busca ja feita = existem o CSV e o HTML desta combinacao (qualquer data/hora)."""
        return (bool(self.find(self.csv_root, linha, coluna, job, "csv"))
                and bool(self.find(self.html_root, linha, coluna, job, "html")))

    # -- gravacao ------------------------------------------------------------
    def save_html(self, linha: Option, coluna: Option, job: Job, stem: str, html: str) -> Path:
        folder = self.html_root / self._subpath(linha, coluna, job)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{stem}.html"
        path.write_text(html, encoding="utf-8")
        return path

    def save_csv(self, linha: Option, coluna: Option, job: Job, stem: str,
                 table: ResultTable) -> Path:
        folder = self.csv_root / self._subpath(linha, coluna, job)
        folder.mkdir(parents=True, exist_ok=True)
        meta_header = ["periodo"] + [f"filtro_{FileNamer.slug(f.label).lower()}" for f in job.filtros]
        meta = [job.periodo.text] + [f.text for f in job.filtros]
        path = folder / f"{stem}.csv"
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(meta_header + table.header)
            for row in table.rows:
                w.writerow(meta + row)
        return path


# --------------------------------------------------------------------------- #
# Execucao
# --------------------------------------------------------------------------- #
class ScraperRunner:
    def __init__(self, form: TabnetForm, client: TabnetClient, store: ResultStore,
                 linha: Option, coluna: Option, delay: float = 2.0,
                 overwrite: bool = False, cooldown: float = 60.0, max_errors: int = 5):
        self.form, self.client, self.store = form, client, store
        self.linha, self.coluna = linha, coluna
        self.delay, self.overwrite = delay, overwrite
        self.cooldown, self.max_errors = cooldown, max_errors
        self.failed: list[str] = []

    def payload_for(self, job: Job) -> list[tuple[str, str]]:
        overrides: dict[str, list[str]] = {
            self.linha.param_name: [self.linha.value_raw],
            self.coluna.param_name: [self.coluna.value_raw],
            job.periodo.param_name: [job.periodo.value_raw],
        }
        for item in job.filtros:
            overrides[item.param_name] = [item.value_raw]
        return self.form.build_payload(overrides)

    def run(self, jobs: list[Job]) -> dict[str, int]:
        stats = {"ok": 0, "vazios": 0, "ignorados": 0, "sem_tabela": 0, "erros": 0}
        consecutive_errors = 0
        for i, job in enumerate(jobs, 1):
            tag = f"[{i}/{len(jobs)}] {job.periodo.text} " + " ".join(f.text for f in job.filtros)
            if not self.overwrite and self.store.already_done(self.linha, self.coluna, job):
                print(f"{tag} -> já existe, ignorado")
                stats["ignorados"] += 1
                continue
            stem = self.store.stem(job, datetime.now())   # data/hora da busca
            try:
                html = self.client.post(self.payload_for(job))
            except RuntimeError as exc:
                print(f"{tag} -> ERRO: {exc}")
                stats["erros"] += 1
                self.failed.append(tag)
                consecutive_errors += 1
                if consecutive_errors >= self.max_errors:
                    print(f"\nInterrompido: {consecutive_errors} falhas seguidas "
                          "(servidor indisponível ou limitando acessos). "
                          "Rode o mesmo comando depois: o que já foi baixado é pulado.")
                    break
                if i < len(jobs):
                    print(f"    aguardando {self.cooldown:.0f}s para o servidor se recuperar...")
                    time.sleep(self.cooldown)
                continue
            consecutive_errors = 0
            self.store.save_html(self.linha, self.coluna, job, stem, html)
            table = ResultTableParser.parse(html)
            if table is None:
                print(f"{tag} -> sem tabela de dados (HTML salvo para análise)")
                print(ResponseDiagnostics.summary(html))
                stats["sem_tabela"] += 1
            else:
                self.store.save_csv(self.linha, self.coluna, job, stem, table)
                if table.rows:
                    print(f"{tag} -> {len(table.rows)} linhas")
                    stats["ok"] += 1
                else:
                    print(f"{tag} -> consulta válida, sem registros (CSV só com cabeçalho)")
                    stats["vazios"] += 1
            if i < len(jobs):
                time.sleep(self.delay)
        return stats


# --------------------------------------------------------------------------- #
# Interacao (CLI)
# --------------------------------------------------------------------------- #
class Prompter:
    LIST_LIMIT = 60

    @classmethod
    def show(cls, options: list[Option], show_code: bool = False) -> None:
        shown = options if len(options) <= cls.LIST_LIMIT else options[:10]
        for n, o in enumerate(shown, 1):
            suffix = f"  [cod: {o.code}]" if show_code else ""
            print(f"  {n:>3}. {o.text}{suffix}")
        if len(shown) < len(options):
            print(f"  ... ({len(options)} itens; digite posições, faixas 'a-b', parte do nome ou cod:<código>)")

    @classmethod
    def choose_one(cls, title: str, options: list[Option]) -> Option:
        print(f"\n{title}")
        cls.show(options)
        while True:
            try:
                return OptionResolver.one(options, input("> ").strip())
            except ValueError as exc:
                print(f"  {exc}")

    @classmethod
    def choose_many(cls, title: str, options: list[Option]) -> list[Option]:
        print(f"\n{title}")
        cls.show(options, show_code=True)
        while True:
            try:
                return OptionResolver.many(
                    options, input("Itens (Enter = todos | posições, nomes ou cod:<código>, separados por vírgula) > "))
            except ValueError as exc:
                print(f"  {exc}")

    @staticmethod
    def yes_no(question: str) -> bool:
        return input(f"{question} [s/N] ").strip().lower() in ("s", "sim", "y", "yes")


def pick(arg: str | None, title: str, options: list[Option]) -> Option:
    if arg is not None:
        try:
            return OptionResolver.one(options, arg)
        except ValueError as exc:
            raise SystemExit(f"{title}: {exc}")
    return Prompter.choose_one(title, options)


def resolve_filters_from_args(specs: list[str], catalog: DeParaCatalog) -> list[FilterSelection]:
    infos = catalog.selection_filters()
    selections = []
    for spec in specs:
        label, _, items_spec = spec.partition("=")
        by_name = [Option(i.filter_id, i.label, "", i.label, i.slug, i.slug) for i in infos]
        try:
            info_opt = OptionResolver.one(by_name, label)
            items = OptionResolver.many(catalog.options(info_opt.code, include_all=False), items_spec)
        except ValueError as exc:
            raise SystemExit(f"--filtro '{spec}': {exc}")
        selections.append(FilterSelection(info_opt.text, tuple(items)))
    return selections


def prompt_filters(catalog: DeParaCatalog) -> list[FilterSelection]:
    available = [Option(i.filter_id, i.label, "", i.label, i.slug, i.slug)
                 for i in catalog.selection_filters()]
    selections: list[FilterSelection] = []
    question = "Algum filtro específico?"
    while available and Prompter.yes_no(question):
        chosen = Prompter.choose_one("Qual filtro? (executado em lista, em cascata)", available)
        items = Prompter.choose_many(
            f"Itens de '{chosen.text}'", catalog.options(chosen.code, include_all=False))
        selections.append(FilterSelection(chosen.text, tuple(items)))
        available = [o for o in available if o.code != chosen.code]
        question = "Mais algum filtro específico?"
    return selections


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Scraper TabNet PNI - botão 'Mostra' em loop")
    ap.add_argument("--linha", help="texto ou número da opção de Linha")
    ap.add_argument("--coluna", help="texto ou número da opção de Coluna")
    ap.add_argument("--periodo", help="período inicial (executa em ordem crescente a partir dele)")
    ap.add_argument("--periodo-fim", help="período final (padrão: último disponível)")
    ap.add_argument("--filtro", action="append",
                    help="'Filtro', 'Filtro=Acre,São Paulo' ou 'Filtro=cod:12,cod:35' "
                         "(repetível; ordem = cascata)")
    ap.add_argument("--html", default=DEFAULT_HTML, help="pagina_principal.html")
    ap.add_argument("--depara-dir", default=DEFAULT_DEPARA_DIR)
    ap.add_argument("--out", default=DEFAULT_OUT,
                    help="pasta de saída (csv/ e html/ > LINHA > COLUNA > PERIODO)")
    ap.add_argument("--delay", type=float, default=2.0, help="segundos entre requisições")
    ap.add_argument("--connect-timeout", type=float, default=20, help="timeout de conexão (s)")
    ap.add_argument("--read-timeout", type=float, default=300, help="timeout de leitura da resposta (s)")
    ap.add_argument("--retries", type=int, default=4, help="tentativas por requisição")
    ap.add_argument("--backoff", type=float, default=5, help="espera inicial entre tentativas (s), dobra a cada falha")
    ap.add_argument("--cooldown", type=float, default=60, help="pausa (s) após uma requisição que falhou de vez")
    ap.add_argument("--max-errors", type=int, default=5, help="interrompe após N falhas seguidas")
    ap.add_argument("--action-url", help="sobrescreve a URL do POST (debug)")
    ap.add_argument("--overwrite", action="store_true",
                    help="refaz buscas já existentes (gera novo arquivo com nova data/hora)")
    ap.add_argument("--yes", action="store_true", help="não pede confirmação")
    ap.add_argument("--dry-run", action="store_true", help="mostra o plano e o 1º payload, sem requisições")
    ap.add_argument("--no-verify", action="store_true", help="desabilita verificação SSL")
    return ap.parse_args()


def main() -> None:
    args = parse_args()
    html_path = Path(args.html)
    if not html_path.is_file():
        raise SystemExit(f"HTML não encontrado: {html_path}. Rode antes scraper_pg_inicial.py.")

    catalog = DeParaCatalog(args.depara_dir)
    form = TabnetForm(read_saved_html(html_path))

    linha = pick(args.linha, "Que tipo de dado em LINHA você quer?", catalog.options(SLUG_LINHA))
    coluna = pick(args.coluna, "Que tipo de dado em COLUNA você quer?", catalog.options(SLUG_COLUNA))
    periods = sorted(catalog.options(SLUG_PERIODO), key=period_key)
    start = pick(args.periodo, "Qual PERÍODO inicial? (execução em ordem crescente)", periods)
    end = pick(args.periodo_fim, "", periods) if args.periodo_fim else periods[-1]
    run_periods = [p for p in periods if period_key(start) <= period_key(p) <= period_key(end)]

    interactive = not (args.linha and args.coluna and args.periodo)
    if args.filtro:
        selections = resolve_filters_from_args(args.filtro, catalog)
    elif interactive:
        selections = prompt_filters(catalog)
    else:
        selections = []

    jobs = JobPlanner.plan(run_periods, selections)
    print(f"\nLinha: {linha.text} | Coluna: {coluna.text} | "
          f"Períodos: {run_periods[0].text}..{run_periods[-1].text} ({len(run_periods)})")
    for s in selections:
        print(f"Filtro: {s.label} ({len(s.items)} itens)")
    print(f"Total de requisições: {len(jobs)}")

    action_url = args.action_url or form.action_url
    client = TabnetClient(action_url, connect_timeout=args.connect_timeout,
                          read_timeout=args.read_timeout, retries=args.retries,
                          backoff=args.backoff, verify_ssl=not args.no_verify)
    runner = ScraperRunner(form, client, ResultStore(args.out), linha, coluna,
                           delay=args.delay, overwrite=args.overwrite,
                           cooldown=args.cooldown, max_errors=args.max_errors)

    if args.dry_run:
        print(f"POST {action_url}")
        print(TabnetClient.encode(runner.payload_for(jobs[0])).replace("&", "\n  &"))
        return
    if interactive and not args.yes and len(jobs) > 1 and not Prompter.yes_no("Continuar?"):
        raise SystemExit("Cancelado.")

    stats = runner.run(jobs)
    print(f"\nConcluído: {stats}  | saída em {Path(args.out).resolve()}")
    if runner.failed:
        print("Falharam (rode o mesmo comando para refazer só estas):")
        for tag in runner.failed:
            print(f"  {tag}")
    if stats["erros"] or stats["sem_tabela"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
