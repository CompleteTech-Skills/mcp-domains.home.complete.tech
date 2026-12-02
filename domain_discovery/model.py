"""Build the normalized DuckDB inventory and screen it against bulk evidence."""

from email.utils import parsedate_to_datetime
from hashlib import sha256
from itertools import product
from pathlib import Path
import json
import os
import re
import subprocess
import time
import tomllib

import duckdb

from .inputs import file_hash, now, read_json, receipt_path, single_zip_member, write_json
from .lexicon import normalized_conflicts, prepare_lexicon


BASE = Path(__file__).resolve().parent
ROOT = BASE.parent
DEFAULT_WORK = ROOT / "research" / "dictionary-discovery"
SCANNER = BASE / "scanner" / "target" / "release" / ("dictionary-domain-scan.exe" if os.name == "nt" else "dictionary-domain-scan")
INVENTORY_VERSION = 3
VALID_LABEL_SQL = "regexp_full_match(label, '[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?')"
LABEL_SHARDS = "0123456789- a b c d e fg h ijk l m n o p qr s t uv wxyz".split()


def literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def file_literal(path):
    return literal(Path(path).resolve().as_posix())


def file_list(paths):
    return "[" + ", ".join(file_literal(path) for path in paths) + "]"


def values(items):
    return ",".join("(" + ",".join("NULL" if value is None else literal(value) for value in row) + ")" for row in items)


def fingerprint(data):
    return sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:20]


def get_config(path=BASE / "config.toml"):
    with Path(path).open("rb") as stream:
        config = tomllib.load(stream)
    for key in ("extensions", "prefixes", "suffixes"):
        entries = config[key]
        if not entries or len(set(entries)) != len(entries):
            raise ValueError(f"{key} must have distinct entries")
        pattern = r"[a-z][a-z0-9-]{0,62}" if key == "extensions" else r"[a-z0-9-]*"
        if any(not re.fullmatch(pattern, term) or (key == "extensions" and term.endswith("-")) for term in entries):
            raise ValueError(f"Invalid ASCII domain fragment in {key}")
    minimum, maximum = config["minimum_word_length"], config.get("maximum_word_length")
    if minimum < 1 or (maximum is not None and maximum < minimum):
        raise ValueError("Invalid configured word-length range")
    if min(config["threads"], config["cache_hours"]) <= 0 or not re.fullmatch(r"[1-9][0-9]*(?:MB|GB)", config["memory_limit"]):
        raise ValueError("Invalid DuckDB resource or evidence cache configuration")
    return config


def connect(path, config, readonly=False):
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    return duckdb.connect(str(path), read_only=readonly, config={
        "threads": config["threads"], "memory_limit": config["memory_limit"],
        "temp_directory": path.parent.joinpath("duckdb-spill").as_posix(),
        "preserve_insertion_order": "false",
    })


def note_stage(work, name, started, **data):
    path = work / "runtime.json"
    metrics = read_json(path, {})
    metrics.setdefault(name, []).append({"completed_at": now(), "elapsed_seconds": round(time.monotonic() - started, 3), **data})
    write_json(path, metrics)


def snapshot_date(source, receipt):
    snapshot = receipt.get("snapshot") or source.get("snapshot")
    if not snapshot and receipt.get("last_modified"):
        try:
            snapshot = parsedate_to_datetime(receipt["last_modified"]).date().isoformat()
        except (TypeError, ValueError):
            pass
    return snapshot


