# Dictionary domain discovery

The CLI normalizes full English lexical datasets, generates configurable domain labels, streams public or approved registry data against the inventory, and ranks candidates with retained evidence and independent score components. Registrar operations are read-only.

## Install and run

Use Python 3.13 from the repository root. The input and output directory defaults to `research/dictionary-discovery/`. Keep the downloaded inputs, verification checkpoint, and generated outputs in this local directory.

```powershell
uv venv --python 3.13 research/dictionary-discovery/.venv
$domainPython = 'research/dictionary-discovery/.venv/Scripts/python.exe'
uv pip install --python $domainPython -r domain_discovery/requirements.txt
& $domainPython -m domain_discovery acquire --workers 4
cargo build --locked --release --manifest-path domain_discovery/scanner/Cargo.toml
& $domainPython -m domain_discovery build
& $domainPython -m domain_discovery screen
& $domainPython -m domain_discovery rank
& $domainPython -m domain_discovery queue research/dictionary-discovery/pairs.csv --mode pairs --limit 2000
& $domainPython -m domain_discovery verify --provider cloudflare --env-file .env --queue research/dictionary-discovery/pairs.csv --limit 2000
& $domainPython -m domain_discovery rank
& $domainPython -m domain_discovery export
& $domainPython -m domain_discovery summary
& $domainPython -m domain_discovery benchmark
& $domainPython -m domain_discovery report
& $domainPython -m pytest -q domain_discovery/tests
```

On Linux use the virtual environment’s `bin/python`. The native scanner is optional. Without it, the CLI uses Python streaming. If Windows lacks the MSVC linker, build the scanner in an existing Ubuntu WSL distribution and pass its Linux executable path to `screen` or `run-local`.

```powershell
wsl.exe -d Ubuntu -- bash -lc 'CARGO_TARGET_DIR=/tmp/dictionary-domain-scanner cargo build --locked --release --manifest-path domain_discovery/scanner/Cargo.toml'
& $domainPython -m domain_discovery screen --engine wsl --scanner /tmp/dictionary-domain-scanner/release/dictionary-domain-scan
& $domainPython -m domain_discovery benchmark --wsl-scanner /tmp/dictionary-domain-scanner/release/dictionary-domain-scan
```

`run-local` runs the build, screen, rank, export and summary stages over existing inputs. Use `stage` after an initial ranking to prepare the wide export while registrar checks run. A subsequent `rank` and `export` rescans the labels affected by live checks, including both extensions. The full inventory CSVs can consume tens of gigabytes. `export --only top_25 dual_extension_available` writes the two shortlists. `--work`, `--config` and `--sources` are global options that precede the command.

## Data updates and filtering

- `acquire` fetches public sources in `sources.json`. Select source IDs to update only those artifacts and pass `--force` to refresh existing downloads. Change dated URLs and matching snapshot dates together in a copied source catalog. Acquisition receipts persist the source hash, bytes, date and transfer outcome. Interrupted downloads resume when the source supports byte ranges and supplies an entity tag.
- `import czds_com <path-to-com.zone.gz> --snapshot YYYY-MM-DD` stages an approved daily `.com` zone file. `import registry_ai_zone`, `import activedns_com` and `import activedns_ai` accept the corresponding files. Supply `--sha256` when you have a publisher checksum. Keep the terms attached to each input when sharing outputs.
- `config.toml` defines extensions, prefixes, suffixes, word length bounds, concurrency, memory and scoring weights. The optional `maximum_word_length` applies to normalized base words before suffix expansion. A name with a label longer than 63 bytes remains in the master inventory with `INVALID` status. Other label constraints and exact collisions are also accounted for. `candidate_derivations` retains the link from each deduplicated label to all input words and affixes. `dictionary_entries` retains original spelling, source, definition and frequency evidence.
- Dictionary entries and bulk scan matches are cached by input fingerprint. Updating a source reuses unchanged lexical inputs and cached verification. A change to the generated label set triggers a new complete bulk comparison against each input. A zone-only update reuses the lexical build and previous checks. Weight-only changes require `rank` and `export`.

