"""Command-line entry point for bulk dictionary domain discovery."""

import argparse
import csv
import json
from pathlib import Path
import sys
import time

import psutil

from .evidence import refresh_evidence
from .inputs import DEFAULT_SOURCES, acquire, get_sources, import_local, read_json, write_json
from .model import BASE, DEFAULT_WORK, SCANNER, build_inventory, connect, domain_sources, get_config, note_stage
from .publish import copy_query, current_counts, export_files, queue_domains, stage_for_exports, write_sources
from .scoring import TRADEMARK_INDEX_VERSION, build_scoring, load_trademark_cases
from .verification import MAX_BATCH, run_verification


def cli_parser():
    parser = argparse.ArgumentParser(description="Bulk dictionary domain discovery and read-only verification")
    parser.add_argument("--work", type=Path, default=DEFAULT_WORK, help="Workspace for data, checkpoints and outputs")
    parser.add_argument("--config", type=Path, default=BASE / "config.toml")
    parser.add_argument("--sources", type=Path, default=DEFAULT_SOURCES)
    commands = parser.add_subparsers(dest="command", required=True)
    get = commands.add_parser("acquire", help="Download or update public dataset artifacts")
    get.add_argument("ids", nargs="*")
    get.add_argument("--force", action="store_true")
    get.add_argument("--workers", type=int, default=4)
    imp = commands.add_parser("import", help="Import a separately authorized dataset or zone snapshot")
    imp.add_argument("source_id")
    imp.add_argument("path", type=Path)
    imp.add_argument("--snapshot")
    imp.add_argument("--sha256")
    commands.add_parser("build", help="Normalize the dictionaries and generate the complete inventory")
    for name in ("screen", "run-local"):
        scan = commands.add_parser(name, help="Screen bulk inputs" if name=="screen" else "Build, screen, rank and export from cached files")
        scan.add_argument("--engine", choices=("auto", "rust", "wsl", "python"), default="auto")
        scan.add_argument("--scanner", type=Path, default=SCANNER)
    rank = commands.add_parser("rank", help="Import live evidence and apply the configured scoring weights")
    rank.add_argument("--skip-trademarks", action="store_true", help="Use an already built trademark index, or an empty index")
    queue = commands.add_parser("queue", help="Write a ranked verification queue without making requests")
    queue.add_argument("output", type=Path)
    queue.add_argument("--limit", type=int, required=True)
    queue.add_argument("--mode", choices=("pairs", "science", "technology", "research", "infrastructure", "single", "best", "compare", "rdap", "dns", "premium"), default="pairs")
    queue.add_argument("--priority-file", type=Path, help="One normalized technical or commercial term per line")
    verify = commands.add_parser("verify", help="Run bounded availability checks with a persistent checkpoint")
    verify.add_argument("--provider", choices=tuple(MAX_BATCH), required=True)
    verify.add_argument("--env-file", type=Path)
    verify.add_argument("--queue", type=Path)
    verify.add_argument("--limit", type=int, required=True)
    verify.add_argument("--recheck-available", action="store_true")
    verify.add_argument("domains", nargs="*")
    output = commands.add_parser("export", help="Write the research CSVs or export a custom query")
    output.add_argument("--only", nargs="+")
    output.add_argument("--sql")
    output.add_argument("--format", choices=("csv", "json", "parquet"), default="csv")
    output.add_argument("--path", type=Path)
    query = commands.add_parser("query", help="Run one read-only DuckDB query")
    query.add_argument("sql")
    compare = commands.add_parser("compare", help="Show cached exact quotes and minimum-term prices by registrar")
    compare.add_argument("domains", nargs="+")
    commands.add_parser("summary", help="Reconcile discovery, evidence and output counts")
    commands.add_parser("report", help="Validate finished research exports and write both Markdown reports")
    commands.add_parser("stage", help="Cache the report projection while live verification is underway")
    benchmark = commands.add_parser("benchmark", help="Compare local matching strategies on a reproducible slice")
    benchmark.add_argument("--size", type=int, default=250000)
    benchmark.add_argument("--wsl-scanner", type=Path)
    return parser


