"""Read-only registrar and RDAP verification with durable, per-request checkpoints."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from itertools import islice
import math
import os
from pathlib import Path
import re
import sqlite3
import time

import httpx
import psutil

from .inputs import USER_AGENT, now, read_json, retry_delay


DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.[a-z][a-z0-9-]{0,62}\Z")
RESERVED = {"example.com", "example.net", "example.org"}
CONFIRMED = {"CONFIRMED_AVAILABLE", "PREMIUM_AVAILABLE"}
MAX_BATCH = {"cloudflare": 20, "porkbun": 100, "rdap": 1, "dns": 1}
SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    request_id INTEGER PRIMARY KEY, provider TEXT NOT NULL, started_at TEXT NOT NULL,
    domains_count INTEGER NOT NULL, finished_at TEXT, http_status INTEGER, outcome TEXT, elapsed_seconds REAL
);
CREATE TABLE IF NOT EXISTS checks (
    request_id INTEGER NOT NULL, provider TEXT NOT NULL, domain TEXT NOT NULL, checked_at TEXT NOT NULL,
    status TEXT NOT NULL, detail TEXT NOT NULL, registration_price REAL, renewal_price REAL,
    currency TEXT, minimum_years INTEGER, premium INTEGER, PRIMARY KEY (request_id, domain)
);
CREATE INDEX IF NOT EXISTS checks_lookup ON checks(provider, domain, checked_at);
CREATE TABLE IF NOT EXISTS provider_limits (provider TEXT PRIMARY KEY, blocked_until TEXT NOT NULL, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS running (provider TEXT PRIMARY KEY, pid INTEGER NOT NULL, started REAL NOT NULL);
"""


@dataclass(frozen=True)
class Check:
    status: str
    detail: str
    registration_price: float | None = None
    renewal_price: float | None = None
    currency: str | None = None
    minimum_years: int | None = None
    premium: bool | None = None


@dataclass(frozen=True)
class Reply:
    records: dict[str, Check]
    outcome: str
    http_status: int | None = None
    delay: float = 0
    stop: bool = False
    retry: bool = False


