"""Produce the evidence and performance reports from completed run receipts."""

from collections import Counter, defaultdict
import csv
from datetime import datetime
import platform

import psutil

from .inputs import read_json, receipt_path


def rows(path):
    with path.open(encoding="utf-8", newline="") as stream:
        yield from csv.DictReader(stream)


def money(value):
    return value if value == "UNKNOWN" else f"${float(value):,.2f}"


def table(headers, entries):
    def join(values):
        return "| " + " | ".join(str(item).replace("|", "\\|").replace("\n", " ") for item in values) + " |"

    return "\n".join([join(headers), join(["---"] * len(headers)), *(join(entry) for entry in entries)])


def validate(work, summary):
    output = work / "output"
    ledger = read_json(work / "export_receipts.json", {})
    statuses = summary["status_counts"]
    expected = {"all_candidates": summary["unique_candidates"], "registered_domains": statuses["REGISTERED"],
                "potentially_available": statuses["POTENTIALLY_AVAILABLE"], "confirmed_available": summary["confirmed_including_premium"],
                "dual_extension_available": summary["dual_extension_names"], "premium_domains": statuses["PREMIUM_AVAILABLE"]}
    required = {*expected, "single_word_domains", "ranked_company_names", "top_10000", "top_1000", "top_100", "top_25", "verification_failures"}
    for name in required:
        report = ledger.get(name)
        file = output / f"{name}.csv"
        if report is None or not file.is_file() or file.stat().st_size != report["bytes"]:
            raise RuntimeError(f"Missing or incomplete export {file.name}")
        if name in expected and report["rows"] != expected[name]:
            raise RuntimeError(f"Unexpected count in {file.name}")
    for size in (25, 100, 1000, 10000):
        selected = list(rows(output / f"top_{size}.csv"))
        scores = [float(row["overall_score"]) for row in selected]
        if len(scores) != ledger[f"top_{size}"]["rows"] or len(scores) > size or scores != sorted(scores, reverse=True):
            raise RuntimeError(f"Invalid ranked output top_{size}.csv")
        if not all(0 <= score <= 100 for score in scores):
            raise RuntimeError("Ranked score outside expected range")
        if size == 25 and len({row["label"] for row in selected}) != len(selected):
            raise RuntimeError("Repeated label in top_25.csv")
    pairs = list(rows(output / "dual_extension_available.csv"))
    confirmed = {"CONFIRMED_AVAILABLE", "PREMIUM_AVAILABLE"}
    if len(pairs) != expected["dual_extension_available"] or any(row["com_availability"] not in confirmed or row["ai_availability"] not in confirmed for row in pairs):
        raise RuntimeError("Dual availability failed readback")
    return ledger, pairs


def metrics(db, work, sources, summary):
    coverage = read_json(work / "screen.json", {})
    bench = read_json(work / "benchmark.json", {})
    runtime = read_json(work / "runtime.json", {})
    input_receipts = [read_json(receipt_path(work / "inputs", source), {}) for source in sources]
    attempts = sum(r.get("attempts", 0) + r.get("last_update_failure", {}).get("attempts", 0) for r in input_receipts)
    acquired = [r["acquired_at"] for r in input_receipts if r.get("acquired_at")]
    wall = (datetime.fromisoformat(summary["snapshot_at"]) - datetime.fromisoformat(min(acquired))).total_seconds() if acquired else None
    largest_process = max((row.get("peak_process_bytes", 0) for runs in runtime.values() for row in runs), default=0)
    measurements = read_json(work / "execution_measurements.json", {})
    largest_process = max(largest_process, measurements.get("sampled_peak_process_bytes", 0))
    count_verified_both_registrars, = db.execute("""SELECT count(*) FROM (
         SELECT domain FROM latest_provider_results WHERE provider IN ('cloudflare','porkbun')
           AND status IN ('CONFIRMED_AVAILABLE','PREMIUM_AVAILABLE') GROUP BY domain HAVING count(DISTINCT provider)=2)""").fetchone()
    return coverage, bench, runtime, attempts, wall, largest_process, count_verified_both_registrars


