"""Write reproducible research exports and reconcile inventory counts."""

from collections import Counter, defaultdict
from contextlib import contextmanager
import csv
import shutil
import time
from uuid import uuid4

import duckdb

from .inputs import now, read_json, receipt_path, write_json
from .model import LABEL_SHARDS, file_list, file_literal, fingerprint, inventory_counts, literal, note_stage, snapshot_date
from .scoring import AVAILABLE_OR_POTENTIAL, OPEN, VIABLE


RANK_ORDER = "overall_score DESC NULLS LAST, label, extension"
VIABLE_FILTER = f"availability_status IN {VIABLE} AND NOT coalesce(explicit_unavailable,false)"
KNOWN_TAKEN = "('REGISTERED','RESERVED','INVALID')"


def queue_domains(db, output, limit, mode, priority_words=()):
    if limit < 1:
        raise ValueError("Queue size must be positive")
    if priority_words:
        # Select terms before expanding variants. Source-specific signals remain in the ranking.
        words = ",".join(literal(word) for word in priority_words)
        query = f"""SELECT domain FROM (
            SELECT v.prefix || w.base_word || v.suffix AS label, e.extension,
                   v.prefix || w.base_word || v.suffix || '.' || e.extension AS domain,
                   CASE WHEN v.suffix='' AND v.prefix='' THEN 0 WHEN v.suffix IN ('lab','labs') THEN 1
                        WHEN v.suffix LIKE '-%' THEN 3 ELSE 2 END AS affix_priority,
                   w.lexical_trust
            FROM eligible_words w CROSS JOIN variants v CROSS JOIN extensions e
            WHERE w.base_word IN ({words})
        ) q LEFT JOIN pair_facts p USING(label)
        WHERE regexp_full_match(q.label, '[a-z0-9]([a-z0-9-]{{0,61}}[a-z0-9])?')
          AND coalesce(p.com_status,'UNKNOWN') NOT IN {KNOWN_TAKEN}
          AND coalesce(p.ai_status,'UNKNOWN') NOT IN {KNOWN_TAKEN}
          AND NOT (coalesce(p.com_status,'UNKNOWN') IN {OPEN} AND coalesce(p.ai_status,'UNKNOWN') IN {OPEN})
        ORDER BY affix_priority, lexical_trust DESC, length(label), label, extension DESC LIMIT {limit}"""
    elif mode in {"rdap", "dns", "premium"}:
        where = {"rdap": "coalesce(unavailable,false) OR coalesce(inconclusive,false)",
                 "dns": "coalesce(recent_observation,false) AND live_providers IS NULL",
                 "premium": "coalesce(inconclusive,false) AND contains(verification_issue,'Premium')"}[mode]
        query = f"SELECT domain FROM score_inventory WHERE ({where}) AND availability_status='UNKNOWN' ORDER BY {RANK_ORDER} LIMIT {limit}"
    elif mode == "compare":
        query = f"""SELECT label || '.' || e.extension AS domain FROM (
          SELECT label, overall_score FROM score_inventory WHERE extension='com' AND both_extensions_available
          ORDER BY {RANK_ORDER} LIMIT {limit // 2 + limit % 2}
        ) q CROSS JOIN (VALUES ('com'),('ai')) e(extension)
        ORDER BY overall_score DESC, label, e.extension DESC LIMIT {limit}"""
    elif mode in {"pairs", "science", "technology", "research", "infrastructure"}:
        subject = {"pairs": "TRUE", "science": "science", "technology": "tech OR ai",
                   "research": "science OR ai", "infrastructure": "infrastructure"}[mode]
        strength = {"pairs": "0", "science": "science_score+0.25*technology_score", "technology": "technology_score+0.35*artificial_intelligence_score",
                    "research": "science_score+0.45*artificial_intelligence_score", "infrastructure": "technology_score"}[mode]
        query = f"""SELECT label || '.' || e.extension AS domain FROM (
          SELECT label, overall_score + 0.08*({strength}) AS priority FROM score_inventory
          WHERE extension='com' AND is_valid AND NOT both_extensions_available
            AND com_availability NOT IN {KNOWN_TAKEN} AND ai_availability NOT IN {KNOWN_TAKEN}
            AND NOT coalesce(unavailable,false) AND coalesce(negative_connotations,'')='' AND ({subject})
          ORDER BY priority DESC, label LIMIT {limit // 2 + limit % 2}
        ) q CROSS JOIN (VALUES ('com'),('ai')) e(extension)
        ORDER BY priority DESC, label, e.extension DESC LIMIT {limit}"""
    else:
        extra = "AND variant_id IN (SELECT variant_id FROM variants WHERE prefix='' AND suffix='') AND lexical_single_word" if mode == "single" else ""
        query = f"""SELECT domain FROM score_inventory
          WHERE availability_status IN ('POTENTIALLY_AVAILABLE','UNKNOWN','VERIFICATION_FAILED')
            AND NOT coalesce(unavailable,false) {extra}
          ORDER BY {RANK_ORDER} LIMIT {limit}"""
    output.parent.mkdir(parents=True, exist_ok=True)
    return copy_query(db, query, output, "csv", header=False, null="UNKNOWN")


