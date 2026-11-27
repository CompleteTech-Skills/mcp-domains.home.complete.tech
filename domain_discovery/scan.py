"""Portable streaming exact matcher used when the Rust binary is unavailable."""

import re
import time

from .inputs import open_binary, write_json


LABEL = re.compile(rb"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\Z", re.I)


def zone(line):
    if line.startswith((b" ", b"\t", b";", b"$")):
        return b""
    fields = line.split(None, 5)
    if len(fields) < 3:
        return b""
    return fields[0] if any(item.upper() in (b"NS", b"DS") for item in fields[1:-1]) else b""


def splitter(fmt):
    if fmt == "cc_vertices":
        def parse(line):
            _, separator, rest = line.partition(b"\t")
            domain = rest.partition(b"\t")[0] if separator else b""
            tld, _, label = domain.partition(b".")
            return label, tld
        return parse
    if fmt in {"rank_csv", "majestic"}:
        column = 1 if fmt == "rank_csv" else 2

        def parse(line):
            fields = line.split(b",", column + 1)
            name = fields[column] if len(fields) > column else b""
            label, _, tld = name.strip().rstrip(b".").partition(b".")
            return label, tld
        return parse
    if fmt == "zone":
        def parse(line):
            label, _, tld = zone(line).rstrip(b".").partition(b".")
            return label, tld
        return parse
    if fmt != "domains":
        raise ValueError(f"Unsupported domain format: {fmt}")

    def parse(line):
        label, _, tld = line.rstrip(b"\n\r .").partition(b".")
        return label, tld
    return parse


def scan_python(label_file, jobs):
    started = time.monotonic()
    with label_file.open("rb") as stream:
        labels = {line.rstrip() for line in stream}
    print(f"Loaded {len(labels):,} candidate labels in {time.monotonic() - started:.1f}s", flush=True)
    for source, extensions, path, result, _ in jobs:
        timer = time.monotonic()
        tld_count = {tld.encode(): [0, 0] for tld in extensions}
        temporary = result.with_suffix(".part")
        parse = splitter(source["format"])
        rows = data_bytes = 0
        with open_binary(path) as raw, temporary.open("wb", buffering=1024 * 1024) as output:
            # zstd.open() returns a buffered reader, as do the plain and gzip paths.
            for line in raw:
                rows += 1
                data_bytes += len(line)
                label, tld = parse(line)
                counts = tld_count.get(tld.lower())
                if counts is None or not LABEL.fullmatch(label):
                    continue
                counts[0] += 1
                label = label.lower()
                if label in labels:
                    counts[1] += 1
                    output.write(label + b"\t" + tld.lower() + b"\n")
        temporary.replace(result)
        elapsed = time.monotonic() - timer
        metrics = [{"source": source["id"], "extension": tld.decode(), "total_input_rows": rows,
                    "decompressed_bytes": data_bytes, "tld_rows": counts[0], "matched_rows": counts[1],
                    "elapsed_seconds": round(elapsed, 4), "engine": "Python streaming exact hash"}
                   for tld, counts in tld_count.items()]
        write_json(result.with_suffix(".json"), metrics)
        print(f"{source['id']}: {rows:,} rows, {sum(c[1] for c in tld_count.values()):,} matches in {elapsed:.1f}s", flush=True)
