"""
Le data/pg_inicial/csv/opcoes.csv e gera um arquivo para cada combinacao
distinta de kind + filter_label (sem filtrar por kind).

Regra do kind: se for NULL/vazio ou tiver mais de um caractere, vira 'selecao'.

Nome: DEPARA_<KIND>_<FILTER_LABEL>.csv
Ex.: kind 'selecao' + 'Unidade da Federação' -> DEPARA_SELECAO_UNIDADE_DA_FEDERACAO.csv

Uso:
    python create_table_selecao.py
    python create_table_selecao.py --input data/pg_inicial/csv/opcoes.csv \
                                    --out data/pg_inicial/csv/depara
"""
from __future__ import annotations

import argparse
import csv
import re
import unicodedata
from collections import OrderedDict
from pathlib import Path

DEFAULT_INPUT = "data/pg_inicial/csv/opcoes.csv"
DEFAULT_OUT = "data/pg_inicial/csv/depara"
KIND_COLUMN = "kind"
DEFAULT_KIND = "selecao"   # usado quando kind for NULL/vazio ou invalido
MAX_KIND_LENGTH = 1        # kind com mais caracteres que isso vira DEFAULT_KIND
GROUP_COLUMN = "filter_label"


class FileNamer:
    """Converte um filter_label em nome de arquivo."""

    PREFIX = "DEPARA_"
    EXTENSION = ".csv"

    @staticmethod
    def slug(label: str) -> str:
        # remove acentos -> maiusculas -> qualquer separador vira '_'
        ascii_text = (unicodedata.normalize("NFKD", label)
                      .encode("ascii", "ignore").decode("ascii"))
        return re.sub(r"[^A-Z0-9]+", "_", ascii_text.upper()).strip("_")

    @classmethod
    def filename(cls, kind: str, label: str) -> str:
        return f"{cls.PREFIX}{cls.slug(kind)}_{cls.slug(label)}{cls.EXTENSION}"


def normalize_kind(value: str | None) -> str:
    """kind NULL/vazio ou com mais de MAX_KIND_LENGTH caracteres -> 'selecao'."""
    kind = (value or "").strip()
    if not kind or len(kind) > MAX_KIND_LENGTH:
        return DEFAULT_KIND
    return kind


class OpcoesReader:
    """Le opcoes.csv e devolve os registros agrupados por (kind, filter_label)."""

    def __init__(self, path: str | Path, kind_col: str = KIND_COLUMN,
                 group_col: str = GROUP_COLUMN):
        self.path = Path(path)
        self.kind_col = kind_col
        self.group_col = group_col
        self.header: list[str] = []

    def read_groups(self) -> "OrderedDict[tuple[str, str], list[dict]]":
        groups: "OrderedDict[tuple[str, str], list[dict]]" = OrderedDict()
        with open(self.path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            self.header = list(reader.fieldnames or [])
            for row in reader:
                key = (normalize_kind(row.get(self.kind_col)), row[self.group_col])
                groups.setdefault(key, []).append(row)
        return groups


class DeParaWriter:
    """Grava um CSV por grupo."""

    def __init__(self, out_dir: str | Path, header: list[str]):
        self.out_dir = Path(out_dir)
        self.header = header

    def write(self, kind: str, label: str, rows: list[dict]) -> Path:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        path = self.out_dir / FileNamer.filename(kind, label)
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=self.header)
            writer.writeheader()
            writer.writerows(rows)
        return path


class CreateTablesSelecao:
    def __init__(self, input_path: str | Path, out_dir: str | Path):
        self.reader = OpcoesReader(input_path)
        self.out_dir = out_dir

    def run(self) -> list[tuple[str, str, Path, int]]:
        groups = self.reader.read_groups()
        writer = DeParaWriter(self.out_dir, self.reader.header)
        return [(kind, label, writer.write(kind, label, rows), len(rows))
                for (kind, label), rows in groups.items()]


def main() -> None:
    ap = argparse.ArgumentParser(description="Gera DEPARA_<KIND>_<LABEL>.csv a partir de opcoes.csv")
    ap.add_argument("--input", default=DEFAULT_INPUT, help="caminho do opcoes.csv")
    ap.add_argument("--out", default=DEFAULT_OUT, help="pasta de saida dos DEPARA")
    args = ap.parse_args()

    results = CreateTablesSelecao(args.input, args.out).run()
    print(f"{len(results)} arquivos gerados em {args.out}:")
    for kind, label, path, n in results:
        print(f"  [{kind:<8}] {label:<30} -> {path.name:<56} {n:>5} registros")


if __name__ == "__main__":
    main()