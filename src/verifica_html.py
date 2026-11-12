"""
Verifica quais HTMLs do scraper_data_sus.py estao faltando.

Monta a lista de buscas ESPERADAS (mesmos parametros do scraper: linha, coluna,
periodo inicial/final e filtros) e confere com os arquivos em <out>/html/.

Status por busca:
    OK          -> existe HTML com tabela de dados
    FALTANDO    -> nao existe HTML
    SEM_TABELA  -> existe HTML, mas sem tabela de dados (resposta de erro/vazia)

Exemplos:
    python verifica_htmls.py --linha "Imunobiológicos" --coluna "Ano/mês" \
        --periodo 2005 --periodo-fim 2005 --filtro "Unidade da Federação"
    python verifica_htmls.py          # interativo (mesmas perguntas do scraper)

Saida: resumo no terminal, <out>/relatorio_htmls.csv e o comando para refazer o que falta.
Codigo de saida: 0 = tudo OK, 1 = ha pendencias.
"""
from __future__ import annotations

import argparse
import csv
import sys
from dataclasses import dataclass
from pathlib import Path

from scraper_data_sus import (
    DEFAULT_DEPARA_DIR, DEFAULT_OUT, SLUG_COLUNA, SLUG_LINHA, SLUG_PERIODO,
    DeParaCatalog, FilterSelection, Job, JobPlanner, Option, ResultStore,
    ResultTableParser, period_key, pick, prompt_filters, resolve_filters_from_args,
)

OK = "OK"
FALTANDO = "FALTANDO"
SEM_TABELA = "SEM_TABELA"


@dataclass(frozen=True)
class CheckResult:
    job: Job
    status: str
    html: Path | None
    csv_exists: bool

    @property
    def label(self) -> str:
        return " | ".join([self.job.periodo.text] + [f.text for f in self.job.filtros])


class HtmlVerifier:
    """Confere cada busca esperada contra os HTMLs gravados."""

    def __init__(self, store: ResultStore, linha: Option, coluna: Option):
        self.store, self.linha, self.coluna = store, linha, coluna

    def check(self, job: Job) -> CheckResult:
        csv_exists = bool(self.store.find(self.store.csv_root, self.linha, self.coluna, job, "csv"))
        files = self.store.find(self.store.html_root, self.linha, self.coluna, job, "html")
        if not files:
            return CheckResult(job, FALTANDO, None, csv_exists)
        for path in files:                       # do mais novo ao mais antigo
            table = ResultTableParser.parse(path.read_text(encoding="utf-8", errors="replace"))
            if table is not None and table.rows:
                return CheckResult(job, OK, path, csv_exists)
        return CheckResult(job, SEM_TABELA, files[0], csv_exists)

    def check_all(self, jobs: list[Job]) -> list[CheckResult]:
        return [self.check(job) for job in jobs]


class ReportWriter:
    HEADER = ["periodo", "filtros", "status", "arquivo_html", "csv_existe"]

    @staticmethod
    def write(path: Path, results: list[CheckResult]) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(ReportWriter.HEADER)
            for r in results:
                w.writerow([r.job.periodo.text, " | ".join(x.text for x in r.job.filtros),
                            r.status, str(r.html or ""), "sim" if r.csv_exists else "não"])
        return path


def filter_spec(selection: FilterSelection, catalog: DeParaCatalog) -> str:
    """Reconstroi o argumento --filtro (sem itens se for 'todos')."""
    info = next(i for i in catalog.selection_filters() if i.label == selection.label)
    all_items = catalog.options(info.slug, include_all=False)
    if len(selection.items) == len(all_items):
        return selection.label
    codes = ",".join(f"cod:{o.code.split(',')[0]}" for o in selection.items)
    return f"{selection.label}={codes}"


def rerun_command(linha: Option, coluna: Option, start: Option, end: Option,
                  selections: list[FilterSelection], catalog: DeParaCatalog, out: str) -> str:
    parts = ["python scraper_data_sus.py",
             f'--linha "{linha.text}"', f'--coluna "{coluna.text}"',
             f"--periodo {start.text}", f"--periodo-fim {end.text}"]
    parts += [f'--filtro "{filter_spec(s, catalog)}"' for s in selections]
    parts.append("--yes")
    if out != DEFAULT_OUT:
        parts.append(f'--out "{out}"')
    return " ".join(parts)


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Verifica HTMLs faltando do scraper_data_sus.py")
    ap.add_argument("--linha")
    ap.add_argument("--coluna")
    ap.add_argument("--periodo", help="período inicial esperado")
    ap.add_argument("--periodo-fim", help="período final esperado (padrão: último disponível)")
    ap.add_argument("--filtro", action="append",
                    help="'Filtro', 'Filtro=Acre,São Paulo' ou 'Filtro=cod:12,cod:35' (repetível)")
    ap.add_argument("--depara-dir", default=DEFAULT_DEPARA_DIR)
    ap.add_argument("--out", default=DEFAULT_OUT, help="mesma pasta de saída do scraper")
    ap.add_argument("--relatorio", help="caminho do CSV de relatório (padrão: <out>/relatorio_htmls.csv)")
    return ap.parse_args()


def main() -> None:
    args = parse_args()
    catalog = DeParaCatalog(args.depara_dir)

    linha = pick(args.linha, "LINHA esperada?", catalog.options(SLUG_LINHA))
    coluna = pick(args.coluna, "COLUNA esperada?", catalog.options(SLUG_COLUNA))
    periods = sorted(catalog.options(SLUG_PERIODO), key=period_key)
    start = pick(args.periodo, "PERÍODO inicial esperado?", periods)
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
    store = ResultStore(args.out)
    results = HtmlVerifier(store, linha, coluna).check_all(jobs)

    by_status = {s: [r for r in results if r.status == s] for s in (OK, FALTANDO, SEM_TABELA)}
    print(f"\nLinha: {linha.text} | Coluna: {coluna.text} | "
          f"Períodos: {run_periods[0].text}..{run_periods[-1].text}")
    print(f"Pasta verificada: {store.html_root.resolve()}")
    print(f"Esperados: {len(results)} | OK: {len(by_status[OK])} | "
          f"FALTANDO: {len(by_status[FALTANDO])} | SEM_TABELA: {len(by_status[SEM_TABELA])}")

    if by_status[FALTANDO]:
        print("\nHTML FALTANDO:")
        for r in by_status[FALTANDO]:
            print(f"  - {r.label}")
    if by_status[SEM_TABELA]:
        print("\nHTML SEM TABELA DE DADOS (resposta de erro ou vazia):")
        for r in by_status[SEM_TABELA]:
            print(f"  - {r.label}  -> {r.html}")

    report = Path(args.relatorio) if args.relatorio else Path(args.out) / "relatorio_htmls.csv"
    ReportWriter.write(report, results)
    print(f"\nRelatório completo: {report}")

    pending = by_status[FALTANDO] + by_status[SEM_TABELA]
    if pending:
        print("\nPara refazer o que falta (o que já foi baixado é pulado):")
        print("  " + rerun_command(linha, coluna, start, end, selections, catalog, args.out))
        sys.exit(1)
    print("\nTudo certo: todos os HTMLs esperados existem e têm tabela de dados.")


if __name__ == "__main__":
    main()