def utc_after(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds").replace("+00:00", "Z")


def open_cache(path):
    connection = sqlite3.connect(str(path), timeout=30)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.executescript(SCHEMA)
    return connection


def credentials(path):
    values = {}
    if path is not None:
        for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
            if line.lstrip().startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            value = value.strip()
            if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            values[key.strip()] = value
    values.update(os.environ)
    return values


def number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = float(value)
        return amount if math.isfinite(amount) and amount >= 0 else None
    except (TypeError, ValueError):
        return None


def cloudflare_check(entry, domain):
    reason = entry.get("reason")
    if entry.get("registrable") is True:
        price = entry.get("pricing") or {}
        tier = entry.get("tier")
        premium = {"standard": False, "premium": True}.get(tier)
        status = "PREMIUM_AVAILABLE" if premium else "CONFIRMED_AVAILABLE"
        return Check(status, "Registry-backed Cloudflare domain-check", number(price.get("registration_cost")),
                     number(price.get("renewal_cost")), price.get("currency"),
                     {"com": 1, "ai": 2}.get(domain.rsplit(".", 1)[1]), premium)
    if entry.get("registrable") is not False:
        return Check("VERIFICATION_FAILED", "Unexpected registrar response")
    details = {
        "domain_unavailable": ("UNAVAILABLE", "Registry check says unavailable; reason not distinguished"),
        "domain_reserved": ("RESERVED", "Registrar identified a reserved domain"),
        "domain_premium": ("INCONCLUSIVE", "Premium tier blocked by registrar; availability unconfirmed"),
        "extension_not_supported": ("INCONCLUSIVE", "Registrar does not support the extension"),
        "extension_not_supported_via_api": ("INCONCLUSIVE", "Registrar API does not support the extension"),
        "extension_disallows_registration": ("INCONCLUSIVE", "Registry has frozen registrations for the extension"),
    }
    status, detail = details.get(reason, ("INCONCLUSIVE", "Registrar returned an unclassified result"))
    return Check(status, detail, premium=True if reason == "domain_premium" else None)


def porkbun_check(entry, domain):
    if entry.get("avail") == "yes" and entry.get("type", "registration") == "registration":
        premium = {"yes": True, "no": False}.get(entry.get("premium"))
        renewal = (entry.get("additional") or {}).get("renewal") or {}
        term = entry.get("minDuration")
        return Check("PREMIUM_AVAILABLE" if premium else "CONFIRMED_AVAILABLE", "Exact Porkbun registry availability quote",
                     number(entry.get("price")), number(renewal.get("price")), "USD",
                     term if type(term) is int and term >= 1 else None, premium)
    if entry.get("avail") == "no":
        note = str(entry.get("note", "")).lower()
        if "this domain is registered" in note:
            return Check("REGISTERED", "Porkbun explicitly identified a registered name")
        if "domain is reserved" in note or "reserved by the registry" in note:
            return Check("RESERVED", "Porkbun explicitly identified a reserved name")
        return Check("UNAVAILABLE", "Unavailable at Porkbun; reason not distinguished")
    return Check("INCONCLUSIVE", "Porkbun returned no usable registration quote")


def rdap_check(response, payload, domain):
    structured_negative = payload.get("errorCode") == 404
    empty_rdap_negative = not response.content and response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() == "application/rdap+json"
    if response.status_code == 404 and (structured_negative or empty_rdap_negative):
        return Check("RDAP_NOT_FOUND", "Registry RDAP has no matching registration object")
    name = payload.get("ldhName") or ""
    if response.status_code == 200 and payload.get("objectClassName") == "domain" and name.lower().rstrip(".") == domain:
        return Check("REGISTERED", "Exact domain object at the registry RDAP service")
    return Check("VERIFICATION_FAILED", "Missing matching registry RDAP object or recognized negative response")


def dns_check(payload, domain):
    if payload.get("Status") == 3:
        return Check("DNS_NEGATIVE", "DNS returned NXDOMAIN; registration status remains unresolved")
    if payload.get("Status") != 0:
        return Check("VERIFICATION_FAILED", "DNS response was inconclusive")
    if any(answer.get("name", "").lower().rstrip(".") == domain and answer.get("type") == 2
           for answer in payload.get("Answer", [])):
        return Check("DELEGATION_OBSERVED", "Exact NS record observed through the configured resolver")
    return Check("DNS_NEGATIVE", "DNS returned no NS answer; registration status remains unresolved")


def fault(batch, detail, code=None, delay=0, stop=False, retry=False):
    return Reply({domain: Check("VERIFICATION_FAILED", detail) for domain in batch}, detail, code, delay, stop, retry)


def registry_urls(work):
    bootstrap = read_json(work / "inputs" / "iana-rdap.json", {})
    return {extension: url.rstrip("/") for extensions, urls in bootstrap.get("services", [])
            if (url := next((u for u in urls if u.startswith("https://")), None)) for extension in extensions}


def fetch_checks(client, provider, domains, env, rdap):
    domain = domains[0]
    try:
        if provider == "cloudflare":
            response = client.post(f"https://api.cloudflare.com/client/v4/accounts/{env['CLOUDFLARE_ACCOUNT_ID']}/registrar/domain-check",
                                   json={"domains": domains}, headers={"Authorization": "Bearer " + env["CLOUDFLARE_API_TOKEN"]})
        elif provider == "porkbun":
            response = client.post("https://api.porkbun.com/api/json/v3/domain/checkDomain", json={
                "apikey": env["PORKBUN_API_KEY"], "secretapikey": env["PORKBUN_SECRET_API_KEY"], "domains": domains})
        elif provider == "rdap":
            endpoint = rdap.get(domain.rsplit(".", 1)[1])
            if endpoint is None:
                return fault(domains, "No registry RDAP base URL in the IANA bootstrap")
            response = client.get(f"{endpoint}/domain/{domain}", headers={"Accept": "application/rdap+json"})
        else:
            response = client.get("https://cloudflare-dns.com/dns-query", params={"name": domain, "type": "NS"},
                                  headers={"Accept": "application/dns-json"})
    except httpx.HTTPError as exc:
        return fault(domains, f"Transport error {type(exc).__name__}", delay=2, retry=True)
    code = response.status_code
    try:
        payload = response.json()
        if not isinstance(payload, dict):
            payload = {}
    except ValueError:
        payload = {}
    if code == 429 or payload.get("status") == "RATE_LIMIT_EXCEEDED":
        hint = max(number(payload.get(field)) or 0 for field in ("ttlRemaining", "retryAfter"))
        delay = retry_delay(response.headers.get("Retry-After"), hint or 60)
        if payload.get("reason") == "SUSTAINED_BULK_CHECKING":
            return fault(domains, "Porkbun sustained scanning limit", code, max(delay, 300), stop=True)
        return fault(domains, "Provider rate limit", code, max(delay, 1), retry=True)
    if code in {401, 403}:
        return fault(domains, "Provider refused authorization or access", code, stop=True)
    if code in {408, 500, 502, 503, 504}:
        return fault(domains, "Transient provider error", code, retry_delay(response.headers.get("Retry-After"), 3), retry=True)
    if provider == "rdap":
        return Reply({domain: rdap_check(response, payload, domain)}, "response", code)
    if code != 200:
        return fault(domains, "Unexpected provider HTTP status", code, stop=code in {400, 404, 405})
    if provider == "dns":
        return Reply({domain: dns_check(payload, domain)}, "response", code)
    if provider == "cloudflare":
        if payload.get("success") is not True:
            return fault(domains, "Cloudflare did not return a successful batch", code, stop=True)
        entries = {row["name"].lower(): row for row in (payload.get("result") or {}).get("domains", []) if row.get("name")}
        parse = cloudflare_check
    else:
        if payload.get("sandbox") or payload.get("status") != "SUCCESS":
            return fault(domains, "Porkbun returned a sandbox or unsuccessful response", code, stop=True)
        entries, parse = payload.get("domains") or {}, porkbun_check
    if not isinstance(entries, dict):
        return fault(domains, "Invalid registrar batch shape", code, stop=True)
    records = {name: parse(entries[name], name) if isinstance(entries.get(name), dict) else
               Check("VERIFICATION_FAILED", "Registrar batch omitted the name") for name in domains}
    return Reply(records, "response", code)


def claim(connection, provider):
    owned = psutil.Process()
    connection.execute("BEGIN IMMEDIATE")
    try:
        prior = connection.execute("SELECT pid, started FROM running WHERE provider=?", (provider,)).fetchone()
        if prior:
            try:
                if abs(psutil.Process(prior[0]).create_time() - prior[1]) < 0.01:
                    raise RuntimeError(f"Another local {provider} verifier holds the checkpoint lease")
            except psutil.NoSuchProcess:
                pass
        connection.execute("INSERT OR REPLACE INTO running VALUES (?, ?, ?)", (provider, owned.pid, owned.create_time()))
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


def save_reply(db, request, provider, reply, started):
    stamp = now()
    with db:
        db.execute("UPDATE requests SET finished_at=?, http_status=?, outcome=?, elapsed_seconds=? WHERE request_id=?",
                   (stamp, reply.http_status, reply.outcome, round(time.monotonic() - started, 4), request))
        db.executemany("INSERT INTO checks VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
            (request, provider, domain, stamp, *asdict(result).values()) for domain, result in reply.records.items()))
        if reply.delay:
            db.execute("INSERT INTO provider_limits VALUES (?, ?, ?) ON CONFLICT(provider) DO UPDATE SET "
                       "blocked_until=max(provider_limits.blocked_until, excluded.blocked_until), reason=excluded.reason",
                       (provider, utc_after(reply.delay), reply.outcome))