def build_words(db, data_paths, sources, inputs, config):
    db.execute(f"CREATE OR REPLACE TABLE dictionary_entries AS SELECT * FROM read_parquet({file_list(data_paths)})")
    scores_source = next((source for source in sources if source["format"] == "linguabase_scores"), None)
    scores = inputs / scores_source["file"] if scores_source else None
    if scores is not None and scores.is_file():
        db.execute(f"""CREATE OR REPLACE TEMP TABLE labels_from_sources AS
            SELECT lower(word) AS original_word, max(content_rating) AS content_rating,
                   max(iconability) AS iconability, max(cultural_scope) AS cultural_scope
            FROM read_parquet({file_literal(scores)}) GROUP BY lower(word)""")
    else:
        db.execute("CREATE OR REPLACE TEMP TABLE labels_from_sources(original_word VARCHAR, content_rating VARCHAR, iconability DOUBLE, cultural_scope DOUBLE)")
    aggregate = """
        WITH lex AS (
            SELECT base_word, count(DISTINCT source) AS source_count,
                string_agg(DISTINCT source, ';' ORDER BY source) AS dictionary_sources,
                arg_min(original_word, struct_pack(non_single := NOT lexical_single,
                    needs_normalization := original_word <> base_word, trust_order := -trust,
                    lower_word := lower(original_word), original := original_word)) AS original_word,
                bool_or(lexical_single) AS lexical_single_word,
                arg_min(definition, struct_pack(non_single := NOT lexical_single,
                    inflected := coalesce(flags = 'inflected form', false),
                    source_order := CASE source WHEN 'wordnet' THEN 0 WHEN 'wiktionary' THEN 1
                        WHEN 'princeton_wordnet' THEN 2 ELSE 3 END,
                    length := length(definition), gloss := definition)) AS word_definition,
                arg_min(source, struct_pack(non_single := NOT lexical_single,
                    inflected := coalesce(flags = 'inflected form', false),
                    source_order := CASE source WHEN 'wordnet' THEN 0 WHEN 'wiktionary' THEN 1
                        WHEN 'princeton_wordnet' THEN 2 ELSE 3 END,
                    length := length(definition), gloss := definition, source_name := source))
                    FILTER (WHERE definition IS NOT NULL) AS definition_source,
                string_agg(DISTINCT category, ';' ORDER BY category) AS word_category,
                string_agg(DISTINCT topics, ';' ORDER BY topics) AS topics,
                string_agg(DISTINCT flags, ';' ORDER BY flags) AS flags,
                max(zipf_frequency) AS word_frequency, max(familiarity) AS vocabulary_familiarity,
                max(corpus_count) AS subtitle_count, bool_or(pronunciation) AS cmu_pronunciation,
                max(trust) AS lexical_trust
            FROM dictionary_entries WHERE hash(base_word)%16={shard} GROUP BY base_word
        )
        SELECT (row_number() OVER (ORDER BY base_word)+{offset})::UINTEGER AS word_id, lex.*,
               l.content_rating, l.iconability, l.cultural_scope
        FROM lex LEFT JOIN labels_from_sources l ON l.original_word=lower(lex.original_word)
        ORDER BY base_word"""
    for shard in range(16):
        clause = "CREATE OR REPLACE TABLE words AS" if shard == 0 else "INSERT INTO words"
        db.execute(f"{clause} {aggregate.format(shard=shard, offset=shard * (1 << 27))}")
    print("Normalized dictionary and aggregated lexical source evidence", flush=True)
    db.execute("CREATE OR REPLACE TABLE name_conflicts(label VARCHAR, original_name VARCHAR, kind VARCHAR, source VARCHAR)")
    rows = normalized_conflicts(sources, inputs)
    if rows:
        import pyarrow as pa

        table = pa.table(dict(zip(("label", "original_name", "kind", "source"), zip(*rows))))
        db.register("input_conflicts", table)
        db.execute("INSERT INTO name_conflicts SELECT * FROM input_conflicts")
        db.unregister("input_conflicts")
    db.execute("CREATE OR REPLACE TABLE conflict_summary AS SELECT label, bool_or(kind='company') AS company_hit, "
               "bool_or(kind='historical_us_word_mark') AS word_mark_hit, count(*) AS conflict_count, "
               "string_agg(DISTINCT source, ';' ORDER BY source) AS conflict_sources FROM name_conflicts GROUP BY label")
    minimum, maximum = config["minimum_word_length"], config.get("maximum_word_length")
    upper = f"AND length(base_word) <= {maximum}" if maximum is not None else ""
    db.execute(f"CREATE OR REPLACE VIEW eligible_words AS SELECT * FROM words WHERE length(base_word) >= {minimum} {upper}")


