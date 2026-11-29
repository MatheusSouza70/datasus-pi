"""
Scraper dos filtros do TabNet/DATASUS (PNI - Doses Aplicadas - Brasil).

Fluxo:
    1) TabnetFetcher   -> baixa (ou le de arquivo) o HTML da pagina principal
    2) TabnetParser    -> extrai grupos de filtros e suas opcoes (de/para)
    3) Repositorios    -> salvam em CSV e/ou SQLite
    4) DeParaIndex     -> consulta rapida codigo <-> descricao

Uso:
    python scraper_pg_inicial.py --url                      # baixa da internet
    python scraper_pg_inicial.py --html page-1_1.html       # usa HTML ja salvo
    python scraper_pg_inicial.py --html page-1_1.html --out data/pg_inicial --format csv sqlite

Dependencias: requests, beautifulsoup4
"""
from __future__ import annotations

import argparse
import csv
import re
import sqlite3
from abc import ABC, abstractmethod
from dataclasses import astuple, dataclass, field, fields
from pathlib import Path
from typing import Iterable

import requests
from bs4 import BeautifulSoup

DEFAULT_URL = "https://tabnet.datasus.gov.br/cgi/dhdat.exe?bd_pni/dpnibr.def"
ALL_CATEGORIES = "TODAS_AS_CATEGORIAS__"


# --------------------------------------------------------------------------- #
# Modelos
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class FilterOption:
    """Uma <option> de um filtro.

    O atributo value do TabNet segue o padrao  'texto|codigo|ref[|extra...]'.
    Ex.: 'Acre|12|2'  |  '2022|2022|4'  |  'Doses_aplicadas|QT_DOSE'
    """
    filter_id: str      # ex.: S1, S2, L, C, I, A
    filter_label: str   # texto do <label>, ex.: 'Região'
    param_name: str     # atributo name do <select>, ex.: 'SRegião' (usado no POST)
    kind: str           # selecao | linha | coluna | medida | periodo
    position: int       # ordem da opcao dentro do select
    text: str           # texto visivel da opcao
    value_raw: str      # value original
    code: str           # 2o campo do value
    ref: str            # 3o campo do value
    extra: str          # demais campos (ex.: caminho .cnv em Linha/Coluna)
    is_all: bool        # True se for 'Todas as categorias'


@dataclass
class FilterGroup:
    """Um <select> completo com suas opcoes."""
    filter_id: str
    label: str
    param_name: str
    kind: str
    multiple: bool
    options: list[FilterOption] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# 1) Coleta do HTML
# --------------------------------------------------------------------------- #
class TabnetFetcher:
    """Obtem o HTML da pagina principal, da web ou de arquivo local."""

    HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; tabnet-scraper/1.0)"}

    def __init__(self, url: str = DEFAULT_URL, timeout: int = 60, verify_ssl: bool = True):
        self.url = url
        self.timeout = timeout
        self.verify_ssl = verify_ssl

    @staticmethod
    def _decode(raw: bytes) -> str:
        """Decodifica respeitando o charset declarado (TabNet usa iso-8859-1)."""
        head = raw[:2000].decode("ascii", errors="ignore")
        m = re.search(r"charset=([\w-]+)", head, re.I)
        encoding = m.group(1) if m else "iso-8859-1"
        return raw.decode(encoding, errors="replace")

    def fetch(self) -> str:
        resp = requests.get(self.url, headers=self.HEADERS,
                            timeout=self.timeout, verify=self.verify_ssl)
        resp.raise_for_status()
        return self._decode(resp.content)

    MOJIBAKE_RE = re.compile("[\u00c3\u00c2][\u0080-\u00bf]")   # 'Ã£', 'Ã§', 'Â ' ... = UTF-8 lido como latin-1

    @classmethod
    def repair_mojibake(cls, text: str) -> str:
        """Desfaz UTF-8 lido como latin-1 ('RegiÃ£o' -> 'Região'). Sem marcas de erro, devolve igual."""
        if not cls.MOJIBAKE_RE.search(text):
            return text
        try:
            return text.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return text

    @classmethod
    def decode_saved(cls, raw: bytes) -> str:
        """Le HTML local de qualquer origem:
          - salvo por este projeto (UTF-8, mas com <meta charset=iso-8859-1> dentro);
          - original do site (iso-8859-1);
          - arquivo ja corrompido por dupla codificacao (reparado automaticamente)."""
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = cls._decode(raw)
        return cls.repair_mojibake(text)

    def from_file(self, path: str | Path) -> str:
        return self.decode_saved(Path(path).read_bytes())

    @staticmethod
    def save_html(html: str, path: str | Path) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(html, encoding="utf-8")
        return path