def copy_query(db, query, filepath, fmt, header=True, null="UNKNOWN"):
    options = {"csv": f"FORMAT CSV, HEADER {str(header).upper()}, NULL '{null}'",
               "json": "FORMAT JSON, ARRAY FALSE", "parquet": "FORMAT PARQUET, COMPRESSION ZSTD"}
    temporary = filepath.with_name(filepath.name + ".part")
    count = db.execute(f"COPY ({query}) TO {file_literal(temporary)} ({options[fmt]})").fetchone()[0]
    temporary.replace(filepath)
    return count


def export_ranked(db, query, target):
    try:
        return copy_query(db, f"{query} ORDER BY {RANK_ORDER}", target, "csv")
    except duckdb.OutOfMemoryException:
        print("Global sort exceeded memory limit; exporting score bands in descending order", flush=True)
    part = target.with_name(target.name + ".band")
    combined = target.with_name(target.name + ".assembled")
    total = 0
    with combined.open("wb") as destination:
        ranges = [(high - 500, high) for high in range(500, 10501, 500)]
        header = True
        while ranges:
            low, high = ranges.pop()
            try:
                count = copy_query(db, f"SELECT * FROM ({query}) ranked WHERE overall_score >= {low / 100:.2f} "
                                   f"AND overall_score < {high / 100:.2f} ORDER BY {RANK_ORDER}", part, "csv", header=header)
            except duckdb.OutOfMemoryException:
                midpoint = (low + high) // 2
                if midpoint == low:
                    raise
                ranges.extend(((low, midpoint), (midpoint, high)))
                continue
            total += count
            with part.open("rb") as source:
                shutil.copyfileobj(source, destination, length=4 * 1024 * 1024)
            header = False
    part.unlink(missing_ok=True)
    target.with_name(target.name + ".part").unlink(missing_ok=True)
    combined.replace(target)
    return total


@contextmanager
def scoped_projection(db, predicate):
    """Use the normal scoring views with small, physically filtered join inputs."""
    tables = ("labels", "words", "word_scores", "pair_facts", "domain_facts", "exact_mark_summary")
    try:
        db.execute(f"CREATE TEMP TABLE labels AS SELECT * FROM main.labels WHERE {predicate}")
        for name in ("words", "word_scores"):
            db.execute(f"CREATE TEMP TABLE {name} AS SELECT x.* FROM main.{name} x SEMI JOIN "
                       "(SELECT DISTINCT word_id FROM temp.main.labels) ids USING(word_id)")
        for name in ("pair_facts", "domain_facts"):
            db.execute(f"CREATE TEMP TABLE {name} AS SELECT x.* FROM main.{name} x SEMI JOIN temp.main.labels USING(label)")
        db.execute("""CREATE TEMP TABLE exact_mark_summary AS SELECT x.* FROM main.exact_mark_summary x
                      SEMI JOIN (SELECT DISTINCT replace(label,'-','') AS label FROM temp.main.labels) needles USING(label)""")
        yield
    finally:
        for name in reversed(tables):
            db.execute(f"DROP TABLE IF EXISTS temp.main.{name}")