def fresh_targets(connection, provider, candidates, budget, cutoff, recheck):
    available_skip = "AND status NOT IN ('CONFIRMED_AVAILABLE','PREMIUM_AVAILABLE')" if recheck else ""
    known = {row[0] for row in connection.execute(f"""SELECT DISTINCT c.domain FROM checks c
        WHERE provider=? AND checked_at>=? AND status <> 'VERIFICATION_FAILED' {available_skip}
        AND request_id = (SELECT max(l.request_id) FROM checks l WHERE l.provider=c.provider AND l.domain=c.domain
                          AND l.status <> 'VERIFICATION_FAILED')""", (provider, cutoff))}
    selected = set()
    for raw in candidates:
        domain = raw.strip().lower().rstrip(".")
        if not DOMAIN.fullmatch(domain) or domain in known or domain in selected:
            continue
        selected.add(domain)
        yield domain
        if len(selected) >= budget:
            break


def run_verification(work, config, provider, candidates, limit, env_file=None, recheck=False):
    if limit <= 0:
        raise ValueError("Verification limit must be positive")
    settings = config["verification"][provider]
    size = int(settings["batch_size"])
    interval = float(settings["interval_seconds"])
    concurrency = int(settings["concurrency"])
    if not 1 <= size <= MAX_BATCH[provider] or not 1 <= concurrency <= 8 or interval <= 0:
        raise ValueError(f"Invalid verification settings for {provider}")
    env = credentials(env_file)
    required = {"cloudflare": ("CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN"),
                "porkbun": ("PORKBUN_API_KEY", "PORKBUN_SECRET_API_KEY")}.get(provider, ())
    if not all(env.get(key) for key in required):
        raise ValueError(f"Missing {provider} credentials in the selected environment")
    rdap = registry_urls(work) if provider == "rdap" else {}
    if provider == "rdap" and not rdap:
        raise ValueError("Acquire the IANA RDAP bootstrap before registry verification")
    cache = open_cache(work / "verification.sqlite")
    claim(cache, provider)
    try:
        restriction = cache.execute("SELECT blocked_until, reason FROM provider_limits WHERE provider=?", (provider,)).fetchone()
        if restriction and restriction[0] > now():
            print(f"{provider}: paused until {restriction[0]} ({restriction[1]})", flush=True)
            return 0
        if provider == "porkbun":
            used, = cache.execute("SELECT coalesce(sum(domains_count),0) FROM requests WHERE provider=? AND started_at>=?",
                                  (provider, utc_after(-10800))).fetchone()
            limit = min(limit, max(0, 1000 - used))
        if not limit:
            print(f"{provider}: local comparison budget for this window has been reached", flush=True)
            return 0
        pending = fresh_targets(cache, provider, candidates, limit, utc_after(-3600 * config["cache_hours"]), recheck)
        return dispatch(cache, provider, pending, size, interval, concurrency, env, rdap)
    finally:
        with cache:
            cache.execute("DELETE FROM running WHERE provider=? AND pid=?", (provider, os.getpid()))
        cache.close()