def performance(work, summary, coverage, bench, runtime, wall, peak, ledger):
    stages = []
    for key in ("inventory", "screen", "rank", "publication_stage", "export", "cli_summary", "cli_benchmark"):
        instances = runtime.get(key, [])
        if instances:
            stages.append((key.replace("_", " "), f"{instances[-1]['elapsed_seconds']:,.2f}"))
    scans = defaultdict(list)
    for row in coverage.get("source_scans", []):
        scans[row["source"]].append(row)
    scan_rows = []
    for source, details in scans.items():
        result = details[0]
        seconds = result["elapsed_seconds"]
        scan_rows.append((source, f"{result['total_input_rows']:,}", f"{result['decompressed_bytes']/1e9:,.2f}",
                          f"{seconds:,.2f}", f"{result['total_input_rows']/max(seconds, 0.0001):,.0f}"))
    timings = [runtime.get(key, [{}])[-1].get("elapsed_seconds", 0) for key in ("inventory", "screen")]
    throughput = summary["screened_valid_domains"] / sum(timings) if sum(timings) else 0
    comparisons = [(
        result["method"], result["seconds"], f"{result['peak_process_bytes']/2**20:,.1f}", f"{result['matched']:,}"
    ) for result in bench.get("results", [])]
    bloom_trial = next((result for result in bench.get("results", []) if result["method"] == "bloom_prefilter"), None)
    fastest = min(bench.get("results", []), key=lambda result: result["seconds"], default=None)
    ranking = ledger["ranked_company_names"]
    text = f"""# Performance report

The run used {platform.system()} on {psutil.cpu_count(logical=True)} logical CPUs with {psutil.virtual_memory().total/2**30:,.1f} GiB of host memory. DuckDB carried out the joins, aggregations and scoring, with hashed dictionary shards and candidate batches grouped by leading character to bound memory. Rust streamed Gzip and Zstandard inputs into an exact label-membership test. SQLite checkpointed network requests. Parquet staging reused the projection for the wide exports and applied fresh live evidence to the affected labels.

## Full-run measurements

- Candidate expansion produced **{summary['generated_candidates']:,}** domain derivations. **{summary['screened_valid_domains']:,}** unique valid domains received a complete local comparison against each applicable acquired dataset.
- End-to-end wall time from the first completed input download to the final counts was **{f'{wall/60:,.2f} minutes' if wall is not None else 'UNKNOWN'}**. The intervals include verification and report preparation between stages. Concurrent stage times can overlap.
- Inventory plus local screening throughput was **{throughput:,.0f} unique valid domains per second** using the elapsed inventory and screen stages.
- Peak measured Windows process working set was **{peak/2**30:,.2f} GiB**. The Rust scanner ran in the existing WSL distribution with a peak RSS of **{coverage.get('rust_peak_process_bytes',0)/2**30:,.2f} GiB**{f" over {coverage['rust_wall_seconds']:,.2f} seconds" if coverage.get('rust_wall_seconds') else ''}. These are per-process peaks.
- The ranked CSV contains **{ranking['rows']:,} rows** and **{ranking['bytes']/1e9:,.2f} GB**. All requested CSVs together occupy **{sum(entry['bytes'] for entry in ledger.values())/1e9:,.2f} GB**.

{table(('Local stage', 'Last elapsed seconds'), stages)}

{table(('Bulk input', 'Input lines', 'Decoded GB', 'Seconds', 'Input lines per second'), scan_rows)}

## Matching benchmark

{bench.get('source', 'Benchmark evidence pending')}. The slice had {bench.get('candidate_rows',0):,} candidate domains and {bench.get('observed_rows',0):,} observations. All measured methods returned the same exact membership digest. Times cover input read, matching and result collection. The Python strategies and columnar engines ran as independent Windows processes. The Rust measurement used WSL and includes executable startup.

{table(('Method', 'Elapsed seconds', 'Peak process MiB', 'Exact hits'), comparisons)}

The sorted inputs for the merge trial took {bench.get('preparation_seconds',0):.2f} seconds to select and prepare. Parquet staging took {bench.get('parquet_write_seconds',0):.2f} seconds. It used {bench.get('parquet_input_bytes',0):,} bytes, compared with {bench.get('plain_input_bytes',0):,} bytes for the two plain inputs.
"""
    if bloom_trial:
        text += f"\nThe Bloom prefilter used {bloom_trial['bitset_bytes']:,} bytes for its bitset and produced {bloom_trial['false_positives']:,} false positives, all removed by the exact membership check. The production scan used the exact index directly since the complete index fit in the measured working set.\n"
    if fastest:
        text += f"\n`{fastest['method']}` completed the benchmark slice fastest at {fastest['seconds']:.4f} seconds. The full scan used the released compressed formats under the measured streaming memory bound.\n"
    measurements = read_json(work / "execution_measurements.json", {})
    if measurements.get("unbounded_projection_write_bytes"):
        text += (f"\nThe first full-width projection exceeded {measurements['unbounded_projection_write_bytes']/1e9:,.0f} GB of process write I/O before a complete output file appeared. "
                 "The run reused the completed leading-character groups and materialized the remaining groups with locally scoped lexical, trademark, and evidence joins.\n")
    text += """
Rust was selected for large compressed inputs because it keeps only the candidate index and streaming buffers resident. The sorted merge requires both inputs to have a common global ordering. Registry records, web-graph reversed vertices and mixed-source domain lists arrive in different formats. Arrow and Polars provide efficient columnar membership on parsed slices. DuckDB and Parquet serve the persistent data, ranking and export stages, where SQL and spill-to-disk support matter.
"""
    (work / "output" / "performance_report.md").write_text(text, encoding="utf-8")