# --------------------------------------------------------------------------- #
# 2) Parser
# --------------------------------------------------------------------------- #
class TabnetParser:
    """Extrai os filtros do HTML do TabNet."""

    SELECTION_ID = re.compile(r"^S\d+$")  # S1, S2 ... (ignora listahiddenN)
    SPECIAL_IDS = {"L": "linha", "C": "coluna", "I": "medida", "A": "periodo"}

    def __init__(self, html: str):
        self.soup = BeautifulSoup(html, "html.parser")

    # -- helpers ------------------------------------------------------------
    @staticmethod
    def _clean(text: str) -> str:
        return re.sub(r"\s+", " ", text).strip()

    def _kind_of(self, select_id: str) -> str | None:
        if self.SELECTION_ID.match(select_id):
            return "selecao"
        return self.SPECIAL_IDS.get(select_id)

    def _label_of(self, select) -> str:
        label = self.soup.find("label", attrs={"for": select["id"]})
        if label and self._clean(label.get_text()):
            return self._clean(label.get_text())
        return select.get("name", "").lstrip("S")  # fallback

    @staticmethod
    def _option_text(option) -> str:
        # <option> nao e fechada no HTML do TabNet; html.parser aninha as
        # seguintes dentro dela, entao lemos apenas o texto direto do no.
        return "".join(option.find_all(string=True, recursive=False))

    def _build_option(self, group: FilterGroup, pos: int, option) -> FilterOption:
        value = option.get("value", "")
        parts = value.split("|")
        text = self._clean(self._option_text(option))
        return FilterOption(
            filter_id=group.filter_id,
            filter_label=group.label,
            param_name=group.param_name,
            kind=group.kind,
            position=pos,
            text=text,
            value_raw=value,
            code=parts[1] if len(parts) > 1 else "",
            ref=parts[2] if len(parts) > 2 else "",
            extra="|".join(parts[3:]) if len(parts) > 3 else "",
            is_all=value == ALL_CATEGORIES,
        )

    # -- API publica --------------------------------------------------------
    def parse(self) -> list[FilterGroup]:
        groups: list[FilterGroup] = []
        for select in self.soup.find_all("select", id=True):
            kind = self._kind_of(select["id"])
            if kind is None:
                continue
            group = FilterGroup(
                filter_id=select["id"],
                label=self._label_of(select),
                param_name=select.get("name", ""),
                kind=kind,
                multiple=select.has_attr("multiple"),
            )
            for pos, opt in enumerate(select.find_all("option")):
                group.options.append(self._build_option(group, pos, opt))
            groups.append(group)
        return groups


# --------------------------------------------------------------------------- #
# 3) Persistencia
# --------------------------------------------------------------------------- #
class Repository(ABC):
    @abstractmethod
    def save(self, groups: list[FilterGroup]) -> Path: ...

    @staticmethod
    def _flatten(groups: Iterable[FilterGroup]) -> list[FilterOption]:
        return [opt for g in groups for opt in g.options]


class CsvRepository(Repository):
    """Gera filtros.csv (grupos) e opcoes.csv (de/para)."""

    def __init__(self, out_dir: str | Path):
        self.out_dir = Path(out_dir)

    def save(self, groups: list[FilterGroup]) -> Path:
        self.out_dir.mkdir(parents=True, exist_ok=True)

        with open(self.out_dir / "filtros.csv", "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["filter_id", "label", "param_name", "kind", "multiple", "qtd_opcoes"])
            for g in groups:
                w.writerow([g.filter_id, g.label, g.param_name, g.kind,
                            int(g.multiple), len(g.options)])

        names = [f.name for f in fields(FilterOption)]
        with open(self.out_dir / "opcoes.csv", "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(names)
            for opt in self._flatten(groups):
                w.writerow(astuple(opt))
        return self.out_dir


class SqliteRepository(Repository):
    """Gera um banco SQLite com as tabelas filters e filter_options."""

    SCHEMA = """
    DROP TABLE IF EXISTS filter_options;
    DROP TABLE IF EXISTS filters;
    CREATE TABLE filters (
        filter_id   TEXT PRIMARY KEY,
        label       TEXT NOT NULL,
        param_name  TEXT,
        kind        TEXT,
        multiple    INTEGER
    );
    CREATE TABLE filter_options (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        filter_id    TEXT NOT NULL REFERENCES filters(filter_id),
        position     INTEGER,
        text         TEXT,
        value_raw    TEXT,
        code         TEXT,
        ref          TEXT,
        extra        TEXT,
        is_all       INTEGER
    );
    CREATE INDEX idx_opt_filter_code ON filter_options(filter_id, code);
    """

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)

    def save(self, groups: list[FilterGroup]) -> Path:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.db_path) as conn:
            conn.executescript(self.SCHEMA)
            conn.executemany(
                "INSERT INTO filters VALUES (?,?,?,?,?)",
                [(g.filter_id, g.label, g.param_name, g.kind, int(g.multiple)) for g in groups],
            )
            conn.executemany(
                "INSERT INTO filter_options "
                "(filter_id, position, text, value_raw, code, ref, extra, is_all) "
                "VALUES (?,?,?,?,?,?,?,?)",
                [(o.filter_id, o.position, o.text, o.value_raw, o.code,
                  o.ref, o.extra, int(o.is_all)) for o in self._flatten(groups)],
            )
        return self.db_path