def dispatch(cache, provider, pending, size, interval, concurrency, env, rdap):
    active = {}
    retries = []
    sent = finished = 0
    exhausted = stopped = False
    next_request = 0.0
    with httpx.Client(timeout=httpx.Timeout(16.0, connect=7.0), follow_redirects=False,
                      headers={"User-Agent": USER_AGENT}) as client, ThreadPoolExecutor(max_workers=concurrency) as executor:
        while active or (not stopped and (retries or not exhausted)):
            if not stopped and time.monotonic() >= next_request and len(active) < concurrency:
                domains, attempt = retries.pop(0) if retries else (tuple(islice(pending, size)), 0)
                if not domains:
                    exhausted = True
                else:
                    with cache:
                        request = cache.execute("INSERT INTO requests(provider, started_at, domains_count) VALUES (?,?,?)",
                                                (provider, now(), len(domains))).lastrowid
                    started = time.monotonic()
                    future = executor.submit(fetch_checks, client, provider, domains, env, rdap)
                    active[future] = (request, started, domains, attempt)
                    next_request = started + interval
                    sent += 1
            if active:
                timeout = max(0.02, next_request - time.monotonic()) if len(active) < concurrency and not stopped and not exhausted else 0.25
                ready, _ = wait(active, timeout=min(timeout, 1.0), return_when=FIRST_COMPLETED)
                for future in ready:
                    request, started, domains, attempt = active.pop(future)
                    try:
                        reply = future.result()
                    except (KeyError, TypeError, AttributeError, ValueError):
                        reply = fault(domains, "Could not parse provider response")
                    save_reply(cache, request, provider, reply, started)
                    if reply.retry:
                        if reply.delay > 30 or attempt == 2 and reply.http_status == 429:
                            stopped = True
                        elif attempt < 2:
                            retries.append((domains, attempt + 1))
                            next_request = max(next_request, time.monotonic() + max(reply.delay, 2 ** attempt))
                    stopped |= reply.stop
                    finished += len(domains)
                    if sent <= 3 or request % 25 == 0 or reply.stop or reply.retry:
                        print(f"{provider}: {finished:,} responses across {sent:,} requests; {reply.outcome}", flush=True)
            elif not stopped and (retries or not exhausted):
                time.sleep(min(0.5, max(0.01, next_request - time.monotonic())))
    print(f"{provider}: finished {finished:,} domain responses across {sent:,} requests", flush=True)
    return finished