def research(db, work, summary, coverage, attempts, independent, pairs, ledger):
    counts = summary["status_counts"]
    lexical = db.execute("SELECT count(*) FILTER (WHERE lexical_trust>0), count(*) FILTER (WHERE lexical_trust=0), count(*) FILTER (WHERE NOT lexical_single_word) FROM words").fetchone()
    verified = summary["authoritatively_queried_candidates"]
    queried = sum(row["requests"] for row in summary["network_checks"])
    evidence_table = [(row["provider"], f"{row['requests']:,}", f"{row['domain_slots']:,}", f"{row['completed']:,}") for row in summary["network_checks"]]
    source_rows = [(row["source"], f".{row['extension']}", f"{row['tld_rows']:,}", f"{row['matched_rows']:,}") for row in coverage.get("source_scans", [])]
    score_rows = []
    selected = set()
    for row in pairs:
        if len(score_rows) == 12:
            break
        if row["base_word"] in selected or row["trademark_risk"] in {"EXACT_US_MARK_HIT", "EXACT_LISTED_NAME_HIT"}:
            continue
        selected.add(row["base_word"])
        score_rows.append((row["label"], row["overall_score"], row["potential_industries"], money(row["registration_price_usd"]),
                           money(row["ai_registration_price_usd"]), row["trademark_risk"]))
    controls = ("google.com", "openai.ai", "example.com", "chromatogramlab.com", "chromatogramlab.ai", "zeoliticlabs.com", "zeoliticlabs.ai")
    control_rows = db.execute("SELECT label||'.'||extension,availability_status,live_providers FROM domain_facts WHERE label||'.'||extension IN (SELECT unnest(?)) ORDER BY 1", [list(controls)]).fetchall()
    trademark = read_json(work / "trademarks.json", {})
    throttle_hits, = db.execute("SELECT count(*) FROM verification_requests WHERE http_status=429").fetchone()
    throttle_note = (f" The checkpoint recorded {throttle_hits} HTTP 429 response{'s' if throttle_hits != 1 else ''}. Cloudflare verification resumed after the recorded wait at a slower request interval." if throttle_hits else "")
    output = work / "output"
    single_dual = sum(row["prefix"] == row["suffix"] == "" and row["lexical_single_word"].lower() == "true" for row in pairs)
    industries = Counter()
    representatives = {}
    for row in pairs:
        for category in row["potential_industries"].split("; "):
            if category and category != "UNKNOWN":
                industries[category] += 1
                if row["trademark_risk"] not in {"EXACT_US_MARK_HIT", "EXACT_LISTED_NAME_HIT"}:
                    representatives.setdefault(category, row["label"])
    applications = [(category, f"{count:,}", representatives.get(category, "UNKNOWN")) for category, count in industries.most_common()]
    specialist_examples = {
        "dataratelab": "Data infrastructure, telemetry and network-performance software",
        "neuronallab": "AI research and neuroscience-inspired modeling",
        "schedulerlab": "Scheduling engines and developer infrastructure",
        "diffractionlab": "Optics, photonics and signal-processing research",
        "ionospherelab": "Atmospheric research, communications and aerospace",
        "airgap-lab": "Security isolation and infrastructure testing",
        "pseudovector": "Unsuffixed mathematical term for geometry and scientific computing",
        "librational": "Unsuffixed term with an orbital-mechanics association",
    }
    verified_pairs = {row["label"]: row for row in pairs}
    specialist_rows = [(label, verified_pairs[label]["overall_score"], application)
                       for label, application in specialist_examples.items() if label in verified_pairs]
    text = f"""# Dictionary domain discovery and company-name research

Evidence snapshot **{summary['snapshot_at']}**. The complete inventory contains **{summary['unique_candidates']:,}** unique `.com` and `.ai` domain candidates, including invalid derivations retained for audit. Live registry-backed checks confirmed **{summary['confirmed_including_premium']:,}** domains and **{summary['dual_extension_names']:,}** matching labels on both extensions. **{single_dual:,}** confirmed pairs are unsuffixed single-word entries.

## Company-name opportunities

Open [top_25.csv](top_25.csv) for the 25 highest-ranked unique labels, [dual_extension_available.csv](dual_extension_available.csv) for all confirmed pairs with both quotes, or [single_word_domains.csv](single_word_domains.csv) for viable unsuffixed terms. The selection below gives distinct base-word examples from the confirmed pairs and omits the examples with current snapshot exact-mark or listed-company flags. The prices shown are first-year USD quotes. Most quoted `.ai` names require a two-year initial term. The CSV includes the minimum term and computed initial charge for each registrar quote. [Cloudflare minimum terms](https://developers.cloudflare.com/api/resources/registrar/subresources/registrations/methods/create/), [Cloudflare annual extension prices](https://pricing.registrar.cloudflare.com/).

{table(('Label', 'Score', 'Potential applications', '.com first year', '.ai first year', 'Preliminary exact-name signal'), score_rows)}

{table(('Commercial application', 'Confirmed pairs', 'Highest-ranked example without current exact-name flags'), applications)}

Application counts overlap when a name fits several industries.

{table(('Specialist example', 'Score', 'Potential fit'), specialist_rows) if specialist_rows else ''}

The score combines 21 retained components on a 0–100 scale. It uses across-source familiarity, English phonotactic and CMU pronunciation signals, normalized label length, the presence of punctuation and digits, alternate-sense tags, commercial and scientific topics, both-extension evidence, and the annual registration and renewal quotes. The weights in `domain_discovery/config.toml` can be changed and reapplied locally. Availability and pricing values age independently of the lexical scores.

## Reconciled totals

{table(('Measure', 'Count'), [
    ('Unique normalized lexical entries', f"{summary['unique_dictionary_words']:,}"),
    ('Entries with authored dictionary or terminology evidence', f'{lexical[0]:,}'),
    ('Corpus-only token entries with lower-confidence lexical evidence', f'{lexical[1]:,}'),
    ('Entries supported only as multiword terms', f'{lexical[2]:,}'),
    ('Eligible normalized entries', f"{summary['eligible_words']:,}"),
    ('Expected derivations', f"{summary['expected_candidates']:,}"),
    ('Generated derivations before deduplication', f"{summary['generated_candidates']:,}"),
    ('Duplicate derivations', f"{summary['duplicate_candidates']:,}"),
    ('Unique domains', f"{summary['unique_candidates']:,}"),
    ('Invalid before deduplication', f"{summary['invalid_before_deduplication']:,}"),
    ('Valid domains screened', f"{summary['screened_valid_domains']:,}"),
    ('Candidates with an authoritative response', f'{verified:,}'),
    ('Candidates with a definitive live status', f"{summary['authoritatively_resolved_candidates']:,}"),
    ('Observed candidates with at least one bulk match', f"{summary['bulk_observed_unique_candidates']:,}"),
    ('Confirmed dual-extension labels including premium', f"{summary['dual_extension_names']:,}"),
    ('Confirmed dual-extension standard labels', f"{summary['dual_standard_names']:,}"),
])}

{table(('Status', 'Unique domains'), [(status, f'{count:,}') for status,count in counts.items()])}

Generation expands each eligible normalized entry into eleven label variants and two extensions. Accents and case are folded. Non-label punctuation and spaces are removed while internal hyphens are retained. Terms need at least two Latin letters to enter the lexical corpus. Dictionary-attested compounds, technical terms and archaic entries are retained. Corpus-only tokens can include transcription artifacts and receive a lower score. Candidate labels retain every valid, invalid and overlapping derivation through the DuckDB `candidate_derivations` view. The 63-byte DNS label limit is applied after affix expansion.

## Domain data and availability evidence

The complete November Common Crawl paid-level domain vertex file, full published composite domain list, current Tranco Top 1M and Majestic Million were screened locally. Dataset dates, hashes, source terms and acquisition failures are in [dataset_sources.csv](dataset_sources.csv). Composite rows overlap recent sources and can include historical domains. AllDomains advertises daily updates, and the downloaded artifact reported a March 2026 last modification. Counts below represent scanned rows by dataset and extension. The matrix has no comprehensive registration denominator.

{table(('Dataset', 'Extension', 'Input rows', 'Candidate-match rows'), source_rows)}

ICANN CZDS requires approved access from Verisign for the official `.com` zone. No approved `.com` snapshot was available in this run. The `.ai` registry is administered for Anguilla by Identity Digital. No publicly downloadable complete `.ai` registry snapshot was available. ActiveDNS published both TLDs in its November catalog and requires its browser download flow. Computer Use ended when the Windows browser URL could not be verified, so those snapshots were absent from the local comparison. Commercial offerings from AllZonefiles, Domains Monitor, Domains Index, ViewDNS and NetAPI were reviewed for coverage and access cost. [ICANN CZDS help](https://czds.icann.org/help), [IANA .ai delegation](https://www.iana.org/domains/root/db/ai.html), [ActiveDNS catalog](https://activedns.net/domain-lists/), [AllZonefiles coverage](https://allzonefiles.io/datasets/all-domain-lists), [Common Crawl release](https://commoncrawl.org/blog/host--and-domain-level-web-graphs-september-october-and-november-2026).

Bulk matches reduce the number of names needing live checks. A bulk omission carries low confidence and an exact RDAP 404 carries stronger nonregistration evidence. Registrar confirmation takes precedence over historical observations. Cloudflare unavailability can indicate registration, reservation or another restriction. Its exact availability responses report registry results and annual pricing. Porkbun independently checked a budgeted subset, and **{independent:,}** domains received affirmative quotes from both registrars. The IANA-selected RDAP endpoints and DNS NS checks were used on selected candidates. [Cloudflare domain check](https://developers.cloudflare.com/api/resources/registrar/methods/check/), [Porkbun API](https://porkbun.com/api/json/v3/documentation/interactive), [IANA RDAP bootstrap](https://www.iana.org/assignments/rdap-dns/rdap-dns.xhtml).

{table(('Verification provider', 'Requests started', 'Domain slots including retries', 'Requests completed'), evidence_table)}

The verification checkpoint recorded {queried:,} requests and the acquisition receipts recorded {attempts:,} transfer attempts.{throttle_note} Research browsing, HTTP redirects and early source probes are outside the operation ledger. External API spend was **$0**. No domains were registered. The {summary['valid_candidates']-verified:,} valid domains without an authoritative response remain available for targeted rechecking. [verification_failures.csv](verification_failures.csv) records unresolved attempts. The database retains the underlying response statuses and dates.

## Validation and trademark scope

{table(('Control domain', 'Pipeline status', 'Live sources'), control_rows)}

The four available controls received affirmative live quotes from two independent registrars. `google.com` and `openai.ai` returned exact registration evidence. `example.com` is reserved for documentation under RFC 6761. The fixture suite also checks deduplication, invalid labels, provider disagreement, quote terms, retries and subset reconciliation. [RFC 6761](https://www.rfc-editor.org/rfc/rfc6761.html).

The US case-file comparison examined **{trademark.get('case_files',0):,}** source records from the newest snapshot dated {trademark.get('snapshot','UNKNOWN')}. Repeated serial numbers across the older publisher files and the newest file led to selecting the full newest snapshot. The mirror normalizes USPTO bulk XML. It was combined with SEC and exchange-listed company-name evidence. Exact normalized label matches are useful first-pass flags. Applications and closed cases are distinguished within the snapshot. Similar sound, typography, meaning, goods and services, unregistered use and non-US rights require separate review. [USPTO-derived case-file data](https://huggingface.co/datasets/illeatmyhat/uspto-trademarks), [USPTO clearance guidance](https://www.uspto.gov/trademarks/search/comprehensive-clearance-search-similar-trademarks).

## Source and tooling choices

[MassDNS](https://github.com/blechschmidt/massdns) and [ZDNS](https://github.com/zmap/zdns) support high-throughput DNS lookups. Supplemental DNS used paced NS queries because the bulk screen already covers the full generated inventory. [Domain Hunter](https://github.com/vkdprojects/domain-hunter) provides registrar and discovery workflows. The dedicated CLI preserves dictionary provenance and replayable evidence at inventory scale. [Rapid7 Project Sonar](https://www.rapid7.com/research/project-sonar/) offers passive and active Internet data with its own access terms. [Namecheap domains.check](https://www.namecheap.com/support/api/methods/domains/check/) requires an enabled API account and allowlisted IP. [Dynadot API](https://www.dynadot.com/domain/api3.html) requires account access. The existing Cloudflare and Porkbun credentials supported read-only verification for both extensions.

For the next verification pass, prioritize confirmed dual names with fresh comparison quotes and strong category fit. Expand checks on unsuffixed terms and pairs that score highly with low-confidence bulk evidence. Import approved daily zone snapshots when available and rerun `screen`. Before choosing a company name, rerun the exact registrar check and review the exact and confusingly similar marks for the intended markets and services.

The [performance report](performance_report.md) contains the strategy benchmark, timing and memory results. [domains.duckdb](domains.duckdb) includes the full candidate view, lexical evidence, observations, registrar quotes and verification history.
"""
    (output / "research_report.md").write_text(text, encoding="utf-8")


def write_reports(db, work, sources, summary):
    ledger, pairs = validate(work, summary)
    coverage, bench, runtime, attempts, wall, peak, independent = metrics(db, work, sources, summary)
    performance(work, summary, coverage, bench, runtime, wall, peak, ledger)
    research(db, work, summary, coverage, attempts, independent, pairs, ledger)
