"""Bulk acquisition and reproducible input receipts."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import file_digest
from pathlib import Path
import gzip
import io
import json
import os
import shutil
import time
from uuid import uuid4
import zipfile

import httpx
import zstandard


USER_AGENT = "DomainDictionaryResearch/1.0 (read-only domain-name research)"
DEFAULT_SOURCES = Path(__file__).with_name("sources.json")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def write_json(path, data):
    temporary = path.with_name(path.name + f".{uuid4().hex}.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def read_json(path, fallback=None):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else fallback


def get_sources(path=DEFAULT_SOURCES):
    sources = read_json(Path(path))
    if not isinstance(sources, list) or len({s["id"] for s in sources}) != len(sources):
        raise ValueError("Source catalog must contain distinct IDs")
    for source in sources:
        for key in ("id", "file"):
            if source.get(key) and (Path(source[key]).name != source[key] or source[key] in {".", ".."}):
                raise ValueError(f"Invalid {key} in source catalog")
    return sources


def file_hash(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def receipt_path(folder, source):
    return folder / f"{source['id']}.receipt.json"


def record_file(folder, source, path, **metadata):
    data = {
        "state": "ACQUIRED", "acquired_at": now(), "bytes": path.stat().st_size,
        "sha256": file_hash(path), **metadata,
    }
    if data.get("expected_sha256") and data["sha256"] != data["expected_sha256"]:
        raise ValueError(f"{source['id']} failed the publisher's SHA-256 check")
    write_json(receipt_path(folder, source), data)
    return data


def content_check(path, filename):
    with path.open("rb") as stream:
        prefix = stream.read(4096)
    if not prefix or prefix.lstrip().lower().startswith((b"<!doctype html", b"<html")):
        raise ValueError("The server did not return a dataset file")
    magic = {".gz": b"\x1f\x8b", ".zst": b"\x28\xb5\x2f\xfd", ".zip": b"PK", ".parquet": b"PAR1"}
    for suffix, header in magic.items():
        if filename.endswith(suffix) and not prefix.startswith(header):
            raise ValueError(f"File does not have the expected {suffix} signature")


def retry_delay(value, default):
    if value:
        try:
            return max(0, float(value))
        except ValueError:
            try:
                return max(0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
            except (ValueError, TypeError):
                pass
    return default


def download(folder, source, force=False, url=None, expected_sha256=None):
    """Stream a public artifact to disk and resume only against the same entity tag."""
    target = folder / source["file"]
    previous = read_json(receipt_path(folder, source), {})
    if target.is_file() and not force and previous.get("state") == "ACQUIRED":
        print(f"{source['id']}: cached {target.stat().st_size:,} bytes", flush=True)
        return True

    url = url or source["url"]
    partial = target.with_name(target.name + ".part")
    partial_meta = partial.with_name(partial.name + ".json")
    started = time.monotonic()
    attempts = 0
    failure = "Download failed"
    with httpx.Client(timeout=httpx.Timeout(35.0, connect=15.0), follow_redirects=True,
                      headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}) as client:
        for attempt in range(3):
            saved = read_json(partial_meta, {})
            resume = saved.get("etag") and saved.get("url") == url and partial.is_file()
            offset = partial.stat().st_size if resume else 0
            headers = {"Range": f"bytes={offset}-", "If-Range": saved["etag"]} if offset else {}
            attempts += 1
            delay = 2 ** attempt
            terminal = False
            try:
                with client.stream("GET", url, headers=headers) as response:
                    if response.status_code not in {200, 206}:
                        failure = f"HTTP {response.status_code}"
                        delay = retry_delay(response.headers.get("Retry-After"), delay)
                        terminal = response.status_code not in {408, 429, 500, 502, 503, 504}
                    else:
                        etag = response.headers.get("ETag")
                        append = response.status_code == 206
                        if append and (not offset or not response.headers.get("Content-Range", "").startswith(f"bytes {offset}-")):
                            raise ValueError("Unexpected partial response")
                        write_json(partial_meta, {"etag": etag or saved.get("etag"), "url": url})
                        with partial.open("ab" if append else "wb") as output:
                            raw = response.iter_raw(chunk_size=1024 * 1024)
                            # Use raw representation: some static .gz files carry Content-Encoding.
                            for chunk in raw:
                                output.write(chunk)
                        length = response.headers.get("Content-Length")
                        if length and partial.stat().st_size != int(length) + (offset if append else 0):
                            raise ValueError("Incomplete dataset transfer")
                        content_check(partial, target.name)
                        data = record_file(folder, source, partial, last_modified=response.headers.get("Last-Modified"),
                                           etag=etag, attempts=attempts, expected_sha256=expected_sha256,
                                           elapsed_seconds=round(time.monotonic() - started, 3))
                        partial.replace(target)
                        partial_meta.unlink(missing_ok=True)
                        print(f"{source['id']}: {data['bytes']:,} bytes in {data['elapsed_seconds']:.1f}s", flush=True)
                        return True
            except (httpx.HTTPError, OSError, ValueError) as exc:
                failure = f"{type(exc).__name__}: {exc}" if isinstance(exc, ValueError) else type(exc).__name__
                terminal = isinstance(exc, ValueError)
            if terminal or delay > 45 or attempt == 2:
                break
            time.sleep(delay)

    unavailable = {"state": "UNAVAILABLE", "attempted_at": now(), "detail": failure, "attempts": attempts}
    if target.is_file() and previous.get("state") == "ACQUIRED":
        unavailable = {**previous, "last_update_failure": unavailable}
    write_json(receipt_path(folder, source), unavailable)
    print(f"{source['id']}: {failure}", flush=True)
    return False


def acquire(sources, folder, ids=None, force=False, workers=4):
    folder.mkdir(parents=True, exist_ok=True)
    chosen = [s for s in sources if s.get("url") and not s.get("manual") and (not ids or s["id"] in ids)]
    if ids and set(ids) - {s["id"] for s in chosen}:
        raise ValueError(f"Sources require manual input or do not exist: {sorted(set(ids) - {s['id'] for s in chosen})}")
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return dict(zip((s["id"] for s in chosen), pool.map(lambda s: download(folder, s, force), chosen)))


def import_local(folder, source, original, snapshot=None, expected_sha256=None):
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / source["file"]
    staging = target.with_name(target.name + ".import")
    content_check(original, target.name)
    if target.resolve() == original.resolve():
        return record_file(folder, source, target, snapshot=snapshot, expected_sha256=expected_sha256,
                           detail="Supplied local file")
    shutil.copyfile(original, staging)
    data = record_file(folder, source, staging, snapshot=snapshot, expected_sha256=expected_sha256,
                       detail="Supplied local file")
    staging.replace(target)
    return data


def open_binary(path):
    if path.suffix == ".gz":
        return gzip.open(path, "rb")
    if path.suffix == ".zst":
        return io.BufferedReader(zstandard.open(path, "rb"))
    if path.suffix == ".zip":
        raise ValueError("Select an archive member with zipfile.ZipFile")
    return path.open("rb")


def single_zip_member(path, suffix):
    with zipfile.ZipFile(path) as archive:
        names = [n for n in archive.namelist() if n.endswith(suffix)]
        if len(names) != 1:
            raise ValueError(f"Expected one {suffix} member in {path.name}")
        with archive.open(names[0]) as member:
            yield from member


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--ids", nargs="+")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    acquire(get_sources(), args.folder, args.ids, args.force, args.workers)
