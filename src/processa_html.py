"""
Gera os CSVs a partir dos HTMLs ja baixados em <out>/html/, SEM fazer requisicoes.

Autonomo: depende so da biblioteca padrao (nao importa outros scripts do projeto).

Os dados do TabNet BD ficam na funcao JavaScript drawTable() (Google Charts):
    data.addColumn('string','Imunobiológicos');  data.addColumn('number','2010/Jan'); ...
    data.addRows([ [" Total" ,{v: 35054.0 ,f: '35.054'} , ...] , [...] ]);

Para cada <out>/html/.../<nome>.html cria <out>/csv/.../<nome>.csv (mesma estrutura).
Colunas de contexto (periodo, filtro_*) vem do cabecalho da pagina:
    "<b>Unidade da Federação:</b> Acre"   "<b>Ano:</b> 2010"

Checagem de integridade: o numero de celulas numericas lidas ({v: ...}) precisa ser
igual ao numero de ocorrencias de '{v:' na funcao. Se nao for, o arquivo NAO vira CSV
e o motivo e mostrado (evita CSV vazio ou incompleto sem aviso).

Arquivos sem dados: ao final o script LISTA todos (com o motivo provavel e a busca a que
correspondem) e grava <out>/relatorio_sem_dados.csv. Com --mover-sem-dados eles sao
movidos para <out>/html_sem_dados/ -- assim o scraper passa a trata-los como faltantes
e baixa de novo ao rodar o mesmo comando.

"ignorados" = o CSV daquele HTML ja existe (nada a fazer).

Uso:
    python processa_html.py
    python processa_html.py --out data/dados --overwrite
    python processa_html.py --mover-sem-dados
"""
from __future__ import annotations

import argparse
import csv
import html as html_lib
import re
import shutil
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path

DEFAULT_OUT = "data/dados"


def slug(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^A-Z0-9]+", "_", ascii_text.upper()).strip("_")


# --------------------------------------------------------------------------- #
# Leitura da funcao drawTable()
# --------------------------------------------------------------------------- #
@dataclass
class ChartData:
    header: list[str]
    rows: list[list[str]]
    numeric_cells_read: int       # celulas {v: ...} lidas
    numeric_cells_expected: int   # ocorrencias de '{v:' no HTML da funcao


class DrawTableParser:
    COLUMN_RE = re.compile(r"addColumn\(\s*(['\"])(.*?)\1\s*,\s*(['\"])(.*?)\3\s*\)", re.S)

    def __init__(self, page: str):
        start = page.find("function drawTable")
        self.region = page[start:] if start >= 0 else page   # sem a funcao: tenta a pagina toda
        self._dict_cells = 0

    def parse(self) -> ChartData | None:
        columns = [m.group(4).strip() for m in self.COLUMN_RE.finditer(self.region)]
        positions = [m.end() for m in re.finditer(r"addRows\(", self.region)]
        if not columns or not positions:
            return None
        rows: list[list[str]] = []
        for pos in positions:
            rows.extend(self._rows(self.region, pos))
        width = len(columns)
        rows = [r + [""] * (width - len(r)) for r in rows]   # completa linhas curtas
        return ChartData(columns, rows, self._dict_cells, self.region.count("{v:"))

    @staticmethod
    def _number(text: str) -> str:
        try:
            value = float(text)
        except ValueError:
            return text.strip()
        return str(int(value)) if value.is_integer() else str(value)

    def _cell(self, raw: str) -> str:
        raw = raw.strip()
        if not raw or raw == "null":
            return ""
        if raw[0] in "\"'":
            inner = raw[1:-1] if len(raw) >= 2 else raw
            return inner.replace("\\'", "'").replace('\\"', '"').replace("\\\\", "\\").strip()
        if raw[0] == "{":
            v = re.search(r"\bv:\s*(-?[0-9.eE+]+|null)", raw)
            if v:
                self._dict_cells += 1
                return "" if v.group(1) == "null" else self._number(v.group(1))
            f = re.search(r"\bf:\s*(['\"])(.*?)\1", raw, re.S)
            return f.group(2).strip() if f else ""
        return self._number(raw)

    def _rows(self, text: str, pos: int) -> list[list[str]]:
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
                        cells.append(self._cell("".join(cell)))
                    rows.append(cells)
                    cells, cell = None, []
                elif depth > 2:
                    cell.append(ch)
                depth -= 1
                if depth <= 0:
                    break
            elif ch == "," and depth == 2 and brace == 0 and cells is not None:
                cells.append(self._cell("".join(cell)))
                cell = []
            elif depth >= 2:
                cell.append(ch)
        return rows


# --------------------------------------------------------------------------- #
# Metadados do cabecalho da pagina
# --------------------------------------------------------------------------- #
class MetadataExtractor:
    PAIR_RE = re.compile(r"<b>\s*([^<]+?)\s*:\s*</b>\s*([^<]*)", re.I)
    PERIOD_LABELS = {"ano"}

    @classmethod
    def extract(cls, page: str) -> tuple[list[str], list[str]]:
        start = page.find("<h3")
        end = page.find("<!--", start if start >= 0 else 0)
        region = page[start:end] if start >= 0 and end > start else ""
        period: str | None = None
        others: list[tuple[str, str]] = []
        for label, value in cls.PAIR_RE.findall(region):
            label = html_lib.unescape(label).strip()
            value = re.sub(r"\s+", " ", html_lib.unescape(value)).strip()
            if label.lower() in cls.PERIOD_LABELS:
                period = value
            else:
                others.append((label, value))
        headers, values = [], []
        if period is not None:
            headers.append("periodo")
            values.append(period)
        for label, value in others:
            headers.append(f"filtro_{slug(label).lower()}")
            values.append(value)
        return headers, values