def build_labels(db, config):
    db.execute("CREATE OR REPLACE TABLE extensions(extension VARCHAR)")
    db.executemany("INSERT INTO extensions VALUES (?)", [(extension,) for extension in config["extensions"]])
    db.execute("CREATE OR REPLACE TABLE variants(variant_id USMALLINT, prefix VARCHAR, suffix VARCHAR)")
    db.executemany("INSERT INTO variants VALUES (?, ?, ?)", [(i, *parts) for i, parts in enumerate(product(config["prefixes"], config["suffixes"]))])
    db.execute(f"""CREATE OR REPLACE VIEW candidate_derivations AS
        SELECT w.word_id, w.base_word, w.lexical_trust, w.lexical_single_word, v.variant_id, v.prefix, v.suffix,
               v.prefix || w.base_word || v.suffix AS label, {VALID_LABEL_SQL} AS is_valid
        FROM eligible_words w CROSS JOIN variants v""")
    aggregate = f"""
        WITH canonical AS (
            SELECT label, arg_min(struct_pack(word_id := word_id, variant_id := variant_id),
                        struct_pack(non_single := NOT lexical_single_word,
                            no_affix_rank := prefix <> '' OR suffix <> '', lexical_rank := -lexical_trust,
                            word_order := word_id, variant_order := variant_id)) AS derivation,
                   count(*)::UINTEGER AS derivation_count
            FROM candidate_derivations WHERE SHARD_PREDICATE GROUP BY label
        )
        SELECT label, derivation.word_id, derivation.variant_id, {VALID_LABEL_SQL} AS is_valid,
               length(label)::USMALLINT AS label_length, derivation_count
        FROM canonical ORDER BY label"""
    leading = "base_word" if config["prefixes"] == [""] else "label"
    for index, span in enumerate(LABEL_SHARDS):
        clause = "CREATE OR REPLACE TABLE labels AS" if index == 0 else "INSERT INTO labels"
        characters = ",".join(literal(char) for char in span)
        predicate = f"left({leading}, 1) IN ({characters})"
        db.execute(f"{clause} {aggregate.replace('SHARD_PREDICATE', predicate)}")
    print("Generated and deduplicated all configured label variants", flush=True)


def inventory_counts(db):
    dictionary_total, = db.execute("SELECT count(*) FROM words").fetchone()
    eligible, = db.execute("SELECT count(*) FROM eligible_words").fetchone()
    variants, = db.execute("SELECT count(*) FROM variants").fetchone()
    extensions, = db.execute("SELECT count(*) FROM extensions").fetchone()
    unique, invalid, raw, invalid_raw = db.execute("""SELECT count(*), count(*) FILTER (WHERE NOT is_valid),
        coalesce(sum(derivation_count),0), coalesce(sum(derivation_count) FILTER (WHERE NOT is_valid),0) FROM labels""").fetchone()
    expected = eligible * variants * extensions
    if raw * extensions != expected:
        raise RuntimeError("Generated candidate count did not reconcile")
    return {"unique_dictionary_words": dictionary_total, "eligible_words": eligible, "variants_per_word": variants,
            "extension_count": extensions, "expected_candidates": expected, "generated_candidates": raw * extensions,
            "unique_candidates": unique * extensions, "unique_labels": unique, "duplicate_candidates": (raw - unique) * extensions,
            "invalid_candidates": invalid * extensions, "invalid_before_deduplication": invalid_raw * extensions,
            "valid_candidates": (unique - invalid) * extensions, "valid_labels": unique - invalid}