def stage_for_exports(db, work, minimum_labels=1000000):
    population, = db.execute("SELECT count(*) FROM labels").fetchone()
    if population < minimum_labels:
        return None
    views = db.execute("""SELECT view_name,sql FROM duckdb_views()
        WHERE view_name IN ('label_quality','candidate_components','score_inventory','all_candidates') ORDER BY view_name""").fetchall()
    bulk_revision = db.execute("SELECT * FROM bulk_coverage ORDER BY source,extension").fetchall()
    scope = fingerprint(["publication-v4", views, bulk_revision, read_json(work / "screen.json", {}),
                         read_json(work / "trademarks.json", {}), read_json(work / "inventory.json", {}).get("label_hash")])
    parent = work / "publication-cache"
    parent.mkdir(exist_ok=True)
    result = parent / scope
    timer = time.monotonic()
    if not (result / "manifest.json").is_file():
        result.mkdir(exist_ok=True)
        db.execute("SET partitioned_write_max_open_files=32")
        counts = []
        remaining = []
        for index, span in enumerate(LABEL_SHARDS):
            target, receipt = result / f"shard={index}", result / f"shard-{index}.json"
            if target.is_dir() and receipt.is_file():
                counts.append(read_json(receipt)["rows"])
            else:
                remaining.append((index, span))
        for index, span in remaining:
            target = result / f"shard={index}"
            receipt = result / f"shard-{index}.json"
            temporary = result / f"transfer-{index}-{uuid4().hex[:8]}"
            temporary.mkdir()
            filter_keys = ",".join(literal(char) for char in span)
            with scoped_projection(db, f"left(label,1) IN ({filter_keys})"):
                amount = db.execute(f"""COPY (SELECT * FROM all_candidates)
                    TO {file_literal(temporary / 'candidates.parquet')} (FORMAT PARQUET, COMPRESSION ZSTD, ROW_GROUP_SIZE 65536)""").fetchone()[0]
            if target.is_dir():
                target.rename(result / f"incomplete-{index}-{uuid4().hex[:8]}")
            temporary.replace(target)
            write_json(receipt, {"rows": amount})
            counts.append(amount)
            print(f"Staged {sum(counts):,} candidate rows across {index+1}/{len(LABEL_SHARDS)} partitions", flush=True)
        count = sum(counts)
        if count != population * db.execute("SELECT count(*) FROM extensions").fetchone()[0]:
            raise RuntimeError("Parquet export staging did not include every candidate")
        db.execute(f"COPY (SELECT DISTINCT split_part(domain,'.',1) AS label FROM verification_events) "
                   f"TO {file_literal(result / 'checked-labels.parquet')} (FORMAT PARQUET)")
        write_json(result / "manifest.json", {"rows": count})
        note_stage(work, "publication_stage", timer, rows=count, bytes=sum(p.stat().st_size for p in staged_parquet(result)))
        print(f"Staged {count:,} candidate rows in {time.monotonic()-timer:.1f}s", flush=True)
    parquet_sources = file_list(staged_parquet(result))
    # The bulk and word inputs are immutable in this cache. Only labels touched by
    # live checks need rescoring, including both extensions and expired checks.
    db.execute(f"""CREATE OR REPLACE TEMP TABLE export_changed_labels AS
        SELECT split_part(domain,'.',1) AS label FROM verification_events
        UNION SELECT label FROM read_parquet({file_literal(result / 'checked-labels.parquet')})""")
    with scoped_projection(db, "label IN (SELECT label FROM export_changed_labels)"):
        db.execute("CREATE OR REPLACE TEMP TABLE export_checked_candidates AS SELECT * FROM all_candidates")
    db.execute(f"""CREATE OR REPLACE TEMP VIEW export_candidates AS
        SELECT p.* FROM read_parquet({parquet_sources},hive_partitioning=false) p
        ANTI JOIN export_changed_labels c USING(label)
        UNION ALL SELECT * FROM export_checked_candidates""")
    return result


def staged_parquet(root):
    return [*sorted(root.glob("shard=*/*.parquet")), *sorted(root.glob("shard=*/score_band=*/*.parquet"))]