def rank(db, work, config, sources, skip=False):
    start = time.monotonic()
    previous = read_json(work / "trademarks.json", {})
    inputs = work / "inputs"
    keys = {source["id"]: read_json(inputs / f"{source['id']}.receipt.json", {}).get("sha256")
            for source in sources if source["format"] == "uspto_parquet"}
    existing = db.execute("SELECT count(*) FROM information_schema.tables WHERE table_name='us_word_marks'").fetchall()[0][0]
    if not existing or not skip and (previous.get("inputs") != keys or previous.get("version") != TRADEMARK_INDEX_VERSION):
        info = load_trademark_cases(db, [] if skip else sources, inputs)
        write_json(work / "trademarks.json", {**info, "inputs": {} if skip else keys, "version": TRADEMARK_INDEX_VERSION})
        print(f"Trademark input examined {info['case_files']:,} US case files", flush=True)
    refresh_evidence(db, work, config)
    build_scoring(db, config)
    note_stage(work, "rank", start)


def from_queue(path, extra=()):
    yield from extra
    if path:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream)
            first = next(reader, [])
            if "domain" in first:
                column = first.index("domain")
            else:
                column = 0
                if first:
                    yield first[0]
            for row in reader:
                if len(row) > column:
                    yield row[column]


def print_result(db):
    names = [column[0] for column in db.description]
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(names)
    while rows := db.fetchmany(512):
        writer.writerows(rows)


def sealed_query(db, sql):
    statements = db.extract_statements(sql)
    if len(statements) != 1 or str(statements[0].type) != "StatementType.SELECT":
        raise ValueError("Use one SELECT statement for queries and custom exports")
    return statements[0].query.rstrip().rstrip(";")


def main(argv=None):
    args = cli_parser().parse_args(argv)
    work = args.work.resolve()
    (work / "output").mkdir(parents=True, exist_ok=True)
    config, sources = get_config(args.config), get_sources(args.sources)
    command = args.command
    started = time.monotonic()
    if command == "acquire":
        results = acquire(sources, work / "inputs", args.ids, args.force, args.workers)
        note_stage(work, "acquire", started, results=results)
        if not all(results.values()):
            return 1
        return 0
    if command == "import":
        source = next((s for s in sources if s["id"] == args.source_id and s.get("file")), None)
        if source is None:
            raise ValueError(f"Unknown importable source {args.source_id}")
        print(json.dumps(import_local(work / "inputs", source, args.path, args.snapshot, args.sha256), indent=2))
        return 0
    if command == "verify":
        run_verification(work, config, args.provider, from_queue(args.queue, args.domains), args.limit, args.env_file, args.recheck_available)
        return 0
    db_name = work / "output" / "domains.duckdb"
    readonly = command in {"query", "compare", "queue"} or command == "export" and bool(args.sql)
    with connect(db_name, config, readonly) as db:
        if command in {"build", "run-local"}:
            build_inventory(db, work, sources, config)
        if command in {"screen", "run-local"}:
            domain_sources(db, work, sources, config, args.scanner, args.engine)
        if command in {"rank", "run-local"}:
            rank(db, work, config, sources, getattr(args, "skip_trademarks", False))
        if command == "stage":
            stage_for_exports(db, work)
        if command == "queue":
            terms = () if args.priority_file is None else tuple(sorted({line.strip().lower() for line in args.priority_file.read_text(encoding="utf-8-sig").splitlines() if line.strip() and not line.lstrip().startswith("#")}))
            print(f"Queued {queue_domains(db, args.output, args.limit, args.mode, terms):,} domains in {args.output}")
        if command in {"export", "run-local"}:
            if getattr(args, "sql", None):
                if not args.path:
                    raise ValueError("A custom SQL export requires --path")
                args.path.parent.mkdir(parents=True, exist_ok=True)
                print(copy_query(db, sealed_query(db, args.sql), args.path, args.format))
            else:
                export_files(db, work, getattr(args, "only", None))
        if command == "query":
            db.execute(sealed_query(db, args.sql))
            print_result(db)
        if command == "compare":
            db.execute("SELECT * FROM registrar_quotes WHERE domain IN (SELECT unnest(?)) ORDER BY domain,initial_term_price,registrar", [args.domains])
            print_result(db)
        if command in {"summary", "run-local", "report"}:
            result = current_counts(db, work)
            attempts, sources_count = write_sources(work, sources)
            print(json.dumps({**result, "dataset_http_attempts": attempts, "source_records": sources_count}, indent=2))
            if command in {"report", "run-local"}:
                from .reports import write_reports

                write_reports(db, work, sources, result)
        if command == "benchmark":
            from .benchmark import benchmark

            benchmark(db, work, args.size, args.wsl_scanner)
    if not readonly:
        usage = psutil.Process().memory_info()
        note_stage(work, f"cli_{command}", started, peak_process_bytes=getattr(usage, "peak_wset", usage.rss))
    return 0


if __name__ == "__main__":
    sys.exit(main())
