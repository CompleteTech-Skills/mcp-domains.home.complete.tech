"""Translate observations and registrar checks into explicit availability states."""

from contextlib import closing
import time

import pyarrow as pa

from .model import literal, note_stage, values
from .verification import RESERVED, open_cache, utc_after


def copy_table(db, cache, name, sql):
    cursor = cache.execute(sql)
    names = [column[0] for column in cursor.description]
    rows = cursor.fetchall()
    schema = {
        "request_id": pa.int64(), "domains_count": pa.int64(), "http_status": pa.int32(),
        "registration_price": pa.float64(), "renewal_price": pa.float64(), "minimum_years": pa.int32(),
        "premium": pa.int8(), "elapsed_seconds": pa.float64(),
    }
    table = pa.table({name: pa.array([row[i] for row in rows], type=schema.get(name, pa.string()))
                      for i, name in enumerate(names)})
    db.register("checkpoint_transfer", table)
    db.execute(f"CREATE OR REPLACE TABLE {name} AS SELECT * FROM checkpoint_transfer")
    db.unregister("checkpoint_transfer")


def refresh_evidence(db, work, config):
    start = time.monotonic()
    with closing(open_cache(work / "verification.sqlite")) as cache:
        cache.execute("BEGIN")
        copy_table(db, cache, "verification_requests", "SELECT * FROM requests")
        copy_table(db, cache, "verification_events", "SELECT * FROM checks")
        copy_table(db, cache, "verification_limits", "SELECT * FROM provider_limits")
    freshness = literal(utc_after(-3600 * config["cache_hours"]))
    db.execute(f"""CREATE OR REPLACE TABLE latest_provider_results AS
        SELECT * FROM verification_events WHERE checked_at >= {freshness}
        QUALIFY row_number() OVER (PARTITION BY domain, provider ORDER BY
            status='VERIFICATION_FAILED', checked_at DESC, request_id DESC)=1""")
    db.execute("""CREATE OR REPLACE VIEW registrar_quotes AS
        SELECT domain, provider AS registrar, checked_at, status, registration_price, renewal_price, currency,
               minimum_years, premium::BOOLEAN AS premium,
               CASE WHEN minimum_years=1 THEN registration_price
                    WHEN minimum_years>1 THEN round(registration_price+(minimum_years-1)*renewal_price, 2) END AS initial_term_price
        FROM latest_provider_results WHERE provider IN ('cloudflare','porkbun')
          AND status IN ('CONFIRMED_AVAILABLE','PREMIUM_AVAILABLE')""")
    db.execute("""CREATE OR REPLACE TEMP TABLE live_signals AS
        SELECT split_part(domain, '.', 1) AS label, split_part(domain, '.', 2) AS extension,
               bool_or(status IN ('CONFIRMED_AVAILABLE','PREMIUM_AVAILABLE')) AS available,
               bool_or(status='REGISTERED') AS registered,
               bool_or(status='RESERVED') AS reserved,
               bool_or(status='UNAVAILABLE') AS unavailable,
               bool_or(status='RDAP_NOT_FOUND') AS rdap_negative,
               bool_or(status='DELEGATION_OBSERVED') AS dns_positive,
               bool_or(status='DNS_NEGATIVE') AS dns_negative,
               bool_or(status='INCONCLUSIVE') AS inconclusive,
               bool_or(status='VERIFICATION_FAILED') AS failed,
               max(checked_at) AS checked_at,
               max(checked_at) FILTER (WHERE status IN ('CONFIRMED_AVAILABLE','PREMIUM_AVAILABLE')) AS availability_at,
               max(checked_at) FILTER (WHERE status='REGISTERED') AS registered_at,
               string_agg(DISTINCT provider, ';' ORDER BY provider) AS live_providers,
               string_agg(DISTINCT detail, '; ' ORDER BY detail) FILTER (
                   WHERE status IN ('VERIFICATION_FAILED','INCONCLUSIVE','UNAVAILABLE')) AS verification_issue
          FROM latest_provider_results GROUP BY label, extension""")
    db.execute("""CREATE OR REPLACE TEMP TABLE preferred_quotes AS
        SELECT *, split_part(domain, '.', 1) AS label, split_part(domain, '.', 2) AS extension
        FROM registrar_quotes QUALIFY row_number() OVER (PARTITION BY domain ORDER BY currency IS DISTINCT FROM 'USD',
            initial_term_price NULLS LAST, registration_price NULLS LAST, renewal_price NULLS LAST,
            checked_at DESC, registrar)=1""")
    db.execute("""CREATE OR REPLACE TABLE coverage_status AS
        SELECT e.extension, count(c.source) AS datasets, string_agg(c.source, ';' ORDER BY c.source) AS local_sources,
               max(c.snapshot) AS last_snapshot
        FROM extensions e LEFT JOIN bulk_coverage c USING (extension) GROUP BY e.extension""")
    reserved_rows = values([tuple(domain.split(".")) for domain in sorted(RESERVED)])
    db.execute(f"""CREATE OR REPLACE TABLE domain_facts AS
        WITH signals AS (
            SELECT coalesce(b.label, s.label, r.label) AS label,
                   coalesce(b.extension, s.extension, r.extension) AS extension,
                   b.local_sources, b.observed_date, b.zone_date, b.zone_hit, b.recent_observation, b.historical_observation,
                   s.* EXCLUDE(label, extension), r.label IS NOT NULL AS policy_reserved
            FROM bulk_summary b FULL JOIN live_signals s USING (label, extension)
            FULL JOIN (VALUES {reserved_rows}) r(label, extension)
              ON r.label=coalesce(b.label, s.label) AND r.extension=coalesce(b.extension, s.extension)
        ), chosen AS (
            SELECT s.*, p.registrar, p.registration_price, p.renewal_price, p.currency,
                   p.minimum_years, p.initial_term_price, p.premium::BOOLEAN AS premium, p.checked_at AS quote_timestamp,
                   CASE
                    WHEN policy_reserved OR reserved AND NOT coalesce(available,false) THEN 'RESERVED'
                    WHEN available AND (registered OR reserved OR unavailable OR zone_date>try_cast(left(availability_at,10) AS DATE)) THEN 'UNKNOWN'
                    WHEN available THEN coalesce(p.status, 'CONFIRMED_AVAILABLE')
                    WHEN registered OR zone_hit THEN 'REGISTERED'
                    WHEN unavailable OR inconclusive THEN 'UNKNOWN'
                    WHEN rdap_negative THEN 'POTENTIALLY_AVAILABLE'
                    WHEN failed THEN 'VERIFICATION_FAILED'
                    WHEN recent_observation OR historical_observation OR dns_positive THEN 'UNKNOWN'
                    WHEN coalesce(c.datasets,0)>0 THEN 'POTENTIALLY_AVAILABLE'
                    ELSE 'UNKNOWN'
                   END AS availability_status
            FROM signals s LEFT JOIN preferred_quotes p USING(label, extension)
            LEFT JOIN coverage_status c USING(extension)
        )
        SELECT *, CASE
                WHEN policy_reserved THEN 'RFC 6761'
                WHEN live_providers IS NOT NULL THEN live_providers
                WHEN zone_hit THEN 'registry zone delegation'
                ELSE 'bulk observation'
            END AS verification_method,
            CASE WHEN policy_reserved THEN NULL ELSE coalesce(CASE
                WHEN availability_status IN ('CONFIRMED_AVAILABLE','PREMIUM_AVAILABLE') THEN availability_at
                WHEN availability_status='REGISTERED' THEN registered_at END, checked_at, observed_date::VARCHAR) END AS verification_timestamp,
            CASE
                WHEN policy_reserved OR availability_status IN ('CONFIRMED_AVAILABLE','PREMIUM_AVAILABLE','RESERVED') THEN 'HIGH'
                WHEN registered AND availability_status='REGISTERED' THEN 'HIGH'
                WHEN zone_hit AND availability_status='REGISTERED' OR rdap_negative AND availability_status='POTENTIALLY_AVAILABLE' THEN 'MEDIUM'
                WHEN historical_observation OR recent_observation OR dns_positive OR unavailable THEN 'LOW'
            END AS verification_confidence,
            concat_ws('; ', CASE WHEN available AND (registered OR reserved OR unavailable OR zone_date>try_cast(left(availability_at,10) AS DATE)) THEN 'Sources disagree' END,
                verification_issue, CASE WHEN dns_negative THEN 'No DNS delegation observed' END,
                CASE WHEN rdap_negative THEN 'No RDAP registration object' END,
                CASE WHEN historical_observation OR recent_observation THEN 'Historical or observed domain' END) AS evidence_notes
        FROM chosen""")
    db.execute("""CREATE OR REPLACE TABLE pair_facts AS
        SELECT label, max(availability_status) FILTER (WHERE extension='com') AS com_status,
               max(availability_status) FILTER (WHERE extension='ai') AS ai_status
        FROM domain_facts WHERE extension IN ('com','ai') GROUP BY label""")
    db.execute("""CREATE OR REPLACE VIEW pair_defaults AS SELECT
         CASE WHEN coalesce(max(datasets) FILTER(WHERE extension='com'),0)>0 THEN 'POTENTIALLY_AVAILABLE' ELSE 'UNKNOWN' END AS com_default,
         CASE WHEN coalesce(max(datasets) FILTER(WHERE extension='ai'),0)>0 THEN 'POTENTIALLY_AVAILABLE' ELSE 'UNKNOWN' END AS ai_default
         FROM coverage_status""")
    note_stage(work, "evidence_refresh", start, event_count=db.execute("SELECT count(*) FROM verification_events").fetchone()[0])