## Evidence and comparisons

Queue modes `pairs`, `single`, and `best` prioritize candidate labels. `research`, `science`, `technology` and `infrastructure` favor the applicable specialist scores while preserving pair checks. `--priority-file` takes one normalized term per line and expands eligible terms through the configured affixes. `rdap` selects ambiguous registrar responses, `dns` selects unresolved domain observations, and `premium` selects cases where Cloudflare did not quote a premium price. `compare` selects confirmed dual-extension labels for independent checks. Passing an explicit list of domain arguments or a file with a `domain` column works too.

```powershell
& $domainPython -m domain_discovery verify --provider rdap --limit 2 example.com example.ai
& $domainPython -m domain_discovery verify --provider porkbun --env-file .env --limit 2 example.com example.ai
& $domainPython -m domain_discovery rank
& $domainPython -m domain_discovery compare example.com example.ai
```

Set `CLOUDFLARE_ACCOUNT_ID` and `CLOUDFLARE_API_TOKEN` for Cloudflare and `PORKBUN_API_KEY` and `PORKBUN_SECRET_API_KEY` for Porkbun. The CLI can read those values from the existing `.env` file. `verification.sqlite` retains every request, per-domain response, temporary service limit and per-provider lease. Rerun the same queue after interruption to skip usable cached evidence. Use `--recheck-available` to recheck names with a current availability quote, and adjust `cache_hours` to select an evidence horizon. RDAP uses IANA’s bootstrap. DNS is a bounded NS-record check.

`CONFIRMED_AVAILABLE` and `PREMIUM_AVAILABLE` require a positive registry-backed registrar response. `REGISTERED` requires an exact RDAP registration, a registry zone delegation, or an explicit positive registrar registration identification. RFC 6761 and explicit registry/registrar reservation signals support `RESERVED`. Nonappearance in a bulk source or a structured RDAP 404 can support `POTENTIALLY_AVAILABLE`. Observed names, ambiguous unavailability and conflicting evidence can produce `UNKNOWN`. `VERIFICATION_FAILED` identifies transport, provider or payload failures with no conclusive override. Evidence ages out of the ranked snapshot by default after 24 hours. Raw evidence remains queryable.

`registrar_quotes` lists all fresh affirmative provider responses. The displayed USD registration price is the first-year quote and the renewal price is annual. The initial term cost includes additional required years using the annual renewal quote. Standard and premium registrations both count as affirmative in the dual-extension view. Quotes are point-in-time results.

## Queries and exports

```powershell
& $domainPython -m domain_discovery query "SELECT domain, overall_score, registration_price_usd FROM all_candidates WHERE both_extensions_available ORDER BY overall_score DESC LIMIT 25"
& $domainPython -m domain_discovery export --format parquet --path research/dictionary-discovery/confirmed.parquet --sql "SELECT * FROM all_candidates WHERE availability_status IN ('CONFIRMED_AVAILABLE','PREMIUM_AVAILABLE')"
& $domainPython -m domain_discovery export --format json --path research/dictionary-discovery/pairs.jsonl --sql "SELECT label, com_status, ai_status FROM pair_facts WHERE com_status='CONFIRMED_AVAILABLE' AND ai_status='CONFIRMED_AVAILABLE'"
```

CSV writes SQL `NULL` as `UNKNOWN`. JSON Lines and Parquet use native nulls. CSV definitions are capped at 300 characters and scores display two decimal places. Full source glosses and citations are in `dictionary_entries`, `words` and `dataset_sources.csv`. `top_25.csv` contains one best-scoring row per label. The other top files contain ranked domain rows.

The score is the weighted mean of individually retained 0–100 components. Missing component values contribute a neutral 50. Technology and industry fit use lexical tags and stem patterns. Pronounceability uses CMU coverage and letter statistics. A term’s exact normalized hit in the US trademark snapshot or listed-company data is a preliminary conflict flag. The snapshot and match method have limited jurisdiction and scope.