# --------------------------------------------------------------------------- #
# Processamento
# --------------------------------------------------------------------------- #
class Processor:
    MAX_DIAGNOSTICS = 3

    def __init__(self, out_dir: str | Path, overwrite: bool = False):
        self.out_dir = Path(out_dir)
        self.html_root = self.out_dir / "html"
        self.csv_root = self.out_dir / "csv"
        self.overwrite = overwrite
        self.problems: list[dict] = []     # arquivos sem dados / inconsistentes

    def csv_path_for(self, html_path: Path) -> Path:
        return self.csv_root / html_path.relative_to(self.html_root).with_suffix(".csv")

    @staticmethod
    def write_csv(path: Path, meta_h: list[str], meta_v: list[str], data: ChartData) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(meta_h + data.header)
            for row in data.rows:
                w.writerow(meta_v + row)

    @staticmethod
    def _visible_text(page: str) -> str:
        no_scripts = re.sub(r"(?is)<(script|style).*?</\1>", " ", page)
        text = re.sub(r"(?s)<[^>]+>", " ", no_scripts)
        return re.sub(r"\s+", " ", html_lib.unescape(text)).strip()

    @staticmethod
    def _reason(page: str, kind: str) -> str:
        if len(page.strip()) < 500:
            return "arquivo vazio ou muito pequeno (download interrompido?)"
        if "</html>" not in page.lower():
            return "HTML cortado: falta </html> no final (download incompleto)"
        if "drawTable" not in page:
            return "sem função drawTable (página de erro ou outro formato)"
        if kind == "INCONSISTENTE":
            return "dados presentes, mas nem todos os valores puderam ser lidos"
        return "drawTable sem addColumn/addRows"

    def _register(self, kind: str, rel: Path, page: str, size: int) -> None:
        headers, values = MetadataExtractor.extract(page)
        self.problems.append({
            "tipo": kind,
            "arquivo": str(rel),
            "tamanho_bytes": size,
            "motivo": self._reason(page, kind),
            "busca": "; ".join(f"{h}={v}" for h, v in zip(headers, values)),
            "trecho_texto": self._visible_text(page)[:200],
        })

    def run(self) -> dict[str, int]:
        if not self.html_root.is_dir():
            raise SystemExit(f"Pasta de HTMLs não encontrada: {self.html_root}")
        stats = {"gerados": 0, "vazios": 0, "ignorados": 0, "sem_dados": 0, "inconsistentes": 0}
        files = sorted(self.html_root.rglob("*.html"))
        for i, path in enumerate(files, 1):
            rel = path.relative_to(self.html_root)
            target = self.csv_path_for(path)
            if target.exists() and not self.overwrite:
                stats["ignorados"] += 1
                continue
            page = path.read_text(encoding="utf-8", errors="replace")
            data = DrawTableParser(page).parse()
            if data is None:
                self._register("SEM_DADOS", rel, page, path.stat().st_size)
                stats["sem_dados"] += 1
                continue
            if data.numeric_cells_read != data.numeric_cells_expected:
                self._register("INCONSISTENTE", rel, page, path.stat().st_size)
                stats["inconsistentes"] += 1
                continue
            meta_h, meta_v = MetadataExtractor.extract(page)
            self.write_csv(target, meta_h, meta_v, data)
            if data.rows:
                stats["gerados"] += 1
            else:
                print(f"[{i}/{len(files)}] consulta sem registros (só cabeçalho): {rel}")
                stats["vazios"] += 1
        return stats


    REPORT_FIELDS = ["tipo", "arquivo", "tamanho_bytes", "motivo", "busca", "trecho_texto"]

    def write_report(self) -> Path:
        path = self.out_dir / "relatorio_sem_dados.csv"
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=self.REPORT_FIELDS)
            w.writeheader()
            w.writerows(self.problems)
        return path

    def print_problems(self) -> None:
        print(f"\nARQUIVOS SEM DADOS ({len(self.problems)}):")
        for p in self.problems:
            print(f"  - [{p['tipo']}] {p['arquivo']}")
            print(f"      motivo: {p['motivo']} | tamanho: {p['tamanho_bytes']} bytes")
            if p["busca"]:
                print(f"      busca : {p['busca']}")

    def quarantine(self) -> int:
        """Move os HTMLs sem dados para <out>/html_sem_dados/ (mesma estrutura)."""
        moved = 0
        for p in self.problems:
            src = self.html_root / p["arquivo"]
            dst = self.out_dir / "html_sem_dados" / p["arquivo"]
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            moved += 1
        return moved


def main() -> None:
    ap = argparse.ArgumentParser(description="Gera CSVs a partir dos HTMLs já baixados")
    ap.add_argument("--out", default=DEFAULT_OUT, help="pasta de saída do scraper (tem html/ e csv/)")
    ap.add_argument("--overwrite", action="store_true", help="refaz CSVs que já existem")
    ap.add_argument("--mover-sem-dados", action="store_true",
                    help="move os HTMLs sem dados para <out>/html_sem_dados/ (o scraper os baixa de novo)")
    args = ap.parse_args()

    processor = Processor(args.out, args.overwrite)
    stats = processor.run()
    print(f"\nConcluído: {stats}")

    if processor.problems:
        processor.print_problems()
        print(f"\nRelatório: {processor.write_report()}")
        if args.mover_sem_dados:
            n = processor.quarantine()
            print(f"{n} arquivo(s) movido(s) para {processor.out_dir / 'html_sem_dados'}. "
                  "Rode o mesmo comando do scraper para baixá-los de novo.")
        else:
            print("Use --mover-sem-dados para tirá-los de html/ (assim o scraper os baixa de novo).")
        sys.exit(1)


if __name__ == "__main__":
    main()