def export_staged_ranking(db, partition_root, target):
    if any(partition_root.glob("shard=*/*.parquet")):
        return export_ranked(db, f"SELECT * FROM export_candidates WHERE {VIABLE_FILTER}", target)
    combined = target.with_name(target.name + ".assembled")
    fragment = target.with_name(target.name + ".fragment")
    groups = defaultdict(list)
    for group in partition_root.glob("shard=*/score_band=*"):
        groups[int(group.name.split("=")[1])].append(group / "*.parquet")
    for band, in db.execute("SELECT DISTINCT floor(overall_score)::INTEGER FROM export_checked_candidates WHERE overall_score IS NOT NULL").fetchall():
        groups.setdefault(band, [])
    count, header = 0, True
    with combined.open("wb") as stream:
        def append_rows(query, first):
            amount = copy_query(db, f"{query} ORDER BY {RANK_ORDER}", fragment, "csv", header=first)
            with fragment.open("rb") as chunk:
                shutil.copyfileobj(chunk, stream, length=4 * 1024 * 1024)
            return amount

        for band, paths in sorted(groups.items(), reverse=True):
            if band == -1:
                continue
            overlay = f"SELECT * FROM export_checked_candidates WHERE floor(overall_score)={band}"
            stable = f"SELECT p.* FROM read_parquet({file_list(paths)}, hive_partitioning=false) p ANTI JOIN export_changed_labels USING(label)"
            rows = f"{stable} UNION ALL {overlay}" if paths else overlay
            query = f"SELECT * FROM ({rows}) banded WHERE {VIABLE_FILTER}"
            try:
                count += append_rows(query, header)
            except duckdb.OutOfMemoryException:
                print(f"Sorting score band {band} in smaller ranges", flush=True)
                for high in range(10, 0, -1):
                    count += append_rows(f"{query} AND overall_score>={band + (high - 1) / 10:.1f} "
                                         f"AND overall_score<{band + high / 10:.1f}", header)
                    header = False
            header = False
    if header:
        return copy_query(db, "SELECT * FROM export_candidates WHERE false", target, "csv")
    fragment.unlink(missing_ok=True)
    combined.replace(target)
    return count


def export_files(db, work, only=None):
    destination = work / "output"
    started = time.monotonic()
    storage = stage_for_exports(db, work) if not only or "ranked_company_names" in only else None
    relation = "export_candidates" if storage else "all_candidates"
    queries = {
        "all_candidates": "SELECT * FROM all_candidates",
        "registered_domains": "SELECT * FROM all_candidates WHERE availability_status='REGISTERED'",
        "potentially_available": "SELECT * FROM all_candidates WHERE availability_status='POTENTIALLY_AVAILABLE'",
        "confirmed_available": f"SELECT * FROM all_candidates WHERE availability_status IN {OPEN} ORDER BY {RANK_ORDER}",
        "dual_extension_available": f"""SELECT a.*, b.domain AS ai_domain, b.registrar AS ai_registrar,
           b.registration_price_usd AS ai_registration_price_usd, b.renewal_price_usd AS ai_renewal_price_usd,
           b.minimum_registration_years AS ai_minimum_registration_years, b.initial_term_price_usd AS ai_initial_term_price_usd,
           b.verification_timestamp AS ai_verification_timestamp, b.premium_domain AS ai_premium_domain
           FROM all_candidates a JOIN all_candidates b USING(label)
           WHERE a.extension='com' AND b.extension='ai' AND a.both_extensions_available
             AND a.availability_status IN {OPEN} AND b.availability_status IN {OPEN}
           ORDER BY a.overall_score DESC NULLS LAST, a.label""",
        "single_word_domains": f"SELECT * FROM all_candidates WHERE prefix='' AND suffix='' AND lexical_single_word AND availability_status IN {AVAILABLE_OR_POTENTIAL}",
        "premium_domains": f"SELECT * FROM all_candidates WHERE availability_status='PREMIUM_AVAILABLE' ORDER BY {RANK_ORDER}",
        "ranked_company_names": f"SELECT * FROM all_candidates WHERE {VIABLE_FILTER}",
        "verification_failures": """SELECT * FROM all_candidates WHERE verification_issue IS NOT NULL AND
          (availability_status IN ('UNKNOWN','VERIFICATION_FAILED') OR contains(verification_issue,'omitted'))""",
    }
    extension_count, = db.execute("SELECT count(*) FROM extensions").fetchone()
    if not only or any(name.startswith("top_") for name in only):
        db.execute(f"CREATE OR REPLACE TEMP TABLE export_top_names AS SELECT * FROM {relation} WHERE {VIABLE_FILTER} "
                   f"ORDER BY {RANK_ORDER} LIMIT {max(10000, 25 * extension_count)}")
    for cutoff in (10000, 1000, 100):
        queries[f"top_{cutoff}"] = f"SELECT * FROM export_top_names ORDER BY {RANK_ORDER} LIMIT {cutoff}"
    queries["top_25"] = f"""SELECT * FROM export_top_names
       QUALIFY row_number() OVER (PARTITION BY label ORDER BY overall_score DESC NULLS LAST, extension DESC)=1
       ORDER BY {RANK_ORDER} LIMIT 25"""
    order = ("top_25", "top_100", "top_1000", "top_10000", "confirmed_available", "dual_extension_available",
             "premium_domains", "verification_failures", "registered_domains", "single_word_domains",
             "all_candidates", "potentially_available", "ranked_company_names")
    if only and not set(only) <= set(order):
        raise ValueError(f"Unknown export names: {set(only) - set(order)}")
    ledger = read_json(work / "export_receipts.json", {})
    revisions = read_json(work / "runtime.json", {}).get("rank", [])
    snapshot = fingerprint(["csv-v3", revisions[-1:] if revisions else [], read_json(work / "inventory.json", {}).get("label_hash")])
    for name in order:
        if only and name not in only:
            continue
        timer = time.monotonic()
        output = destination / f"{name}.csv"
        existing = ledger.get(name, {})
        if existing.get("snapshot") == snapshot and output.is_file() and output.stat().st_size == existing.get("bytes"):
            print(f"{output.name}: verified existing {existing['rows']:,} exported rows", flush=True)
            continue
        if name == "ranked_company_names" and storage:
            count = export_staged_ranking(db, storage, output)
        elif name == "ranked_company_names":
            count = export_ranked(db, queries[name], output)
        else:
            query = queries[name].replace("FROM all_candidates", f"FROM {relation}").replace("JOIN all_candidates", f"JOIN {relation}")
            count = copy_query(db, query, output, "csv")
        ledger[name] = {"rows": count, "bytes": output.stat().st_size, "written_at": now(),
                        "elapsed_seconds": round(time.monotonic() - timer, 3), "snapshot": snapshot}
        write_json(work / "export_receipts.json", ledger)
        print(f"{output.name}: {count:,} rows, {output.stat().st_size:,} bytes in {time.monotonic()-timer:.1f}s", flush=True)
    note_stage(work, "export", started, files=len(ledger))
    return ledger