def build_inventory(db, work, sources, config):
    inputs, staging = work / "inputs", work / "lexicon"
    started = time.monotonic()
    info = prepare_lexicon(sources, inputs, staging, min(config["threads"], 3))
    if not info:
        raise ValueError("No dictionary inputs are available")
    auxiliary = []
    for source in sources:
        if source["kind"] in {"feature", "conflicts"} and (path := inputs / source["file"]).is_file():
            receipt = read_json(receipt_path(inputs, source), {})
            auxiliary.append([source["id"], receipt.get("sha256") or file_hash(path)])
    generation_scope = {key: config.get(key) for key in ("extensions", "prefixes", "suffixes", "minimum_word_length", "maximum_word_length")}
    word_hash = fingerprint([INVENTORY_VERSION, [(item["source"], item["file"]) for item in info], auxiliary])
    label_hash = fingerprint([word_hash, generation_scope])
    db.execute("CREATE TABLE IF NOT EXISTS build_metadata(key VARCHAR PRIMARY KEY, value VARCHAR)")
    previous = dict(db.execute("SELECT * FROM build_metadata").fetchall())
    if not previous.get("label_hash") and previous.get("word_hash") != word_hash:
        db.execute("BEGIN TRANSACTION")
        try:
            build_words(db, [staging / item["file"] for item in info], sources, inputs, config)
            db.execute("INSERT OR REPLACE INTO build_metadata VALUES ('word_hash', ?)", [word_hash])
            db.execute("COMMIT")
            previous["word_hash"] = word_hash
        except BaseException:
            db.execute("ROLLBACK")
            raise
    db.execute("BEGIN TRANSACTION")
    try:
        if previous.get("word_hash") != word_hash:
            build_words(db, [staging / item["file"] for item in info], sources, inputs, config)
        if previous.get("label_hash") != label_hash:
            # A new length range can reuse the lexicon but needs a different eligible view.
            maximum = config.get("maximum_word_length")
            upper = f" AND length(base_word) <= {maximum}" if maximum is not None else ""
            db.execute(f"CREATE OR REPLACE VIEW eligible_words AS SELECT * FROM words WHERE length(base_word) >= {config['minimum_word_length']}{upper}")
            build_labels(db, config)
        for key, value in (("word_hash", word_hash), ("label_hash", label_hash)):
            db.execute("INSERT OR REPLACE INTO build_metadata VALUES (?, ?)", [key, value])
        counts = inventory_counts(db)
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    note_stage(work, "inventory", started, **counts)
    write_json(work / "inventory.json", {"label_hash": label_hash, "counts": counts, "dictionary_sources": info})
    print(json.dumps(counts), flush=True)
    return label_hash, counts


def domain_sources(db, work, sources, config, scanner_path=SCANNER, engine="auto"):
    inputs = work / "inputs"
    staging = work / "screen"
    staging.mkdir(parents=True, exist_ok=True)
    inventory = read_json(work / "inventory.json")
    label_hash, count = inventory["label_hash"], inventory["counts"]["valid_labels"]
    labels = staging / f"labels-{label_hash}.txt"
    if not labels.is_file():
        temporary = labels.with_suffix(".part")
        db.execute(f"COPY (SELECT label FROM labels WHERE is_valid) TO {file_literal(temporary)} (FORMAT CSV, HEADER FALSE)")
        temporary.replace(labels)
    stage = time.monotonic()
    jobs = []
    for source in sources:
        if source["kind"] != "domains" or not (path := inputs / source["file"]).is_file():
            continue
        extensions = [tld for tld in config["extensions"] if tld in source.get("extensions", config["extensions"])]
        if not extensions:
            continue
        receipt = read_json(receipt_path(inputs, source), {})
        digest = receipt.get("sha256") or file_hash(path)
        if source["format"] == "rank_csv" and path.name.endswith(".zip"):
            extracted = staging / f"{source['id']}-{digest[:16]}.csv"
            if not extracted.is_file():
                temporary = extracted.with_suffix(".part")
                with temporary.open("wb") as out:
                    out.writelines(single_zip_member(path, ".csv"))
                temporary.replace(extracted)
            path = extracted
        cache_fields = [INVENTORY_VERSION, label_hash, digest, extensions, source["format"]]
        if source["format"] == "cc_vertices":
            # Older Python scans can omit records whose domain is the final field.
            cache_fields.append("cc_vertices-v2")
        cache_id = fingerprint(cache_fields)
        results = staging / f"{source['id']}-{cache_id}.tsv"
        jobs.append((source, extensions, path, results, snapshot_date(source, receipt)))

    pending = [job for job in jobs if not job[3].is_file() or not job[3].with_suffix(".json").is_file()]
    if pending:
        if engine == "wsl":
            profile = staging / "rust-profile.txt"
            scan_rust(["wsl.exe", "-d", "Ubuntu", "--exec", "/usr/bin/time", "-f", "%e %M", "-o", wsl_path(profile),
                       scanner_path.as_posix()], labels, count, pending, staging, wsl_path)
        elif engine == "rust" and not scanner_path.is_file():
            raise ValueError("Rust scanner executable was not found")
        elif engine != "python" and scanner_path.is_file():
            scan_rust([str(scanner_path)], labels, count, pending, staging)
        else:
            from .scan import scan_python

            scan_python(labels, pending)
    scans = [read_json(job[3].with_suffix(".json")) for job in jobs]
    evidence_parts = []
    for source, _, _, result, date in jobs:
        if not result.stat().st_size:
            continue
        evidence_parts.append(f"SELECT DISTINCT label, extension, {literal(source['id'])} AS source, "
                              f"{literal(source['evidence'])} AS evidence_type, {literal(date) if date else 'NULL'} AS snapshot "
                              f"FROM read_csv({file_literal(result)}, delim='\t', header=false, "
                              "columns={'label':'VARCHAR','extension':'VARCHAR'}, auto_detect=false)")
    db.execute("CREATE OR REPLACE TABLE bulk_hits AS " + (" UNION ALL ".join(evidence_parts) if evidence_parts else
               "SELECT NULL::VARCHAR AS label, NULL::VARCHAR AS extension, NULL::VARCHAR AS source, "
               "NULL::VARCHAR AS evidence_type, NULL::VARCHAR AS snapshot WHERE false"))
    db.execute("CREATE OR REPLACE TABLE bulk_coverage(source VARCHAR, extension VARCHAR, snapshot VARCHAR, evidence_type VARCHAR)")
    coverage_rows = [(source["id"], tld, date, source["evidence"]) for source, tlds, _, _, date in jobs for tld in tlds]
    if coverage_rows:
        db.executemany("INSERT INTO bulk_coverage VALUES (?, ?, ?, ?)", coverage_rows)
    db.execute("""CREATE OR REPLACE TABLE bulk_summary AS
        SELECT label, extension, string_agg(DISTINCT source, ';' ORDER BY source) AS local_sources,
               bool_or(evidence_type='zone') AS zone_hit,
               bool_or(evidence_type='observation') AS recent_observation,
               bool_or(evidence_type='historical') AS historical_observation,
               max(try_cast(snapshot AS DATE)) AS observed_date,
               max(try_cast(snapshot AS DATE)) FILTER (WHERE evidence_type='zone') AS zone_date
        FROM bulk_hits GROUP BY label, extension""")
    profile = staging / "rust-profile.txt"
    profile_info = {}
    if profile.is_file():
        seconds, kib = profile.read_text().split()
        profile_info = {"rust_wall_seconds": float(seconds), "rust_peak_process_bytes": int(kib) * 1024}
    write_json(work / "screen.json", {"source_scans": [item for results in scans for item in results], "scope": label_hash, **profile_info})
    note_stage(work, "screen", stage, sources=len(jobs), newly_scanned=len(pending))
    print(f"Bulk screen complete for {len(jobs)} datasets ({len(pending)} newly scanned)", flush=True)


