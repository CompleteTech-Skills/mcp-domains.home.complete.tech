import csv

import zstandard

from domain_discovery.__main__ import rank
from domain_discovery.inputs import file_hash, write_json
from domain_discovery.lexicon import normalize
from domain_discovery.model import INVENTORY_VERSION, build_inventory, connect, domain_sources, fingerprint, get_config
from domain_discovery.publish import copy_query, current_counts, export_files, export_staged_ranking, queue_domains, stage_for_exports
from domain_discovery.verification import Check, Reply, open_cache, save_reply, now


def store_checks(directory, provider, records):
    import time

    db = open_cache(directory / "verification.sqlite")
    with db:
        request = db.execute("INSERT INTO requests(provider,started_at,domains_count) VALUES (?,?,?)",
                             (provider, now(), len(records))).lastrowid
    save_reply(db, request, provider, Reply(records, "fixture", 200), time.monotonic())
    db.close()


def test_normalization_retains_valid_lexical_spelling():
    assert normalize("Éclair's") == "eclairs"
    assert normalize("Œuvre‑test") == "oeuvre-test"
    assert normalize("source code") == "sourcecode"
    assert normalize("1111-2222") is None
    assert normalize("ab Ж") is None


def test_inventory_exports_dedupes_and_classifies(tmp_path):
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    (inputs / "words.txt").write_text("vector\nvectorlab\nexample\nchromatogram\n" + "z" * 64 + "\n", encoding="utf-8")
    (inputs / "zone.txt").write_text("vector.com. 86400 IN NS ns.example.com.\nvector.com. 86400 IN NS ns2.example.com.\n", encoding="utf-8")
    (inputs / "observed.txt.zst").write_bytes(zstandard.ZstdCompressor().compress(b"vectorlab.ai\n"))
    vertices = inputs / "vertices.txt"
    vertices.write_bytes(b"1\tai.vectorlab\r\n")
    sources = [
        {"id": "dict", "kind": "dictionary", "format": "lines", "file": "words.txt", "trust": 3},
        {"id": "czds", "kind": "domains", "format": "zone", "file": "zone.txt", "snapshot": "2026-11-27",
         "extensions": ["com"], "evidence": "zone"},
        {"id": "observed", "kind": "domains", "format": "domains", "file": "observed.txt.zst", "snapshot": "2026-11-27",
         "extensions": ["ai"], "evidence": "observation"},
        {"id": "vertices", "kind": "domains", "format": "cc_vertices", "file": vertices.name, "snapshot": "2026-11-27",
         "extensions": ["ai"], "evidence": "observation"},
    ]
    config = get_config()
    store_checks(tmp_path, "cloudflare", {
        "chromatogram.com": Check("CONFIRMED_AVAILABLE", "fixture", 11.17, 11.17, "USD", 1, False),
        "chromatogram.ai": Check("PREMIUM_AVAILABLE", "fixture", 120, 110, "USD", 2, True),
        "vectorlabs.ai": Check("UNAVAILABLE", "reason ambiguous"),
        "vector-labs.ai": Check("VERIFICATION_FAILED", "transport failed"),
    })
    store_checks(tmp_path, "rdap", {"vector.ai": Check("RDAP_NOT_FOUND", "fixture")})
    with connect(tmp_path / "output" / "domains.duckdb", config) as db:
        label_hash, counts = build_inventory(db, tmp_path, sources, config)
        assert counts["generated_candidates"] == 110
        assert counts["duplicate_candidates"] == 2
        assert counts["invalid_candidates"] == 22
        # The earlier Python scanner cached zero matches for this vertex file.
        screen = tmp_path / "screen"
        screen.mkdir()
        old_key = fingerprint([INVENTORY_VERSION, label_hash, file_hash(vertices), ["ai"], "cc_vertices"])
        old_hits = screen / f"vertices-{old_key}.tsv"
        old_hits.touch()
        write_json(old_hits.with_suffix(".json"), [{
            "source": "vertices", "extension": "ai", "total_input_rows": 1,
            "decompressed_bytes": vertices.stat().st_size, "tld_rows": 0, "matched_rows": 0,
            "elapsed_seconds": 0, "engine": "Python streaming exact hash",
        }])
        domain_sources(db, tmp_path, sources, config, engine="python")
        assert db.execute(
            "SELECT source, label, extension FROM bulk_hits "
            "WHERE source IN ('observed', 'vertices') ORDER BY source"
        ).fetchall() == [("observed", "vectorlab", "ai"), ("vertices", "vectorlab", "ai")]
        rank(db, tmp_path, config, sources)
        candidates = dict(db.execute("SELECT domain,availability_status FROM all_candidates").fetchall())
        assert candidates["vector.com"] == "REGISTERED"
        assert candidates["vector.ai"] == "POTENTIALLY_AVAILABLE"
        assert candidates["vectorlab.ai"] == "UNKNOWN"
        assert candidates["vectorlabs.ai"] == "UNKNOWN"
        assert candidates["vector-labs.ai"] == "VERIFICATION_FAILED"
        assert candidates["example.com"] == "RESERVED"
        assert candidates["chromatogram.com"] == "CONFIRMED_AVAILABLE"
        assert candidates["chromatogram.ai"] == "PREMIUM_AVAILABLE"
        summary = current_counts(db, tmp_path)
        assert summary["dual_extension_names"] == 1
        assert summary["confirmed_including_premium"] == 2
        assert summary["screened_valid_domains"] == 86
        assert db.execute("SELECT initial_term_price_usd FROM all_candidates WHERE domain='chromatogram.ai'").fetchone()[0] == 230
        assert queue_domains(db, tmp_path / "compare.csv", 10, "compare") == 2
        exports = export_files(db, tmp_path)
        assert exports["all_candidates"]["rows"] == 108
        assert exports["dual_extension_available"]["rows"] == 1
        assert exports["premium_domains"]["rows"] == 1
        assert exports["verification_failures"]["rows"] == 2
        with (tmp_path / "output" / "ranked_company_names.csv").open(encoding="utf-8", newline="") as stream:
            scores = [float(row["overall_score"]) for row in csv.DictReader(stream)]
        assert scores == sorted(scores, reverse=True)
        stage = stage_for_exports(db, tmp_path, minimum_labels=0)
        staged = tmp_path / "ranked-from-parquet.csv"
        assert export_staged_ranking(db, stage, staged) == exports["ranked_company_names"]["rows"]
        with staged.open(encoding="utf-8", newline="") as stream:
            reader = csv.DictReader(stream)
            assert "score_band" not in reader.fieldnames
            assert [float(row["overall_score"]) for row in reader] == scores
        store_checks(tmp_path, "cloudflare", {"vectorlab.ai": Check("CONFIRMED_AVAILABLE", "new live result")})
        store_checks(tmp_path, "porkbun", {"chromatogram.com": Check("REGISTERED", "conflicting fixture")})
        rank(db, tmp_path, config, sources)
        assert stage_for_exports(db, tmp_path, minimum_labels=0) == stage
        refreshed = dict(db.execute(
            "SELECT domain, availability_status FROM export_candidates "
            "WHERE domain IN ('chromatogram.com', 'vectorlab.ai')"
        ).fetchall())
        assert refreshed == {"chromatogram.com": "UNKNOWN", "vectorlab.ai": "CONFIRMED_AVAILABLE"}
        assert db.execute("SELECT count(*) FROM export_candidates").fetchone() == (108,)
        query = "SELECT domain, availability_status FROM all_candidates WHERE domain='example.com'"
        assert copy_query(db, query, tmp_path / "one.jsonl", "json") == 1
        assert '"availability_status":"RESERVED"' in (tmp_path / "one.jsonl").read_text()
        assert copy_query(db, query, tmp_path / "one.parquet", "parquet") == 1


def test_configured_affixes_extensions_and_incremental_word_limits(tmp_path):
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    (inputs / "words.txt").write_text("vector\nvectorial\nmap\n", encoding="utf-8")
    sources = [{"id": "dict", "kind": "dictionary", "format": "lines", "file": "words.txt", "trust": 3}]
    config = get_config()
    config.update(extensions=["net", "io"], prefixes=["", "neo-"], suffixes=["", "-lab"], maximum_word_length=6)
    with connect(tmp_path / "output" / "domains.duckdb", config) as db:
        _, counts = build_inventory(db, tmp_path, sources, config)
        assert counts["generated_candidates"] == 8
        assert db.execute("SELECT label FROM labels ORDER BY label").fetchall() == [("neo-vector",), ("neo-vector-lab",), ("vector",), ("vector-lab",)]
        config["maximum_word_length"] = 10
        _, counts = build_inventory(db, tmp_path, sources, config)
        assert counts["generated_candidates"] == 16
        assert len(list((tmp_path / "lexicon").glob("*.parquet"))) == 1