def current_counts(db, work):
    result = inventory_counts(db)
    # Count defaults from the complete candidate universe and apply sparse exceptions.
    statuses = Counter()
    valid_labels = result["valid_labels"]
    for extension, datasets in db.execute("SELECT extension,datasets FROM coverage_status").fetchall():
        default = "POTENTIALLY_AVAILABLE" if datasets else "UNKNOWN"
        changes = db.execute("""SELECT f.availability_status,count(*) FROM (SELECT label FROM labels WHERE is_valid) l
                  JOIN domain_facts f USING(label)
                  WHERE f.extension=? GROUP BY f.availability_status""", [extension]).fetchall()
        statuses[default] += valid_labels - sum(amount for _, amount in changes)
        statuses.update(dict(changes))
    statuses["INVALID"] = result["invalid_candidates"]
    for state in ("REGISTERED", "RESERVED", "CONFIRMED_AVAILABLE", "PREMIUM_AVAILABLE", "POTENTIALLY_AVAILABLE", "UNKNOWN", "VERIFICATION_FAILED", "INVALID"):
        statuses.setdefault(state, 0)
    if sum(statuses.values()) != result["unique_candidates"]:
        raise RuntimeError("Availability totals do not reconcile with candidate rows")
    result["status_counts"] = dict(sorted(statuses.items()))
    result["screened_valid_domains"] = valid_labels * db.execute("SELECT count(*) FROM coverage_status WHERE datasets>0").fetchone()[0]
    result["confirmed_including_premium"] = statuses["CONFIRMED_AVAILABLE"] + statuses["PREMIUM_AVAILABLE"]
    result["dual_extension_names"], = db.execute(f"""SELECT count(*) FROM labels l JOIN pair_facts p USING(label)
           WHERE l.is_valid AND com_status IN {OPEN} AND ai_status IN {OPEN}""").fetchone()
    result["dual_standard_names"], = db.execute("""SELECT count(*) FROM (SELECT label FROM labels WHERE is_valid) l JOIN pair_facts p USING(label)
          WHERE com_status='CONFIRMED_AVAILABLE' AND ai_status='CONFIRMED_AVAILABLE'""").fetchone()
    result["network_checks"] = [dict(zip(("provider", "requests", "domain_slots", "completed"), row)) for row in db.execute("""
            SELECT provider,count(*),sum(domains_count),count(finished_at) FROM verification_requests GROUP BY provider ORDER BY provider""").fetchall()]
    result["authoritatively_queried_candidates"], = db.execute("""SELECT count(DISTINCT domain) FROM (SELECT label FROM labels WHERE is_valid) l
          JOIN verification_events v ON l.label=split_part(v.domain,'.',1)
          JOIN extensions e ON e.extension=split_part(v.domain,'.',2)
          WHERE provider IN ('cloudflare','porkbun','rdap') AND status<>'VERIFICATION_FAILED'""").fetchone()
    result["authoritatively_resolved_candidates"], = db.execute(f"""SELECT count(*) FROM (SELECT label FROM labels WHERE is_valid) l
          JOIN domain_facts f USING(label) JOIN extensions e USING(extension)
          WHERE live_providers IS NOT NULL AND availability_status IN ('REGISTERED','RESERVED','CONFIRMED_AVAILABLE','PREMIUM_AVAILABLE')""").fetchone()
    result["bulk_hit_counts"] = [dict(zip(("source", "extension", "matched_unique"), row)) for row in db.execute("""
            SELECT source,extension,count(*) FROM bulk_hits GROUP BY source,extension ORDER BY source,extension""").fetchall()]
    result["bulk_observed_unique_candidates"], = db.execute("SELECT count(*) FROM bulk_summary").fetchone()
    result["us_word_mark_index_rows"], = db.execute("SELECT count(*) FROM us_word_marks").fetchone()
    result["snapshot_at"] = now()
    result["external_api_cost_usd"] = 0
    write_json(work / "summary.json", result)
    return result