# --------------------------------------------------------------------------- #
# 4) De/para em memoria
# --------------------------------------------------------------------------- #
class DeParaIndex:
    """Consulta codigo <-> descricao por nome do filtro (label)."""

    def __init__(self, groups: list[FilterGroup]):
        self._by_label: dict[str, FilterGroup] = {g.label: g for g in groups}

    def labels(self) -> list[str]:
        return list(self._by_label)

    def mapping(self, label: str) -> dict[str, str]:
        """codigo -> descricao. Codigos compostos do TabNet (ex.:
        '355030,358001-358058') sao indexados tambem por cada token simples."""
        group = self._by_label[label]
        out: dict[str, str] = {}
        for o in group.options:
            if o.is_all or not o.code:
                continue
            out[o.code] = o.text
            for token in (t.strip() for t in o.code.split(",")):
                if token and "-" not in token:
                    out.setdefault(token, o.text)
        return out

    def translate(self, label: str, code: str) -> str | None:
        return self.mapping(label).get(str(code))

    def reverse(self, label: str) -> dict[str, list[str]]:
        """descricao -> lista de codigos (filtros de grupo repetem o texto
        para cada municipio que pertence a ele)."""
        out: dict[str, list[str]] = {}
        for code, text in self.mapping(label).items():
            out.setdefault(text, []).append(code)
        return out


# --------------------------------------------------------------------------- #
# Pipeline / CLI
# --------------------------------------------------------------------------- #
class ScrapingPipeline:
    def __init__(self, fetcher: TabnetFetcher, repositories: list[Repository]):
        self.fetcher = fetcher
        self.repositories = repositories

    def run(self, html_file: str | Path | None = None,
            save_html_to: str | Path | None = None) -> list[FilterGroup]:
        html = self.fetcher.from_file(html_file) if html_file else self.fetcher.fetch()
        if save_html_to:
            self.fetcher.save_html(html, save_html_to)
        groups = TabnetParser(html).parse()
        for repo in self.repositories:
            repo.save(groups)
        return groups


def main() -> None:
    ap = argparse.ArgumentParser(description="Scraper de filtros do TabNet (PNI)")
    ap.add_argument("--url", default=DEFAULT_URL, help="URL da pagina principal")
    ap.add_argument("--html", help="usa um HTML local em vez de baixar")
    ap.add_argument("--out", default="data/pg_inicial",
                    help="pasta base (gera csv/, html/ e sqlite/ dentro dela)")
    ap.add_argument("--format", nargs="+", choices=["csv", "sqlite"], default=["csv", "sqlite"])
    ap.add_argument("--no-verify", action="store_true", help="desabilita verificacao SSL")
    args = ap.parse_args()

    out = Path(args.out)
    repos: list[Repository] = []
    if "csv" in args.format:
        repos.append(CsvRepository(out / "csv"))
    if "sqlite" in args.format:
        repos.append(SqliteRepository(out / "sqlite" / "tabnet_filtros.db"))

    fetcher = TabnetFetcher(args.url, verify_ssl=not args.no_verify)
    groups = ScrapingPipeline(fetcher, repos).run(
        html_file=args.html, save_html_to=out / "html" / "pagina_principal.html")

    print(f"{len(groups)} filtros extraidos:")
    for g in groups:
        print(f"  [{g.filter_id:>3}] {g.label:<35} {len(g.options):>5} opcoes")


if __name__ == "__main__":
    main()
