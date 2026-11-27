"""Compare exact local matching approaches using the same real-data slice."""

from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
import time

import psutil

from .inputs import read_json, write_json
from .model import file_literal, wsl_path


ENGINES = ("python_hash", "sorted_merge", "bloom_prefilter", "arrow", "polars", "duckdb_csv", "duckdb_parquet")


def records(path):
    with path.open("rb", buffering=1024 * 1024) as stream:
        for line in stream:
            yield line.rstrip(b"\r\n")


def merge(left, right):
    a, b = next(left, None), next(right, None)
    while a is not None and b is not None:
        if a == b:
            yield a
            a, b = next(left, None), next(right, None)
        elif a < b:
            a = next(left, None)
        else:
            b = next(right, None)


def bloom(left, right):
    count = len(left)
    nbits = max(64, count * 12)
    mask = bytearray((nbits + 7) // 8)

    def positions(value):
        digest = hash(value) & ((1 << 64) - 1)
        a, step = digest % nbits, ((digest >> 32) | 1) % nbits
        return (a, (a + step) % nbits, (a + 2 * step) % nbits)

    for value in left:
        for pos in positions(value):
            mask[pos >> 3] |= 1 << (pos & 7)
    probable = [value for value in right if all(mask[pos >> 3] & (1 << (pos & 7)) for pos in positions(value))]
    return [value for value in probable if value in left], len(probable), len(mask)


def result_digest(result):
    hasher = sha256()
    for row in sorted(result):
        hasher.update(row + b"\n")
    return hasher.hexdigest()


def evaluate(engine, folder):
    a, b = folder / "candidates.txt", folder / "observations.txt"
    if engine.startswith("duckdb"):
        import duckdb
    elif engine == "polars":
        import polars as pl
    elif engine == "arrow":
        from pyarrow import compute as pc, csv as arrow_csv

    start = time.monotonic()
    extra = {}
    if engine == "python_hash":
        names = set(records(a))
        result = [value for value in records(b) if value in names]
    elif engine == "sorted_merge":
        result = list(merge(records(a), records(b)))
    elif engine == "bloom_prefilter":
        result, probable, bitset_bytes = bloom(set(records(a)), records(b))
        extra.update(probable_hits=probable, bitset_bytes=bitset_bytes, false_positives=probable-len(result))
    elif engine == "arrow":
        options = arrow_csv.ReadOptions(column_names=["domain"])
        left = arrow_csv.read_csv(a, read_options=options)["domain"]
        right = arrow_csv.read_csv(b, read_options=options)["domain"]
        result = [value.encode("ascii") for value in pc.filter(right, pc.is_in(right, value_set=left)).to_pylist()]
    elif engine == "polars":
        left, right = [pl.scan_csv(p, has_header=False, new_columns=["domain"], infer_schema=False) for p in (a, b)]
        result = [value.encode("ascii") for value in right.join(left, on="domain", how="semi").collect(engine="streaming")["domain"]]
    elif engine.startswith("duckdb"):
        with duckdb.connect(config={"threads": 4, "preserve_insertion_order": "false"}) as db:
            if engine == "duckdb_csv":
                left, right = [f"read_csv({file_literal(path)}, header=false, columns={{'domain':'VARCHAR'}}, auto_detect=false)" for path in (a, b)]
            else:
                left, right = [f"read_parquet({file_literal(path.with_suffix('.parquet'))})" for path in (a, b)]
            result = [value.encode("ascii") for value, in db.execute(
                f"SELECT observed.domain FROM {right} observed SEMI JOIN {left} candidates ON observed.domain=candidates.domain").fetchall()]
    else:
        raise ValueError(f"Unsupported benchmark method {engine}")
    seconds = time.monotonic() - start
    memory = psutil.Process().memory_info()
    return {"method": engine, "seconds": round(seconds, 5), "matched": len(result), "digest": result_digest(result),
            "peak_process_bytes": getattr(memory, "peak_wset", memory.rss), **extra}


def benchmark(db, work, size=250000, wsl_scanner=None):
    if size < 10:
        raise ValueError("Benchmark needs at least 10 candidate labels")
    folder = work / "benchmark"
    folder.mkdir(parents=True, exist_ok=True)
    timer = time.monotonic()
    b = folder / "observations.txt"
    tranco = next(iter(sorted((work / "screen").glob("tranco-*.csv"))), None)
    if tranco is None:
        found = db.execute("SELECT DISTINCT label || '.com' FROM bulk_hits WHERE extension='com'").fetchall()
        source = "Distinct .com bulk-match observations"
        population = {row[0].encode("ascii") for row in found}
    else:
        source = "All valid .com names in the researched Tranco Top 1M snapshot"
        with tranco.open("rb") as stream:
            population = {row.rstrip(b"\r\n").split(b",", 1)[1].lower() for row in stream
                          if re.fullmatch(rb"[0-9]+,[a-zA-Z0-9-]{1,63}\.com\r?\n", row)}
    b.write_bytes(b"\n".join(sorted(population)) + (b"\n" if population else b""))
    prefix = db.execute(f"SELECT label || '.com' FROM labels WHERE is_valid AND starts_with(label,'c') ORDER BY label LIMIT {int(size)}").fetchall()
    positives = db.execute(f"SELECT DISTINCT label || '.com' FROM bulk_hits WHERE source='tranco' AND extension='com' ORDER BY 1 LIMIT {int(size)//20}").fetchall()
    candidate_set = {row[0].encode("ascii") for row in prefix + positives}
    a = folder / "candidates.txt"
    a.write_bytes(b"\n".join(sorted(candidate_set)) + (b"\n" if candidate_set else b""))
    preparation = time.monotonic() - timer
    timer = time.monotonic()
    for path in (a, b):
        db.execute(f"COPY (SELECT domain FROM read_csv({file_literal(path)}, header=false, columns={{'domain':'VARCHAR'}}, auto_detect=false)) "
                   f"TO {file_literal(path.with_suffix('.parquet'))} (FORMAT PARQUET, COMPRESSION ZSTD)")
    parquet_build = time.monotonic() - timer
    results = []
    for engine in ENGINES:
        process = subprocess.run([sys.executable, "-m", __name__, engine, str(folder)], check=True, capture_output=True, text=True)
        results.append(json.loads(process.stdout))
        print(results[-1], flush=True)
    if wsl_scanner is not None:
        stems = folder / "rust-labels.txt"
        stems.write_bytes(b"\n".join(row[:-4] for row in sorted(candidate_set)) + b"\n")
        matches = folder / "rust-hits.tsv"
        manifest = folder / "rust-manifest.tsv"
        manifest.write_text(f"benchmark\tdomains\tcom\t{wsl_path(b)}\t{wsl_path(matches)}\n", encoding="utf-8", newline="\n")
        profile = folder / "rust-time.txt"
        command = ["wsl.exe", "-d", "Ubuntu", "--exec", "/usr/bin/time", "-f", "%e %M", "-o", wsl_path(profile),
                   wsl_scanner.as_posix(), wsl_path(stems), wsl_path(manifest), str(len(candidate_set))]
        subprocess.run(command, check=True, capture_output=True)
        seconds, kib = profile.read_text().split()
        matched = [row.split(b"\t", 1)[0] + b".com" for row in records(matches)]
        results.append({"method": "rust_streaming_hash", "seconds": float(seconds), "peak_process_bytes": int(kib) * 1024,
                        "matched": len(matched), "digest": result_digest(matched)})
    if len({result["digest"] for result in results}) != 1:
        raise RuntimeError("Benchmark strategies did not return the same exact matches")
    summary = {"source": source, "candidate_rows": len(candidate_set), "observed_rows": len(population),
               "preparation_seconds": round(preparation, 5), "parquet_write_seconds": round(parquet_build, 5),
               "plain_input_bytes": a.stat().st_size + b.stat().st_size,
               "parquet_input_bytes": sum(path.with_suffix(".parquet").stat().st_size for path in (a, b)), "results": results}
    write_json(work / "benchmark.json", summary)
    return summary


if __name__ == "__main__":
    print(json.dumps(evaluate(sys.argv[1], Path(sys.argv[2]))))