def wsl_path(path):
    resolved = Path(path).resolve()
    return f"/mnt/{resolved.drive[:1].lower()}/" + "/".join(resolved.parts[1:])


def scan_rust(command, labels, count, jobs, staging, convert=lambda path: str(path.resolve())):
    manifest = staging / "scan-manifest.tsv"
    manifest.write_text("".join(f"{source['id']}\t{source['format']}\t{','.join(tlds)}\t{convert(path)}\t{convert(output)}\n"
                                for source, tlds, path, output, _ in jobs), encoding="utf-8", newline="\n")
    metrics = {}
    with subprocess.Popen([*command, convert(labels), convert(manifest), str(count)],
                          stdout=subprocess.PIPE, text=True, encoding="utf-8") as process:
        for line in process.stdout:
            source, tld, rows, data_bytes, tld_rows, hits, elapsed = line.rstrip().split("\t")
            metrics.setdefault(source, []).append({"source": source, "extension": tld, "total_input_rows": int(rows),
                "decompressed_bytes": int(data_bytes), "tld_rows": int(tld_rows), "matched_rows": int(hits),
                "elapsed_seconds": float(elapsed), "engine": "Rust streaming exact hash"})
            print(f"{source} .{tld}: {int(tld_rows):,} input rows, {int(hits):,} candidate hits in {float(elapsed):.1f}s", flush=True)
        result = process.wait()
    for source, _, _, output, _ in jobs:
        if source["id"] in metrics:
            write_json(output.with_suffix(".json"), metrics[source["id"]])
    if result:
        raise RuntimeError(f"Rust scanner exited with status {result}")