def write_sources(work, sources):
    inputs = work / "inputs"
    scanner = read_json(work / "screen.json", {}).get("source_scans", [])
    lexicon = read_json(work / "inventory.json", {}).get("dictionary_sources", [])
    investigations = read_json(work / "source_access.json", [])
    rows = []
    download_attempts = 0
    lookup = {entry["id"]: entry for entry in investigations}
    for source in sources:
        receipt = read_json(receipt_path(inputs, source), {})
        download_attempts += receipt.get("attempts", 0) + receipt.get("last_update_failure", {}).get("attempts", 0)
        info = next((item for item in lexicon if item["source"] == source["id"]), {})
        limited = lookup.get(source["id"], {})
        scans = [row for row in scanner if row["source"] == source["id"]]
        count = (max(item["total_input_rows"] for item in scans) if scans else info.get("records"))
        rows.append({"id": source["id"], "kind": source["kind"], "reference": source["reference"],
          "download_url": source.get("url"), "dataset_status": receipt.get("state") or ("ACQUIRED" if info else limited.get("dataset_status", "NOT_ACQUIRED")),
          "acquired_at": receipt.get("acquired_at") or limited.get("acquired_at"),
          "snapshot_date": snapshot_date(source, receipt), "published_last_modified": receipt.get("last_modified"),
          "coverage": source["coverage"], "evidence_type": source.get("evidence"), "license_restrictions": source["license"],
          "observed_rows": count, "com_rows": next((row["tld_rows"] for row in scans if row["extension"]=="com"),None),
          "ai_rows": next((row["tld_rows"] for row in scans if row["extension"]=="ai"),None),
          "bytes": receipt.get("bytes"), "sha256_or_version": receipt.get("sha256") or info.get("sha256"),
          "notes": receipt.get("detail") or limited.get("notes") or ("Public source used for local research" if receipt or info else None)})
    rows.extend(entry for entry in investigations if not any(s["id"] == entry["id"] for s in sources))
    output = work / "output" / "dataset_sources.csv"
    with output.with_suffix(".part").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({column: row.get(column) if row.get(column) is not None else "UNKNOWN" for column in writer.fieldnames})
    output.with_suffix(".part").replace(output)
    return download_attempts, len(rows)
